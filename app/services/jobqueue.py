"""PostgreSQL 异步任务队列。

用 SELECT ... FOR UPDATE SKIP LOCKED 实现跨进程安全的任务抢占：
任意数量的 worker 进程可以并发调用 claim()，同一任务只会被一个进程拿到。
不需要 Redis / Celery，任务持久化在数据库里，进程重启不丢。
"""

from __future__ import annotations

import logging
import socket
import os
from typing import Any

from .. import db
from ..config import settings

logger = logging.getLogger(__name__)

JOB_INGEST = "ingest"
JOB_MEMORY_EXTRACT = "memory_extract"


def default_worker_id() -> str:
    return settings.worker_id or f"{socket.gethostname()}-{os.getpid()}"


async def enqueue(
    job_type: str,
    tenant_id: str,
    payload: dict[str, Any],
    run_at: str | None = None,
) -> str:
    """投递任务，立即返回 job id。"""
    import json

    row = await db.fetchrow(
        """
        INSERT INTO async_jobs (job_type, tenant_id, payload, run_at, max_attempts)
        VALUES ($1, $2, $3::jsonb, COALESCE($4::timestamptz, now()), $5)
        RETURNING id
        """,
        job_type,
        tenant_id,
        json.dumps(payload, ensure_ascii=False),
        run_at,
        settings.job_max_attempts,
    )
    return str(row["id"])


_CLAIM_SQL = """
WITH next_job AS (
    SELECT id
    FROM async_jobs
    WHERE status = 'queued' AND run_at <= now()
    ORDER BY run_at, created_at
    FOR UPDATE SKIP LOCKED
    LIMIT 1
)
UPDATE async_jobs j
SET status = 'running', locked_at = now(), locked_by = $1, attempts = j.attempts + 1
FROM next_job
WHERE j.id = next_job.id
RETURNING j.id, j.job_type, j.tenant_id, j.payload, j.attempts, j.max_attempts
"""


async def claim(worker_id: str) -> dict[str, Any] | None:
    """原子地抢占一个待处理任务。多进程安全。"""
    import json

    row = await db.fetchrow(_CLAIM_SQL, worker_id)
    if not row:
        return None
    job = dict(row)
    # RETURNING 子句里的 jsonb 可能以文本返回，统一解码
    if isinstance(job.get("payload"), str):
        job["payload"] = json.loads(job["payload"])
    return job


async def complete(job_id: str) -> None:
    await db.execute(
        "UPDATE async_jobs SET status='done', finished_at=now(), locked_at=NULL WHERE id=$1::uuid",
        job_id,
    )


async def fail(job_id: str, error: str, retry: bool = True) -> bool:
    """标记失败。可重试则重新入队（指数退避），返回是否会重试。"""
    row = await db.fetchrow(
        """
        UPDATE async_jobs
        SET status = CASE WHEN $2 AND attempts < max_attempts THEN 'queued' ELSE 'failed' END,
            run_at = CASE WHEN $2 AND attempts < max_attempts
                          THEN now() + (attempts || ' seconds')::interval ELSE run_at END,
            last_error = $3,
            locked_at = NULL,
            finished_at = CASE WHEN $2 AND attempts < max_attempts THEN NULL ELSE now() END
        WHERE id = $1::uuid
        RETURNING status
        """,
        job_id,
        retry,
        error[:1000],
    )
    return bool(row and row["status"] == "queued")


async def job_status(job_id: str) -> dict[str, Any] | None:
    row = await db.fetchrow(
        "SELECT id, status, attempts, last_error, created_at, finished_at FROM async_jobs WHERE id=$1::uuid",
        job_id,
    )
    return dict(row) if row else None


async def wait_job(job_id: str, timeout: float = 180.0, poll: float = 0.3) -> dict[str, Any]:
    """同步等待任务终态（用于 wait=true 的上传）。"""
    import asyncio

    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        status = await job_status(job_id)
        if status and status["status"] in ("done", "failed"):
            return status
        await asyncio.sleep(poll)
    return {"id": job_id, "status": "timeout", "last_error": "等待任务完成超时"}


async def cleanup_old_jobs(days: int = 7) -> int:
    result = await db.execute(
        "DELETE FROM async_jobs WHERE finished_at < now() - $1::interval",
        f"{days} days",
    )
    return int(result.split()[-1]) if result else 0
