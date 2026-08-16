from __future__ import annotations

import json
from typing import Any

from master.db.store import Store


async def list_tasks(store: Store) -> list[dict[str, Any]]:
    rows = await store.fetch_all(
        "SELECT id, project, status, kind, summary, created_at, updated_at "
        "FROM tasks ORDER BY created_at"
    )
    return [dict(r) for r in rows]


async def stream_events(store: Store, limit: int = 100) -> list[dict[str, Any]]:
    rows = await store.fetch_all(
        "SELECT id, timestamp, type, task_id, worker_id, project, data "
        "FROM events ORDER BY id LIMIT ?",
        (limit,),
    )
    result = []
    for r in rows:
        d = dict(r)
        if d.get("data"):
            d["data"] = json.loads(d["data"])
        result.append(d)
    return result


async def task_history(
    store: Store, project: str | None = None
) -> list[dict[str, Any]]:
    if project:
        rows = await store.fetch_all(
            "SELECT id, project, status, kind, summary, created_at, updated_at "
            "FROM tasks WHERE project = ? ORDER BY created_at",
            (project,),
        )
    else:
        rows = await store.fetch_all(
            "SELECT id, project, status, kind, summary, created_at, updated_at "
            "FROM tasks ORDER BY created_at"
        )
    return [dict(r) for r in rows]


async def audit_events(
    store: Store,
    types: list[str] | None = None,
    task_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []

    if types:
        placeholders = ",".join("?" for _ in types)
        clauses.append(f"type IN ({placeholders})")
        params.extend(types)

    if task_id:
        clauses.append("task_id = ?")
        params.append(task_id)

    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit)

    rows = await store.fetch_all(
        f"SELECT id, timestamp, type, task_id, worker_id, project, data "
        f"FROM events{where} ORDER BY id LIMIT ?",
        tuple(params),
    )
    result = []
    for r in rows:
        d = dict(r)
        if d.get("data"):
            d["data"] = json.loads(d["data"])
        result.append(d)
    return result


async def list_experiences(
    store: Store,
    project: str | None = None,
    role: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []

    if project:
        clauses.append("project = ?")
        params.append(project)
    if role:
        clauses.append("role = ?")
        params.append(role)

    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = await store.fetch_all(
        f"SELECT id, project, role, category, content, source_task_id, created_at "
        f"FROM experiences{where} ORDER BY created_at",
        tuple(params),
    )
    return [dict(r) for r in rows]


async def hygiene_report(store: Store) -> dict[str, Any]:
    sessions = await store.fetch_all(
        "SELECT status, COUNT(*) as count FROM sessions GROUP BY status"
    )
    tasks = await store.fetch_all(
        "SELECT status, COUNT(*) as count FROM tasks GROUP BY status"
    )
    workers = await store.fetch_all(
        "SELECT status, COUNT(*) as count FROM workers GROUP BY status"
    )
    inbox = await store.fetch_all(
        "SELECT status, COUNT(*) as count FROM inbox GROUP BY status"
    )
    events_total = await store.fetch_val("SELECT COUNT(*) FROM events")
    return {
        "sessions": {r["status"]: r["count"] for r in sessions},
        "tasks": {r["status"]: r["count"] for r in tasks},
        "workers": {r["status"]: r["count"] for r in workers},
        "inbox": {r["status"]: r["count"] for r in inbox},
        "events_total": events_total or 0,
    }


async def list_learnings(
    store: Store, confirmed_only: bool = True
) -> list[dict[str, Any]]:
    if confirmed_only:
        rows = await store.fetch_all(
            "SELECT id, project, role, content, confirmed, source_experience_ids, created_at "
            "FROM learnings WHERE confirmed = 1 ORDER BY created_at"
        )
    else:
        rows = await store.fetch_all(
            "SELECT id, project, role, content, confirmed, source_experience_ids, created_at "
            "FROM learnings ORDER BY created_at"
        )
    return [dict(r) for r in rows]
