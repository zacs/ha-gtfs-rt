"""Fetch and interpret GTFS-realtime feeds.

Nothing in this module imports Home Assistant. It is the part that decides
which transit systems work, so it is kept small, spec-driven and free of
per-agency special cases.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import aiohttp
from google.protobuf import json_format
from google.protobuf.message import DecodeError
from google.transit import gtfs_realtime_pb2

if TYPE_CHECKING:
    from .schedule import Schedule, ScheduledStop

# Some servers content-negotiate and return JSON or HTML unless asked for protobuf.
ACCEPT = "application/x-protobuf, application/octet-stream;q=0.9, */*;q=0.8"
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)

# Matched by name so older and newer bindings (which add enum values) both work.
_SKIPPED_TRIPS = frozenset({"CANCELED", "DELETED"})
_SKIPPED_STOPS = frozenset({"SKIPPED", "NO_DATA"})

_TripRelationship = gtfs_realtime_pb2.TripDescriptor.ScheduleRelationship
_StopRelationship = gtfs_realtime_pb2.TripUpdate.StopTimeUpdate.ScheduleRelationship
_OccupancyStatus = gtfs_realtime_pb2.VehiclePosition.OccupancyStatus

# Crowding levels on a 0..5 linear scale, used to summarize multi-carriage data.
_CROWDING_SCALE = {
    "EMPTY": 0,
    "MANY_SEATS_AVAILABLE": 1,
    "FEW_SEATS_AVAILABLE": 2,
    "STANDING_ROOM_ONLY": 3,
    "CRUSHED_STANDING_ROOM_ONLY": 4,
    "FULL": 5,
}
_CROWDING_BY_LEVEL = {level: name for name, level in _CROWDING_SCALE.items()}


class FeedError(Exception):
    """Base class for feed errors."""


class FeedFetchError(FeedError):
    """The feed could not be downloaded."""


class FeedAuthError(FeedError):
    """The server rejected the request's credentials."""


class InvalidFeedError(FeedError):
    """The response is not a GTFS-realtime feed."""


@dataclass(frozen=True, slots=True)
class CarriageOccupancy:
    """Occupancy details for a single carriage/railcar of a vehicle."""

    id: str | None = None
    label: str | None = None
    carriage_sequence: int | None = None
    occupancy: str | None = None
    occupancy_percentage: int | None = None


@dataclass(frozen=True, slots=True)
class Departure:
    """A predicted departure of one trip from one stop."""

    route_id: str
    trip_id: str
    time: datetime
    direction_id: int | None = None
    vehicle_id: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    occupancy: str | None = None
    occupancy_percentage: int | None = None
    carriages: tuple[CarriageOccupancy, ...] = ()


@dataclass(frozen=True, slots=True)
class _Vehicle:
    vehicle_id: str | None
    trip_id: str
    route_id: str
    direction_id: int | None
    latitude: float | None
    longitude: float | None
    occupancy: str | None
    occupancy_percentage: int | None
    carriages: tuple[CarriageOccupancy, ...]


async def async_fetch(
    session: aiohttp.ClientSession, url: str, headers: Mapping[str, str]
) -> bytes:
    """Download a feed and return the raw response body."""
    request_headers = dict(headers)
    if not any(key.lower() == "accept" for key in request_headers):
        request_headers["Accept"] = ACCEPT
    async with request(session, url, request_headers, REQUEST_TIMEOUT) as response:
        return await response.read()


