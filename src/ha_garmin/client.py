"""Client for Garmin Connect API."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import numbers
import re
import time
from datetime import UTC, date, datetime, timedelta, tzinfo
from datetime import timezone as fixed_timezone
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote, unquote, urlsplit
from xml.etree import ElementTree
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .const import (
    ACTIVITIES_URL,
    ACTIVITY_CREATE_URL,
    ACTIVITY_DETAILS_URL,
    ACTIVITY_DOWNLOAD_URL,
    ACTIVITY_EXPORT_URL,
    ADAPTIVE_TRAINING_PLAN_URL,
    ADAPTIVE_WORKOUT_URL,
    ANIMAL_URL,
    BADGES_URL,
    BLOOD_PRESSURE_SET_URL,
    BLOOD_PRESSURE_URL,
    BODY_COMPOSITION_URL,
    CALENDAR_EVENTS_URL,
    CALENDAR_URL,
    COURSE_IMPORT_URL,
    COURSE_URL,
    DAILY_EVENTS_URL,
    DAILY_HEART_RATE_URL,
    DAILY_STEPS_URL,
    DAILY_STRESS_URL,
    DEFAULT_HEADERS,
    DEVICE_LAST_USED_URL,
    DEVICE_SOLAR_URL,
    DEVICES_URL,
    ENDURANCE_SCORE_URL,
    FITNESS_AGE_URL,
    GARMIN_CONNECT_API,
    GEAR_BASE_URL,
    GEAR_DEFAULTS_URL,
    GEAR_LINK_URL,
    GOALS_URL,
    GRAPHQL_URL,
    HILL_SCORE_URL,
    HRV_URL,
    HYDRATION_LOG_URL,
    HYDRATION_URL,
    LACTATE_THRESHOLD_URL,
    LIFETIME_TOTALS_URL,
    MENSTRUAL_CALENDAR_URL,
    MENSTRUAL_URL,
    NUTRITION_LOGS_URL,
    NUTRITION_QUICK_ADD_URL,
    POWER_TO_WEIGHT_URL,
    SENSORS_URL,
    SLEEP_URL,
    TRAINING_PLANS_URL,
    TRAINING_READINESS_URL,
    TRAINING_STATUS_URL,
    UPLOAD_URL,
    USER_PROFILE_URL,
    USER_SETTINGS_URL,
    USER_SUMMARY_URL,
    WEIGHT_LATEST_URL,
    WORKOUT_SCHEDULE_URL,
    WORKOUT_URL,
    WORKOUTS_URL,
)
from .exceptions import (
    GarminAPIError,
    GarminAuthError,
    GarminConnectError,
    GarminConnectionError,
    GarminRateLimitError,
)
from .http import ApiTransport, HttpResponse
from .models import UserProfile

if TYPE_CHECKING:
    import aiohttp

    from .auth import GarminAuth


def _parse_connect_iq_value(raw: Any, precision: Any) -> Any:
    """Turn a Connect IQ measurement value into a number when it is one.

    Garmin sends every value as a string ("491.0", "FIT-RW-"); numbers
    are rounded to the field's declared precision.
    """
    if raw is None:
        return None
    text = str(raw).strip()
    try:
        number = float(text)
    except ValueError:
        return text
    if isinstance(precision, int) and precision >= 0:
        number = round(number, precision)
    return int(number) if number.is_integer() else number


def _merge_connect_iq_fields(
    measurements: list[Any] | None, display_info: list[Any] | None
) -> list[dict[str, Any]]:
    """Join Connect IQ values with the field definitions of their app.

    ``connectIQMeasurements`` (activity summary) carries app id, developer
    field number and a string value. ``connectIQDisplayInfo`` carries, per
    app, the field definitions (label/unit keys, precision, sort order)
    and the strings those keys resolve to. A value whose definition is
    missing is kept with a generic field name rather than dropped.
    """
    apps: dict[str, str] = {}
    definitions: dict[tuple[str, int], dict[str, Any]] = {}
    for app in display_info or []:
        if not isinstance(app, dict):
            continue
        app_id = app.get("appId") or app.get("appID")
        if not app_id:
            continue
        apps[app_id] = app.get("name") or app_id
        contributions = app.get("fitContributionsJSON") or {}
        if isinstance(contributions, str):
            try:
                contributions = json.loads(contributions)
            except ValueError:
                contributions = {}
        strings = (contributions.get("strings") or {}).get("default") or {}
        for datafield in contributions.get("datafields") or []:
            if not isinstance(datafield, dict) or datafield.get("id") is None:
                continue
            label_key = datafield.get("label-key") or ""
            unit_key = datafield.get("unit-label-key") or ""
            definitions[(app_id, int(datafield["id"]))] = {
                "field": strings.get(label_key) or label_key or None,
                "unit": (strings.get(unit_key) or "").strip() or None,
                "precision": datafield.get("precision"),
                "sort": datafield.get("sort-order"),
            }

    fields: list[tuple[Any, dict[str, Any]]] = []
    for measurement in measurements or []:
        if not isinstance(measurement, dict):
            continue
        app_id = measurement.get("appID") or measurement.get("appId")
        number = measurement.get("developerFieldNumber")
        if not app_id or number is None:
            continue
        number = int(number)
        definition = definitions.get((app_id, number), {})
        fields.append(
            (
                (apps.get(app_id, app_id), definition.get("sort") or number),
                {
                    "app": apps.get(app_id, app_id),
                    "field": definition.get("field") or f"field_{number}",
                    "value": _parse_connect_iq_value(
                        measurement.get("value"), definition.get("precision")
                    ),
                    "unit": definition.get("unit"),
                    "developerFieldNumber": number,
                },
            )
        )
    return [field for _, field in sorted(fields, key=lambda item: item[0])]


class _PerActivityCache:
    """Cache one per-activity lookup for the current last activity.

    An empty result is retried on the next ``empty_retry_limit`` polls
    before it is cached too: Garmin's backend can take a poll or two to
    propagate per-activity data after an upload, but an activity that
    genuinely has none must not cost an extra API call on every poll.

    Locked end-to-end so an overlapping caller (two coordinator refreshes
    in flight) sees the finished result instead of re-fetching, where a
    transient failure on the second call could overwrite a good result.
    """

    def __init__(self, empty_retry_limit: int) -> None:
        self._empty_retry_limit = empty_retry_limit
        self._lock = asyncio.Lock()
        # (activity_id, value, consecutive_empty_polls)
        self._entry: tuple[int, Any, int] | None = None

    async def get(self, activity_id: int, fetch: Any) -> Any:
        """Return the cached value for ``activity_id`` or fetch and cache it."""
        async with self._lock:
            empty_polls = 0
            if self._entry is not None and self._entry[0] == activity_id:
                _, value, empty_polls = self._entry
                if value or empty_polls >= self._empty_retry_limit:
                    return value
            value = await fetch(activity_id)
            self._entry = (activity_id, value, 0 if value else empty_polls + 1)
            return value


def _validate_positive_int(value: Any, name: str) -> int:
    """Validate a positive integer ID and return it as an int for a URL path.

    Accepts ints, whole-number floats (``123.0``) and integer strings
    (``"123"``). Rejects bools and values such as ``1.9`` that ``int()``
    would silently truncate. Callers must use the returned value, so the
    URL gets the clean integer rather than the raw argument.
    """
    error = f"{name} must be a positive integer, got {value!r}"
    if isinstance(value, bool):
        raise ValueError(error)
    if isinstance(value, numbers.Integral):
        validated = int(value)
    elif isinstance(value, float):
        if not value.is_integer():
            raise ValueError(error)
        validated = int(value)
    elif isinstance(value, str):
        try:
            validated = int(value.strip())
        except ValueError as e:
            raise ValueError(error) from e
    else:
        raise ValueError(error)
    if validated <= 0:
        raise ValueError(error)
    return validated


def _validate_dog_ids(dog_ids: Any, *, allow_empty: bool = False) -> list[int]:
    """Validate a list of dog profile IDs and return it as a list of ints."""
    if not isinstance(dog_ids, list | tuple) or (not dog_ids and not allow_empty):
        needs = "" if allow_empty else " with at least one id"
        raise ValueError(
            f"dog_ids must be a positive integer list{needs}, got {dog_ids!r}"
        )
    return [_validate_positive_int(dog_id, "dog_ids") for dog_id in dog_ids]


def _validate_uuid(value: str, name: str) -> str:
    """Validate a value is a UUID-like string suitable for a URL path segment."""
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a UUID string, got {value!r}")
    value = value.strip()
    # Allow standard UUID forms and Garmin's typical 32-char hex UUIDs.
    normalized = value.replace("-", "")
    if len(normalized) != 32 or not all(
        c in "0123456789abcdefABCDEF" for c in normalized
    ):
        raise ValueError(f"{name} must be a valid UUID, got {value!r}")
    return value


_GEAR_ACTIVITY_TYPE_NAMES = {
    1: "running",
    2: "cycling",
    3: "walking",
    4: "hiking",
    5: "swimming",
    6: "gym",
    7: "yoga",
    9: "other",
}


def _dashed_uuid(value: str) -> str:
    """Return a 32-hex-digit uuid in the dashed form gear v2 expects."""
    n = value.replace("-", "").lower()
    return f"{n[:8]}-{n[8:12]}-{n[12:16]}-{n[16:20]}-{n[20:]}"


def _undashed_uuid(value: str) -> str:
    """Return the legacy undashed uuid form (stable entity identifiers)."""
    return value.replace("-", "").lower()


def _assert_safe_url(url: str) -> None:
    """Reject path traversal in a request URL (defense-in-depth).

    requests percent-decodes unreserved characters (e.g. %2e -> .) after
    validation, so check the decoded form. Segment-wise: only a full ".."
    segment is traversal; names containing dots (e.g. "first..last") stay
    valid.
    """
    decoded_path = unquote(urlsplit(url).path)
    if any(segment == ".." for segment in decoded_path.split("/")):
        raise ValueError(f"Invalid API URL: {url!r}")


_MAX_COURSE_GPX_BYTES = 10 * 1024 * 1024


def _xml_local_name(tag: str) -> str:
    """Return an XML tag's local name without its namespace."""
    return tag.rsplit("}", 1)[-1]


def _validate_course_gpx(data: bytes) -> bytes:
    """Require bounded GPX bytes with usable track geometry."""
    if len(data) > _MAX_COURSE_GPX_BYTES:
        raise ValueError("Course GPX must be 10 MiB or smaller")
    upper = data.upper()
    if b"\x00" in upper or b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
        raise ValueError("Course GPX must not contain a DTD or entity declaration")
    try:
        root = ElementTree.fromstring(data)
    except (ElementTree.ParseError, LookupError, ValueError) as err:
        raise ValueError("Course GPX is not well-formed XML") from err
    if _xml_local_name(root.tag) != "gpx":
        raise ValueError("Course file root must be GPX")

    found_segment = False
    for track in root:
        if _xml_local_name(track.tag) != "trk":
            continue
        for segment in track:
            if _xml_local_name(segment.tag) != "trkseg":
                continue
            points = [
                point for point in segment if _xml_local_name(point.tag) == "trkpt"
            ]
            for point in points:
                try:
                    latitude = float(point.attrib["lat"])
                    longitude = float(point.attrib["lon"])
                except (KeyError, TypeError, ValueError) as err:
                    raise ValueError(
                        "Course GPX track points require numeric latitude and longitude"
                    ) from err
                if not (
                    math.isfinite(latitude)
                    and math.isfinite(longitude)
                    and -90 <= latitude <= 90
                    and -180 <= longitude <= 180
                ):
                    raise ValueError("Course GPX track point coordinates are invalid")
            if len(points) >= 2:
                found_segment = True
    if not found_segment:
        raise ValueError(
            "Course GPX requires a track segment with at least two track points"
        )
    return data


def _validate_course_geo_points(value: Any) -> list[dict[str, Any]]:
    """Validate the point array returned by Garmin's GPX parser."""
    if not isinstance(value, list) or len(value) < 2:
        raise GarminAPIError("Course GPX parse returned fewer than two points")
    for point in value:
        if not isinstance(point, dict):
            raise GarminAPIError("Course GPX parse returned an invalid geo point")
        latitude = point.get("latitude")
        longitude = point.get("longitude")
        if (
            isinstance(latitude, bool)
            or isinstance(longitude, bool)
            or not isinstance(latitude, numbers.Real)
            or not isinstance(longitude, numbers.Real)
            or not math.isfinite(float(latitude))
            or not math.isfinite(float(longitude))
            or not -90 <= float(latitude) <= 90
            or not -180 <= float(longitude) <= 180
        ):
            raise GarminAPIError("Course GPX parse returned invalid coordinates")
    return value


def _sanitize_filename(name: str) -> str:
    """Strip characters that could break out of a multipart header value."""
    return re.sub(r'[\r\n"\\]', "_", name)


def _upload_messages(result: dict[str, Any], *keys: str) -> list[str]:
    """Collect the message texts from an upload's detailedImportResult lists."""
    return [
        content
        for key in keys
        for entry in result.get(key) or []
        for msg in entry.get("messages") or []
        if isinstance(content := msg.get("content"), str)
    ]


_LOGGER = logging.getLogger(__name__)

# Essential keys to keep when trimming activity data
# This reduces ~3KB per activity to ~500 bytes
ACTIVITY_ESSENTIAL_KEYS = {
    # Identity
    "activityId",
    "activityName",
    # Time
    "startTimeLocal",
    "startTimeGMT",
    "duration",
    "movingDuration",
    "elapsedDuration",
    # Distance/Speed
    "distance",
    "averageSpeed",
    "maxSpeed",
    # Location
    "locationName",
    "startLatitude",
    "startLongitude",
    "endLatitude",
    "endLongitude",
    # Heart Rate
    "averageHR",
    "maxHR",
    # Stats
    "calories",
    "steps",
    "elevationGain",
    "elevationLoss",
    # Cadence (running uses steps/min fields; cycling uses averageCadence/maxCadence in RPM)
    "averageRunningCadenceInStepsPerMinute",
    "maxRunningCadenceInStepsPerMinute",
    "averageCadence",
    "maxCadence",
    "averageBikeCadence",
    "maxBikeCadence",
    # Power
    "avgPower",
    "maxPower",
    "normPower",
    # Type (simplified)
    "activityType",
    # Polyline/GPS (for map display)
    "hasPolyline",
    # Connect IQ data fields, merged in fetch_activity_data
    "connectIQFields",
    "polyline",
    # VO2Max (from activity record)
    "vO2MaxValue",
    # Training effect
    "aerobicTrainingEffect",
    "anaerobicTrainingEffect",
    "trainingEffectLabel",
    "activityTrainingLoad",
    "aerobicTrainingEffectMessage",
    "anaerobicTrainingEffectMessage",
    # Intensity minutes
    "moderateIntensityMinutes",
    "vigorousIntensityMinutes",
    # HR zones
    "hrTimeInZone_1",
    "hrTimeInZone_2",
    "hrTimeInZone_3",
    "hrTimeInZone_4",
    "hrTimeInZone_5",
    # Power zones
    "powerTimeInZone_1",
    "powerTimeInZone_2",
    "powerTimeInZone_3",
    "powerTimeInZone_4",
    "powerTimeInZone_5",
    # Running dynamics (Garmin Running Dynamics Pod / compatible watches)
    "avgStrideLength",
    "avgVerticalRatio",
    "avgGroundContactTime",
    "avgVerticalOscillation",
    # Strength training
    "totalSets",
    "activeSets",
    "totalReps",
    "totalVolume",
    # E-bike (ANT+ LEV, e.g. via Edge devices)
    "eBikeBatteryRemaining",
    "eBikeBatteryUsage",
    "eBikeMaxAssistModes",
    # Dogs attached to the activity (absent when it never had one)
    "hasDog",
    "dogProfileIds",
}

# E-bike fields only appear in the per-activity summary endpoint response,
# not in the activities list response; merged in fetch_activity_data.
EBIKE_ACTIVITY_KEYS = (
    "eBikeBatteryRemaining",
    "eBikeBatteryUsage",
    "eBikeMaxAssistModes",
)
CYCLING_SUMMARY_KEYS = (
    "averageBikeCadence",
    "maxBikeCadence",
)

# Device registration payload is ~150 keys of mostly capability flags;
# keep only the identity/inventory fields useful as sensor attributes.
DEVICE_ESSENTIAL_KEYS = {
    "deviceId",
    "unitId",
    "displayName",
    "productDisplayName",
    "applicationKey",
    "serialNumber",
    "partNumber",
    "productSku",
    "imageUrl",
    "primary",
    "primaryActivityTrackerIndicator",
    "deviceCategories",
    "wifi",
}

# GMT datetime fields to rename and convert to UTC timezone
# Maps: original GMT field name -> new clean field name
DATETIME_FIELDS_GMT_RENAME = {
    # Core/Wellness
    "startTimeGMT": "startTime",
    "measurementTimestampGMT": "measurementTimestamp",
    "wellnessStartTimeGmt": "wellnessStartTime",
    "wellnessEndTimeGmt": "wellnessEndTime",
    "lastSyncTimestampGMT": "lastSyncTimestamp",
    "latestRespirationTimeGMT": "latestRespirationTime",
    "latestSpo2ReadingTimeGmt": "latestSpo2ReadingTime",
    # Body Battery nested events (handled separately)
    "eventTimestampGmt": "eventTimestamp",
    "eventStartTimeGmt": "eventStartTime",
    "eventUpdateTimeGmt": "eventUpdateTime",
    # HRV
    "createTimeStamp": "createTimestamp",
}

# Datetime fields that are already in a clean format (no rename needed, just parse)
DATETIME_FIELDS_PARSE_UTC = {
    "updateDate",
    "createdDate",
    "lastUpdated",
}

# Local datetime fields to DROP (we use GMT/UTC versions instead)
DATETIME_FIELDS_LOCAL_DROP = {
    "startTimeLocal",
    "measurementTimestampLocal",
    "wellnessStartTimeLocal",
    "wellnessEndTimeLocal",
    "latestSpo2ReadingTimeLocal",
}

# Known date fields (ISO format, date only) to convert to Python date
DATE_FIELDS = {
    "badgeEarnedDate",
    "calendarDate",
    "lastMeasurementDate",
}

# Seconds fields to convert to minutes
SECONDS_TO_MINUTES_FIELDS = {
    "estimatedDurationInSecs": "estimatedDurationMinutes",
}


def _convert_datetime_fields(data: dict[str, Any]) -> dict[str, Any]:
    """Convert and normalize datetime fields for Home Assistant.

    - GMT fields: renamed to clean names (no 'GMT' suffix) with UTC timezone
    - Parse-only fields: converted to datetime with UTC timezone
    - Local fields with GMT equivalent: dropped (use UTC version instead)
    - Local-only fields (sleep): kept as strings for use in attributes
    - Date fields: converted to Python date objects
    - Seconds fields: converted to minutes (integer)
    """
    from contextlib import suppress

    result = dict(data)

    # GMT fields: rename and attach UTC timezone
    for old_key, new_key in DATETIME_FIELDS_GMT_RENAME.items():
        if old_key in result and isinstance(result[old_key], str):
            with suppress(ValueError):
                parsed = datetime.fromisoformat(result[old_key])
                # Attach UTC timezone if naive
                if parsed.tzinfo is None:
                    result[new_key] = parsed.replace(tzinfo=UTC)
                else:
                    result[new_key] = parsed
            # Remove old GMT key
            del result[old_key]

    # Parse-only fields: keep name, add UTC timezone
    for key in DATETIME_FIELDS_PARSE_UTC:
        if key in result and isinstance(result[key], str):
            with suppress(ValueError):
                parsed = datetime.fromisoformat(result[key])
                if parsed.tzinfo is None:
                    result[key] = parsed.replace(tzinfo=UTC)
                else:
                    result[key] = parsed

    # Drop Local fields that have GMT equivalents
    for key in DATETIME_FIELDS_LOCAL_DROP:
        result.pop(key, None)

    # Date fields: convert to Python date
    for key in DATE_FIELDS:
        if key in result and isinstance(result[key], str):
            with suppress(ValueError):
                result[key] = date.fromisoformat(result[key])

    # Seconds to minutes conversion
    for secs_key, mins_key in SECONDS_TO_MINUTES_FIELDS.items():
        if secs_key in result and result[secs_key] is not None:
            with suppress(TypeError):
                result[mins_key] = round(result[secs_key] / 60)

    # Handle durationInMilliseconds -> durationMinutes
    if result.get("durationInMilliseconds"):
        with suppress(TypeError):
            result["durationMinutes"] = round(result["durationInMilliseconds"] / 60000)

    return result


def _trim_device(device: dict[str, Any]) -> dict[str, Any]:
    """Trim a registered device to essential fields only."""
    return {k: v for k, v in device.items() if k in DEVICE_ESSENTIAL_KEYS}


def _is_cycling_activity(activity: dict[str, Any]) -> bool:
    """True when the activity is a ride (only rides can carry e-bike data)."""
    raw_type = activity.get("activityType")
    type_key = raw_type.get("typeKey") if isinstance(raw_type, dict) else raw_type
    type_key = str(type_key or "").lower()
    return any(token in type_key for token in ("bik", "cycl", "ride"))


def _trim_activity(activity: dict[str, Any]) -> dict[str, Any]:
    """Trim activity to essential fields only and convert datetime fields."""
    trimmed = {k: v for k, v in activity.items() if k in ACTIVITY_ESSENTIAL_KEYS}
    # Simplify activityType to just typeKey
    if "activityType" in trimmed and isinstance(trimmed["activityType"], dict):
        trimmed["activityType"] = trimmed["activityType"].get("typeKey", "unknown")
    # Apply datetime conversion (rename GMT, drop Local)
    return _convert_datetime_fields(trimmed)


