# Branch Context: feature/voice-turn-composer

**Task:** Master orchestrator reliability, intelligence, and UX improvements

**Status:** Plan phases 1-6 implemented and committed. Routing works with ephemeral sessions and per-role model config. E2e tests pass against live master. Several new items identified but not yet implemented.

**Decisions:**
- `/clear` resets router + clears stream; `/clearq` replaces `/clear-tasks`
- Ephemeral session per routing request (no accumulated context)
- Text JSON parsing for router (OpenCode structured output hangs with some models)
- Per-role model config via `[models]` in master.toml, passed per-prompt not per-process
- Router snapshot pruned: drops dead workers, limits old tasks, filters error events
- Last 20 stream lines included in routing prompt as `recent_stream`
- Voice `explicit_send = true` disables silence-based auto-submit; commit phrases: `that's it`, `send it`, `send`, `over`
- `gpt-5.6-luna` too weak for routing — using `gpt-5.6-sol` for router
- Startup hangs when `review_terminal_retained_artifacts` calls the manager LLM — retained artifacts were cleared manually

**Files changed:**
- `src/master/harness/router.py` — ephemeral sessions, pruned snapshot, text parsing
- `src/master/config.py` — ModelConfig, VoiceConfig.explicit_send
- `src/master/harness/acp.py`, `session.py`, `manager.py` — model param wired through
- `src/master/core/loop.py` — /clear, /clearq, recent_stream, voice explicit_send, routing error msgs
- `src/master/ui/tui.py` — flicker fix, /clearq binding
- `src/master/voice/capture.py` — END_PHRASE: added `send`, `over`
- `tests/test_e2e_live.py` — 11 live e2e tests
- `CLAUDE.md` — project documentation

**Open issues (not yet implemented):**
1. Review bottleneck — manager review after worker completion blocks everything. Need separate reviewer agent/worker so manager stays free.
2. Manager should never block — all LLM-heavy work (review, integration) should be delegated.
3. Save streams under `data/streams/` instead of current location.
4. `data/` folder should be fully `.gitignored`.
5. Worktrees for managed projects should go under `projects/` directory.
6. `vv` voice toggle sometimes types literally instead of toggling — timing/race condition in TextArea change handler.

**Next:**
1. Design and implement reviewer agent (separate from manager) for parallelized code review
2. Restructure data directory layout (streams, worktrees under projects/)
3. Fix `vv` toggle race condition in AdaptiveComposer
4. Fix startup hang on retained artifact review (add timeout or defer to background)
5. Consider adding `reviewer` to `[models]` config
