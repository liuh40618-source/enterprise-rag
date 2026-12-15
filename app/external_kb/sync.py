"""把外部知识库的文档同步进本地 pgvector。"""

from __future__ import annotations

import logging

from ..services import ingestion
from .registry import get_source

logger = logging.getLogger(__name__)


async def sync_source(
    source_name: str, query: str, tenant_id: str = "default",
    limit: int = 20, wait: bool = True, kb_id: str = "default",
) -> dict:
    """拉取外部文档并复用现有摄取管线入库。

    kb_id 决定文档落到哪个知识库。管理端按外部库同步时必须传，
    否则全部堆到 default 库里，按来源管理就失效了。
    """
    source = get_source(source_name)
    docs = await source.list_documents(query, limit, tenant_id)
    uploads = [doc.to_upload(source_name) for doc in docs]
    if not uploads:
        return {
            "source": source_name,
            "query": query,
            "fetched": 0,
            "results": [],
            "message": "外部知识库没有匹配文档，或文档正文为空",
        }

    results = await ingestion.submit_uploads(
        uploads, tenant_id, metadata=None, wait=wait, kb_id=kb_id,
    )
    logger.info(
        "从外部知识源 %s 同步 %d 篇文档到租户 %s / 知识库 %s",
        source_name, len(uploads), tenant_id, kb_id,
    )
    return {
        "source": source_name,
        "query": query,
        "kb_id": kb_id,
        "fetched": len(docs),
        "results": results,
        "message": f"拉取 {len(docs)} 篇，入库 {len(results)} 篇",
    }


async def preview_source(
    source_name: str, query: str, limit: int = 20, tenant_id: str = "default"
) -> dict:
    """只拉取不入库，用于先确认会同步哪些文档。"""
    source = get_source(source_name)
    docs = await source.list_documents(query, limit, tenant_id)
    return {
        "source": source_name,
        "query": query,
        "documents": [
            {
                "source_id": d.source_id,
                "title": d.title,
                "url": d.url,
                "excerpt": d.content[:300],
                "char_count": len(d.content),
            }
            for d in docs
        ],
    }
