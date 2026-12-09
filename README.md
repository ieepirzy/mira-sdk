# miraasdk

[![CI](https://github.com/ieepirzy/mira-sdk/actions/workflows/ci.yml/badge.svg)](https://github.com/ieepirzy/mira-sdk/actions/workflows/ci.yml)
[![PyPI version](https://img.shields.io/pypi/v/miraasdk)](https://pypi.org/project/miraasdk/)
[![Python versions](https://img.shields.io/pypi/pyversions/miraasdk)](https://pypi.org/project/miraasdk/)

Client SDK for agent processes in the Mira ecosystem (MiraRun/MiraGen). Ships two deliberately separated faces (see `docs/architecture.md` for why they must never share a process), plus shared helpers for MCP servers:

- **`miraasdk.telemetry`** — run-scoped OTLP telemetry export, correlated with the run/routine/agent identity a Mira-orchestrated process already has. For embedding in any ordinary service.
- **`miraasdk.driver`** — a standalone, privileged, read-only infrastructure observer: bounded Docker discovery (list/inspect/logs/stats), host metrics with OpenTelemetry semantic-convention names, poll-based container death/OOM detection with post-mortem log tails, and a report loop (`mira-driver`) that publishes to MiraRun's reported-target endpoint (ADR-022) and/or movingfirm-admin's infra collector.
- **`miraasdk.mcp`** — shared helpers for our MCP servers: the `next`/`done` envelope that multi-step tools return, the async job pattern for long-running tools (start / status / wait / log / cancel over a durable store each service owns), and contract-test helpers that check every hinted tool exists. Dependency-free; works with fastmcp and the `mcp` SDK alike. See `docs/mcp.md`.

## Install

```bash
pip install miraasdk            # telemetry only
pip install 'miraasdk[driver]'  # + the driver toolkit (httpx)
pip install 'miraasdk[mcp]'     # + MCP server helpers (no extra dependencies)
```

## Quickstart

```python
from miraasdk import MiraTelemetry

telemetry = MiraTelemetry(
    endpoint="https://mira.example/otlp/v1/traces",
    run_id=run_id,
    routine_id=routine_id,
    routine_revision_id=routine_revision_id,
    agent_id=agent_id,
    token=run_credential,  # same run-scoped credential used for MCP auth
)

with telemetry.span("resource.query", **{"mira.resource.uri": target_uri}):
    ...  # do the thing; exceptions are recorded on the span and re-raised

telemetry.shutdown()  # once, at process exit
```

## The driver as a process

```bash
MIRA_DRIVER_TARGET_REFERENCE=vps1 \
MIRA_DRIVER_ADMIN_COLLECTOR_URL=http://10.8.0.4:6767/api/ops/infra/collector \
MIRA_DRIVER_ADMIN_COLLECTOR_TOKEN=... \
mira-driver
```

Configuration is env vars only, documented in `miraasdk/driver/process.py`. The reference deployment — a read-only Docker socket proxy plus the driver, as one Compose stack — lives in `deploy/`; the production runbook for registering it as a Portainer git-backed stack is `docs/deployment.md`. As designed, the socket proxy is the single privileged component, and it doubles as MiraRun's direct-pull endpoint on WireGuard-reachable hosts. As a library, the same pieces compose explicitly: `DriverRunner(DockerDriver(...), [MirarunReportSink(...), AdminCollectorSink(...)], ...)`.

## MCP server helpers

```python
from miraasdk.mcp import JobTools, hint, respond

jobs = JobTools(store)  # your service's JobStore over its own database

@mcp.tool()
async def start_redeploy(stack: str, idempotency_key: str | None = None) -> dict:
    return await jobs.start("redeploy", request={"stack": stack}, caller=caller(),
                            idempotency_key=idempotency_key, require_key=True,
                            launch=enqueue)
# job_status / job_wait / job_log / job_cancel call jobs.status/wait/log/cancel.

return respond({"stack": name}, next=[hint("get_stack", "Check the result.", name=name)])
```

`docs/mcp.md` has the rules, a reference Postgres schema for the job store, and the contract test every service adds.

`import miraasdk` no longer imports `miraasdk.telemetry` eagerly: `MiraTelemetry`, `ExportStats` and `miraasdk.telemetry` load on first access, so that an MCP server importing `miraasdk.mcp` (or the driver process) does not load the OpenTelemetry SDK. `from miraasdk import MiraTelemetry` works as before.

## Design

- **Non-blocking by construction.** Spans are queued and exported on a background thread (`BatchSpanProcessor`); this module never wires a synchronous exporter. A telemetry backend being down must not fail or stall the operation that emitted the span.
- **Identity set once.** `run_id`/`agent_id`/`routine_id`/`routine_revision_id`/`service.*`/`deployment.environment` are OTel *resource* attributes — set once at construction, present on every span this instance emits. Attaching them per-span instead is the mistake that breaks filtering and aggregation once there's a real backend behind the endpoint.
- **OTLP, not a vendor SDK.** `endpoint` is a plain OTLP/HTTP traces endpoint. This package has no opinion on what's behind it — an OTel Collector, a vendor backend, or a bare receiver during development.
- **`export_stats` for observability, not a promise of completeness.** It counts export batches that reached the exporter and failed — the actionable half of "did my telemetry get out." Queue-overflow drops (a producer outpacing the export thread) are logged by OpenTelemetry's own `opentelemetry.sdk.trace.export` logger, not duplicated here.

## Development

```bash
pip install -e ".[dev]"
pytest
```

## Releasing

Publishing to PyPI happens on GitHub Release (Trusted Publishing / OIDC — no token stored in this repo). Bump `version` in `pyproject.toml`, merge, then cut a GitHub Release; `.github/workflows/release.yml` builds and publishes.
