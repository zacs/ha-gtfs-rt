"""Tests for static GTFS schedules: reading them, and using them for delays."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
import io
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from google.transit import gtfs_realtime_pb2
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

from homeassistant.config_entries import ConfigSubentryData
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.setup import async_setup_component

from custom_components.gtfs_rt.const import DOMAIN
from custom_components.gtfs_rt.feed import (
    FeedFetchError,
    InvalidFeedError,
    build_departures,
)
from custom_components.gtfs_rt.schedule import (
    Schedule,
    async_download,
    check_schedule,
    load_schedule,
    schedule_headers,
)

from .common import (
    NOW,
    SCHEDULE_URL,
    TRIP_URL,
    add_trip,
    advance_time,
    at,
    make_feed,
    make_schedule,
)

StopTimeUpdate = gtfs_realtime_pb2.TripUpdate.StopTimeUpdate
STOP_TIMES_HEADER = "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"


def schedule(stops: str = "ABC", **files: str) -> Schedule:
    return load_schedule(io.BytesIO(make_schedule(**files)), list(stops))


def due(
    feed: gtfs_realtime_pb2.FeedMessage, static: Schedule, now: datetime = NOW
) -> dict[str, list[float]]:
    """Return minutes after `now` for each departure, by stop."""
    return {
        stop_id: [(d.time - now).total_seconds() / 60 for d in departures]
        for stop_id, departures in build_departures(feed, None, now, static).items()
    }


def delay_feed(**updates: dict[str, Any]) -> gtfs_realtime_pb2.FeedMessage:
    """Return a feed for trip `t` with one stop time update per keyword."""
    feed = make_feed()
    trip_update = add_trip(feed, "t")
    trip_update.trip.start_date = "20260115"
    for update in updates.values():
        added = trip_update.stop_time_update.add()
        for field, value in update.items():
            if field in ("arrival", "departure"):
                getattr(added, field).delay = value
            elif field == "relationship":
                added.schedule_relationship = StopTimeUpdate.ScheduleRelationship.Value(
                    value
                )
            else:
                setattr(added, field, value)
    return feed


@pytest.mark.parametrize("identifier", [{"stop_id": "B"}, {"stop_sequence": 2}])
def test_delay_is_added_to_the_scheduled_time(identifier: dict[str, Any]) -> None:
    """A stop can be identified by either ID or sequence."""
    feed = delay_feed(b={**identifier, "arrival": 120})

    assert due(feed, schedule("B")) == {"B": [12]}


def test_departure_delay() -> None:
    """With only a departure delay, it applies to both events."""
    feed = delay_feed(b={"stop_id": "B", "departure": 60})

    assert due(feed, schedule("B")) == {"B": [11]}


def test_departure_is_used_while_the_vehicle_is_at_the_stop() -> None:
    """As with published times, the departure counts once it has arrived."""
    feed = delay_feed(b={"stop_id": "B", "arrival": 0, "departure": 0})
    now = NOW + timedelta(minutes=10, seconds=30)

    assert due(feed, schedule("B"), now) == {"B": [0.5]}


def test_past_stops_are_dropped() -> None:
    """A stop the vehicle has left has no departure."""
    feed = delay_feed(a={"stop_sequence": 1, "arrival": 0})

    assert due(feed, schedule("A"), NOW + timedelta(minutes=6)) == {}


def test_delay_carries_over_to_later_stops() -> None:
    """Per the spec, a delay applies until the next update."""
    feed = delay_feed(
        a={"stop_sequence": 1, "arrival": 0, "departure": 60},
        c={"stop_sequence": 3, "arrival": 180},
    )

    assert due(feed, schedule()) == {"A": [5], "B": [11], "C": [18]}


def test_stops_before_the_first_delay_are_unknown() -> None:
    """A delay says nothing about earlier stops."""
    assert due(delay_feed(b={"stop_sequence": 2, "arrival": 0}), schedule()) == {
        "B": [10],
        "C": [15],
    }


def test_skipped_stop_keeps_the_delay() -> None:
    """The vehicle passes the skipped stop, just as late as before."""
    feed = delay_feed(
        a={"stop_sequence": 1, "arrival": 60},
        b={"stop_sequence": 2, "relationship": "SKIPPED"},
    )

    assert due(feed, schedule()) == {"A": [6], "C": [16]}


def test_no_data_ends_the_delay() -> None:
    """NO_DATA applies to the stops after it too."""
    feed = delay_feed(
        a={"stop_sequence": 1, "arrival": 60},
        b={"stop_sequence": 2, "relationship": "NO_DATA"},
    )

    assert due(feed, schedule()) == {"A": [6]}


def test_published_time_ends_the_delay() -> None:
    """An older delay isn't carried past a stop with a newer prediction."""
    feed = delay_feed(
        a={"stop_sequence": 1, "arrival": 60}, b={"stop_sequence": 2, "stop_id": "B"}
    )
    feed.entity[0].trip_update.stop_time_update[1].arrival.time = at(20)

    assert due(feed, schedule()) == {"A": [6], "B": [20]}