@asynccontextmanager
async def request(
    session: aiohttp.ClientSession,
    url: str,
    headers: Mapping[str, str],
    client_timeout: aiohttp.ClientTimeout,
) -> AsyncIterator[aiohttp.ClientResponse]:
    """Request a URL, turning any failure into a FeedError."""
    try:
        async with session.get(
            url, headers=headers, timeout=client_timeout
        ) as response:
            # Messages deliberately leave out the URL: it often contains an API key.
            if response.status in (401, 403):
                raise FeedAuthError(f"HTTP {response.status}")
            if response.status >= 400:
                raise FeedFetchError(f"HTTP {response.status}")
            yield response
    except TimeoutError as err:
        raise FeedFetchError("request timed out") from err
    except aiohttp.ClientConnectionError as err:
        # Connection errors only name the host; other client errors (redirects,
        # invalid URLs, HTTP errors) embed the full URL in their message.
        raise FeedFetchError(f"{type(err).__name__}: {err}") from err
    except aiohttp.ClientResponseError as err:
        raise FeedFetchError(f"{type(err).__name__} (HTTP {err.status})") from err
    except aiohttp.ClientError as err:
        raise FeedFetchError(type(err).__name__) from err


def parse_feed(content: bytes) -> gtfs_realtime_pb2.FeedMessage:
    """Parse a protobuf (or JSON) GTFS-realtime feed."""
    feed = gtfs_realtime_pb2.FeedMessage()
    try:
        feed.ParseFromString(content)
    except DecodeError as err:
        # Only fall back to JSON after binary fails: a binary feed starts with
        # 0x0A ("\n") and can be followed by "{", so sniffing would misfire.
        if content.lstrip()[:1] != b"{":
            raise InvalidFeedError(_describe(content)) from err
        feed = gtfs_realtime_pb2.FeedMessage()
        try:
            json_format.Parse(content, feed, ignore_unknown_fields=True)
        except (json_format.ParseError, UnicodeDecodeError) as json_err:
            raise InvalidFeedError(_describe(content)) from json_err
    if not feed.HasField("header") and not feed.entity:
        raise InvalidFeedError(_describe(content))
    return feed


def build_departures(
    trip_feed: gtfs_realtime_pb2.FeedMessage,
    vehicle_feed: gtfs_realtime_pb2.FeedMessage | None,
    now: datetime,
    schedule: Schedule | None = None,
) -> dict[str, list[Departure]]:
    """Index upcoming departures by stop ID, soonest first.

    The static schedule is only needed for what the feed leaves out: times,
    when it publishes just delays, and routes and directions.
    """
    vehicles = _VehicleIndex(vehicle_feed)
    now_ts = now.timestamp()
    departures: defaultdict[str, list[Departure]] = defaultdict(list)

    for entity in trip_feed.entity:
        if entity.is_deleted or not entity.HasField("trip_update"):
            continue
        trip_update = entity.trip_update
        trip = trip_update.trip
        if enum_name(_TripRelationship, trip.schedule_relationship) in _SKIPPED_TRIPS:
            continue

        # The named vehicle wins only if it is on this trip: it may still be
        # finishing another one, or several vehicles may share this trip_id.
        named_vehicle = vehicles.for_vehicle_id(trip_update.vehicle.id)
        if named_vehicle and trip.trip_id and named_vehicle.trip_id == trip.trip_id:
            trip_vehicle: _Vehicle | None = named_vehicle
        else:
            trip_vehicle = vehicles.for_trip(trip)
        vehicle = trip_vehicle or named_vehicle
        # route_id and direction_id are optional when trip_id is set. Only a
        # position reported for this same trip says which route/direction it is;
        # the vehicle may still be finishing a different trip.
        scheduled = schedule.trips.get(trip.trip_id) if schedule else None
        route_id = (
            trip.route_id
            or (trip_vehicle.route_id if trip_vehicle else "")
            or (scheduled.route_id if scheduled else "")
        )
        direction_id = trip.direction_id if trip.HasField("direction_id") else None
        if direction_id is None and trip_vehicle:
            direction_id = trip_vehicle.direction_id
        if direction_id is None and scheduled:
            direction_id = scheduled.direction_id
        vehicle_id = trip_update.vehicle.id or (vehicle.vehicle_id if vehicle else None)

        times = list(_published_times(trip_update, now_ts))
        if schedule:
            times.extend(_scheduled_times(trip_update, schedule, now))
        for stop_id, timestamp in times:
            if (when := to_datetime(timestamp)) is None:
                continue
            departures[stop_id].append(
                Departure(
                    route_id=route_id,
                    trip_id=trip.trip_id,
                    time=when,
                    direction_id=direction_id,
                    vehicle_id=vehicle_id,
                    latitude=vehicle.latitude if vehicle else None,
                    longitude=vehicle.longitude if vehicle else None,
                    occupancy=vehicle.occupancy if vehicle else None,
                    occupancy_percentage=(
                        vehicle.occupancy_percentage if vehicle else None
                    ),
                    carriages=vehicle.carriages if vehicle else (),
                )
            )

    for stop_departures in departures.values():
        stop_departures.sort(key=lambda departure: departure.time)
    return dict(departures)


