from __future__ import annotations

import asyncio

import pytest

from miraasdk.mcp import JobState, JobToolNames, JobTools, bounded_lines
from miraasdk.mcp.contract import check_response
from miraasdk.mcp.testing import MemoryJobStore

JOB_TOOLS = {
    "start_deploy": {"properties": {"stack": {"type": "string"}}, "required": ["stack"]},
    "job_status": {"properties": {"job_id": {"type": "string"}}, "required": ["job_id"]},
    "job_wait": {
        "properties": {"job_id": {"type": "string"}, "max_seconds": {"type": "integer"}},
        "required": ["job_id"],
    },
    "job_log": {
        "properties": {"job_id": {"type": "string"}, "offset": {"type": "integer"}},
        "required": ["job_id"],
    },
    "job_cancel": {"properties": {"job_id": {"type": "string"}}, "required": ["job_id"]},
}


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0
        self.on_sleep = None

    def monotonic(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += seconds
        if self.on_sleep:
            self.on_sleep(self.t)


@pytest.fixture
def store() -> MemoryJobStore:
    return MemoryJobStore()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def tools(store, clock) -> JobTools:
    return JobTools(store, monotonic=clock.monotonic, sleep=clock.sleep)


def _ok(response):
    """Every response the job tools produce passes the contract check."""
    problems = check_response(response, JOB_TOOLS)
    assert not problems, problems
    return response


async def _start(tools, key="k1", request=None, caller="agent-a", **kw):
    return _ok(
        await tools.start(
            "deploy",
            request=request or {"stack": "web"},
            caller=caller,
            idempotency_key=key,
            **kw,
        )
    )


async def test_start_returns_job_id_status_log_ref_and_a_wait_hint(tools):
    out = await _start(tools)
    assert out["status"] == "queued"
    assert out["reused"] is False
    assert out["log_ref"] == {"tool": "job_log", "args": {"job_id": out["job_id"], "offset": 0}}
    assert out["next"] == [
        {
            "tool": "job_wait",
            "args": {"job_id": out["job_id"], "max_seconds": 45},
            "why": out["next"][0]["why"],
        }
    ]


async def test_a_repeated_key_returns_the_existing_job_without_launching_again(tools):
    launched = []

    async def launch(record):
        launched.append(record.job_id)

    first = await _start(tools, launch=launch)
    again = await _start(tools, launch=launch)
    assert again["job_id"] == first["job_id"]
    assert again["reused"] is True
    assert launched == [first["job_id"]]


async def test_concurrent_retries_with_one_key_create_one_job(tools, store):
    outs = await asyncio.gather(*(_start(tools) for _ in range(10)))
    assert len({o["job_id"] for o in outs}) == 1
    assert len(store.jobs) == 1


async def test_a_key_reused_for_a_different_request_is_a_conflict(tools, store):
    await _start(tools, request={"stack": "web"})
    out = await _start(tools, request={"stack": "db"})
    assert out["error"]["code"] == "idempotency_conflict"
    assert "new idempotency_key" in out["error"]["message"]
    assert len(store.jobs) == 1


async def test_keys_are_scoped_to_the_caller(tools, store):
    a = await _start(tools, caller="agent-a")
    b = await _start(tools, caller="agent-b")
    assert a["job_id"] != b["job_id"]


async def test_without_a_key_each_call_starts_a_job(tools, store):
    await _start(tools, key=None)
    await _start(tools, key=None)
    assert len(store.jobs) == 2


async def test_require_key_refuses_a_call_without_one(tools, store):
    out = await _start(tools, key=None, require_key=True)
    assert out["error"]["code"] == "idempotency_key_required"
    assert store.jobs == {}


@pytest.mark.parametrize("key", ["", "x" * 201])
async def test_bad_keys_are_refused(tools, key):
    out = await _start(tools, key=key)
    assert out["error"]["code"] == "invalid_idempotency_key"


async def test_a_launch_failure_marks_the_job_failed_and_says_done(tools, store):
    async def launch(record):
        raise RuntimeError("queue full")

    out = await _start(tools, launch=launch)
    assert out["status"] == "failed"
    assert "queue full" in out["failure"]
    assert out["done"] is True
    assert store.jobs[out["job_id"]].state is JobState.FAILED


async def test_status_has_a_bounded_tail_and_terminal_says_done(tools, store):
    out = await _start(tools)
    job_id = out["job_id"]
    store.start(job_id)
    store.append_log(job_id, "".join(f"line {i}\n" for i in range(100)) + "x" * 1000 + "\n")
    running = _ok(await tools.status(job_id, caller="agent-a"))
    assert running["status"] == "running"
    assert len(running["log_tail"]) == 20
    assert running["log_tail"][-1].startswith("x" * 400 + "…[+600 chars]")
    assert running["log_tail_truncated"] is True
    assert running["next"][0]["tool"] == "job_wait"

    store.finish(job_id, JobState.SUCCEEDED, exit_code=0, result={"url": "https://x"})
    done = _ok(await tools.status(job_id, caller="agent-a"))
    assert done["done"] is True
    assert done["exit_code"] == 0
    assert done["result"] == {"url": "https://x"}
    assert "next" not in done


async def test_another_caller_sees_no_such_job(tools):
    out = await _start(tools, caller="agent-a")
    for call in (
        tools.status(out["job_id"], caller="agent-b"),
        tools.wait(out["job_id"], 10, caller="agent-b"),
        tools.log(out["job_id"], caller="agent-b"),
        tools.cancel(out["job_id"], caller="agent-b"),
    ):
        resp = _ok(await call)
        assert resp["error"]["code"] == "job_not_found"


async def test_wait_returns_when_the_job_settles(tools, store, clock):
    out = await _start(tools)
    job_id = out["job_id"]
    store.start(job_id)
    clock.on_sleep = lambda t: t >= 3 and store.finish(job_id, JobState.SUCCEEDED, exit_code=0)
    resp = _ok(await tools.wait(job_id, 30, caller="agent-a"))
    assert resp["settled"] is True
    assert resp["done"] is True
    assert resp["waited_seconds"] < 30


async def test_wait_is_capped_and_says_so(tools, store, clock):
    out = await _start(tools)
    resp = _ok(await tools.wait(out["job_id"], 600, caller="agent-a"))
    assert resp["settled"] is False
    assert resp["max_seconds_capped_to"] == 45
    assert resp["waited_seconds"] == 45
    assert resp["next"][0]["tool"] == "job_wait"


async def test_wait_uses_a_notifying_store_instead_of_polling(store, clock):
    calls = []

    class Notifying(MemoryJobStore):
        async def wait_for_change(self, job_id, timeout):
            calls.append(timeout)
            self.finish(job_id, JobState.SUCCEEDED)

    notifying = Notifying()
    tools = JobTools(notifying, monotonic=clock.monotonic, sleep=clock.sleep)
    out = await _start(tools)
    resp = _ok(await tools.wait(out["job_id"], 20, caller="agent-a"))
    assert resp["done"] is True
    assert calls == [20]


async def test_log_pages_by_offset(tools, store):
    out = await _start(tools)
    job_id = out["job_id"]
    store.append_log(job_id, "abcdefghij")
    first = _ok(await tools.log(job_id, caller="agent-a", limit=4))
    assert first["text"] == "abcd" and first["eof"] is False
    assert first["next"][0]["args"] == {"job_id": job_id, "offset": 4}
    rest = _ok(await tools.log(job_id, 4, caller="agent-a", limit=100))
    assert rest["text"] == "efghij" and rest["eof"] is True
    assert rest["next"][0]["tool"] == "job_wait"  # still queued: more may come
    store.finish(job_id, JobState.FAILED, exit_code=1)
    final = _ok(await tools.log(job_id, 10, caller="agent-a"))
    assert final["done"] is True


async def test_cancel_a_queued_job_cancels_it(tools, store):
    out = await _start(tools)
    resp = _ok(await tools.cancel(out["job_id"], caller="agent-a"))
    assert resp["status"] == "cancelled"
    assert resp["done"] is True


async def test_cancel_a_running_job_requests_it_and_hints_wait(tools, store):
    out = await _start(tools)
    store.start(out["job_id"])
    resp = _ok(await tools.cancel(out["job_id"], caller="agent-a"))
    assert resp["status"] == "running"
    assert resp["cancel_requested"] is True
    assert resp["next"][0]["tool"] == "job_wait"


async def test_cancel_a_finished_job_changes_nothing(tools, store):
    out = await _start(tools)
    store.finish(out["job_id"], JobState.SUCCEEDED)
    resp = _ok(await tools.cancel(out["job_id"], caller="agent-a"))
    assert resp["status"] == "succeeded"
    assert resp["cancel"] == "already finished"


def test_custom_tool_names_flow_into_hints():
    names = JobToolNames(status="deploy_status", wait="deploy_wait", log="deploy_log", cancel="deploy_cancel")
    tools = JobTools(MemoryJobStore(), names=names)
    assert tools.log_ref("j")["tool"] == "deploy_log"
    assert tools._wait_hint("j", "w").tool == "deploy_wait"


@pytest.mark.parametrize("seconds", [0, 50.1, 120])
def test_max_wait_must_stay_below_the_path_timeouts(seconds):
    with pytest.raises(ValueError):
        JobTools(MemoryJobStore(), max_wait_seconds=seconds)


def test_bounded_lines():
    lines, cut = bounded_lines(["a", "b", "c"], 2)
    assert (lines, cut) == (["b", "c"], True)
    assert bounded_lines(["a"], 5) == (["a"], False)
