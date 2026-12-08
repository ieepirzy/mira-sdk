# miraasdk.mcp: shared helpers for Mira MCP servers

**Status:** implemented
**Decisions:** Loimi decision-record 2050bd98 (the `next`/`done` envelope, and
this module as its home; supersedes 3f394b5e) and 39fce171 (long-running MCP
tools use the async job pattern).

`miraasdk.mcp` is the third face of this package, next to `telemetry` and
`driver`. It works with fastmcp and with the `mcp` SDK's `MCPServer` alike.
Importing it loads neither `miraasdk.driver` nor `miraasdk.telemetry`, nor an
HTTP client (a test enforces this). The `[mcp]` extra adds no dependencies of
its own; the package's core dependencies (the OpenTelemetry SDK and exporter)
are still installed with it, but `import miraasdk.mcp` does not load them.
Install it with `pip install 'miraasdk[mcp]'`.

| Module | What it is for |
|---|---|
| `miraasdk.mcp.envelope` | `hint`, `respond`, `error`: the `next`/`done` envelope |
| `miraasdk.mcp.jobs` | `JobTools`: start / status / wait / log / cancel bodies over a `JobStore` |
| `miraasdk.mcp.contract` | contract-test helpers: every hinted tool exists, with arguments it accepts |
| `miraasdk.mcp.testing` | `MemoryJobStore`, an in-memory store for tests only |

## The envelope

A multi-step tool says what the calling model should do next, in its own
output:

```python
from miraasdk.mcp import error, hint, respond

return respond(
    {"stack": name, "revision": rev},
    next=[hint("get_deploy_status", "The rollout runs in the background.", stack=name)],
)
return respond({"stack": name}, done=True)
return error(
    "No stack called 'web' on vps1.",
    code="stack_not_found",
    next=[hint("list_stacks", "See which stacks exist.", endpoint="vps1")],
)
```

The rules, enforced by the builders:

- A successful response has either `next` (at least one hint) or `done: true`,
  never both and never neither.
- An error response has `error: {message, code}` and a `next` list (recovery
  hints, possibly empty), and never `done`.
- `next`, `done` and `error` are reserved: a payload that uses them is refused.
- Hints are derived from the call's actual state, so they carry real ids.
- Hints name only this server's own tools. A hint that names another server's
  tool reads as injection to a client that rightly treats tool output as data.
  The contract test below checks this.
- Hints are guidance. Whatever must hold is still enforced by the tool the hint
  names.

## The async job pattern

Any tool whose work can take more than about 30 seconds starts a job and
returns within a second. The deadlines that actually apply to our servers are
the Cloudflare edge (~100 s to first byte) for cluster hosts, nginx's 60 s
default for VPS services behind Nginx Proxy Manager, and Claude Code's 60 s
first-byte floor for HTTP servers (audit report 0b27e3ff).

`JobTools` provides the tool bodies. The service registers the tools in its own
framework and passes the authenticated caller:

```python
from miraasdk.mcp import JobTools

jobs = JobTools(store)  # store: this service's JobStore

@mcp.tool(annotations={"destructiveHint": True, "idempotentHint": False})
async def start_redeploy(stack: str, idempotency_key: str | None = None) -> dict:
    """Redeploy a stack. Returns at once with a job_id; follow it with job_wait.
    Pass an idempotency_key: retrying with the same key returns the same job."""
    return await jobs.start(
        "redeploy",
        request={"stack": stack},            # what identifies the work
        caller=current_caller(),             # keys and reads are scoped to it
        idempotency_key=idempotency_key,
        require_key=True,                    # not safe to run twice
        launch=enqueue_redeploy,             # hand the new job to a worker
    )

@mcp.tool(annotations={"readOnlyHint": True})
async def job_status(job_id: str) -> dict:
    return await jobs.status(job_id, caller=current_caller())

@mcp.tool(annotations={"readOnlyHint": True})
async def job_wait(job_id: str, max_seconds: int = 45) -> dict:
    return await jobs.wait(job_id, max_seconds, caller=current_caller())

@mcp.tool(annotations={"readOnlyHint": True})
async def job_log(job_id: str, offset: int = 0) -> dict:
    return await jobs.log(job_id, offset, caller=current_caller())

@mcp.tool()
async def job_cancel(job_id: str) -> dict:
    return await jobs.cancel(job_id, caller=current_caller())
```

