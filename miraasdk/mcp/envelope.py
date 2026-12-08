"""The shared ``next`` / ``done`` envelope for multi-step MCP tools.

Loimi decision-record 2050bd98 (superseding 3f394b5e): a multi-step tool tells
the calling model what to do next, in its own output, in one shape::

    {...payload, "next": [{"tool": "job_wait", "args": {"job_id": "j1"}, "why": "..."}]}
    {...payload, "done": true}

Rules this module enforces, so a service cannot get them wrong by accident:

- ``next`` is derived from the call's actual state, so a hint carries real
  ids, which a static tool description cannot.
- A successful response says either ``next`` (at least one hint) or
  ``done: true``, never both and never neither. An explicit ``done`` stops an
  agent doing more work than the task needs.
- An error response carries recovery hints in ``next`` (possibly none) and
  never says ``done``.
- Hints name only the server's own tools. Clients rightly treat tool output as
  data, and a hint that names some other server's tool reads as injection.
  This module cannot know the server's tools at build time; the contract-test
  helpers in :mod:`miraasdk.mcp.contract` check it in each service's tests.
- Hints are guidance, not guarantees: whatever must hold is still enforced
  server-side by the tool the hint names.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

#: Keys the envelope owns. A payload that already uses one of them is a bug in
#: the caller, and is refused rather than silently overwritten.
RESERVED_KEYS = frozenset({"next", "done", "error"})


@dataclass(frozen=True)
class Hint:
    """One suggested next call: a tool on *this* server, its arguments, and why."""

    tool: str
    why: str
    args: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.tool, str) or not self.tool.strip():
            raise ValueError("a hint names a tool")
        if not isinstance(self.why, str) or not self.why.strip():
            raise ValueError(f"the hint for {self.tool!r} says why")
        try:
            json.dumps(dict(self.args))
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"the args of the hint for {self.tool!r} must be JSON-serialisable: {exc}"
            ) from exc

    def to_dict(self) -> dict[str, Any]:
        return {"tool": self.tool, "args": dict(self.args), "why": self.why}


def hint(tool: str, why: str, /, **args: Any) -> Hint:
    """Build a :class:`Hint`. ``tool`` and ``why`` are positional-only, so a tool
    whose own parameters are called ``tool`` or ``why`` still works::

        hint("job_wait", "Blocks until the job settles.", job_id=job.job_id)

    Pass ``tool`` as a string literal where you can: the source scan in
    :func:`miraasdk.mcp.contract.scan_hints` can then check it statically.
    """
    return Hint(tool=tool, why=why, args=args)


def _payload(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    out = dict(payload or {})
    clash = RESERVED_KEYS & out.keys()
    if clash:
        raise ValueError(f"payload uses envelope keys {sorted(clash)}")
    return out


def respond(
    payload: Mapping[str, Any] | None = None,
    *,
    next: Iterable[Hint] = (),  # noqa: A002 - the envelope's own field name
    done: bool = False,
) -> dict[str, Any]:
    """A successful response: ``payload`` plus exactly one of ``next`` or ``done``."""
    hints = list(next)
    if done and hints:
        raise ValueError("a response is either done or has next steps, not both")
    if not done and not hints:
        raise ValueError(
            "a response says what to do next or that it is done; "
            "pass next=[...] or done=True"
        )
    out = _payload(payload)
    if done:
        out["done"] = True
    else:
        out["next"] = [h.to_dict() for h in hints]
    return out


def error(
    message: str,
    *,
    code: str | None = None,
    next: Iterable[Hint] = (),  # noqa: A002 - the envelope's own field name
    payload: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """An error response with recovery hints. It never says ``done``.

    To make the client see an MCP error result (``isError``), raise your
    framework's ``ToolError`` with :func:`to_text` of this; returning it as a
    plain result is also fine, and what most of our servers do today.
    """
    if not isinstance(message, str) or not message.strip():
        raise ValueError("an error says what went wrong")
    out = _payload(payload)
    err: dict[str, Any] = {"message": message}
    if code is not None:
        err["code"] = code
    out["error"] = err
    out["next"] = [h.to_dict() for h in next]
    return out


def to_text(envelope: Mapping[str, Any]) -> str:
    """Compact JSON for an envelope, for frameworks that want a string."""
    return json.dumps(envelope, ensure_ascii=False, separators=(",", ":"), default=str)
