"""企业微信机器人连接器（webhook，无需加签）。

环境变量：
    WECOM_WEBHOOK_URL   企业微信机器人 webhook
"""

from __future__ import annotations

import os

from .base import BaseConnector


class WeComConnector(BaseConnector):
    name = "wecom"

    def __init__(self) -> None:
        self.webhook = os.getenv("WECOM_WEBHOOK_URL", "").strip()

    def configured(self) -> bool:
        return bool(self.webhook)

    async def send_text(self, text: str) -> dict:
        if not self.webhook:
            raise RuntimeError("未配置 WECOM_WEBHOOK_URL")
        return await self._post(self.webhook, {"msgtype": "text", "text": {"content": text[:2048]}})

    def extract_question(self, payload: dict) -> str | None:
        text = payload.get("text")
        if isinstance(text, dict):
            value = text.get("content")
        else:
            value = text
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None
