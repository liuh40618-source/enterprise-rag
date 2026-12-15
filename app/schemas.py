from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field


class DocumentOut(BaseModel):
    id: UUID
    tenant_id: str
    kb_id: str = "default"
    filename: str
    is_enabled: bool = True
    content_type: str | None = None
    size_bytes: int
    status: str
    error: str | None = None
    chunk_count: int
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime


class UploadResult(BaseModel):
    document: DocumentOut
    duplicated: bool = False
    message: str = ""


class DocumentContentOut(BaseModel):
    document_id: UUID
    tenant_id: str
    filename: str
    content: str
    editable: bool
    editable_reason: str | None = None
    sha256: str
    size_bytes: int


class UpdateDocumentContent(BaseModel):
    content: str = Field(min_length=1, max_length=2_000_000)
    tenant_id: str = "default"
    # 打开文件时拿到的 sha256，用于防止覆盖别人已保存的修改
    expected_sha256: str | None = None


class ChunkHit(BaseModel):
    chunk_id: UUID
    document_id: UUID
    filename: str
    ordinal: int
    content: str
    score: float
    vector_score: float | None = None
    text_score: float | None = None
    rerank_position: int | None = None
    fusion_position: int | None = None
    kb_id: str = "default"
    kb_name: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=4000)
    top_k: int | None = Field(default=None, ge=1, le=30)
    tenant_id: str = "default"
    # 调用方身份 + 想要的知识库范围。范围最终由后端与权限表取交集决定。
    user_id: str = "anonymous"
    kb_ids: list[str] | None = None
    metadata_filter: dict[str, Any] | None = None


class AskRequest(SearchRequest):
    # 是否附带召回片段（引用来源）
    include_sources: bool = True
    conversation_id: UUID | None = None
    use_memory: bool = True
    # 二次提问锚点：把某条历史记忆作为本轮的明确上下文
    anchor_memory_id: UUID | None = None


class SourceRef(BaseModel):
    index: int
    document_id: UUID
    page: int | None = None
    section: int | None = None
    sheet: str | None = None
    row: int | None = None
    ocr: bool = False
    char_start: int | None = None
    char_end: int | None = None
    rerank_position: int | None = None
    filename: str
    kb_id: str = "default"
    kb_name: str = ""
    chunk_id: UUID
    ordinal: int
    score: float
    excerpt: str


class AskResponse(BaseModel):
    answer: str
    sources: list[SourceRef] = Field(default_factory=list)
    cited_indices: list[int] = Field(default_factory=list)
    invalid_indices: list[int] = Field(default_factory=list)
    model: str
    retrieved: int
    conversation_id: UUID | None = None
    memories_used: int = 0
    anchor: str | None = None  # 本轮使用的回溯锚点内容


class MessageOut(BaseModel):
    id: UUID
    role: str
    content: str
    created_at: datetime


class ConversationOut(BaseModel):
    id: UUID
    tenant_id: str
    title: str
    created_at: datetime
    updated_at: datetime


class ConversationDetail(BaseModel):
    conversation: ConversationOut
    messages: list[MessageOut]
