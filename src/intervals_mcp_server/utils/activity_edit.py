"""
Checks and read-back for the tags, gear and custom fields that update_activity writes.

Pure functions: the tool reads the activity, the gear list and the custom field definitions and
passes them in. A refused value raises ValueError with the text the tool returns.

- ``edit_tags``: the complete tag list to send (Intervals.icu replaces the list as a whole), so
  "add" and "remove" never drop a tag the athlete already has.
- ``check_gear``: the gear id must be in the athlete's gear list.
- ``check_custom_fields``: every code must be one of the athlete's custom activity fields, and
  the value must fit its type (number, select option, text); null clears the value.
- ``not_stored``: what the activity holds after the write compared with what was sent.
"""

import json
import math
from typing import Any

from intervals_mcp_server.utils.custom_fields import (
    CustomFieldDefs,
    field_source,
    format_field_value,
    is_device_file_field,
    is_missing,
)

TAGS_MODES = ("add", "remove", "replace")
# Names listed in an error message; a longer list is cut with the number of the rest.
MAX_LISTED = 40
# Removes the gear of an activity. Intervals.icu answers 200 to null and keeps the gear.
NO_GEAR = {"id": "none"}


def _listed(names: list[str]) -> str:
    shown = ", ".join(names[:MAX_LISTED])
    return f"{shown} ... ({len(names) - MAX_LISTED} more)" if len(names) > MAX_LISTED else shown


def stored_tags(activity: dict[str, Any]) -> list[str]:
    """The tags of an activity payload (null and a missing key mean none)."""
    tags = activity.get("tags")
    return [str(tag) for tag in tags] if isinstance(tags, list) else []


def edit_tags(current: list[str], tags: list[str], mode: str) -> list[str]:
    """The complete tag list after adding, removing or replacing *tags* (order kept, no duplicates)."""
    if mode not in TAGS_MODES:
        raise ValueError(f"tags_mode must be one of {', '.join(TAGS_MODES)}.")
    wanted: list[str] = []
    for tag in tags:
        text = str(tag).strip()
        if not text:
            raise ValueError("a tag must not be blank.")
        if text not in wanted:
            wanted.append(text)
    if mode == "replace":
        return wanted
    if mode == "add":
        return current + [tag for tag in wanted if tag not in current]
    missing = [tag for tag in wanted if tag not in current]
    if missing:
        raise ValueError(
            f"the activity has no tag {', '.join(map(repr, missing))}. Its tags (case-sensitive): {_listed(current) or 'none'}."
        )
    return [tag for tag in current if tag not in wanted]


def stored_gear_id(activity: dict[str, Any]) -> str | None:
    """The gear id of an activity payload (``gear: {"id": ...}`` or ``gear_id``)."""
    gear = activity.get("gear")
    gear_id = gear.get("id") if isinstance(gear, dict) else None
    gear_id = gear_id or activity.get("gear_id")
    return str(gear_id) if gear_id else None


def check_gear(gear_id: str, items: list[dict[str, Any]]) -> dict[str, Any]:
    """The gear item with this id; retired items are not listed as a choice but accepted.

    A component (chain, wheel) is refused: Intervals.icu counts it through its bike and answers
    "Gear is component".
    """
    choices = [
        f"{item.get('id')} ({item.get('name') or '?'})" for item in items if not item.get("retired") and not item.get("component")
    ]
    for item in items:
        if str(item.get("id")) == gear_id:
            if item.get("component"):
                raise ValueError(
                    f"gear_id {gear_id!r} ({item.get('name') or '?'}) is a component; pass the bike or other gear it belongs to: "
                    f"{_listed(choices) or 'none'}."
                )
            return item
    raise ValueError(f"unknown gear_id {gear_id!r}. Gear of the athlete: {_listed(choices) or 'none'}.")


def _checked_value(code: str, value: Any, definition: dict[str, Any]) -> Any:
    """*value* as it is stored for the field, or ValueError when it does not fit the field's type."""
    if isinstance(value, (dict, list)):
        raise ValueError(f"custom field {code}: pass one value, not a list or an object.")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"custom field {code}: the number must be finite; null clears the value.")
    kind = definition.get("value_type")
    if kind == "numeric":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"custom field {code} is numeric: pass a number, not {json.dumps(value, ensure_ascii=False)}.")
        return value
    options = [option for option in definition.get("options") or [] if isinstance(option, dict)]
    if kind == "select" and options:
        for option in options:
            stored = option.get("value")
            if type(stored) is type(value) and stored == value:
                return stored
        for option in options:  # the option's text or its value written as text ("2", "Easy")
            if str(value).strip().casefold() in (str(option.get("value")).casefold(), str(option.get("text")).casefold()):
                return option.get("value")
        choices = [f"{option.get('value')} ({option.get('text')})" for option in options]
        raise ValueError(f"custom field {code} is a select field: use one of {_listed(choices)}.")
    return value


def check_custom_fields(values: dict[str, Any], defs: CustomFieldDefs) -> tuple[dict[str, Any], list[str]]:
    """The checked values by field code and the warnings; null clears a value."""
    checked: dict[str, Any] = {}
    warnings: list[str] = []
    for code, value in values.items():
        definition = defs.get(code)
        if definition is None:
            choices = [f"{known} ({item['name']})" for known, item in defs.items()]
            raise ValueError(
                f"unknown custom activity field {code!r}. Codes are case-sensitive; defined: {_listed(choices) or 'none'}."
            )
        checked[code] = None if value is None else _checked_value(code, value, definition)
        if is_device_file_field(definition):
            warnings.append(
                f"{code} is filled by Intervals.icu ({field_source(definition)}): analysing the activity again may overwrite the value."
            )
    return checked, warnings


def _same(sent: Any, stored: Any) -> bool:
    if sent is None:
        return is_missing(stored)
    if isinstance(sent, (int, float)) and isinstance(stored, (int, float)) and not isinstance(sent, bool):
        return math.isclose(sent, stored, rel_tol=1e-5, abs_tol=1e-9)  # stored as a 32-bit float
    return bool(sent == stored) or (not is_missing(stored) and str(sent) == str(stored))


def not_stored(payload: dict[str, Any], activity: dict[str, Any], codes: set[str]) -> list[str]:
    """The tags, gear and custom fields of *payload* the activity does not hold as sent."""
    wrong: list[str] = []
    if "tags" in payload and set(stored_tags(activity)) != set(payload["tags"]):
        wrong.append("tags")
    if "gear" in payload and stored_gear_id(activity) != (None if payload["gear"] == NO_GEAR else payload["gear"].get("id")):
        wrong.append("gear")
    return wrong + [code for code in payload if code in codes and not _same(payload[code], activity.get(code))]


def stored_text(key: str, activity: dict[str, Any], defs: CustomFieldDefs) -> str:
    """'key=value' of a written field with the value the activity holds now."""
    if key == "gear":
        name = activity.get("_resolved_gear_name")
        gear_id = stored_gear_id(activity)
        return f"gear={gear_id or 'none'}" + (f" ({name})" if gear_id and name else "")
    if key == "tags":
        return f"tags={stored_tags(activity)!r}"
    if key in defs:
        return f"{key}={format_field_value(defs[key], activity.get(key))}"
    return f"{key}={activity.get(key)!r}"
