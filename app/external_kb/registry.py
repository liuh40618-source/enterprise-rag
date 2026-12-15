"""外部知识源注册表。飞书走 OAuth 账号授权，其他平台走通用 MCP 配置。"""

from __future__ import annotations

from . import oauth
from .base import BaseKnowledgeSource, ExternalKBError
from .feishu_oauth import FeishuAccountSource
from .mcp_source import GenericMCPKnowledgeSource

NO_WECHAT_KB = "个人微信没有官方知识库 API，不能作为外部知识源接入"

_FACTORIES: dict[str, object] = {
    "feishu": FeishuAccountSource,
    "dingtalk": lambda: GenericMCPKnowledgeSource("dingtalk", "钉钉知识库", "DINGTALK"),
    "wecom": lambda: GenericMCPKnowledgeSource("wecom", "企业微信文档", "WECOM"),
    "generic": lambda: GenericMCPKnowledgeSource("generic", "自定义 MCP 知识源", "EXTERNAL"),
}


def get_source(name: str) -> BaseKnowledgeSource:
    factory = _FACTORIES.get(name)
    if factory is None:
        raise ExternalKBError(f"不支持的知识源：{name}，可选 {', '.join(_FACTORIES)}")
    return factory()  # type: ignore[operator]


def supports_oauth(name: str) -> bool:
    return name == "feishu"


async def source_status(tenant_id: str = "default") -> list[dict]:
    """只返回配置与连接状态，不返回任何密钥或 token。"""
    result: list[dict] = []
    for name, factory in _FACTORIES.items():
        try:
            source = factory()  # type: ignore[operator]
        except ExternalKBError as exc:
            result.append({
                "name": name, "label": name, "supported": True,
                "configured": False, "connected": False, "oauth": False,
                "hint": str(exc),
            })
            continue

        item = {
            "name": name,
            "label": source.label,
            "supported": True,
            "configured": source.configured(),
            "connected": False,
            "oauth": supports_oauth(name),
            "hint": source.config_hint(),
        }
        if supports_oauth(name):
            status = await oauth.account_status(tenant_id, name)
            item["connected"] = bool(status.get("connected"))
            item["account_name"] = status.get("account_name")
            item["expires_at"] = status.get("expires_at")
        result.append(item)

    result.append({
        "name": "wechat", "label": "个人微信", "supported": False,
        "configured": False, "connected": False, "oauth": False,
        "hint": NO_WECHAT_KB,
    })
    return result
