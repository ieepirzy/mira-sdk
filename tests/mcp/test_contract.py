from __future__ import annotations

import json
import subprocess
import sys
import textwrap

import pytest

from miraasdk.mcp import JobToolNames, JobTools, hint, respond
from miraasdk.mcp.contract import (
    assert_job_tools_registered,
    assert_response_hints,
    assert_source_hints,
    check_response,
    scan_hints,
    server_tools,
)
from miraasdk.mcp.testing import MemoryJobStore

TOOLS = {
    "get_job": {
        "type": "object",
        "properties": {
            "job_id": {"type": "string"},
            "wait_seconds": {"type": "integer"},
            "label": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        },
        "required": ["job_id"],
    },
    "list_jobs": {"type": "object", "properties": {}},
}


def test_a_good_response_has_no_problems():
    resp = respond({}, next=[hint("get_job", "Check it.", job_id="j1", wait_seconds=10)])
    assert check_response(resp, TOOLS) == []


@pytest.mark.parametrize(
    ("entry", "fragment"),
    [
        ({"tool": "deploy_everything", "args": {}, "why": "x"}, "does not register"),
        ({"tool": "get_job", "args": {"jobid": "j1", "job_id": "j"}, "why": "x"}, "'jobid', not a parameter"),
        ({"tool": "get_job", "args": {}, "why": "x"}, "leaves out required 'job_id'"),
        ({"tool": "get_job", "args": {"job_id": 5}, "why": "x"}, "does not match"),
        ({"tool": "get_job", "args": {"job_id": "j", "wait_seconds": True}, "why": "x"}, "does not match"),
        ({"tool": "get_job", "args": {"job_id": "j"}, "why": " "}, "does not say why"),
        ({"tool": "get_job", "args": {"job_id": "j"}}, "lacks ['why']"),
    ],
    ids=["unknown-tool", "wrong-arg-name", "missing-required", "wrong-type", "bool-is-not-int", "no-why", "missing-key"],
)
def test_bad_hints_are_reported(entry, fragment):
    problems = check_response({"next": [entry]}, TOOLS)
    assert any(fragment in p for p in problems), problems


@pytest.mark.parametrize(
    ("schema", "value", "ok"),
    [
        ({"type": "integer", "maximum": 40}, 45, False),
        ({"type": "integer", "maximum": 40}, 40, True),
        ({"type": "integer", "minimum": 0}, -1, False),
        ({"type": "number", "exclusiveMaximum": 1}, 1, False),
        ({"type": "number", "exclusiveMinimum": 0}, 0.1, True),
        ({"enum": ["a", "b"]}, "c", False),
        ({"const": "a"}, "a", True),
        ({"anyOf": [{"type": "integer", "maximum": 5}, {"type": "null"}]}, 6, False),
    ],
)
def test_bounds_and_enums_are_checked(schema, value, ok):
    tools = {"t": {"properties": {"x": schema}}}
    problems = check_response({"next": [{"tool": "t", "args": {"x": value}, "why": "w"}]}, tools)
    assert (problems == []) is ok, problems


async def test_a_wait_hint_above_the_wait_tools_bound_is_caught():
    """Reusing a get_job(wait_seconds<=40) as the wait tool needs max_wait_seconds=40."""
    tools = {
        "get_job": {
            "properties": {
                "job_id": {"type": "string"},
                "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 40},
            },
            "required": ["job_id"],
        },
        "job_log": {"properties": {"job_id": {}, "offset": {}}},
        "cancel_job": {"properties": {"job_id": {}}},
    }
    names = JobToolNames(status="get_job", wait="get_job", log="job_log", cancel="cancel_job",
                         max_seconds_param="wait_seconds")
    too_long = await JobTools(MemoryJobStore(), names=names).start(
        "crawl", request={}, caller=None, idempotency_key=None)
    with pytest.raises(AssertionError, match="wait_seconds=45"):
        assert_response_hints(too_long, tools)
    fits = await JobTools(MemoryJobStore(), names=names, max_wait_seconds=40).start(
        "crawl", request={}, caller=None, idempotency_key=None)
    assert_response_hints(fits, tools)


def test_anyof_null_accepts_none():
    resp = {"next": [{"tool": "get_job", "args": {"job_id": "j", "label": None}, "why": "x"}]}
    assert check_response(resp, TOOLS) == []


def test_missing_required_can_be_allowed_for_hints_the_model_completes():
    resp = {"next": [{"tool": "get_job", "args": {}, "why": "Pass the job you mean."}]}
    assert check_response(resp, TOOLS, allow_missing_required=True) == []


@pytest.mark.parametrize(
    "resp",
    [{}, {"done": True, "next": [{"tool": "list_jobs", "args": {}, "why": "x"}]}, {"error": {"message": "x"}, "done": True}],
    ids=["neither", "both", "error-done"],
)
def test_envelope_shape_violations_are_reported(resp):
    assert check_response(resp, TOOLS)


def test_assert_response_hints_raises_with_every_problem():
    with pytest.raises(AssertionError, match="nope"):
        assert_response_hints({"next": [{"tool": "nope", "args": {}, "why": "x"}]}, TOOLS)


