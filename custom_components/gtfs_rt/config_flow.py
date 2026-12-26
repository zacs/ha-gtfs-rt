"""Config flow for the GTFS-Realtime integration."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol
from yarl import URL

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    ObjectSelector,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    CONF_DIRECTION_ID,
    CONF_HEADERS,
    CONF_ROUTE,
    CONF_SERVICE_ALERT_URL,
    CONF_STATIC_GTFS_URL,
    CONF_STOP_ID,
    CONF_TRIP_UPDATE_URL,
    CONF_VEHICLE_POSITION_URL,
    DOMAIN,
    SUBENTRY_TYPE_DEPARTURE,
)
from .feed import (
    FeedAuthError,
    FeedFetchError,
    InvalidFeedError,
    async_fetch,
    parse_feed,
)
from .schedule import async_download, check_schedule, schedule_headers

_LOGGER = logging.getLogger(__name__)

_URL_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.URL))
_DIRECTION_SELECTOR = SelectSelector(
    SelectSelectorConfig(options=["0", "1"], mode=SelectSelectorMode.DROPDOWN)
)

_OPTIONAL_URLS = (
    CONF_VEHICLE_POSITION_URL,
    CONF_SERVICE_ALERT_URL,
    CONF_STATIC_GTFS_URL,
)

FEED_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_NAME): TextSelector(),
        vol.Required(CONF_TRIP_UPDATE_URL): _URL_SELECTOR,
        vol.Optional(CONF_VEHICLE_POSITION_URL): _URL_SELECTOR,
        vol.Optional(CONF_SERVICE_ALERT_URL): _URL_SELECTOR,
        vol.Optional(CONF_STATIC_GTFS_URL): _URL_SELECTOR,
        vol.Optional(CONF_HEADERS): ObjectSelector(),
    }
)

DEPARTURE_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_NAME): TextSelector(),
        vol.Required(CONF_STOP_ID): TextSelector(),
        vol.Optional(CONF_ROUTE): TextSelector(),
        vol.Optional(CONF_DIRECTION_ID): _DIRECTION_SELECTOR,
    }
)


class GtfsRtConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up a GTFS-realtime feed."""

    VERSION = 1

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Return the subentry types this integration supports."""
        return {SUBENTRY_TYPE_DEPARTURE: DepartureSubentryFlow}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add a feed."""
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}
        if user_input is not None:
            self._async_abort_entries_match(
                {CONF_TRIP_UPDATE_URL: user_input[CONF_TRIP_UPDATE_URL].strip()}
            )
            data, errors, placeholders = await _async_validate_feed(
                self.hass, user_input
            )
            if not errors:
                return self.async_create_entry(title=_feed_title(user_input), data=data)

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(FEED_SCHEMA, user_input),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change a feed's URLs or headers, for example to rotate an API key."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}
        if user_input is not None:
            url = user_input[CONF_TRIP_UPDATE_URL].strip()
            if any(
                other.entry_id != entry.entry_id
                and other.data.get(CONF_TRIP_UPDATE_URL) == url
                for other in self._async_current_entries(include_ignore=False)
            ):
                return self.async_abort(reason="already_configured")
            data, errors, placeholders = await _async_validate_feed(
                self.hass, user_input
            )
            if not errors:
                # The entry's update listener reloads it. (ConfigFlow only gained
                # async_update_and_abort after the minimum supported release.)
                self.hass.config_entries.async_update_entry(
                    entry, title=_feed_title(user_input), data=data
                )
                # The listener only exists while loaded; this is how a rejected
                # API key gets fixed.
                if entry.state is ConfigEntryState.SETUP_RETRY:
                    self.hass.config_entries.async_schedule_reload(entry.entry_id)
                return self.async_abort(reason="reconfigure_successful")

        suggested = dict(entry.data)
        # Leave the default name blank so it follows a new URL.
        if entry.title != _default_feed_title(entry.data[CONF_TRIP_UPDATE_URL]):
            suggested[CONF_NAME] = entry.title
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                FEED_SCHEMA, user_input or suggested
            ),
            errors=errors,
            description_placeholders=placeholders,
        )


