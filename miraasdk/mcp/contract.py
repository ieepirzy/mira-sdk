"""Contract-test helpers: every hinted tool exists, with arguments it accepts.

Decision 2050bd98 requires a contract test that checks every hinted tool
exists. Two complementary checks, both meant for a service's own test suite:

- :func:`scan_hints` reads the service's source (an AST walk, no import) and
  collects every ``hint("tool", ...)`` / ``Hint(tool="tool", ...)``. A tool
  name that is not a string literal is reported as unresolved, because nothing
  can check it statically. This catches hints on code paths no test exercises.
- :func:`check_response` checks one real response: each ``next`` entry names a
  tool the server registered, its args are parameters of that tool, required
  parameters are present, and value types match the tool's input schema. This
  catches wrong argument names, which the source scan cannot see.

:func:`server_tools` reads the registered tools and their input schemas from a
fastmcp ``FastMCP`` or an ``mcp`` SDK ``MCPServer`` (anything with an async
``list_tools()``), or takes a plain ``{name: schema}`` mapping.
"""

from __future__ import annotations

import ast
import inspect
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .jobs import JobToolNames

#: Call names the scan treats as hint constructors.
HINT_CALLABLES = frozenset({"hint", "Hint"})


@dataclass(frozen=True)
class Location:
    path: str
    line: int

    def __str__(self) -> str:
        return f"{self.path}:{self.line}"


@dataclass
class HintScan:
    #: tool name -> where it is hinted
    tools: dict[str, list[Location]] = field(default_factory=dict)
    #: hint calls whose tool is not a string literal
    unresolved: list[Location] = field(default_factory=list)


def _call_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _python_files(paths: Iterable[str | Path]) -> Iterable[Path]:
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            yield from sorted(p for p in path.rglob("*.py") if p.is_file())
        else:
            yield path


def _hint_aliases(tree: ast.AST) -> set[str]:
    """``hint``/``Hint`` plus any local names they are imported as
    (``from miraasdk.mcp import hint as h``)."""
    names = set(HINT_CALLABLES)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("miraasdk.mcp"):
            for alias in node.names:
                if alias.name in HINT_CALLABLES and alias.asname:
                    names.add(alias.asname)
    return names


def scan_hints(*paths: str | Path) -> HintScan:
    """Collect the tools hinted in the Python files under ``paths``.

    It sees calls to ``hint``/``Hint`` (also as attributes, e.g. ``m.hint``,
    and under ``import ... as`` aliases). It does not see hints written as raw
    dicts; build them with ``hint`` so that this check covers them.
    """
    scan = HintScan()
    for path in _python_files(paths):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        callables = _hint_aliases(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or _call_name(node.func) not in callables:
                continue
            where = Location(str(path), node.lineno)
            tool_arg: ast.expr | None = node.args[0] if node.args else None
            if tool_arg is None:
                tool_arg = next((k.value for k in node.keywords if k.arg == "tool"), None)
            if isinstance(tool_arg, ast.Constant) and isinstance(tool_arg.value, str):
                scan.tools.setdefault(tool_arg.value, []).append(where)
            else:
                scan.unresolved.append(where)
    return scan


def _schema_of(tool: Any) -> Mapping[str, Any]:
    for attr in ("parameters", "inputSchema", "input_schema"):
        value = getattr(tool, attr, None)
        if isinstance(value, Mapping):
            return value
    if isinstance(tool, Mapping):
        for key in ("inputSchema", "input_schema", "parameters"):
            if isinstance(tool.get(key), Mapping):
                return tool[key]
    return {}


async def server_tools(server: Any) -> dict[str, Mapping[str, Any]]:
    """``{tool name: input JSON schema}`` for a server or a plain mapping."""
    if isinstance(server, Mapping):
        return {str(k): (v or {}) for k, v in server.items()}
    list_tools = getattr(server, "list_tools", None)
    if list_tools is None:
        raise TypeError(
            f"{type(server).__name__} has no list_tools(); pass a {{name: schema}} mapping"
        )
    listed = list_tools()
    if inspect.isawaitable(listed):
        listed = await listed
    if isinstance(listed, Mapping):  # older fastmcp get_tools()-style dicts
        listed = list(listed.values())
    tools = getattr(listed, "tools", listed)  # a ListToolsResult
    out: dict[str, Mapping[str, Any]] = {}
    for tool in tools:
        name = tool.get("name") if isinstance(tool, Mapping) else getattr(tool, "name", None)
        if not name:
            raise TypeError(f"cannot read a tool name from {tool!r}")
        out[str(name)] = _schema_of(tool)
    return out


_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "array": (list, tuple),
    "object": (dict, Mapping),
    "null": (type(None),),
}


def _within(value: Any, schema: Mapping[str, Any]) -> bool:
    """``enum``/``const`` and numeric bounds, which pydantic emits for
    ``Literal`` and ``Field(ge=, le=, gt=, lt=)``."""
    if "enum" in schema and value not in schema["enum"]:
        return False
    if "const" in schema and value != schema["const"]:
        return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        for key, ok in (
            ("minimum", lambda b: value >= b),
            ("maximum", lambda b: value <= b),
            ("exclusiveMinimum", lambda b: value > b),
            ("exclusiveMaximum", lambda b: value < b),
        ):
            bound = schema.get(key)
            if isinstance(bound, (int, float)) and not isinstance(bound, bool) and not ok(bound):
                return False
    return True


