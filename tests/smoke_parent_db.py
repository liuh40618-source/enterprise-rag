"""用真实 pgvector 验证编辑复用与父块展开，使用独立租户。"""
import asyncio
import base64
import sys
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import db
from app.config import settings
from app.services import embeddings, ingestion, retriever


async def main():
    tenant, doc = f"parent-{uuid4().hex}", uuid4()
    text = "员工出差报销。" * 150 + "尾部"
    payload = {"tenant_id": tenant, "filename": "travel.md", "document_id": str(doc),
               "data_b64": base64.b64encode(text.encode()).decode()}
    await db.init_db()
    try:
        await embeddings.init_embeddings()
        await db.execute("INSERT INTO documents (id, tenant_id, filename) VALUES ($1,$2,$3)",
                         doc, tenant, payload["filename"])
        with patch.object(settings, "hierarchical_chunks", True):
            await ingestion.process_ingest_job(payload)
            with patch.object(ingestion, "embed_texts", wraps=embeddings.embed_texts) as embed:
                await ingestion.process_ingest_job({**payload, "replace": True})
                embed.assert_not_awaited()
        hits = await retriever.search("报销", tenant_id=tenant, kb_ids=["default"], params={"rerank_enabled": False})
        assert len(hits) > 1
        expanded = await retriever.expand_parents(hits, tenant, None)
        assert [h.content for h in expanded] == [text]
        await db.execute("UPDATE chunks SET is_active=false WHERE id=$1", hits[0].chunk_id)
        assert await retriever.expand_parents(hits[1:], tenant, None) == hits[1:]
        print("通过 4")
    finally:
        await db.execute("DELETE FROM documents WHERE id=$1 AND tenant_id=$2", doc, tenant)
        await embeddings.close_embeddings()
        await db.close_db()


if __name__ == "__main__":
    asyncio.run(main())
