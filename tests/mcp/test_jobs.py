from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from miraasdk.mcp import JobState, JobToolNames, JobTools, LogChunk, bounded_lines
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
    assert out["failure"] == "The job could not be started; the server logged why."
    assert out["done"] is True
    assert store.jobs[out["job_id"]].state is JobState.FAILED


async def test_a_launch_exception_is_logged_not_returned(tools, caplog):
    async def launch(record):
        raise RuntimeError("connect to postgres://admin:hunter2@db failed")

    out = await _start(tools, launch=launch)
    assert "hunter2" not in str(out)
    assert "hunter2" in caplog.text


async def test_a_retry_launches_a_job_whose_launch_was_cancelled(tools, store):
    launched = []
    block = asyncio.Event()

    async def slow_launch(record):
        await block.wait()

    first = asyncio.ensure_future(_start(tools, launch=slow_launch))
    await asyncio.sleep(0)
    first.cancel()  # the client went away mid-launch
    with pytest.raises(asyncio.CancelledError):
        await first
    (job,) = store.jobs.values()
    assert job.state is JobState.QUEUED and job.launched_at is None

    async def launch(record):
        launched.append(record.job_id)

    retry = await _start(tools, launch=launch)
    assert retry["reused"] is True
    assert launched == [job.job_id]
    assert store.jobs[job.job_id].launched_at is not None


async def test_a_retry_launches_a_job_created_before_a_crash(tools, store):
    await _start(tools)  # created, but the server died before any launch
    launched = []

    async def launch(record):
        launched.append(record.job_id)

    await _start(tools, launch=launch)
    await _start(tools, launch=launch)
    assert len(launched) == 1  # launched once, then recorded


async def test_a_running_job_is_not_relaunched_on_retry(tools, store):
    out = await _start(tools)
    store.start(out["job_id"])
    launched = []

    async def launch(record):
        launched.append(record.job_id)

    await _start(tools, launch=launch)
    assert launched == []


async def test_a_non_json_request_is_a_clear_error(tools):
    import uuid

    with pytest.raises(ValueError, match="plain JSON"):
        await tools.start("deploy", request={"id": uuid.uuid4()}, caller=None, idempotency_key="k")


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
    assert "Still running" in running["next"][0]["why"]
    assert running["next"][0]["tool"] == "job_wait"

    store.finish(job_id, JobState.SUCCEEDED, exit_code=0, result={"url": "https://x"})
    done = _ok(await tools.status(job_id, caller="agent-a"))
    assert done["done"] is True
    assert done["exit_code"] == 0
    assert done["result"] == {"url": "https://x"}
    assert "next" not in done


async def test_dropped_lines_alone_mark_the_tail_truncated(tools, store):
    out = await _start(tools)
    store.append_log(out["job_id"], "".join(f"line {i}\n" for i in range(100)))
    resp = _ok(await tools.status(out["job_id"], caller="agent-a"))
    assert resp["log_tail"] == [f"line {i}" for i in range(80, 100)]
    assert resp["log_tail_truncated"] is True


async def test_an_exactly_full_tail_is_not_truncated(tools, store):
    out = await _start(tools)
    store.append_log(out["job_id"], "".join(f"line {i}\n" for i in range(20)))
    resp = _ok(await tools.status(out["job_id"], caller="agent-a"))
    assert len(resp["log_tail"]) == 20
    assert resp["log_tail_truncated"] is False


async def test_a_queued_job_says_queued_not_running(tools):
    out = await _start(tools)
    resp = _ok(await tools.status(out["job_id"], caller="agent-a"))
    assert "Still queued" in resp["next"][0]["why"]


async def test_a_store_may_persist_no_caller_as_empty_string(clock):
    class EmptyCaller(MemoryJobStore):
        async def get(self, job_id):
            record = await super().get(job_id)
            return record and replace(record, caller="")

    tools = JobTools(EmptyCaller(), monotonic=clock.monotonic, sleep=clock.sleep)
    out = await _start(tools, caller=None)
    assert _ok(await tools.status(out["job_id"], caller=None))["status"] == "queued"


async def test_naive_timestamps_from_a_store_are_read_as_utc(clock):
    class Naive(MemoryJobStore):
        async def get(self, job_id):
            record = await super().get(job_id)
            return record and replace(record, created_at=record.created_at.replace(tzinfo=None))

    tools = JobTools(Naive(), monotonic=clock.monotonic, sleep=clock.sleep)
    out = await _start(tools)
    resp = _ok(await tools.status(out["job_id"], caller="agent-a"))
    assert resp["created_at"].endswith("+00:00")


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
    assert calls == [2.0]  # sliced, not one 20 s block


async def test_a_lost_wakeup_costs_one_slice_not_the_whole_wait(clock):
    class MissesTheNotify(MemoryJobStore):
        async def wait_for_change(self, job_id, timeout):
            clock.t += timeout  # the NOTIFY came before it subscribed: no wakeup

    store = MissesTheNotify()
    tools = JobTools(store, monotonic=clock.monotonic, sleep=clock.sleep)
    out = await _start(tools)
    store.start(out["job_id"])
    store.finish(out["job_id"], JobState.SUCCEEDED)  # finishes; nobody is woken
    resp = _ok(await tools.wait(out["job_id"], 45, caller="agent-a"))
    assert resp["done"] is True
    assert resp["waited_seconds"] == 0  # seen by the first get, no block at all


