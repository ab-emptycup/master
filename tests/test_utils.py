"""Tests for core utilities."""
from __future__ import annotations
import pytest
from master.core.entities import WorkerBrief


def _brief(wid: str, files: tuple[str, ...] = ()) -> WorkerBrief:
    return WorkerBrief(worker_id=wid, task_id="t1", summary=wid, files=files)


def test_no_overlap_all_parallel():
    from master.core.utils import partition_by_conflict
    briefs = [_brief("w0", ("a.py",)), _brief("w1", ("b.py",))]
    par, ser = partition_by_conflict(briefs)
    assert len(par) == 2
    assert len(ser) == 0


def test_overlap_goes_serial():
    from master.core.utils import partition_by_conflict
    briefs = [_brief("w0", ("a.py",)), _brief("w1", ("a.py",))]
    par, ser = partition_by_conflict(briefs)
    assert len(par) == 1
    assert len(ser) == 1


def test_no_files_is_parallel():
    from master.core.utils import partition_by_conflict
    briefs = [_brief("w0"), _brief("w1")]
    par, ser = partition_by_conflict(briefs)
    assert len(par) == 2
    assert len(ser) == 0


def test_empty_briefs():
    from master.core.utils import partition_by_conflict
    par, ser = partition_by_conflict([])
    assert par == []
    assert ser == []
