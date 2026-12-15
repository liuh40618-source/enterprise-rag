"""外部知识库的增删改：把"某个平台的一个库"当作可管理的实体。

与 external_kb/ 的分工：
- external_kb/ 负责**怎么从平台拉文档**（OAuth、MCP、协议细节）
- 本模块负责**拉下来之后怎么管**（登记、浏览、改内容、删干净）

数据模型：
  external_sources 一行 = 一个外部库
  (tenant_id, kb_id) 指向 knowledge_bases，所以权限 / 检索 / 上下架全部继承，
  不需要为外部库重写一套访问控制。

  外部文档靠 documents.metadata->>'source' 识别，值就是 provider
  （见 external_kb/base.py 的 to_upload）。

删除语义（重要）：
  删外部库默认只删"从外部同步来的文档"，本地上传的文档不动——
  两者可能共用一个 kb_id（用户把外部文档同步进已有知识库），
  一刀切删整个 kb 会误伤本地资料。要连 kb 一起删得显式传 purge_kb=true。
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

from .. import db
from ..config import settings

logger = logging.getLogger(__name__)


def _stored_path(document_id, filename: str) -> Path | None:
    """定位上传时落盘的原始文件。与 api/documents.py 的命名规则保持一致。"""
    directory = Path(settings.upload_dir)
    direct = directory / f"{document_id}_{Path(filename).name}"
    if direct.is_file():
        return direct
    for candidate in directory.glob(f"{document_id}_*"):
        if candidate.is_file():
            return candidate
    return None


async def _purge_files(rows) -> int:
    """删掉一批文档的磁盘原文件。返回成功删除数。

    库记录已经删了，文件删不掉只是留孤儿，不能因此让接口失败。
    """
    removed = 0
    for row in rows:
        path = _stored_path(row["id"], row["filename"])
        if path is None:
            continue
        try:
            await asyncio.to_thread(path.unlink)
            removed += 1
        except OSError as exc:
            logger.warning("删除文件失败 %s：%s", path, exc)
    return removed

PROVIDERS = {
    "feishu": "飞书知识库",
    "dingtalk": "钉钉知识库",
    "wecom": "企业微信文档",
    "generic": "自定义 MCP 知识源",
}


class ExternalLibraryError(Exception):
    """外部库操作失败（参数非法 / 不存在 / 有冲突）。"""


# ---------------------------------------------------------------- 查询


async def list_libraries(tenant_id: str = "default") -> list[dict]:
    """列出已登记的外部库，附带实际文档数与最后同步信息。"""
    rows = await db.fetch(
        """
        SELECT s.*,
               COALESCE(d.doc_count, 0)     AS doc_count,
               COALESCE(d.ready_count, 0)   AS ready_count,
               COALESCE(d.chunk_count, 0)   AS chunk_count,
               COALESCE(d.total_bytes, 0)   AS total_bytes
          FROM external_sources s
          LEFT JOIN (
                SELECT kb_id,
                       count(*)                                        AS doc_count,
                       count(*) FILTER (WHERE status = 'ready')         AS ready_count,
                       COALESCE(sum(chunk_count), 0)::int               AS chunk_count,
                       COALESCE(sum(size_bytes), 0)::bigint             AS total_bytes
                  FROM documents
                 WHERE tenant_id = $1 AND metadata ? 'source'
                 GROUP BY kb_id
               ) d ON d.kb_id = s.kb_id
         WHERE s.tenant_id = $1
         ORDER BY s.created_at DESC
        """,
        tenant_id,
    )
    return [_row_to_lib(r) for r in rows]


async def get_library(tenant_id: str, kb_id: str) -> dict:
    rows = await db.fetch(
        "SELECT * FROM external_sources WHERE tenant_id=$1 AND kb_id=$2",
        tenant_id, kb_id,
    )
    if not rows:
        raise ExternalLibraryError(f"外部知识库不存在：{kb_id}")
    return _row_to_lib(rows[0])


def _opt(row, key: str, default: Any = None) -> Any:
    """asyncpg.Record 访问不存在的列会抛 KeyError，这里统一兜住。

    get_library 走 SELECT * 没有聚合列，list_libraries 有；
    两边共用本函数，所以要能容忍列缺失。
    """
    try:
        return row[key]
    except (KeyError, IndexError):
        return default


def _row_to_lib(row) -> dict:
    provider = row["provider"]
    last_sync = row["last_sync_at"]
    created = row["created_at"]
    return {
        "kb_id": row["kb_id"],
        "provider": provider,
        "provider_label": PROVIDERS.get(provider, provider),
        "name": row["name"],
        "description": row["description"],
        "default_query": row["default_query"],
        "sync_limit": row["sync_limit"],
        "is_enabled": row["is_enabled"],
        "last_sync_at": last_sync.isoformat() if last_sync else None,
        "last_sync_count": row["last_sync_count"],
        "last_sync_status": row["last_sync_status"],
        "created_at": created.isoformat() if created else None,
        "doc_count": int(_opt(row, "doc_count", 0) or 0),
        "ready_count": int(_opt(row, "ready_count", 0) or 0),
        "chunk_count": int(_opt(row, "chunk_count", 0) or 0),
        "total_bytes": int(_opt(row, "total_bytes", 0) or 0),
    }


# ---------------------------------------------------------------- 新增


async def create_library(
    tenant_id: str,
    kb_id: str,
    provider: str,
    name: str,
    description: str = "",
    default_query: str = "",
    sync_limit: int = 50,
) -> dict:
    """登记一个外部库。同时确保 knowledge_bases 里有对应条目。

    注意：这里**不**自动授权给任何用户。新库默认谁都不能查，
    要管理员在权限矩阵里显式授权——符合 fail closed 原则。
    """
    kb_id = (kb_id or "").strip()
    name = (name or "").strip()
    if not kb_id:
        raise ExternalLibraryError("知识库 ID 不能为空")
    if not name:
        raise ExternalLibraryError("名称不能为空")
    if provider not in PROVIDERS:
        raise ExternalLibraryError(
            f"不支持的平台：{provider}，可选 {', '.join(PROVIDERS)}"
        )
    if not (1 <= int(sync_limit) <= 500):
        raise ExternalLibraryError("单次同步上限必须在 1-500 之间")

    exists = await db.fetchrow(
        "SELECT 1 FROM external_sources WHERE tenant_id=$1 AND kb_id=$2",
        tenant_id, kb_id,
    )
    if exists:
        raise ExternalLibraryError(f"知识库 {kb_id} 已绑定过外部来源，请换一个 ID")

    async with db.acquire() as conn:
        async with conn.transaction():
            # kb 可能已存在（把外部文档同步进已有知识库），存在就补名字不改配置
            await conn.execute(
                "INSERT INTO knowledge_bases (tenant_id, id, name, description) "
                "VALUES ($1,$2,$3,$4) ON CONFLICT (tenant_id, id) DO NOTHING",
                tenant_id, kb_id, name, description,
            )
            await conn.execute(
                "INSERT INTO external_sources "
                "(tenant_id, kb_id, provider, name, description, default_query, sync_limit) "
                "VALUES ($1,$2,$3,$4,$5,$6,$7)",
                tenant_id, kb_id, provider, name, description, default_query, int(sync_limit),
            )

    logger.info("外部库已登记：tenant=%s kb=%s provider=%s", tenant_id, kb_id, provider)
    return await get_library(tenant_id, kb_id)


# ---------------------------------------------------------------- 修改配置


async def update_library(
    tenant_id: str,
    kb_id: str,
    name: str | None = None,
    description: str | None = None,
    default_query: str | None = None,
    sync_limit: int | None = None,
    is_enabled: bool | None = None,
) -> dict:
    await get_library(tenant_id, kb_id)  # 不存在直接抛

    sets: list[str] = []
    args: list[Any] = [tenant_id, kb_id]
    for col, val in (
        ("name", name), ("description", description),
        ("default_query", default_query), ("sync_limit", sync_limit),
        ("is_enabled", is_enabled),
    ):
        if val is None:
            continue
        if col == "sync_limit" and not (1 <= int(val) <= 500):
            raise ExternalLibraryError("单次同步上限必须在 1-500 之间")
        if col == "name" and not str(val).strip():
            raise ExternalLibraryError("名称不能为空")
        args.append(val)
        sets.append(f"{col} = ${len(args)}")

    if sets:
        sets.append("updated_at = now()")
        await db.execute(
            f"UPDATE external_sources SET {', '.join(sets)} "
            "WHERE tenant_id=$1 AND kb_id=$2",
            *args,
        )
        # 名字变了同步改 knowledge_bases，否则两处显示不一致
        if name is not None:
            await db.execute(
                "UPDATE knowledge_bases SET name=$3 WHERE tenant_id=$1 AND id=$2",
                tenant_id, kb_id, name,
            )
    return await get_library(tenant_id, kb_id)


async def mark_synced(tenant_id: str, kb_id: str, count: int, status: str = "ok") -> None:
    await db.execute(
        "UPDATE external_sources SET last_sync_at=now(), last_sync_count=$3, "
        "last_sync_status=$4, updated_at=now() WHERE tenant_id=$1 AND kb_id=$2",
        tenant_id, kb_id, int(count), status,
    )


# ---------------------------------------------------------------- 浏览文档


async def list_documents(
    tenant_id: str, kb_id: str, limit: int = 100, offset: int = 0,
) -> dict:
    """列出该外部库下的文档。只列 metadata 带 source 的，即真正来自外部的。"""
    lib = await get_library(tenant_id, kb_id)
    provider = lib["provider"]

    rows = await db.fetch(
        """
        SELECT id, filename, status, chunk_count, size_bytes, is_enabled,
               metadata, created_at, updated_at
          FROM documents
         WHERE tenant_id=$1 AND kb_id=$2 AND metadata->>'source' = $3
         ORDER BY created_at DESC
         LIMIT $4 OFFSET $5
        """,
        tenant_id, kb_id, provider, limit, offset,
    )
    total = await db.fetchrow(
        "SELECT count(*) AS n FROM documents "
        "WHERE tenant_id=$1 AND kb_id=$2 AND metadata->>'source' = $3",
        tenant_id, kb_id, provider,
    )

    return {
        "kb_id": kb_id,
        "provider": provider,
        "total": int(total["n"]) if total else 0,
        "items": [_doc_row(r) for r in rows],
    }


def _doc_row(r) -> dict:
    meta = r["metadata"]
    if isinstance(meta, str):
        meta = json.loads(meta)
    meta = meta or {}
    return {
        "id": str(r["id"]),
        "filename": r["filename"],
        "title": meta.get("source_title") or r["filename"],
        "source_id": meta.get("source_id"),
        "source_url": meta.get("source_url"),
        "status": r["status"],
        "chunk_count": r["chunk_count"],
        "size_bytes": r["size_bytes"],
        "is_enabled": r["is_enabled"],
        "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None,
    }


# ---------------------------------------------------------------- 删除


async def delete_library(
    tenant_id: str, kb_id: str, purge_kb: bool = False,
) -> dict:
    """删外部库。

    默认只删该 provider 同步来的文档，本地文档保留。
    purge_kb=True 时连 knowledge_bases 一起删（会级联删掉 kb_permissions），
    此时该 kb 下所有文档都会删——这个分支要前端二次确认。

    返回删了多少，便于前端提示。
    """
    lib = await get_library(tenant_id, kb_id)
    provider = lib["provider"]

    async with db.acquire() as conn:
        async with conn.transaction():
            if purge_kb:
                # 删整个 kb：documents 靠 kb_id 删，chunks 靠外键级联
                deleted = await conn.fetch(
                    "DELETE FROM documents WHERE tenant_id=$1 AND kb_id=$2 "
                    "RETURNING id, filename",
                    tenant_id, kb_id,
                )
                await conn.execute(
                    "DELETE FROM knowledge_bases WHERE tenant_id=$1 AND id=$2",
                    tenant_id, kb_id,
                )
                await conn.execute(
                    "DELETE FROM external_sources WHERE tenant_id=$1 AND kb_id=$2",
                    tenant_id, kb_id,
                )
                scope = "kb"
            else:
                deleted = await conn.fetch(
                    "DELETE FROM documents "
                    "WHERE tenant_id=$1 AND kb_id=$2 AND metadata->>'source' = $3 "
                    "RETURNING id, filename",
                    tenant_id, kb_id, provider,
                )
                await conn.execute(
                    "DELETE FROM external_sources WHERE tenant_id=$1 AND kb_id=$2",
                    tenant_id, kb_id,
                )
                scope = "external_only"

    # 事务提交后再清磁盘：事务回滚时文件还在，不会出现"库里有记录但文件没了"
    files_removed = await _purge_files(deleted)

    logger.info(
        "外部库已删除：tenant=%s kb=%s provider=%s 范围=%s 文档=%d 文件=%d",
        tenant_id, kb_id, provider, scope, len(deleted), files_removed,
    )
    return {
        "kb_id": kb_id,
        "provider": provider,
        "scope": scope,
        "deleted_documents": len(deleted),
        "deleted_files": files_removed,
        "kept_kb": not purge_kb,
    }


async def delete_document(tenant_id: str, kb_id: str, document_id: str) -> dict:
    """删外部库里的某一篇文档。校验它确实属于这个外部库，防止越权删别的库。"""
    lib = await get_library(tenant_id, kb_id)
    row = await db.fetchrow(
        "SELECT id, filename, metadata FROM documents "
        "WHERE id=$1 AND tenant_id=$2 AND kb_id=$3",
        document_id, tenant_id, kb_id,
    )
    if row is None:
        raise ExternalLibraryError("文档不存在或不属于该外部知识库")
    meta = row["metadata"]
    if isinstance(meta, str):
        meta = json.loads(meta)
    if (meta or {}).get("source") != lib["provider"]:
        raise ExternalLibraryError("该文档不是从此外部来源同步的，请到文档管理里删除")

    await db.execute("DELETE FROM documents WHERE id=$1", row["id"])
    await _purge_files([row])
    return {"deleted": str(row["id"])}


# ---------------------------------------------------------------- 未登记的历史文档

async def orphan_documents(tenant_id: str = "default") -> list[dict]:
    """已被同步进来、但所属 kb 还没登记为外部库的文档。

    历史数据（005 之前同步的）会落在这里，前端提示管理员"认领"：
    把它们绑定成正式外部库，或者清理掉。
    """
    rows = await db.fetch(
        """
        SELECT DISTINCT d.kb_id, d.metadata->>'source' AS provider, count(*) AS n
          FROM documents d
          LEFT JOIN external_sources s
                 ON s.tenant_id = d.tenant_id AND s.kb_id = d.kb_id
         WHERE d.tenant_id = $1
           AND d.metadata ? 'source'
           AND s.kb_id IS NULL
         GROUP BY d.kb_id, d.metadata->>'source'
        """,
        tenant_id,
    )
    return [
        {"kb_id": r["kb_id"], "provider": r["provider"], "doc_count": int(r["n"])}
        for r in rows
    ]
