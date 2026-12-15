from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import uuid
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status

from .. import db
from ..config import settings
from ..schemas import DocumentContentOut, DocumentOut, UpdateDocumentContent
from ..services import ingestion, jobqueue
from .admin import audit_context, optional_admin

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/documents", tags=["文档管理"])

# 管理端写操作：上传/修改/上下架/删除都要带管理端 token（本地调试可放开）
Guarded = Depends(optional_admin)

# 只有纯文本格式可在线编辑；PDF/DOCX 等二进制格式只能查看
EDITABLE_SUFFIXES = {
    ".md", ".markdown", ".txt", ".text", ".html", ".htm", ".csv",
    ".json", ".yaml", ".yml", ".toml", ".ini", ".xml", ".log",
    ".py", ".js", ".ts", ".jsx", ".tsx", ".css", ".sql",
}
ALLOWED_UPLOAD_SUFFIXES = EDITABLE_SUFFIXES | {
    ".pdf", ".docx", ".doc", ".xlsx", ".pptx", ".png", ".jpg", ".jpeg",
}


def _validate_upload(filename: str, data: bytes) -> None:
    suffix = Path(filename).suffix.lower()
    if suffix not in ALLOWED_UPLOAD_SUFFIXES:
        raise HTTPException(status_code=400, detail=f"不支持的文件类型：{suffix or '无扩展名'}")
    if len(data) > settings.max_upload_bytes:
        raise HTTPException(status_code=413, detail="文件超过大小上限")


def _clean_metadata(meta: dict) -> dict:
    """上传接口不接受客户端伪造外部来源标记。"""
    return {k: v for k, v in meta.items() if not k.startswith("source") and not k.startswith("_")}


async def _ensure_kb(tenant_id: str, kb_id: str) -> None:
    if not kb_id or kb_id == "default":
        return
    row = await db.fetchrow(
        "SELECT 1 FROM knowledge_bases WHERE tenant_id=$1 AND id=$2", tenant_id, kb_id
    )
    if row is None:
        raise HTTPException(status_code=404, detail="目标知识库不存在")


@router.post("/upload", status_code=status.HTTP_202_ACCEPTED)
async def upload_documents(
    files: Annotated[list[UploadFile], File(description="支持 PDF / DOCX / XLSX / PPTX / 图片 / 文本，可多选")],
    tenant_id: Annotated[str, Form()] = "default",
    kb_id: Annotated[str, Form(description="目标知识库 id")] = "default",
    metadata: Annotated[str, Form(description="JSON 字符串，会附加到每个文档")] = "{}",
    wait: Annotated[bool, Form(description="true=同步等待入库完成，false=后台异步")] = False,
    _: bool = Guarded,
) -> list[dict]:
    """上传文档。默认异步：接口立即返回，后台 worker 完成解析/向量化/入库。"""
    try:
        parsed = json.loads(metadata)
        if not isinstance(parsed, dict):
            raise ValueError("metadata 必须是 JSON 对象")
        meta = _clean_metadata(parsed)
    except (json.JSONDecodeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"metadata 格式错误：{exc}") from exc
    await _ensure_kb(tenant_id, kb_id)

    docs: list[ingestion.UploadedDoc] = []
    for file in files:
        if not file.filename:
            raise HTTPException(status_code=400, detail="存在没有文件名的上传项")
        data = await file.read()
        _validate_upload(file.filename, data)
        docs.append(
            ingestion.UploadedDoc(
                filename=file.filename,
                content_type=file.content_type,
                data=data,
                metadata=meta,
            )
        )

    results = await ingestion.submit_uploads(docs, tenant_id, meta, wait=wait, kb_id=kb_id)
    return results


