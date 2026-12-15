"""钉钉自定义机器人连接器（webhook + 加签）。

环境变量：
    DINGTALK_WEBHOOK_URL   自定义机器人 webhook
    DINGTALK_SECRET        加签密钥，可选但强烈建议配置
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import time
import urllib.parse

from .base import BaseConnector


class DingTalkConnector(BaseConnector):
    name = "dingtalk"

    def __init__(self) -> None:
        self.webhook = os.getenv("DINGTALK_WEBHOOK_URL", "").strip()
        self.secret = os.getenv("DINGTALK_SECRET", "").strip()

    def configured(self) -> bool:
        return bool(self.webhook)

    def _url(self) -> str:
        if not self.secret:
            return self.webhook
        timestamp = str(round(time.time() * 1000))
        string_to_sign = f"{timestamp}\n{self.secret}"
        digest = hmac.new(
            self.secret.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha256
        ).digest()
        sign = urllib.parse.quote_plus(base64.b64encode(digest).decode("utf-8"))
        sep = "&" if "?" in self.webhook else "?"
        return f"{self.webhook}{sep}timestamp={timestamp}&sign={sign}"

    async def send_text(self, text: str) -> dict:
        if not self.webhook:
            raise RuntimeError("未配置 DINGTALK_WEBHOOK_URL")
        return await self._post(self._url(), {"msgtype": "text", "text": {"content": text[:8000]}})

    def extract_question(self, payload: dict) -> str | None:
        """群机器人 @ 消息：{"text": {"content": "@机器人 问题"}}。"""
        text = payload.get("text")
        if isinstance(text, dict):
            value = text.get("content")
        elif isinstance(text, str):
            value = text
        else:
            value = None
        if not isinstance(value, str) or not value.strip():
            return None
        # 去掉 @机器人 前缀
        at = payload.get("at", {})
        for mention in at.get("atMobiles", []) if isinstance(at, dict) else []:
            value = value.replace(f"@{mention}", "")
        return value.strip() or None
