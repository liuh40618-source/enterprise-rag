"""PostgreSQL 连接池与向量检索工具。

使用 asyncpg 直接执行 SQL，避免 ORM 在向量类型上的额外开销。
"""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Sequence

import asyncpg

from .config import settings

logger = logging.getLogger(__name__)

_pool: asyncpg.Pool | None = None


async def init_db() -> None:
    global _pool
    if _pool is not None:
        return

    async def _init_conn(conn: asyncpg.Connection) -> None:
        # 每次连接都设置 HNSW 查询精度
        await conn.execute(f"SET hnsw.ef_search = {int(settings.hnsw_ef_search)}")
        # jsonb 直接映射为 Python dict，避免业务层反复 json.loads
        await conn.set_type_codec(
            "jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog"
        )

    _pool = await asyncpg.create_pool(
        dsn=settings.dsn,
        min_size=settings.db_pool_min,
        max_size=settings.db_pool_max,
        init=_init_conn,
        command_timeout=60,
    )
    logger.info("PostgreSQL 连接池已建立")


async def close_db() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None
        logger.info("PostgreSQL 连接池已关闭")


def get_pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError("数据库尚未初始化，请在 lifespan 中调用 init_db()")
    return _pool


@asynccontextmanager
async def acquire() -> AsyncIterator[asyncpg.Connection]:
    async with get_pool().acquire() as conn:
        yield conn


async def fetch(query: str, *args: Any) -> list[asyncpg.Record]:
    async with acquire() as conn:
        return await conn.fetch(query, *args)


async def fetchrow(query: str, *args: Any) -> asyncpg.Record | None:
    async with acquire() as conn:
        return await conn.fetchrow(query, *args)


async def execute(query: str, *args: Any) -> str:
    async with acquire() as conn:
        return await conn.execute(query, *args)


def vector_literal(embedding: Sequence[float]) -> str:
    """把 Python 浮点列表转成 pgvector 的文本字面量，配合 SQL 中的 $n::vector 使用。"""
    return "[" + ",".join(f"{float(x):.7g}" for x in embedding) + "]"
