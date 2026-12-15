"""通用 MCP 客户端：连接外部 MCP server 并调用工具拉取知识库内容。"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

logger = logging.getLogger(__name__)


async def list_tools(
    command: str, args: list[str], env: dict[str, str] | None = None, timeout: float = 60.0
) -> list[str]:
    """列出外部 MCP server 的工具名，用于连通性诊断。"""
    params = StdioServerParameters(command=command, args=args, env=env)

    async def _run() -> list[str]:
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.list_tools()
                return [t.name for t in result.tools]

    return await asyncio.wait_for(_run(), timeout=timeout)


async def call_tool(
    command: str,
    args: list[str],
    tool_name: str,
    arguments: dict[str, Any],
    env: dict[str, str] | None = None,
    timeout: float = 120.0,
) -> Any:
    """启动外部 MCP server，调用一个工具后关闭会话。"""
    if not command or not tool_name:
        raise ValueError("MCP command 与 tool_name 不能为空")
    params = StdioServerParameters(command=command, args=args, env=env)

    async def _run() -> Any:
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                return await session.call_tool(tool_name, arguments)

    logger.info("调用外部 MCP 工具 %s（%s %s）", tool_name, command, " ".join(args[:3]))
    return await asyncio.wait_for(_run(), timeout=timeout)


def result_to_text(result: Any) -> str:
    """把 MCP CallToolResult 里的文本内容拼成字符串。"""
    parts: list[str] = []
    for item in getattr(result, "content", []) or []:
        text = getattr(item, "text", None)
        if isinstance(text, str) and text.strip():
            parts.append(text)
    if parts:
        raw = "\n".join(parts)
    else:
        structured = getattr(result, "structuredContent", None)
        raw = json.dumps(structured, ensure_ascii=False) if structured is not None else ""
    # 部分 MCP server 把正文包在 {"content": "..."} 里
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and isinstance(parsed.get("content"), str):
            return parsed["content"]
        if isinstance(parsed, dict) and isinstance(parsed.get("text"), str):
            return parsed["text"]
    except (ValueError, TypeError):
        pass
    return raw


def result_to_json(result: Any) -> Any:
    """尽量把工具结果解析为 JSON，失败时退回纯文本。"""
    text = result_to_text(result)
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return text
