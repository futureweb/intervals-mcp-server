"""update_activity: tags, gear and custom field values (#50, #54), and the refusal of unknown
parameters by every tool that changes data.

A small in-memory activity stands in for Intervals.icu; nothing reaches the network.
"""

import asyncio
import json
import os
import pathlib
import sys
from collections.abc import Iterator
from typing import Any

import pytest
from mcp.server.fastmcp.exceptions import ToolError

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
os.environ.setdefault("API_KEY", "test")
os.environ.setdefault("ATHLETE_ID", "i1")

# pylint: disable=wrong-import-position,missing-function-docstring,protected-access
from intervals_mcp_server import mcp_instance  # noqa: E402
from intervals_mcp_server.tools import custom_items as custom_items_module  # noqa: E402
from intervals_mcp_server.tools import gear as gear_module  # noqa: E402
from intervals_mcp_server.tools.activities import update_activity  # noqa: E402
from intervals_mcp_server.utils.activity_edit import check_custom_fields, edit_tags, not_stored  # noqa: E402

GEAR = [{"id": "b1", "name": "Road bike"}, {"id": "g2", "name": "Trail shoes"}, {"id": "g3", "name": "Old shoes", "retired": "2025-01-01"},
        {"id": "77", "name": "Chain 12s", "type": "Chain", "component": True}]
ITEMS = [
    {"id": 1, "name": "Squat volume", "type": "ACTIVITY_FIELD", "content": {"code": "SquatVolume", "type": "numeric", "units": "kg"}},
    {"id": 2, "name": "Surface", "type": "ACTIVITY_FIELD", "content": {
        "code": "Surface", "type": "select", "options": [{"value": 1, "text": "Road"}, {"value": 2, "text": "Trail"}]}},
    {"id": 3, "name": "Partner", "type": "ACTIVITY_FIELD", "content": {"code": "Partner", "type": "text"}},
    {"id": 4, "name": "Device load", "type": "ACTIVITY_FIELD", "content": {
        "code": "DeviceLoad", "type": "numeric", "fit_session_field": "training_load_peak"}},
    {"id": 5, "name": "Sleep quality", "type": "INPUT_FIELD", "content": {"code": "SleepQuality", "type": "numeric"}},
]


class FakeIntervals:
    """One activity, the gear list and the custom items of athlete i7."""

    def __init__(self) -> None:
        self.activity: dict[str, Any] = {
            "id": "i55", "icu_athlete_id": "i7", "name": "Morning run", "tags": ["AM"], "gear": {"id": "b1"}, "SquatVolume": 100.0,
        }
        self.gear = list(GEAR)
        self.items = list(ITEMS)
        self.ignored: set[str] = set()
        self.calls: list[tuple[str, str, Any]] = []

    async def request(self, url: str = "", method: str = "GET", data: Any = None, **_kwargs: Any) -> Any:
        self.calls.append((method, url, data))
        if url == "/athlete/i7/gear":
            return self.gear
        if url == "/athlete/i7/custom-item":
            return self.items
        assert url == "/activity/i55", url
        if method == "PUT":
            # Seen on the live API (2026-12-30): gear null is answered with 200 and keeps the gear, the id "none" removes it.
            kept = self.ignored | ({"gear"} if data.get("gear", {}) is None else set())
            self.activity.update({key: value for key, value in data.items() if key not in kept})
            if self.activity.get("gear") == {"id": "none"}:
                self.activity["gear"] = None
            return {"id": "i55", "name": self.activity["name"]}  # the answer of the write carries few fields
        return dict(self.activity)

    @property
    def writes(self) -> list[Any]:
        return [data for method, _, data in self.calls if method != "GET"]


@pytest.fixture(name="fake")
def _fake(monkeypatch) -> Iterator[FakeIntervals]:
    fake = FakeIntervals()
    for module in ("tools.activities", "tools.gear", "api.client"):
        monkeypatch.setattr(f"intervals_mcp_server.{module}.make_intervals_request", fake.request)
    custom_items_module._CUSTOM_ITEMS_CACHE.clear()
    gear_module._GEAR_RAW_CACHE.clear()
    yield fake
    custom_items_module._CUSTOM_ITEMS_CACHE.clear()
    gear_module._GEAR_RAW_CACHE.clear()


def _update(**kwargs: Any) -> str:
    return asyncio.run(update_activity(activity_id="i55", **kwargs))


