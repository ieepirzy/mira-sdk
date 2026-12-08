"""An in-memory :class:`~miraasdk.mcp.jobs.JobStore` for tests.

**Not durable.** Decision 39fce171 requires job state that survives a restart;
this store loses everything with the process. Use it in unit tests of a
service's tools, never as the store of a deployed server.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from .jobs import JobRecord, JobState, LogChunk


class MemoryJobStore:
    def __init__(self) -> None:
        self.jobs: dict[str, JobRecord] = {}
        self.logs: dict[str, str] = {}
        self._keys: dict[tuple[str, str], str] = {}
        self._lock = asyncio.Lock()

    # -- JobStore ------------------------------------------------------------

    async def create(self, record: JobRecord) -> tuple[JobRecord, bool]:
        async with self._lock:
            if record.idempotency_key is not None:
                key = (record.caller or "", record.idempotency_key)  # None == ""
                existing = self._keys.get(key)
                if existing is not None:
                    return self.jobs[existing], False
                self._keys[key] = record.job_id
            self.jobs[record.job_id] = record
            self.logs.setdefault(record.job_id, "")
            return record, True

    async def get(self, job_id: str) -> JobRecord | None:
        return self.jobs.get(job_id)

    async def log_tail(self, job_id: str, lines: int) -> list[str]:
        text = self.logs.get(job_id, "")
        return text.splitlines()[-lines:] if lines > 0 else []

    async def read_log(self, job_id: str, offset: int, limit: int) -> LogChunk:
        text = self.logs.get(job_id, "")
        page = text[offset : offset + limit]
        end = offset + len(page)
        return LogChunk(text=page, next_offset=end, eof=end >= len(text))

    async def request_cancel(self, job_id: str) -> JobRecord | None:
        record = self.jobs.get(job_id)
        if record is None or record.state.terminal:
            return None  # nothing changed, like the reference SQL
        if record.state is JobState.QUEUED:
            return self.finish(job_id, JobState.CANCELLED, cancel_requested=True)
        record = replace(record, cancel_requested=True)
        self.jobs[job_id] = record
        return record

    async def mark_launched(self, job_id: str) -> None:
        record = self.jobs.get(job_id)
        if record is not None and record.launched_at is None:
            self.jobs[job_id] = replace(record, launched_at=datetime.now(timezone.utc))

    async def mark_failed(self, job_id: str, error: str) -> JobRecord | None:
        record = self.jobs.get(job_id)
        if record is None or record.state is not JobState.QUEUED:
            return None  # only a still-queued job, like the reference SQL
        return self.finish(job_id, JobState.FAILED, error=error)

    # -- the worker's side, for tests ---------------------------------------

    def append_log(self, job_id: str, text: str) -> None:
        self.logs[job_id] = self.logs.get(job_id, "") + text

    def start(self, job_id: str) -> JobRecord | None:
        """Claim a queued job, as a worker would: ``None`` if it is not queued."""
        record = self.jobs[job_id]
        if record.state is not JobState.QUEUED:
            return None
        record = replace(record, state=JobState.RUNNING, started_at=datetime.now(timezone.utc))
        self.jobs[job_id] = record
        return record

    def heartbeat(self, job_id: str) -> JobRecord:
        record = replace(self.jobs[job_id], heartbeat_at=datetime.now(timezone.utc))
        self.jobs[job_id] = record
        return record

    def finish(self, job_id: str, state: JobState, **changes: Any) -> JobRecord:
        if not state.terminal:
            raise ValueError(f"{state.value} is not a terminal state")
        record = replace(
            self.jobs[job_id], state=state, finished_at=datetime.now(timezone.utc), **changes
        )
        self.jobs[job_id] = record
        return record
