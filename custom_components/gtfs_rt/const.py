"""Constants for the GTFS-Realtime integration."""

from datetime import timedelta

DOMAIN = "gtfs_rt"

CONF_TRIP_UPDATE_URL = "trip_update_url"
CONF_VEHICLE_POSITION_URL = "vehicle_position_url"
CONF_SERVICE_ALERT_URL = "service_alert_url"
CONF_STATIC_GTFS_URL = "static_gtfs_url"
CONF_HEADERS = "headers"
# Legacy YAML shortcuts for a single auth header.
CONF_APIKEY = "apikey"
CONF_X_API_KEY = "x_api_key"
CONF_DEPARTURES = "departures"
CONF_STOP_ID = "stopid"
CONF_ROUTE = "route"
CONF_DIRECTION_ID = "direction_id"

SUBENTRY_TYPE_DEPARTURE = "departure"

DEFAULT_NAME = "Next Bus"
DEFAULT_ICON = "mdi:bus"
# Also the minimum: 0.1.0 throttled every feed to one request per minute.
DEFAULT_SCAN_INTERVAL = timedelta(seconds=60)
# How often "Due in" is recalculated from the last poll, as 0.1.0 did.
COUNTDOWN_INTERVAL = timedelta(seconds=30)
# Agencies publish a new schedule every few days to months.
SCHEDULE_REFRESH_INTERVAL = timedelta(days=1)
SCHEDULE_RETRY_INTERVAL = timedelta(hours=1)
TIME_STR_FORMAT = "%H:%M"
MAX_LISTED_DEPARTURES = 10

# State attribute names from 0.1.0, kept verbatim so templates and cards keep working.
ATTR_STOP_ID = "Stop ID"
ATTR_ROUTE = "Route"
ATTR_DUE_IN = "Due in"
ATTR_DUE_AT = "Due at"
ATTR_OCCUPANCY = "Occupancy"
ATTR_NEXT_UP = "Next bus"
ATTR_NEXT_UP_DUE_IN = "Next bus due in"
ATTR_NEXT_OCCUPANCY = "Next bus occupancy"
ATTR_DEPARTURES = "departures"
ATTR_DIRECTION_ID = "direction_id"
ATTR_OCCUPANCY_PERCENTAGE = "occupancy_percentage"
ATTR_CARRIAGES = "carriages"
ATTR_ALERTS = "alerts"
