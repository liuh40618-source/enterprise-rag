"""外部知识源的统一数据模型与接口。"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..services.ingestion import UploadedDoc


@dataclass
class ExternalDocument:
    """从外部知识库拉到的一篇文档。"""

    source_id: str
    title: str
    content: str
    url: str | None = None
    metadata: dict = field(default_factory=dict)

    def to_upload(self, source: str) -> UploadedDoc:
        safe = "".join(c if c not in '\\/:*?"<>|' else "_" for c in self.title)[:80]
        filename = f"{source}_{self.source_id[:12]}_{safe}.md"
        meta = {
            "source": source,
            "source_id": self.source_id,
            "source_title": self.title,
            **self.metadata,
        }
        if self.url:
            meta["source_url"] = self.url
        return UploadedDoc(
            filename=filename,
            content_type="text/markdown",
            data=self.content.encode("utf-8"),
            metadata=meta,
        )


class ExternalKBError(Exception):
    """外部知识源配置缺失或拉取失败。"""


class BaseKnowledgeSource:
    name = "base"
    label = "基础来源"

    def configured(self) -> bool:
        return False

    def config_hint(self) -> str:
        return ""

    async def list_documents(
        self, query: str, limit: int = 20, tenant_id: str = "default"
    ) -> list[ExternalDocument]:
        raise NotImplementedError
