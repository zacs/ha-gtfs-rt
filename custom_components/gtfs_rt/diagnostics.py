"""Diagnostics support for the GTFS-Realtime integration."""

from __future__ import annotations

from typing import Any

from yarl import URL

from homeassistant.components.diagnostics import REDACTED
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant

from .const import (
    CONF_DIRECTION_ID,
    CONF_HEADERS,
    CONF_ROUTE,
    CONF_SERVICE_ALERT_URL,
    CONF_STATIC_GTFS_URL,
    CONF_STOP_ID,
    CONF_TRIP_UPDATE_URL,
    CONF_VEHICLE_POSITION_URL,
)
from .coordinator import (
    SERVICE_ALERTS,
    VEHICLE_POSITIONS,
    GtfsRtConfigEntry,
    GtfsRtData,
)


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: GtfsRtConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    data = coordinator.data
    vehicle_url = entry.data.get(CONF_VEHICLE_POSITION_URL)
    alert_url = entry.data.get(CONF_SERVICE_ALERT_URL)
    static_url = entry.data.get(CONF_STATIC_GTFS_URL)
    schedule = coordinator.schedule
    last_exception = coordinator.last_exception
    return {
        "feed": {
            CONF_TRIP_UPDATE_URL: _redact_url(entry.data[CONF_TRIP_UPDATE_URL]),
            CONF_VEHICLE_POSITION_URL: vehicle_url and _redact_url(vehicle_url),
            CONF_SERVICE_ALERT_URL: alert_url and _redact_url(alert_url),
            CONF_STATIC_GTFS_URL: static_url and _redact_url(static_url),
            CONF_HEADERS: dict.fromkeys(entry.data.get(CONF_HEADERS, {}), REDACTED),
            "last_update_success": coordinator.last_update_success,
            "last_exception": str(last_exception) if last_exception else None,
            "vehicle_feed_error": coordinator.optional_feed_errors.get(
                VEHICLE_POSITIONS
            ),
            "alert_feed_error": coordinator.optional_feed_errors.get(SERVICE_ALERTS),
            "active_alerts": None if data.alerts is None else len(data.alerts),
            "schedule_error": coordinator.schedule_error,
            "scheduled_trips_at_stops": len(schedule.trips) if schedule else None,
            "feed_timestamp": data.feed_timestamp and data.feed_timestamp.isoformat(),
            "stops_with_departures": len(data.departures),
        },
        "departures": [
            _departure_diagnostics(subentry, data)
            for subentry in entry.subentries.values()
        ],
    }


def _departure_diagnostics(
    subentry: ConfigSubentry, data: GtfsRtData
) -> dict[str, Any]:
    """Describe a departure, so users can check its IDs against the feed."""
    at_stop = data.departures.get(subentry.data[CONF_STOP_ID], [])
    return {
        "title": subentry.title,
        "stop_id": subentry.data[CONF_STOP_ID],
        "route_id": subentry.data.get(CONF_ROUTE),
        "direction_id": subentry.data.get(CONF_DIRECTION_ID),
        "departures_at_stop": len(at_stop),
        "routes_at_stop": sorted({departure.route_id for departure in at_stop}),
        # Empty when the feed never says, so a direction filter can't match.
        "directions_at_stop": sorted(
            {
                departure.direction_id
                for departure in at_stop
                if departure.direction_id is not None
            }
        ),
    }


def _redact_url(url: str) -> str:
    """Keep only the scheme and host; paths and query strings can hold API keys."""
    parsed = URL(url)
    return f"{parsed.scheme}://{parsed.host}/{REDACTED}"
