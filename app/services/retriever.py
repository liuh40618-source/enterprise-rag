"""混合检索：pgvector 向量召回 + pg_trgm 关键词召回，用 RRF 融合排序。"""

from __future__ import annotations

import json
import logging
import re

from .. import db
from ..config import settings
from ..schemas import ChunkHit
from . import rerank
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
    ORDER BY score DESC, id
    LIMIT $7
)
SELECT c.id, c.document_id, c.ordinal, c.content, c.metadata,
       d.filename, d.kb_id, COALESCE(k.name, d.kb_id) AS kb_name,
       fused.score, fused.vector_score, fused.text_score
FROM fused
JOIN chunks c ON c.id = fused.id
JOIN documents d ON d.id = c.document_id
LEFT JOIN knowledge_bases k ON k.tenant_id = d.tenant_id AND k.id = d.kb_id
ORDER BY fused.score DESC, c.id
"""


def rewrite(query: str, previous: str = "") -> str | None:
    text = query.strip().rstrip("？?")
    if previous and len(text) < 40 and (text.startswith(("那", "如果", "那么")) or text.endswith("呢")):
        return f"{previous[:300]} {text}"
    return {
        "请假怎么算": "请假制度 假期类型 工资计算规则",
        "报销要啥": "费用报销 所需材料 审批流程",
        "报销要什么": "费用报销 所需材料 审批流程",
    }.get(re.sub(r"\s+", "", text))


async def search(
    query: str,
    top_k: int | None = None,
    tenant_id: str = "default",
    metadata_filter: dict | None = None,
    query_embedding: list[float] | None = None,
    kb_ids: list[str] | None = None,
    params: dict | None = None,
    previous: str = "",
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
    reranking = p.get("rerank_enabled", settings.rerank_enabled)
    pool = max(limit, int(p.get("rerank_candidates", settings.rerank_candidates))) if reranking else limit
    candidates = max(candidates, pool)

    alternate = rewrite(query, previous) if p.get("rewrite_enabled") else None
    hits = await _recall(query, query_embedding, tenant_id, metadata_filter, kb_ids, p, candidates)
    if alternate:
        try:
            extra = await _recall(alternate, None, tenant_id, metadata_filter, kb_ids, p, candidates)
        except Exception:
            logger.exception("改写召回失败，沿用原问题结果")
        else:
            merged = {hit.chunk_id: hit for hit in hits}
            for hit in extra:
                if hit.chunk_id in merged:
                    merged[hit.chunk_id].score += hit.score
                else:
                    merged[hit.chunk_id] = hit
            hits = sorted(merged.values(), key=lambda h: h.score, reverse=True)
    hits = hits[:pool]
    for position, hit in enumerate(hits, 1):
        hit.fusion_position = position
    if reranking:
        hits = await rerank.rank(query, hits)
    return hits[:limit]


async def expand_parents(hits: list[ChunkHit], tenant_id: str, metadata_filter: dict | None) -> list[ChunkHit]:
    children = [h for h in hits if h.metadata.get("_parent")]
    if not children:
        return hits
    rows = await db.fetch(
        """WITH parents AS (
               SELECT document_id, metadata->>'_parent' AS key
               FROM chunks WHERE tenant_id=$1 AND id=ANY($2::uuid[])
               GROUP BY document_id, metadata->>'_parent'
           )
           SELECT c.id, c.document_id, c.metadata->>'_parent' AS key, c.content,
                  (c.metadata->>'char_start')::int AS start_at,
                  (c.metadata->>'char_end')::int AS end_at,
                  c.is_active AND ($3::jsonb IS NULL OR c.metadata @> $3::jsonb) AS valid
           FROM parents p JOIN chunks c ON c.document_id=p.document_id AND c.metadata->>'_parent'=p.key
           JOIN documents d ON d.id=c.document_id AND d.tenant_id=c.tenant_id AND d.kb_id=c.kb_id
           WHERE c.tenant_id=$1 AND c.kb_id=ANY($4::text[]) AND d.is_enabled AND d.status='ready'
           ORDER BY c.document_id,c.ordinal""",
        tenant_id, [h.chunk_id for h in children], metadata_filter or None, list({h.kb_id for h in children}),
    )
    groups = {}
    for row in rows:
        groups.setdefault((row["document_id"], row["key"]), []).append(row)
    expanded = []
    seen = set()
    for hit in hits:
        key = (hit.document_id, hit.metadata.get("_parent"))
        if key in seen:
            continue
        group = groups.get(key, [])
        if (not group or len(group) != hit.metadata.get("_parent_count")
                or not all(r["valid"] for r in group) or not any(r["id"] == hit.chunk_id for r in group)):
            expanded.append(hit)
            continue
        start = group[0]["start_at"]
        text = ""
        for row in group:
            offset = row["start_at"] - start
            if offset > len(text):
                break
            text += row["content"][len(text) - offset:]
        if (len(text) != hit.metadata.get("_parent_end", -1) - start
                or key[1] != f"{hit.metadata.get('section')}:{start}"):
            expanded.append(hit)
            continue
        seen.add(key)
        meta = {**hit.metadata, "char_start": start, "char_end": start + len(text),
                "char_count": len(text), "parent_expanded": True}
        expanded.append(hit.model_copy(update={"content": text, "metadata": meta}))
    return expanded


async def _recall(query, query_embedding, tenant_id, metadata_filter, kb_ids, p, candidates) -> list[ChunkHit]:
    embedding = query_embedding if query_embedding is not None else await embed_query(query)
    rows = await db.fetch(
        _SEARCH_SQL,
        db.vector_literal(embedding),
        tenant_id,
        metadata_filter or None,
        candidates,
        query.strip(),
        int(p.get("rrf_k") or settings.rrf_k),
        candidates * 2,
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
