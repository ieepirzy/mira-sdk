"""Shared helpers for Mira MCP servers (Loimi decision-record 2050bd98).

- :mod:`.envelope`: the ``next`` / ``done`` envelope multi-step tools return.
- :mod:`.jobs`: the async job pattern for long-running tools (decision
  39fce171): start / status / wait / log / cancel bodies over a
  :class:`JobStore` each service implements.
- :mod:`.contract`: contract-test helpers that check every hinted tool exists.
- :mod:`.testing`: an in-memory, non-durable store for tests.

Framework-agnostic and dependency-free: it works with fastmcp and with the
``mcp`` SDK's MCPServer alike, and imports neither ``miraasdk.driver`` nor an
HTTP client. Install with ``pip install 'miraasdk[mcp]'``.
"""

from .envelope import Hint, error, hint, respond, to_text
from .jobs import (
    MAX_WAIT_SECONDS,
    TERMINAL_STATES,
    JobRecord,
    JobState,
    JobStore,
    JobToolNames,
    JobTools,
    LogChunk,
    NotifyingJobStore,
    bounded_lines,
    request_hash,
)

__all__ = [
    "MAX_WAIT_SECONDS",
    "TERMINAL_STATES",
    "Hint",
    "JobRecord",
    "JobState",
    "JobStore",
    "JobToolNames",
    "JobTools",
    "LogChunk",
    "NotifyingJobStore",
    "bounded_lines",
    "error",
    "hint",
    "request_hash",
    "respond",
    "to_text",
]
