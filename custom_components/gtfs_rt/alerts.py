"""Read GTFS-realtime service alerts and find the ones for a departure.

Like feed.py, this module doesn't import Home Assistant.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from google.transit import gtfs_realtime_pb2

from .feed import Departure, enum_name, to_datetime

if TYPE_CHECKING:
    from .schedule import Schedule

_Alert = gtfs_realtime_pb2.Alert


@dataclass(frozen=True, slots=True)
class Selector:
    """What an alert applies to; every field that is set has to match."""

    route_id: str = ""
    stop_id: str = ""
    trip_id: str = ""
    direction_id: int | None = None


@dataclass(frozen=True, slots=True)
class Alert:
    """A service alert that is active now."""

    header: str | None
    description: str | None
    url: str | None
    cause: str | None
    effect: str | None
    until: datetime | None
    selectors: frozenset[Selector]


def build_alerts(
    feed: gtfs_realtime_pb2.FeedMessage, now: datetime, language: str
) -> list[Alert]:
    """Return the active alerts, with texts in `language` if available."""
    alerts = []
    for entity in feed.entity:
        if entity.is_deleted or not entity.HasField("alert"):
            continue
        alert = entity.alert
        period = _active_period(alert, now.timestamp())
        if period is None:
            continue
        alerts.append(
            Alert(
                header=_text(alert.header_text, language),
                description=_text(alert.description_text, language),
                url=_text(alert.url, language),
                cause=(
                    enum_name(_Alert.Cause, alert.cause) or None
                    if alert.HasField("cause")
                    else None
                ),
                effect=(
                    enum_name(_Alert.Effect, alert.effect) or None
                    if alert.HasField("effect")
                    else None
                ),
                until=to_datetime(period.end) if period.end else None,
                selectors=frozenset(_selectors(alert.informed_entity)),
            )
        )
    return alerts


def matching_alerts(
    alerts: Iterable[Alert],
    *,
    stop_id: str,
    route_id: str | None,
    direction_id: int | None,
    departures: Collection[Departure],
    schedule: Schedule | None,
) -> list[Alert]:
    """Return the alerts for a stop, optionally limited to a route and direction.

    The static schedule is needed for alerts about the station a stop is part of.
    """
    stop_ids = {stop_id}
    directions: Collection[int] = ()
    if schedule:
        if station := schedule.stations.get(stop_id):
            stop_ids.add(station)
        directions = schedule.directions.get(stop_id, ())
    if direction_id is not None:
        directions = (direction_id,)
    route_ids = {route_id} if route_id else {d.route_id for d in departures}
    trip_ids = {d.trip_id for d in departures}

    def matches(selector: Selector) -> bool:
        if selector.stop_id and selector.stop_id not in stop_ids:
            return False
        if selector.trip_id and selector.trip_id not in trip_ids:
            return False
        # Without a configured route, any route at an affected stop counts.
        if (
            selector.route_id
            and selector.route_id not in route_ids
            and (route_id or not selector.stop_id)
        ):
            return False
        return (
            selector.direction_id is None
            or not directions
            or selector.direction_id in directions
        )

    return [alert for alert in alerts if any(map(matches, alert.selectors))]


def _active_period(
    alert: gtfs_realtime_pb2.Alert, now_ts: float
) -> gtfs_realtime_pb2.TimeRange | None:
    """Return the period that includes now; without any, an alert is always active."""
    if not alert.active_period:
        return gtfs_realtime_pb2.TimeRange()
    period: gtfs_realtime_pb2.TimeRange
    for period in alert.active_period:
        if period.start <= now_ts and (not period.end or now_ts < period.end):
            return period
    return None


def _selectors(
    entities: Iterable[gtfs_realtime_pb2.EntitySelector],
) -> Iterable[Selector]:
    for entity in entities:
        selector = Selector(
            route_id=entity.route_id or entity.trip.route_id,
            stop_id=entity.stop_id,
            trip_id=entity.trip.trip_id,
            direction_id=(
                entity.direction_id if entity.HasField("direction_id") else None
            ),
        )
        # One that only names a mode (all buses) could be about anything here;
        # one that only names an agency applies to every departure.
        if selector != Selector() or (
            entity.agency_id and not entity.HasField("route_type")
        ):
            yield selector


def _text(text: gtfs_realtime_pb2.TranslatedString, language: str) -> str | None:
    """Return the best translation: same language, no language given, or the first."""
    # NYC adds an HTML version of each text, tagged "en-html".
    translations = [
        translation
        for translation in text.translation
        if not translation.language.lower().endswith("-html")
    ] or list(text.translation)
    if not translations:
        return None

    wanted = language.lower()

    def rank(translation: gtfs_realtime_pb2.TranslatedString.Translation) -> int:
        tag = translation.language.lower()
        if tag == wanted:
            return 0
        if tag.split("-")[0] == wanted.split("-")[0]:
            return 1
        return 2 if not tag else 3

    return str(min(translations, key=rank).text)