# calendar-service's calendarItems mixes several unrelated event types under
# `itemType` (observed: "weight" weigh-ins, "nap" sleep entries, "workout"
# and "fbtAdaptiveWorkout" scheduled sessions) in one flat ~70-field-per-item
# shape, most of them null for any given item type. Scheduled sessions come
# in two item types: "workout" for self-scheduled workouts and Garmin Coach /
# adaptive-plan sessions, and "fbtAdaptiveWorkout" for Daily Suggested /
# adaptive sessions. These are the fields relevant to both.
CALENDAR_WORKOUT_ITEM_TYPES = ("workout", "fbtAdaptiveWorkout")
CALENDAR_WORKOUT_ESSENTIAL_KEYS = {
    "id",
    "date",
    "title",
    "sportTypeKey",
    "workoutId",
    "atpPlanId",
    "trainingPlanId",
    "protectedWorkoutSchedule",
    "phasedTrainingPlan",
    "duration",
    "distance",
    "calories",
}


def _trim_calendar_workout_item(item: dict[str, Any]) -> dict[str, Any]:
    """Trim a calendarItems scheduled-session entry to the fields that matter."""
    return {k: v for k, v in item.items() if k in CALENDAR_WORKOUT_ESSENTIAL_KEYS}


def _key(value: Any, key: str) -> Any:
    """Return value[key] for Garmin's {"<thing>Key": ...} wrappers, else None."""
    return value.get(key) if isinstance(value, dict) else None


def _round_value(value: Any) -> Any:
    """Round float noise (4828.02000001) off step values; leave others as is."""
    return round(value, 2) if isinstance(value, float) else value


_STEP_TARGET_FIELDS = {
    "targetType": ("targetValueOne", "targetValueTwo", "zoneNumber"),
    "secondaryTargetType": (
        "secondaryTargetValueOne",
        "secondaryTargetValueTwo",
        "secondaryZoneNumber",
    ),
}


def _trim_workout_step(step: dict[str, Any]) -> dict[str, Any]:
    """Flatten one workout step; a repeat group keeps its steps nested.

    Target values are as Garmin stores them: bpm for heart rate, watts for
    power, m/s for pace/speed, or a zoneNumber instead of a range.
    """
    nested = step.get("workoutSteps")
    if step.get("type") == "RepeatGroupDTO" or isinstance(nested, list):
        trimmed: dict[str, Any] = {
            "stepOrder": step.get("stepOrder"),
            "stepType": "repeat",
            "numberOfIterations": step.get("numberOfIterations"),
            "steps": [
                _trim_workout_step(s) for s in nested or [] if isinstance(s, dict)
            ],
        }
    else:
        trimmed = {
            "stepOrder": step.get("stepOrder"),
            "stepType": _key(step.get("stepType"), "stepTypeKey"),
            "description": step.get("description"),
            "endCondition": _key(step.get("endCondition"), "conditionTypeKey"),
            "endConditionValue": _round_value(step.get("endConditionValue")),
            "targetType": _key(step.get("targetType"), "workoutTargetTypeKey"),
            "targetValueOne": _round_value(step.get("targetValueOne")),
            "targetValueTwo": _round_value(step.get("targetValueTwo")),
            "zoneNumber": step.get("zoneNumber"),
            "secondaryTargetType": _key(
                step.get("secondaryTargetType"), "workoutTargetTypeKey"
            ),
            "secondaryTargetValueOne": _round_value(
                step.get("secondaryTargetValueOne")
            ),
            "secondaryTargetValueTwo": _round_value(
                step.get("secondaryTargetValueTwo")
            ),
            "secondaryZoneNumber": step.get("secondaryZoneNumber"),
        }
        # Garmin stores 0.0 placeholders for values that mean nothing here.
        for target, values in _STEP_TARGET_FIELDS.items():
            if trimmed.get(target) in (None, "no.target"):
                for key in values:
                    trimmed.pop(key, None)
        if trimmed.get("endCondition") == "lap.button":
            trimmed.pop("endConditionValue", None)
    return {k: v for k, v in trimmed.items() if v is not None}


def _workout_detail_fields(workout: dict[str, Any]) -> dict[str, Any]:
    """Steps and estimates of a workout-service workout, for a scheduled item.

    Segments are flattened into one step list (multi-sport workouts carry
    the segment's sport on each of its steps).
    """
    segments = [s for s in workout.get("workoutSegments") or [] if isinstance(s, dict)]
    steps: list[dict[str, Any]] = []
    for segment in segments:
        sport = _key(segment.get("sportType"), "sportTypeKey")
        for step in segment.get("workoutSteps") or []:
            if isinstance(step, dict):
                trimmed = _trim_workout_step(step)
                if len(segments) > 1 and sport:
                    trimmed["sportType"] = sport
                steps.append(trimmed)
    fields = {
        "estimatedDistanceInMeters": _round_value(
            workout.get("estimatedDistanceInMeters")
        ),
        "estimatedDurationInSecs": workout.get("estimatedDurationInSecs"),
        "workoutProvider": workout.get("workoutProvider"),
        "workoutSteps": steps,
    }
    return {k: v for k, v in fields.items() if v is not None}


_UUID_PATTERN = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def _match_plan_workout(
    item: dict[str, Any], plan_workouts: list[dict[str, Any]], titles: set[Any]
) -> tuple[dict[str, Any], bool]:
    """The plan workout behind a calendar item without a workoutId, else {}.

    The two share no ID, so this goes by date, then plan, then name. Names can
    differ in language, so a single remaining workout matches without one. But
    not if the calendar uses its name as a title (titles): this item would then
    have it too, so the plan is behind on a change. The second value tells so.

    Any doubt gives {}: no steps are better than another workout's steps.
    """
    candidates = [
        w
        for w in plan_workouts
        if str(w.get("scheduleDate") or "")[:10] == item.get("date")
        and not w.get("isRestDay")
    ]
    if plan_id := item.get("trainingPlanId"):
        candidates = [
            w
            for w in candidates
            if not (
                ids := {w.get("trainingPlanId"), w.get("fbtAdaptivePlanId")} - {None, 0}
            )
            or plan_id in ids
        ]
    named = [w for w in candidates if w.get("workoutName") == item.get("title")]
    if len(named) == 1:
        return named[0], False
    if len(candidates) != 1:
        return {}, False
    if candidates[0].get("workoutName") in titles:
        return {}, True
    return candidates[0], False


def _latest_heart_rate_sample(data: dict[str, Any]) -> dict[str, Any]:
    """The newest sample in a dailyHeartRate response, or {} if it has none.

    heartRateValues are [UTC epoch ms, bpm] pairs, about every 2 minutes up
    to the last watch sync; bpm is None where the watch measured nothing.
    """
    for pair in reversed(data.get("heartRateValues") or []):
        if not isinstance(pair, list) or len(pair) != 2:
            continue
        timestamp, bpm = pair
        if (
            isinstance(timestamp, (int, float))
            and not isinstance(timestamp, bool)
            and isinstance(bpm, int)
            and not isinstance(bpm, bool)
            and bpm > 0
        ):
            return {
                "latestHeartRate": bpm,
                "latestHeartRateTime": datetime.fromtimestamp(timestamp / 1000, UTC),
            }
    return {}


def _trim_goal_event(event: dict[str, Any]) -> dict[str, Any]:
    """Trim a training plan's goal event to the fields that matter.

    Target/projection fields live nested under eventCustomization; flattened
    here so callers don't have to know that.
    """
    customization = event.get("eventCustomization") or {}
    target = event.get("completionTarget") or {}
    return {
        "eventName": event.get("eventName"),
        "date": event.get("date"),
        "eventType": event.get("eventType"),
        "targetDistance": target.get("value"),
        "targetDistanceUnit": target.get("unit"),
        "trainingPlanType": customization.get("trainingPlanType"),
        "projectedRaceTimeDurationSeconds": customization.get(
            "projectedRaceTimeDurationSeconds"
        ),
        "predictedRaceTimeDurationSeconds": customization.get(
            "predictedRaceTimeDurationSeconds"
        ),
        "enrollmentTime": customization.get("enrollmentTime"),
        "primaryEvent": bool(customization.get("isPrimaryEvent")),
        "race": bool(event.get("race")),
    }


def _pick_goal_event(
    events: list[dict[str, Any]], plan_id: int | None
) -> dict[str, Any]:
    """Pick the goal event from calendar-service/events/upcoming.

    The plan's own event wins, then the primary event, then the soonest race.
    """

    def customization(event: dict[str, Any]) -> dict[str, Any]:
        return event.get("eventCustomization") or {}

    ordered = sorted(events, key=lambda e: e.get("date") or "")
    for match in (
        lambda e: (
            plan_id is not None and customization(e).get("trainingPlanId") == plan_id
        ),
        lambda e: customization(e).get("isPrimaryEvent"),
        lambda e: e.get("race"),
    ):
        event = next((e for e in ordered if match(e)), None)
        if event:
            return _trim_goal_event(event)
    return {}


_SLOW_CACHE_SECONDS = 3600

# Scheduled workouts this many days ahead (today included) get their steps.
_WORKOUT_DETAIL_DAYS = 7

# All those details together get this long. Callers give up on a whole fetch after
# a while (Home Assistant after 60 s); slow extras must not cost them the rest.
_WORKOUT_DETAIL_SECONDS = 20

# Ask again this soon while the training plan contradicts the calendar.
_PLAN_MISMATCH_SECONDS = 600

# Without these the log omits dailyNutritionGoals.
_NUTRITION_LOG_PARAMS = {"includeGoals": "true", "includeNutrition": "true"}


# Move IQ events are fetched per calendar day; the window covers the last week.
_MOVE_IQ_DAYS = 7
_MOVE_IQ_CACHE_PREFIX = "move_iq_"


def _parse_gmt(value: Any) -> datetime | None:
    """Parse a Garmin GMT timestamp ("2026-12-03T06:43:00.0") as aware UTC."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).replace(tzinfo=UTC)
    except ValueError:
        return None


def _trim_move_iq_event(event: dict[str, Any]) -> dict[str, Any] | None:
    """Trim a dailyEvents entry to its type, times (UTC) and duration.

    Returns None for an entry without a start time.
    """
    start = _parse_gmt(event.get("startTimestampGMT"))
    if start is None:
        return None
    end = _parse_gmt(event.get("endTimestampGMT"))
    duration = event.get("duration")  # minutes
    if not isinstance(duration, (int, float)) or isinstance(duration, bool):
        duration = round((end - start).total_seconds() / 60) if end else None
    calendar_date = event.get("calendarDate")
    activity_type = event.get("activityType")
    return {
        "calendarDate": (
            date.fromisoformat(calendar_date) if calendar_date else start.date()
        ),
        "activityType": (
            activity_type.lower() if isinstance(activity_type, str) else "unknown"
        ),
        "activitySubType": event.get("activitySubType"),
        "startTime": start,
        "endTime": end,
        "durationMinutes": duration,
    }


def _summarize_move_iq(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Count and minutes of Move IQ events, in total and per activity type."""
    by_type: dict[str, dict[str, int]] = {}
    for event in events:
        totals = by_type.setdefault(event["activityType"], {"count": 0, "minutes": 0})
        totals["count"] += 1
        totals["minutes"] += event["durationMinutes"] or 0
    return {
        "count": sum(t["count"] for t in by_type.values()),
        "minutes": sum(t["minutes"] for t in by_type.values()),
        "byType": dict(sorted(by_type.items())),
    }


def _seconds_to_minutes(seconds: int | float | None) -> int | None:
    """Convert seconds to minutes, rounded to nearest integer."""
    if seconds is None:
        return None
    return round(seconds / 60)


def _grams_to_kg(grams: int | float | None) -> float | None:
    """Convert grams to kilograms, rounded to 2 decimal places."""
    if grams is None:
        return None
    return round(grams / 1000, 2)


def _minutes_on_date_to_datetime(
    target_date: date | str | None,
    minutes: int | float | None,
    timezone_offset_minutes: int = 0,
) -> datetime | None:
    """Convert local minutes-from-midnight on a date to a UTC datetime."""
    if target_date is None or minutes is None:
        return None
    if isinstance(target_date, str):
        target_date = date.fromisoformat(target_date)
    start_of_day = datetime.combine(target_date, datetime.min.time(), tzinfo=UTC)
    return start_of_day + timedelta(minutes=int(minutes) - int(timezone_offset_minutes))


def _local_timestamp_ms_to_datetime(
    timestamp_ms: int | float | None,
) -> datetime | None:
    """Convert Garmin Local timestamp milliseconds to a UTC datetime."""
    if timestamp_ms is None:
        return None
    return datetime.fromtimestamp(timestamp_ms / 1000, tz=UTC)


# activityLevel in the sleep response's sleepLevels.
_SLEEP_STAGES: dict[int, str] = {0: "deep", 1: "light", 2: "rem", 3: "awake"}


def _sleep_stage_series(raw: Any) -> list[dict[str, Any]]:
    """Simplify the sleep response's stages to [{stage, start, end}].

    Garmin reports one entry per stretch of a stage, with GMT times without an
    offset. Entries with an unknown level or an unreadable time are dropped.
    """
    if not isinstance(raw, list):
        return []
    series = []
    for level in raw:
        if not isinstance(level, dict):
            continue
        stage = _SLEEP_STAGES.get(level.get("activityLevel"))  # type: ignore[arg-type]
        start = _parse_gmt(level.get("startGMT"))
        end = _parse_gmt(level.get("endGMT"))
        if stage is None or start is None or end is None or end <= start:
            continue
        series.append({"stage": stage, "start": start, "end": end})
    return sorted(series, key=lambda entry: entry["start"])