@router.get("", response_model=list[DocumentOut])
async def list_documents(
    tenant_id: str = "default",
    kb_id: str | None = None,
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> list[DocumentOut]:
    sql = "SELECT * FROM documents WHERE tenant_id = $1"
    args: list = [tenant_id]
    if kb_id is not None:
        args.append(kb_id)
        sql += " AND kb_id = $2"
    if status_filter:
        args.append(status_filter)
        sql += f" AND status = ${len(args)}"
    sql += " ORDER BY created_at DESC LIMIT $%d OFFSET $%d" % (len(args) + 1, len(args) + 2)
    args.extend([limit, offset])
    rows = await db.fetch(sql, *args)
    return [_to_document_out(r) for r in rows]


@router.get("/stats/summary")
async def stats(tenant_id: str = "default") -> dict:
    row = await db.fetchrow("SELECT * FROM v_knowledge_stats WHERE tenant_id = $1", tenant_id)
    if row is None:
        return {
            "tenant_id": tenant_id,
            "document_count": 0,
            "ready_count": 0,
            "failed_count": 0,
            "chunk_count": 0,
            "total_bytes": 0,
        }
    return dict(row)


@router.get("/{document_id}", response_model=DocumentOut)
async def get_document(document_id: uuid.UUID, tenant_id: str = "default") -> DocumentOut:
    row = await db.fetchrow(
        "SELECT * FROM documents WHERE id = $1 AND tenant_id = $2", document_id, tenant_id
    )
    if row is None:
        raise HTTPException(status_code=404, detail="文档不存在")
    return _to_document_out(row)


@router.get("/{document_id}/content", response_model=DocumentContentOut)
async def get_document_content(document_id: uuid.UUID, tenant_id: str = "default") -> DocumentContentOut:
    """读取已上传文件的原文。二进制格式也能读，但会拒绝以文本方式展示。"""
    row = await db.fetchrow(
        "SELECT * FROM documents WHERE id=$1 AND tenant_id=$2", document_id, tenant_id
    )
    if row is None:
        raise HTTPException(status_code=404, detail="文档不存在")

    suffix = Path(row["filename"]).suffix.lower()
    editable = suffix in EDITABLE_SUFFIXES
    reason = None
    if not editable:
        reason = f"{suffix or '无扩展名'} 是二进制/非文本格式，只能查看元数据，不能在线修改"

    # 二进制格式（PDF/DOCX）直接返回只读标记，不尝试按文本解码
    if not editable:
        return DocumentContentOut(
            document_id=document_id,
            tenant_id=tenant_id,
            filename=row["filename"],
            content="",
            editable=False,
            editable_reason=reason,
            sha256=row["sha256"],
            size_bytes=row["size_bytes"],
        )

    path = _stored_path(document_id, row["filename"])
    if path is None:
        raise HTTPException(status_code=404, detail="原始文件不可用（旧版本上传的内容未落盘）")
    data = await asyncio.to_thread(path.read_bytes)
    text = _decode_text(data, row["filename"])

    return DocumentContentOut(
        document_id=document_id,
        tenant_id=tenant_id,
        filename=row["filename"],
        content=text,
        editable=True,
        editable_reason=None,
        sha256=row["sha256"],
        size_bytes=row["size_bytes"],
    )


@router.put("/{document_id}/content")
async def update_document_content(
    document_id: uuid.UUID, body: UpdateDocumentContent, _: bool = Guarded,
) -> dict:
    """保存修改并重新入库。前端必须先弹出确认框，这里只负责校验与执行。"""
    row = await db.fetchrow(
        "SELECT * FROM documents WHERE id=$1 AND tenant_id=$2", document_id, body.tenant_id
    )
    if row is None:
        raise HTTPException(status_code=404, detail="文档不存在")

    suffix = Path(row["filename"]).suffix.lower()
    if suffix not in EDITABLE_SUFFIXES:
        raise HTTPException(status_code=400, detail="该格式不支持在线修改，请重新上传新版本")

    if body.expected_sha256 and row["sha256"] != body.expected_sha256:
        raise HTTPException(status_code=409, detail="文件已被他人修改，请关闭后重新打开再编辑")

    path = _stored_path(document_id, row["filename"])
    if path is None:
        raise HTTPException(status_code=404, detail="原始文件不可用，无法保存修改")

    data = body.content.encode("utf-8")
    new_sha = hashlib.sha256(data).hexdigest()
    dup = await db.fetchrow(
        "SELECT id FROM documents WHERE tenant_id=$1 AND sha256=$2 AND id<>$3",
        body.tenant_id, new_sha, document_id,
    )
    if dup is not None:
        raise HTTPException(status_code=409, detail="修改后的内容与同租户下另一份文档完全相同")

    # 原子落盘，避免中途失败留下半截文件
    tmp = path.with_name(path.name + ".tmp")
    await asyncio.to_thread(tmp.write_bytes, data)
    await asyncio.to_thread(os.replace, tmp, path)

    await db.execute(
        "UPDATE documents SET sha256=$2, size_bytes=$3, status='pending', error=NULL, updated_at=now() "
        "WHERE id=$1",
        document_id, new_sha, len(data),
    )

    meta = row["metadata"]
    if isinstance(meta, str):
        meta = json.loads(meta)
    job_id = await jobqueue.enqueue(
        jobqueue.JOB_INGEST,
        body.tenant_id,
        {
            "document_id": str(document_id),
            "filename": row["filename"],
            "content_type": row["content_type"],
            "tenant_id": body.tenant_id,
            "metadata": meta or {},
            "file_path": str(path),
            "replace": True,  # 关键：清掉旧分块，否则旧内容仍会被检索到
        },
    )
    await jobqueue.wait_job(job_id)

    updated = await db.fetchrow("SELECT * FROM documents WHERE id=$1", document_id)
    return {
        "document": _to_document_out(updated),
        "message": f"已保存并重新入库，当前 {updated['chunk_count']} 个分块",
    }


@router.put("/{document_id}/enabled")
async def set_document_enabled(
    document_id: uuid.UUID,
    enabled: bool = Query(description="true=上架，false=下架（下架后不再被任何检索召回）"),
    tenant_id: str = "default",
    _: bool = Guarded,
) -> dict:
    """文档级上下架开关。下架不改数据，只让检索的 pre-filter 排除它。"""
    result = await db.execute(
        "UPDATE documents SET is_enabled=$3, updated_at=now() WHERE id=$1 AND tenant_id=$2",
        document_id, tenant_id, enabled,
    )
    if result == "UPDATE 0":
        raise HTTPException(status_code=404, detail="文档不存在")
    return {"document_id": str(document_id), "is_enabled": enabled}


@router.put("/{document_id}/kb")
async def move_document(
    document_id: uuid.UUID,
    kb_id: str = Query(description="目标知识库 id"),
    tenant_id: str = "default",
    _: bool = Guarded,
) -> dict:
    """把文档挪到另一个知识库。文档与其全部切片一起改，避免检索时出现半截数据。"""
    kb = await db.fetchrow(
        "SELECT 1 FROM knowledge_bases WHERE tenant_id=$1 AND id=$2", tenant_id, kb_id
    )
    if not kb:
        raise HTTPException(status_code=404, detail="目标知识库不存在")

    async with db.acquire() as conn:
        async with conn.transaction():
            result = await conn.execute(
                "UPDATE documents SET kb_id=$3, updated_at=now() WHERE id=$1 AND tenant_id=$2",
                document_id, tenant_id, kb_id,
            )
            if result == "UPDATE 0":
                raise HTTPException(status_code=404, detail="文档不存在")
            await conn.execute(
                "UPDATE chunks SET kb_id=$2 WHERE document_id=$1", document_id, kb_id,
            )
    return {"document_id": str(document_id), "kb_id": kb_id}


@router.post("/{document_id}/replace")
async def replace_document_file(
    document_id: uuid.UUID,
    file: Annotated[UploadFile, File(description="新版本文件，会整体替换旧内容并重新入库")],
    tenant_id: Annotated[str, Form()] = "default",
    _: bool = Guarded,
) -> dict:
    """用新文件整体替换某份文档（PDF/DOCX 这类不可在线编辑的格式走这条路）。

    与 PUT /content 的区别：content 只接受纯文本，这里是任意格式二进制替换。
    """
    row = await db.fetchrow(
        "SELECT * FROM documents WHERE id=$1 AND tenant_id=$2", document_id, tenant_id
    )
    if row is None:
        raise HTTPException(status_code=404, detail="文档不存在")
    if not file.filename:
        raise HTTPException(status_code=400, detail="上传项缺少文件名")

    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="文件内容为空")
    _validate_upload(file.filename, data)

    digest = hashlib.sha256(data).hexdigest()
    dup = await db.fetchrow(
        "SELECT id FROM documents WHERE tenant_id=$1 AND sha256=$2 AND id<>$3",
        tenant_id, digest, document_id,
    )
    if dup is not None:
        raise HTTPException(status_code=409, detail="新文件与同租户下另一份文档内容完全相同")

    directory = Path(settings.upload_dir)
    directory.mkdir(parents=True, exist_ok=True)
    # 换文件名时旧文件要清掉，否则 _stored_path 的 glob 会拿到旧内容
    old_path = _stored_path(document_id, row["filename"])
    new_path = directory / f"{document_id}_{Path(file.filename).name}"
    tmp = new_path.with_name(new_path.name + ".tmp")
    await asyncio.to_thread(tmp.write_bytes, data)
    await asyncio.to_thread(os.replace, tmp, new_path)
    if old_path and old_path != new_path and old_path.exists():
        await asyncio.to_thread(old_path.unlink)

    await db.execute(
        "UPDATE documents SET filename=$2, content_type=$3, size_bytes=$4, sha256=$5, "
        "status='pending', error=NULL, updated_at=now() WHERE id=$1",
        document_id, file.filename, file.content_type, len(data), digest,
    )

    meta = row["metadata"]
    if isinstance(meta, str):
        meta = json.loads(meta)
    job_id = await jobqueue.enqueue(
        jobqueue.JOB_INGEST,
        tenant_id,
        {
            "document_id": str(document_id),
            "filename": file.filename,
            "content_type": file.content_type,
            "tenant_id": tenant_id,
            "metadata": meta or {},
            "file_path": str(new_path),
            "replace": True,
        },
    )
    await jobqueue.wait_job(job_id)

    updated = await db.fetchrow("SELECT * FROM documents WHERE id=$1", document_id)
    return {
        "document": _to_document_out(updated),
        "message": f"已替换为 {file.filename} 并重新入库，当前 {updated['chunk_count']} 个分块",
    }


