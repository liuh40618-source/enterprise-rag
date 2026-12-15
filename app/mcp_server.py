"""MCP Server：把知识库暴露给外部 Agent（Claude Desktop / Cursor / 其他 MCP 客户端）。

判断说明：
- 主问答链路不需要 MCP client —— 当前没有外部工具调用场景，接 client 是过度设计。
- 但作为 MCP server 暴露检索/问答能力有价值：外部 agent 可以直接查企业知识库。

启动（stdio 模式，供 MCP 客户端拉起）：
    python -m app.mcp_server

启动（SSE 模式，供远程客户端连接）：
    python -m app.mcp_server --transport sse --port 8001
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging

from mcp.server.fastmcp import FastMCP

from . import db
from .config import settings
from .schemas import AskRequest
from .services import access, embeddings, llm, qa, retriever

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [mcp] %(message)s")
logger = logging.getLogger(__name__)

mcp = FastMCP("enterprise-rag")


@mcp.tool()
async def search_knowledge_base(
    query: str,
    top_k: int = 5,
    tenant_id: str = "default",
    user_id: str = "anonymous",
) -> str:
    """在知识库中检索相关片段。返回带来源和分块的文本，供 agent 阅读。

    Args:
        query: 检索问题或关键词
        top_k: 返回条数，1-20
        tenant_id: 租户标识，默认 default
        user_id: 调用者身份，按授权知识库收敛范围
    """
    allowed = await access.resolve_allowed_kbs(tenant_id, user_id)
    hits = await retriever.search(
        query=query, top_k=max(1, min(top_k, 20)), tenant_id=tenant_id, kb_ids=allowed
    )
    if not hits:
        return "知识库中没有相关内容。"
    lines = []
    for i, h in enumerate(hits, 1):
        lines.append(f"[{i}] {h.filename} (分块 {h.ordinal}, 相关度 {h.score:.4f})\n{h.content}")
    return "\n\n".join(lines)


@mcp.tool()
async def ask_knowledge_base(
    question: str,
    tenant_id: str = "default",
    top_k: int = 8,
) -> str:
    """基于知识库回答问题，返回带引用编号的答案。适合 agent 直接获取结论。

    Args:
        question: 要问的问题
        tenant_id: 租户标识，默认 default
        top_k: 检索条数，1-20
    """
    req = AskRequest(
        query=question, tenant_id=tenant_id, top_k=max(1, min(top_k, 20)),
        include_sources=True, use_memory=False,
    )
    resp = await qa.ask(req)
    return resp.answer


@mcp.tool()
async def list_knowledge_stats(tenant_id: str = "default") -> str:
    """查看知识库统计：文档数、分块数、会话数、长期记忆数、排队任务数。"""
    row = await db.fetchrow(
        "SELECT * FROM v_knowledge_stats WHERE tenant_id=$1", tenant_id
    )
    if row is None:
        return json.dumps({"tenant_id": tenant_id, "document_count": 0}, ensure_ascii=False)
    return json.dumps(dict(row), ensure_ascii=False, default=str)


async def _lifespan_init() -> None:
    await db.init_db()
    await embeddings.init_embeddings()
    await llm.init_llm()
    logger.info("MCP 依赖初始化完成：%s", settings.embedding_model)


async def _lifespan_close() -> None:
    await llm.close_llm()
    await embeddings.close_embeddings()
    await db.close_db()


def main() -> None:
    parser = argparse.ArgumentParser(description="企业级 RAG MCP Server")
    parser.add_argument("--transport", choices=["stdio", "sse"], default="stdio")
    parser.add_argument("--port", type=int, default=8001)
    args = parser.parse_args()

    asyncio.run(_lifespan_init())
    try:
        if args.transport == "sse":
            # SSE 只允许本机接入，避免无鉴权远程暴露
            mcp.settings.host = "127.0.0.1"
            mcp.settings.port = args.port
            mcp.run(transport="sse")
        else:
            mcp.run(transport="stdio")
    finally:
        asyncio.run(_lifespan_close())


if __name__ == "__main__":
    main()