If the job tools are registered under other names or with other parameter
names, pass them in `JobToolNames`, so that hints and `log_ref` point at the
real tools. An existing tool can be reused: harava's `get_job(job_id,
wait_seconds)`, whose `wait_seconds` allows at most 40, serves as both status
and wait with `JobTools(store, names=JobToolNames(status="get_job",
wait="get_job", max_seconds_param="wait_seconds", ...), max_wait_seconds=40)`.
`max_wait_seconds` must fit the wait tool's own bound, or every wait hint is
uncallable; the contract check compares hinted values with the tool's
`minimum`/`maximum`, so it catches a mismatch.

What the helper guarantees:

| Property | How |
|---|---|
| Idempotent start | `(caller, idempotency_key)` returns the existing job (`reused: true`). The same key with a different `(op, request)` is refused with `idempotency_conflict`. `require_key=True` refuses a call without a key. `request` must be plain JSON. |
| Bounded status | state, `exit_code`, `failure`, `elapsed_seconds`, `heartbeat_at`, the last 20 log lines (each cut to 400 characters; `log_tail_truncated` says whether anything was dropped or cut), `result` for a terminal job, and `log_ref`. |
| Full log by reference | `job_log(job_id, offset)` in pages of up to 16,000 characters (64,000 maximum), with `next_offset`. |
| Bounded wait | `job_wait` blocks at most `max_wait_seconds` (45 s by default; a setting outside 1-50 s is refused). It says `max_seconds_capped_to` when it capped the request, and refuses a negative or non-finite `max_seconds`. It polls `get` with backoff, or uses the store's `wait_for_change` in slices of at most 2 s, re-reading the job after each, so a lost notification costs at most one slice. |
| Cancel | requests cancellation; the store or worker stops the job. A job that is already finished, or finishes during the call, is reported as `cancel: "already finished"`. |
| Envelope | start and non-terminal states hint `job_wait` with the real `job_id`; terminal states say `done: true`. |
| Caller isolation | a job belongs to the caller that started it; anyone else gets `job_not_found`, the same answer as for a job that does not exist. |
| Launch failures | if `launch` raises for a new job, the job is marked failed with a fixed message (the exception is logged, never returned: it can carry DSNs or tokens). `mark_failed` only moves a job that is still queued, so a launch that raised after its hand-off succeeded cannot fail a job a worker already claimed, and a worker that claims it later finds it failed and stops. If a *relaunch* raises, the job is left as it is (an earlier launch may still be on its way); the next retry or the reaper settles it. |
| Interrupted launches | if the call is cancelled during `launch`, or the server dies before it, the job stays queued with no `launched_at`, and the next start with the same key launches it. |
| Retries return the outcome | a retry with the same key returns the same job, also when it failed. New work, including another attempt after a failure, takes a new key. |

There are two ways to hand a job to a worker:

- **The row is the queue** (preferred): pass no `launch`. The worker picks up
  queued rows itself (`SELECT ... WHERE state = 'queued' FOR UPDATE SKIP LOCKED`),
  so nothing is lost between inserting the job and starting it.
- **`launch`**: a callback that enqueues the job (or `asyncio.create_task` for an
  in-process worker) and returns at once; it runs inside the tool call and must
  never do the work itself. It can run more than once for one job (an
  interrupted launch is relaunched, and two concurrent retries can both launch
  before either is recorded), so the worker must claim the job atomically,
  `UPDATE mcp_job SET state = 'running', started_at = now() WHERE job_id = :job_id
  AND state = 'queued' RETURNING *`, and stop if no row comes back.

Whichever way it is launched, the worker guards every later update of the job
with `AND state = 'running'` (its heartbeats, its log of the outcome, and its
final `UPDATE ... SET state = 'succeeded'`), so it never overwrites a job the
reaper has failed or a cancellation has settled.

What stays with the service: the worker that runs the job, writes its log,
updates `heartbeat_at` and honours `cancel_requested`; a reaper (below);
authentication (who `caller` is); and the store.

### Implementing `JobStore`

Job data belongs to the service, so each service implements the protocol over
its own database. `create` must be atomic on `(caller, idempotency_key)`: use a
unique constraint, not a read-then-insert, because two retries can arrive at
the same moment. A reference schema for Postgres:

```sql
CREATE TABLE mcp_job (
    job_id           text PRIMARY KEY,
    op               text NOT NULL,
    state            text NOT NULL CHECK (state IN
                         ('queued', 'running', 'succeeded', 'failed', 'cancelled')),
    created_at       timestamptz NOT NULL,
    started_at       timestamptz,
    finished_at      timestamptz,
    exit_code        integer,
    error            text,
    caller           text NOT NULL DEFAULT '',   -- '' for a single-tenant server
    idempotency_key  text,
    request_hash     text,
    cancel_requested boolean NOT NULL DEFAULT false,
    result           jsonb,
    launched_at      timestamptz,
    heartbeat_at     timestamptz
);
-- NULL keys are distinct in a unique index, so calls without a key never collide.
CREATE UNIQUE INDEX mcp_job_idempotency ON mcp_job (caller, idempotency_key);