def _published_times(
    trip_update: gtfs_realtime_pb2.TripUpdate, now_ts: float
) -> Iterator[tuple[str, int]]:
    """Yield the stops, and times still to come, that the feed gives directly."""
    for update in trip_update.stop_time_update:
        if not update.stop_id or _is_skipped(update):
            continue
        if (timestamp := _next_event_time(update, now_ts)) is not None:
            yield update.stop_id, timestamp


def _scheduled_times(
    trip_update: gtfs_realtime_pb2.TripUpdate, schedule: Schedule, now: datetime
) -> Iterator[tuple[str, int]]:
    """Yield the stops and times that need the schedule to work out."""
    trip = trip_update.trip
    scheduled = schedule.trips.get(trip.trip_id)
    # Added and duplicated trips don't run at their scheduled times.
    if (
        scheduled is None
        or enum_name(_TripRelationship, trip.schedule_relationship) != "SCHEDULED"
    ):
        return
    now_ts = now.timestamp()
    for stop in scheduled.stops:
        update = _update_for(trip_update, stop)
        if update is not None and _has_time(update):
            # Already yielded, unless the feed only identifies stops by sequence.
            timestamp = _next_event_time(update, now_ts)
            if not update.stop_id and not _is_skipped(update) and timestamp:
                yield stop.stop_id, timestamp
            continue
        delays = _delays_at(trip_update, stop, update)
        if delays is None:
            continue
        for seconds, delay in zip((stop.arrival, stop.departure), delays, strict=True):
            timestamp = int(schedule.timestamp(seconds, trip.start_date, now)) + delay
            if timestamp > now_ts:
                yield stop.stop_id, timestamp
                break


def _update_for(
    trip_update: gtfs_realtime_pb2.TripUpdate, stop: ScheduledStop
) -> gtfs_realtime_pb2.TripUpdate.StopTimeUpdate | None:
    update: gtfs_realtime_pb2.TripUpdate.StopTimeUpdate
    for update in trip_update.stop_time_update:
        if (
            update.stop_sequence == stop.sequence
            if update.HasField("stop_sequence")
            else update.stop_id == stop.stop_id
        ):
            return update
    return None


def _delays_at(
    trip_update: gtfs_realtime_pb2.TripUpdate,
    stop: ScheduledStop,
    update: gtfs_realtime_pb2.TripUpdate.StopTimeUpdate | None,
) -> tuple[int, int] | None:
    """Return the arrival and departure delay at a stop, or None if unknown."""
    if update is not None:
        if _is_skipped(update):
            return None
        arrival, departure = update.arrival, update.departure
        if arrival.HasField("delay") or departure.HasField("delay"):
            return (
                (arrival if arrival.HasField("delay") else departure).delay,
                (departure if departure.HasField("delay") else arrival).delay,
            )
    # A delay carries over to the stops after it until the next update. Skipped
    # stops don't change it, but "no data" does.
    delay = trip_update.delay if trip_update.HasField("delay") else None
    for earlier in trip_update.stop_time_update:
        if (
            not earlier.HasField("stop_sequence")
            or earlier.stop_sequence >= stop.sequence
        ):
            continue
        relationship = enum_name(_StopRelationship, earlier.schedule_relationship)
        if relationship == "NO_DATA":
            delay = None
        elif relationship != "SKIPPED":
            delays = [
                event.delay
                for event in (earlier.arrival, earlier.departure)
                if event.HasField("delay")
            ]
            if delays:
                delay = delays[-1]
            elif _has_time(earlier):
                # How late that is would take the schedule for that stop too.
                delay = None
    return None if delay is None else (delay, delay)


