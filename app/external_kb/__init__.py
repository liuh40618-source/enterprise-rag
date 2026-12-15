"""外部知识库连接：通过 MCP 拉取外部文档进本地 RAG。"""

from . import oauth
from .base import BaseKnowledgeSource, ExternalDocument, ExternalKBError
from .registry import get_source, source_status, supports_oauth
from .sync import preview_source, sync_source

__all__ = [
    "BaseKnowledgeSource", "ExternalDocument", "ExternalKBError",
    "get_source", "source_status", "supports_oauth",
    "preview_source", "sync_source", "oauth",
]
