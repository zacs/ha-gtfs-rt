"""Tests for service alerts."""

from __future__ import annotations

import io
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from google.transit import gtfs_realtime_pb2
import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.gtfs_rt.alerts import build_alerts, matching_alerts
from custom_components.gtfs_rt.feed import Departure
from custom_components.gtfs_rt.schedule import Schedule, load_schedule

from .common import (
    ALERT_URL,
    NOW,
    TRIP_URL,
    add_alert,
    advance_time,
    at,
    make_feed,
    make_schedule,
    standard_feeds,
)

DEPARTURES = [
    Departure(route_id="100", trip_id="t1", time=NOW),
    Departure(route_id="200", trip_id="t2", time=NOW),
]


def matches(
    informed: dict[str, Any],
    *,
    stop_id: str = "514",
    route_id: str | None = "100",
    direction_id: int | None = None,
    schedule: Schedule | None = None,
) -> bool:
    """Return whether an alert about `informed` applies to a departure."""
    feed = make_feed()
    add_alert(feed, "Alert", informed)
    return bool(
        matching_alerts(
            build_alerts(feed, NOW, "en"),
            stop_id=stop_id,
            route_id=route_id,
            direction_id=direction_id,
            departures=[d for d in DEPARTURES if route_id in (None, d.route_id)],
            schedule=schedule,
        )
    )


@pytest.mark.parametrize(
    ("informed", "expected"),
    [
        ({"route_id": "100"}, True),
        ({"route_id": "200"}, False),
        ({"stop_id": "514"}, True),
        ({"stop_id": "601"}, False),
        # All fields of one selector have to match.
        ({"route_id": "100", "stop_id": "514"}, True),
        ({"route_id": "100", "stop_id": "601"}, False),
        ({"route_id": "200", "stop_id": "514"}, False),
        ({"trip": {"trip_id": "t1"}}, True),
        ({"trip": {"trip_id": "t2"}}, False),
        ({"trip": {"route_id": "100"}}, True),
        # A whole agency, a mode, and nothing at all.
        ({"agency_id": "1"}, True),
        ({"agency_id": "1", "route_type": 3}, False),
        ({"route_type": 3}, False),
        ({}, False),
        ({"route_id": "100", "direction_id": 0}, True),
    ],
)
def test_matching(informed: dict[str, Any], expected: bool) -> None:
    """Alerts are matched to a stop and route as the spec describes."""
    assert matches(informed) is expected


@pytest.mark.parametrize(
    ("informed", "expected"),
    [
        ({"route_id": "200"}, True),
        ({"route_id": "300"}, False),
        # The stop is affected, even if this route has no upcoming departures.
        ({"route_id": "300", "stop_id": "514"}, True),
    ],
)
def test_matching_without_a_configured_route(
    informed: dict[str, Any], expected: bool
) -> None:
    """A sensor for any route gets the alerts of the routes that are coming."""
    assert matches(informed, route_id=None) is expected


@pytest.mark.parametrize(("direction_id", "expected"), [(0, False), (1, True)])
def test_matching_direction(direction_id: int, expected: bool) -> None:
    """A configured direction limits alerts too."""
    informed = {"route_id": "100", "direction_id": 1}
    assert matches(informed, direction_id=direction_id) is expected


def test_matching_station_and_direction_from_the_schedule() -> None:
    """The schedule says which station and direction a platform belongs to."""
    schedule = load_schedule(
        io.BytesIO(
            make_schedule(stops="stop_id,parent_station\nA,station\nstation,\n")
        ),
        ["A"],
    )

    for direction_id, expected in ((1, True), (0, False)):
        informed = {"stop_id": "station", "direction_id": direction_id}
        assert matches(informed, stop_id="A", schedule=schedule) is expected
    assert not matches({"stop_id": "station"}, stop_id="A")
    assert not matches({"stop_id": "station"}, stop_id="B", schedule=schedule)