def _is_skipped(update: gtfs_realtime_pb2.TripUpdate.StopTimeUpdate) -> bool:
    return enum_name(_StopRelationship, update.schedule_relationship) in _SKIPPED_STOPS


def _has_time(update: gtfs_realtime_pb2.TripUpdate.StopTimeUpdate) -> bool:
    return bool(update.arrival.HasField("time") or update.departure.HasField("time"))


def _next_event_time(
    update: gtfs_realtime_pb2.TripUpdate.StopTimeUpdate, now_ts: float
) -> int | None:
    """Return the arrival time, or the departure time if the vehicle already arrived.

    Either event is optional in the spec; arrival is preferred so existing
    sensors keep counting down to the same moment.
    """
    for event in (update.arrival, update.departure):
        if event.HasField("time") and event.time > now_ts:
            return int(event.time)
    return None


class _VehicleIndex:
    """Vehicle positions, looked up by vehicle ID or by trip."""

    def __init__(self, feed: gtfs_realtime_pb2.FeedMessage | None) -> None:
        self._by_vehicle_id: dict[str, _Vehicle] = {}
        self._by_trip: dict[tuple[str, str, str], _Vehicle] = {}
        # None marks a trip_id that several vehicles run at once, which the
        # spec allows for frequency-based trips (told apart by start time).
        self._by_trip_id: dict[str, _Vehicle | None] = {}
        for entity in feed.entity if feed else ():
            if entity.is_deleted or not entity.HasField("vehicle"):
                continue
            self._add(entity.vehicle)

    def _add(self, position: gtfs_realtime_pb2.VehiclePosition) -> None:
        has_fix = position.HasField("position")
        carriages = _parse_carriages(position)
        occupancy: str | None = None
        if position.HasField("occupancy_status"):
            occupancy = enum_name(_OccupancyStatus, position.occupancy_status) or None
        if occupancy in (None, "NO_DATA_AVAILABLE"):
            aggregated = _aggregate_occupancy_status(carriages)
            if aggregated is not None:
                occupancy = aggregated
        occupancy_percentage: int | None = None
        if position.HasField("occupancy_percentage"):
            occupancy_percentage = int(position.occupancy_percentage)
        elif carriages:
            occupancy_percentage = _aggregate_occupancy_percentage(carriages)
        direction_id = (
            int(position.trip.direction_id)
            if position.trip.HasField("direction_id")
            else None
        )
        vehicle = _Vehicle(
            vehicle_id=position.vehicle.id or None,
            trip_id=position.trip.trip_id,
            route_id=position.trip.route_id,
            direction_id=direction_id,
            latitude=position.position.latitude if has_fix else None,
            longitude=position.position.longitude if has_fix else None,
            occupancy=occupancy,
            occupancy_percentage=occupancy_percentage,
            carriages=carriages,
        )
        if vehicle.vehicle_id:
            self._by_vehicle_id[vehicle.vehicle_id] = vehicle
        if trip_id := position.trip.trip_id:
            self._by_trip[_trip_key(position.trip)] = vehicle
            existing = self._by_trip_id.get(trip_id, vehicle)
            self._by_trip_id[trip_id] = vehicle if existing == vehicle else None

    def for_vehicle_id(self, vehicle_id: str) -> _Vehicle | None:
        return self._by_vehicle_id.get(vehicle_id) if vehicle_id else None

    def for_trip(self, trip: gtfs_realtime_pb2.TripDescriptor) -> _Vehicle | None:
        if not trip.trip_id:
            return None
        return self._by_trip.get(_trip_key(trip)) or self._by_trip_id.get(trip.trip_id)