def _matches(value: Any, schema: Mapping[str, Any]) -> bool:
    """A deliberately small check: ``type`` (or a list of them), ``enum``,
    ``const``, numeric bounds, and ``anyOf``/``oneOf`` branches. Anything else
    in the schema (string formats, nested objects) is not checked."""
    for combinator in ("anyOf", "oneOf"):
        branches = schema.get(combinator)
        if isinstance(branches, list) and branches:
            return any(_matches(value, b) for b in branches if isinstance(b, Mapping))
    if not _within(value, schema):
        return False
    declared = schema.get("type")
    if declared is None:
        return True
    types = [declared] if isinstance(declared, str) else list(declared)
    for name in types:
        allowed = _JSON_TYPES.get(name)
        if allowed is None:
            return True  # a type this check does not know: don't guess
        if name in ("integer", "number") and isinstance(value, bool):
            continue  # bool is an int subclass in Python, not in JSON
        if isinstance(value, allowed):
            return True
    return False


def check_hint(
    entry: Any,
    tools: Mapping[str, Mapping[str, Any]],
    *,
    allow_missing_required: bool = False,
) -> list[str]:
    """Problems with one ``next`` entry, as readable strings (empty = fine)."""
    if not isinstance(entry, Mapping):
        return [f"next entry is not an object: {entry!r}"]
    problems: list[str] = []
    missing_keys = {"tool", "args", "why"} - entry.keys()
    if missing_keys:
        problems.append(f"next entry lacks {sorted(missing_keys)}: {dict(entry)!r}")
    tool = entry.get("tool")
    if not isinstance(tool, str) or tool not in tools:
        return problems + [f"hint names {tool!r}, which this server does not register"]
    args = entry.get("args") or {}
    if not isinstance(args, Mapping):
        return problems + [f"hint for {tool!r} has non-object args {args!r}"]
    schema = tools[tool]
    props = schema.get("properties")
    if isinstance(props, Mapping):
        if schema.get("additionalProperties") is not True:
            for name in args:
                if name not in props:
                    problems.append(f"hint for {tool!r} passes {name!r}, not a parameter of it")
        for name, value in args.items():
            sub = props.get(name)
            if isinstance(sub, Mapping) and not _matches(value, sub):
                problems.append(
                    f"hint for {tool!r} passes {name}={value!r}, which does not match "
                    f"its schema {dict(sub)!r}"
                )
    if not allow_missing_required:
        for name in schema.get("required") or ():
            if name not in args:
                problems.append(f"hint for {tool!r} leaves out required {name!r}")
    if not isinstance(entry.get("why"), str) or not str(entry.get("why")).strip():
        problems.append(f"hint for {tool!r} does not say why")
    return problems


def check_response(
    response: Any,
    tools: Mapping[str, Mapping[str, Any]],
    *,
    allow_missing_required: bool = False,
) -> list[str]:
    """Problems with one tool response's envelope (empty = fine)."""
    if not isinstance(response, Mapping):
        return [f"response is not an object: {type(response).__name__}"]
    problems: list[str] = []
    has_next = bool(response.get("next"))
    if "error" in response:
        if response.get("done"):
            problems.append("an error response says done")
        if not isinstance(response.get("next"), list):
            problems.append("an error response has no next list (recovery hints)")
    elif has_next == bool(response.get("done")):
        problems.append("a response has exactly one of a non-empty next or done: true")
    for entry in response.get("next") or ():
        problems.extend(check_hint(entry, tools, allow_missing_required=allow_missing_required))
    log_ref = response.get("log_ref")
    if isinstance(log_ref, Mapping):
        problems.extend(
            f"log_ref: {p}"
            for p in check_hint({**log_ref, "why": "log_ref"}, tools)
        )
    return problems


def assert_response_hints(
    response: Any,
    tools: Mapping[str, Mapping[str, Any]],
    *,
    allow_missing_required: bool = False,
) -> None:
    problems = check_response(response, tools, allow_missing_required=allow_missing_required)
    if problems:
        raise AssertionError("envelope problems:\n- " + "\n- ".join(problems))


def assert_source_hints(
    scan: HintScan,
    tools: Iterable[str],
    *,
    allow_unresolved: Iterable[str] = (),
) -> None:
    """Every statically hinted tool is registered, and every unresolved hint
    is in ``allow_unresolved`` (as ``"path:line"``)."""
    known = set(tools)
    allowed = set(allow_unresolved)
    problems = [
        f"{loc}: hints {name!r}, which this server does not register"
        for name, locations in sorted(scan.tools.items())
        if name not in known
        for loc in locations
    ]
    problems += [
        f"{loc}: hint tool is not a string literal, so it can't be checked; "
        "use a literal or allow this location"
        for loc in scan.unresolved
        if str(loc) not in allowed
    ]
    if problems:
        raise AssertionError("hint problems:\n- " + "\n- ".join(problems))


def assert_job_tools_registered(
    names: JobToolNames, tools: Mapping[str, Mapping[str, Any]] | Iterable[str]
) -> None:
    """The job tools :class:`~miraasdk.mcp.jobs.JobTools` hints are registered.
    Given ``{name: schema}`` (from :func:`server_tools`), it also checks that
    each accepts the parameters the hints pass."""
    registered = tools if isinstance(tools, Mapping) else {t: {} for t in tools}
    missing = [n for n in names.all() if n not in registered]
    if missing:
        raise AssertionError(f"JobTools hints {missing}, which this server does not register")
    problems = []
    for tool, params in names.params().items():
        props = registered[tool].get("properties")
        if not isinstance(props, Mapping):
            continue  # no schema given: names only
        problems += [
            f"{tool!r} has no parameter {p!r}, which JobTools passes" for p in params if p not in props
        ]
    if problems:
        raise AssertionError("job tool problems:\n- " + "\n- ".join(problems))
