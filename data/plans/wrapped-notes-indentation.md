# Fix indentation of wrapped notes in inbox card

## Status
Not implemented. `src/master/ui/inputs_panel.py:297-312` emits each notes line as one
long markup string; Textual's `Static` soft-wraps it, so continuation text lands at
column 0 instead of under the note body.

## Two defects

1. **Soft-wrap has no hanging indent.** Long notes wrap to column 0 of the panel.
2. **Explicit newlines misalign by 2 columns** in the read-only branch: first line
   starts at visible column 11 (`"    notes: "`), continuations at column 9
   (`inputs_panel.py:308-309`). The editing branch (301-303) already uses 11.

## Target rendering

```
    notes: this is a long note that
           wraps under the label
           second explicit line
```

Indent constant = 11 (`"  "` + `"▸ "`/`"  "` + `"notes: "`).

## Changes

### `src/master/ui/inputs_panel.py`

- Add module constant `NOTES_INDENT = 11` next to `CONTEXT_WRAP_WIDTH` (line 14).
- Extract width lookup used by the bullet path (lines 247-250) into
  `_panel_width(self) -> int` — `self.size.width`, fallback `self._active.size.width`,
  else 0. Reuse it in both the bullet branch and notes.
- Add `_render_notes_lines(self, qi: int) -> list[str]` replacing lines 297-312:
  - `wrap_width = max(pw - NOTES_INDENT, 20) if pw > 0 else 120 - NOTES_INDENT`
  - Split `notes_text` on `"\n"`; for each logical line
    `textwrap.wrap(logical, width=wrap_width) or [""]` — the `or [""]` preserves blank
    lines, which `textwrap.wrap` otherwise drops.
  - Flatten to visual lines. First visual line gets the label prefix
    (`"  ▸ notes: "` when editing, `"  [dim]  notes: "` otherwise); every other gets
    11 spaces (inside `[dim]` in the read-only branch).
  - Cursor `▏` appends to the **last visual line** when `self._editing_notes`, before
    the closing markup tag.
  - Empty notes: editing → `  ▸ notes: ▏`; not editing → `  [dim]  notes:[/dim]`.
- Call it from `_render_question_lines` (`lines.extend(self._render_notes_lines(qi))`).

No CSS change — `DEFAULT_CSS` (41-59) and `#inputs-pane` in `app.py` stay as-is.
`on_resize` (line 341) already re-renders, so resize picks up the new width for free.

## Testing

TDD: write the failing tests first, confirm they fail, then implement.

### `tests/test_inputs_panel.py` (add)

- `test_long_notes_wrap_with_hanging_indent` — set a 200-char note, set panel width,
  assert every notes visual line after the first starts with exactly 11 spaces and no
  line exceeds the panel width (strip Rich markup before measuring).
- `test_notes_explicit_newlines_align_with_first_line` — regression for defect 2:
  note `"first\nsecond"`, assert `second` starts at the same visible column as `first`.
- `test_notes_blank_line_preserved` — note `"a\n\nb"` renders three note rows.
- `test_editing_notes_cursor_on_last_wrapped_line` — with `_editing_notes = True` and a
  wrapping note, assert `▏` appears on the last visual line only.
- `test_empty_notes_row_unchanged` — both editing and read-only empty states.

Add a small `_visible(line: str) -> str` markup-stripping helper (regex `\[/?[a-z ]+\]`)
rather than the ad-hoc `.replace()` chain in `test_context_wraps_at_60_chars:236`.

Width in tests: set `panel._active.styles.width` is unreliable off-screen — instead
monkeypatch `_panel_width` (that is the reason for extracting it) or pass width via a
fixture that stubs `panel.size`.

### Verify
```
. .venv/bin/activate && pytest tests/test_inputs_panel.py tests/test_tui_new.py -q
ruff check src/master/ui/inputs_panel.py
master run   # visual check: type `n`, paste a long note
```

## Risks
- Notes are user text and go into Rich markup unescaped; a note containing `[` can
  break rendering. Out of scope, but `_render_notes_lines` is the right place to add
  `rich.markup.escape` later.
- `textwrap.wrap` collapses internal whitespace. Acceptable for notes.
