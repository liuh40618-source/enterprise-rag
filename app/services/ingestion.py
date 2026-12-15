"""上传摄取管线：解析 → 分块 → 向量化 → 入库。

上传接口只写 documents 记录 + 投递 async_jobs 任务，立即返回。
实际处理由独立 worker 进程从 PostgreSQL 队列抢占执行，
支持任意数量 worker 并发，进程重启任务不丢。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .. import db
from ..config import settings
from ..parsers import parse_document
from . import jobqueue
from .chunking import build_chunks
from .embeddings import embed_texts

logger = logging.getLogger(__name__)


@dataclass
class UploadedDoc:
    filename: str
    content_type: str | None
    data: bytes
    metadata: dict = field(default_factory=dict)


def save_upload_to_disk(document_id: uuid.UUID, filename: str, data: bytes) -> Path | None:
    """把原始文件落盘，队列 payload 只存路径，避免大文件进 JSONB。"""
    try:
        directory = Path(settings.upload_dir)
        directory.mkdir(parents=True, exist_ok=True)
        safe_name = Path(filename).name
        path = directory / f"{document_id}_{safe_name}"
        path.write_bytes(data)
        return path
    except OSError as exc:
        logger.warning("原始文件落盘失败（不影响入库）: %s", exc)
        return None


async def submit_uploads(
    docs: list[UploadedDoc], tenant_id: str, metadata: dict | None = None, wait: bool = False,
    kb_id: str = "default",
) -> list[dict]:
    """接收上传，写 documents 记录并投递队列。"""
    results: list[dict] = []
    kb_id = kb_id or "default"
    for doc in docs:
        if not doc.data:
            raise ValueError(f"文件 {doc.filename} 内容为空")
        digest = hashlib.sha256(doc.data).hexdigest()

        # 去重范围包含 kb_id：同一份文件允许分别进入不同知识库
        existing = await db.fetchrow(
            "SELECT id, status, chunk_count FROM documents "
            "WHERE tenant_id=$1 AND sha256=$2 AND kb_id=$3",
            tenant_id,
            digest,
            kb_id,
        )
        if existing and existing["status"] == "ready":
            results.append(
                {
                    "document_id": existing["id"],
                    "status": "ready",
                    "duplicated": True,
                    "message": "相同文件已存在，跳过重复入库",
                }
            )
            continue

        doc_id = existing["id"] if existing else uuid.uuid4()
        if existing:
            await db.execute(
                "UPDATE documents SET status='pending', error=NULL, filename=$2 WHERE id=$1",
                doc_id,
                doc.filename,
            )
            await db.execute("DELETE FROM chunks WHERE document_id=$1", doc_id)
        else:
            await db.execute(
                """
                INSERT INTO documents
                    (id, tenant_id, kb_id, filename, content_type, size_bytes, sha256, metadata)
                VALUES ($1, $2, $7, $3, $4, $5, $6, $8::jsonb)
                """,
                doc_id,
                tenant_id,
                doc.filename,
                doc.content_type,
                len(doc.data),
                digest,
                kb_id,
                # 合并全局 metadata 与每个文档自带的 metadata（外部知识源靠它记录来源）
                {**(metadata or {}), **(doc.metadata or {})},
            )

        path = await asyncio.to_thread(save_upload_to_disk, doc_id, doc.filename, doc.data)
        if path is None:
            # 落盘失败时退回把内容塞进 payload（小文件可行）
            import base64
            data_ref = {"data_b64": base64.b64encode(doc.data).decode("ascii")}
        else:
            data_ref = {"file_path": str(path)}

        job_id = await jobqueue.enqueue(
            jobqueue.JOB_INGEST,
            tenant_id,
            {
                "document_id": str(doc_id),
                "filename": doc.filename,
                "content_type": doc.content_type,
                "tenant_id": tenant_id,
                "kb_id": kb_id,
                "metadata": metadata or {},
                **data_ref,
            },
        )
        results.append(
            {
                "document_id": doc_id,
                "status": "pending",
                "duplicated": False,
                "message": "已入队，等待 worker 摄取",
                "job_id": job_id,
            }
        )

    if wait:
        jobs = [r for r in results if r.get("job_id")]
        await asyncio.gather(
            *(jobqueue.wait_job(r["job_id"]) for r in jobs)
        )
        for result in jobs:
            doc_id = result["document_id"]
            row = await db.fetchrow(
                "SELECT status, chunk_count, error FROM documents WHERE id=$1", doc_id
            )
            result["status"] = row["status"] if row else "failed"
            result["chunk_count"] = row["chunk_count"] if row else 0
            result["message"] = (
                f"已入库 {row['chunk_count']} 个分块"
                if row and row["status"] == "ready"
                else f"摄取失败：{row['error'] if row else '未知错误'}"
            )
            result.pop("job_id", None)

    for result in results:
        result.pop("job_id", None)
    return results


async def _chunk_vectors(document_id: uuid.UUID, tenant_id: str, chunks: list[dict], replace: bool) -> list[str]:
    """仅复用同文档、同模型、原文完全相同的分块。"""
    cached = {}
    if replace:
        rows = await db.fetch(
            """SELECT content, embedding::text AS vector FROM chunks
               WHERE document_id=$1 AND tenant_id=$2 AND metadata->>'_embedding_model'=$3""",
            document_id, tenant_id, settings.embedding_model,
        )
        cached = {r["content"]: r["vector"] for r in rows}
    missing = list(dict.fromkeys(c["content"] for c in chunks if c["content"] not in cached))
    for i in range(0, len(missing), 32):
        batch = missing[i:i + 32]
        vectors = await embed_texts(batch)
        for text, vector in zip(batch, vectors, strict=True):
            cached[text] = db.vector_literal(vector)
    return [cached[c["content"]] for c in chunks]


async def process_ingest_job(payload: dict) -> None:
    """worker 调用：真正执行摄取。跨进程安全。"""
    import base64

    document_id = uuid.UUID(payload["document_id"])
    filename = payload["filename"]
    tenant_id = payload["tenant_id"]

    await db.execute(
        "UPDATE documents SET status='processing', error=NULL WHERE id=$1",
        document_id,
    )

    # 读取文件内容：优先落盘路径，退回 payload base64
    if payload.get("file_path"):
        data = await asyncio.to_thread(Path(payload["file_path"]).read_bytes)
    elif payload.get("data_b64"):
        data = base64.b64decode(payload["data_b64"])
    else:
        raise RuntimeError("任务 payload 缺少文件内容")

    sections = await asyncio.to_thread(parse_document, filename, payload.get("content_type"), data)
    chunk_dicts = await asyncio.to_thread(build_chunks, sections)
    if not chunk_dicts:
        raise RuntimeError("文档分块结果为空")

    logger.info("[worker %s] 文档 %s 分块 %d 个，开始生成向量", payload.get("worker_id", "?"), filename, len(chunk_dicts))
    replace = bool(payload.get("replace"))
    vectors = await _chunk_vectors(document_id, tenant_id, chunk_dicts, replace)

    # 分块继承所属文档的 kb_id，避免靠调用方在 payload 里到处传
    doc_row = await db.fetchrow(
        "SELECT kb_id, metadata FROM documents WHERE id=$1 AND tenant_id=$2", document_id, tenant_id
    )
    if not doc_row:
        raise RuntimeError("摄取文档不存在")
    doc_kb_id = doc_row["kb_id"] or "default"
    meta = doc_row["metadata"] or {}
    if isinstance(meta, str):
        meta = json.loads(meta)
    inherited = {k: v for k, v in meta.items() if k not in ("page", "ocr", "sheet", "row", "_legacy")}

    rows: list[tuple] = []
    for idx, (chunk, vector) in enumerate(zip(chunk_dicts, vectors, strict=True)):
        rows.append(
            (
                uuid.uuid4(),
                document_id,
                tenant_id,
                doc_kb_id,
                idx,
                chunk["content"],
                chunk["metadata"].get("char_count", len(chunk["content"])),
                {**inherited, **chunk["metadata"], "_embedding_model": settings.embedding_model},
                vector,
            )
        )

    # 修改已入库文档时先清掉旧分块，否则 ON CONFLICT DO NOTHING 会让旧内容继续被检索到
    async with db.acquire() as conn:
        async with conn.transaction():
            if replace:
                await conn.execute("DELETE FROM chunks WHERE document_id=$1", document_id)
            await conn.executemany(
                """
                INSERT INTO chunks
                    (id, document_id, tenant_id, kb_id, ordinal, content, char_count, metadata, embedding)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9::vector)
                ON CONFLICT (document_id, ordinal) DO NOTHING
                """,
                rows,
            )
            await conn.execute(
                "UPDATE documents SET status='ready', chunk_count=$2, error=NULL WHERE id=$1",
                document_id,
                len(rows),
            )
    logger.info("[worker %s] 文档 %s 入库完成，%d 分块可检索", payload.get("worker_id", "?"), filename, len(rows))