CREATE TABLE mcp_job_log (
    job_id  text NOT NULL REFERENCES mcp_job (job_id) ON DELETE CASCADE,
    seq     bigint GENERATED ALWAYS AS IDENTITY,
    line    text NOT NULL,
    PRIMARY KEY (job_id, seq)
);
```

`caller` is `NOT NULL DEFAULT ''` because Postgres treats NULLs as distinct in a
unique index: with a nullable `caller`, two key-carrying calls from a
single-tenant server would never collide. Store `None` as `''`; `JobTools`
treats `None` and `''` as the same caller, so the store need not map it back.
Do not use `NULLS NOT DISTINCT` on this index instead: it would also make
every call without a key collide with the first one.

The statements, with bind parameters:

```sql
-- create: insert, or return the existing job for this caller and key
-- (JobTools passes caller=None for a single-tenant server: store it as '')
INSERT INTO mcp_job (job_id, op, state, created_at, caller, idempotency_key, request_hash)
VALUES (:job_id, :op, 'queued', :created_at, coalesce(:caller, ''), :idempotency_key, :request_hash)
ON CONFLICT (caller, idempotency_key) DO NOTHING
RETURNING *;
-- no row returned: the key exists, so read it
SELECT * FROM mcp_job
WHERE caller = coalesce(:caller, '') AND idempotency_key = :idempotency_key;

-- log_tail
SELECT line FROM (
    SELECT seq, line FROM mcp_job_log WHERE job_id = :job_id ORDER BY seq DESC LIMIT :lines
) t ORDER BY seq;

-- request_cancel: a queued job is cancelled outright, a running one is flagged
UPDATE mcp_job
SET cancel_requested = true,
    state = CASE WHEN state = 'queued' THEN 'cancelled' ELSE state END,
    finished_at = CASE WHEN state = 'queued' THEN now() ELSE finished_at END
WHERE job_id = :job_id AND state IN ('queued', 'running')
RETURNING *;

-- mark_launched
UPDATE mcp_job SET launched_at = now() WHERE job_id = :job_id AND launched_at IS NULL;

-- mark_failed: only a job no worker has claimed yet
UPDATE mcp_job SET state = 'failed', error = :error, finished_at = now()
WHERE job_id = :job_id AND state = 'queued'
RETURNING *;
```

`request_cancel` returns no row for a job that is already terminal; `JobTools`
then re-reads the job and reports it as finished.

For `read_log`, a line-based log can use the `seq` of the last line returned as
the offset (`WHERE seq > :offset ORDER BY seq`), stopping once the page passes
`limit` characters. A page that is not `eof` must advance, so it always holds
at least one line, even one longer than `limit`; `JobTools` raises rather than
hint the same offset forever. Offsets only need to be monotonic, with 0 as the
start. Paging by `seq` assumes one writer per job: identity values are taken at
insert, not commit, so with concurrent writers a reader can page past a line
that commits late. Keep one writer per job (the worker), or page by commit
order. A service
that already keeps its job state elsewhere (harava's `job` table, savy's
queue) implements the protocol over that instead of adding these tables.

Durability is the point: a job in an in-memory dict, or known only by a PID,
is lost when the server restarts, and its status stops answering.
`MemoryJobStore` is for tests only.

Durable state also outlives a worker that dies mid-job: its row says `running`
forever, and every `job_wait` hints waiting again. **A reaper is required.**
The worker updates `heartbeat_at` while it runs (every few seconds), and a
periodic task fails jobs whose worker has gone quiet, and launched jobs that no
worker ever claimed:

```sql
UPDATE mcp_job
SET state = 'failed', finished_at = now(),
    error = 'The worker stopped responding; the job was abandoned.'
WHERE (state = 'running' AND coalesce(heartbeat_at, started_at) < now() - interval '2 minutes')
   OR (state = 'queued' AND launched_at < now() - interval '10 minutes');
-- With `launch`, also jobs whose launch never landed (no retry came to relaunch them).
-- Not with the row-is-the-queue pattern, where launched_at stays NULL for every job.
UPDATE mcp_job
SET state = 'failed', finished_at = now(),
    error = 'The job could not be started; the server logged why.'
WHERE state = 'queued' AND launched_at IS NULL AND created_at < now() - interval '10 minutes';
```

Pick the intervals from the job's real heartbeat cadence and queue latency. The
worker's `AND state = 'running'` guard (above) is what keeps a slow but alive
worker from overwriting the reaper's verdict.

## The contract test

Decision 2050bd98 requires a test that checks every hinted tool exists. Add
both checks to the service's own suite:

```python
from miraasdk.mcp.contract import (
    assert_job_tools_registered, assert_response_hints, assert_source_hints,
    scan_hints, server_tools,
)

async def test_every_hinted_tool_exists():
    tools = await server_tools(server)             # FastMCP, MCPServer, or {name: schema}
    assert_source_hints(scan_hints("src/myservice"), tools)
    assert_job_tools_registered(jobs.names, tools)

async def test_start_response_hints_are_callable():
    tools = await server_tools(server)
    assert_response_hints(await start_redeploy("web", idempotency_key="k"), tools)
```

- `scan_hints` reads the source with an AST walk and collects every
  `hint("tool", ...)` and `Hint(tool="tool", ...)`, including code paths no
  test exercises. A tool name that is not a string literal is reported, since
  nothing can check it; allow such a location explicitly with
  `allow_unresolved=["path:line"]`.
- `assert_response_hints` checks a real response: each hinted tool is
  registered, its arguments are parameters of that tool, required parameters
  are present (`allow_missing_required=True` for a hint that asks the model to
  fill one in), value types match the input schema, and the response is
  exactly one of `next` or `done`.
