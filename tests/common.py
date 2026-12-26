"""Helpers for building GTFS-realtime feeds in tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import io
from typing import Any
import zipfile

from freezegun.api import FrozenDateTimeFactory
from google.transit import gtfs_realtime_pb2
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from homeassistant.core import HomeAssistant

# 12:00 in New York, 17:00 UTC.
NOW = datetime(2026, 1, 15, 17, 0, tzinfo=UTC)

TRIP_URL = "https://transit.example.com/trip-updates.pb?key=SECRET"
VEHICLE_URL = "https://transit.example.com/vehicle-positions.pb?key=SECRET"
ALERT_URL = "https://transit.example.com/alerts.pb?key=SECRET"
SCHEDULE_URL = "https://files.example.org/gtfs.zip?key=SECRET"


def at(minutes: float) -> int:
    """Return the POSIX timestamp `minutes` after NOW."""
    return int((NOW + timedelta(minutes=minutes)).timestamp())


def make_feed() -> gtfs_realtime_pb2.FeedMessage:
    """Return an empty feed with a valid header."""
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.header.timestamp = at(0)
    return feed


def add_trip(
    feed: gtfs_realtime_pb2.FeedMessage,
    trip_id: str,
    route_id: str = "",
    *,
    stops: dict[str, float] | None = None,
    vehicle_id: str = "",
    direction_id: int | None = None,
) -> gtfs_realtime_pb2.TripUpdate:
    """Add a trip update; `stops` maps stop IDs to arrival minutes after NOW."""
    trip_update = feed.entity.add(id=f"trip-{trip_id}").trip_update
    trip_update.trip.trip_id = trip_id
    if route_id:
        trip_update.trip.route_id = route_id
    if direction_id is not None:
        trip_update.trip.direction_id = direction_id
    if vehicle_id:
        trip_update.vehicle.id = vehicle_id
    for stop_id, minutes in (stops or {}).items():
        trip_update.stop_time_update.add(stop_id=stop_id).arrival.time = at(minutes)
    return trip_update


def add_vehicle(
    feed: gtfs_realtime_pb2.FeedMessage,
    vehicle_id: str = "",
    *,
    trip_id: str = "",
    route_id: str = "",
    direction_id: int | None = None,
    position: tuple[float, float] | None = None,
    occupancy: str | None = None,
    occupancy_percentage: int | None = None,
    carriages: list[dict[str, Any]] | None = None,
) -> gtfs_realtime_pb2.VehiclePosition:
    """Add a vehicle position."""
    vehicle = feed.entity.add(id=f"vehicle-{vehicle_id or trip_id}").vehicle
    if vehicle_id:
        vehicle.vehicle.id = vehicle_id
    if trip_id:
        vehicle.trip.trip_id = trip_id
    if route_id:
        vehicle.trip.route_id = route_id
    if direction_id is not None:
        vehicle.trip.direction_id = direction_id
    if position:
        vehicle.position.latitude, vehicle.position.longitude = position
    if occupancy:
        vehicle.occupancy_status = (
            gtfs_realtime_pb2.VehiclePosition.OccupancyStatus.Value(occupancy)
        )
    if occupancy_percentage is not None:
        vehicle.occupancy_percentage = occupancy_percentage
    for carriage_data in carriages or ():
        carriage = vehicle.multi_carriage_details.add()
        if "id" in carriage_data:
            carriage.id = carriage_data["id"]
        if "label" in carriage_data:
            carriage.label = carriage_data["label"]
        if "carriage_sequence" in carriage_data:
            carriage.carriage_sequence = carriage_data["carriage_sequence"]
        if "occupancy" in carriage_data:
            carriage.occupancy_status = (
                gtfs_realtime_pb2.VehiclePosition.OccupancyStatus.Value(
                    carriage_data["occupancy"]
                )
            )
        if "occupancy_percentage" in carriage_data:
            carriage.occupancy_percentage = carriage_data["occupancy_percentage"]
    return vehicle


def standard_feeds() -> tuple[bytes, bytes]:
    """Return serialized trip and vehicle feeds used by most entity tests.

    Route 100 leaves stop 514 in 5 and 12 minutes; route 200 leaves in 3.
    Only the 5-minute bus reports a position and occupancy.
    """
    trips = make_feed()
    add_trip(trips, "t1", "100", stops={"514": 5}, vehicle_id="bus-1", direction_id=0)
    add_trip(trips, "t2", "100", stops={"514": 12})
    add_trip(trips, "t3", "200", stops={"514": 3})
    vehicles = make_feed()
    add_vehicle(
        vehicles,
        "bus-1",
        trip_id="t1",
        route_id="100",
        position=(40.75, -73.5),
        occupancy="MANY_SEATS_AVAILABLE",
    )
    return trips.SerializeToString(), vehicles.SerializeToString()


async def advance_time(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float
) -> None:
    """Move time forward and wait for any coordinator refresh it triggers.

    Scheduled refreshes run as background tasks, so they must be awaited
    explicitly.
    """
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


def make_schedule(**files: str) -> bytes:
    """Return a static GTFS zip; keyword arguments replace or add files.

    Trip `t` on route 100 is due at A, B and C at 12:05, 12:10 and 12:15 New
    York time, which is 5, 10 and 15 minutes after NOW.
    """
    contents = {
        "agency": "agency_name,agency_timezone\nExample,America/New_York\n",
        "trips": "route_id,service_id,trip_id,direction_id\n100,weekday,t,1\n",
        "stop_times": (
            "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
            "t,12:05:00,12:05:00,A,1\n"
            "t,12:10:00,12:11:00,B,2\n"
            "t,12:15:00,12:15:00,C,3\n"
        ),
        **files,
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in contents.items():
            archive.writestr(f"{name}.txt", content)
    return buffer.getvalue()


def add_alert(
    feed: gtfs_realtime_pb2.FeedMessage, header: str | None, informed: dict[str, Any]
) -> gtfs_realtime_pb2.Alert:
    """Add an alert with one informed entity."""
    alert = feed.entity.add(id=f"alert-{len(feed.entity)}").alert
    if header:
        alert.header_text.translation.add(text=header)
    alert.informed_entity.add(**informed)
    return alert
