"""The async job pattern for long-running MCP tools.

Loimi decision-record 39fce171: an MCP tool whose work can take more than
about 30 seconds does not do that work inside the tool call. It starts a job
and returns within a second, and separate tools report on the job:

- ``start_<op>(..., idempotency_key)`` returns ``{job_id, status, log_ref}``
  at once. A repeated idempotency key returns the existing job.
- ``job_status(job_id)``: state, exit code, elapsed time, a bounded log tail.
- ``job_log(job_id, offset)``: the full log, by reference, in pages.
- ``job_wait(job_id, max_seconds)``: a bounded server-side block, at most 50 s.
- ``job_cancel(job_id)``.
- Job state is durable, so status still answers after a restart.
- Every response carries the ``next`` / ``done`` envelope.

:class:`JobTools` implements the tool *bodies*. It is framework-agnostic: a
service registers its own tools (fastmcp, or the ``mcp`` SDK's MCPServer) and
calls into it. Storage is the :class:`JobStore` protocol, which each service
implements over its own database, so each service keeps ownership of its job
data; ``docs/mcp.md`` has a reference Postgres schema. Running the work is the
service's too: the inserted row can itself be what a worker picks up (the
most robust choice), or :meth:`JobTools.start` takes a ``launch`` callback.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Protocol, runtime_checkable

from .envelope import Hint, error, respond

logger = logging.getLogger(__name__)

#: Upper bound for ``job_wait``. Decision 39fce171 says "below every timeout on
#: the path, e.g. 50 s"; Claude Code's HTTP first-byte timer has a 60 s floor and
#: nginx defaults to 60 s, so 45 s leaves room for the response itself.
MAX_WAIT_SECONDS = 45.0
#: Hard ceiling a service may raise ``max_wait_seconds`` to, and no further.
WAIT_CEILING_SECONDS = 50.0
DEFAULT_TAIL_LINES = 20
MAX_TAIL_LINES = 100
#: Longest log-tail line kept in a status response; longer lines are cut.
MAX_TAIL_LINE_CHARS = 400
DEFAULT_LOG_PAGE_CHARS = 16_000
MAX_LOG_PAGE_CHARS = 64_000
MAX_IDEMPOTENCY_KEY_CHARS = 200
#: A notifying store is re-checked at least this often, so a change that
#: happened before it subscribed (a lost wakeup) costs at most this long.
NOTIFY_SLICE_SECONDS = 2.0


class JobState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def terminal(self) -> bool:
        return self in TERMINAL_STATES


TERMINAL_STATES = frozenset({JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED})


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    """A naive timestamp from a store (e.g. a ``timestamp`` column without a
    time zone) is taken to be UTC."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


@dataclass(frozen=True)
class JobRecord:
    """One job as the store holds it. Naive timestamps are read as UTC."""

    job_id: str
    op: str
    state: JobState
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    exit_code: int | None = None
    #: Why a failed job failed, for the client: no secrets, no raw exceptions.
    error: str | None = None
    #: Who started it. Reads and the idempotency key are scoped to it; ``None``
    #: and ``""`` are the same caller (a store may persist either).
    caller: str | None = None
    idempotency_key: str | None = None
    #: SHA-256 of the canonical (op, request); a reused key with a different
    #: hash is a conflict, not a retry.
    request_hash: str | None = None
    cancel_requested: bool = False
    #: Small, JSON-serialisable outcome for a terminal job (ids, counts, URLs).
    #: Large output belongs in the log or in the service's own read tools.
    result: Mapping[str, Any] | None = None
    #: When ``launch`` handed the job over. ``None`` on a queued job means it
    #: was never confirmed launched, and the next start with its key launches it.
    launched_at: datetime | None = None
    #: The worker's last sign of life. Shown in status; the service's reaper
    #: uses it to fail jobs whose worker died (see docs/mcp.md).
    heartbeat_at: datetime | None = None

    def __post_init__(self) -> None:
        # Accept raw database values: a text ``state`` column and a jsonb
        # ``result`` that the driver returns as a string (asyncpg does).
        if not isinstance(self.state, JobState):
            object.__setattr__(self, "state", JobState(self.state))
        if isinstance(self.result, (str, bytes)):
            object.__setattr__(self, "result", json.loads(self.result))