def test_update_without_any_prediction_keeps_the_delay() -> None:
    """An update can be there only to give, say, a platform."""
    feed = delay_feed(
        a={"stop_sequence": 1, "arrival": 60}, b={"stop_sequence": 2, "stop_id": "B"}
    )

    assert due(feed, schedule()) == {"A": [6], "B": [11], "C": [16]}


def test_trip_level_delay() -> None:
    """The trip's own delay applies until a stop gives one."""
    feed = delay_feed(b={"stop_sequence": 2, "arrival": 0})
    feed.entity[0].trip_update.delay = 120

    assert due(feed, schedule()) == {"A": [7], "B": [10], "C": [15]}


def test_published_times_win_and_are_not_repeated() -> None:
    """The schedule never overrides a time from the feed."""
    feed = delay_feed(b={"stop_sequence": 2, "stop_id": "B", "arrival": 60})
    feed.entity[0].trip_update.stop_time_update[0].arrival.time = at(30)

    assert due(feed, schedule("B")) == {"B": [30]}


@pytest.mark.parametrize(
    ("relationship", "expected"), [("SCHEDULED", {"B": [30]}), ("SKIPPED", {})]
)
def test_stop_sequence_only_times(relationship: str, expected: dict[str, Any]) -> None:
    """A stop identified only by sequence gets its ID from the schedule."""
    feed = delay_feed(b={"stop_sequence": 2, "relationship": relationship})
    feed.entity[0].trip_update.stop_time_update[0].arrival.time = at(30)

    assert due(feed, schedule("B")) == expected


def test_added_trips_do_not_use_the_schedule() -> None:
    """An extra trip that borrows a trip ID runs at its own times."""
    feed = delay_feed(b={"stop_id": "B", "arrival": 0})
    feed.entity[
        0
    ].trip_update.trip.schedule_relationship = gtfs_realtime_pb2.TripDescriptor.ADDED

    assert due(feed, schedule()) == {}


def test_route_and_direction_come_from_the_schedule() -> None:
    """They are optional in a trip update that has a trip ID."""
    feed = make_feed()
    add_trip(feed, "t", stops={"A": 5})
    add_trip(feed, "u", stops={"A": 6})

    departures = build_departures(feed, None, NOW, schedule("A"))["A"]

    assert [(d.route_id, d.direction_id) for d in departures] == [
        ("100", 1),
        ("", None),
    ]


def test_missing_start_date_uses_the_nearest_service_day() -> None:
    """At 00:30 a trip due at 24:40 belongs to the previous day."""
    static = schedule("A", stop_times=f"{STOP_TIMES_HEADER}t,24:40:00,24:40:00,A,1\n")
    feed = delay_feed(a={"stop_id": "A", "arrival": 0})
    feed.entity[0].trip_update.trip.ClearField("start_date")

    # 00:30 in New York on January 16.
    assert due(feed, static, datetime(2026, 1, 16, 5, 30, tzinfo=UTC)) == {"A": [10]}


def test_service_day_when_clocks_change() -> None:
    """GTFS times count from noon minus 12 hours, 23:00 the day before here."""
    static = schedule("A")

    # Clocks go forward on March 8, 2026; 08:00 is 12:00 UTC.
    assert static.timestamp(8 * 3600, "20260308", NOW) == (
        datetime(2026, 3, 8, 12, tzinfo=UTC).timestamp()
    )


def test_only_configured_stops_are_kept() -> None:
    """Everything else is skipped, to keep memory use small."""
    static = schedule(
        "A",
        trips="trip_id,route_id\nt,100\nother,200\n",
        stop_times=(
            f"{STOP_TIMES_HEADER}t,12:05:00,12:05:00,A,1\nother,12:05:00,12:05:00,Z,1\n"
        ),
    )

    assert set(static.trips) == {"t"}
    assert [stop.stop_id for stop in static.trips["t"].stops] == ["A"]
    assert static.trips["t"].direction_id is None


def test_stop_times_without_times() -> None:
    """Times may be left out, or given for one event only."""
    static = schedule(
        "ABC",
        stop_times=f"{STOP_TIMES_HEADER}t,,12:05:00,A,1\nt,,,B,2\n\nt,9:00:00,,C,3\n",
    )

    assert [(s.stop_id, s.arrival, s.departure) for s in static.trips["t"].stops] == [
        ("A", 43500, 43500),
        ("C", 32400, 32400),
    ]


