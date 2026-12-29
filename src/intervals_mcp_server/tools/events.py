"""
Event-related MCP tools for Intervals.icu.

This module contains tools for retrieving, creating, updating, and deleting athlete events.
"""

# pylint: disable=too-many-lines

import json
from dataclasses import dataclass
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BeforeValidator, Field

from intervals_mcp_server.api.client import make_intervals_request, seg
from intervals_mcp_server.config import get_config
from intervals_mcp_server.utils.dates import (
    athlete_today,
    dated,
    event_day_span,
    get_default_end_date,
    get_default_future_end_date,
    get_default_start_date,
    today_anchor,
    today_json,
)
from intervals_mcp_server.utils.params import AllowDuplicate, AthleteId, DryRun, OutputFormat, lower_choice, upper_choice
from intervals_mcp_server.utils.formatting import (
    event_type_label,
    format_event_details,
    format_event_summary,
    multi_day_last_day,
)
from intervals_mcp_server.utils.sports import hms
from intervals_mcp_server.utils.types import WorkoutDoc
from intervals_mcp_server.utils.validation import (
    infer_activity_type,
    resolve_athlete_id,
    validate_date,
)
from intervals_mcp_server.utils.workout_validation import (
    coerce_workout_doc,
    is_blank_workout_doc,
    is_structured_workout,
    warnings_note,
    workout_text_for_write,
    write_refusal,
)
from intervals_mcp_server.utils.write_safety import (
    check_duplicates,
    deletion_row,
    dry_run_answer,
    duplicate_check_failed,
    duplicate_refusal,
    is_not_found,
    parse_warnings,
    second_sessions,
    sent_shape,
    short_warnings,
    stored_summary,
    verify_write,
)

# Import mcp instance from shared module for tool registration
from intervals_mcp_server.mcp_instance import tool

config = get_config()


# Categories add_or_update_event can create or set. TARGET is not offered: a weekly target
# needs load/time/distance target fields this tool does not have (it would be an empty target).
EVENT_CATEGORIES = (
    "WORKOUT", "RACE_A", "RACE_B", "RACE_C", "NOTE", "HOLIDAY", "SICK", "INJURED",
)
# Categories that carry a sport (type); notes and sick/holiday/injury days do not.
SPORT_CATEGORIES = ("WORKOUT", "RACE_A", "RACE_B", "RACE_C")
# Categories delete_events_by_date_range may delete. Plan phases, season markers and the
# fitness-model events (SET_EFTP, SET_FITNESS, FITNESS_DAYS) change the plan or past CTL/ATL
# and can only be deleted one by one with delete_event.
DELETABLE_CATEGORIES = ("WORKOUT", "RACE_A", "RACE_B", "RACE_C", "NOTE", "TARGET", "HOLIDAY", "SICK", "INJURED")
MAX_DELETE_RANGE_DAYS = 31
MAX_DELETE_EVENTS = 100
MAX_BULK_EVENTS = 100


def _prepare_event_data(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    name: str | None,
    event_type: str | None,
    start_date_local: str | None,
    description: str | None,
    moving_time: int | None,
    distance: int | None,
    indoor: bool | None = None,
    category: str | None = None,
    color: str | None = None,
) -> dict[str, Any]:
    """The event payload; only fields that are set are sent (an update changes nothing else)."""
    event_data: dict[str, Any] = {
        "start_date_local": start_date_local,
        "category": category,
        "name": name,
        "description": description,
        "type": event_type,
        "moving_time": moving_time,
        "distance": distance,
        "indoor": indoor,
        "color": color,
    }
    return {key: value for key, value in event_data.items() if value is not None}


def _prepare_note_data(  # pylint: disable=too-many-arguments
    name: str | None, description: str | None, start_date: str | None, color: str | None, *,
    for_week: bool | None = None, is_update: bool = False,
) -> dict[str, Any]:
    """Prepare note (category NOTE) data; fields that are not set are not sent.

    The category is only sent when creating: an update must never turn another event into a note.
    """
    note = {
        "category": None if is_update else "NOTE",
        "name": name,
        "description": description,
        "start_date_local": start_date + "T00:00:00" if start_date else None,
        "color": color,
        "for_week": for_week,
    }
    return {key: value for key, value in note.items() if value is not None}


def _handle_event_response(
    result: dict[str, Any] | list[dict[str, Any]] | None,
    action: str,
    athlete_id: str,
    start_date: str | None,
) -> str:
    """Handle API response and format appropriate message."""
    verb = {"created": "creating", "updated": "updating"}.get(action, action)
    if isinstance(result, dict) and "error" in result:
        error_message = result.get("message", "Unknown error")
        return f"Error {verb} event: {error_message}"
    if not result:
        return f"No events {action} for athlete {athlete_id}."
    if isinstance(result, dict):
        return f"Successfully {action} event id: {result.get('id')}"
    return f"Event {action} successfully" + (f" at {start_date}" if start_date else "")


def _check_amounts(moving_time: Any, distance: Any) -> str | None:
    """moving_time and distance must be non-negative integers when given."""
    for key, value in (("moving_time", moving_time), ("distance", distance)):
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int):
            return f"'{key}' must be an integer"
        if value < 0:
            return f"'{key}' must not be negative"
    return None


EVENT_JSON_FIELDS = (
    "id",
    "start_date_local",
    "end_date_local",
    "category",
    "type",
    "name",
    "description",
    "moving_time",
    "distance",
    "icu_training_load",
    "icu_intensity",
    "indoor",
    "paired_activity_id",
    "tags",
    "color",
    "plan_name",
    "updated",
    "for_week",
)


def _event_json(event: dict[str, Any], include_workout_doc: bool = False) -> dict[str, Any]:
    """Compact machine-readable view of an event (workout_doc optional)."""
    row = {key: event.get(key) for key in EVENT_JSON_FIELDS if key in event}
    row["type_label"] = event_type_label(event)
    if include_workout_doc and "workout_doc" in event:
        row["workout_doc"] = event.get("workout_doc")
    return row