# ------------------------------------------------------------------ tags
@pytest.mark.parametrize("tags,mode,expected", [
    (["EF", "SL"], "add", ["AM", "EF", "SL"]),
    ([" EF ", "EF", "AM"], "add", ["AM", "EF"]),
    (["AM"], "remove", []),
    (["VMA"], "replace", ["VMA"]),
    ([], "replace", []),
])
def test_tags_send_the_complete_list(fake, tags, mode, expected):
    result = _update(tags=tags, tags_mode=mode)
    assert fake.writes == [{"tags": expected}]
    assert result.startswith("Successfully updated activity i55.") and f"Updated: tags={expected!r}" in result


def test_tags_refusals_and_no_change(fake):
    assert "no tag 'am'" in _update(tags=["am"], tags_mode="remove") and "case-sensitive): AM." in _update(tags=["x"], tags_mode="remove")
    assert "must not be blank" in _update(tags=["  "])
    assert _update(tags=["AM"]) == "Nothing to change on activity i55: tags unchanged: ['AM']."
    assert "at least one of" in _update(tags=[])  # a placeholder [] is not "no tags"
    assert not fake.writes
    assert "Note: tags unchanged" in _update(tags=["AM"], rpe=4) and fake.writes == [{"icu_rpe": 4}]


def test_missing_tags_count_as_none():
    assert edit_tags([], ["a"], "add") == ["a"]
    with pytest.raises(ValueError, match="tags_mode"):
        edit_tags([], ["a"], "merge")


# ------------------------------------------------------------------ gear
def test_gear_is_checked_and_named(fake):
    result = _update(gear_id=" g2 ")
    assert fake.writes == [{"gear": {"id": "g2"}}] and "Updated: gear=g2 (Trail shoes)" in result
    refused = _update(gear_id="g9")
    assert "unknown gear_id 'g9'" in refused and "b1 (Road bike), g2 (Trail shoes)" in refused and "Old shoes" not in refused
    assert len(fake.writes) == 1
    assert "not both" in _update(gear_id="g2", clear_gear=True)


def test_new_gear_is_found_and_gear_can_be_cleared(fake):
    asyncio.run(gear_module.fetch_gear("i7"))
    fake.gear = GEAR + [{"id": "g4", "name": "New shoes"}]
    assert "gear=g4 (New shoes)" in _update(gear_id="g4")
    cleared = _update(clear_gear=True)
    assert cleared.startswith("Successfully") and "Updated: gear=none" in cleared and fake.writes[-1] == {"gear": {"id": "none"}}
    assert _update(clear_gear=True).startswith("Successfully")  # nothing set any more: still fine


def test_a_component_is_not_the_gear_of_an_activity(fake):
    refused = _update(gear_id="77")
    assert "'77' (Chain 12s) is a component" in refused and "b1 (Road bike), g2 (Trail shoes)." in refused
    assert "Chain" not in _update(gear_id="g9") and not fake.writes


# ------------------------------------------------------------------ custom fields
def test_custom_fields_are_written_by_code(fake):
    result = _update(custom_fields={"SquatVolume": 2220, "Surface": "trail", "Partner": "Kim"}, rpe=6)
    assert fake.writes == [{"icu_rpe": 6, "SquatVolume": 2220, "Surface": 2, "Partner": "Kim"}]
    assert "SquatVolume=2220 kg, Surface=2 (Trail), Partner=Kim" in result
    assert "Updated: SquatVolume=no value" in _update(custom_fields={"SquatVolume": None}) and fake.writes[-1] == {"SquatVolume": None}


@pytest.mark.parametrize("values,problem", [
    ({"squatvolume": 1}, "unknown custom activity field 'squatvolume'"),
    ({"SleepQuality": 3}, "unknown custom activity field"),  # a wellness field
    ({"icu_training_load": 500}, "unknown custom activity field"),  # never a way to write other fields
    ({"SquatVolume": "2220"}, "is numeric"),
    ({"SquatVolume": True}, "is numeric"),
    ({"SquatVolume": float("nan")}, "must be finite"),
    ({"Partner": ["Kim"]}, "one value"),
    ({"Surface": 3}, "use one of 1 (Road), 2 (Trail)"),
])
def test_custom_field_values_are_checked(fake, values, problem):
    result = _update(custom_fields={**values}, name="New name")
    assert result.startswith("Error: nothing was written") and problem in result and not fake.writes


