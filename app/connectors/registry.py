"""平台注册表。个人微信明确不支持，避免误用逆向协议导致封号。"""

from __future__ import annotations

from .base import BaseConnector, ConnectorError
from .dingtalk import DingTalkConnector
from .feishu import FeishuConnector
from .wecom import WeComConnector

WECHAT_REASON = (
    "个人微信没有官方开放 API。任何所谓个人号机器人都依赖逆向协议或 Hook，"
    "存在封号和合规风险，本项目不接入。企业通讯场景请用 wecom（企业微信）。"
)

PLATFORMS: dict[str, dict] = {
    "feishu": {
        "label": "飞书",
        "factory": FeishuConnector,
        "env": ["FEISHU_WEBHOOK_URL", "FEISHU_SECRET"],
        "supported": True,
    },
    "dingtalk": {
        "label": "钉钉",
        "factory": DingTalkConnector,
        "env": ["DINGTALK_WEBHOOK_URL", "DINGTALK_SECRET"],
        "supported": True,
    },
    "wecom": {
        "label": "企业微信",
        "factory": WeComConnector,
        "env": ["WECOM_WEBHOOK_URL"],
        "supported": True,
    },
    "wechat": {
        "label": "个人微信",
        "factory": None,
        "env": [],
        "supported": False,
        "reason": WECHAT_REASON,
    },
}


def get_connector(platform: str) -> BaseConnector:
    entry = PLATFORMS.get(platform)
    if entry is None:
        raise ConnectorError(f"不支持的平台：{platform}，可选 {', '.join(PLATFORMS)}")
    if not entry["supported"]:
        raise ConnectorError(entry["reason"])
    return entry["factory"]()


def platform_status() -> list[dict]:
    """只返回配置状态与需要的变量名，不返回任何凭证值。"""
    result: list[dict] = []
    for key, entry in PLATFORMS.items():
        item = {
            "platform": key,
            "label": entry["label"],
            "supported": entry["supported"],
            "configured": False,
            "required_env": entry["env"],
        }
        if entry["supported"]:
            item["configured"] = entry["factory"]().configured()
        else:
            item["reason"] = entry["reason"]
        result.append(item)
    return result