@tool("read")
async def get_events(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    athlete_id: AthleteId = None,
    start_date: Annotated[str | None, Field(description="First day YYYY-MM-DD; default today")] = None,
    end_date: Annotated[str | None, Field(description="Last day YYYY-MM-DD; default 30 days ahead")] = None,
    categories: Annotated[str | None, Field(description='Comma-separated categories, e.g. "WORKOUT" or "RACE_A,RACE_B,RACE_C,NOTE"; default all')] = None,
    output_format: Annotated[OutputFormat, Field(description="text or json (events with technical fields)")] = "text",
) -> str:
    """Use to see the athlete's calendar: planned workouts, races, notes and other events of a date range (default today to 30 days ahead).

    Each event shows its category (Workout, Race A/B/C, Note ...), sport (Ride, Run ...), planned time and load, and the paired activity once it has been done. Full workout steps: get_event_by_id. Plan phases and weekly targets: get_training_plan.
    """
    # Resolve athlete ID
    athlete_id_to_use, error_msg = resolve_athlete_id(athlete_id, config.athlete_id)
    if error_msg:
        return error_msg

    # Parse date parameters (events use different defaults)
    if not start_date:
        start_date = get_default_end_date()
    if not end_date:
        end_date = get_default_future_end_date()

    # Call the Intervals.icu API
    params: dict[str, str] = {"oldest": start_date, "newest": end_date}
    if categories:
        params["category"] = ",".join(c.strip().upper() for c in categories.split(",") if c.strip())

    result = await make_intervals_request(
        url=f"/athlete/{seg(athlete_id_to_use)}/events", params=params
    )

    if isinstance(result, dict) and "error" in result:
        error_message = result.get("message", "Unknown error")
        return f"Error fetching events: {error_message}"

    # Format the response
    if not result:
        return f"No events found for athlete {athlete_id_to_use} in the specified date range."

    # Ensure result is a list
    events = result if isinstance(result, list) else []

    if not events:
        return f"No events found for athlete {athlete_id_to_use} in the specified date range."

    if output_format.strip().lower() == "json":
        return json.dumps(
            {"events": [_event_json(e) for e in events if isinstance(e, dict)]},
            ensure_ascii=False,
        )

    events_summary = "Events:\n\n"
    for event in events:
        if not isinstance(event, dict):
            continue

        events_summary += format_event_summary(event) + "\n\n"

    return events_summary


@tool("read")
async def get_event_by_id(
    event_id: Annotated[str, Field(description="Intervals.icu event id (get_events)")],
    athlete_id: AthleteId = None,
    output_format: Annotated[OutputFormat, Field(description="text or json (complete event incl. workout_doc)")] = "text",
    resolve_targets: Annotated[bool, Field(description="Resolve %FTP / %LTHR / pace targets of the steps to W, bpm and m/s")] = False,
) -> str:
    """Use to read one calendar event completely, e.g. to read back a workout right after writing it.

    Returns category and sport, planned time and load, the paired activity and the full workout document (steps, planned time in zones).
    """
    # Resolve athlete ID
    athlete_id_to_use, error_msg = resolve_athlete_id(athlete_id, config.athlete_id)
    if error_msg:
        return error_msg

    # Call the Intervals.icu API (the endpoint is /events/{id}, plural)
    params = {"resolve": "true"} if resolve_targets else None
    result = await make_intervals_request(
        url=f"/athlete/{seg(athlete_id_to_use)}/events/{seg(event_id)}", params=params
    )

    if isinstance(result, dict) and "error" in result:
        error_message = result.get("message", "Unknown error")
        return f"Error fetching event details: {error_message}"

    # Format the response
    if not result:
        return f"No details found for event {event_id}."

    if not isinstance(result, dict):
        return f"Invalid event format for event {event_id}."

    if output_format.strip().lower() == "json":
        row = _event_json(result, include_workout_doc=True)
        last_day = multi_day_last_day(result)
        if last_day is not None:  # end_date_local is the midnight after the last day
            row["last_day"] = last_day.isoformat()
        return json.dumps(row, ensure_ascii=False)

    return format_event_details(result)


@tool("destructive")
async def delete_event(  # pylint: disable=too-many-return-statements
    event_id: Annotated[str, Field(description="Intervals.icu event id to delete")],
    athlete_id: AthleteId = None,
) -> str:
    """Use only when the athlete explicitly asks to delete one calendar event (workout, race, note, plan phase ...).

    DELETES the event from Intervals.icu permanently; this cannot be undone. Show the event (get_event_by_id) and get the athlete's confirmation first; the answer names what was deleted. Several events of a range: delete_events_by_date_range with its preview.
    """
    athlete_id_to_use, error_msg = resolve_athlete_id(athlete_id, config.athlete_id)
    if error_msg:
        return error_msg
    if not event_id:
        return "Error: No event ID provided."
    url = f"/athlete/{seg(athlete_id_to_use)}/events/{seg(event_id)}"
    event = await make_intervals_request(url=url)
    if is_not_found(event) or (not event and not isinstance(event, list)):
        return f"Event {event_id} not found; nothing was deleted."
    if isinstance(event, dict) and "error" in event:
        return f"Error reading event {event_id} before deleting it: {event.get('message')}. Nothing was deleted."
    if not isinstance(event, dict):
        return f"Error: unexpected answer when reading event {event_id}. Nothing was deleted."
    result = await make_intervals_request(url=url, method="DELETE")
    if is_not_found(result):
        return f"Event {event_id} was already gone; nothing was deleted."
    if isinstance(result, dict) and "error" in result:
        return f"Error deleting event {event_id}: {result.get('message')}. Check with get_event_by_id whether it still exists."
    row = deletion_row(event)
    paired = f"paired with activity {row['paired_activity_id']}" if row["paired_activity_id"] else "not paired with an activity"
    sport = f" {row['type']}" if row["type"] else ""
    return f"Deleted event {row['id'] or event_id}: {row['date']} {row['category']}{sport} '{row['name'] or 'unnamed'}' ({paired})."


def _parse_categories(categories: str | None) -> list[str] | str:
    """Categories to delete (default WORKOUT) or an error string."""
    wanted = [c.strip().upper() for c in (categories or "WORKOUT").split(",") if c.strip()]
    if not wanted:
        wanted = ["WORKOUT"]
    unknown = [c for c in wanted if c not in DELETABLE_CATEGORIES]
    if unknown:
        return (
            f"Error: categories {', '.join(unknown)} cannot be deleted by date range; use one or more of "
            f"{', '.join(DELETABLE_CATEGORIES)} (plan phases and fitness-model events: delete_event by id)."
        )
    return list(dict.fromkeys(wanted))


