"""记忆系统：短期（会话消息）+ 长期（向量化事实）。

短期：每次问答把最近 N 轮消息注入 prompt，解决"上面说的那个"这类指代。
长期：worker 异步从对话中抽取可复用的事实，向量化存 memories 表，
      下次问答时按相似度召回并注入，实现跨会话记忆。
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from .. import db
from ..config import settings
from ..schemas import ConversationOut, MessageOut
from . import jobqueue
from .embeddings import embed_texts, embed_query

logger = logging.getLogger(__name__)


# ---------- 短期记忆：会话与消息 ----------

async def create_conversation(tenant_id: str, title: str = "新会话") -> uuid.UUID:
    row = await db.fetchrow(
        "INSERT INTO conversations (tenant_id, title) VALUES ($1, $2) RETURNING id",
        tenant_id,
        title,
    )
    return row["id"]


async def list_conversations(tenant_id: str, limit: int = 50) -> list[ConversationOut]:
    rows = await db.fetch(
        "SELECT * FROM conversations WHERE tenant_id=$1 ORDER BY updated_at DESC LIMIT $2",
        tenant_id,
        limit,
    )
    return [
        ConversationOut(
            id=r["id"], tenant_id=r["tenant_id"], title=r["title"],
            created_at=r["created_at"], updated_at=r["updated_at"],
        )
        for r in rows
    ]


async def get_conversation(conversation_id: uuid.UUID, tenant_id: str) -> ConversationOut | None:
    row = await db.fetchrow(
        "SELECT * FROM conversations WHERE id=$1 AND tenant_id=$2", conversation_id, tenant_id
    )
    if not row:
        return None
    return ConversationOut(
        id=row["id"], tenant_id=row["tenant_id"], title=row["title"],
        created_at=row["created_at"], updated_at=row["updated_at"],
    )


async def delete_conversation(conversation_id: uuid.UUID, tenant_id: str) -> bool:
    result = await db.execute(
        "DELETE FROM conversations WHERE id=$1 AND tenant_id=$2", conversation_id, tenant_id
    )
    return result != "DELETE 0"


async def append_message(
    conversation_id: uuid.UUID, tenant_id: str, role: str, content: str,
    sources: list[dict] | None = None,
) -> uuid.UUID:
    async with db.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                """
                INSERT INTO conversation_messages
                    (conversation_id, tenant_id, role, content, sources)
                VALUES ($1, $2, $3, $4, $5::jsonb)
                RETURNING id
                """,
                conversation_id, tenant_id, role, content,
                sources or [],
            )
            await conn.execute(
                "UPDATE conversations SET updated_at=now() WHERE id=$1", conversation_id
            )
    return row["id"]


async def conversation_belongs(conversation_id: uuid.UUID, tenant_id: str) -> bool:
    """确认会话属于该租户，防止把别人的历史注入本轮 prompt。"""
    row = await db.fetchrow(
        "SELECT 1 FROM conversations WHERE id=$1 AND tenant_id=$2", conversation_id, tenant_id
    )
    return row is not None


async def get_recent_messages(
    conversation_id: uuid.UUID, turns: int | None = None, tenant_id: str | None = None
) -> list[MessageOut]:
    """取最近 N 轮（N*2 条）消息，按时间正序。"""
    turns = settings.short_term_turns if turns is None else turns
    if turns <= 0:
        return []
    extra = " AND tenant_id=$3" if tenant_id is not None else ""
    args: list = [conversation_id, turns * 2]
    if tenant_id is not None:
        args.append(tenant_id)
    rows = await db.fetch(
        f"""
        SELECT id, role, content, created_at FROM (
            SELECT id, role, content, created_at
            FROM conversation_messages
            WHERE conversation_id=$1{extra}
            ORDER BY created_at DESC
            LIMIT $2
        ) t ORDER BY created_at ASC
        """,
        *args,
    )
    return [
        MessageOut(id=r["id"], role=r["role"], content=r["content"], created_at=r["created_at"])
        for r in rows
    ]


# ---------- 长期记忆：向量化事实 ----------

async def search_memories(
    query: str, tenant_id: str, top_k: int | None = None, *,
    similarity_threshold: float | None = None,
    query_embedding: list[float] | None = None,
) -> list[dict[str, Any]]:
    """按语义相似度召回长期记忆。"""
    if not settings.memory_enabled:
        return []
    top_k = settings.memory_top_k if top_k is None else top_k
    if top_k <= 0:
        return []
    embedding = query_embedding if query_embedding is not None else await embed_query(query)
    rows = await db.fetch(
        """
        SELECT id, content, 1 - (embedding <=> $1::vector) AS score
        FROM memories
        WHERE tenant_id = $2 AND 1 - (embedding <=> $1::vector) >= $3
        ORDER BY embedding <=> $1::vector
        LIMIT $4
        """,
        db.vector_literal(embedding),
        tenant_id,
        settings.memory_similarity_threshold if similarity_threshold is None else similarity_threshold,
        top_k,
    )
    return [dict(r) for r in rows]


async def save_memories(
    tenant_id: str, facts: list[str], conversation_id: uuid.UUID | None = None
) -> int:
    """保存抽取的事实，向量化；同租户同内容自动去重。"""
    facts = [f.strip() for f in facts if f and f.strip()]
    if not facts:
        return 0
    vectors = await embed_texts(facts)
    saved = 0
    for fact, vector in zip(facts, vectors):
        result = await db.execute(
            """
            INSERT INTO memories (tenant_id, source_conversation_id, content, embedding)
            VALUES ($1, $2, $3, $4::vector)
            ON CONFLICT (tenant_id, md5(content)) DO NOTHING
            """,
            tenant_id, conversation_id, fact, db.vector_literal(vector),
        )
        if result.endswith("1"):
            saved += 1
    return saved


async def get_memory(memory_id: uuid.UUID, tenant_id: str) -> dict[str, Any] | None:
    row = await db.fetchrow(
        "SELECT id, tenant_id, source_conversation_id, content, created_at "
        "FROM memories WHERE id=$1 AND tenant_id=$2", memory_id, tenant_id
    )
    return dict(row) if row else None


async def list_memories(tenant_id: str, limit: int = 50) -> list[dict[str, Any]]:
    rows = await db.fetch(
        "SELECT id, content, created_at FROM memories WHERE tenant_id=$1 ORDER BY created_at DESC LIMIT $2",
        tenant_id, limit,
    )
    return [dict(r) for r in rows]


async def delete_memory(memory_id: uuid.UUID, tenant_id: str) -> bool:
    result = await db.execute(
        "DELETE FROM memories WHERE id=$1 AND tenant_id=$2", memory_id, tenant_id
    )
    return result != "DELETE 0"


# ---------- 异步长期记忆抽取（worker 调用） ----------

async def enqueue_memory_extraction(
    tenant_id: str, question: str, answer: str, conversation_id: uuid.UUID
) -> str:
    """把抽取任务丢进队列，不阻塞问答。"""
    return await jobqueue.enqueue(
        jobqueue.JOB_MEMORY_EXTRACT,
        tenant_id,
        {
            "question": question,
            "answer": answer,
            "tenant_id": tenant_id,
            "conversation_id": str(conversation_id),
        },
    )


async def process_memory_extract_job(payload: dict) -> None:
    """worker 调用：用 LLM 从一轮问答中抽取值得长期记住的事实。"""
    from . import llm

    question = payload["question"]
    answer = payload["answer"]
    tenant_id = payload["tenant_id"]
    conversation_id = uuid.UUID(payload["conversation_id"])

    facts = await llm.extract_facts(question, answer)
    if facts:
        saved = await save_memories(tenant_id, facts, conversation_id)
        logger.info("从会话 %s 抽取 %d 条事实，新存 %d 条", conversation_id, len(facts), saved)
    else:
        # 模型偶尔判定该轮没有可复用事实，记一条日志便于观测，不阻断主链路
        logger.info("会话 %s 未抽取到长期事实（模型判定无需记忆）", conversation_id)