def _body_battery_series(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Simplify the daily stress response's Body Battery rows to [{time, value}].

    Each row is a list that starts with an epoch-ms timestamp; the descriptors
    say which column holds the level. Rows without a usable level are dropped.
    """
    level_index = 2
    descriptors = data.get("bodyBatteryValueDescriptorsDTOList")
    for descriptor in descriptors if isinstance(descriptors, list) else []:
        if (
            isinstance(descriptor, dict)
            and descriptor.get("bodyBatteryValueDescriptorKey") == "bodyBatteryLevel"
        ):
            index = descriptor.get("bodyBatteryValueDescriptorIndex")
            if isinstance(index, int) and index > 0:
                level_index = index
    rows = data.get("bodyBatteryValuesArray")
    series = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, list) or len(row) <= level_index:
            continue
        timestamp, value = row[0], row[level_index]
        if (
            not isinstance(timestamp, (int, float))
            or not isinstance(value, (int, float))
            or value < 0
        ):
            continue
        try:
            measured = datetime.fromtimestamp(timestamp / 1000, tz=UTC)
        except (ValueError, OverflowError, OSError):
            continue
        series.append({"time": measured, "value": value})
    return sorted(series, key=lambda sample: sample["time"])


def _sleep_stress_series(raw: Any) -> list[dict[str, Any]]:
    """Simplify the sleep response's stress samples to [{time, value}].

    Garmin reports one sample per few minutes with an epoch-ms startGMT;
    negative values mark samples it could not measure and are dropped.
    """
    if not isinstance(raw, list):
        return []
    series = []
    for sample in raw:
        if not isinstance(sample, dict):
            continue
        start = sample.get("startGMT")
        value = sample.get("value")
        if not isinstance(start, int | float) or not isinstance(value, int | float):
            continue
        if value < 0:
            continue
        series.append(
            {"time": datetime.fromtimestamp(start / 1000, tz=UTC), "value": value}
        )
    return series


def _project_time_of_day_to_date(
    target_date: date | None,
    timestamp_ms: int | float | None,
    timezone_offset_minutes: int = 0,
) -> datetime | None:
    """Project Garmin Local timestamp wall-clock time onto target_date as UTC."""
    if target_date is None or timestamp_ms is None:
        return None
    dt = _local_timestamp_ms_to_datetime(timestamp_ms)
    if dt is None:
        return None
    dt = dt - timedelta(minutes=int(timezone_offset_minutes))
    return datetime.combine(target_date, dt.time(), tzinfo=UTC)


def _to_offset_minutes(value: int | float | None) -> int | None:
    """Normalize Garmin timezone offset to minutes.

    Garmin may return timezone offset as minutes or milliseconds.
    """
    if value is None:
        return None
    # Absolute values above one day in minutes are treated as milliseconds.
    if abs(value) > 24 * 60:
        return round(value / 60000)
    return int(value)


def _extract_sleep_timezone_offset_minutes(
    daily_sleep: dict[str, Any], summary_raw: dict[str, Any]
) -> int:
    """Extract sleep timezone offset in minutes, defaulting to UTC.

    Most reliable first: Garmin pairs every sleep timestamp with both a GMT
    and a Local variant (LocalMs = GMTMs + offsetMs), so their delta *is*
    the exact offset for that sleep session -- no guessing, and correct
    across DST transitions. The explicit timezoneOffset keys and the
    body-battery-event fallback below aren't reliably present in every
    account's payload; when they're
    absent this used to silently default to 0, storing the local wall-clock
    time mislabeled as UTC and letting Home Assistant's own UTC-to-local
    display conversion double-shift it.
    """
    for local_key, gmt_key in [
        ("sleepStartTimestampLocal", "sleepStartTimestampGMT"),
        ("sleepEndTimestampLocal", "sleepEndTimestampGMT"),
    ]:
        local_ms = daily_sleep.get(local_key)
        gmt_ms = daily_sleep.get(gmt_key)
        if isinstance(local_ms, (int, float)) and isinstance(gmt_ms, (int, float)):
            return round((local_ms - gmt_ms) / 60000)

    for key in [
        "timezoneOffset",
        "timeZoneOffset",
        "timezoneOffsetInMilliseconds",
        "timeZoneOffsetInMilliseconds",
    ]:
        value = _to_offset_minutes(daily_sleep.get(key))
        if value is not None:
            return value

    event_list = summary_raw.get("bodyBatteryActivityEventList")
    if isinstance(event_list, list):
        for event in event_list:
            if isinstance(event, dict):
                value = _to_offset_minutes(event.get("timezoneOffset"))
                if value is not None:
                    return value

    return 0


def _training_status_label(entry: dict[str, Any]) -> str | None:
    """Return the training status label for one device's status entry.

    Derived from trainingStatusFeedbackPhrase, which Garmin sends with the
    numeric code: the trailing _<n> is stripped and the rest title-cased
    (OVERREACHING_1 -> "Overreaching", NO_STATUS -> "No Status").
    """
    phrase = entry.get("trainingStatusFeedbackPhrase")
    if not isinstance(phrase, str) or not phrase.strip():
        return None
    return re.sub(r"_\d+$", "", phrase.strip()).replace("_", " ").title()


def _vo2max_sport_entry(most_recent_vo2: dict[str, Any]) -> dict[str, Any]:
    """Return the generic (running) VO2 Max entry, else the cycling one.

    Garmin keeps separate estimates per sport; an account that only
    cycles has generic set to null and only cycling filled in.
    """
    for sport in ("generic", "cycling"):
        entry = most_recent_vo2.get(sport)
        if isinstance(entry, dict) and entry.get("vo2MaxValue"):
            return entry
    return {}


# Garmin returns metabolicAge in years for some measurements and as a
# duration in milliseconds for others (FIT uploads, some scale imports):
# 1640960152000 ms is exactly 52 years of 365.2422 days (the tropical year
# Garmin converts with). No age in years exceeds the cap, so a larger value
# is milliseconds.
_METABOLIC_AGE_MAX_YEARS = 150
_MS_PER_YEAR = 31_556_926_000  # 365.2422 days


def _sanitize_body_composition(measurement: dict[str, Any]) -> dict[str, Any]:
    """Return metabolicAge in years, converting Garmin's milliseconds form.

    A value that is still not a plausible age in years becomes None.
    """
    metabolic_age = measurement.get("metabolicAge")
    if metabolic_age is None:
        return measurement
    if isinstance(metabolic_age, bool) or not isinstance(metabolic_age, (int, float)):
        return {**measurement, "metabolicAge": None}
    if metabolic_age > _METABOLIC_AGE_MAX_YEARS:
        metabolic_age = round(metabolic_age / _MS_PER_YEAR, 1)
    if not 0 < metabolic_age <= _METABOLIC_AGE_MAX_YEARS:
        return {**measurement, "metabolicAge": None}
    return {**measurement, "metabolicAge": metabolic_age}


def _add_computed_fields(data: dict[str, Any]) -> dict[str, Any]:
    """Add pre-computed fields for common unit conversions and nested extractions.

    This simplifies the Home Assistant integration by providing ready-to-use values.
    Also converts ISO date/time strings to Python datetime/date objects.
    """
    result = dict(data)

    # === Sleep: seconds → minutes ===
    for key in [
        "sleepTimeSeconds",
        "deepSleepSeconds",
        "lightSleepSeconds",
        "remSleepSeconds",
        "awakeSleepSeconds",
        "napTimeSeconds",
        "unmeasurableSleepSeconds",
        "sleepingSeconds",
        "measurableAsleepDuration",
        "measurableAwakeDuration",
    ]:
        if key in result:
            minutes_key = key.replace("Seconds", "Minutes").replace(
                "Duration", "DurationMinutes"
            )
            result[minutes_key] = _seconds_to_minutes(result.get(key))
            result.pop(key, None)

    # === Stress: seconds → minutes ===
    for key in [
        "totalStressDuration",
        "restStressDuration",
        "activityStressDuration",
        "lowStressDuration",
        "mediumStressDuration",
        "highStressDuration",
        "uncategorizedStressDuration",
        "stressDuration",
    ]:
        if key in result:
            minutes_key = key.replace("Duration", "Minutes")
            result[minutes_key] = _seconds_to_minutes(result.get(key))
            result.pop(key, None)

    # === Activity: seconds → minutes ===
    for key in ["activeSeconds", "highlyActiveSeconds", "sedentarySeconds"]:
        if key in result:
            minutes_key = key.replace("Seconds", "Minutes")
            result[minutes_key] = _seconds_to_minutes(result.get(key))
            result.pop(key, None)

    # === Weight: grams → kg ===
    for key in ["weight", "boneMass", "muscleMass"]:
        if key in result:
            kg_key = f"{key}Kg"
            result[kg_key] = _grams_to_kg(result.get(key))
            result.pop(key, None)

    # === HRV: flatten nested structure ===
    hrv = result.get("hrvStatus") or {}
    if hrv:
        # None, not "", when Garmin has no status yet, so callers can tell
        # "no value" from a real status.
        result["hrvStatusText"] = (hrv.get("status") or "").capitalize() or None
        result["hrvWeeklyAvg"] = hrv.get("weeklyAvg")
        result["hrvLastNightAvg"] = hrv.get("lastNightAvg")
        result["hrvLastNight5MinHigh"] = hrv.get("lastNight5MinHigh")
        baseline = hrv.get("baseline") or {}
        result["hrvBaselineLowUpper"] = baseline.get("lowUpper")
        result["hrvBaselineBalancedLow"] = baseline.get("balancedLow")
        result["hrvBaselineBalancedUpper"] = baseline.get("balancedUpper")

    # === Training: flatten nested structures ===
    training_readiness = result.get("trainingReadiness") or {}
    if training_readiness:
        result["trainingReadinessScore"] = training_readiness.get("score")
        result["trainingReadinessLevel"] = training_readiness.get("level")

    morning_readiness = result.get("morningTrainingReadiness") or {}
    if morning_readiness:
        result["morningTrainingReadinessScore"] = morning_readiness.get("score")

    training_status = result.get("trainingStatus") or {}
    if training_status:
        latest_status_data = (
            training_status.get("mostRecentTrainingStatus") or {}
        ).get("latestTrainingStatusData") or {}
        # Keyed by device id, and a device with nothing to report comes back
        # as null rather than being omitted. Selecting over the raw values
        # then fails on `.get`, which takes down the whole training fetch --
        # readiness, lactate threshold, endurance, HRV and power-to-weight
        # along with the status.
        device_entries = [
            entry for entry in latest_status_data.values() if isinstance(entry, dict)
        ]
        if device_entries:
            most_recent = max(
                device_entries,
                key=lambda x: x.get("calendarDate") or "",
            )
            result["trainingStatusPhrase"] = _training_status_label(most_recent)
        else:
            result["trainingStatusPhrase"] = None
        most_recent_vo2 = training_status.get("mostRecentVO2Max")
        vo2_sport = (
            _vo2max_sport_entry(most_recent_vo2)
            if isinstance(most_recent_vo2, dict)
            else {}
        )
        result["vo2MaxValue"] = (
            vo2_sport.get("vo2MaxValue")
            or (most_recent_vo2 if isinstance(most_recent_vo2, (int, float)) else None)
            or training_status.get("vo2MaxValue")
        )
        result["vo2MaxPreciseValue"] = vo2_sport.get(
            "vo2MaxPreciseValue"
        ) or training_status.get("vo2MaxPreciseValue")

        # Same block the web app reads from maxmet/latest, so no extra call.
        vo2_block = most_recent_vo2 if isinstance(most_recent_vo2, dict) else {}
        cycling = vo2_block.get("cycling") or {}
        result["vo2MaxCyclingValue"] = cycling.get("vo2MaxValue")
        acclimation = vo2_block.get("heatAltitudeAcclimation") or {}
        result["heatAcclimationPercentage"] = acclimation.get(
            "heatAcclimationPercentage"
        )
        result["heatAcclimationTrend"] = acclimation.get("heatTrend")
        result["altitudeAcclimation"] = acclimation.get("altitudeAcclimation")
        result["altitudeAcclimationTrend"] = acclimation.get("altitudeTrend")
        result["currentAltitude"] = acclimation.get("currentAltitude")

    # === Scores: flatten nested structures ===
    endurance = result.get("enduranceScore") or {}
    if endurance:
        result["enduranceScoreValue"] = endurance.get("overallScore")

    hill = result.get("hillScore") or {}
    if hill:
        result["hillScoreValue"] = hill.get("overallScore")

    # === Stress qualifier: capitalize ===
    if "stressQualifier" in result:
        result["stressQualifierText"] = (
            result.get("stressQualifier") or ""
        ).capitalize()

    # === Intensity minutes: calculate total (moderate + vigorous*2) ===
    moderate = result.get("moderateIntensityMinutes")
    vigorous = result.get("vigorousIntensityMinutes")
    if moderate is not None or vigorous is not None:
        result["totalIntensityMinutes"] = (moderate or 0) + ((vigorous or 0) * 2)
    else:
        result["totalIntensityMinutes"] = None

    # === Burned kilocalories: compute from bmr + active if null ===
    if result.get("burnedKilocalories") is None:
        bmr = result.get("bmrKilocalories")
        active = result.get("activeKilocalories")
        if bmr is not None and active is not None:
            result["burnedKilocalories"] = bmr + active

    # === Body Battery: convert nested event datetime fields ===
    for event_key in [
        "bodyBatteryDynamicFeedbackEvent",
        "endOfDayBodyBatteryDynamicFeedbackEvent",
    ]:
        if event_key in result and isinstance(result[event_key], dict):
            result[event_key] = _convert_datetime_fields(result[event_key])

    # Handle bodyBatteryActivityEventList (list of events)
    if "bodyBatteryActivityEventList" in result:
        event_list = result.get("bodyBatteryActivityEventList", [])
        if isinstance(event_list, list):
            result["bodyBatteryActivityEventList"] = [
                _convert_datetime_fields(e) for e in event_list if isinstance(e, dict)
            ]

    # Convert ISO date/time strings to Python datetime/date objects
    return _convert_datetime_fields(result)


def _transform_nutrition_log(log: dict[str, Any]) -> dict[str, Any]:
    """Map a raw daily nutrition log to flat nutrition* keys."""
    meals: list[dict[str, Any]] = []
    entries_count = 0
    last_logged: datetime | None = None

    daily_content = log.get("dailyNutritionContent") or {}
    daily_goals = log.get("dailyNutritionGoals") or {}

    def _g(v: Any) -> float | None:
        return round(float(v), 1) if v is not None else None

    for detail in log.get("mealDetails") or []:
        meal = detail.get("meal") or {}
        entries = detail.get("loggedFoods") or []
        meal_content = detail.get("mealNutritionContent") or {}
        entries_count += len(entries)
        for entry in entries:
            ts = entry.get("logTimestamp")
            if ts:
                dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                if last_logged is None or dt > last_logged:
                    last_logged = dt
        meals.append(
            {
                "meal": meal.get("mealName"),
                "calories": meal_content.get("calories"),
                "protein": _g(meal_content.get("protein")),
                "fat": _g(meal_content.get("fat")),
                "carbs": _g(meal_content.get("carbs")),
                "entries": len(entries),
            }
        )

    consumed = daily_content.get("calories")
    goal = daily_goals.get("calories")

    return {
        "nutritionConsumedCalories": int(consumed) if consumed is not None else None,
        "nutritionConsumedProtein": _g(daily_content.get("protein")),
        "nutritionConsumedFat": _g(daily_content.get("fat")),
        "nutritionConsumedCarbs": _g(daily_content.get("carbs")),
        "nutritionCalorieGoal": int(goal) if goal is not None else None,
        "nutritionProteinGoal": _g(daily_goals.get("protein")),
        "nutritionFatGoal": _g(daily_goals.get("fat")),
        "nutritionCarbsGoal": _g(daily_goals.get("carbs")),
        "nutritionRemainingCalories": (
            int(goal) - int(consumed)
            if goal is not None and consumed is not None
            else None
        ),
        "nutritionLoggedEntries": entries_count,
        "nutritionLastLoggedTime": last_logged,
        "nutritionMeals": meals,
    }


class GarminClient:
    """Garmin Connect API client."""

    def __init__(
        self,
        auth: GarminAuth,
        is_cn: bool = False,
        timezone: str | None = None,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        """Initialize client.

        Args:
            auth: GarminAuth instance with tokens
            is_cn: Use Chinese Garmin Connect domain
            timezone: IANA zone (e.g. "Europe/Amsterdam") used for "today" and
                default timestamps until the Garmin account's own UTC offset
                is learned from a daily summary. Defaults to the system zone.
            session: aiohttp session for the data API, e.g. Home Assistant's.
                Without one the client creates its own; call ``close()`` (or
                use ``async with``) to release it. An injected session is
                never closed by the client.
        """
        self._auth = auth
        self._http = ApiTransport(session)
        self._fallback_tz: ZoneInfo | None = None
        if timezone:
            try:
                self._fallback_tz = ZoneInfo(timezone)
            except (ZoneInfoNotFoundError, ValueError):
                _LOGGER.warning("Invalid timezone '%s', using system zone", timezone)
        # UTC offset of the Garmin calendar day, learned from daily summaries.
        self._garmin_utc_offset: timedelta | None = None
        self._is_cn = is_cn
        self._profile_cache: UserProfile | None = None
        # Slow-changing data fetched at most once per _SLOW_CACHE_SECONDS:
        # key -> (monotonic fetch time, value).
        self._slow_cache: dict[str, tuple[float, Any]] = {}
        # Training plan answers, and the calendar items they were read for.
        self._plan_cache: dict[str, tuple[float, Any]] = {}
        self._plan_items: list[Any] = []
        self._plan_is_behind = False
        # Latest heart rate sample and the watch sync it was fetched after.
        self._latest_heart_rate: dict[str, Any] = {}
        self._latest_heart_rate_sync: Any = None
        # Body Battery samples, and the day and watch sync they belong to.
        self._body_battery_timeline: list[dict[str, Any]] = []
        self._body_battery_timeline_day: date | None = None
        self._body_battery_timeline_sync: Any = None
        # Earlier days of the timeline: day -> (thinned samples, sync they were
        # read after, whether that sync came after the day had ended).
        self._body_battery_past: dict[date, tuple[list[dict[str, Any]], Any, bool]] = {}
        # Per-activity lookups that only need one API call per new activity.
        self._summary_fields_cache = _PerActivityCache(
            self._EBIKE_FIELDS_EMPTY_RETRY_LIMIT
        )
        self._connect_iq_cache = _PerActivityCache(self._EBIKE_FIELDS_EMPTY_RETRY_LIMIT)

    async def close(self) -> None:
        """Release the HTTP session if the client created it."""
        await self._http.close()

    async def __aenter__(self) -> GarminClient:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    def _local_tz(self) -> tzinfo:
        """Return the zone that defines the Garmin calendar day.

        Garmin keys daily data by the device's local date, which can differ
        from the system zone (e.g. a UTC container) and from the configured
        zone (e.g. while travelling). Preference order: the configured zone
        when it agrees with the learned Garmin offset (keeps DST correct),
        the learned fixed offset, the configured zone, the system zone.
        """
        offset = self._garmin_utc_offset
        fallback = self._fallback_tz
        if offset is not None:
            if fallback is not None and datetime.now(fallback).utcoffset() == offset:
                return fallback
            return fixed_timezone(offset)
        if fallback is not None:
            return fallback
        return datetime.now().astimezone().tzinfo or UTC

    def now(self) -> datetime:
        """Return the current time in the Garmin calendar zone (aware)."""
        return datetime.now(self._local_tz())

    def today(self) -> date:
        """Return the current Garmin calendar date."""
        return self.now().date()

    def _parse_local_timestamp(self, timestamp: str | None) -> datetime:
        """Parse an ISO timestamp into an aware datetime in the Garmin zone.

        None means now; a naive timestamp is wall-clock time in the Garmin zone.
        """
        tz = self._local_tz()
        if timestamp is None:
            return datetime.now(tz)
        dt = datetime.fromisoformat(timestamp)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=tz)
        return dt.astimezone(tz)

    def _learn_utc_offset(self, summary: dict[str, Any]) -> None:
        """Record the Garmin day's UTC offset from a raw daily summary."""
        local = summary.get("wellnessStartTimeLocal")
        gmt = summary.get("wellnessStartTimeGmt")
        if not isinstance(local, str) or not isinstance(gmt, str):
            return
        try:
            offset = datetime.fromisoformat(local) - datetime.fromisoformat(gmt)
        except ValueError:
            return
        # Real offsets are whole quarter hours within +/-14h.
        if abs(offset) > timedelta(hours=14) or offset % timedelta(minutes=15):
            return
        if offset != self._garmin_utc_offset:
            _LOGGER.debug("Garmin calendar UTC offset: %s", offset)
            self._garmin_utc_offset = offset

    def _get_url(self, url: str) -> str:
        """Resolve URL to correct connectapi domain."""
        domain = "garmin.cn" if self._is_cn else "garmin.com"
        return url.replace(GARMIN_CONNECT_API, f"https://connectapi.{domain}")

    async def _ensure_token_fresh(self) -> None:
        """Atomically check token expiry and refresh if needed.

        The auth object runs the check-then-refresh sequence under its token
        lock, so concurrent tasks cannot refresh with the same refresh token.
        """
        try:
            await self._auth.refresh_if_expiring()
        except (GarminConnectionError, GarminRateLimitError) as err:
            # Transient: the current token is still valid for a while, so
            # carry on with it. If it has already expired, the request gets
            # a 401 and the refresh is retried there.
            _LOGGER.debug("Proactive token refresh failed, continuing: %s", err)

    def _session_expired_error(self) -> GarminConnectError:
        """Build the error for a 401 whose token refresh failed, with its cause.

        A transient refresh failure (network, 429, 5xx) leaves the stored
        tokens valid, so it keeps its own type and the caller retries later;
        only a refused refresh token becomes an auth error demanding re-login.
        """
        cause = self._auth.last_refresh_error
        detail = f": {cause}" if cause else ""
        exc = self._auth.last_refresh_exception
        if isinstance(exc, GarminRateLimitError):
            return GarminRateLimitError(
                f"Session expired, token refresh failed{detail}"
            )
        if isinstance(exc, GarminConnectionError):
            return GarminConnectionError(
                f"Session expired, token refresh failed{detail}"
            )
        return GarminAuthError(f"Session expired, re-login required{detail}")

    async def _request(
        self,
        method: str,
        url: str,
        params: dict[str, Any] | None = None,
        _retry_count: int = 0,
        ok_statuses: tuple[int, ...] = (200,),
    ) -> dict[str, Any] | list[Any]:
        """Make authenticated API request.

        Calls connectapi.garmin.com directly with DI Bearer token auth
        (bypasses Cloudflare), on the injected or owned aiohttp session.

        Retries up to 3 times for:
        - 429 (Too Many Requests) - rate limited
        - 5xx (Server errors) - temporary Garmin issues

        ok_statuses lists the statuses whose body is returned. A status
        other than 200 in it (207 from the solar endpoint) returns an empty
        dict when its body isn't JSON.
        """
        MAX_RETRIES = 3
        RETRY_DELAYS = [1, 2, 4]

        if not self._auth.is_authenticated:
            raise GarminAuthError("Not authenticated")

        # Proactively refresh if token is expiring soon
        await self._ensure_token_fresh()

        # Apply CN domain + DI token URL routing
        _assert_safe_url(url)
        url = self._get_url(url)
        private = "/course-service/" in url or url.endswith("/socialProfile")
        label = "private endpoint" if private else url
        headers = self._auth.get_api_headers()

        async def _do_request() -> HttpResponse:
            return await self._http.request(
                method, url, params=params, headers=headers, timeout=15
            )

        sent_token = self._auth.di_token
        try:
            response = await _do_request()

            # Handle 401 - session expired, try refresh
            if response.status_code == 401:
                _LOGGER.debug("Session expired, refreshing")
                refreshed = await self._auth.refresh_session(rejected_token=sent_token)
                if not refreshed:
                    raise self._session_expired_error()
                headers = self._auth.get_api_headers()
                response = await _do_request()
                if response.status_code in (204, 404):
                    return {}
                if response.status_code not in ok_statuses:
                    raise GarminAPIError(
                        f"Request failed after refresh: {response.status_code}",
                        response.status_code,
                    )
                return self._read_json(response, label)

            elif response.status_code == 204:
                _LOGGER.debug("API %s returned 204 No Content", label)
                return {}

            elif response.status_code == 404:
                _LOGGER.debug("API %s returned 404", label)
                return {}

            elif response.status_code == 429:
                if _retry_count < MAX_RETRIES:
                    delay = RETRY_DELAYS[_retry_count]
                    _LOGGER.warning(
                        "Rate limited (429) on %s, retry in %ds (%d/%d)",
                        label.split("/")[-1],
                        delay,
                        _retry_count + 1,
                        MAX_RETRIES,
                    )
                    await asyncio.sleep(delay)
                    return await self._request(
                        method,
                        url,
                        params,
                        _retry_count=_retry_count + 1,
                        ok_statuses=ok_statuses,
                    )
                raise GarminRateLimitError(f"Rate limited after {MAX_RETRIES} retries")

            elif 500 <= response.status_code < 600:
                if _retry_count < MAX_RETRIES:
                    delay = RETRY_DELAYS[_retry_count]
                    _LOGGER.warning(
                        "Server error (%d) on %s, retry in %ds (%d/%d)",
                        response.status_code,
                        label.split("/")[-1],
                        delay,
                        _retry_count + 1,
                        MAX_RETRIES,
                    )
                    await asyncio.sleep(delay)
                    return await self._request(
                        method,
                        url,
                        params,
                        _retry_count=_retry_count + 1,
                        ok_statuses=ok_statuses,
                    )
                raise GarminAPIError(
                    f"Server error {response.status_code} after {MAX_RETRIES} retries",
                    response.status_code,
                )

            elif response.status_code not in ok_statuses:
                _LOGGER.debug(
                    "API %s returned %d",
                    label,
                    response.status_code,
                )
                raise GarminAPIError(
                    f"Request to {label} failed: {response.status_code}",
                    response.status_code,
                )

            result = self._read_json(response, label)
            if not private:
                _LOGGER.debug("API response from %s: %s", url, str(result)[:5000])
            return result

        except GarminConnectError:
            raise
        except ValueError as err:  # a 200 whose body isn't JSON
            if private:
                raise GarminAPIError("Invalid private API response") from None
            raise GarminAPIError(f"Invalid response from {url}: {err}") from err

    @staticmethod
    def _read_json(response: HttpResponse, url: str) -> dict[str, Any] | list[Any]:
        """Return the JSON body of a response whose status was accepted.

        A 200 must carry JSON. Another accepted status (see ok_statuses in
        _request) may come without a JSON body, which reads as no data.
        """
        try:
            result: dict[str, Any] | list[Any] = response.json()
        except ValueError:
            if response.status_code == 200:
                raise
            _LOGGER.debug(
                "API %s returned %d without a JSON body", url, response.status_code
            )
            return {}
        return result

    async def _request_bytes(self, url: str) -> bytes:
        """Make authenticated GET request returning raw response bytes.

        Used for file downloads (FIT/TCX/GPX exports) where the response
        is not JSON.
        """
        if not self._auth.is_authenticated:
            raise GarminAuthError("Not authenticated")

        # Proactively refresh if token is expiring soon
        await self._ensure_token_fresh()

        _assert_safe_url(url)
        full_url = self._get_url(url)

        def _headers() -> dict[str, str]:
            # Download endpoints return 406 for Accept: application/json
            return {**self._auth.get_api_headers(), "Accept": "*/*"}

        async def _do_request(hdrs: dict[str, str]) -> HttpResponse:
            return await self._http.request("GET", full_url, headers=hdrs, timeout=60)

        sent_token = self._auth.di_token
        response = await _do_request(_headers())

        if response.status_code == 401:
            _LOGGER.debug("Session expired, refreshing")
            if not await self._auth.refresh_session(rejected_token=sent_token):
                raise self._session_expired_error()
            response = await _do_request(_headers())

        if response.status_code != 200:
            raise GarminAPIError(
                f"Download from {url} failed: {response.status_code}",
                response.status_code,
            )
        return bytes(response.content)

    async def _cached_safe_call(self, key: str, func: Any, *args: Any) -> Any:
        """_safe_call, reusing a successful result for _SLOW_CACHE_SECONDS.

        For data that barely changes (lifetime totals, upcoming events), so
        polling every few minutes doesn't cost an API call each time.
        Failures are not cached.
        """
        cached = self._slow_cache.get(key)
        if cached and time.monotonic() - cached[0] < _SLOW_CACHE_SECONDS:
            return cached[1]
        value = await self._safe_call(func, *args)
        if value is not None:
            self._slow_cache[key] = (time.monotonic(), value)
        return value

    async def _safe_call(self, func: Any, *args: Any, **kwargs: Any) -> Any:
        """Safely call an API function, returning None on error."""
        try:
            return await func(*args, **kwargs)
        except GarminAPIError as err:
            _LOGGER.warning("API call %s failed: %s", func.__name__, err)
            return None

    # ========== Main Data Fetching ==========

    def _calculate_next_active_alarms(
        self, alarms: list[dict[str, Any]] | None, timezone: str | None
    ) -> list[str] | None:
        """Calculate the next scheduled active alarms.

        Args:
            alarms: List of alarm dictionaries from Garmin API
            timezone: Timezone string (e.g., "Europe/Amsterdam"); defaults to
                the client's Garmin-day zone

        Returns:
            Sorted list of ISO format alarm datetimes, or None if no alarms

        Note:
            alarmTime is in minutes from midnight (e.g., 420 = 7:00 AM)
            alarmDays can be: ONCE, MONDAY, TUESDAY, etc.
        """
        if not alarms:
            _LOGGER.debug("No alarms provided")
            return None

        active_alarms: list[str] = []
        day_to_number = {
            "MONDAY": 1,
            "TUESDAY": 2,
            "WEDNESDAY": 3,
            "THURSDAY": 4,
            "FRIDAY": 5,
            "SATURDAY": 6,
            "SUNDAY": 7,
            # Abbreviated forms returned by some devices
            "M": 1,
            "Tu": 2,
            "W": 3,
            "Th": 4,
            "F": 5,
            "Sa": 6,
            "Su": 7,
        }

        try:
            tz = ZoneInfo(timezone) if timezone else self._local_tz()
            now = datetime.now(tz)
        except Exception as err:
            _LOGGER.warning("Invalid timezone '%s': %s", timezone, err)
            return None

        _LOGGER.debug(
            "Processing %d alarms at %s (%s)", len(alarms), now.isoformat(), timezone
        )

        for alarm_setting in alarms:
            # Only process active alarms
            alarm_mode = alarm_setting.get("alarmMode")
            if alarm_mode != "ON":
                _LOGGER.debug(
                    "Skipping alarm %s (mode=%s)",
                    alarm_setting.get("alarmId"),
                    alarm_mode,
                )
                continue

            # alarmTime is minutes from midnight
            alarm_minutes = alarm_setting.get("alarmTime", 0)
            alarm_days = alarm_setting.get("alarmDays", [])

            _LOGGER.debug(
                "Processing alarm %s: time=%d min, days=%s",
                alarm_setting.get("alarmId"),
                alarm_minutes,
                alarm_days,
            )

            for day in alarm_days:
                if day == "ONCE":
                    # One-time alarm: occurs at alarm_minutes from today's midnight
                    # If already passed today, it's for tomorrow
                    midnight_today = datetime.combine(
                        now.date(), datetime.min.time(), tzinfo=tz
                    )
                    alarm = midnight_today + timedelta(minutes=alarm_minutes)
                    if alarm <= now:
                        # Already passed today, add for tomorrow
                        alarm += timedelta(days=1)
                    active_alarms.append(alarm.isoformat())
                    _LOGGER.debug("ONCE alarm scheduled for %s", alarm.isoformat())

                elif day in day_to_number:
                    # Recurring weekly alarm for specific day
                    target_weekday = day_to_number[day]  # 1=Monday, 7=Sunday
                    current_weekday = now.isoweekday()

                    # Calculate days until target day
                    days_ahead = target_weekday - current_weekday
                    if days_ahead < 0:
                        # Target day already passed this week
                        days_ahead += 7
                    elif days_ahead == 0:
                        # Same day - check if alarm already passed
                        midnight_today = datetime.combine(
                            now.date(), datetime.min.time(), tzinfo=tz
                        )
                        alarm_today = midnight_today + timedelta(minutes=alarm_minutes)
                        if alarm_today <= now:
                            # Already passed today, next week
                            days_ahead = 7

                    # Calculate alarm datetime
                    target_date = now.date() + timedelta(days=days_ahead)
                    midnight_target = datetime.combine(
                        target_date, datetime.min.time(), tzinfo=tz
                    )
                    alarm = midnight_target + timedelta(minutes=alarm_minutes)
                    active_alarms.append(alarm.isoformat())
                    _LOGGER.debug(
                        "%s alarm scheduled for %s (in %d days)",
                        day,
                        alarm.isoformat(),
                        days_ahead,
                    )

                else:
                    _LOGGER.debug("Unknown alarm day type: %s", day)

        if not active_alarms:
            _LOGGER.debug("No active alarms found")
            return None

        sorted_alarms = sorted(active_alarms)
        _LOGGER.debug("Active alarms: %s", sorted_alarms)
        return sorted_alarms

    async def get_user_profile(self) -> UserProfile:
        """Get user profile information."""
        if self._profile_cache:
            return self._profile_cache
        data = await self._request("GET", USER_PROFILE_URL)
        self._profile_cache = UserProfile.model_validate(data)
        return self._profile_cache

    async def get_user_settings(self) -> dict[str, Any]:
        """Get the user's profile settings (userData holds the VO2 Max values)."""
        data = await self._request("GET", USER_SETTINGS_URL)
        return data if isinstance(data, dict) else {}

    async def get_daily_steps(
        self, start_date: date, end_date: date
    ) -> list[dict[str, Any]]:
        """Get daily steps for a date range."""
        url = f"{DAILY_STEPS_URL}/{start_date.isoformat()}/{end_date.isoformat()}"
        data = await self._request("GET", url)
        return data if isinstance(data, list) else []

    async def get_body_composition(
        self, target_date: date | None = None
    ) -> dict[str, Any]:
        """Get the most recent weigh-in as of target_date (weight, BMI, body fat).

        Read from weight/range over the last 30 days. When that window has no
        weigh-in, the same response's previousDateWeight is the latest one
        before it, as a complete record (bodyWater included), so an old
        weigh-in has the same fields as a recent one and the sensors never go
        blank. weight/latest is only a last resort.
        """
        if target_date is None:
            target_date = self.today()

        start = (target_date - timedelta(days=30)).isoformat()
        url = f"{BODY_COMPOSITION_URL}/{start}/{target_date.isoformat()}"
        data = await self._request("GET", url)
        if isinstance(data, dict):
            latest = max(
                (
                    s["latestWeight"]
                    for s in data.get("dailyWeightSummaries") or []
                    if (s.get("latestWeight") or {}).get("weight") is not None
                ),
                key=lambda m: m.get("calendarDate", ""),
                default=None,
            )
            if latest:
                return _sanitize_body_composition(latest)
            previous = data.get("previousDateWeight") or {}
            if previous.get("weight") is not None:
                return _sanitize_body_composition(previous)

        params = {"date": target_date.isoformat(), "ignorePriority": "true"}
        latest_data = await self._request("GET", WEIGHT_LATEST_URL, params=params)
        if not isinstance(latest_data, dict) or latest_data.get("weight") is None:
            return {}
        if "samplePk" not in latest_data and "version" in latest_data:
            latest_data = {**latest_data, "samplePk": latest_data["version"]}
        # "date" is the weigh-in's local wall-clock time as epoch ms.
        local_ms = latest_data.get("date")
        if isinstance(local_ms, (int, float)) and "calendarDate" not in latest_data:
            latest_data = {
                **latest_data,
                "calendarDate": datetime.fromtimestamp(local_ms / 1000, UTC)
                .date()
                .isoformat(),
            }
        return _sanitize_body_composition(latest_data)

    async def get_activities(
        self, start: int = 0, limit: int = 10
    ) -> list[dict[str, Any]]:
        """Get the most recent activities regardless of age (newest first)."""
        params = {"start": start, "limit": limit}
        data = await self._request("GET", ACTIVITIES_URL, params=params)
        return data if isinstance(data, list) else []

    async def get_activity(self, activity_id: int) -> dict[str, Any]:
        """Get the summary for a single activity.

        Unlike the activities list, this response carries the e-bike
        (ANT+ LEV) fields such as eBikeBatteryRemaining.
        """
        activity_id = _validate_positive_int(activity_id, "activity_id")
        url = f"{ACTIVITY_DETAILS_URL}/{activity_id}"
        data = await self._request("GET", url)
        return data if isinstance(data, dict) else {}

    # How many consecutive empty polls to accept for a given activity before
    # treating it as a ride that genuinely has no e-bike data (e.g. a normal
    # bike, not an ANT+ LEV e-bike). Below this threshold, an empty result is
    # re-fetched on the next poll instead of being cached, since Garmin's
    # backend can take a poll or two to propagate the summary fields for a
    # brand-new activity. Once the threshold is hit, the empty result
    # is cached like a hit would be, so a normal bike doesn't pay for an
    # extra API call on every single poll forever.
    _EBIKE_FIELDS_EMPTY_RETRY_LIMIT = 3

    async def _get_summary_fields(self, activity_id: int) -> dict[str, Any]:
        """Per-activity fields that only the summary endpoint carries.

        E-bike (ANT+ LEV) fields and Connect IQ measurements (developer
        fields written by Connect IQ apps) never appear in the activities
        list. One call per new activity, cached (see _PerActivityCache).
        """

        async def _fetch(activity_id: int) -> dict[str, Any]:
            summary = await self._safe_call(self.get_activity, activity_id) or {}
            # Fields have been observed at the top level; check summaryDTO too
            source = {**(summary.get("summaryDTO") or {}), **summary}
            fields = {
                key: source[key]
                for key in (*EBIKE_ACTIVITY_KEYS, *CYCLING_SUMMARY_KEYS)
                if source.get(key) is not None
            }
            if source.get("connectIQMeasurements"):
                fields["connectIQMeasurements"] = source["connectIQMeasurements"]
            return fields

        return await self._summary_fields_cache.get(activity_id, _fetch)

    async def get_activity_connect_iq_display_info(self, activity_id: int) -> list[Any]:
        """Get the Connect IQ field definitions used in an activity.

        One entry per Connect IQ app, with its data field definitions
        (label and unit keys, precision, sort order) and the strings those
        keys resolve to. The values themselves are in
        ``get_activity()["connectIQMeasurements"]``; fetch_activity_data
        joins the two into ``lastActivity["connectIQFields"]``. Returns an
        empty list for activities without Connect IQ fields.
        """
        _validate_positive_int(activity_id, "activity_id")
        url = f"{ACTIVITY_DETAILS_URL}/{activity_id}/connectIQDisplayInfo"
        data = await self._request("GET", url)
        return data if isinstance(data, list) else []

    async def _get_connect_iq_fields(
        self, activity_id: int, measurements: list[Any]
    ) -> list[dict[str, Any]]:
        """Resolved Connect IQ fields; the definitions cost one call per activity."""

        async def _fetch(activity_id: int) -> list[Any]:
            return (
                await self._safe_call(
                    self.get_activity_connect_iq_display_info, activity_id
                )
                or []
            )

        display_info = await self._connect_iq_cache.get(activity_id, _fetch)
        return _merge_connect_iq_fields(measurements, display_info)

    async def get_activity_details(
        self, activity_id: int, max_chart_size: int = 100, max_poly_size: int = 4000
    ) -> dict[str, Any]:
        """Get detailed activity information including polyline."""
        activity_id = _validate_positive_int(activity_id, "activity_id")
        url = f"{ACTIVITY_DETAILS_URL}/{activity_id}/details"
        params = {"maxChartSize": max_chart_size, "maxPolylineSize": max_poly_size}
        data = await self._request("GET", url, params=params)
        return data if isinstance(data, dict) else {}

    async def get_activity_hr_in_timezones(
        self, activity_id: int
    ) -> list[dict[str, Any]]:
        """Get heart rate time in zones for an activity.

        Returns a list of HR zones with time spent in each zone.
        Example: [{"zoneName": "Zone 1", "secsInZone": 300}, ...]
        """
        activity_id = _validate_positive_int(activity_id, "activity_id")
        url = f"{ACTIVITY_DETAILS_URL}/{activity_id}/hrTimeInZones"
        data = await self._request("GET", url)
        return data if isinstance(data, list) else []

    async def get_workouts(
        self, start: int = 0, limit: int = 10
    ) -> list[dict[str, Any]]:
        """Get the workout library (workouts created/saved, not when scheduled).

        Use get_scheduled_workouts for the training calendar.
        """
        params = {"start": start, "limit": limit}
        data = await self._request("GET", WORKOUTS_URL, params=params)
        if isinstance(data, dict):
            return data.get("workouts", [])
        return data if isinstance(data, list) else []

    async def get_workout(self, workout_id: int) -> dict[str, Any]:
        """Get one workout's full definition: segments, steps and targets."""
        workout_id = _validate_positive_int(workout_id, "workout_id")
        data = await self._request("GET", f"{WORKOUT_URL}/{workout_id}")
        return data if isinstance(data, dict) else {}

    async def get_adaptive_workout(self, workout_uuid: str) -> dict[str, Any]:
        """Get one training plan workout's definition by its UUID.

        Garmin Coach / adaptive plan workouts have no workoutId, so get_workout
        can't read them. The UUIDs come from get_training_plan_workouts.
        """
        if not isinstance(workout_uuid, str) or not _UUID_PATTERN.fullmatch(
            workout_uuid
        ):
            raise ValueError("workout_uuid must be a UUID")
        data = await self._request("GET", f"{ADAPTIVE_WORKOUT_URL}/{workout_uuid}")
        return data if isinstance(data, dict) else {}

    async def get_training_plan_workouts(
        self, target_date: date | None = None
    ) -> list[dict[str, Any]]:
        """Get the active training plans' workouts around a date.

        Each has a scheduleDate, workoutUuid, workoutName and, when Garmin
        knows them, estimatedDurationInSecs and estimatedDistanceInMeters.
        Empty without an active plan.
        """
        day = target_date or self.today()
        query = (
            f'query{{trainingPlanScalar(calendarDate:"{day.isoformat()}", '
            'lang:"en-US", firstDayOfWeek:"monday")}'
        )
        answer = await self._post_request(
            GRAPHQL_URL, {"query": query}, log_failure=False
        )
        data = answer.get("data") if isinstance(answer, dict) else None
        plan_data = data.get("trainingPlanScalar") if isinstance(data, dict) else None
        plans = (
            plan_data.get("trainingPlanWorkoutScheduleDTOS")
            if isinstance(plan_data, dict)
            else None
        )
        return [
            workout
            for plan in (plans if isinstance(plans, list) else [])
            if isinstance(plan, dict)
            for workout in plan.get("workoutScheduleSummaries") or []
            if isinstance(workout, dict)
        ]

    async def _plan_call(
        self, key: str, func: Any, arg: Any, max_age: float = _SLOW_CACHE_SECONDS
    ) -> Any:
        """A cached training plan request; None when Garmin refuses it.

        Refusals are cached too and only logged at debug level: plan details
        are an extra, without them everything else stays as it is.
        """
        cached = self._plan_cache.get(key)
        if cached and time.monotonic() - cached[0] < max_age:
            return cached[1]
        try:
            value = await func(arg)
        except GarminAuthError:
            raise
        except GarminConnectError as err:
            _LOGGER.debug("Training plan workout not available: %s", err)
            if getattr(err, "status_code", None) is None:
                return None  # no answer from Garmin: try again next poll
            value = None
        self._plan_cache[key] = (time.monotonic(), value)
        return value

    async def _add_plan_details(self, items: list[dict[str, Any]]) -> None:
        """Add duration, distance and steps to scheduled items without a workoutId.

        Garmin changes a plan along the way. The calendar shows that on every
        poll, so plan answers are only reused while the calendar is the same.
        """
        plan_items = [(i.get("date"), i.get("id"), i.get("title")) for i in items]
        if plan_items != self._plan_items:
            self._plan_items = plan_items
            self._plan_cache.clear()
            self._plan_is_behind = False

        max_age = (
            _PLAN_MISMATCH_SECONDS if self._plan_is_behind else _SLOW_CACHE_SECONDS
        )
        plan_workouts: list[dict[str, Any]] = []
        for day_str in dict.fromkeys(i.get("date") or "" for i in items):
            # One answer can cover several days; don't ask again for those.
            if any(str(w.get("scheduleDate"))[:10] == day_str for w in plan_workouts):
                continue
            try:
                day = date.fromisoformat(day_str)
            except ValueError:
                continue
            answer = await self._plan_call(
                f"day_{day}", self.get_training_plan_workouts, day, max_age
            )
            plan_workouts += [w for w in answer or [] if w not in plan_workouts]

        titles = {i.get("title") for i in items}
        self._plan_is_behind = False
        for item in items:
            match, behind = _match_plan_workout(item, plan_workouts, titles)
            self._plan_is_behind |= behind
            for key in (
                "workoutUuid",
                "estimatedDurationInSecs",
                "estimatedDistanceInMeters",
            ):
                if match.get(key) is not None:
                    item[key] = match[key]
            uuid = match.get("workoutUuid")
            if not isinstance(uuid, str) or not _UUID_PATTERN.fullmatch(uuid):
                continue
            # With the estimates in the key: other ones mean a changed workout.
            detail = await self._plan_call(
                f"workout_{uuid}_{match.get('estimatedDurationInSecs')}"
                f"_{match.get('estimatedDistanceInMeters')}",
                self.get_adaptive_workout,
                uuid,
            )
            if detail:
                fields = _workout_detail_fields(detail)
                if not fields["workoutSteps"]:
                    del fields["workoutSteps"]
                item.update(fields)

    async def _add_workout_details(self, items: list[dict[str, Any]]) -> None:
        """Add estimates, steps and targets to scheduled workouts, in place.

        Soonest first. What doesn't fit in _WORKOUT_DETAIL_SECONDS is left out;
        answers are cached, so the next poll continues from there.
        """
        # Not within the time limit: a refresh must not be cut off halfway.
        await self._ensure_token_fresh()
        try:
            async with asyncio.timeout(_WORKOUT_DETAIL_SECONDS):
                await self._fetch_workout_details(items)
        except TimeoutError:
            _LOGGER.debug("Workout details took too long, continuing without the rest")

    async def _fetch_workout_details(self, items: list[dict[str, Any]]) -> None:
        """The requests of _add_workout_details."""
        plan_items = []
        for item in items:
            workout_id = item.get("workoutId")
            if (
                isinstance(workout_id, bool)
                or not isinstance(workout_id, int)
                or workout_id <= 0
            ):
                # Adaptive/Coach items: theirs come from the training plan.
                plan_items.append(item)
                continue
            detail = await self._cached_safe_call(
                f"workout_{workout_id}", self.get_workout, workout_id
            )
            if detail:
                item.update(_workout_detail_fields(detail))
        await self._add_plan_details(plan_items)

    async def get_scheduled_workouts(self, year: int, month: int) -> dict[str, Any]:
        """Get the training calendar for a given year and month (1-12).

        Both self-scheduled workouts and Garmin Coach / adaptive training
        plan sessions appear here --
        get_workouts only has the workout library, never when (or whether)
        something is scheduled.

        Confirmed against a real Coach plan: Garmin only "commits" a day's
        session onto this calendar shortly before it happens -- a plan's
        later sessions this same week can be entirely absent here even
        though the Garmin Connect app already shows them (it reads the
        adaptive plan's own detail for that). See
        get_adaptive_training_plan_by_id for the fuller look-ahead.
        """
        year = _validate_positive_int(year, "year")
        if not 1 <= month <= 12:
            raise ValueError(f"month must be between 1 and 12, got: {month}")
        # Garmin's API is 0-indexed for month on this endpoint specifically.
        url = f"{CALENDAR_URL}/{year}/month/{month - 1}"
        data = await self._request("GET", url)
        return data if isinstance(data, dict) else {}

    async def get_training_plans(self) -> Any:
        """Get the user's training plans (e.g. an active Garmin Coach plan).

        Response shape is not verified against a real account yet --
        exploratory.
        """
        return await self._request("GET", TRAINING_PLANS_URL)

    async def get_adaptive_training_plan_by_id(self, plan_id: int) -> dict[str, Any]:
        """Get an adaptive (Garmin Coach) training plan's own detail.

        Ported from python-garminconnect; response shape not verified
        against a real account. The plan's goal event comes from
        get_upcoming_events.
        """
        plan_id = _validate_positive_int(plan_id, "plan_id")
        url = f"{ADAPTIVE_TRAINING_PLAN_URL}/{plan_id}"
        data = await self._request("GET", url)
        return data if isinstance(data, dict) else {}

    async def get_upcoming_events(
        self, days_forward: int = 365, limit: int = 10
    ) -> list[dict[str, Any]]:
        """Get upcoming calendar events: races, plan goal events, the primary event.

        Each event carries eventCustomization (isPrimaryEvent, trainingPlanId,
        trainingPlanType, projected/predicted race time).
        """
        days_forward = _validate_positive_int(days_forward, "days_forward")
        limit = _validate_positive_int(limit, "limit")
        params = {"numDaysForward": days_forward, "limit": limit}
        data = await self._request(
            "GET", f"{CALENDAR_EVENTS_URL}/upcoming", params=params
        )
        return data if isinstance(data, list) else []

    async def get_hydration_data(
        self, target_date: date | None = None
    ) -> dict[str, Any]:
        """Get hydration data for a date."""
        if target_date is None:
            target_date = self.today()

        url = f"{HYDRATION_URL}/{target_date.isoformat()}"
        data = await self._request("GET", url)
        return data if isinstance(data, dict) else {}

    async def get_training_readiness(
        self, target_date: date | None = None
    ) -> dict[str, Any]:
        """Get the newest training readiness entry of a day.

        Garmin adds an entry on every recalculation (overnight, after waking
        up, after exercise); the newest is the one Garmin Connect shows.
        """
        if target_date is None:
            target_date = self.today()

        url = f"{TRAINING_READINESS_URL}/{target_date.isoformat()}"
        data = await self._request("GET", url)
        if isinstance(data, list):
            # ISO 8601 timestamps in UTC, so they sort as strings
            data = max(data, key=lambda e: e.get("timestamp") or "", default={})
        return data if isinstance(data, dict) else {}

    async def get_training_status(
        self, target_date: date | None = None
    ) -> dict[str, Any]:
        """Get training status data."""
        if target_date is None:
            target_date = self.today()

        url = f"{TRAINING_STATUS_URL}/{target_date.isoformat()}"
        data = await self._request("GET", url)
        return data if isinstance(data, dict) else {}

    async def get_endurance_score(
        self, target_date: date | None = None
    ) -> dict[str, Any]:
        """Get endurance score."""
        if target_date is None:
            target_date = self.today()

        params = {"calendarDate": target_date.isoformat()}
        data = await self._request("GET", ENDURANCE_SCORE_URL, params=params)
        return data if isinstance(data, dict) else {}

    async def get_hill_score(self, target_date: date | None = None) -> dict[str, Any]:
        """Get hill score."""
        if target_date is None:
            target_date = self.today()

        params = {"calendarDate": target_date.isoformat()}
        data = await self._request("GET", HILL_SCORE_URL, params=params)
        return data if isinstance(data, dict) else {}

    async def get_fitness_age(self, target_date: date | None = None) -> dict[str, Any]:
        """Get fitness age data."""
        if target_date is None:
            target_date = self.today()

        url = f"{FITNESS_AGE_URL}/{target_date.isoformat()}"
        data = await self._request("GET", url)
        return data if isinstance(data, dict) else {}

    async def get_lactate_threshold(self) -> dict[str, Any]:
        """Get lactate threshold data."""
        data = await self._request("GET", LACTATE_THRESHOLD_URL)
        if isinstance(data, list):
            merged: dict[str, Any] = {}
            for item in data:
                if isinstance(item, dict):
                    merged.update({k: v for k, v in item.items() if v is not None})
            return merged
        return data if isinstance(data, dict) else {}

    async def get_sensors(self) -> list[dict[str, Any]]:
        """Get paired ANT+/BLE sensors and their battery status."""
        data = await self._request("GET", SENSORS_URL)
        return data if isinstance(data, list) else []

    async def get_power_to_weight(
        self, target_date: date | None = None
    ) -> list[dict[str, Any]]:
        """Get power-to-weight (FTP) data for a date."""
        if target_date is None:
            target_date = self.today()

        url = f"{POWER_TO_WEIGHT_URL}/{target_date.isoformat()}"
        data = await self._request("GET", url)
        return data if isinstance(data, list) else []

    async def get_devices(self) -> list[dict[str, Any]]:
        """Get list of connected Garmin devices."""
        data = await self._request("GET", DEVICES_URL)
        return data if isinstance(data, list) else []

    async def get_device_solar_data(
        self, device_id: int, target_date: date | None = None
    ) -> dict[str, Any]:
        """Get solar input data for a solar-capable device.

        Returns the deviceSolarInput dict with solarDailyDataDTOs containing
        solarInputReadings (solarUtilization %, activityTimeGainMs) per reading.
        Empty dict for devices without solar charging.

        Garmin can answer this endpoint with 207 Multi-Status, so a 207 is
        read like a 200: its deviceSolarInput when the body has one, else an
        empty dict.
        """
        device_id = _validate_positive_int(device_id, "device_id")
        if target_date is None:
            target_date = self.today()

        day = target_date.isoformat()
        url = f"{DEVICE_SOLAR_URL}/{device_id}/{day}/{day}"
        params = {"singleDayView": "true"}
        data = await self._request("GET", url, params=params, ok_statuses=(200, 207))
        if isinstance(data, dict):
            solar_input = data.get("deviceSolarInput")
            if isinstance(solar_input, dict):
                return solar_input
        return {}

    async def get_device_last_used(self) -> dict[str, Any]:
        """Get the last used device and its last upload (sync) time.

        Returns dict with lastUsedDeviceName, lastUsedDeviceApplicationKey,
        userDeviceId, imageUrl and lastSyncTime (UTC datetime converted from
        lastUsedDeviceUploadTime epoch milliseconds).
        """
        data = await self._request("GET", DEVICE_LAST_USED_URL)
        if not isinstance(data, dict):
            return {}
        upload_ms = data.pop("lastUsedDeviceUploadTime", None)
        if upload_ms is not None:
            data["lastSyncTime"] = datetime.fromtimestamp(upload_ms / 1000, tz=UTC)
        return data

    async def get_goals(self, status: str = "active") -> list[dict[str, Any]]:
        """Get goals by status (active, future, past)."""
        params = {"status": status}
        data = await self._request("GET", GOALS_URL, params=params)
        return data if isinstance(data, list) else []

    async def get_lifetime_totals(self) -> dict[str, Any]:
        """Get lifetime totals: distance (m), steps, calories, active days."""
        profile = await self.get_user_profile()
        url = f"{LIFETIME_TOTALS_URL}/{quote(profile.display_name, safe='')}"
        data = await self._request("GET", url)
        return data if isinstance(data, dict) else {}

    async def get_earned_badges(self) -> list[dict[str, Any]]:
        """Get earned badges."""
        data = await self._request("GET", BADGES_URL)
        return data if isinstance(data, list) else []

    async def get_dogs(self) -> list[dict[str, Any]]:
        """Get the dog profiles on the account.

        Garmin's animal service returns no names, only IDs. Each entry is
        {"id": animalProfileId, "exclude_physio": excludePhysio}.
        """
        data = await self._request("GET", ANIMAL_URL)
        if not isinstance(data, list):
            return []
        return [
            {
                "id": animal.get("animalProfileId"),
                "exclude_physio": animal.get("excludePhysio"),
            }
            for animal in data
            if isinstance(animal, dict)
            and animal.get("animalType") == "DOG"
            and isinstance(animal.get("animalProfileId"), int)
            and not isinstance(animal.get("animalProfileId"), bool)
        ]

    async def get_gear_list(self) -> list[dict[str, Any]]:
        """Get all active and retired gear, with usage totals (gear v2).

        Each entry carries distanceUsedMeters, durationUsedSeconds,
        numActivitiesLinked, daysUsed and notes, so no per-gear stats call
        is needed. uuids are dashed.
        """
        params = {"start": 0, "limit": 100, "gearStatuses": ["ACTIVE", "RETIRED"]}
        data = await self._request("GET", f"{GEAR_BASE_URL}/v2/list", params=params)
        return data if isinstance(data, list) else []

    async def get_gear_details(self, gear_uuid: str) -> dict[str, Any]:
        """Get one piece of gear (gear v2), including associatedActivityTypes."""
        gear_uuid = _dashed_uuid(_validate_uuid(gear_uuid, "gear_uuid"))
        data = await self._request("GET", f"{GEAR_BASE_URL}/v2/{gear_uuid}")
        return data if isinstance(data, dict) else {}

    async def get_gear_defaults(self, user_profile_id: int) -> list[dict[str, Any]]:
        """Get default gear settings."""
        user_profile_id = _validate_positive_int(user_profile_id, "user_profile_id")
        url = f"{GEAR_DEFAULTS_URL}/{user_profile_id}/activityTypes"
        data = await self._request("GET", url)
        return data if isinstance(data, list) else []

    async def get_blood_pressure(
        self, start_date: date, end_date: date
    ) -> dict[str, Any]:
        """Get blood pressure data for a date range."""
        url = f"{BLOOD_PRESSURE_URL}/{start_date.isoformat()}/{end_date.isoformat()}"
        # includeAll must be string "true" (not boolean) for requests params
        params = {"includeAll": "true"}
        data = await self._request("GET", url, params=params)
        return data if isinstance(data, dict) else {}

    async def get_menstrual_data(
        self, target_date: date | None = None
    ) -> dict[str, Any]:
        """Get menstrual cycle data."""
        if target_date is None:
            target_date = self.today()

        url = f"{MENSTRUAL_URL}/{target_date.isoformat()}"
        # Garmin uses todayDate to tell recorded days from predicted ones.
        params = {"todayDate": self.today().isoformat()}
        data = await self._request("GET", url, params=params)
        return data if isinstance(data, dict) else {}

    async def get_menstrual_calendar(
        self, start_date: date | None = None, end_date: date | None = None
    ) -> dict[str, Any]:
        """Get menstrual cycle calendar data with predictions.

        Returns cycle summaries including predicted cycles.
        """
        if start_date is None:
            start_date = self.today() - timedelta(days=30)
        if end_date is None:
            end_date = self.today() + timedelta(days=59)

        if start_date > end_date:
            raise ValueError("start_date cannot be after end_date")

        # Garmin rejects windows of 92+ days (counted inclusively).
        if (end_date - start_date).days > 89:
            end_date = start_date + timedelta(days=89)

        url = MENSTRUAL_CALENDAR_URL.format(
            start_date=start_date.isoformat(), end_date=end_date.isoformat()
        )

        data = await self._request("GET", url)
        return data if isinstance(data, dict) else {}

    async def get_nutrition_log(
        self, target_date: date | None = None
    ) -> dict[str, Any]:
        """Fetch the daily nutrition log (Connect+ feature).

        Returns {} when the account has no nutrition setup (endpoint 404s).
        """
        if target_date is None:
            target_date = self.today()
        data = await self._request(
            "GET",
            f"{NUTRITION_LOGS_URL}/{target_date.isoformat()}",
            params=_NUTRITION_LOG_PARAMS,
        )
        return data if isinstance(data, dict) else {}

    async def _get_user_summary_raw(
        self, target_date: date | None = None
    ) -> dict[str, Any]:
        """Get daily summary as raw dict for flat data output."""
        if target_date is None:
            target_date = self.today()

        profile = await self.get_user_profile()
        # display_name comes from the server; quote it so a hostile response
        # cannot alter the request path.
        url = f"{USER_SUMMARY_URL}/{quote(profile.display_name, safe='')}"
        params = {"calendarDate": target_date.isoformat()}
        data = await self._request("GET", url, params=params)
        if not isinstance(data, dict):
            return {}
        self._learn_utc_offset(data)
        return data

    async def get_daily_heart_rate(self, target_date: date) -> dict[str, Any]:
        """Get a day's heart rate: resting/min/max and the sampled values."""
        profile = await self.get_user_profile()
        url = f"{DAILY_HEART_RATE_URL}/{quote(profile.display_name, safe='')}"
        params = {"date": target_date.isoformat()}
        data = await self._request("GET", url, params=params)
        return data if isinstance(data, dict) else {}

    async def get_body_battery_timeline(
        self, target_date: date | None = None
    ) -> list[dict[str, Any]]:
        """Get a day's Body Battery samples as [{time, value}], times in UTC.

        About one sample every 3 minutes. They only reach Garmin when the
        watch syncs.
        """
        if target_date is None:
            target_date = self.today()
        url = f"{DAILY_STRESS_URL}/{target_date.isoformat()}"
        data = await self._request("GET", url)
        return _body_battery_series(data) if isinstance(data, dict) else []

    async def get_move_iq_events(
        self, target_date: date | None = None
    ) -> list[dict[str, Any]]:
        """Get a day's Move IQ events: activities the watch detected on its own.

        These are not saved activities; Garmin Connect shows them in the
        day's timeline only.
        """
        if target_date is None:
            target_date = self.today()
        params = {"calendarDate": target_date.isoformat()}
        data = await self._request("GET", DAILY_EVENTS_URL, params=params)
        return data if isinstance(data, list) else []

    async def get_latest_heart_rate(self) -> dict[str, Any]:
        """The newest heart rate sample and when it was measured (UTC).

        Returns {"latestHeartRate": bpm, "latestHeartRateTime": datetime},
        or {} without samples. Right after midnight today has none yet, so
        yesterday's last sample is used. Samples only reach Garmin when the
        watch syncs, so this is never live heart rate.
        """
        today = self.today()
        for day in (today, today - timedelta(days=1)):
            sample = _latest_heart_rate_sample(await self.get_daily_heart_rate(day))
            if sample:
                return sample
        return {}

    async def get_daily_summary(self, target_date: date) -> dict[str, Any]:
        """Get Garmin's daily summary for any date, as Garmin returns it.

        Steps, distance, calories, heart rate, stress, Body Battery,
        intensity minutes, respiration and floors for that day; one API call.
        For a past day this is the final summary, including data the watch
        synced after midnight.
        """
        if not isinstance(target_date, date):
            raise ValueError(f"target_date must be a date, got {target_date!r}")
        return await self._get_user_summary_raw(target_date)

    async def get_sleep_data(self, target_date: date) -> dict[str, Any]:
        """Get Garmin's sleep record for any date, as Garmin returns it.

        The night that ends on that date: dailySleepDTO totals plus the
        overnight series, e.g. Pulse Ox per minute
        (wellnessEpochSPO2DataDTOList), heart rate (sleepHeartRate),
        respiration (wellnessEpochRespirationDataDTOList), movement
        (sleepMovement), sleep stages (sleepLevels), restless moments, stress,
        Body Battery and HRV. One API call. Without sleep for that date Garmin
        still returns a dailySleepDTO, with its totals set to None and most
        series left out.
        """
        if not isinstance(target_date, date):
            raise ValueError(f"target_date must be a date, got {target_date!r}")
        return await self._get_sleep_data_raw(target_date)

    async def _get_sleep_data_raw(
        self, target_date: date | None = None
    ) -> dict[str, Any]:
        """Get sleep data as raw dict for flat data output."""
        if target_date is None:
            target_date = self.today()

        url = SLEEP_URL
        params = {"date": target_date.isoformat(), "nonSleepBufferMinutes": 60}
        data = await self._request("GET", url, params=params)
        return data if isinstance(data, dict) else {}

    async def _get_hrv_data_raw(
        self, target_date: date | None = None
    ) -> dict[str, Any]:
        """Get HRV data as raw dict for flat data output."""
        if target_date is None:
            target_date = self.today()

        url = f"{HRV_URL}/{target_date.isoformat()}"
        data = await self._request("GET", url)
        return data if isinstance(data, dict) else {}

    async def get_device_alarms(
        self, devices: list[dict[str, Any]] | None = None
    ) -> list[dict[str, Any]]:
        """Get device alarms from all devices.

        Alarms are stored in device settings, not at a separate endpoint.
        This mirrors python-garminconnect's approach.
        Note: Not all devices sync alarms to Garmin Connect cloud.

        Args:
            devices: Optional pre-fetched device list to avoid an extra API call.
        """
        alarms: list[dict[str, Any]] = []
        if devices is None:
            devices = await self._safe_call(self.get_devices)
        if devices:
            for device in devices:
                device_id = device.get("deviceId")
                if device_id:
                    settings = await self._safe_call(
                        self.get_device_settings, device_id
                    )
                    if settings:
                        device_alarms = settings.get("alarms")
                        if device_alarms:
                            alarms.extend(device_alarms)
        return alarms

    async def get_device_settings(self, device_id: int) -> dict[str, Any]:
        """Get device settings for a specific device."""
        device_id = _validate_positive_int(device_id, "device_id")
        url = f"{GARMIN_CONNECT_API}/device-service/deviceservice/device-info/settings/{device_id}"
        data = await self._request("GET", url)
        return data if isinstance(data, dict) else {}

    async def get_morning_training_readiness(
        self, target_date: date | None = None
    ) -> dict[str, Any]:
        """Get morning training readiness (AFTER_WAKEUP_RESET context).

        This filters the regular training readiness data for entries
        with inputContext == 'AFTER_WAKEUP_RESET'.
        """
        if target_date is None:
            target_date = self.today()

        url = f"{TRAINING_READINESS_URL}/{target_date.isoformat()}"
        data = await self._request("GET", url)

        if isinstance(data, list):
            morning_entry = next(
                (e for e in data if e.get("inputContext") == "AFTER_WAKEUP_RESET"),
                None,
            )
            if morning_entry is None:
                _LOGGER.debug(
                    "No AFTER_WAKEUP_RESET context found in training readiness list"
                )
            return morning_entry or {}

        return data if isinstance(data, dict) else {}

    # ========== Write/Service Methods ==========

    @staticmethod
    def _json_body(response: HttpResponse, what: str) -> dict[str, Any]:
        """Parse a write call's JSON body; a non-JSON 2xx is an API error."""
        try:
            return cast(dict[str, Any], response.json())
        except ValueError as err:
            raise GarminAPIError(
                f"{what}: invalid JSON response", response.status_code
            ) from err

    async def _post_request(
        self,
        url: str,
        json_data: dict[str, Any] | None = None,
        *,
        log_failure: bool = True,
    ) -> dict[str, Any]:
        """Make authenticated POST request."""
        if not self._auth.is_authenticated:
            raise GarminAuthError("Not authenticated")
        # Proactively refresh if token is expiring soon
        await self._ensure_token_fresh()

        headers = self._auth.get_api_headers()
        headers.update(DEFAULT_HEADERS)
        headers["Content-Type"] = "application/json"

        _assert_safe_url(url)
        full_url = self._get_url(url)
        _LOGGER.debug("POST %s", full_url)

        async def _do_post(hdrs: dict[str, str]) -> HttpResponse:
            return await self._http.request(
                "POST", full_url, headers=hdrs, json=json_data, timeout=30
            )

        sent_token = self._auth.di_token
        response = await _do_post(headers)

        if response.status_code == 401:
            _LOGGER.debug("401 on POST - attempting token refresh")
            refreshed = await self._auth.refresh_session(rejected_token=sent_token)
            if not refreshed:
                raise self._session_expired_error()
            headers = self._auth.get_api_headers()
            headers.update(DEFAULT_HEADERS)
            headers["Content-Type"] = "application/json"
            response = await _do_post(headers)

        if response.status_code not in (200, 201, 204):
            if log_failure:
                _LOGGER.error("POST failed %s", response.status_code)
            raise GarminAPIError(
                f"POST failed: {response.status_code}", response.status_code
            )

        if response.status_code == 204:
            return {}

        return self._json_body(response, "POST")

    async def _put_request(
        self,
        url: str,
        json_data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Make authenticated PUT request."""
        if not self._auth.is_authenticated:
            raise GarminAuthError("Not authenticated")
        # Proactively refresh if token is expiring soon
        await self._ensure_token_fresh()

        headers = self._auth.get_api_headers()
        headers.update(DEFAULT_HEADERS)
        if json_data is not None:
            headers["Content-Type"] = "application/json"

        _assert_safe_url(url)
        full_url = self._get_url(url)
        _LOGGER.debug("PUT %s", full_url)

        async def _do_put(hdrs: dict[str, str]) -> HttpResponse:
            return await self._http.request(
                "PUT", full_url, headers=hdrs, json=json_data, timeout=30
            )

        sent_token = self._auth.di_token
        response = await _do_put(headers)

        if response.status_code == 401:
            _LOGGER.debug("401 on PUT - attempting token refresh")
            refreshed = await self._auth.refresh_session(rejected_token=sent_token)
            if not refreshed:
                raise self._session_expired_error()
            headers = self._auth.get_api_headers()
            headers.update(DEFAULT_HEADERS)
            if json_data is not None:
                headers["Content-Type"] = "application/json"
            response = await _do_put(headers)

        if response.status_code not in (200, 201, 204):
            raise GarminAPIError(
                f"PUT failed: {response.status_code}", response.status_code
            )

        if response.status_code == 204:
            return {}

        return self._json_body(response, "PUT")

    async def _delete_request(self, url: str) -> dict[str, Any]:
        """Make a DELETE request to the Garmin API."""
        if not self._auth.is_authenticated:
            raise GarminAuthError("Not authenticated")
        await self._ensure_token_fresh()

        headers = self._auth.get_api_headers()
        headers.update(DEFAULT_HEADERS)

        _assert_safe_url(url)
        full_url = self._get_url(url)
        _LOGGER.debug("DELETE %s", full_url)

        async def _do_delete(hdrs: dict[str, str]) -> HttpResponse:
            return await self._http.request(
                "DELETE", full_url, headers=hdrs, timeout=30
            )

        sent_token = self._auth.di_token
        response = await _do_delete(headers)

        if response.status_code == 401:
            if not await self._auth.refresh_session(rejected_token=sent_token):
                raise self._session_expired_error()
            headers = self._auth.get_api_headers()
            headers.update(DEFAULT_HEADERS)
            response = await _do_delete(headers)

        if response.status_code not in (200, 204):
            raise GarminAPIError(
                f"DELETE failed: {response.status_code}", response.status_code
            )

        if response.status_code == 204:
            return {}

        return self._json_body(response, "DELETE")

    async def _upload_fit_file(
        self, fit_data: bytes, filename: str = "data.fit"
    ) -> dict[str, Any]:
        """Upload FIT file data to Garmin Connect.

        Args:
            fit_data: FIT file bytes
            filename: Name for the upload
        """
        if not self._auth.is_authenticated:
            raise GarminAuthError("Not authenticated")
        await self._ensure_token_fresh()

        headers = self._auth.get_api_headers()
        headers.update(DEFAULT_HEADERS)

        full_url = self._get_url(UPLOAD_URL)
        _LOGGER.debug("Uploading FIT file: %s (%d bytes)", filename, len(fit_data))

        async def _do_upload(hdrs: dict[str, str]) -> HttpResponse:
            files = {
                "file": (
                    _sanitize_filename(filename),
                    fit_data,
                    "application/octet-stream",
                )
            }
            return await self._http.request(
                "POST", full_url, headers=hdrs, files=files, timeout=60
            )

        sent_token = self._auth.di_token
        response = await _do_upload(headers)

        if response.status_code == 401:
            if not await self._auth.refresh_session(rejected_token=sent_token):
                raise self._session_expired_error()
            headers = self._auth.get_api_headers()
            headers.update(DEFAULT_HEADERS)
            response = await _do_upload(headers)

        if response.status_code not in (200, 201):
            raise GarminAPIError(
                f"FIT upload failed: {response.status_code}", response.status_code
            )

        return self._json_body(response, "FIT upload")

    async def set_blood_pressure(
        self,
        systolic: int,
        diastolic: int,
        pulse: int | None = None,
        timestamp: str | None = None,
        notes: str = "",
    ) -> dict[str, Any]:
        """Add blood pressure measurement.

        Args:
            systolic: Systolic blood pressure (70-260)
            diastolic: Diastolic blood pressure (40-150)
            pulse: Pulse rate (20-250). Optional - Garmin Connect's own UI
                accepts a blood pressure entry without a heart rate.
            timestamp: ISO timestamp (defaults to now; naive means Garmin local time)
            notes: Optional notes
        """
        checks = [("systolic", systolic, 70, 260), ("diastolic", diastolic, 40, 150)]
        if pulse is not None:
            checks.append(("pulse", pulse, 20, 250))
        for name, val, lo, hi in checks:
            if isinstance(val, bool) or not isinstance(val, int) or not lo <= val <= hi:
                raise ValueError(f"{name} must be an int in [{lo}, {hi}]")

        _LOGGER.debug(
            "set_blood_pressure called with systolic=%s, diastolic=%s, pulse=%s, timestamp=%s",
            systolic,
            diastolic,
            pulse,
            timestamp,
        )

        dt = self._parse_local_timestamp(timestamp)
        dt_gmt = dt.astimezone(UTC)

        def fmt_ts(d: datetime) -> str:
            """Format timestamp with milliseconds precision like python-garminconnect."""
            return d.replace(tzinfo=None).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]

        payload = {
            "measurementTimestampLocal": fmt_ts(dt),
            "measurementTimestampGMT": fmt_ts(dt_gmt),
            "systolic": systolic,
            "diastolic": diastolic,
            "sourceType": "MANUAL",
            "notes": notes,
        }
        if pulse is not None:
            payload["pulse"] = pulse

        _LOGGER.debug("Blood pressure payload: %s", payload)
        return await self._post_request(BLOOD_PRESSURE_SET_URL, payload)

    async def set_hydration(
        self,
        value_in_ml: float,
        cdate: str | None = None,
        timestamp: str | None = None,
    ) -> dict[str, Any]:
        """Log hydration intake.

        Args:
            value_in_ml: Amount in millilitres (positive to add, negative to subtract, max 10000)
            cdate: Calendar date YYYY-MM-DD (defaults to the timestamp's date;
                on its own, logs at midnight of that date)
            timestamp: ISO timestamp, with or without milliseconds (defaults to
                now; naive means Garmin local time)
        """
        if isinstance(value_in_ml, bool) or not isinstance(value_in_ml, numbers.Real):
            raise ValueError("value_in_ml must be a number")
        value_in_ml = float(value_in_ml)
        if not math.isfinite(value_in_ml):
            raise ValueError("value_in_ml must be a finite number")
        if abs(value_in_ml) > 10000:
            raise ValueError("Hydration value cannot exceed 10000 mL")

        if cdate is not None:
            cdate = date.fromisoformat(cdate).isoformat()
        if timestamp is None and cdate is not None:
            dt = datetime.fromisoformat(cdate).replace(tzinfo=self._local_tz())
        else:
            dt = self._parse_local_timestamp(timestamp)
        if cdate is not None and dt.date().isoformat() != cdate:
            raise ValueError(
                f"timestamp date ({dt.date().isoformat()}) doesn't match cdate ({cdate})"
            )
        cdate = dt.date().isoformat()
        timestamp = dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}"

        payload: dict[str, Any] = {
            "calendarDate": cdate,
            "timestampLocal": timestamp,
            "valueInML": value_in_ml,
        }
        profile = await self._safe_call(self.get_user_profile)
        if profile and profile.profile_id:
            payload["userProfileId"] = profile.profile_id

        _LOGGER.debug("Hydration payload: %s", payload)
        return await self._put_request(HYDRATION_LOG_URL, payload)

    async def _get_nutrition_meal(
        self, log_date: str, meal_time: str | None = None
    ) -> tuple[int | None, str | None]:
        """Fetch the meal slot whose time range contains meal_time.

        Returns (mealId, mealStartTime) — both None if no meals are configured.
        Picks the slot where startTime <= meal_time <= endTime.
        Falls back to the first slot with no time range (e.g. SNACKS),
        then to meals[0].
        """
        try:
            data = await self._request(
                "GET", f"{NUTRITION_LOGS_URL}/{log_date}", params=_NUTRITION_LOG_PARAMS
            )
            if isinstance(data, dict):
                meals: list[tuple[int, str | None, str | None]] = []
                for detail in data.get("mealDetails") or []:
                    meal = detail.get("meal") or {}
                    meal_id = meal.get("mealId")
                    if meal_id is not None:
                        meals.append(
                            (int(meal_id), meal.get("startTime"), meal.get("endTime"))
                        )
                if not meals:
                    return None, None
                if meal_time is None or len(meals) == 1:
                    return meals[0][0], meals[0][1]
                # Prefer the meal whose time range contains meal_time.
                for mid, start, end in meals:
                    if (
                        start is not None
                        and end is not None
                        and start <= meal_time <= end
                    ):
                        return mid, start
                # Fall back to a meal with no time range (e.g. SNACKS).
                for mid, start, end in meals:
                    if start is None and end is None:
                        return mid, None
                return meals[0][0], meals[0][1]
        except Exception:
            pass
        return None, None

    async def add_nutrition_log(
        self,
        calories: float,
        carbs: float | None = None,
        protein: float | None = None,
        fat: float | None = None,
        name: str = "Quick Add",
        meal_time: str | None = None,
        timestamp: str | None = None,
        meal_id: int | None = None,
    ) -> dict[str, Any]:
        """Log nutrition via Garmin Quick Add (Connect+ feature).

        Args:
            calories: Calories to log
            carbs: Carbohydrates in grams
            protein: Protein in grams
            fat: Fat in grams
            name: Label for the log entry
            meal_time: Meal time as HH:MM:SS (defaults to current time)
            timestamp: ISO 8601 timestamp (defaults to now; naive means
                Garmin local time)
            meal_id: Garmin meal slot ID. If not provided, fetched from today's
                     log; falls back to null which lets Garmin assign it.
        """
        local_time = self._parse_local_timestamp(timestamp)
        dt_utc = local_time.astimezone(UTC)
        log_date = local_time.strftime("%Y-%m-%d")
        log_timestamp = (
            dt_utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt_utc.microsecond // 1000:03d}Z"
        )

        if meal_time is None:
            meal_time = local_time.strftime("%H:%M:%S")

        if meal_id is None:
            meal_id, _ = await self._get_nutrition_meal(log_date, meal_time)
            if meal_id is not None:
                _LOGGER.debug("Using mealId %s from nutrition log", meal_id)
            else:
                _LOGGER.debug(
                    "No meal slot found — nutrition setup may be required in app"
                )

        entry: dict[str, Any] = {
            "name": name,
            "logId": None,
            "logTimestamp": log_timestamp,
            "logSource": "GCW",
            "logCategory": "QUICK_ADD",
            "mealTime": meal_time,
            "mealId": meal_id,
            "action": "ADD",
            "calories": str(int(calories)),
            "carbs": str(int(carbs)) if carbs is not None else "",
            "protein": str(int(protein)) if protein is not None else "",
            "fat": str(int(fat)) if fat is not None else "",
        }

        payload = {
            "mealDate": log_date,
            "quickAddItems": [entry],
        }

        _LOGGER.debug("Nutrition quick-add payload: %s", payload)
        return await self._put_request(NUTRITION_QUICK_ADD_URL, payload)

    async def add_body_composition(
        self,
        weight: float,
        timestamp: str | None = None,
        percent_fat: float | None = None,
        percent_hydration: float | None = None,
        visceral_fat_mass: float | None = None,
        bone_mass: float | None = None,
        muscle_mass: float | None = None,
        basal_met: float | None = None,
        active_met: float | None = None,
        physique_rating: float | None = None,
        metabolic_age: int | None = None,
        visceral_fat_rating: float | None = None,
        bmi: float | None = None,
    ) -> dict[str, Any]:
        """Add body composition measurement via FIT file upload.

        Args:
            weight: Weight in kg (required)
            timestamp: ISO timestamp (defaults to now; naive means Garmin local time)
            percent_fat: Body fat percentage
            percent_hydration: Hydration percentage
            visceral_fat_mass: Visceral fat mass in kg
            bone_mass: Bone mass in kg
            muscle_mass: Muscle mass in kg
            basal_met: Basal metabolic rate in kcal
            active_met: Active metabolic rate in kcal
            physique_rating: Physique rating (1-9)
            metabolic_age: Metabolic age in years
            visceral_fat_rating: Visceral fat rating (1-59)
            bmi: Body mass index
        """

        from .fit import FitEncoderWeight  # type: ignore[attr-defined]

        _LOGGER.debug(
            "add_body_composition called with weight=%s, timestamp=%s",
            weight,
            timestamp,
        )

        dt = self._parse_local_timestamp(timestamp)

        # Build FIT file
        fit_encoder = FitEncoderWeight()
        fit_encoder.write_file_info()
        fit_encoder.write_file_creator()
        fit_encoder.write_device_info(dt)
        fit_encoder.write_weight_scale(
            timestamp=dt,
            weight=weight,
            percent_fat=percent_fat,
            percent_hydration=percent_hydration,
            visceral_fat_mass=visceral_fat_mass,
            bone_mass=bone_mass,
            muscle_mass=muscle_mass,
            basal_met=basal_met,
            active_met=active_met,
            physique_rating=physique_rating,
            metabolic_age=metabolic_age,
            visceral_fat_rating=visceral_fat_rating,
            bmi=bmi,
        )
        fit_encoder.finish()

        # Upload FIT file
        return await self._upload_fit_file(
            fit_encoder.getvalue(), "body_composition.fit"
        )

    async def set_active_gear(
        self,
        activity_type: str,
        setting: str,
        gear_uuid: str | None = None,
    ) -> dict[str, Any]:
        """Set gear as active/default for an activity type.

        Note: This service requires an entity target to identify which gear to set.
        The gear_uuid is typically extracted from the target entity's attributes.

        Args:
            activity_type: Activity type (running, cycling, hiking, walking, swimming, other)
            setting: One of 'set this as default, unset others', 'set as default', 'unset default'
            gear_uuid: UUID of the gear (from entity target attributes)
        """
        if not gear_uuid:
            raise ValueError("gear_uuid is required - target a gear sensor entity")
        _validate_uuid(gear_uuid, "gear_uuid")

        _LOGGER.debug(
            "set_active_gear called: activity_type=%s, setting=%s, gear_uuid=%s",
            activity_type,
            setting,
            gear_uuid,
        )

        # Determine the action based on setting
        if (
            setting == "set this as default, unset others"
            or setting == "set as default"
        ):
            default_gear = True
        elif setting == "unset default":
            default_gear = False
        else:
            raise ValueError(f"Unknown setting: {setting}")

        # The legacy activityType/{id}/default endpoint 404s for gear created
        # through gear v2, so edit the gear's associatedActivityTypes and PUT
        # the complete object back (Garmin rejects partial bodies).
        activity_type_ids = {name: pk for pk, name in _GEAR_ACTIVITY_TYPE_NAMES.items()}
        activity_key = activity_type.lower()
        activity_type_id = activity_type_ids.get(activity_key)
        if activity_type_id is None or activity_key in ("gym", "yoga"):
            raise ValueError(
                f"Unknown activity_type: {activity_type!r} (expected one of "
                f"{sorted(k for k in activity_type_ids if k not in ('gym', 'yoga'))})"
            )

        result = await self._set_gear_activity_default(
            gear_uuid, activity_key, default_gear
        )
        if setting == "set this as default, unset others":
            profile = await self.get_user_profile()
            defaults = await self.get_gear_defaults(profile.profile_id)
            target = _undashed_uuid(gear_uuid)
            others = {
                _undashed_uuid(d["uuid"])
                for d in defaults
                if d.get("uuid")
                and d.get("activityTypePk") == activity_type_id
                and d.get("defaultGear")
                and _undashed_uuid(d["uuid"]) != target
            }
            for other in sorted(others):
                await self._set_gear_activity_default(other, activity_key, False)
        return result

    async def _set_gear_activity_default(
        self, gear_uuid: str, activity_key: str, default_gear: bool
    ) -> dict[str, Any]:
        """Add or remove one activity type from a gear's defaults (gear v2)."""
        details = await self.get_gear_details(gear_uuid)
        if not details:
            raise GarminAPIError(f"Gear {gear_uuid} not found", 404)
        associations = [
            a
            for a in details.get("associatedActivityTypes") or []
            if a.get("activityTypeKey") != activity_key
        ]
        if default_gear:
            associations.append(
                {
                    "activityTypeKey": activity_key,
                    "defaultGear": True,
                    "preferredGear": False,
                }
            )
        payload = {**details, "associatedActivityTypes": associations}
        url = f"{GEAR_BASE_URL}/v2/{_dashed_uuid(gear_uuid)}"
        return await self._put_request(url, payload)

    async def create_activity(
        self,
        activity_name: str,
        activity_type: str,
        start_datetime: str,
        duration_min: int,
        distance_km: float = 0.0,
        time_zone: str | None = None,
    ) -> dict[str, Any]:
        """Create a manual activity.

        Args:
            activity_name: Name/title of the activity
            activity_type: Type key (running, cycling, walking, etc.)
            start_datetime: ISO timestamp for start (2023-12-02T10:00:00.000)
            duration_min: Duration in minutes
            distance_km: Distance in kilometers (optional)
            time_zone: Timezone (e.g. Europe/Amsterdam, defaults to UTC)
        """
        # Ensure timestamp has milliseconds
        if "." not in start_datetime:
            start_datetime = f"{start_datetime}.000"

        payload = {
            "activityTypeDTO": {"typeKey": activity_type},
            "accessControlRuleDTO": {"typeId": 2, "typeKey": "private"},
            "timeZoneUnitDTO": {"unitKey": time_zone or "UTC"},
            "activityName": activity_name,
            "metadataDTO": {"autoCalcCalories": True},
            "summaryDTO": {
                "startTimeLocal": start_datetime,
                "distance": distance_km * 1000,  # Convert to meters
                "duration": duration_min * 60,  # Convert to seconds
            },
        }

        return await self._post_request(ACTIVITY_CREATE_URL, payload)

    async def download_activity(
        self, activity_id: int, file_format: str = "fit"
    ) -> bytes:
        """Download an activity file.

        Args:
            activity_id: Garmin activity ID
            file_format: fit (extracted from the original zip), original
                (raw zip as recorded by the device), tcx, gpx, kml or csv

        Returns:
            Raw file bytes.
        """
        activity_id = _validate_positive_int(activity_id, "activity_id")
        fmt = file_format.lower()
        allowed_formats = {"fit", "original", "tcx", "gpx", "kml", "csv"}
        if fmt not in allowed_formats:
            raise ValueError(
                f"Invalid file format '{file_format}'. "
                f"Allowed: {', '.join(sorted(allowed_formats))}"
            )

        if fmt in ("fit", "original"):
            url = f"{ACTIVITY_DOWNLOAD_URL}/{activity_id}"
        else:
            url = f"{ACTIVITY_EXPORT_URL}/{fmt}/activity/{activity_id}"

        _LOGGER.debug("Downloading activity %s as %s", activity_id, fmt)
        content = await self._request_bytes(url)

        if fmt == "fit":
            # The original endpoint returns a zip wrapping the .fit file
            import io
            import zipfile

            def _extract() -> bytes:
                try:
                    with zipfile.ZipFile(io.BytesIO(content)) as zf:
                        names = zf.namelist()
                        if not names:
                            raise GarminAPIError(
                                f"Activity {activity_id} archive is empty"
                            )
                        return zf.read(names[0])
                except (zipfile.BadZipFile, zipfile.LargeZipFile) as err:
                    raise GarminAPIError(
                        f"Activity {activity_id} archive is invalid: {err}"
                    ) from err

            content = await asyncio.to_thread(_extract)

        return content

    async def get_courses(self) -> list[dict[str, Any]]:
        """Get course summaries for the authenticated account."""
        profile = await self.get_user_profile()
        url = f"{COURSE_URL}/owner/{quote(profile.display_name, safe='')}"
        data = await self._request("GET", url)
        return data if isinstance(data, list) else []

    async def get_course(self, course_id: int) -> dict[str, Any]:
        """Get a Garmin Connect course by ID."""
        course_id = _validate_positive_int(course_id, "course_id")
        data = await self._request("GET", f"{COURSE_URL}/{course_id}")
        return data if isinstance(data, dict) else {}

    async def import_course_gpx(
        self,
        gpx_data: bytes,
        *,
        filename: str = "course.gpx",
        course_name: str | None = None,
        activity_type_id: int = 1,
        privacy: str = "private",
    ) -> dict[str, Any]:
        """Parse GPX content and save it as a Garmin Connect course.

        Garmin course creation is a two-stage flow: the import endpoint parses
        and resamples the GPX without saving it, then the resulting points are
        posted to the course endpoint.
        """
        if not isinstance(gpx_data, bytes):
            raise ValueError("gpx_data must be bytes")
        file_bytes = await asyncio.to_thread(_validate_course_gpx, gpx_data)
        if not isinstance(filename, str) or not filename.strip():
            raise ValueError("filename must not be empty")
        filename = _sanitize_filename(filename.strip())
        if not filename.lower().endswith(".gpx"):
            raise ValueError("Course import filename must end in .gpx")
        activity_type_id = _validate_positive_int(activity_type_id, "activity_type_id")
        privacy_rules = {"public": 1, "private": 2}
        if not isinstance(privacy, str) or privacy not in privacy_rules:
            raise ValueError("privacy must be 'private' or 'public'")
        if course_name is not None:
            if not isinstance(course_name, str) or not course_name.strip():
                raise ValueError("course_name must not be empty")
            course_name = course_name.strip()
            if len(course_name) > 128:
                raise ValueError("course_name must be 128 characters or fewer")

        if not self._auth.is_authenticated:
            raise GarminAuthError("Not authenticated")
        await self._ensure_token_fresh()

        def _headers() -> dict[str, str]:
            headers = self._auth.get_api_headers()
            headers.update(DEFAULT_HEADERS)
            return headers

        full_url = self._get_url(COURSE_IMPORT_URL)
        _assert_safe_url(full_url)
        files = {"file": (filename, file_bytes, "application/gpx+xml")}

        async def _do_import(hdrs: dict[str, str]) -> HttpResponse:
            return await self._http.request(
                "POST", full_url, headers=hdrs, files=files, timeout=60
            )

        headers = _headers()
        sent_token = self._auth.di_token
        response = await _do_import(headers)
        if response.status_code == 401:
            refreshed = await self._auth.refresh_session(rejected_token=sent_token)
            if not refreshed:
                raise self._session_expired_error()
            response = await _do_import(_headers())
        if response.status_code not in (200, 201):
            raise GarminAPIError(
                f"Course GPX parse failed: {response.status_code}",
                response.status_code,
            )
        try:
            parsed = response.json()
        except Exception as err:
            raise GarminAPIError(
                "Course GPX parse returned a non-JSON response"
            ) from err
        if not isinstance(parsed, dict):
            raise GarminAPIError("Course GPX parse returned an invalid response")
        geo_points = _validate_course_geo_points(parsed.get("geoPoints"))
        course_points = parsed.get("coursePoints")
        if course_points is None:
            course_points = []
        elif not isinstance(course_points, list):
            raise GarminAPIError("Course GPX parse returned invalid course points")

        name = course_name
        if name is None:
            parsed_name = parsed.get("courseName")
            name = parsed_name.strip() if isinstance(parsed_name, str) else ""
            if not name:
                name = filename[:-4]
        if not name:
            raise ValueError("course_name must not be empty")
        if len(name) > 128:
            raise ValueError("course_name must be 128 characters or fewer")

        payload = {
            "activityTypePk": activity_type_id,
            "hasTurnDetectionDisabled": False,
            "geoPoints": geo_points,
            "courseLines": [],
            "coursePoints": course_points,
            "startPoint": geo_points[0],
            "elapsedSeconds": None,
            "openStreetMap": False,
            "coordinateSystem": "WGS84",
            "rulePK": privacy_rules[privacy],
            "courseName": name,
            "matchedToSegments": False,
            "includeLaps": False,
            "hasPaceBand": False,
            "hasPowerGuide": False,
            "favorite": False,
            "speedMeterPerSecond": None,
            "sourceTypeId": 3,
        }
        return await self._post_request(COURSE_URL, payload)

    async def upload_activity(self, file_path: str) -> dict[str, Any]:
        """Upload an activity file (FIT, GPX, TCX).

        Args:
            file_path: Path to the activity file
        """
        from pathlib import Path

        path = Path(file_path)
        if not path.exists():
            raise FileNotFoundError(f"File not found: {file_path}")

        file_extension = path.suffix.upper().lstrip(".")
        allowed_formats = {"FIT", "GPX", "TCX"}
        if file_extension not in allowed_formats:
            raise ValueError(
                f"Invalid file format '{file_extension}'. "
                f"Allowed: {', '.join(allowed_formats)}"
            )

        headers = self._auth.get_api_headers()
        headers["User-Agent"] = "GCM-iOS-5.7.2.1"

        file_bytes = await asyncio.to_thread(path.read_bytes)

        content_type_map = {
            ".fit": "application/octet-stream",
            ".gpx": "application/gpx+xml",
            ".tcx": "application/vnd.garmin.tcx+xml",
        }
        content_type = content_type_map.get(
            path.suffix.lower(), "application/octet-stream"
        )

        full_url = self._get_url(UPLOAD_URL)
        _LOGGER.debug("Uploading activity file: %s", path.name)

        async def _do_upload(hdrs: dict[str, str]) -> HttpResponse:
            files = {"file": (_sanitize_filename(path.name), file_bytes, content_type)}
            return await self._http.request(
                "POST", full_url, headers=hdrs, files=files, timeout=60
            )

        sent_token = self._auth.di_token
        response = await _do_upload(headers)

        if response.status_code == 403:
            _LOGGER.debug("Upload got 403, refreshing token and retrying")
            await self._auth.refresh_session(rejected_token=sent_token)
            headers = self._auth.get_api_headers()
            headers["User-Agent"] = "GCM-iOS-5.7.2.1"
            response = await _do_upload(headers)

        try:
            body = response.json()
        except Exception:
            raise GarminAPIError(
                f"Upload failed: {response.status_code} (non-JSON response)",
                response.status_code,
            ) from None

        # 400 with uploadId means file was accepted but has validation issues
        result = body.get("detailedImportResult") or {}
        if response.status_code == 400 and result.get("uploadId"):
            # Log only Garmin's messages: the full response also carries the
            # account's user ID and upload IDs, and warnings land in HA logs.
            _LOGGER.warning(
                "Upload accepted with warnings: %s",
                "; ".join(_upload_messages(result, "failures", "successes"))
                or "no details",
            )
            return body

        if response.status_code not in (200, 201, 202):
            if result.get("failures"):
                error_msg = (
                    "; ".join(_upload_messages(result, "failures")) or "Unknown error"
                )
                raise GarminAPIError(
                    f"Upload failed: {error_msg}", response.status_code
                )
            raise GarminAPIError(
                f"Upload failed: {response.status_code}", response.status_code
            )
        return body

    async def add_gear_to_activity(
        self, gear_uuid: str, activity_id: int
    ) -> dict[str, Any]:
        """Associate gear with an activity.

        Args:
            gear_uuid: UUID of the gear (from get_gear)
            activity_id: ID of the activity
        """
        _validate_uuid(gear_uuid, "gear_uuid")
        activity_id = _validate_positive_int(activity_id, "activity_id")
        url = f"{GEAR_LINK_URL}/{gear_uuid}/activity/{activity_id}"
        return await self._put_request(url)

    async def set_activity_name(self, activity_id: int, name: str) -> dict[str, Any]:
        """Rename an activity.

        Sends only the name, so nothing else on the activity changes.

        Args:
            activity_id: ID of the activity
            name: The new name; surrounding whitespace is removed
        """
        activity_id = _validate_positive_int(activity_id, "activity_id")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("name must be a non-empty string")
        url = f"{ACTIVITY_DETAILS_URL}/{activity_id}"
        return await self._put_request(
            url, {"activityId": activity_id, "activityName": name.strip()}
        )

    async def set_activity_dogs(
        self, activity_id: int, dog_ids: list[int]
    ) -> dict[str, Any]:
        """Set the exact list of dogs attached to an activity.

        Sends only the dog fields of metadataDTO, so nothing else on the
        activity changes. An empty list removes all dogs.

        Args:
            activity_id: ID of the activity
            dog_ids: Dog profile IDs (from get_dogs)
        """
        activity_id = _validate_positive_int(activity_id, "activity_id")
        ids = _validate_dog_ids(dog_ids, allow_empty=True)
        url = f"{ACTIVITY_DETAILS_URL}/{activity_id}"
        return await self._put_request(
            url,
            {
                "activityId": activity_id,
                "metadataDTO": {"hasDog": bool(ids), "dogProfileIds": ids},
            },
        )

    async def _get_activity_dog_ids(self, activity_id: int) -> list[int]:
        """Return the dog profile IDs currently on an activity."""
        activity = await self.get_activity(activity_id)
        metadata = activity.get("metadataDTO")
        if activity.get("activityId") != activity_id or not isinstance(metadata, dict):
            raise GarminAPIError(f"Activity {activity_id} not found or has no metadata")
        dog_ids = metadata.get("dogProfileIds")
        if metadata.get("hasDog") and not isinstance(dog_ids, list):
            raise GarminAPIError(
                f"Activity {activity_id} has hasDog set but no dogProfileIds list"
            )
        return list(dog_ids or [])

    async def add_dogs_to_activity(
        self, activity_id: int, dog_ids: list[int]
    ) -> list[int]:
        """Attach dogs to an activity, keeping the ones already there.

        Writes only when the list changes.

        Args:
            activity_id: ID of the activity
            dog_ids: Dog profile IDs to add (from get_dogs)

        Returns:
            The dog profile IDs on the activity afterwards
        """
        activity_id = _validate_positive_int(activity_id, "activity_id")
        ids = _validate_dog_ids(dog_ids)
        current = await self._get_activity_dog_ids(activity_id)
        merged = list(dict.fromkeys([*current, *ids]))
        if merged != current:
            await self.set_activity_dogs(activity_id, merged)
        return merged

    async def remove_dogs_from_activity(
        self, activity_id: int, dog_ids: list[int]
    ) -> list[int]:
        """Detach dogs from an activity, keeping the others.

        Writes only when the list changes.

        Args:
            activity_id: ID of the activity
            dog_ids: Dog profile IDs to remove

        Returns:
            The dog profile IDs on the activity afterwards
        """
        activity_id = _validate_positive_int(activity_id, "activity_id")
        ids = _validate_dog_ids(dog_ids)
        current = await self._get_activity_dog_ids(activity_id)
        remaining = [dog_id for dog_id in current if dog_id not in ids]
        if remaining != current:
            await self.set_activity_dogs(activity_id, remaining)
        return remaining

    async def create_workout(self, workout: dict[str, Any]) -> dict[str, Any]:
        """Create a workout in the workout library.

        Args:
            workout: Garmin workout JSON (workoutName, sportType, workoutSegments)

        Returns:
            The created workout, including its new workoutId
        """
        if not isinstance(workout, dict):
            raise ValueError("workout must be a JSON object")
        return await self._post_request(WORKOUT_URL, workout)

    async def update_workout(
        self, workout_id: int, workout: dict[str, Any]
    ) -> dict[str, Any]:
        """Replace a workout in place; its id and calendar schedules are kept.

        Args:
            workout_id: ID of the workout to replace
            workout: Complete Garmin workout JSON (workoutId is forced to match)
        """
        workout_id = _validate_positive_int(workout_id, "workout_id")
        if not isinstance(workout, dict):
            raise ValueError("workout must be a JSON object")
        url = f"{WORKOUT_URL}/{workout_id}"
        self._slow_cache.pop(f"workout_{workout_id}", None)
        return await self._put_request(url, workout | {"workoutId": workout_id})

    async def delete_workout(self, workout_id: int) -> dict[str, Any]:
        """Delete a workout from the library (also drops its schedules)."""
        workout_id = _validate_positive_int(workout_id, "workout_id")
        self._slow_cache.pop(f"workout_{workout_id}", None)
        return await self._delete_request(f"{WORKOUT_URL}/{workout_id}")

    async def schedule_workout(
        self, workout_id: int, schedule_date: date | str
    ) -> dict[str, Any]:
        """Put a library workout on the training calendar.

        Args:
            workout_id: ID of the workout to schedule
            schedule_date: Calendar date (date or YYYY-MM-DD)

        Returns:
            The schedule entry; its id is what unschedule_workout takes
        """
        workout_id = _validate_positive_int(workout_id, "workout_id")
        if isinstance(schedule_date, str):
            schedule_date = date.fromisoformat(schedule_date)
        url = f"{WORKOUT_SCHEDULE_URL}/{workout_id}"
        return await self._post_request(url, {"date": schedule_date.isoformat()})

    async def unschedule_workout(self, scheduled_workout_id: int) -> dict[str, Any]:
        """Remove a workout from the calendar without deleting it."""
        scheduled_workout_id = _validate_positive_int(
            scheduled_workout_id, "scheduled_workout_id"
        )
        return await self._delete_request(
            f"{WORKOUT_SCHEDULE_URL}/{scheduled_workout_id}"
        )

    # ========== Multi-Coordinator Fetch Methods ==========

    async def fetch_core_data(
        self,
        target_date: date | None = None,
        *,
        latest_heart_rate: bool = False,
        body_battery_timeline: bool = False,
        body_battery_timeline_days: int = 1,
    ) -> dict[str, Any]:
        """Fetch core data: summary, daily steps, sleep.

        With latest_heart_rate, also latestHeartRate and latestHeartRateTime
        (see get_latest_heart_rate), re-fetched only after a new watch sync,
        since samples can't change in between.

        With body_battery_timeline, also bodyBatteryTimeline: the day's samples
        (see get_body_battery_timeline), re-fetched only after a new watch sync
        or on a new day.

        body_battery_timeline_days (default 1, target_date only) also puts that
        many days minus one before target_date into bodyBatteryTimeline, thinned
        to every 5th sample (about 15 minutes). Such a day is fetched once, and
        again after a new sync only if it was read before a sync had covered its
        end.

        API calls: get_user_summary, get_daily_steps, get_sleep_data (3 calls),
                   plus get_latest_heart_rate (1-2) and
                   get_body_battery_timeline (1) per new sync if asked,
                   plus one per earlier timeline day, normally only once
        """
        if target_date is None:
            target_date = self.today()

        yesterday_date = target_date - timedelta(days=1)
        week_ago = target_date - timedelta(days=7)

        # Core summary with midnight fallback.
        #
        # The yesterday fallback only makes sense when today's endpoint
        # answered but genuinely has nothing yet (e.g. right after midnight,
        # before Garmin has rolled the calendar day; this surfaces as an
        # empty {} or a summary without dailyStepGoal). A transient failure
        # (5xx after retries, network error) is not the same thing and must
        # not be treated as "not ready" - otherwise a temporary Garmin
        # outage would silently overwrite all of today's data, including
        # fast-changing fields like body battery, with a full day-old
        # snapshot.
        try:
            summary_raw = await self._get_user_summary_raw(target_date)
            today_fetch_failed = False
        except GarminAPIError as err:
            _LOGGER.warning("API call %s failed: %s", "_get_user_summary_raw", err)
            summary_raw = None
            today_fetch_failed = True

        today_data_not_ready = not today_fetch_failed and (
            not summary_raw or summary_raw.get("dailyStepGoal") is None
        )

        if today_data_not_ready:
            yesterday_summary = await self._safe_call(
                self._get_user_summary_raw, yesterday_date
            )
            if yesterday_summary and yesterday_summary.get("dailyStepGoal") is not None:
                summary_raw = yesterday_summary

        summary_raw = summary_raw or {}

        # Weekly averages
        daily_steps = await self._safe_call(
            self.get_daily_steps, week_ago, yesterday_date
        )
        yesterday_steps = None
        yesterday_distance = None
        weekly_step_avg = None
        weekly_distance_avg = None

        if daily_steps:
            yesterday_data = daily_steps[-1]
            yesterday_steps = yesterday_data.get("totalSteps")
            yesterday_distance = yesterday_data.get("totalDistance")

            total_steps = sum(d.get("totalSteps") or 0 for d in daily_steps)
            total_distance = sum(d.get("totalDistance") or 0 for d in daily_steps)
            days_count = len(daily_steps)
            if days_count > 0:
                weekly_step_avg = round(total_steps / days_count)
                weekly_distance_avg = round(total_distance / days_count)

        # Sleep data
        sleep_data = await self._safe_call(self._get_sleep_data_raw, target_date)
        sleep_score = None
        sleep_time_seconds = None
        deep_sleep_seconds = None
        light_sleep_seconds = None
        rem_sleep_seconds = None
        awake_sleep_seconds = None
        nap_time_seconds = None
        unmeasurable_sleep_seconds = None
        sleep_need = None
        bedtime = None
        optimal_bedtime = None
        wake_time = None
        optimal_wake_time = None
        avg_sleep_respiration_value = None
        skin_temp_deviation = None
        skin_temp_calibration_days = None
        avg_sleep_stress = None
        awake_count = None
        restless_moments_count = None
        avg_sleep_heart_rate = None
        sleep_body_battery_change = None
        sleep_stress = None
        sleep_stages = None
        sleep_scores = None
        sleep_score_feedback = None
        sleep_score_insight = None
        sleep_score_personalized_insight = None

        if sleep_data:
            # Skin temperature sits at the root of the sleep response, not in
            # dailySleepDTO, and is a change from the wearer's own baseline,
            # not an absolute temperature. Only devices with a skin
            # temperature sensor report it.
            if sleep_data.get("skinTempDataExists"):
                skin_temp_deviation = sleep_data.get("avgSkinTempDeviationC")
                skin_temp_calibration_days = sleep_data.get("skinTempCalibrationDays")
            # Restless moments and the overnight body battery change also sit
            # at the root of the response, next to their time series.
            restless_moments_count = sleep_data.get("restlessMomentsCount")
            sleep_body_battery_change = sleep_data.get("bodyBatteryChange")
            sleep_stress = _sleep_stress_series(sleep_data.get("sleepStress"))
            sleep_stages = _sleep_stage_series(sleep_data.get("sleepLevels"))
            try:
                daily_sleep = sleep_data.get("dailySleepDTO") or {}
                sleep_alignment = daily_sleep.get("sleepAlignment") or {}
                # Per-component qualifiers (EXCELLENT/GOOD/FAIR/POOR) with
                # their optimal ranges: the score breakdown Garmin shows
                # under the sleep score. Passed through as-is for attributes.
                sleep_scores = daily_sleep.get("sleepScores") or None
                sleep_score = ((sleep_scores or {}).get("overall") or {}).get("value")
                sleep_score_feedback = daily_sleep.get("sleepScoreFeedback")
                sleep_score_insight = daily_sleep.get("sleepScoreInsight")
                sleep_score_personalized_insight = daily_sleep.get(
                    "sleepScorePersonalizedInsight"
                )
                # Stress, heart rate and awakenings averaged/counted over the
                # sleep window only; the summary endpoint has day-wide values.
                avg_sleep_stress = daily_sleep.get("avgSleepStress")
                avg_sleep_heart_rate = daily_sleep.get("avgHeartRate")
                awake_count = daily_sleep.get("awakeCount")
                sleep_time_seconds = daily_sleep.get("sleepTimeSeconds")
                deep_sleep_seconds = daily_sleep.get("deepSleepSeconds")
                light_sleep_seconds = daily_sleep.get("lightSleepSeconds")
                rem_sleep_seconds = daily_sleep.get("remSleepSeconds")
                awake_sleep_seconds = daily_sleep.get("awakeSleepSeconds")
                nap_time_seconds = daily_sleep.get("napTimeSeconds")
                # Only meaningful average Garmin's API exposes for respiration;
                # the summary endpoint
                # only has day-wide latest/lowest/highest, and a client-side
                # average from those is unreliable since the read frequency
                # backing them varies.
                avg_sleep_respiration_value = daily_sleep.get("averageRespirationValue")
                unmeasurable_sleep_seconds = daily_sleep.get("unmeasurableSleepSeconds")
                sleep_need_data = daily_sleep.get("sleepNeed") or {}
                next_sleep_need_data = daily_sleep.get("nextSleepNeed") or {}
                sleep_need = (
                    next_sleep_need_data.get("actual")
                    if next_sleep_need_data.get("actual") is not None
                    else sleep_need_data.get("actual")
                )
                sleep_calendar_date = daily_sleep.get("calendarDate") or target_date
                sleep_tz_offset_minutes = _extract_sleep_timezone_offset_minutes(
                    daily_sleep, summary_raw
                )
                bedtime = _project_time_of_day_to_date(
                    target_date,
                    daily_sleep.get("sleepStartTimestampLocal"),
                    sleep_tz_offset_minutes,
                )
                wake_time = _project_time_of_day_to_date(
                    target_date,
                    daily_sleep.get("sleepEndTimestampLocal"),
                    sleep_tz_offset_minutes,
                )
                if (
                    bedtime is not None
                    and wake_time is not None
                    and wake_time <= bedtime
                ):
                    bedtime = bedtime - timedelta(days=1)

                # Prefer nextSleepNeed bedtime recommendation for "tonight" values.
                # recommendedBedtime* are minutes from midnight for bedtime, while
                # optimal wake is derived from bedtime + sleep need actual.
                recommended_bedtime_start = next_sleep_need_data.get(
                    "recommendedBedtimeStartMins"
                )
                if recommended_bedtime_start is not None:
                    optimal_bedtime = _minutes_on_date_to_datetime(
                        target_date,
                        recommended_bedtime_start,
                        sleep_tz_offset_minutes,
                    )
                    if optimal_bedtime is not None and sleep_need is not None:
                        optimal_wake_time = optimal_bedtime + timedelta(
                            minutes=int(sleep_need)
                        )
                else:
                    optimal_bedtime = _minutes_on_date_to_datetime(
                        sleep_calendar_date,
                        sleep_alignment.get("optimalSleepWindowStartMins"),
                        sleep_tz_offset_minutes,
                    )
                    optimal_wake_time = _minutes_on_date_to_datetime(
                        sleep_calendar_date,
                        sleep_alignment.get("optimalSleepWindowEndMins"),
                        sleep_tz_offset_minutes,
                    )
            except (KeyError, TypeError):
                pass

        data = {
            **summary_raw,
            "yesterdaySteps": yesterday_steps,
            "yesterdayDistance": yesterday_distance,
            "weeklyStepAvg": weekly_step_avg,
            "weeklyDistanceAvg": weekly_distance_avg,
            "sleepScore": sleep_score,
            "sleepTimeSeconds": sleep_time_seconds,
            "deepSleepSeconds": deep_sleep_seconds,
            "lightSleepSeconds": light_sleep_seconds,
            "remSleepSeconds": rem_sleep_seconds,
            "awakeSleepSeconds": awake_sleep_seconds,
            "napTimeSeconds": nap_time_seconds,
            "unmeasurableSleepSeconds": unmeasurable_sleep_seconds,
            "sleepNeed": sleep_need,
            "bedtime": bedtime,
            "optimalBedtime": optimal_bedtime,
            "wakeTime": wake_time,
            "optimalWakeTime": optimal_wake_time,
            "avgSleepRespirationValue": avg_sleep_respiration_value,
            "avgSkinTempDeviationC": skin_temp_deviation,
            "skinTempCalibrationDays": skin_temp_calibration_days,
            "avgSleepStress": avg_sleep_stress,
            "awakeCount": awake_count,
            "restlessMomentsCount": restless_moments_count,
            "avgSleepHeartRate": avg_sleep_heart_rate,
            "sleepBodyBatteryChange": sleep_body_battery_change,
            "sleepStress": sleep_stress,
            "sleepStages": sleep_stages,
            "sleepScores": sleep_scores,
            "sleepScoreFeedback": sleep_score_feedback,
            "sleepScoreInsight": sleep_score_insight,
            "sleepScorePersonalizedInsight": sleep_score_personalized_insight,
        }
        if latest_heart_rate:
            data.update(
                await self._latest_heart_rate_since_sync(
                    summary_raw.get("lastSyncTimestampGMT")
                )
            )
        if body_battery_timeline:
            last_sync = summary_raw.get("lastSyncTimestampGMT")
            day_samples = await self._body_battery_timeline_since_sync(
                target_date, last_sync
            )
            earlier = await self._body_battery_earlier_days(
                target_date, last_sync, body_battery_timeline_days
            )
            data["bodyBatteryTimeline"] = earlier + day_samples
        return _add_computed_fields(data)

    async def _body_battery_timeline_since_sync(
        self, day: date, last_sync: Any
    ) -> list[dict[str, Any]]:
        """A day's Body Battery samples, fetched again only on a new sync or day.

        A failed fetch keeps the samples of the same day, so the next poll
        retries; another day's samples are never returned.
        """
        if day != self._body_battery_timeline_day:
            self._body_battery_timeline = []
            self._body_battery_timeline_day = day
            self._body_battery_timeline_sync = None
        if last_sync is None or last_sync != self._body_battery_timeline_sync:
            series = await self._safe_call(self.get_body_battery_timeline, day)
            if series is not None:
                self._body_battery_timeline = series
                self._body_battery_timeline_sync = last_sync
        return self._body_battery_timeline

    # Earlier timeline days keep every 5th sample to keep the list small.
    _BODY_BATTERY_PAST_STEP = 5

    async def _body_battery_earlier_days(
        self, day: date, last_sync: Any, days: int
    ) -> list[dict[str, Any]]:
        """Thinned samples of the ``days - 1`` days before ``day``, oldest first.

        A day is read again after a new sync only while the sync it was read
        after had not passed its end, so late watch uploads still show up. A
        failed fetch is retried on the next poll.
        """
        wanted = [day - timedelta(days=age) for age in range(days - 1, 0, -1)]
        self._body_battery_past = {
            past: cached
            for past, cached in self._body_battery_past.items()
            if past in wanted
        }
        samples: list[dict[str, Any]] = []
        for past in wanted:
            cached = self._body_battery_past.get(past)
            if cached is None or (not cached[2] and last_sync != cached[1]):
                series = await self._safe_call(self.get_body_battery_timeline, past)
                if series is not None:
                    thinned = series[: -1 : self._BODY_BATTERY_PAST_STEP] + series[-1:]
                    cached = (thinned, last_sync, self._synced_after(last_sync, past))
                    self._body_battery_past[past] = cached
            if cached is not None:
                samples.extend(cached[0])
        return samples

    def _synced_after(self, last_sync: Any, day: date) -> bool:
        """Whether a sync (GMT timestamp string) happened after ``day`` ended."""
        if not isinstance(last_sync, str):
            return False
        try:
            synced = datetime.fromisoformat(last_sync).replace(tzinfo=UTC)
        except ValueError:
            return False
        day_end = datetime.combine(
            day + timedelta(days=1), datetime.min.time(), tzinfo=self._local_tz()
        )
        return synced >= day_end

    async def _latest_heart_rate_since_sync(self, last_sync: Any) -> dict[str, Any]:
        """Latest heart rate, fetched again only when the watch has synced.

        A failed fetch leaves the cache as it was, so the next poll retries.
        """
        if last_sync is None or last_sync != self._latest_heart_rate_sync:
            sample = await self._safe_call(self.get_latest_heart_rate)
            if sample is not None:
                self._latest_heart_rate = sample
                self._latest_heart_rate_sync = last_sync
        return self._latest_heart_rate

    # How many recent activities to pull for `lastActivities`. Consumers (e.g.
    # the Home Assistant integration) derive a rolling-week count from this
    # list; fetching only 10 meant that count silently pinned at 10 forever
    # for anyone averaging 10+ activities a week, since the fetch itself, not
    # the 7-day filter, was the actual ceiling. Bumped 25 -> 50
    # for the same reason at the next tier up, while staying a single bounded
    # list call.
    _RECENT_ACTIVITIES_LIMIT = 50

    async def fetch_activity_data(
        self, target_date: date | None = None
    ) -> dict[str, Any]:
        """Fetch activity data: activities, polyline, HR zones, workouts.

        API calls: get_activities, get_activity_details,
                   get_activity_hr_in_timezones, get_workouts,
                   get_scheduled_workouts x2 (this + next month),
                   get_upcoming_events and get_dogs at most once an hour, get_workout for
                   today's and the next scheduled workout at most once an hour
                   each, get_activity once per
                   new activity (e-bike fields, Connect IQ measurements) and
                   get_activity_connect_iq_display_info when it has any

        target_date is kept for signature compatibility; activities are
        fetched by recency (newest _RECENT_ACTIVITIES_LIMIT), not by date.
        """

        # The most recent activities regardless of age (newest first), so
        # lastActivity never goes blank after an inactive week.
        recent_activities = await self._safe_call(
            self.get_activities, 0, self._RECENT_ACTIVITIES_LIMIT
        )
        last_activity: dict[str, Any] = {}
        if recent_activities:
            last_activity = dict(recent_activities[0])
            activity_id = last_activity.get("activityId")

            # E-bike fields and Connect IQ measurements live only on the
            # summary endpoint, one call per new activity. The list carries
            # no hint of either, so every new activity is checked once.
            if activity_id is not None:
                summary_fields = await self._get_summary_fields(int(activity_id))
                if _is_cycling_activity(last_activity):
                    last_activity.update(
                        {
                            k: v
                            for k, v in summary_fields.items()
                            if k in (*EBIKE_ACTIVITY_KEYS, *CYCLING_SUMMARY_KEYS)
                        }
                    )
                measurements = summary_fields.get("connectIQMeasurements")
                if measurements:
                    last_activity[
                        "connectIQFields"
                    ] = await self._get_connect_iq_fields(
                        int(activity_id), measurements
                    )

            # Fetch polyline
            if last_activity.get("hasPolyline") and activity_id is not None:
                try:
                    activity_details = await self.get_activity_details(
                        int(activity_id), 100, 4000
                    )
                    if activity_details:
                        polyline_data = activity_details.get("geoPolylineDTO") or {}
                        raw_polyline = polyline_data.get("polyline", [])
                        last_activity["polyline"] = [
                            {"lat": p.get("lat"), "lon": p.get("lon")}
                            for p in raw_polyline
                            if p.get("lat") is not None and p.get("lon") is not None
                        ]
                except GarminAPIError as err:
                    _LOGGER.debug("Failed to fetch polyline: %s", err)

            # Fetch HR zones
            if activity_id:
                hr_zones = await self._safe_call(
                    self.get_activity_hr_in_timezones, activity_id
                )
                if hr_zones:
                    last_activity["hrTimeInZones"] = hr_zones

        # Workouts
        workouts = await self._safe_call(self.get_workouts, 0, 10)
        workouts = workouts or []
        # Apply datetime conversions to workouts
        workouts = [_convert_datetime_fields(w) for w in workouts]

        # Trim activities to essential fields
        trimmed_activities = [_trim_activity(a) for a in (recent_activities or [])]
        trimmed_last_activity = _trim_activity(last_activity) if last_activity else {}

        # Training calendar: Garmin Coach / adaptive-plan sessions and
        # self-scheduled workouts. Fetches this month and next so a
        # session right after a month boundary isn't missed.
        today = target_date or self.today()
        next_month = today.month + 1 if today.month < 12 else 1
        next_month_year = today.year if today.month < 12 else today.year + 1
        calendar_this_month = (
            await self._safe_call(self.get_scheduled_workouts, today.year, today.month)
            or {}
        )
        calendar_next_month = (
            await self._safe_call(
                self.get_scheduled_workouts, next_month_year, next_month
            )
            or {}
        )
        # Each month view also covers the adjacent months' days shown in its
        # grid, so an item near a month boundary comes back from both calls.
        calendar_items = list(
            {
                (item.get("id"), item.get("itemType"), item.get("date")): item
                for item in (calendar_this_month.get("calendarItems") or [])
                + (calendar_next_month.get("calendarItems") or [])
            }.values()
        )

        today_str = today.isoformat()
        scheduled_workouts = sorted(
            (
                _trim_calendar_workout_item(item)
                for item in calendar_items
                if item.get("itemType") in CALENDAR_WORKOUT_ITEM_TYPES
                and (item.get("date") or "") >= today_str
            ),
            key=lambda w: w.get("date") or "",
        )
        details_until = (today + timedelta(days=_WORKOUT_DETAIL_DAYS)).isoformat()
        # The next one gets its details however far away it is.
        await self._add_workout_details(
            [
                w
                for n, w in enumerate(scheduled_workouts)
                if n == 0 or (w.get("date") or "") < details_until
            ]
        )
        today_workout = dict(
            next((w for w in scheduled_workouts if w.get("date") == today_str), {})
        )
        next_workout = dict(scheduled_workouts[0]) if scheduled_workouts else {}
        # Goal event: the plan's own target race, else the primary event,
        # else the soonest race. atpPlanId (not the item's own trainingPlanId,
        # observed as a stale 0) is the plan id the events carry.
        plan_id = next(
            (w["atpPlanId"] for w in scheduled_workouts if w.get("atpPlanId")),
            None,
        )
        upcoming = (
            await self._cached_safe_call("upcoming_events", self.get_upcoming_events)
            or []
        )
        goal_event = _pick_goal_event(upcoming, plan_id)

        dogs = await self._cached_safe_call("dogs", self.get_dogs) or []

        return {
            "lastActivities": trimmed_activities,
            "lastActivity": trimmed_last_activity,
            "workouts": workouts,
            "lastWorkout": workouts[0] if workouts else {},
            "scheduledWorkouts": scheduled_workouts,
            "todayScheduledWorkout": today_workout,
            "nextScheduledWorkout": next_workout,
            "trainingPlanGoalEvent": goal_event,
            "upcomingEvents": [_trim_goal_event(e) for e in upcoming],
            "dogs": dogs,
        }

    async def fetch_training_data(
        self, target_date: date | None = None
    ) -> dict[str, Any]:
        """Fetch training data: readiness, status, lactate, scores, HRV, power-to-weight.

        API calls: get_training_readiness, get_morning_training_readiness,
                   get_training_status, get_lactate_threshold, get_endurance_score,
                   get_hill_score, get_hrv_data, get_power_to_weight (8 calls),
                   plus get_user_settings and get_activities when training
                   status has no VO2 Max

        After midnight, today's training data may not be ready yet.  For fields
        that go stale (training_status, HRV, scores) we fall back to yesterday.
        """
        if target_date is None:
            target_date = self.today()

        yesterday_date = target_date - timedelta(days=1)

        training_readiness = await self._safe_call(
            self.get_training_readiness, target_date
        )
        morning_training_readiness = await self._safe_call(
            self.get_morning_training_readiness, target_date
        )
        lactate_threshold = await self._safe_call(self.get_lactate_threshold)

        # Training status — fall back to yesterday if today's is empty or has no VO2Max
        def _has_vo2max(ts: dict[str, Any] | None) -> bool:
            return bool(ts and _vo2max_sport_entry(ts.get("mostRecentVO2Max") or {}))

        training_status = await self._safe_call(self.get_training_status, target_date)
        if not _has_vo2max(training_status):
            yesterday_status = await self._safe_call(
                self.get_training_status, yesterday_date
            )
            if _has_vo2max(yesterday_status):
                training_status = yesterday_status

        # Endurance score — fall back to yesterday
        endurance_data = await self._safe_call(self.get_endurance_score, target_date)
        if not endurance_data or "overallScore" not in endurance_data:
            endurance_data = await self._safe_call(
                self.get_endurance_score, yesterday_date
            )
        endurance_score: dict[str, Any] = {"overallScore": None}
        if endurance_data and "overallScore" in endurance_data:
            endurance_score = endurance_data

        # Hill score — fall back to yesterday
        hill_data = await self._safe_call(self.get_hill_score, target_date)
        if not hill_data or "overallScore" not in hill_data:
            hill_data = await self._safe_call(self.get_hill_score, yesterday_date)
        hill_score: dict[str, Any] = {"overallScore": None}
        if hill_data and "overallScore" in hill_data:
            hill_score = hill_data

        # HRV — fall back to yesterday
        hrv_data = await self._safe_call(self._get_hrv_data_raw, target_date)
        if not hrv_data or "hrvSummary" not in hrv_data:
            hrv_data = await self._safe_call(self._get_hrv_data_raw, yesterday_date)
        hrv_status: dict[str, Any] = {"status": "unknown"}
        if hrv_data and "hrvSummary" in hrv_data:
            hrv_status = hrv_data["hrvSummary"]

        # Power to weight — fall back to yesterday
        power_to_weight = await self._safe_call(self.get_power_to_weight, target_date)
        if not power_to_weight:
            power_to_weight = await self._safe_call(
                self.get_power_to_weight, yesterday_date
            )

        data = {
            "trainingReadiness": training_readiness or {},
            "morningTrainingReadiness": morning_training_readiness or {},
            "trainingStatus": training_status or {},
            "lactateThreshold": lactate_threshold or {},
            "enduranceScore": endurance_score,
            "hillScore": hill_score,
            "hrvStatus": hrv_status,
            "powerToWeight": power_to_weight or [],
        }
        result = _add_computed_fields(data)

        # Some devices never populate mostRecentVO2Max in the training status
        # API. Fall back to the profile's own VO2 Max, then to the last
        # activities' vO2MaxValue.
        if not result.get("vo2MaxValue"):
            user_settings = await self._safe_call(self.get_user_settings) or {}
            user_data = user_settings.get("userData") or {}
            result["vo2MaxValue"] = user_data.get("vo2MaxRunning") or user_data.get(
                "vo2MaxCycling"
            )
        if not result.get("vo2MaxValue"):
            activities = await self._safe_call(self.get_activities, 0, 10)
            if activities:
                activity_vo2 = next(
                    (
                        a.get("vO2MaxValue")
                        for a in activities
                        if a.get("vO2MaxValue") is not None
                    ),
                    None,
                )
                if activity_vo2 is not None:
                    result["vo2MaxValue"] = activity_vo2

        return result

    async def fetch_body_data(self, target_date: date | None = None) -> dict[str, Any]:
        """Fetch body data: body composition, hydration, fitness age.

        API calls: get_body_composition, get_hydration_data, get_fitness_age (3 calls)
        """
        if target_date is None:
            target_date = self.today()

        body_composition = await self._safe_call(self.get_body_composition, target_date)
        body_composition = body_composition or {}

        hydration = await self._safe_call(self.get_hydration_data, target_date)
        hydration = hydration or {}

        fitness_age = await self._safe_call(self.get_fitness_age, target_date)
        fitness_age = fitness_age or {}

        data = {
            **body_composition,
            **hydration,
            **fitness_age,
        }
        return _add_computed_fields(data)

    async def fetch_goals_data(self, *, lifetime_totals: bool = True) -> dict[str, Any]:
        """Fetch goals data: goals, badges, lifetime totals.

        lifetimeTotalsHidden is True when Garmin refused the lifetime totals
        because they aren't shown in the user's profile (see
        _lifetime_totals); lifetimeTotals is then empty.

        API calls: get_goals×3, get_earned_badges (4 calls), plus
                   get_lifetime_totals at most once an hour unless
                   lifetime_totals is False
        """
        active_goals = await self._safe_call(self.get_goals, "active")
        future_goals = await self._safe_call(self.get_goals, "future")
        past_goals = await self._safe_call(self.get_goals, "past")

        raw_badges = await self._safe_call(self.get_earned_badges)
        raw_badges = raw_badges or []

        # Calculate points before trimming
        user_points = sum(
            (badge.get("badgePoints") or 0) * (badge.get("badgeEarnedNumber") or 1)
            for badge in raw_badges
        )
        level_points = {
            1: 0,
            2: 20,
            3: 60,
            4: 140,
            5: 300,
            6: 600,
            7: 1200,
            8: 2400,
            9: 4800,
            10: 9600,
        }
        user_level = 1
        for level, points in level_points.items():
            if user_points >= points:
                user_level = level

        # Trim badges to only essential fields (reduces data from ~30 to 9 fields per badge)
        badges = [
            {
                "badgeName": b.get("badgeName"),
                "badgeUuid": b.get("badgeUuid"),
                "badgeKey": b.get("badgeKey"),
                "badgeCategoryId": b.get("badgeCategoryId"),
                "badgeDifficultyId": b.get("badgeDifficultyId"),
                "badgeTypeIds": b.get("badgeTypeIds"),
                "badgePoints": b.get("badgePoints"),
                "badgeEarnedDate": b.get("badgeEarnedDate"),
                "badgeEarnedNumber": b.get("badgeEarnedNumber"),
            }
            for b in raw_badges
        ]

        return {
            "activeGoals": active_goals or [],
            "futureGoals": future_goals or [],
            "goalsHistory": (past_goals or [])[:10],
            "badges": badges,
            "userPoints": user_points,
            "userLevel": user_level,
            **(
                await self._lifetime_totals()
                if lifetime_totals
                else {"lifetimeTotals": {}, "lifetimeTotalsHidden": False}
            ),
        }

    async def _lifetime_totals(self) -> dict[str, Any]:
        """Lifetime totals, and whether Garmin hides them.

        Garmin answers 403 unless "Lifetime Totals" is shown in the user's
        profile (Account Settings > Public Profile > Show in profile; the
        profile can stay private); that is reported as lifetimeTotalsHidden.
        Only real totals are cached (hourly): a hidden or failed answer is
        asked again on the next poll, so changing the setting shows at once.
        """
        cached = self._slow_cache.get("lifetime_totals")
        if cached and time.monotonic() - cached[0] < _SLOW_CACHE_SECONDS:
            return cast(dict[str, Any], cached[1])
        try:
            totals = await self.get_lifetime_totals()
        except GarminAPIError as err:
            if err.status_code == 403:
                return {"lifetimeTotals": {}, "lifetimeTotalsHidden": True}
            _LOGGER.warning("API call get_lifetime_totals failed: %s", err)
            return {"lifetimeTotals": {}, "lifetimeTotalsHidden": False}
        result = {"lifetimeTotals": totals, "lifetimeTotalsHidden": False}
        self._slow_cache["lifetime_totals"] = (time.monotonic(), result)
        return result

    async def fetch_gear_data(
        self, timezone: str | None = None, *, solar: bool = True
    ) -> dict[str, Any]:
        """Fetch gear data: gear, defaults, stats, alarms, solar, devices, sensors.

        API calls: get_gear_list (usage totals included), get_gear_defaults,
                   get_devices, get_device_alarms, get_device_last_used,
                   get_sensors, plus get_device_solar_data for every device
                   unless solar is False (solarIntensity is then empty)
        """
        gear = await self._safe_call(self.get_gear_list) or []
        gear_defaults: list[dict[str, Any]] = []
        profile = await self._safe_call(self.get_user_profile)
        if gear and profile:
            gear_defaults = (
                await self._safe_call(self.get_gear_defaults, profile.profile_id) or []
            )

        gear_default_activities: dict[str, list[str]] = {}
        for default in gear_defaults:
            uuid = default.get("uuid")
            activity_pk = default.get("activityTypePk")
            if uuid and activity_pk and default.get("defaultGear"):
                gear_default_activities.setdefault(_undashed_uuid(uuid), []).append(
                    _GEAR_ACTIVITY_TYPE_NAMES.get(activity_pk, f"type_{activity_pk}")
                )

        gear_stats: list[dict[str, Any]] = []
        for item in gear:
            raw_uuid = item.get("uuid")
            if not isinstance(raw_uuid, str) or not raw_uuid:
                continue
            # Legacy undashed uuid: entity ids built from it stay stable.
            uuid = _undashed_uuid(raw_uuid)
            brand, model = item.get("brand"), item.get("model")
            status = item.get("status")
            gear_type = item.get("gearType")
            gear_stats.append(
                {
                    "uuid": uuid,
                    "gearUuid": uuid,
                    "gearName": item.get("name") or "Unknown",
                    "gearTypeName": gear_type.capitalize()
                    if isinstance(gear_type, str)
                    else "Unknown",
                    "gearStatusName": status.lower()
                    if isinstance(status, str)
                    else "active",
                    "gearMakeName": brand,
                    "gearModelName": model,
                    "customMakeModel": " ".join(p for p in (brand, model) if p) or None,
                    "dateBegin": item.get("firstUseDate"),
                    "dateEnd": None,
                    "maximumMeters": item.get("maxUsageDistanceMeters"),
                    "maximumSeconds": item.get("maxUsageDurationSeconds"),
                    "totalDistance": item.get("distanceUsedMeters"),
                    "totalDurationSeconds": item.get("durationUsedSeconds"),
                    "totalActivities": item.get("numActivitiesLinked"),
                    "daysUsed": item.get("daysUsed"),
                    "notes": item.get("notes"),
                    "defaultForActivity": gear_default_activities.get(uuid, []),
                }
            )

        # Devices (shared by alarms and solar)
        devices = await self._safe_call(self.get_devices) or []
        trimmed_devices = [_trim_device(d) for d in devices]

        # Last used device / last sync time
        last_used_device = await self._safe_call(self.get_device_last_used) or {}

        # Alarms
        alarms = await self._safe_call(self.get_device_alarms, devices)
        next_alarms = self._calculate_next_active_alarms(alarms, timezone)

        # Solar intensity. No known field says which devices can charge from the
        # sun, so every device is asked; the ones without data are skipped.
        solar_intensity: list[dict[str, Any]] = []
        for device in devices if solar else []:
            device_id = device.get("deviceId")
            if not device_id:
                continue
            solar_data = await self._safe_call(self.get_device_solar_data, device_id)
            dtos = (solar_data or {}).get("solarDailyDataDTOs") or []
            if not dtos:
                continue
            readings = dtos[0].get("solarInputReadings") or []
            # A single "latest" reading only reflects solar conditions at the
            # moment of the last sync, which can be way off from the day as a
            # whole -- e.g. syncing at night reads ~0% even on a sunny day.
            # Aggregate the full day's
            # readings too, which cost nothing extra: they're already in the
            # same response.
            latest = None
            utilization_values: list[float] = []
            total_gain_ms = 0
            for reading in readings:
                utilization = reading.get("solarUtilization")
                if utilization is not None:
                    latest = reading
                    utilization_values.append(utilization)
                gain_ms = reading.get("activityTimeGainMs")
                if gain_ms is not None:
                    total_gain_ms += gain_ms
            solar_intensity.append(
                {
                    "deviceId": device_id,
                    "deviceName": device.get("productDisplayName")
                    or device.get("deviceTypeName"),
                    "solarUtilization": latest.get("solarUtilization")
                    if latest
                    else None,
                    "activityTimeGainMs": latest.get("activityTimeGainMs")
                    if latest
                    else None,
                    "readingTimestampGmt": latest.get("readingTimestampGmt")
                    if latest
                    else None,
                    "avgSolarUtilization": (
                        round(sum(utilization_values) / len(utilization_values), 1)
                        if utilization_values
                        else None
                    ),
                    "totalActivityTimeGainMinutes": (
                        round(total_gain_ms / 60000) if readings else None
                    ),
                }
            )

        # Paired ANT+/BLE sensors (power meters, HR straps, etc.) and their
        # battery status. Passed through untrimmed -- the field shape isn't
        # well documented, so a whitelist here risks silently dropping
        # fields a consumer actually wants.
        sensors = await self._safe_call(self.get_sensors) or []

        return {
            "gear": gear,
            "gearStats": gear_stats,
            "gearDefaults": gear_defaults,
            "nextAlarm": next_alarms,
            "solarIntensity": solar_intensity,
            "devices": trimmed_devices,
            "lastUsedDevice": last_used_device,
            "sensors": sensors,
        }

    async def fetch_blood_pressure_data(
        self, target_date: date | None = None
    ) -> dict[str, Any]:
        """Fetch blood pressure data.

        API calls: get_blood_pressure (1 call)
        """
        if target_date is None:
            target_date = self.today()

        blood_pressure_data: dict[str, Any] = {}
        # 365-day window: BP is logged manually and often infrequently; a
        # 30-day window made sensors go blank between measurements.
        bp_response = await self._safe_call(
            self.get_blood_pressure,
            target_date - timedelta(days=365),
            target_date,
        )
        if bp_response and isinstance(bp_response, dict):
            summaries = bp_response.get("measurementSummaries", [])

            all_measurements: list[dict[str, Any]] = []
            for summary in summaries:
                measurements = summary.get("measurements", [])
                all_measurements.extend(measurements)

            if all_measurements:
                latest_bp = max(
                    all_measurements,
                    key=lambda m: m.get("measurementTimestampLocal", ""),
                )
                blood_pressure_data = {
                    "bpSystolic": latest_bp.get("systolic"),
                    "bpDiastolic": latest_bp.get("diastolic"),
                    "bpPulse": latest_bp.get("pulse"),
                    "bpMeasurementTime": latest_bp.get("measurementTimestampLocal"),
                    "bpCategory": latest_bp.get("category"),
                    "bpCategoryName": latest_bp.get("categoryName"),
                }
            elif summaries:
                latest_summary = max(
                    summaries,
                    key=lambda s: s.get("startDate", ""),
                )
                blood_pressure_data = {
                    "bpSystolic": latest_summary.get("highSystolic"),
                    "bpDiastolic": latest_summary.get("highDiastolic"),
                    "bpPulse": None,
                    "bpMeasurementTime": latest_summary.get("startDate"),
                    "bpCategory": latest_summary.get("category"),
                    "bpCategoryName": latest_summary.get("categoryName"),
                }

        return blood_pressure_data

    async def fetch_menstrual_data(
        self, target_date: date | None = None
    ) -> dict[str, Any]:
        """Fetch menstrual data: day summary and calendar predictions.

        API calls: get_menstrual_data, get_menstrual_calendar (2 calls)
        """
        if target_date is None:
            target_date = self.today()

        menstrual_data = await self._safe_call(self.get_menstrual_data, target_date)
        menstrual_data = menstrual_data or {}

        menstrual_calendar = await self._safe_call(self.get_menstrual_calendar)
        menstrual_calendar = menstrual_calendar or {}

        return {
            "menstrualData": menstrual_data,
            "menstrualCalendar": menstrual_calendar,
        }

    async def fetch_nutrition_data(
        self, target_date: date | None = None
    ) -> dict[str, Any]:
        """Fetch nutrition data: consumed macros, goals, per-meal breakdown.

        API calls: get_nutrition_log (1 call)

        Returns {} when the account has no Connect+ nutrition setup.
        """
        if target_date is None:
            target_date = self.today()

        log = await self._safe_call(self.get_nutrition_log, target_date)
        if not log:
            return {}

        return _transform_nutrition_log(log)

    async def fetch_move_iq_data(
        self, target_date: date | None = None
    ) -> dict[str, Any]:
        """Fetch Move IQ events of the last 7 days, with today's and the week's totals.

        API calls: get_move_iq_events for today on every poll, and for each of
        the 6 days before at most once an hour (a late watch sync can still
        add events to them).

        Errors are raised rather than swallowed: a failed day would otherwise
        read as a day without events and make the totals drop.
        """
        if target_date is None:
            target_date = self.today()

        oldest = target_date - timedelta(days=_MOVE_IQ_DAYS - 1)
        for key in [
            k
            for k in self._slow_cache
            if k.startswith(_MOVE_IQ_CACHE_PREFIX)
            and k < f"{_MOVE_IQ_CACHE_PREFIX}{oldest.isoformat()}"
        ]:
            del self._slow_cache[key]

        events: list[dict[str, Any]] = []
        for offset in range(_MOVE_IQ_DAYS):
            day = target_date - timedelta(days=offset)
            key = f"{_MOVE_IQ_CACHE_PREFIX}{day.isoformat()}"
            cached = self._slow_cache.get(key)
            if offset and cached and time.monotonic() - cached[0] < _SLOW_CACHE_SECONDS:
                raw = cached[1]
            else:
                raw = await self.get_move_iq_events(day)
                self._slow_cache[key] = (time.monotonic(), raw)
            events.extend(
                trimmed
                for item in raw
                if isinstance(item, dict) and (trimmed := _trim_move_iq_event(item))
            )

        events.sort(key=lambda e: e["startTime"], reverse=True)
        return {
            "moveIqEvents": events,
            "lastMoveIqEvent": events[0] if events else {},
            "moveIqToday": _summarize_move_iq(
                [e for e in events if e["calendarDate"] == target_date]
            ),
            "moveIqLast7Days": _summarize_move_iq(events),
        }