def _select_for_deletion(
    events: list[dict[str, Any]], wanted: list[str], start: str, end: str, include_paired: bool
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(events to delete, events kept with the reason) after the client-side checks.

    Only events whose START day lies in the range are deleted (a holiday or plan phase that
    started earlier and only overlaps the range is kept), only the requested categories, and
    planned workouts already paired with a completed activity only with include_paired.
    """
    selected: list[dict[str, Any]] = []
    kept: list[dict[str, Any]] = []
    for event in events:
        if not isinstance(event, dict) or event.get("id") is None:
            continue
        row = deletion_row(event)
        if event.get("category") not in wanted:
            continue  # the API filter should already have excluded it
        if not start <= row["date"] <= end:
            kept.append({**row, "reason": "starts outside the date range"})
        elif event.get("paired_activity_id") and not include_paired:
            kept.append({**row, "reason": "paired with a completed activity (pass include_paired=true to delete)"})
        else:
            selected.append(row)
    return selected, kept


@tool("destructive")
async def delete_events_by_date_range(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-return-statements,too-many-locals,too-many-branches,too-many-statements
    start_date: Annotated[str, Field(description="First day YYYY-MM-DD (inclusive)")],
    end_date: Annotated[str, Field(description="Last day YYYY-MM-DD (inclusive), at most 31 days after start_date")],
    categories: Annotated[str, Field(description="Comma-separated categories to delete: WORKOUT, RACE_A, RACE_B, RACE_C, NOTE, TARGET, HOLIDAY, SICK, INJURED")] = "WORKOUT",
    dry_run: Annotated[bool, Field(description="true = only list what would be deleted; false = delete the confirm_ids")] = True,
    confirm_ids: Annotated[str | None, Field(description='Comma-separated event ids from the preview the athlete confirmed, e.g. "101,102"; required with dry_run=false')] = None,
    include_paired: Annotated[bool, Field(description="Also delete planned workouts already paired with a completed activity")] = False,
    athlete_id: AthleteId = None,
) -> str:
    """Use only when the athlete asks to clear calendar events of a date range; always in two steps.

    1. dry_run=true (default): nothing is deleted; the JSON lists the matching events (id, date, category, name). Show it to the athlete.
    2. dry_run=false with confirm_ids: DELETES only confirmed events that still match, one by one (cannot be undone); events added since the preview are never deleted.

    Only the named categories (default WORKOUT), only events that START in the range, at most 31 days per call; paired planned workouts are kept unless include_paired=true. The answer lists deleted, already gone, failed, not confirmed and no longer matching ids.
    """
    athlete_id_to_use, error_msg = resolve_athlete_id(athlete_id, config.athlete_id)
    if error_msg:
        return error_msg
    try:
        start = validate_date(start_date)
        end = validate_date(end_date)
    except ValueError as exc:
        return f"Error: {exc}"
    if end < start:
        return "Error: end_date must not be before start_date."
    span = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
    if span > MAX_DELETE_RANGE_DAYS:
        return (
            f"Error: the range covers {span} days; at most {MAX_DELETE_RANGE_DAYS} days can be deleted per call. "
            "Split it into several calls."
        )
    wanted = _parse_categories(categories)
    if isinstance(wanted, str):
        return wanted
    confirmed: list[str] = []
    if not dry_run:
        confirmed = [part.strip() for part in (confirm_ids or "").split(",") if part.strip()]
        if not confirmed:
            return (
                "Error: dry_run=false needs confirm_ids, the ids from the preview that the athlete confirmed. "
                "Call with dry_run=true first and show the list. Nothing was deleted."
            )
        if not all(part.isascii() and part.isdigit() for part in confirmed):
            return "Error: confirm_ids must be comma-separated numeric event ids. Nothing was deleted."
        if len(confirmed) > MAX_DELETE_EVENTS:
            return f"Error: at most {MAX_DELETE_EVENTS} events per call. Nothing was deleted."

    result = await make_intervals_request(
        url=f"/athlete/{seg(athlete_id_to_use)}/events",
        params={"oldest": start, "newest": end, "category": ",".join(wanted)},
    )
    if isinstance(result, dict) and "error" in result:
        return f"Error fetching events to delete: {result.get('message')}"
    events = [e for e in result if isinstance(e, dict)] if isinstance(result, list) else []
    selected, kept = _select_for_deletion(events, wanted, start, end, include_paired)
    payload: dict[str, Any] = {
        "dry_run": dry_run,
        "start_date": start,
        "end_date": end,
        "categories": wanted,
        "events": selected,
        "kept": kept,
    }
    if dry_run:
        ids = ",".join(str(row["id"]) for row in selected)
        payload["message"] = (
            f"Preview only, nothing was deleted: {len(selected)} event(s) match. After the athlete confirmed "
            f"this list, call again with dry_run=false and confirm_ids=\"{ids}\"."
            if selected else "Nothing to delete in this range for these categories."
        )
        return json.dumps(payload, ensure_ascii=False, indent=2)

    current = {str(row["id"]): row for row in selected}
    to_delete = [current[i] for i in dict.fromkeys(confirmed) if i in current]
    payload["not_confirmed"] = [row for key, row in current.items() if key not in confirmed]
    payload["no_longer_matching"] = [i for i in dict.fromkeys(confirmed) if i not in current]
    deleted: list[dict[str, Any]] = []
    already_gone: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for row in to_delete:
        answer = await make_intervals_request(
            url=f"/athlete/{seg(athlete_id_to_use)}/events/{seg(row['id'])}", method="DELETE"
        )
        if isinstance(answer, dict) and "error" in answer:
            if answer.get("status_code") == 404:
                already_gone.append(row)  # e.g. deleted by a retried request or in the web app
            else:
                failed.append({**row, "error": answer.get("message")})
        else:
            deleted.append(row)
    payload.update({"deleted": deleted, "already_gone": already_gone, "failed": failed})
    parts = [f"Deleted {len(deleted)} of {len(dict.fromkeys(confirmed))} confirmed event(s)"]
    if already_gone:
        parts.append(f"{len(already_gone)} were already gone")
    if failed:
        parts.append(f"{len(failed)} failed (see failed; check with get_events before retrying)")
    if payload["no_longer_matching"]:
        parts.append(f"{len(payload['no_longer_matching'])} confirmed id(s) no longer match the range/filters and were not deleted")
    if payload["not_confirmed"]:
        parts.append(f"{len(payload['not_confirmed'])} matching event(s) were not confirmed and were kept")
    payload["message"] = "; ".join(parts) + "."
    return json.dumps(payload, ensure_ascii=False, indent=2)


async def _fetch_event(athlete_id: str, event_id: str) -> tuple[dict[str, Any] | None, str | None]:
    """The current event (for checks before an update) or an error message."""
    result = await make_intervals_request(url=f"/athlete/{seg(athlete_id)}/events/{seg(event_id)}")
    if isinstance(result, dict) and "error" in result:
        return None, str(result.get("message", "Unknown error"))
    if not isinstance(result, dict) or not result:
        return None, f"event {event_id} not found"
    return result, None


def _time_of_day(event: dict[str, Any] | None) -> str:
    """The event's time component ("T07:30:00"), kept when the event is moved to another day."""
    value = str((event or {}).get("start_date_local") or "")
    return value[10:19] if len(value) >= 19 and value[10] == "T" else "T00:00:00"


def _blank(value: str | None) -> bool:
    return value is not None and not value.strip()


def _doc_as_dict(workout_doc: Any) -> dict[str, Any] | None:
    """The workout_doc as a plain dict (it arrives as a WorkoutDoc, from Python callers also as a dict)."""
    if isinstance(workout_doc, WorkoutDoc):
        return workout_doc.to_dict()
    return workout_doc if isinstance(workout_doc, dict) else None


@tool("write", overwrites=True)
async def add_or_update_event(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals,too-many-return-statements,too-many-branches
    workout_type: Annotated[str | None, Field(description="Sport, e.g. Ride, Run, Swim, Walk, Row, WeightTraining; needed for a new workout or race unless the name names exactly one sport")] = None,
    name: Annotated[str | None, Field(description="Event name; required when creating")] = None,
    athlete_id: AthleteId = None,
    event_id: Annotated[str | None, Field(description="Event to update; omit to create a new event")] = None,
    start_date: Annotated[str | None, Field(description="Day YYYY-MM-DD; default today when creating, unchanged when updating")] = None,
    workout_doc: Annotated[WorkoutDoc | None, Field(description="Structured workout (steps); REPLACES the planned workout. Format: intervals://workout-syntax")] = None,
    moving_time: Annotated[int | None, Field(description="Planned moving time in seconds (>= 0)")] = None,
    distance: Annotated[int | None, Field(description="Planned distance in metres (>= 0)")] = None,
    indoor: Annotated[bool | None, Field(description="Indoor/trainer session; omit to leave unchanged")] = None,
    category: Annotated[
        Literal["WORKOUT", "RACE_A", "RACE_B", "RACE_C", "NOTE", "HOLIDAY", "SICK", "INJURED"] | None,
        BeforeValidator(upper_choice),
        Field(description="Event category; WORKOUT when creating, unchanged when updating"),
    ] = None,
    description: Annotated[str | None, Field(description="Text instead of workout_doc: an exercise list or native Intervals.icu workout text, sent as-is; replaces the text")] = None,
    replace_workout: Annotated[bool, Field(description="Allow text or a workout without timed steps to replace a structured workout")] = False,
    color: Annotated[str | None, Field(description='Calendar colour as hex RGB, e.g. "#FF8800"; omit to leave unchanged')] = None,
    allow_duplicate: AllowDuplicate = False,
    dry_run: DryRun = False,
) -> str:
    """Use only when the athlete asks to put a planned workout, race or other event on the calendar or to change one. Writes to Intervals.icu.

    Without event_id a new event is created (name required, date default today, category WORKOUT; a duplicate of that day is refused: allow_duplicate); with event_id only the passed fields change, a new date keeps the time of day. workout_doc REPLACES the planned workout and is validated like validate_workout: with errors nothing is written. Text-only sessions (strength, yoga) go into description; text never silently replaces a structured workout (replace_workout). dry_run shows the exact request; the answer reads back what Intervals.icu stored and parsed. Read intervals://workout-syntax (get_guide) before writing steps.
    """
    athlete_id_to_use, error_msg = resolve_athlete_id(athlete_id, config.athlete_id)
    if error_msg:
        return error_msg

    is_update = bool(event_id)
    if not is_update and not (name or "").strip():
        return "Error: name is required when creating an event."
    if _blank(name):
        return "Error: name must not be blank."
    category_name = category.strip().upper() if category is not None else None
    if category_name is not None and category_name not in EVENT_CATEGORIES:
        return f"Error: category must be one of {', '.join(EVENT_CATEGORIES)}."
    amount_error = _check_amounts(moving_time, distance)
    if amount_error:
        return f"Error: {amount_error}."
    color = color.strip() if color and color.strip() else None  # "" from a client filling optional fields
    try:
        validated_date = validate_date(start_date) if start_date else None
    except ValueError as e:
        return f"Error: {e}"

    event_type = workout_type.strip() if workout_type and workout_type.strip() else None
    if not is_update:
        category_name = category_name or "WORKOUT"
        if category_name in SPORT_CATEGORIES:
            event_type = event_type or infer_activity_type(name)
            if not event_type:
                return (
                    f"Error: workout_type is required for a {category_name} whose name does not name exactly one "
                    "sport (e.g. Ride, Run, Swim, Walk, Row, WeightTraining)."
                )
        else:
            event_type = None  # notes, holidays, sick and injured days have no sport
        validated_date = validated_date or athlete_today().isoformat()

    workout = workout_text_for_write(workout_doc, event_type)
    if workout.problem:
        return write_refusal(workout.problem)
    if description is not None and not description.strip():
        description = None  # "" from a client filling optional fields: not given, never clears
    if workout.text is not None and description is not None:
        return "Error: pass either workout_doc or description, not both. Nothing was written."
    text = workout.text
    # Text (a description, or a workout_doc without timed steps) replacing a structured workout
    # needs replace_workout=true, however the text looks: "- legs heavy" is not a workout.
    replaces_with_text = workout.text_only if text is not None else description is not None
    if text is None:
        text = description

    start_local = None
    existing: dict[str, Any] | None = None
    if is_update and (validated_date or replaces_with_text):
        existing, fetch_error = await _fetch_event(athlete_id_to_use, str(event_id))
        if fetch_error:
            return f"Error: could not read event {event_id} before changing it: {fetch_error}. Nothing was changed."
        if replaces_with_text and is_structured_workout(existing) and not replace_workout:
            return (
                f"Error: event {event_id} holds a structured workout with timed steps; this text would replace it. "
                "Pass the new workout as steps in workout_doc, or replace_workout=true to replace it with text. "
                "Nothing was changed."
            )
    if validated_date:
        start_local = validated_date + (_time_of_day(existing) if is_update else "T00:00:00")

    event_data = _prepare_event_data(
        name, event_type, start_local, text, moving_time, distance, indoor, category=category_name, color=color
    )
    if is_update and not event_data:
        return "Error: nothing to update; pass at least one field to change."
    sent = sent_shape(_doc_as_dict(workout_doc) if workout.text is not None else None, text) if text is not None else None
    return await _write_event(
        athlete_id_to_use, event_data, event_id,
        _WriteOptions(validated_date, sent, workout.warnings, allow_duplicate, dry_run, "add_or_update_event"),
    )


@tool("write", overwrites=True)
async def add_or_update_note(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-return-statements,too-many-locals,too-many-branches
    name: Annotated[str | None, Field(description="Note title; required when creating")] = None,
    description: Annotated[str | None, Field(description="Plain text of the note; replaces the text on update (empty is ignored)")] = None,
    start_date: Annotated[str | None, Field(description="Day YYYY-MM-DD; default today when creating, unchanged when updating")] = None,
    color: Annotated[str | None, Field(description="Colour name, e.g. green, orange, red, blue; default green when creating")] = None,
    for_week: Annotated[bool | None, Field(description="true = week note (whole week from start_date, the week's first day), false = day note; default day note when creating, unchanged when updating")] = None,
    athlete_id: AthleteId = None,
    event_id: Annotated[str | None, Field(description="NOTE event to update; omit to create")] = None,
    clear_description: Annotated[bool, Field(description="Empty the note's text on update")] = False,
    allow_duplicate: AllowDuplicate = False,
    dry_run: DryRun = False,
) -> str:
    """Use only when the athlete asks to add or edit a plain text note (category NOTE) on the Intervals.icu calendar. Writes to Intervals.icu.

    Updates are partial: only the passed fields change (renaming keeps text, colour and date); an empty description never wipes the text, clear_description=true does. Only notes can be updated: anything else (a workout, a race) is refused, never turned into a note. A duplicate of that day is refused (allow_duplicate); dry_run shows the request; the answer reads back what was stored.
    """
    athlete_id_to_use, error_msg = resolve_athlete_id(athlete_id, config.athlete_id)
    if error_msg:
        return error_msg

    is_update = bool(event_id)
    if _blank(name):
        return "Error: name must not be blank."
    if not is_update:
        if not (name or "").strip():
            return "Error: name is required when creating a note."
        start_date = start_date or athlete_today().isoformat()
        color = color or "green"
        description = description if description is not None else ""

    elif clear_description:
        if description is not None and description.strip():
            return "Error: pass either description or clear_description=true, not both. Nothing was changed."
        description = ""
    elif description is not None and not description.strip():
        description = None  # a placeholder "" never wipes the note's text

    try:
        validated_date = validate_date(start_date) if start_date else None
    except ValueError as e:
        return f"Error: {e}"
    event_data = _prepare_note_data(name, description, validated_date, color, for_week=for_week, is_update=is_update)
    if is_update:
        if not event_data:
            return "Error: nothing to update; pass at least one field to change."
        existing, fetch_error = await _fetch_event(athlete_id_to_use, str(event_id))
        if fetch_error:
            return f"Error: could not read event {event_id}: {fetch_error}. Nothing was changed."
        if (existing or {}).get("category") != "NOTE":
            return (
                f"Error: event {event_id} is a {(existing or {}).get('category') or 'non-note'} event, not a NOTE; "
                "add_or_update_note only changes notes (use add_or_update_event for other events). Nothing was changed."
            )
        if "start_date_local" in event_data:
            event_data["start_date_local"] = str(validated_date) + _time_of_day(existing)
    return await _write_event(
        athlete_id_to_use, event_data, event_id,
        _WriteOptions(validated_date, None, [], allow_duplicate, dry_run, "add_or_update_note"),
    )


@dataclass(frozen=True)
class _WriteOptions:
    """How _write_event checks, sends and reports one event write."""

    start_date: str | None  # day of the event (for the answer)
    sent: dict[str, Any] | None  # workout sent (write_safety.sent_shape), compared on read-back
    warnings: list[str]  # validation warnings of the workout
    allow_duplicate: bool
    dry_run: bool
    update_tool: str  # tool named in a duplicate refusal


async def _write_event(
    athlete_id: str, event_data: dict[str, Any], event_id: str | None, options: _WriteOptions
) -> str:
    """Create (POST) or update (PUT) one event: duplicate check before a create, dry run, write
    and read-back of what Intervals.icu stored."""
    url = f"/athlete/{seg(athlete_id)}/events"
    if event_id:
        url += f"/{seg(event_id)}"
    extra: dict[str, Any] = {}
    if not event_id:
        if options.allow_duplicate:
            extra["duplicate_check"] = "skipped (allow_duplicate=true)"
        else:
            found, error = await check_duplicates(make_intervals_request, athlete_id, [event_data])
            if error:
                return duplicate_check_failed(error)
            if found[0]:
                return duplicate_refusal(found[0], options.update_tool)
            extra["duplicate_check"] = f"no event of this category and sport with the same name or content on {event_data['start_date_local'][:10]}"
    method = "PUT" if event_id else "POST"
    if options.dry_run:
        return dry_run_answer(method, url, event_data, warnings=options.warnings, extra=extra)
    result = await make_intervals_request(url=url, data=event_data, method=method)
    action = "updated" if event_id else "created"
    answer = _handle_event_response(result, action, athlete_id, options.start_date)
    if not answer.startswith("Successfully"):
        return answer
    answer += warnings_note(options.warnings)
    written = event_id or (result.get("id") if isinstance(result, dict) else None)
    if written is None:
        return answer + "\nRead-back: no event id was returned, so the write could not be verified; check get_events."
    _, _, text = await verify_write(
        make_intervals_request, f"/athlete/{seg(athlete_id)}/events/{seg(written)}", event_data, options.sent, f"event {written}"
    )
    return f"{answer}\n{text}"


_BULK_COMMON_KEYS = {"category", "name", "start_date"}
_BULK_WORKOUT_KEYS = _BULK_COMMON_KEYS | {
    "workout_type",
    "workout_doc",
    "description",
    "moving_time",
    "distance",
}
_BULK_NOTE_KEYS = _BULK_COMMON_KEYS | {"description", "color"}


def _build_bulk_event_entry(  # pylint: disable=too-many-branches,too-many-statements,too-many-locals
    entry: Any, warnings: list[str] | None = None, sent: list[dict[str, Any] | None] | None = None
) -> dict[str, Any]:
    """Validate one bulk entry and build the API event body using the shared builders.

    All problems of the entry are collected and reported together; validation warnings of its
    workout are appended to *warnings*, the workout sent (write_safety.sent_shape) to *sent*.

    Raises:
        ValueError: If the entry is invalid; the message lists every problem found.
    """
    if not isinstance(entry, dict):
        raise ValueError("entry must be an object")

    problems: list[str] = []
    category = str(entry.get("category") or "WORKOUT").upper()
    if category not in ("WORKOUT", "NOTE"):
        raise ValueError("'category' must be WORKOUT or NOTE")
    allowed = _BULK_NOTE_KEYS if category == "NOTE" else _BULK_WORKOUT_KEYS
    not_applicable = sorted(set(entry) - allowed)
    if not_applicable:
        problems.append(f"keys not supported for category {category}: {', '.join(not_applicable)}")

    name = entry.get("name")
    if not isinstance(name, str) or not name.strip():
        problems.append("'name' is required")
    validated_date = ""
    if not entry.get("start_date"):
        problems.append("'start_date' is required")
    else:
        try:
            validated_date = validate_date(str(entry["start_date"]))
        except ValueError as e:
            problems.append(str(e))

    description = entry.get("description")
    if category == "NOTE":
        if not isinstance(description, str) or not description.strip():
            problems.append("'description' is required for category NOTE")
        color = entry.get("color", "green")
        if not isinstance(color, str) or not color.strip():
            problems.append("'color' must be a colour name such as green")
        if problems:
            raise ValueError("; ".join(problems))
        if sent is not None:
            sent.append(None)
        return _prepare_note_data(str(name), str(description), validated_date, color)

    workout_type = entry.get("workout_type")
    if not isinstance(workout_type, str) or not workout_type.strip():
        problems.append("'workout_type' is required for category WORKOUT")
    if description is not None and not isinstance(description, str):
        problems.append("'description' must be a string")
    raw_doc = entry.get("workout_doc")
    text: str | None = None
    doc_dict: dict[str, Any] | None = None
    if raw_doc is not None and description:
        problems.append("provide either 'workout_doc' or 'description', not both")
    elif isinstance(raw_doc, dict) and is_blank_workout_doc(raw_doc):
        pass  # {} or {"steps": []}: not given
    elif raw_doc is not None:
        workout_doc, doc_error = coerce_workout_doc(raw_doc)
        if doc_error:
            problems.append(doc_error)
        else:
            workout = workout_text_for_write(workout_doc, workout_type if isinstance(workout_type, str) else None)
            if workout.problem:
                problems.append(workout.problem)
            text = workout.text
            doc_dict = _doc_as_dict(workout_doc)
            if warnings is not None:
                warnings.extend(workout.warnings)
    amount_error = _check_amounts(entry.get("moving_time"), entry.get("distance"))
    if amount_error:
        problems.append(amount_error)
    if problems:
        raise ValueError("; ".join(problems))

    body = _prepare_event_data(
        str(name),
        str(workout_type),
        validated_date + "T00:00:00",
        text,
        entry.get("moving_time"),
        entry.get("distance"),
        category="WORKOUT",
    )
    if description:
        # Native Intervals.icu workout text, sent as-is.
        body["description"] = description
    if sent is not None:
        sent.append(sent_shape(doc_dict, body.get("description")) if body.get("description") else None)
    return body


def _bulk_answer(payload: dict[str, Any]) -> str:
    """Compact JSON (no indentation): 100 entries stay far below the size limit of one result."""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


async def _bulk_read_back(
    athlete_id: str, created: list[dict[str, Any]], bodies: list[dict[str, Any]], sent: list[dict[str, Any] | None]
) -> tuple[dict[int, tuple[dict[str, Any] | None, list[str]]], str | None]:
    """(index -> (stored summary or None, parse warnings), error text) for the created rows, read
    with one GET over their dates."""
    rows = [row for row in created if row.get("id") is not None]
    if not rows:
        return {}, None
    days = sorted(str(bodies[row["index"]].get("start_date_local") or "")[:10] for row in rows)
    result = await make_intervals_request(
        url=f"/athlete/{seg(athlete_id)}/events", params={"oldest": days[0], "newest": days[-1]}
    )
    if isinstance(result, dict) and "error" in result:
        return {}, f"The events were created but could not be verified ({result.get('message')}); check them with get_events."
    stored = {str(e.get("id")): e for e in result if isinstance(e, dict)} if isinstance(result, list) else {}
    found: dict[int, tuple[dict[str, Any] | None, list[str]]] = {}
    for row in rows:
        index, event = row["index"], stored.get(str(row["id"]))
        if event is None:
            found[index] = (None, ["not found when reading the events back"])
        else:
            found[index] = (stored_summary(event, sent[index]), parse_warnings(bodies[index], event, sent[index]))
    missing = sum(1 for summary, _ in found.values() if summary is None)
    return found, (f"{missing} created event(s) were not found when reading back; check get_events." if missing else None)


def _created_row(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    index: int, item: dict[str, Any], body: dict[str, Any], notes: list[str],
    readback: tuple[dict[str, Any] | None, list[str]] | None, full: bool,
) -> dict[str, Any]:
    """One created entry: status, id, date, name and short warnings; full adds the stored summary."""
    row: dict[str, Any] = {
        "index": index, "status": "created" if item.get("id") is not None else "unknown", "id": item.get("id"),
        "date": str(item.get("start_date_local") or body.get("start_date_local") or "")[:10],
        "name": item.get("name", body.get("name")),
    }
    stored, parsed = readback if readback is not None else (None, [])
    warnings = notes + parsed
    if warnings:
        row["warnings"] = warnings if full else short_warnings(warnings)
    if full and stored is not None:
        row["stored"] = {k: v for k, v in stored.items() if k not in ("id", "name")}
    return row


@tool("admin")
async def add_events_bulk(  # pylint: disable=too-many-locals,too-many-branches,too-many-statements,too-many-return-statements
    events: Annotated[
        list[dict[str, Any]],
        Field(description="1-100 entries: name, start_date, category WORKOUT (workout_type required; workout_doc or description, moving_time, distance) or NOTE (description, color). Format: intervals://workout-syntax"),
    ],
    athlete_id: AthleteId = None,
    allow_duplicate: AllowDuplicate = False,
    dry_run: DryRun = False,
    detail_level: Annotated[
        Literal["compact", "full"],
        BeforeValidator(lower_choice),
        Field(description="compact = status, id, date, name, short warnings per entry; full adds what was stored"),
    ] = "compact",
) -> str:
    """Use only when the athlete asks to put many planned workouts and/or notes on the calendar at once (e.g. a training block). Writes to Intervals.icu.

    Every entry is validated first (workouts as in validate_workout); if ANY entry is invalid nothing is sent and all errors are returned. Entries duplicating an event of their day or repeating an earlier entry exactly are refused, the others created in one request (allow_duplicate). Existing events are never updated (use add_or_update_event). At most 100 entries; dry_run shows the request. Returns JSON: created (status, id, date, name, warnings from the read-back), refused, errors.
    """
    athlete_id_to_use, error_msg = resolve_athlete_id(athlete_id, config.athlete_id)
    if error_msg:
        return error_msg
    if not events:
        return "Error: No events provided."
    if len(events) > MAX_BULK_EVENTS:
        return f"Error: {len(events)} entries; at most {MAX_BULK_EVENTS} events can be created per call. Split the list."

    bodies: list[dict[str, Any]] = []
    sent: list[dict[str, Any] | None] = []
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    for index, entry in enumerate(events):
        entry_warnings: list[str] = []
        try:
            bodies.append(_build_bulk_event_entry(entry, entry_warnings, sent))
        except (ValueError, TypeError, KeyError, AttributeError) as e:
            errors.append({"index": index, "error": str(e)})
        if entry_warnings:
            warnings.append({"index": index, "warnings": entry_warnings})

    if errors:
        return _bulk_answer(
            {
                "message": "No events were sent because some entries are invalid.",
                "created_count": 0,
                "error_count": len(errors),
                "created": [],
                "errors": errors,
            }
        )

    refused: list[dict[str, Any]] = []
    to_send = list(range(len(bodies)))
    if not allow_duplicate:
        found, check_error = await check_duplicates(make_intervals_request, athlete_id_to_use, bodies)
        if check_error:
            return _bulk_answer(
                {"message": f"No events were sent: the duplicate check could not run: {check_error}. Nothing was "
                            "written; try again in a moment.", "created_count": 0, "created": [], "errors": []}
            )
        refused = [
            {"index": index, "status": "refused", "date": duplicate["date"], "name": bodies[index].get("name"),
             **{k: v for k, v in duplicate.items() if k in ("same", "existing_id", "existing_name", "duplicate_of_index")}}
            for index, duplicate in enumerate(found) if duplicate
        ]
        to_send = [index for index, duplicate in enumerate(found) if not duplicate]
    notes: dict[int, list[str]] = {w["index"]: list(w["warnings"]) for w in warnings}
    for index, earlier in second_sessions(bodies).items():
        notes.setdefault(index, []).append(f"same day, sport and name as entry {earlier}: created as a second session")
    refused_note = (
        f"{len(refused)} entr{'y was' if len(refused) == 1 else 'ies were'} refused: that day already has the same "
        "event, or the list repeats an entry exactly (see refused; nothing was written for them; allow_duplicate=true "
        "creates them anyway)."
    ) if refused else ""
    if not to_send:
        return _bulk_answer(
            {"message": "No events were sent: every entry duplicates an existing event or an earlier entry. " + refused_note,
             "created_count": 0, "created": [], "refused": refused, "errors": []}
        )

    url = f"/athlete/{seg(athlete_id_to_use)}/events/bulk"
    params = {"upsert": False, "upsertOnUid": False, "updatePlanApplied": False}
    payload_bodies = [bodies[index] for index in to_send]
    if dry_run:
        return dry_run_answer(
            "POST", url, payload_bodies, params=params,
            warnings=[f"entry {index}: {text}" for index in to_send for text in notes.get(index, [])],
            extra={"entries_sent": to_send, "refused": refused,
                   "duplicate_check": "skipped (allow_duplicate=true)" if allow_duplicate else "done (one request for the dates)"},
        )
    result = await make_intervals_request(url=url, method="POST", params=params, data=payload_bodies)
    if isinstance(result, dict) and "error" in result:
        return (
            f"Error creating events in bulk: {str(result.get('message', 'Unknown error')).rstrip('.')}. "
            "The events may have been partially or fully created; check get_events for the "
            "date range before retrying."
        )
    returned = [item if isinstance(item, dict) else {} for item in (result if isinstance(result, list) else [])]
    items = {index: returned[position] if position < len(returned) else {} for position, index in enumerate(to_send)}
    if len(returned) != len(payload_bodies):
        errors.append(
            {
                "index": None,
                "error": f"API returned {len(returned)} events for {len(payload_bodies)} sent; ids may be missing. "
                "Check get_events for the dates before retrying.",
            }
        )
    readback, verification = await _bulk_read_back(
        athlete_id_to_use, [{"index": index, "id": item.get("id")} for index, item in items.items()], bodies, sent
    )
    created = [
        _created_row(index, item, bodies[index], notes.get(index, []), readback.get(index), detail_level == "full")
        for index, item in items.items()
    ]
    created_count = sum(1 for row in created if row["id"] is not None)
    answer: dict[str, Any] = {
        "message": f"Created {created_count} of {len(events)} entries. {refused_note}".strip(),
        "created_count": created_count,
        "sent_count": len(payload_bodies),
        "refused_count": len(refused),
        "error_count": len(errors),
        "created": created,
        "refused": refused,
        "errors": errors,
    }
    if verification:
        answer["verification"] = verification
    return _bulk_answer(answer)


PLAN_CATEGORIES = ("PLAN", "TARGET", "RACE_A", "RACE_B", "RACE_C", "SEASON_START")


def _format_plan_event(event: dict[str, Any], today: date) -> str:
    """One line for a plan phase, weekly target or race: first (and last) day with weekday and relative day."""
    span = event_day_span(event)
    if span is None:
        days = str(event.get("start_date_local", "")) or "date unknown"
    else:
        days = dated(span[0], today) + (f" to {dated(span[1], today)}" if span[1] != span[0] else "")
    text = f"- {days} {event_type_label(event)}: {event.get('name', 'unnamed')} (event {event.get('id')})"
    targets = []
    if event.get("load_target") is not None:
        targets.append(f"load {event['load_target']}")
    if event.get("time_target") is not None:
        targets.append(f"time {hms(event['time_target'])}")
    if event.get("distance_target") is not None:
        targets.append(f"distance {event['distance_target'] / 1000:.1f} km")
    if event.get("for_week"):
        targets.append("weekly target")
    if targets:
        text += " | " + ", ".join(targets)
    if event.get("description"):
        text += f" | {str(event['description'])[:120]}"
    return text


def _plan_event_json(event: dict[str, Any]) -> dict[str, Any]:
    """The event JSON plus its first and last day (``end_date_local`` is the midnight after the last day)."""
    span = event_day_span(event)
    return {**_event_json(event), "first_day": span[0].isoformat() if span else None,
            "last_day": span[1].isoformat() if span else None}


@tool("read")
async def get_training_plan(  # pylint: disable=too-many-locals
    start_date: Annotated[str | None, Field(description="First day YYYY-MM-DD; default 30 days ago")] = None,
    end_date: Annotated[str | None, Field(description="Last day YYYY-MM-DD; default 180 days ahead")] = None,
    athlete_id: AthleteId = None,
    output_format: OutputFormat = "text",
) -> str:
    """Use for the season view: the assigned training plan, plan phases, weekly targets, races with priority and events that set the fitness model (read-only).

    Reads the training plan assigned to the athlete and the calendar entries of the annual plan: PLAN (phases/blocks), TARGET (weekly load, time or distance targets), RACE_A/B/C, SEASON_START, and set eFTP / set fitness and fatigue / fitness days. Default range: 30 days back to 180 days ahead. Single workouts: get_events.
    """
    athlete_id_to_use, error_msg = resolve_athlete_id(athlete_id, config.athlete_id)
    if error_msg:
        return error_msg
    today = athlete_today()
    start = start_date or get_default_start_date(30)
    end = end_date or get_default_future_end_date(180)
    try:
        validate_date(start)
        validate_date(end)
    except ValueError as exc:
        return f"Error: {exc}"

    plan = await make_intervals_request(url=f"/athlete/{seg(athlete_id_to_use)}/training-plan")
    plan_info = plan if isinstance(plan, dict) and "error" not in plan else {}
    plan_error = plan.get("message", "unknown error") if isinstance(plan, dict) and "error" in plan else None
    events = await make_intervals_request(
        url=f"/athlete/{seg(athlete_id_to_use)}/events",
        params={"oldest": start, "newest": end, "category": ",".join(PLAN_CATEGORIES)},
    )
    if isinstance(events, dict) and "error" in events:
        # Older API versions reject unknown category names: fall back to all events.
        events = await make_intervals_request(
            url=f"/athlete/{seg(athlete_id_to_use)}/events", params={"oldest": start, "newest": end}
        )
    plan_events = [
        e for e in (events if isinstance(events, list) else []) if isinstance(e, dict) and e.get("category") in PLAN_CATEGORIES
    ]
    model_events = await make_intervals_request(url=f"/athlete/{seg(athlete_id_to_use)}/fitness-model-events")
    model_list = [e for e in (model_events if isinstance(model_events, list) else []) if isinstance(e, dict)]

    phases = [e for e in plan_events if e.get("category") in ("PLAN", "SEASON_START")]
    targets = [e for e in plan_events if e.get("category") == "TARGET"]
    races = [e for e in plan_events if str(e.get("category", "")).startswith("RACE")]
    if output_format.strip().lower() == "json":
        return json.dumps(
            {"today": today_json(today), "start": start, "end": end, "training_plan": plan_info, "training_plan_error": plan_error,
             "phases": [_plan_event_json(e) for e in phases], "targets": [_plan_event_json(e) for e in targets],
             "races": [_plan_event_json(e) for e in races],
             "fitness_model_events": model_list},
            ensure_ascii=False,
        )
    lines = [f"Training plan for athlete {athlete_id_to_use}, {start} to {end}; {today_anchor(today)}:"]
    if plan_info.get("training_plan_id") or plan_info.get("training_plan"):
        lines.append(
            f"Assigned plan: {plan_info.get('training_plan_alias') or plan_info.get('training_plan') or plan_info.get('training_plan_id')}, "
            f"start {plan_info.get('training_plan_start_date')}, last applied {plan_info.get('training_plan_last_applied')}"
        )
    elif plan_error:
        lines.append(f"Assigned plan: unknown (the training plan could not be read: {plan_error})")
    else:
        lines.append("Assigned plan: none (no Intervals.icu training plan is applied to this athlete)")
    if not (phases or targets or races or model_list):
        lines.append("No plan phases, weekly targets, races or fitness-model events in this range.")
    lines.append(f"Phases / season markers ({len(phases)}):")
    lines.extend([_format_plan_event(e, today) for e in phases] or ["- none"])
    lines.append(f"Weekly targets ({len(targets)}):")
    lines.extend([_format_plan_event(e, today) for e in targets] or ["- none"])
    lines.append(f"Races ({len(races)}):")
    lines.extend([_format_plan_event(e, today) for e in races] or ["- none"])
    lines.append(f"Fitness model events ({len(model_list)}):")
    lines.extend(
        [
            f"- {dated(e.get('start_date_local'), today)} {e.get('category')}: {e.get('name') or ''} "
            f"{json.dumps({k: v for k, v in e.items() if k in ('ctl', 'atl', 'eftp', 'ctl_days', 'atl_days', 'type') and v is not None})}"
            for e in model_list
        ]
        or ["- none"]
    )
    return "\n".join(lines)
