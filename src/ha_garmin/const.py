"""Constants for ha_garmin."""

# Garmin Connect base URLs
GARMIN_CONNECT = "https://connect.garmin.com"
GARMIN_CONNECT_API = f"{GARMIN_CONNECT}/gc-api"

# User/Profile endpoints
USER_PROFILE_URL = f"{GARMIN_CONNECT_API}/userprofile-service/socialProfile"
USER_SUMMARY_URL = f"{GARMIN_CONNECT_API}/usersummary-service/usersummary/daily"
USER_SETTINGS_URL = (
    f"{GARMIN_CONNECT_API}/userprofile-service/userprofile/user-settings"
)

# Activity endpoints
ACTIVITIES_URL = (
    f"{GARMIN_CONNECT_API}/activitylist-service/activities/search/activities"
)
ACTIVITY_DETAILS_URL = f"{GARMIN_CONNECT_API}/activity-service/activity"
WORKOUTS_URL = f"{GARMIN_CONNECT_API}/workout-service/workouts"
WORKOUT_URL = f"{GARMIN_CONNECT_API}/workout-service/workout"
# A plan's workouts have a UUID instead of a workout ID; this reads them.
ADAPTIVE_WORKOUT_URL = f"{GARMIN_CONNECT_API}/workout-service/fbt-adaptive"
GRAPHQL_URL = f"{GARMIN_CONNECT_API}/graphql-gateway/graphql"
WORKOUT_SCHEDULE_URL = f"{GARMIN_CONNECT_API}/workout-service/schedule"
CALENDAR_URL = f"{GARMIN_CONNECT_API}/calendar-service/year"
CALENDAR_EVENTS_URL = f"{GARMIN_CONNECT_API}/calendar-service/events"
TRAINING_PLANS_URL = f"{GARMIN_CONNECT_API}/trainingplan-service/trainingplan/plans"
ADAPTIVE_TRAINING_PLAN_URL = (
    f"{GARMIN_CONNECT_API}/trainingplan-service/trainingplan/fbt-adaptive"
)
# atp-api/atp/athlete/calendar (a different API gateway, not gc-api) would
# give the weekly workout day-markers, but wants session cookies + a CSRF
# token this client can't currently produce -- tried and reverted. Not
# defined here for that reason;
# see git history on this file if picking it back up.

# Wellness endpoints
HRV_URL = f"{GARMIN_CONNECT_API}/hrv-service/hrv"
SLEEP_URL = f"{GARMIN_CONNECT_API}/sleep-service/sleep/dailySleepData"
DAILY_HEART_RATE_URL = f"{GARMIN_CONNECT_API}/wellness-service/wellness/dailyHeartRate"
# The day's stress and Body Battery samples
DAILY_STRESS_URL = f"{GARMIN_CONNECT_API}/wellness-service/wellness/dailyStress"
# Move IQ: walks, runs, rides... the watch detects without an activity started
DAILY_EVENTS_URL = f"{GARMIN_CONNECT_API}/wellness-service/wellness/dailyEvents"
HYDRATION_URL = f"{GARMIN_CONNECT_API}/usersummary-service/usersummary/hydration/daily"
HYDRATION_LOG_URL = (
    f"{GARMIN_CONNECT_API}/usersummary-service/usersummary/hydration/log"
)
DAILY_STEPS_URL = f"{GARMIN_CONNECT_API}/usersummary-service/stats/steps/daily"
LIFETIME_TOTALS_URL = (
    f"{GARMIN_CONNECT_API}/usersummary-service/stats/connectLifetimeTotals"
)

# Body composition endpoints
BODY_COMPOSITION_URL = f"{GARMIN_CONNECT_API}/weight-service/weight/range"
WEIGHT_LATEST_URL = f"{GARMIN_CONNECT_API}/weight-service/weight/latest"

# Fitness/Training endpoints
TRAINING_READINESS_URL = (
    f"{GARMIN_CONNECT_API}/metrics-service/metrics/trainingreadiness"
)
TRAINING_STATUS_URL = (
    f"{GARMIN_CONNECT_API}/metrics-service/metrics/trainingstatus/aggregated"
)
ENDURANCE_SCORE_URL = f"{GARMIN_CONNECT_API}/metrics-service/metrics/endurancescore"
HILL_SCORE_URL = f"{GARMIN_CONNECT_API}/metrics-service/metrics/hillscore"
FITNESS_AGE_URL = f"{GARMIN_CONNECT_API}/fitnessage-service/fitnessage"
SENSORS_URL = f"{GARMIN_CONNECT_API}/device-service/sensors"
LACTATE_THRESHOLD_URL = (
    f"{GARMIN_CONNECT_API}/biometric-service/biometric/latestLactateThreshold"
)
POWER_TO_WEIGHT_URL = (
    f"{GARMIN_CONNECT_API}/biometric-service/biometric/powerToWeight/latest"
)

# Device endpoints
DEVICES_URL = f"{GARMIN_CONNECT_API}/device-service/deviceregistration/devices"
DEVICE_SOLAR_URL = f"{GARMIN_CONNECT_API}/web-gateway/solar"
DEVICE_LAST_USED_URL = f"{GARMIN_CONNECT_API}/device-service/deviceservice/mylastused"

# Respiration and SPO2 endpoints

# Goals & Gamification endpoints
GOALS_URL = f"{GARMIN_CONNECT_API}/goal-service/goal/goals"
BADGES_URL = f"{GARMIN_CONNECT_API}/badge-service/badge/earned"

# Gear endpoints
GEAR_BASE_URL = f"{GARMIN_CONNECT_API}/gear-service/gear"
GEAR_DEFAULTS_URL = f"{GARMIN_CONNECT_API}/gear-service/gear/user"

# Health endpoints
BLOOD_PRESSURE_URL = f"{GARMIN_CONNECT_API}/bloodpressure-service/bloodpressure/range"
BLOOD_PRESSURE_SET_URL = f"{GARMIN_CONNECT_API}/bloodpressure-service/bloodpressure"
MENSTRUAL_URL = f"{GARMIN_CONNECT_API}/periodichealth-service/menstrualcycle/dayview"
MENSTRUAL_CALENDAR_URL = f"{GARMIN_CONNECT_API}/periodichealth-service/menstrualcycle/calendar/{{start_date}}/{{end_date}}"

# Nutrition endpoints
NUTRITION_QUICK_ADD_URL = f"{GARMIN_CONNECT_API}/nutrition-service/food/logs/quickAdd"
NUTRITION_LOGS_URL = f"{GARMIN_CONNECT_API}/nutrition-service/food/logs"

# Upload/Write endpoints
UPLOAD_URL = f"{GARMIN_CONNECT_API}/upload-service/upload"
ACTIVITY_CREATE_URL = f"{GARMIN_CONNECT_API}/activity-service/activity"
ACTIVITY_DOWNLOAD_URL = f"{GARMIN_CONNECT_API}/download-service/files/activity"
ACTIVITY_EXPORT_URL = f"{GARMIN_CONNECT_API}/download-service/export"
COURSE_URL = f"{GARMIN_CONNECT_API}/course-service/course"
COURSE_IMPORT_URL = f"{COURSE_URL}/import"
GEAR_LINK_URL = f"{GARMIN_CONNECT_API}/gear-service/gear/link"
ANIMAL_URL = f"{GARMIN_CONNECT_API}/animal-service/animal"

# Default headers for cookie-based API auth
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"
    ),
    "Accept": "application/json",
    "NK": "NT",
}

# China domain
