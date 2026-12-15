"""操作幂等：相同 key 的重复请求只执行一次。

典型场景：
- 外部平台 webhook 重试
- 前端网络抖动导致上传/同步点两次
- worker 崩溃后任务重放

实现：DB 表 + 唯一键竞争。
不用进程内 dict——多 worker 场景下必须共享状态。
"""

from __future__ import annotations

import json
import logging
from typing import Any, Callable, Awaitable

from .. import db

logger = logging.getLogger(__name__)


class DuplicateRequest(Exception):
    """相同 idempotency_key 已经处理过。"""

    def __init__(self, previous_result: Any = None) -> None:
        self.previous_result = previous_result
        super().__init__("重复请求")


async def ensure_table() -> None:
    """幂等表由 008 迁移创建，这里保留兼容检查入口。"""
    await db.execute("""
        CREATE TABLE IF NOT EXISTS idempotency_keys (
            key        TEXT        PRIMARY KEY,
            tenant_id  TEXT        NOT NULL DEFAULT 'default',
            operation  TEXT        NOT NULL,
            result     JSONB,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)


async def once(
    key: str,
    operation: str,
    handler: Callable[[], Awaitable[Any]],
    tenant_id: str = "default",
    ttl_hours: int = 24,
) -> Any:
    """执行 handler 一次。相同 key 重复调用返回上次结果。

    并发安全：靠主键冲突判断谁先抢到。抢到的执行 handler，
    没抢到的等待一小会儿再读结果（简单轮询，最多 5 秒）。
    """
    import asyncio

    # 已处理过直接返回
    row = await db.fetchrow(
        "SELECT result FROM idempotency_keys WHERE key=$1 AND created_at > now() - $2::interval",
        key, f"{ttl_hours} hours",
    )
    if row is not None:
        raise DuplicateRequest(row["result"])

    claimed = await db.execute(
        """
        INSERT INTO idempotency_keys (key, tenant_id, operation)
        VALUES ($1, $2, $3)
        ON CONFLICT (key) DO NOTHING
        """,
        key, tenant_id, operation,
    )
    if claimed == "INSERT 0 0":
        # 别人正在处理，短暂等待后取结果
        for _ in range(25):
            await asyncio.sleep(0.2)
            row = await db.fetchrow("SELECT result FROM idempotency_keys WHERE key=$1", key)
            if row and row["result"] is not None:
                raise DuplicateRequest(row["result"])
        raise DuplicateRequest(None)

    try:
        result = await handler()
    except Exception:
        # 处理失败要释放 key，否则重试永远被当成重复
        await db.execute("DELETE FROM idempotency_keys WHERE key=$1", key)
        raise

    await db.execute(
        "UPDATE idempotency_keys SET result=$2::jsonb WHERE key=$1",
        key, result if isinstance(result, (dict, list)) else {"value": str(result)},
    )
    return result


def _json(value: Any) -> Any:
    return value