def test_new_custom_field_is_found_and_file_fields_are_marked(fake):
    asyncio.run(custom_items_module.get_custom_item_index("i7"))
    fake.items = ITEMS + [{"id": 9, "name": "New", "type": "ACTIVITY_FIELD", "content": {"code": "NewField", "type": "numeric"}}]
    assert "NewField=1" in _update(custom_fields={"NewField": 1})
    assert "may overwrite the value" in _update(custom_fields={"DeviceLoad": 80})


# ------------------------------------------------------------------ dry run and read-back
def test_dry_run_shows_request_and_current_values(fake):
    payload = json.loads(_update(tags=["EF"], gear_id="g2", custom_fields={"SquatVolume": 5}, dry_run=True))
    assert payload["request"] == {"method": "PUT", "path": "/activity/i55",
                                  "body": {"tags": ["AM", "EF"], "gear": {"id": "g2"}, "SquatVolume": 5}}
    assert payload["current"] == {"tags": ["AM"], "gear": "b1", "SquatVolume": 100.0}
    assert not fake.writes


def test_values_that_were_not_stored_are_named(fake):
    fake.ignored = {"gear", "SquatVolume"}
    result = _update(tags=["EF"], gear_id="g2", custom_fields={"SquatVolume": None})
    assert result.startswith("WARNING: activity i55 was updated, but Intervals.icu did not store this as sent: gear, SquatVolume.")
    assert "gear=b1 (Road bike)" in result and "tags=['AM', 'EF']" in result


def test_stored_numbers_are_compared_as_32_bit_floats():
    assert not not_stored({"SquatVolume": 13.4}, {"SquatVolume": 13.399999618530273}, {"SquatVolume"})
    assert not_stored({"SquatVolume": 13.4}, {"SquatVolume": 13.5}, {"SquatVolume"}) == ["SquatVolume"]
    assert check_custom_fields({}, {}) == ({}, [])


def test_an_unreadable_activity_is_not_written(monkeypatch):
    calls = []

    async def failing(method="GET", **_kwargs):
        calls.append(method)
        return {"error": True, "message": "404 Not Found"}

    monkeypatch.setattr("intervals_mcp_server.tools.activities.make_intervals_request", failing)
    assert _update(tags=["EF"]) == "Error: nothing was written, the activity could not be read: 404 Not Found"
    assert calls == ["GET"]


def test_plain_updates_still_need_one_request(fake):
    _update(rpe=5)
    assert [method for method, url, _ in fake.calls if url.startswith("/activity")] == ["PUT"]


# ------------------------------------------------------------------ unknown parameters
def _server(*names: str) -> mcp_instance.IntervalsFastMCP:
    server = mcp_instance.IntervalsFastMCP("unknown-parameters")
    for name in names:
        spec = mcp_instance._TOOL_SPECS[name]
        server.add_tool(spec.func, **spec.options)
    return server


def test_write_tool_refuses_unknown_parameters(fake):
    server = _server("update_activity")
    with pytest.raises(ToolError, match=r"Nothing was changed: update_activity has no parameter 'tag'\. Did you mean tags\?"):
        asyncio.run(server.call_tool("update_activity", {"activity_id": "i55", "rpe": 3, "tag": ["EF"]}))
    assert not fake.calls
    result = asyncio.run(server.call_tool("update_activity", {"activity_id": "i55", "tags": ["EF"], "gear_id": "", "comment": None}))
    assert "tags=['AM', 'EF']" in result[0].text


@pytest.mark.parametrize("tool,argument", [
    ("delete_event", "event_id"), ("delete_custom_item", "item_id"), ("delete_library_workout", "workout_id"),
])
def test_delete_tools_without_dry_run_never_delete_with_it(monkeypatch, tool, argument):
    async def no_request(*_args, **_kwargs):
        raise AssertionError("API must not be called")

    for module in ("events", "custom_items", "workout_library"):
        monkeypatch.setattr(f"intervals_mcp_server.tools.{module}.make_intervals_request", no_request)
    with pytest.raises(ToolError, match="has no parameter 'dry_run'"):
        asyncio.run(_server(tool).call_tool(tool, {argument: "5", "dry_run": True}))


def test_read_tools_still_ignore_unknown_parameters():
    result = asyncio.run(_server("get_guide").call_tool("get_guide", {"topic": "workout-syntax", "verbose": True}))
    assert result[0].text
