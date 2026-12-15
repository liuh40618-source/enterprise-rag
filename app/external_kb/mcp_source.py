"""基于 MCP 的外部知识源。飞书带官方工具预设，其他平台走通用配置。"""

from __future__ import annotations

import json
import logging
import os
import shlex
from typing import Any

from . import mcp_client
from .base import BaseKnowledgeSource, ExternalDocument, ExternalKBError

logger = logging.getLogger(__name__)

ID_KEYS = ("document_token", "node_token", "obj_token", "token", "document_id", "doc_id", "id", "object_token", "file_id")
TITLE_KEYS = ("title", "name", "doc_title", "file_name")
URL_KEYS = ("url", "link", "document_url")
LIST_KEYS = ("items", "data", "nodes", "documents", "results", "files", "list")


def _pick(item: dict, keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = item.get(key)
        if value:
            return str(value)
    return None


def parse_document_list(data: Any) -> list[dict]:
    """兼容不同 MCP server 的列表返回结构。"""
    candidates: Any = []
    if isinstance(data, list):
        candidates = data
    elif isinstance(data, dict):
        for key in LIST_KEYS:
            value = data.get(key)
            if isinstance(value, list):
                candidates = value
                break
        else:
            candidates = [data]

    items: list[dict] = []
    for candidate in candidates:
        if isinstance(candidate, str):
            items.append({"id": candidate, "title": candidate[:60]})
        elif isinstance(candidate, dict):
            doc_id = _pick(candidate, ID_KEYS)
            if not doc_id:
                continue
            items.append({
                "id": doc_id,
                "title": _pick(candidate, TITLE_KEYS) or doc_id,
                "url": _pick(candidate, URL_KEYS),
            })
    return items


class MCPKnowledgeSource(BaseKnowledgeSource):
    """通用 MCP 知识源：list_tool 找文档，read_tool 取正文。"""

    def __init__(
        self,
        name: str,
        label: str,
        *,
        command: str,
        args: list[str],
        list_tool: str,
        read_tool: str,
        list_query_arg: str = "query",
        read_id_arg: str = "document_token",
        env: dict[str, str] | None = None,
    ) -> None:
        self.name = name
        self.label = label
        self.command = command
        self.args = args
        self.list_tool = list_tool
        self.read_tool = read_tool
        self.list_query_arg = list_query_arg
        self.read_id_arg = read_id_arg
        self.env = env

    def configured(self) -> bool:
        return bool(self.command and self.args and self.list_tool and self.read_tool)

    def config_hint(self) -> str:
        return f"需要 {self.name.upper()}_MCP_COMMAND / ARGS / LIST_TOOL / READ_TOOL"

    async def list_documents(
        self, query: str, limit: int = 20, tenant_id: str = "default"
    ) -> list[ExternalDocument]:
        if not self.configured():
            raise ExternalKBError(self.config_hint())
        if not query.strip():
            raise ExternalKBError("请填写搜索关键词")

        try:
            raw = await mcp_client.call_tool(
                self.command, self.args, self.list_tool,
                {self.list_query_arg: query}, self.env,
            )
            nodes = parse_document_list(mcp_client.result_to_json(raw))
        except ExternalKBError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ExternalKBError(f"调用 {self.list_tool} 失败：{exc}") from exc

        if not nodes:
            return []

        docs: list[ExternalDocument] = []
        for node in nodes[:limit]:
            try:
                raw_doc = await mcp_client.call_tool(
                    self.command, self.args, self.read_tool,
                    {self.read_id_arg: node["id"]}, self.env,
                )
                content = mcp_client.result_to_text(raw_doc).strip()
            except Exception as exc:  # noqa: BLE001
                logger.warning("读取外部文档 %s 失败：%s", node["id"], exc)
                continue
            if not content:
                continue
            docs.append(ExternalDocument(
                source_id=node["id"],
                title=node["title"],
                content=content,
                url=node.get("url"),
                metadata={},
            ))
        return docs


class GenericMCPKnowledgeSource(MCPKnowledgeSource):
    """任意 MCP server：钉钉/企业微信/本地知识源都可用同一套配置接入。"""

    def __init__(self, name: str, label: str, prefix: str) -> None:
        command = os.getenv(f"{prefix}_MCP_COMMAND", "").strip()
        args_raw = os.getenv(f"{prefix}_MCP_ARGS", "").strip()
        env_raw = os.getenv(f"{prefix}_MCP_ENV_JSON", "").strip()
        env: dict[str, str] | None = None
        if env_raw:
            try:
                env = json.loads(env_raw)
            except ValueError as exc:
                raise ExternalKBError(f"{prefix}_MCP_ENV_JSON 不是合法 JSON：{exc}") from exc
        super().__init__(
            name=name,
            label=label,
            command=command,
            args=shlex.split(args_raw) if args_raw else [],
            list_tool=os.getenv(f"{prefix}_MCP_LIST_TOOL", "").strip(),
            read_tool=os.getenv(f"{prefix}_MCP_READ_TOOL", "").strip(),
            list_query_arg=os.getenv(f"{prefix}_MCP_QUERY_ARG", "query").strip(),
            read_id_arg=os.getenv(f"{prefix}_MCP_ID_ARG", "document_token").strip(),
            env=env,
        )
        self._prefix = prefix

    def config_hint(self) -> str:
        p = self._prefix
        return f"需要 {p}_MCP_COMMAND / {p}_MCP_ARGS / {p}_MCP_LIST_TOOL / {p}_MCP_READ_TOOL"