def test_scan_finds_literal_hints_and_flags_dynamic_ones(tmp_path):
    src = tmp_path / "server.py"
    src.write_text(
        textwrap.dedent(
            """
            from miraasdk.mcp import Hint, hint
            from miraasdk.mcp.envelope import hint as h
            import miraasdk.mcp as m

            def a(job_id):
                return [
                    hint("get_job", "why", job_id=job_id),
                    m.hint("list_jobs", "why"),
                    Hint(tool="get_job", why="why"),
                    hint(NAME, "why"),
                    h("get_job", "aliased", job_id=job_id),
                ]
            """
        )
    )
    scan = scan_hints(tmp_path)
    assert set(scan.tools) == {"get_job", "list_jobs"}
    assert len(scan.tools["get_job"]) == 3
    assert [loc.line for loc in scan.unresolved] == [11]

    with pytest.raises(AssertionError, match="not a string literal"):
        assert_source_hints(scan, TOOLS)
    assert_source_hints(scan, TOOLS, allow_unresolved=[f"{src}:11"])
    with pytest.raises(AssertionError, match="'list_jobs', which this server does not register"):
        assert_source_hints(scan, ["get_job"], allow_unresolved=[f"{src}:11"])


def test_job_tool_parameters_are_checked_when_schemas_are_given():
    schemas = {
        "job_status": {"properties": {"job_id": {}}},
        "job_wait": {"properties": {"job_id": {}, "wait_seconds": {}}},
        "job_log": {"properties": {"job_id": {}, "offset": {}}},
        "job_cancel": {"properties": {"job_id": {}}},
    }
    with pytest.raises(AssertionError, match="'job_wait' has no parameter 'max_seconds'"):
        assert_job_tools_registered(JobToolNames(), schemas)
    assert_job_tools_registered(JobToolNames(max_seconds_param="wait_seconds"), schemas)


def test_job_tool_names_must_be_registered():
    assert_job_tools_registered(JobToolNames(), ["job_status", "job_wait", "job_log", "job_cancel"])
    with pytest.raises(AssertionError, match="job_cancel"):
        assert_job_tools_registered(JobToolNames(), ["job_status", "job_wait", "job_log"])


async def test_server_tools_accepts_a_mapping():
    assert await server_tools(TOOLS) == TOOLS


def _register_job_tools(tool, tools: JobTools) -> None:
    """How a service wires JobTools into its framework; identical for both."""

    @tool()
    async def start_deploy(stack: str, idempotency_key: str | None = None) -> dict:
        return await tools.start(
            "deploy", request={"stack": stack}, caller=None, idempotency_key=idempotency_key
        )

    @tool()
    async def job_status(job_id: str) -> dict:
        return await tools.status(job_id, caller=None)

    @tool()
    async def job_wait(job_id: str, max_seconds: int = 45) -> dict:
        return await tools.wait(job_id, max_seconds, caller=None)

    @tool()
    async def job_log(job_id: str, offset: int = 0) -> dict:
        return await tools.log(job_id, offset, caller=None)

    @tool()
    async def job_cancel(job_id: str) -> dict:
        return await tools.cancel(job_id, caller=None)


async def _exercise(server, call) -> None:
    registered = await server_tools(server)
    assert_job_tools_registered(JobToolNames(), registered)
    started = await call("start_deploy", {"stack": "web", "idempotency_key": "k"})
    assert_response_hints(started, registered)
    for name, args in [
        ("job_status", {"job_id": started["job_id"]}),
        ("job_log", {"job_id": started["job_id"]}),
        ("job_cancel", {"job_id": started["job_id"]}),
    ]:
        assert_response_hints(await call(name, args), registered)


async def test_with_a_real_mcp_sdk_server():
    mcpserver = pytest.importorskip("mcp.server.mcpserver")
    server = mcpserver.MCPServer("contract-test")
    _register_job_tools(server.tool, JobTools(MemoryJobStore()))

    async def call(name, args):
        # A bare `dict` return has no output schema, so the SDK sends it as
        # JSON text content, which is what the client receives too.
        result = await server.call_tool(name, args)
        assert not result.is_error, result
        return json.loads(result.content[0].text)

    await _exercise(server, call)


async def test_with_a_real_fastmcp_server():
    fastmcp = pytest.importorskip("fastmcp")
    server = fastmcp.FastMCP("contract-test")
    _register_job_tools(server.tool, JobTools(MemoryJobStore()))

    async def call(name, args):
        async with fastmcp.Client(server) as client:
            return (await client.call_tool(name, args)).structured_content

    await _exercise(server, call)


FORBIDDEN_FOR_MCP = (
    "miraasdk.driver",
    "miraasdk.telemetry",
    "opentelemetry",
    "httpx",
    "requests",
    "urllib3",
    "aiohttp",
    "http.client",
    "urllib.request",
)


def test_importing_miraasdk_mcp_pulls_in_no_other_face_and_no_http_client():
    code = (
        "import sys, miraasdk.mcp, miraasdk.mcp.contract, miraasdk.mcp.testing; "
        f"bad = sorted(m for m in sys.modules if m.startswith({FORBIDDEN_FOR_MCP!r})); "
        "print(','.join(bad))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == ""


def test_the_top_level_telemetry_exports_still_work():
    code = (
        "from miraasdk import ExportStats, MiraTelemetry; import miraasdk; "
        "assert {'MiraTelemetry', 'ExportStats', 'telemetry'} <= set(dir(miraasdk)); "
        "print(miraasdk.__version__)"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip()


def test_the_telemetry_submodule_is_reachable_as_an_attribute():
    code = "import miraasdk; print(miraasdk.telemetry.MiraTelemetry.__name__)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "MiraTelemetry"