def test_frequency_based_trips_are_ignored() -> None:
    """Their stop times are relative, not times of day."""
    static = schedule(
        frequencies="trip_id,start_time,end_time,headway_secs\nt,06:00:00,22:00:00,600\n"
    )

    assert static.trips == {}


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({"agency": ""}, "could not be read"),
        ({"agency": "agency_timezone\nNowhere/Land\n"}, "could not be read"),
        ({"stop_times": f"{STOP_TIMES_HEADER}t,noon,noon,A\n"}, "could not be read"),
    ],
)
def test_unreadable_schedules(files: dict[str, str], message: str) -> None:
    """Bad data is reported instead of raising an arbitrary error."""
    with pytest.raises(InvalidFeedError, match=message):
        schedule(**files)


@pytest.mark.parametrize("read", [check_schedule, lambda file: load_schedule(file, [])])
def test_not_a_schedule(read: Callable[[io.BytesIO], object]) -> None:
    """Other files are recognized without reading them."""
    with pytest.raises(InvalidFeedError, match="did not return a ZIP file"):
        read(io.BytesIO(b"<html>"))

    empty_zip = io.BytesIO(b"PK\x05\x06" + bytes(18))
    with pytest.raises(InvalidFeedError, match=r"it has no agency\.txt"):
        read(empty_zip)
    assert empty_zip.closed


def test_headers_are_only_sent_to_the_feed_host() -> None:
    """An API key isn't sent to an unrelated file host."""
    headers = {"x-api-key": "SECRET"}

    assert schedule_headers(SCHEDULE_URL, TRIP_URL, headers) == {}
    assert (
        schedule_headers("https://transit.example.com/gtfs.zip", TRIP_URL, headers)
        == headers
    )


async def test_download(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A schedule is downloaded to a file; HTTP errors are reported."""
    session = async_get_clientsession(hass)
    aioclient_mock.get(SCHEDULE_URL, content=make_schedule())
    with await async_download(session, SCHEDULE_URL, {}) as file:
        file.seek(0)
        assert file.read() == make_schedule()

    aioclient_mock.clear_requests()
    aioclient_mock.get(SCHEDULE_URL, status=404)
    with pytest.raises(FeedFetchError, match="HTTP 404"):
        await async_download(session, SCHEDULE_URL, {})


async def test_yaml_sensor_with_a_delay_only_feed(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The schedule is loaded in the background, retried hourly and kept daily."""
    feed = delay_feed(b={"stop_id": "B", "arrival": 7200})
    aioclient_mock.get(TRIP_URL, content=feed.SerializeToString())
    aioclient_mock.get(SCHEDULE_URL, status=500)
    config = {
        "platform": "gtfs_rt",
        "trip_update_url": TRIP_URL,
        "static_gtfs_url": SCHEDULE_URL,
        "x_api_key": "SECRET",
        "departures": [{"name": "Bus", "stopid": "B"}],
    }

    def downloads() -> list[Any]:
        return [c for c in aioclient_mock.mock_calls if str(c[1]) == SCHEDULE_URL]

    assert await async_setup_component(hass, "sensor", {"sensor": [config]})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("sensor.bus").state == STATE_UNKNOWN
    assert len(downloads()) == 1

    # Reported once, and not retried on every poll.
    await advance_time(hass, freezer, 61)
    assert len(downloads()) == 1
    await advance_time(hass, freezer, 3600)
    assert len(downloads()) == 2
    assert caplog.text.count("Static GTFS schedule unavailable: HTTP 500") == 1

    aioclient_mock.clear_requests()
    aioclient_mock.get(TRIP_URL, content=feed.SerializeToString())
    aioclient_mock.get(SCHEDULE_URL, content=make_schedule())
    await advance_time(hass, freezer, 3601)
    assert "Static GTFS schedule is available again" in caplog.text
    # Scheduled for 12:10 and two hours late; it is now 14:01.
    assert hass.states.get("sensor.bus").state == "8"
    assert downloads()[0][3] == {}

    # Kept for a day, then refreshed.
    await advance_time(hass, freezer, 3601)
    assert len(downloads()) == 1
    await advance_time(hass, freezer, 24 * 3600)
    assert len(downloads()) == 2


async def test_config_entry_with_a_schedule(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Departure subentries decide which stops are read."""
    feed = delay_feed(b={"stop_id": "B", "arrival": 0})
    aioclient_mock.get(TRIP_URL, content=feed.SerializeToString())
    aioclient_mock.get(SCHEDULE_URL, content=make_schedule())
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "trip_update_url": TRIP_URL,
            "static_gtfs_url": SCHEDULE_URL,
            "headers": {},
        },
        subentries_data=[
            ConfigSubentryData(
                data={"stopid": "B"},
                subentry_type="departure",
                title="Bus",
                unique_id="|B",
            )
        ],
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.states.get("sensor.bus").state == "10"
    assert entry.runtime_data.schedule == schedule("B")
