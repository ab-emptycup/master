from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone

# SQLite strftime stores UTC without tzinfo
_utcnow = lambda: datetime.now(timezone.utc).replace(tzinfo=None)

from master.db.store import Store
from master.events.bus import EventBus


@dataclass(frozen=True, slots=True)
class Diagnosis:
    task_id: str
    root_cause: str
    detail: str
    recommended_action: str


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


async def diagnose_task(
    store: Store,
    bus: EventBus,
    pool,
    task_row: dict,
    config,
) -> Diagnosis:
    task_id = task_row["id"]

    session_id = task_row.get("planner_session")
    if session_id:
        sess = await store.fetch_one(
            "SELECT pid, port FROM sessions WHERE id = ?", (session_id,),
        )
        if sess and sess["pid"] and not _pid_alive(sess["pid"]):
            return Diagnosis(
                task_id=task_id,
                root_cause="planner_crashed",
                detail=f"PID {sess['pid']} not found",
                recommended_action="retry",
            )

    recent = await store.fetch_all(
        "SELECT * FROM events WHERE task_id = ? ORDER BY id DESC LIMIT 1",
        (task_id,),
    )
    if recent:
        last_ts = recent[0]["timestamp"]
        try:
            last_dt = datetime.fromisoformat(last_ts)
            now = _utcnow()
            if (now - last_dt).total_seconds() < 300:
                return Diagnosis(
                    task_id=task_id,
                    root_cause="still_working",
                    detail=f"last event {int((now - last_dt).total_seconds())}s ago",
                    recommended_action="ignore",
                )
        except (ValueError, TypeError):
            pass

    inbox_row = await store.fetch_one(
        "SELECT id FROM inbox WHERE task_id = ? AND status = 'pending'",
        (task_id,),
    )
    if inbox_row:
        return Diagnosis(
            task_id=task_id,
            root_cause="awaiting_user",
            detail=f"inbox card {inbox_row['id']} pending",
            recommended_action="renotify",
        )

    return Diagnosis(
        task_id=task_id,
        root_cause="deadlock",
        detail="no recent events, no pending inbox",
        recommended_action="fail",
    )


async def diagnose_worker(
    store: Store,
    bus: EventBus,
    pool,
    worker_row: dict,
    config,
) -> Diagnosis:
    worker_id = worker_row["id"]
    task_id = worker_row["task_id"]
    session_id = worker_row.get("session_id")

    if session_id:
        sess = await store.fetch_one(
            "SELECT pid FROM sessions WHERE id = ?", (session_id,),
        )
        if sess and sess["pid"] and not _pid_alive(sess["pid"]):
            return Diagnosis(
                task_id=task_id,
                root_cause="session_crashed",
                detail=f"worker {worker_id} session PID dead",
                recommended_action="fail",
            )

    recent = await store.fetch_all(
        "SELECT * FROM events WHERE worker_id = ? ORDER BY id DESC LIMIT 1",
        (worker_id,),
    )
    if recent:
        last_ts = recent[0]["timestamp"]
        try:
            last_dt = datetime.fromisoformat(last_ts)
            now = _utcnow()
            if (now - last_dt).total_seconds() < 300:
                return Diagnosis(
                    task_id=task_id,
                    root_cause="still_working",
                    detail=f"worker {worker_id} last event {int((now - last_dt).total_seconds())}s ago",
                    recommended_action="ignore",
                )
        except (ValueError, TypeError):
            pass

    return Diagnosis(
        task_id=task_id,
        root_cause="worker_deadlock",
        detail=f"worker {worker_id} no recent events",
        recommended_action="fail",
    )
