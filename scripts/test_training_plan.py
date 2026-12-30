#!/usr/bin/env python3
"""Show what Garmin returns for training plan and suggested workouts (read-only).

Prints field names, types, durations and step types. IDs, names and texts are
masked, so the output can be shared. Nothing on the account is changed.

Run scripts/test_fetch_data.py once first, to log in and save the tokens.
"""

import asyncio
import re
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from ha_garmin import GarminAuth, GarminClient
from ha_garmin.client import _workout_detail_fields
from ha_garmin.const import GARMIN_CONNECT_API

TOKEN_FILE = Path(__file__).resolve().parent.parent / ".garmin_tokens.json"
UUID = re.compile(r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")
# Values that say nothing about the person but matter for the parser.
SHOWN = re.compile(
    r"(duration|distance|TypeKey$|^itemType$|^tpType$|^isRestDay$|^stepOrder$"
    r"|^segmentOrder$|^numberOfIterations$|^endConditionValue$|^type$)",
    re.IGNORECASE,
)


def shape(value: Any, key: str = "", depth: int = 0) -> str:
    """Describe a response: structure and types, with private values masked."""
    pad = "  " * (depth + 1)
    if isinstance(value, dict):
        rows = [f"{pad}{k}: {shape(v, k, depth + 1)}" for k, v in value.items()]
        return "{\n" + "\n".join(rows) + "\n" + "  " * depth + "}" if rows else "{}"
    if isinstance(value, list):
        if not value:
            return "[]"
        return f"list of {len(value)}, first: {shape(value[0], key, depth + 1)}"
    if value is None:
        return "null"
    if SHOWN.search(key):
        return repr(value)
    if isinstance(value, str) and UUID.match(value):
        return "<uuid>"
    return f"<{type(value).__name__}>"


async def attempt(label: str, call: Any) -> Any:
    """Run one read; report a failure without stopping the others."""
    try:
        return await call
    except Exception as err:
        status = getattr(err, "status_code", None)
        print(f"{label}: FAILED {type(err).__name__} {status or ''}")
        return None


async def main() -> None:
    auth = GarminAuth()
    if not auth.load_session(str(TOKEN_FILE)):
        sys.exit("No saved login. Run scripts/test_fetch_data.py first.")
    async with GarminClient(auth) as client:
        today = date.today()
        try:
            print("== 1. Calendar: scheduled items this month")
            url = (
                f"{GARMIN_CONNECT_API}/calendar-service/year/{today.year}"
                f"/month/{today.month - 1}"
            )
            month = await attempt("calendar", client._request("GET", url)) or {}
            items = [
                i
                for i in month.get("calendarItems") or []
                if i.get("itemType") in ("workout", "fbtAdaptiveWorkout")
            ]
            print(f"{len(items)} items")
            for kind in ("workout", "fbtAdaptiveWorkout"):
                if of_kind := [i for i in items if i["itemType"] == kind]:
                    print(f"{kind} ({len(of_kind)}): {shape(of_kind[-1])}")

            print("\n== 2. Training plan schedule, today and the next 7 days")
            uuids: list[str] = []
            shown = False
            for offset in range(8):
                day = today + timedelta(days=offset)
                query = (
                    f'query{{trainingPlanScalar(calendarDate:"{day}", '
                    'lang:"en-US", firstDayOfWeek:"monday")}'
                )
                answer = await attempt(
                    f"day +{offset}",
                    client._post_request(
                        f"{GARMIN_CONNECT_API}/graphql-gateway/graphql",
                        {"query": query},
                    ),
                )
                if answer is None:
                    break
                plan = (answer.get("data") or {}).get("trainingPlanScalar") or {}
                found = [
                    w
                    for p in plan.get("trainingPlanWorkoutScheduleDTOS") or []
                    for w in p.get("workoutScheduleSummaries") or []
                ]
                print(f"day +{offset}: {len(found)} workouts")
                if not shown and (found or offset == 7):
                    print(shape(answer))
                    shown = True
                for workout in found:
                    uuid = workout.get("workoutUuid")
                    if uuid and UUID.match(uuid) and uuid not in uuids:
                        uuids.append(uuid)

            print(f"\n== 3. Workout detail by UUID ({len(uuids)} found, max 2 read)")
            for uuid in uuids[:2]:
                url = f"{GARMIN_CONNECT_API}/workout-service/fbt-adaptive/{uuid}"
                detail = await attempt("detail", client._request("GET", url))
                if detail:
                    print(shape(detail))
                    fields = _workout_detail_fields(detail)
                    print(
                        "Current parser gives: duration",
                        fields.get("estimatedDurationInSecs"),
                        "| distance",
                        fields.get("estimatedDistanceInMeters"),
                        "| steps",
                        len(fields["workoutSteps"]),
                    )
        finally:
            auth.save_session(str(TOKEN_FILE))  # the token may have been refreshed


if __name__ == "__main__":
    asyncio.run(main())
