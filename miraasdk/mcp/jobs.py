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
service's too: :meth:`JobTools.start` takes an optional ``launch`` callback, or
the inserted row can itself be what a worker picks up.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Protocol, runtime_checkable

from .envelope import Hint, error, hint, respond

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


@dataclass(frozen=True)
class JobRecord:
    """One job as the store holds it. Timestamps are timezone-aware."""

    job_id: str
    op: str
    state: JobState
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    exit_code: int | None = None
    error: str | None = None
    #: Who started it. Reads and the idempotency key are scoped to it.
    caller: str | None = None
    idempotency_key: str | None = None
    #: SHA-256 of the canonical (op, request); a reused key with a different
    #: hash is a conflict, not a retry.
    request_hash: str | None = None
    cancel_requested: bool = False
    #: Small, JSON-serialisable outcome for a terminal job (ids, counts, URLs).
    #: Large output belongs in the log or in the service's own read tools.
    result: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class LogChunk:
    text: str
    #: Where the next page starts. Offsets are store-defined but monotonic, and
    #: 0 is the start of the log.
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
        """Up to ``limit`` characters of the log from ``offset``."""
        ...

    async def request_cancel(self, job_id: str) -> JobRecord | None:
        """Record that cancellation was asked for. A store may move a job that
        is still queued straight to ``cancelled``; a running one is stopped by
        the worker, which sees ``cancel_requested``. Returns the updated job,
        or ``None`` when there is no such job. A terminal job is unchanged."""
        ...

    async def mark_failed(self, job_id: str, error: str) -> JobRecord | None:
        """Move a non-terminal job to ``failed`` (used when launching it failed)."""
        ...


@runtime_checkable
class NotifyingJobStore(JobStore, Protocol):
    """Optional: a store that can wake a waiter when a job changes (e.g. Postgres
    LISTEN/NOTIFY). Without it, :meth:`JobTools.wait` polls ``get`` with backoff."""

    async def wait_for_change(self, job_id: str, timeout: float) -> None:
        """Return when the job may have changed, or after ``timeout`` seconds."""
        ...


@dataclass(frozen=True)
class JobToolNames:
    """The names this service registered the job tools under. Hints use them,
    so they must match the server's real tools; the contract test checks it."""

    status: str = "job_status"
    wait: str = "job_wait"
    log: str = "job_log"
    cancel: str = "job_cancel"

    def all(self) -> tuple[str, ...]:
        return (self.status, self.wait, self.log, self.cancel)


