"""飞书自定义机器人连接器（webhook + HMAC-SHA256 加签）。

环境变量：
    FEISHU_WEBHOOK_URL   自定义机器人 webhook
    FEISHU_SECRET        加签密钥，可选但强烈建议配置

如需读取/写入飞书文档、知识库，另见 mcp-config.example.json 里的官方 lark-mcp。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time

from .base import BaseConnector


class FeishuConnector(BaseConnector):
    name = "feishu"

    def __init__(self) -> None:
        self.webhook = os.getenv("FEISHU_WEBHOOK_URL", "").strip()
        self.secret = os.getenv("FEISHU_SECRET", "").strip()

    def configured(self) -> bool:
        return bool(self.webhook)

    def _sign(self) -> dict:
        if not self.secret:
            return {}
        timestamp = str(int(time.time()))
        string_to_sign = f"{timestamp}\n{self.secret}"
        digest = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
        return {"timestamp": timestamp, "sign": base64.b64encode(digest).decode("utf-8")}

    async def send_text(self, text: str) -> dict:
        if not self.webhook:
            raise RuntimeError("未配置 FEISHU_WEBHOOK_URL")
        payload = {"msg_type": "text", "content": {"text": text[:8000]}, **self._sign()}
        return await self._post(self.webhook, payload)

    def extract_question(self, payload: dict) -> str | None:
        """兼容自定义机器人回调与事件订阅 v2 的 text 消息。"""
        event = payload.get("event") or {}
        message = event.get("message") or {}
        content = message.get("content")
        if isinstance(content, str):
            try:
                content = json.loads(content)
            except ValueError:
                pass
        if isinstance(content, dict):
            text = content.get("text")
            if isinstance(text, str) and text.strip():
                return text.strip()
        text = payload.get("text")
        if isinstance(text, str) and text.strip():
            return text.strip()
        return None