@dataclass(frozen=True)
class LogChunk:
    text: str
    #: Where the next page starts. Offsets are store-defined but monotonic, and
    #: 0 is the start of the log. A page that is not ``eof`` must advance.
    next_offset: int
    #: True when nothing more is stored *yet*; a running job may append more.
    eof: bool


@runtime_checkable
class JobStore(Protocol):
    """Durable job storage, implemented by each service over its own database.

    ``create`` must be atomic on ``(caller, idempotency_key)``: a unique
    constraint, not a read-then-insert, because two retries can arrive at once.
    """

    async def create(self, record: JobRecord) -> tuple[JobRecord, bool]:
        """Insert ``record``, or, when a job with the same ``(caller,
        idempotency_key)`` already exists, return that job and ``False``.
        A record without an idempotency key is always inserted."""
        ...

    async def get(self, job_id: str) -> JobRecord | None: ...

    async def log_tail(self, job_id: str, lines: int) -> list[str]:
        """The last ``lines`` lines of the job's log, oldest first."""
        ...

    async def read_log(self, job_id: str, offset: int, limit: int) -> LogChunk:
        """About ``limit`` characters of the log from ``offset``. A page that is
        not ``eof`` must move ``next_offset`` past ``offset``, even when that
        means returning one line longer than ``limit``."""
        ...

    async def request_cancel(self, job_id: str) -> JobRecord | None:
        """Record that cancellation was asked for. A store may move a job that
        is still queued straight to ``cancelled``; a running one is stopped by
        the worker, which sees ``cancel_requested``. Returns the updated job,
        or ``None`` when nothing was changed (no such job, or already
        terminal); :class:`JobTools` then re-reads the job."""
        ...

    async def mark_launched(self, job_id: str) -> None:
        """Record that ``launch`` handed the job over (set ``launched_at``).
        Only called when :meth:`JobTools.start` is given a ``launch``."""
        ...

    async def mark_failed(self, job_id: str, error: str) -> JobRecord | None:
        """Move a job that is still ``queued`` to ``failed`` (used when
        launching a new job failed), atomically: ``UPDATE ... WHERE state =
        'queued'``. A job a worker has already claimed is left alone, so a
        launch that raised after its hand-off succeeded cannot fail a running
        job. Returns the updated job, or ``None`` when nothing changed."""
        ...


@runtime_checkable
class NotifyingJobStore(JobStore, Protocol):
    """Optional: a store that can wake a waiter when a job changes (e.g. Postgres
    LISTEN/NOTIFY). Without it, :meth:`JobTools.wait` polls ``get`` with backoff.
    Each call is capped at ``NOTIFY_SLICE_SECONDS`` and followed by a ``get``, so
    a notification sent before the store subscribed is not waited out."""

    async def wait_for_change(self, job_id: str, timeout: float) -> None:
        """Return when the job may have changed, or after ``timeout`` seconds."""
        ...


@dataclass(frozen=True)
class JobToolNames:
    """The names this service registered the job tools, and their parameters,
    under. Hints use them, so they must match the server's real tools; the
    contract test checks it. An existing tool can be reused, e.g. harava's
    ``get_job(job_id, wait_seconds)`` as ``wait="get_job",
    max_seconds_param="wait_seconds"``."""

    status: str = "job_status"
    wait: str = "job_wait"
    log: str = "job_log"
    cancel: str = "job_cancel"
    job_id_param: str = "job_id"
    max_seconds_param: str = "max_seconds"
    offset_param: str = "offset"

    def all(self) -> tuple[str, ...]:
        return (self.status, self.wait, self.log, self.cancel)

    def params(self) -> dict[str, tuple[str, ...]]:
        """The parameters each job tool must accept for the hints to work."""
        jid = self.job_id_param
        need: dict[str, set[str]] = {name: {jid} for name in self.all()}
        need[self.wait].add(self.max_seconds_param)
        need[self.log].add(self.offset_param)
        return {name: tuple(sorted(p)) for name, p in need.items()}


def request_hash(op: str, request: Mapping[str, Any]) -> str:
    """SHA-256 of the canonical JSON of ``(op, request)``. ``request`` must be
    plain JSON (convert UUIDs, datetimes and models first)."""
    try:
        canonical = json.dumps(
            {"op": op, "request": request},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")  # a lone surrogate raises UnicodeEncodeError, a ValueError
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"the request of {op!r} must be plain JSON (convert UUIDs, datetimes "
            f"and models first): {exc}"
        ) from exc
    return hashlib.sha256(canonical).hexdigest()


