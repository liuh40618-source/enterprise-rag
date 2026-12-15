"""实时看板数据：给 WebSocket 推送用的轻量统计。

与 admin.overview 的区别：这里只取几个计数，不查图表/列表，
避免每 3 秒对库做重查询。所有查询都按 tenant_id 过滤。
"""

from __future__ import annotations

from typing import Any

from .. import db


async def system_stats(tenant_id: str) -> dict[str, Any]:
    """一次查询拿齐系统状态计数。"""
    row = await db.fetchrow(
        """
        SELECT
          (SELECT count(*) FROM documents WHERE tenant_id = $1)                       AS documents,
          (SELECT count(*) FROM documents WHERE tenant_id = $1 AND status = 'ready')  AS ready,
          (SELECT count(*) FROM documents WHERE tenant_id = $1 AND status = 'failed') AS failed,
          (SELECT count(*) FROM chunks WHERE tenant_id = $1)                          AS chunks,
          (SELECT count(*) FROM conversations WHERE tenant_id = $1)                   AS conversations,
          (SELECT count(*) FROM async_jobs WHERE tenant_id = $1 AND status = 'queued')   AS queued,
          (SELECT count(*) FROM async_jobs WHERE tenant_id = $1 AND status = 'running')  AS running,
          (SELECT count(*) FROM async_jobs WHERE tenant_id = $1 AND status = 'failed')   AS job_failed
        """,
        tenant_id,
    )
    return {k: int(row[k]) for k in row.keys()} if row else {}


async def recent_jobs(tenant_id: str, limit: int = 6) -> list[dict[str, Any]]:
    """最近摄取任务及其状态，供前端显示处理进度。"""
    rows = await db.fetch(
        """
        SELECT id, job_type, status, attempts, created_at, finished_at
        FROM async_jobs WHERE tenant_id = $1
        ORDER BY created_at DESC LIMIT $2
        """,
        tenant_id, limit,
    )
    out = []
    for r in rows:
        out.append({
            "id": str(r["id"]),
            "job_type": r["job_type"],
            "status": r["status"],
            "attempts": int(r["attempts"]),
            "created_at": r["created_at"].isoformat(timespec="seconds") if r["created_at"] else None,
            "finished_at": r["finished_at"].isoformat(timespec="seconds") if r["finished_at"] else None,
        })
    return out