class DepartureSubentryFlow(ConfigSubentryFlow):
    """Add or change a departure (a stop, optionally limited to one route)."""

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Add a departure."""
        if user_input is not None:
            title, data, unique_id = _departure(user_input)
            if self._unique_id_in_use(unique_id):
                return self.async_abort(reason="already_configured")
            return self.async_create_entry(title=title, data=data, unique_id=unique_id)

        return self.async_show_form(step_id="user", data_schema=DEPARTURE_SCHEMA)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Change a departure."""
        subentry = self._get_reconfigure_subentry()
        if user_input is not None:
            title, data, unique_id = _departure(user_input)
            if self._unique_id_in_use(unique_id, ignore=subentry.subentry_id):
                return self.async_abort(reason="already_configured")
            # The entry's update listener reloads it.
            return self.async_update_and_abort(
                self._get_entry(),
                subentry,
                title=title,
                data=data,
                unique_id=unique_id,
            )

        suggested: dict[str, Any] = dict(subentry.data)
        if CONF_DIRECTION_ID in suggested and suggested[CONF_DIRECTION_ID] is not None:
            suggested[CONF_DIRECTION_ID] = str(suggested[CONF_DIRECTION_ID])
        # Leave the default name blank so it follows a new stop, route or direction.
        if subentry.title != _default_departure_title(
            subentry.data[CONF_STOP_ID],
            subentry.data.get(CONF_ROUTE, ""),
            subentry.data.get(CONF_DIRECTION_ID),
        ):
            suggested[CONF_NAME] = subentry.title
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                DEPARTURE_SCHEMA, suggested
            ),
        )

    def _unique_id_in_use(self, unique_id: str, ignore: str | None = None) -> bool:
        return any(
            subentry.unique_id == unique_id and subentry.subentry_id != ignore
            for subentry in self._get_entry().subentries.values()
        )


async def _async_validate_feed(
    hass: HomeAssistant, user_input: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, str], dict[str, str]]:
    """Fetch and parse each feed; return entry data, errors and placeholders."""
    headers = user_input.get(CONF_HEADERS) or {}
    if not isinstance(headers, Mapping) or any(
        isinstance(value, (Mapping, list)) for value in headers.values()
    ):
        return {}, {CONF_HEADERS: "invalid_headers"}, {}

    data: dict[str, Any] = {
        CONF_TRIP_UPDATE_URL: user_input[CONF_TRIP_UPDATE_URL].strip(),
        CONF_HEADERS: {str(key): str(value) for key, value in headers.items()},
    }
    for key in _OPTIONAL_URLS:
        if url := (user_input.get(key) or "").strip():
            data[key] = url

    errors: dict[str, str] = {}
    placeholders: dict[str, str] = {}
    session = async_get_clientsession(hass)
    for key in (CONF_TRIP_UPDATE_URL, *_OPTIONAL_URLS):
        if key not in data:
            continue
        try:
            if key == CONF_STATIC_GTFS_URL:
                schedule = await async_download(
                    session,
                    data[key],
                    schedule_headers(
                        data[key], data[CONF_TRIP_UPDATE_URL], data[CONF_HEADERS]
                    ),
                )
                await hass.async_add_executor_job(check_schedule, schedule)
            else:
                content = await async_fetch(session, data[key], data[CONF_HEADERS])
                await hass.async_add_executor_job(parse_feed, content)
        except FeedAuthError:
            errors[key] = "invalid_auth"
        except FeedFetchError as err:
            errors[key] = "cannot_connect"
            placeholders["details"] = str(err)
        except InvalidFeedError as err:
            errors[key] = (
                "invalid_schedule" if key == CONF_STATIC_GTFS_URL else "invalid_feed"
            )
            placeholders["details"] = str(err)
        except Exception:
            _LOGGER.exception("Unexpected error validating %s", key)
            errors["base"] = "unknown"
    return data, errors, placeholders


def _feed_title(user_input: Mapping[str, Any]) -> str:
    name = (user_input.get(CONF_NAME) or "").strip()
    return name or _default_feed_title(user_input[CONF_TRIP_UPDATE_URL].strip())


def _default_feed_title(url: str) -> str:
    return URL(url).host or "GTFS-Realtime"


def _departure(user_input: Mapping[str, Any]) -> tuple[str, dict[str, Any], str]:
    """Return the title, data and unique ID for a departure subentry."""
    stop_id = user_input[CONF_STOP_ID].strip()
    route = (user_input.get(CONF_ROUTE) or "").strip()
    raw_direction = user_input.get(CONF_DIRECTION_ID)
    direction_id: int | None = None
    if raw_direction is not None and str(raw_direction).strip() != "":
        direction_id = int(str(raw_direction).strip())
    data: dict[str, Any] = {CONF_STOP_ID: stop_id}
    if route:
        data[CONF_ROUTE] = route
    if direction_id is not None:
        data[CONF_DIRECTION_ID] = direction_id
    name = (user_input.get(CONF_NAME) or "").strip()
    title = name or _default_departure_title(stop_id, route, direction_id)
    unique_id = (
        f"{route}|{stop_id}|{direction_id}"
        if direction_id is not None
        else f"{route}|{stop_id}"
    )
    return title, data, unique_id


def _default_departure_title(
    stop_id: str, route: str, direction_id: int | None = None
) -> str:
    base = f"{route} at {stop_id}" if route else f"Stop {stop_id}"
    return f"{base} (dir {direction_id})" if direction_id is not None else base
