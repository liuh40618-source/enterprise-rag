from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, Field

from ..schemas import ConversationDetail, ConversationOut
from ..services import memory, runtime

router = APIRouter(prefix="/conversations", tags=["记忆与会话"])


class NewConversation(BaseModel):
    tenant_id: str = "default"
    title: str = Field(default="新会话", max_length=100)


class MemorySearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=1000)
    tenant_id: str = "default"
    top_k: int = Field(default=10, ge=1, le=50)


@router.post("", response_model=ConversationOut, status_code=status.HTTP_201_CREATED)
async def create_conversation(body: NewConversation) -> ConversationOut:
    conv_id = await memory.create_conversation(body.tenant_id, body.title)
    conv = await memory.get_conversation(conv_id, body.tenant_id)
    return conv


@router.get("", response_model=list[ConversationOut])
async def list_conversations(
    tenant_id: str = "default", limit: int = Query(default=50, ge=1, le=200)
) -> list[ConversationOut]:
    return await memory.list_conversations(tenant_id, limit)


# ---------- 长期记忆：回溯、搜索 ----------

@router.get("/memories/list")
async def list_memories(tenant_id: str = "default", limit: int = 50):
    return await memory.list_memories(tenant_id, limit)


@router.post("/memories/search")
async def search_memories(body: MemorySearchRequest):
    """显式语义回溯：按问题查找相关历史记忆。"""
    params = await runtime.get_settings(body.tenant_id)
    return await memory.search_memories(
        body.query, body.tenant_id, body.top_k,
        similarity_threshold=params["memory_similarity_threshold"],
    )


@router.get("/memories/{memory_id}")
async def get_memory(memory_id: uuid.UUID, tenant_id: str = "default"):
    item = await memory.get_memory(memory_id, tenant_id)
    if item is None:
        raise HTTPException(status_code=404, detail="记忆不存在")
    return item


@router.delete("/memories/{memory_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_memory(memory_id: uuid.UUID, tenant_id: str = "default") -> None:
    if not await memory.delete_memory(memory_id, tenant_id):
        raise HTTPException(status_code=404, detail="记忆不存在")


# ---------- 会话回放 ----------

@router.get("/{conversation_id}", response_model=ConversationDetail)
async def get_conversation(conversation_id: uuid.UUID, tenant_id: str = "default") -> ConversationDetail:
    conv = await memory.get_conversation(conversation_id, tenant_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    rows = await memory.get_recent_messages(conversation_id, turns=100)
    return ConversationDetail(conversation=conv, messages=rows)


@router.delete("/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_conversation(conversation_id: uuid.UUID, tenant_id: str = "default") -> None:
    if not await memory.delete_conversation(conversation_id, tenant_id):
        raise HTTPException(status_code=404, detail="会话不存在")