@pytest.mark.parametrize(
    ("periods", "until"),
    [
        ([], [None]),
        ([(at(-5), at(5))], [at(5)]),
        ([(at(-5), None)], [None]),
        ([(None, at(5))], [at(5)]),
        ([(at(5), at(9))], []),
        ([(at(-9), at(-5)), (at(-1), at(1))], [at(1)]),
    ],
)
def test_only_active_alerts(
    periods: list[tuple[int | None, int | None]], until: list[int | None]
) -> None:
    """An alert can have several periods; the current one says when it ends."""
    feed = make_feed()
    alert = add_alert(feed, "Alert", {"route_id": "100"})
    for start, end in periods:
        alert.active_period.add(start=start, end=end)

    alerts = build_alerts(feed, NOW, "en")

    assert [a.until and int(a.until.timestamp()) for a in alerts] == until


def test_deleted_and_other_entities_are_ignored() -> None:
    """Only alerts that still exist count."""
    feed = make_feed()
    add_alert(feed, "Alert", {"route_id": "100"})
    feed.entity[0].is_deleted = True
    feed.entity.add(id="trip").trip_update.trip.trip_id = "t"

    assert build_alerts(feed, NOW, "en") == []


@pytest.mark.parametrize(
    ("translations", "language", "expected"),
    [
        ({"en": "Delay", "fr": "Retard"}, "fr", "Retard"),
        ({"en": "Delay", "fr-CA": "Retard"}, "fr", "Retard"),
        ({"pt": "Atraso", "pt-BR": "Demora"}, "pt-BR", "Demora"),
        ({"fr": "Retard", "": "Delay"}, "de", "Delay"),
        ({"fr": "Retard", "es": "Retraso"}, "de", "Retard"),
        ({"en-html": "<p>Delay</p>", "en": "Delay"}, "en", "Delay"),
        ({"en-html": "<p>Delay</p>"}, "en", "<p>Delay</p>"),
        ({}, "en", None),
    ],
)
def test_translations(
    translations: dict[str, str], language: str, expected: str | None
) -> None:
    """Home Assistant's language is used if available, and plain text over HTML."""
    feed = make_feed()
    alert = add_alert(feed, None, {"route_id": "100"})
    for tag, text in translations.items():
        translation = alert.header_text.translation.add(text=text)
        if tag:
            translation.language = tag

    assert build_alerts(feed, NOW, language)[0].header == expected


async def test_alerts_attribute(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
    new_york: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Alerts are listed on the sensor; a failing feed doesn't affect departures."""
    feed = make_feed()
    alert = add_alert(feed, "Detour", {"route_id": "100"})
    alert.description_text.translation.add(text="Use the stop on Main St")
    alert.url.translation.add(text="https://example.com/detour")
    alert.cause = gtfs_realtime_pb2.Alert.CONSTRUCTION
    alert.effect = gtfs_realtime_pb2.Alert.DETOUR
    alert.active_period.add(start=at(-60), end=at(60))
    add_alert(feed, "Elsewhere", {"route_id": "200"})
    aioclient_mock.get(TRIP_URL, content=standard_feeds()[0])
    aioclient_mock.get(ALERT_URL, content=feed.SerializeToString())
    config = {
        "platform": "gtfs_rt",
        "trip_update_url": TRIP_URL,
        "service_alert_url": ALERT_URL,
        "departures": [{"name": "Bus", "route": "100", "stopid": "514"}],
    }

    assert await async_setup_component(hass, "sensor", {"sensor": [config]})
    await hass.async_block_till_done()

    state = hass.states.get("sensor.bus")
    assert state.state == "5"
    assert state.attributes["alerts"] == [
        {
            "header": "Detour",
            "description": "Use the stop on Main St",
            "url": "https://example.com/detour",
            "cause": "CONSTRUCTION",
            "effect": "DETOUR",
            "until": "2026-01-15T13:00:00-05:00",
        }
    ]

    aioclient_mock.clear_requests()
    aioclient_mock.get(TRIP_URL, content=standard_feeds()[0])
    aioclient_mock.get(ALERT_URL, status=500)
    await advance_time(hass, freezer, 61)

    # None rather than an empty list, which would mean there are no alerts.
    state = hass.states.get("sensor.bus")
    assert state.state == "3"
    assert state.attributes["alerts"] is None
    assert "Service alerts feed unavailable, continuing without it" in caplog.text
