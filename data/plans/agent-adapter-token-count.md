# AgentAdapter token count

Not implemented. The queue's token indicator has never rendered a number for any
task in the live DB (34 tasks, 0 with input tokens).

## Why it is broken

Four independent breaks, all on the live `backend = "claude"` path:

1. `AgentAdapter._input_tokens` / `_output_tokens` are write-only. Nothing reads
   them; the class has no getter and no `Store` reference.
2. `tasks.input_tokens` / `output_tokens` are written by exactly one call site —
   `SessionPool.send` — which only runs on the `acp` backend. `master.toml` sets
   `planner = "claude"`, `worker = "claude"`.
3. `_refresh_task_queue` filters out `done/failed/cancelled`, so the `is_terminal`
   branch of `_render_task_line` (the only reader of `output_tokens`) is
   unreachable. The queue always reads `input_tokens`.
4. No backend overrides `AgentBackend.get_input_tokens`, so the base `return 0`
   applies even on the `acp` path. `input_tokens` has never been non-zero.

This is a regression. `ClaudeAgentBackend` (deleted in `bcb7ea1`) had the getters
and sat behind `SessionPool`. `023a014` copied the counters into `AgentAdapter`
but dropped the getters and the pool.

## Decisions

- **Adapters report, the role persists.** Adapters stay storage-free; `Agent`
  already owns `_store` and `task.id`.
- **Flush per phase, not per message.** `ClaudeSDKClient` emits one `ResultMessage`
  per `_query`, so per-message granularity does not exist. Five to six DB writes
  per task.
- **Deltas, not absolutes.** `SessionAdapter` returns `(0, 0)` because the pool
  writes directly; an absolute `SET` would zero out those writes.
- **Cache reads excluded from the displayed number.** Cache reads run ~10x the
  real input volume at ~0.1x cost, which would turn the indicator into noise.
  Counted separately, unused for now.
- **Display `input + output` for every status.** Removes the unreachable branch
  and makes the number correct if history views ever render.
- **Out of scope:** `get_input_tokens` on the `acp` path. Not the configured
  backend. Leave the base `return 0`.

## Files

### `src/master/adapters/base.py`

Add to `ModelAdapter`, next to `shutdown`:

```python
def tokens(self) -> tuple[int, int]:
    """Cumulative (input, output) tokens for this task. Override if tracked."""
    return (0, 0)
```

### `src/master/adapters/agent.py`

- Add `self._cache_read_tokens = 0` in `__init__`.
- In `_query`, stop folding `cache_read_input_tokens` into `_input_tokens`;
  accumulate it into `_cache_read_tokens` instead.
- Handle non-dict `usage`: the SDK may return an object. Replace the
  `isinstance(usage, dict)` guard with a small `_usage_get(usage, key)` helper
  that tries `.get()` then `getattr()`. The current guard silently drops all
  usage if the SDK returns a dataclass.
- Override `tokens()` returning `(self._input_tokens, self._output_tokens)`.

### `src/master/adapters/api.py`

- Add `self._input_tokens = 0`, `self._output_tokens = 0` in `__init__`.
- In `_call`, accumulate `response.usage.input_tokens` / `.output_tokens`.
- Override `tokens()`.

### `src/master/roles/agent.py`

- Add `self._tokens_flushed = (0, 0)` in `__init__`.
- Add `_flush_tokens(adapter, task_id)`: read `adapter.tokens()`, write the delta
  since the last flush, then advance `_tokens_flushed` only once the write lands
  so a transient store error is retried rather than dropped. The whole body is
  wrapped in `except Exception` — token telemetry must never fail a task.
- Rename the existing `_run_phases` body to `_walk_phases`, and make `_run_phases`
  a thin wrapper that calls it in a `try` and flushes in a `finally`. That covers
  early returns and exceptions without reindenting the phase loop.
- Also flush at the end of each `for phase in phases` iteration, so the queue
  number moves between phases rather than only at the end.

### `src/master/app.py`

In `_render_task_line`, replace the `is_terminal` branch:

```python
token_count = row.get("input_tokens", 0) + row.get("output_tokens", 0)
```

Delete the now-unused `is_terminal` local. `_format_tokens` is unchanged —
`0` still renders as `""`.

## Testing

TDD: each test below fails before its change lands.

### `tests/test_agent_adapter.py` (extend)

- `test_query_accumulates_usage` — fake client yields a `ResultMessage` with
  `usage` dict; `tokens()` returns `(input, output)`.
- `test_cache_reads_excluded_from_input` — usage with
  `cache_read_input_tokens=50_000, input_tokens=1_000`; `tokens()[0] == 1_000`.
- `test_usage_accumulates_across_phases` — two `_query` calls sum.
- `test_usage_object_not_dict` — usage as a simple object with attributes is
  still counted. Guards the `isinstance` bug.
- `test_base_adapter_reports_zero` — `SessionAdapter.tokens() == (0, 0)`.

### `tests/test_token_persistence.py` (new)

Real `Store` on `tmp_path`, stub adapter whose `tokens()` returns a scripted
sequence, `Agent._run_phases` driven directly.

- `test_phase_flush_writes_delta` — after explore, row has the phase-1 numbers.
- `test_second_phase_adds_delta_not_absolute` — after design, row equals the
  cumulative total, not double-counted.
- `test_zero_report_does_not_write` — `acp`-style `(0, 0)` adapter leaves
  pool-written values untouched.
- `test_failed_task_still_records_tokens` — adapter raises mid-phase; row is
  non-zero.

### `tests/test_token_display.py` (extend)

- `test_active_task_shows_input_plus_output` — row `(12_000, 3_000)` renders
  ` [15.0K]`.
- `test_zero_tokens_renders_nothing` — row `(0, 0)` has no bracket suffix.
- Existing pool tests unchanged.

### Verification

`pytest`, `ruff check .`, then `master run` and confirm a live task's queue row
grows a dim `[N]` suffix after its first phase.

The venv's editable install points at `/Users/ab/work/master/src`, so tests in a
worktree must run as `PYTHONPATH=$PWD/src python3 -m pytest` or they exercise the
main repo instead.

## Risk

`ResultMessage.usage` is typed `dict[str, Any] | None` in the installed SDK, so
the dict path is the live one; `_usage_get` also covers the attribute form in
case a future version changes it. If both miss, `tokens()` stays `(0, 0)` and
the indicator stays blank — same as today, no regression.