def _trip_key(trip: gtfs_realtime_pb2.TripDescriptor) -> tuple[str, str, str]:
    return (trip.trip_id, trip.start_date, trip.start_time)


def _parse_carriages(
    position: gtfs_realtime_pb2.VehiclePosition,
) -> tuple[CarriageOccupancy, ...]:
    """Parse per-carriage occupancy details, sorted by sequence when provided."""
    if not position.multi_carriage_details:
        return ()
    carriages = [
        CarriageOccupancy(
            id=carriage.id or None,
            label=carriage.label or None,
            carriage_sequence=(
                int(carriage.carriage_sequence)
                if carriage.HasField("carriage_sequence")
                else None
            ),
            occupancy=(
                enum_name(_OccupancyStatus, carriage.occupancy_status) or None
                if carriage.HasField("occupancy_status")
                else None
            ),
            occupancy_percentage=(
                int(carriage.occupancy_percentage)
                if carriage.HasField("occupancy_percentage")
                and carriage.occupancy_percentage >= 0
                else None
            ),
        )
        for carriage in position.multi_carriage_details
    ]
    if any(carriage.carriage_sequence is not None for carriage in carriages):
        carriages.sort(
            key=lambda c: (
                c.carriage_sequence is None,
                c.carriage_sequence if c.carriage_sequence is not None else 0,
            )
        )
    return tuple(carriages)


def _aggregate_occupancy_status(
    carriages: tuple[CarriageOccupancy, ...],
) -> str | None:
    """Summarize per-carriage occupancy into a single vehicle-level status."""
    statuses = [
        c.occupancy
        for c in carriages
        if c.occupancy is not None and c.occupancy != "NO_DATA_AVAILABLE"
    ]
    if not statuses:
        return None
    levels = [
        _CROWDING_SCALE[status] for status in statuses if status in _CROWDING_SCALE
    ]
    if levels:
        return _CROWDING_BY_LEVEL[round(sum(levels) / len(levels))]
    return statuses[0]


def _aggregate_occupancy_percentage(
    carriages: tuple[CarriageOccupancy, ...],
) -> int | None:
    """Average per-carriage occupancy percentages when available."""
    percentages = [
        c.occupancy_percentage for c in carriages if c.occupancy_percentage is not None
    ]
    if not percentages:
        return None
    return round(sum(percentages) / len(percentages))


def to_datetime(timestamp: int) -> datetime | None:
    """Convert a POSIX timestamp; None if out of range (e.g. in milliseconds)."""
    try:
        return datetime.fromtimestamp(timestamp, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def enum_name(enum: Any, value: int) -> str:
    """Return the name of an enum value, or an empty string if it is unknown."""
    try:
        return str(enum.Name(value))
    except ValueError:
        return ""


def _describe(content: bytes) -> str:
    """Explain why a response is not a GTFS-realtime feed."""
    head = content.lstrip()[:64]
    if not head:
        return "the server returned an empty response"
    if head.startswith(b"PK"):
        return (
            "the server returned a ZIP file; this looks like a static GTFS "
            "schedule rather than a GTFS-realtime feed"
        )
    if head.startswith(b"<"):
        return (
            "the server returned an HTML or XML page instead of a feed; "
            "check the URL and credentials"
        )
    if head.startswith(b"{"):
        return "the server returned JSON that is not a GTFS-realtime feed"
    if all(32 <= byte < 127 or byte in b"\t\r\n" for byte in head):
        return (
            "the server returned text instead of binary protobuf; remove any "
            "debug or text-format option from the URL"
        )
    return "the response could not be parsed as a GTFS-realtime feed"
