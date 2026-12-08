from __future__ import annotations

import json

import pytest

from miraasdk.mcp import Hint, error, hint, respond, to_text


def test_respond_with_next_carries_structured_hints():
    out = respond({"job_id": "j1"}, next=[hint("job_wait", "Blocks until done.", job_id="j1")])
    assert out == {
        "job_id": "j1",
        "next": [{"tool": "job_wait", "args": {"job_id": "j1"}, "why": "Blocks until done."}],
    }


def test_respond_done():
    assert respond({"n": 1}, done=True) == {"n": 1, "done": True}


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"done": True, "next": [hint("a", "b")]}],
    ids=["neither", "both"],
)
def test_a_response_is_exactly_one_of_next_or_done(kwargs):
    with pytest.raises(ValueError):
        respond({}, **kwargs)


@pytest.mark.parametrize("key", ["next", "done", "error"])
def test_payload_cannot_overwrite_envelope_keys(key):
    with pytest.raises(ValueError, match="envelope keys"):
        respond({key: "x"}, done=True)


def test_error_carries_recovery_hints_and_never_done():
    out = error("Key reused.", code="idempotency_conflict", next=[hint("list_jobs", "Find it.")])
    assert out["error"] == {"message": "Key reused.", "code": "idempotency_conflict"}
    assert out["next"][0]["tool"] == "list_jobs"
    assert "done" not in out


def test_error_without_hints_still_has_a_next_list():
    assert error("Nope.")["next"] == []


def test_hint_tool_and_why_are_positional_only_so_tools_may_have_such_params():
    h = hint("search", "Narrow it.", tool="grep", why="because")
    assert h.args == {"tool": "grep", "why": "because"}


@pytest.mark.parametrize(
    ("tool", "why", "args"),
    [("", "x", {}), ("t", " ", {}), ("t", "x", {"when": object()})],
    ids=["no-tool", "no-why", "unserialisable-args"],
)
def test_hint_rejects_malformed(tool, why, args):
    with pytest.raises(ValueError):
        Hint(tool=tool, why=why, args=args)


def test_to_text_is_compact_json():
    env = respond({"a": "ä"}, done=True)
    assert json.loads(to_text(env)) == env
    assert " " not in to_text(env)