async def test_a_job_finishing_mid_wait_is_seen_within_one_slice(clock):
    class MissesTheNotify(MemoryJobStore):
        async def wait_for_change(self, job_id, timeout):
            clock.t += timeout
            if clock.t >= 1:  # finished at ~1 s; the NOTIFY was lost
                self.finish(job_id, JobState.SUCCEEDED)

    store = MissesTheNotify()
    tools = JobTools(store, monotonic=clock.monotonic, sleep=clock.sleep)
    out = await _start(tools)
    store.start(out["job_id"])
    resp = _ok(await tools.wait(out["job_id"], 45, caller="agent-a"))
    assert resp["done"] is True
    assert resp["waited_seconds"] == 2.0  # one slice, not 45 s


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1, 10**400, "soon"])
async def test_wait_refuses_non_finite_or_negative_budgets(tools, bad):
    out = await _start(tools)
    resp = _ok(await tools.wait(out["job_id"], bad, caller="agent-a"))
    assert resp["error"]["code"] == "invalid_argument"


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


async def test_cancel_of_a_job_that_finishes_during_the_call_says_finished(tools, store):
    out = await _start(tools)
    store.start(out["job_id"])
    real = store.request_cancel

    async def finishes_first(job_id):
        store.finish(job_id, JobState.SUCCEEDED)
        return await real(job_id)

    store.request_cancel = finishes_first
    resp = _ok(await tools.cancel(out["job_id"], caller="agent-a"))
    assert resp["status"] == "succeeded"
    assert resp["cancel"] == "already finished"
    assert resp["done"] is True


async def test_a_store_page_that_does_not_advance_is_an_error_not_a_loop(tools, store):
    out = await _start(tools)

    async def stuck(job_id, offset, limit):
        return LogChunk(text="", next_offset=offset, eof=False)

    store.read_log = stuck
    with pytest.raises(RuntimeError, match="does not advance"):
        await tools.log(out["job_id"], 7, caller="agent-a")


async def test_cancel_a_finished_job_changes_nothing(tools, store):
    out = await _start(tools)
    store.finish(out["job_id"], JobState.SUCCEEDED)
    resp = _ok(await tools.cancel(out["job_id"], caller="agent-a"))
    assert resp["status"] == "succeeded"
    assert resp["cancel"] == "already finished"


async def test_custom_tool_and_parameter_names_flow_into_hints():
    names = JobToolNames(
        status="get_job", wait="get_job", log="read_log", cancel="cancel_job",
        max_seconds_param="wait_seconds", offset_param="cursor",
    )
    tools = JobTools(MemoryJobStore(), names=names)
    out = await tools.start("crawl", request={}, caller=None, idempotency_key=None)
    assert out["next"][0] == {
        "tool": "get_job",
        "args": {"job_id": out["job_id"], "wait_seconds": 45},
        "why": out["next"][0]["why"],
    }
    assert out["log_ref"] == {"tool": "read_log", "args": {"job_id": out["job_id"], "cursor": 0}}
    assert names.params()["get_job"] == ("job_id", "wait_seconds")


@pytest.mark.parametrize("seconds", [0, 0.5, 50.1, 120])
def test_max_wait_must_stay_below_the_path_timeouts(seconds):
    with pytest.raises(ValueError):
        JobTools(MemoryJobStore(), max_wait_seconds=seconds)


def test_bounded_lines():
    lines, cut = bounded_lines(["a", "b", "c"], 2)
    assert (lines, cut) == (["b", "c"], True)
    assert bounded_lines(["a"], 5) == (["a"], False)


async def test_a_launch_that_raises_after_the_worker_claimed_the_job_does_not_fail_it(tools, store):
    async def acked_late(record):
        store.start(record.job_id)  # the hand-off worked and a worker claimed it
        raise TimeoutError("broker ack timed out")

    out = await _start(tools, launch=acked_late)
    assert out["status"] == "running"
    assert store.jobs[out["job_id"]].state is JobState.RUNNING


async def test_a_failed_launch_of_a_new_job_stops_a_late_worker_from_claiming_it(tools, store):
    async def handed_off_then_raised(record):
        raise TimeoutError("broker ack timed out")

    out = await _start(tools, launch=handed_off_then_raised)
    assert out["status"] == "failed"
    assert store.start(out["job_id"]) is None  # the worker's claim finds it failed


async def test_a_failed_relaunch_leaves_the_job_for_an_earlier_launch(tools, store):
    await _start(tools)  # created; its first launch may still be in flight

    async def flaky(record):
        raise ConnectionResetError("broker reset")

    retry = await _start(tools, launch=flaky)
    (job,) = store.jobs.values()
    assert retry["status"] == "queued" and job.state is JobState.QUEUED
    assert job.launched_at is None  # the next retry tries again
    assert store.start(job.job_id) is not None  # an earlier launch can still run it


def test_a_record_accepts_raw_database_values():
    from datetime import datetime, timezone

    from miraasdk.mcp import JobRecord

    record = JobRecord(
        job_id="j", op="x", state="running", created_at=datetime.now(timezone.utc),
        result='{"url": "https://x"}',
    )
    assert record.state is JobState.RUNNING
    assert record.result == {"url": "https://x"}


async def test_memory_store_treats_no_caller_and_empty_caller_as_one(tools, store):
    a = await _start(tools, caller=None)
    b = await _start(tools, caller="")
    assert a["job_id"] == b["job_id"]


def test_a_lone_surrogate_in_the_request_is_a_clear_error():
    from miraasdk.mcp import request_hash

    with pytest.raises(ValueError, match="plain JSON"):
        request_hash("deploy", {"name": "\ud800"})