def request_hash(op: str, request: Mapping[str, Any]) -> str:
    """SHA-256 of the canonical JSON of ``(op, request)``."""
    canonical = json.dumps(
        {"op": op, "request": request},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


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
    return value.isoformat() if value is not None else None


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
        if not 0 < self.max_wait_seconds <= WAIT_CEILING_SECONDS:
            raise ValueError(
                f"max_wait_seconds must be in (0, {WAIT_CEILING_SECONDS:g}] "
                "(decision 39fce171: stay below every timeout on the path)"
            )
        if not 0 <= self.tail_lines <= MAX_TAIL_LINES:
            raise ValueError(f"tail_lines must be in [0, {MAX_TAIL_LINES}]")

    # -- hints -------------------------------------------------------------

    def _wait_hint(self, job_id: str, why: str) -> Hint:
        return hint(
            self.names.wait, why, job_id=job_id, max_seconds=int(self.max_wait_seconds)
        )

    def log_ref(self, job_id: str) -> dict[str, Any]:
        """Where the full log is: a call to this server's log tool."""
        return {"tool": self.names.log, "args": {"job_id": job_id, "offset": 0}}

    def _not_found(self, job_id: str) -> dict[str, Any]:
        return error(
            f"No job {job_id!r} for this caller.",
            code="job_not_found",
            payload={"job_id": job_id},
        )

    async def _visible(self, job_id: str, caller: str | None) -> JobRecord | None:
        record = await self.store.get(job_id)
        if record is None or record.caller != caller:
            return None
        return record

    # -- views -------------------------------------------------------------

    def _elapsed(self, record: JobRecord) -> float:
        began = record.started_at or record.created_at
        ended = record.finished_at or self.now()
        return round(max(0.0, (ended - began).total_seconds()), 1)

    async def _view(self, record: JobRecord) -> dict[str, Any]:
        tail, truncated = bounded_lines(
            await self.store.log_tail(record.job_id, self.tail_lines)
            if self.tail_lines
            else [],
            self.tail_lines,
        )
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
            "cancel_requested": record.cancel_requested,
            "log_tail": tail,
            "log_tail_truncated": truncated,
            "log_ref": self.log_ref(record.job_id),
        }
        if record.state.terminal and record.result is not None:
            view["result"] = dict(record.result)
        return view

    async def _respond(
        self, record: JobRecord, why_wait: str, **extra: Any
    ) -> dict[str, Any]:
        view = {**(await self._view(record)), **extra}
        if record.state.terminal:
            return respond(view, done=True)
        return respond(view, next=[self._wait_hint(record.job_id, why_wait)])

    # -- tools -------------------------------------------------------------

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
        arguments); a key reused with a different request is refused.
        ``launch`` hands a newly created job to the service's worker; if it
        raises, the job is marked failed and the response says so.
        ``require_key`` refuses a call without a key: set it for operations
        that are not safe to run twice (deploys, migrations, publishes).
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
        if created and launch is not None:
            try:
                await launch(stored)
            except Exception as exc:  # the worker refused; say so, don't hang
                logger.exception("launching job %s (%s) failed", stored.job_id, op)
                stored = await self.store.mark_failed(
                    stored.job_id, f"could not start: {exc}"
                ) or replace(stored, state=JobState.FAILED, error=f"could not start: {exc}")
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
        return await self._respond(
            record, "Still running. This blocks until it settles instead of polling."
        )

    async def wait(
        self, job_id: str, max_seconds: float, *, caller: str | None
    ) -> dict[str, Any]:
        """Block until the job is terminal or ``max_seconds`` pass (capped at
        ``max_wait_seconds``), then answer like :meth:`status`."""
        if max_seconds < 0:
            return error("max_seconds must be 0 or more.", code="invalid_argument")
        budget = min(float(max_seconds), self.max_wait_seconds)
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
                await self.store.wait_for_change(job_id, remaining)  # type: ignore[attr-defined]
            else:
                await self.sleep(min(interval, remaining))
                interval = min(interval * 2, 2.0)
            record = await self.store.get(job_id) or record
        extra: dict[str, Any] = {
            "waited_seconds": round(self.monotonic() - started, 1),
            "settled": record.state.terminal,
        }
        if budget < max_seconds:
            extra["max_seconds_capped_to"] = budget
        return await self._respond(
            record, "Not settled yet. Wait again; each call blocks at most "
            f"{int(self.max_wait_seconds)} s.", **extra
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
        payload = {
            "job_id": job_id,
            "status": record.state.value,
            "offset": offset,
            "next_offset": chunk.next_offset,
            "eof": chunk.eof,
            "text": chunk.text,
        }
        if not chunk.eof:
            return respond(
                payload,
                next=[
                    hint(
                        self.names.log,
                        "More log follows from next_offset.",
                        job_id=job_id,
                        offset=chunk.next_offset,
                    )
                ],
            )
        if record.state.terminal:
            return respond(payload, done=True)
        return respond(
            payload,
            next=[self._wait_hint(job_id, "The job is still writing its log; wait for it to settle.")],
        )

    async def cancel(self, job_id: str, *, caller: str | None) -> dict[str, Any]:
        record = await self._visible(job_id, caller)
        if record is None:
            return self._not_found(job_id)
        if record.state.terminal:
            return await self._respond(record, "", cancel="already finished")
        updated = await self.store.request_cancel(job_id) or record
        return await self._respond(
            updated,
            "Cancellation was requested; this blocks until the job stops.",
            cancel="requested",
        )
