"""外部平台连接器基类。

凭证一律从环境变量读取，不落库、不回显到接口。
"""

from __future__ import annotations

import logging

import httpx

logger = logging.getLogger(__name__)


class ConnectorError(Exception):
    """连接器配置缺失或平台返回错误。"""


class BaseConnector:
    name = "base"

    def configured(self) -> bool:
        return False

    def extract_question(self, payload: dict) -> str | None:
        """从平台回调里提取用户问题；不支持入站的平台返回 None。"""
        return None

    async def send_text(self, text: str) -> dict:
        raise NotImplementedError

    @staticmethod
    async def _post(url: str, payload: dict) -> dict:
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await client.post(url, json=payload)
        except httpx.HTTPError as exc:
            raise ConnectorError(f"请求平台失败：{exc}") from exc
        if resp.status_code >= 400:
            raise ConnectorError(f"平台返回 HTTP {resp.status_code}：{resp.text[:200]}")
        try:
            body = resp.json()
        except ValueError:
            body = {"raw": resp.text[:200]}
        # 钉钉/飞书/企微都用 errcode 或 code 表示业务失败
        code = body.get("errcode", body.get("code", 0))
        if isinstance(code, int) and code not in (0,):
            raise ConnectorError(f"平台业务错误 {code}：{body.get('errmsg') or body.get('msg') or ''}")
        return body