@router.delete("/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_document(
    document_id: uuid.UUID, tenant_id: str = "default",
    ctx: dict = Depends(audit_context), _: bool = Guarded,
) -> None:
    from ..services import audit

    row = await db.fetchrow(
        "SELECT filename, kb_id FROM documents WHERE id = $1 AND tenant_id = $2",
        document_id, tenant_id,
    )
    if row is None:
        raise HTTPException(status_code=404, detail="文档不存在")

    # 先删库记录（chunks 靠外键级联），再删磁盘文件。
    # 反过来的话文件删成功、库记录失败会留下"指向空文件"的坏记录。
    await db.execute("DELETE FROM documents WHERE id = $1 AND tenant_id = $2", document_id, tenant_id)

    await audit.record(
        tenant_id, audit.ACTION_DELETE, audit.RES_DOCUMENT, str(document_id),
        actor=ctx["actor"], actor_role=ctx["actor_role"],
        ip_address=ctx["ip_address"], user_agent=ctx["user_agent"],
        summary=f"删除文档 {row['filename']}（知识库 {row['kb_id']}）",
        old_value={"filename": row["filename"], "kb_id": row["kb_id"]},
    )

    path = _stored_path(document_id, row["filename"])
    if path is not None:
        try:
            await asyncio.to_thread(path.unlink)
        except OSError as exc:
            # 文件删不掉不该让接口失败——库记录已经没了，最多留个孤儿文件
            logger.warning("文档 %s 的原始文件删除失败：%s", document_id, exc)


def _stored_path(document_id: uuid.UUID, filename: str) -> Path | None:
    """定位上传时落盘的原始文件，兼容旧命名。"""
    directory = Path(settings.upload_dir)
    direct = directory / f"{document_id}_{Path(filename).name}"
    if direct.is_file():
        return direct
    for candidate in directory.glob(f"{document_id}_*"):
        if candidate.is_file():
            return candidate
    return None


def _decode_text(data: bytes, filename: str) -> str:
    for enc in ("utf-8", "utf-8-sig", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    raise HTTPException(status_code=400, detail=f"{filename} 不是纯文本，无法以文本方式打开")


def _to_document_out(row) -> DocumentOut:
    meta = row["metadata"]
    if isinstance(meta, str):
        meta = json.loads(meta)
    return DocumentOut(
        id=row["id"],
        tenant_id=row["tenant_id"],
        kb_id=row.get("kb_id") or "default",
        filename=row["filename"],
        is_enabled=bool(row.get("is_enabled", True)),
        content_type=row["content_type"],
        size_bytes=row["size_bytes"],
        status=row["status"],
        error=row["error"],
        chunk_count=row["chunk_count"],
        metadata=meta or {},
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )
