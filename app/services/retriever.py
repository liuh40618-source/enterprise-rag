"""混合检索：pgvector 向量召回 + pg_trgm 关键词召回，用 RRF 融合排序。"""

from __future__ import annotations

import json
import logging

from .. import db
from ..config import settings
from ..schemas import ChunkHit
from .embeddings import embed_query

logger = logging.getLogger(__name__)

# 所有范围条件都下推到 SQL 的 WHERE 里（pre-filtering）。
# 绝不能先取 Top-K 再在 Python 里过滤：那样权限过滤后可能只剩 0~1 条。
# 注意 vector_hits / text_hits 两路都必须带同一套条件，否则关键词召回会绕过权限。
_SEARCH_SQL = """
WITH vector_hits AS (
    SELECT c.id,
           (1 - (c.embedding <=> $1::vector))::float8 AS raw_score,
           row_number() OVER (ORDER BY c.embedding <=> $1::vector) AS rank
    FROM chunks c
    JOIN documents d ON d.id = c.document_id
    WHERE c.tenant_id = $2
      AND ($8::text[] IS NULL OR c.kb_id = ANY($8::text[]))
      AND d.status = 'ready'
      AND d.is_enabled
      AND c.is_active
      AND ($3::jsonb IS NULL OR c.metadata @> $3::jsonb)
    ORDER BY c.embedding <=> $1::vector
    LIMIT $4
),
text_hits AS (
    SELECT c.id,
           similarity(c.content, $5)::float8 AS raw_score,
           row_number() OVER (ORDER BY similarity(c.content, $5) DESC) AS rank
    FROM chunks c
    JOIN documents d ON d.id = c.document_id
    WHERE c.tenant_id = $2
      AND ($8::text[] IS NULL OR c.kb_id = ANY($8::text[]))
      AND d.status = 'ready'
      AND d.is_enabled
      AND c.is_active
      AND ($3::jsonb IS NULL OR c.metadata @> $3::jsonb)
      AND c.content % $5
    ORDER BY similarity(c.content, $5) DESC
    LIMIT $4
),
hits AS (
    SELECT id, 'v' AS src, raw_score, $9::float8 / ($6 + rank) AS rrf FROM vector_hits
    UNION ALL
    SELECT id, 't' AS src, raw_score, $10::float8 / ($6 + rank) AS rrf FROM text_hits
),
fused AS (
    SELECT id,
           sum(rrf)::float8 AS score,
           max(raw_score) FILTER (WHERE src = 'v') AS vector_score,
           max(raw_score) FILTER (WHERE src = 't') AS text_score
    FROM hits
    GROUP BY id
    ORDER BY score DESC
    LIMIT $7
)
SELECT c.id, c.document_id, c.ordinal, c.content, c.metadata,
       d.filename, d.kb_id, COALESCE(k.name, d.kb_id) AS kb_name,
       fused.score, fused.vector_score, fused.text_score
FROM fused
JOIN chunks c ON c.id = fused.id
JOIN documents d ON d.id = c.document_id
LEFT JOIN knowledge_bases k ON k.tenant_id = d.tenant_id AND k.id = d.kb_id
ORDER BY fused.score DESC
"""


def _json_param(value: dict | None) -> str | None:
    return json.dumps(value, ensure_ascii=False) if value else None


async def search(
    query: str,
    top_k: int | None = None,
    tenant_id: str = "default",
    metadata_filter: dict | None = None,
    query_embedding: list[float] | None = None,
    kb_ids: list[str] | None = None,
    params: dict | None = None,
) -> list[ChunkHit]:
    """返回按相关度降序排列的命中片段。

    kb_ids 必须是**后端算出的可访问集合**，不是前端原样传来的值。
    传空列表表示本次查询无权访问任何知识库，直接返回空。

    params 是运行时参数表（见 services/runtime.py），用于覆盖 top_k、
    候选池、RRF 常数、两路权重与相关度阈值。传 None 就全用 .env 默认值。
    """
    if kb_ids is not None and not kb_ids:
        return []

    p = params or {}
    limit = int(top_k or p.get("top_k") or settings.default_top_k)
    limit = min(limit, settings.max_top_k)
    candidates = int(p.get("retrieve_candidates") or settings.retrieve_candidates)
    candidates = max(candidates, limit * 3)

    embedding = query_embedding if query_embedding is not None else await embed_query(query)
    rows = await db.fetch(
        _SEARCH_SQL,
        db.vector_literal(embedding),
        tenant_id,
        _json_param(metadata_filter),
        candidates,
        query.strip(),
        int(p.get("rrf_k") or settings.rrf_k),
        limit,
        kb_ids,
        float(p.get("vector_weight", 1.0)),
        float(p.get("text_weight", 1.0)),
    )

    min_score = float(p.get("min_score") or 0.0)
    sim_threshold = float(p.get("similarity_threshold") or 0.0)

    hits: list[ChunkHit] = []
    for r in rows:
        score = float(r["score"])
        if min_score and score < min_score:
            continue
        # 语义阈值只看向量相似度：关键词路命中不该被向量分数否掉，
        # 所以只有"纯向量命中"才用它来卡。
        if sim_threshold:
            vscore = float(r["vector_score"]) if r["vector_score"] is not None else None
            if r["text_score"] is None and vscore is not None and vscore < sim_threshold:
                continue
        meta = r["metadata"]
        if isinstance(meta, str):
            meta = json.loads(meta)
        hits.append(
            ChunkHit(
                chunk_id=r["id"],
                document_id=r["document_id"],
                filename=r["filename"],
                ordinal=r["ordinal"],
                content=r["content"],
                score=score,
                vector_score=float(r["vector_score"]) if r["vector_score"] is not None else None,
                text_score=float(r["text_score"]) if r["text_score"] is not None else None,
                kb_id=r["kb_id"] or "default",
                kb_name=r["kb_name"] or r["kb_id"] or "default",
                metadata=meta or {},
            )
        )
    return hits