def bounded_lines(
    lines: list[str], max_lines: int, max_chars: int = MAX_TAIL_LINE_CHARS
) -> tuple[list[str], bool]:
    """The last ``max_lines`` lines, each cut to ``max_chars``. The flag says
    whether anything was dropped or cut."""
    truncated = len(lines) > max_lines
    kept = lines[-max_lines:] if max_lines > 0 else []
    out = []
    for line in kept:
        line = line.rstrip("\n")
        if len(line) > max_chars:
            out.append(f"{line[:max_chars]}…[+{len(line) - max_chars} chars]")
            truncated = True
        else:
            out.append(line)
    return out, truncated


def _iso(value: datetime | None) -> str | None:
    value = _aware(value)
    return value.isoformat() if value is not None else None


def _same_caller(a: str | None, b: str | None) -> bool:
    return (a or "") == (b or "")


@dataclass
class JobTools:
    """Bodies for the start / status / wait / log / cancel tools.

    Every method takes ``caller`` as a keyword: the identity the service
    authenticated (an agent token name, a user id), or ``None`` for a
    single-tenant server. A job is visible only to the caller that started it;
    anyone else gets the same answer as for a job that does not exist.
    """

    store: JobStore
    names: JobToolNames = field(default_factory=JobToolNames)
    max_wait_seconds: float = MAX_WAIT_SECONDS
    tail_lines: int = DEFAULT_TAIL_LINES
    #: Injected for tests: a monotonic clock and an async sleep.
    monotonic: Callable[[], float] = time.monotonic
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
    now: Callable[[], datetime] = _now
    new_job_id: Callable[[], str] = field(default=lambda: uuid.uuid4().hex)

    def __post_init__(self) -> None:
        if not 1 <= self.max_wait_seconds <= WAIT_CEILING_SECONDS:
            raise ValueError(
                f"max_wait_seconds must be in [1, {WAIT_CEILING_SECONDS:g}] "
                "(decision 39fce171: stay below every timeout on the path)"
            )
        if not 0 <= self.tail_lines <= MAX_TAIL_LINES:
            raise ValueError(f"tail_lines must be in [0, {MAX_TAIL_LINES}]")

    # -- hints -------------------------------------------------------------

    def _wait_hint(self, job_id: str, why: str) -> Hint:
        n = self.names
        return Hint(
            tool=n.wait,
            why=why,
            args={n.job_id_param: job_id, n.max_seconds_param: int(self.max_wait_seconds)},
        )

    def log_ref(self, job_id: str) -> dict[str, Any]:
        """Where the full log is: a call to this server's log tool."""
        n = self.names
        return {"tool": n.log, "args": {n.job_id_param: job_id, n.offset_param: 0}}

    def _not_found(self, job_id: str) -> dict[str, Any]:
        return error(
            f"No job {job_id!r} for this caller.",
            code="job_not_found",
            payload={"job_id": job_id},
        )

    async def _visible(self, job_id: str, caller: str | None) -> JobRecord | None:
        record = await self.store.get(job_id)
        if record is None or not _same_caller(record.caller, caller):
            return None
        return record

    # -- views -------------------------------------------------------------

    def _elapsed(self, record: JobRecord) -> float:
        began = _aware(record.started_at) or _aware(record.created_at) or self.now()
        ended = _aware(record.finished_at) or self.now()
        return round(max(0.0, (ended - began).total_seconds()), 1)

    async def _view(self, record: JobRecord) -> dict[str, Any]:
        raw = (
            await self.store.log_tail(record.job_id, self.tail_lines + 1)
            if self.tail_lines
            else []
        )
        # One line more than shown, so dropping lines is detectable.
        tail, truncated = bounded_lines(raw, self.tail_lines)
        view: dict[str, Any] = {
            "job_id": record.job_id,
            "op": record.op,
            "status": record.state.value,
            "exit_code": record.exit_code,
            "failure": record.error,
            "elapsed_seconds": self._elapsed(record),
            "created_at": _iso(record.created_at),
            "started_at": _iso(record.started_at),
            "finished_at": _iso(record.finished_at),
            "heartbeat_at": _iso(record.heartbeat_at),
            "cancel_requested": record.cancel_requested,
            "log_tail": tail,
            "log_tail_truncated": truncated,
            "log_ref": self.log_ref(record.job_id),
        }
        if record.state.terminal and record.result is not None:
            view["result"] = dict(record.result)
        return view

    async def _respond(
        self, record: JobRecord, why_wait: str | None = None, **extra: Any
    ) -> dict[str, Any]:
        view = {**(await self._view(record)), **extra}
        if record.state.terminal:
            return respond(view, done=True)
        why = why_wait or (
            f"Still {record.state.value}. This blocks until it settles or "
            f"{int(self.max_wait_seconds)} s pass; call it instead of polling."
        )
        return respond(view, next=[self._wait_hint(record.job_id, why)])

    # -- tools -------------------------------------------------------------

    async def _launch(
        self,
        record: JobRecord,
        launch: Callable[[JobRecord], Awaitable[None]],
        *,
        relaunch: bool,
    ) -> JobRecord:
        try:
            await launch(record)
        except asyncio.CancelledError:
            # The call was cancelled mid-launch (client gone, timeout). Leave the
            # job unlaunched: a retry with the same key launches it.
            raise
        except Exception:
            # The exception may carry DSNs or tokens: log it, don't return it.
            logger.exception("launching job %s (%s) failed", record.job_id, record.op)
            if not relaunch:
                # mark_failed only moves a still-queued job, so a launch that
                # raised after its hand-off succeeded cannot fail a job a worker
                # already claimed; and a worker that claims later finds it failed.
                await self.store.mark_failed(
                    record.job_id, "The job could not be started; the server logged why."
                )
            # A failed *relaunch* leaves the job as it is: an earlier launch may
            # still be on its way to a worker. The next retry tries again, and
            # the service's reaper fails it if no launch ever lands.
            return await self.store.get(record.job_id) or record
        await self.store.mark_launched(record.job_id)
        return await self.store.get(record.job_id) or record

    async def start(
        self,
        op: str,
        *,
        request: Mapping[str, Any],
        caller: str | None,
        idempotency_key: str | None,
        launch: Callable[[JobRecord], Awaitable[None]] | None = None,
        require_key: bool = False,
    ) -> dict[str, Any]:
        """Start ``op`` or return the job an earlier call with the same
        ``(caller, idempotency_key)`` started.

        ``request`` is what identifies the work (the tool's validated
        arguments, as plain JSON); a key reused with a different request is
        refused. ``require_key`` refuses a call without a key: set it for
        operations that are not safe to run twice (deploys, migrations,
        publishes).

        ``launch`` hands the job to the service's worker and must return
        quickly. It is called for a new job, and again for a reused job that is
        still queued and was never confirmed launched (the first call was
        cancelled, or the server died), so it can run more than once for one
        job: make the worker claim the job atomically (``UPDATE ... SET
        state='running' WHERE state='queued'``) so that only one copy runs.
        If it raises for a new job that is still queued, the job is marked
        failed and the response says so; if a relaunch raises, the job is
        left for the next retry or the reaper.
        """
        if idempotency_key is not None and not (
            0 < len(idempotency_key) <= MAX_IDEMPOTENCY_KEY_CHARS
        ):
            return error(
                f"idempotency_key must be 1-{MAX_IDEMPOTENCY_KEY_CHARS} characters.",
                code="invalid_idempotency_key",
            )
        if idempotency_key is None and require_key:
            return error(
                f"{op} is not safe to run twice, so it needs an idempotency_key: "
                "a new unique value for new work, the same value to retry.",
                code="idempotency_key_required",
            )
        digest = request_hash(op, request)
        record = JobRecord(
            job_id=self.new_job_id(),
            op=op,
            state=JobState.QUEUED,
            created_at=self.now(),
            caller=caller,
            idempotency_key=idempotency_key,
            request_hash=digest,
        )
        stored, created = await self.store.create(record)
        if not created and (stored.request_hash != digest or stored.op != op):
            return error(
                "This idempotency_key was already used for a different request. "
                "Reuse a key only to retry the same request; use a new "
                "idempotency_key for a new one.",
                code="idempotency_conflict",
            )
        if (
            launch is not None
            and stored.state is JobState.QUEUED
            and stored.launched_at is None
        ):
            stored = await self._launch(stored, launch, relaunch=not created)
        return await self._respond(
            stored,
            "It runs in the background. This blocks until it settles or "
            f"{int(self.max_wait_seconds)} s pass; call it instead of polling.",
            reused=not created,
        )

    async def status(self, job_id: str, *, caller: str | None) -> dict[str, Any]:
        record = await self._visible(job_id, caller)
        if record is None:
            return self._not_found(job_id)
        return await self._respond(record)

    async def wait(
        self, job_id: str, max_seconds: float, *, caller: str | None
    ) -> dict[str, Any]:
        """Block until the job is terminal or ``max_seconds`` pass (capped at
        ``max_wait_seconds``), then answer like :meth:`status`."""
        try:
            requested = float(max_seconds)
        except (TypeError, ValueError, OverflowError):
            requested = math.nan
        if not math.isfinite(requested) or requested < 0:
            return error(
                "max_seconds must be a finite number, 0 or more.", code="invalid_argument"
            )
        budget = min(requested, self.max_wait_seconds)
        record = await self._visible(job_id, caller)
        if record is None:
            return self._not_found(job_id)
        started = self.monotonic()
        deadline = started + budget
        interval = 0.5
        notifying = isinstance(self.store, NotifyingJobStore)
        while not record.state.terminal:
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                break
            if notifying:
                await self.store.wait_for_change(  # type: ignore[attr-defined]
                    job_id, min(remaining, NOTIFY_SLICE_SECONDS)
                )
            else:
                await self.sleep(min(interval, remaining))
                interval = min(interval * 2, 2.0)
            record = await self.store.get(job_id) or record
        extra: dict[str, Any] = {
            "waited_seconds": round(self.monotonic() - started, 1),
            "settled": record.state.terminal,
        }
        if budget < requested:
            extra["max_seconds_capped_to"] = budget
        return await self._respond(
            record,
            f"Still {record.state.value}. Wait again; each call blocks at most "
            f"{int(self.max_wait_seconds)} s.",
            **extra,
        )

    async def log(
        self,
        job_id: str,
        offset: int = 0,
        *,
        caller: str | None,
        limit: int = DEFAULT_LOG_PAGE_CHARS,
    ) -> dict[str, Any]:
        """One page of the full log from ``offset``."""
        if offset < 0:
            return error("offset must be 0 or more.", code="invalid_argument")
        record = await self._visible(job_id, caller)
        if record is None:
            return self._not_found(job_id)
        limit = max(1, min(limit, MAX_LOG_PAGE_CHARS))
        chunk = await self.store.read_log(job_id, offset, limit)
        if not chunk.eof and chunk.next_offset <= offset:
            # Hinting the same offset again would loop the agent forever.
            raise RuntimeError(
                f"{type(self.store).__name__}.read_log returned a page that is not "
                f"eof but does not advance (offset {offset}, next {chunk.next_offset})"
            )
        payload = {
            "job_id": job_id,
            "status": record.state.value,
            "offset": offset,
            "next_offset": chunk.next_offset,
            "eof": chunk.eof,
            "text": chunk.text,
        }
        n = self.names
        if not chunk.eof:
            return respond(
                payload,
                next=[
                    Hint(
                        tool=n.log,
                        why="More log follows from next_offset.",
                        args={n.job_id_param: job_id, n.offset_param: chunk.next_offset},
                    )
                ],
            )
        if record.state.terminal:
            return respond(payload, done=True)
        return respond(
            payload,
            next=[
                self._wait_hint(
                    job_id, "The job is still writing its log; wait for it to settle."
                )
            ],
        )

    async def cancel(self, job_id: str, *, caller: str | None) -> dict[str, Any]:
        record = await self._visible(job_id, caller)
        if record is None:
            return self._not_found(job_id)
        if record.state.terminal:
            return await self._respond(record, cancel="already finished")
        updated = await self.store.request_cancel(job_id)
        if updated is None:
            # Nothing changed: it finished meanwhile (or vanished). Re-read.
            updated = await self.store.get(job_id)
            if updated is None:
                return self._not_found(job_id)
            if updated.state.terminal:
                return await self._respond(updated, cancel="already finished")
        return await self._respond(
            updated,
            "Cancellation was requested; this blocks until the job stops.",
            cancel="requested",
        )
