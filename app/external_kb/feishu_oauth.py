"""飞书账号 OAuth 授权 + 用 user_access_token 读取用户自己的知识库。"""

from __future__ import annotations

import logging
import os

import httpx

from . import oauth
from .base import BaseKnowledgeSource, ExternalDocument, ExternalKBError

logger = logging.getLogger(__name__)

AUTHORIZE_URL = "https://open.feishu.cn/open-apis/authen/v1/authorize"
TOKEN_URL = "https://open.feishu.cn/open-apis/authen/v2/oauth/token"
USERINFO_URL = "https://open.feishu.cn/open-apis/authen/v1/user_info"
SEARCH_URL = "https://open.feishu.cn/open-apis/suite/docs-api/search/object"
RAW_CONTENT_URL = "https://open.feishu.cn/open-apis/docx/v1/documents/{token}/raw_content"


def app_id() -> str:
    return os.getenv("FEISHU_APP_ID", "").strip()


def app_secret() -> str:
    return os.getenv("FEISHU_APP_SECRET", "").strip()


def redirect_uri() -> str:
    return os.getenv(
        "FEISHU_REDIRECT_URI",
        "http://localhost:8000/api/v1/external/feishu/oauth/callback",
    ).strip()


def configured() -> bool:
    return bool(app_id() and app_secret())


async def build_authorize_url(tenant_id: str) -> str:
    if not configured():
        raise ExternalKBError("未配置 FEISHU_APP_ID / FEISHU_APP_SECRET，无法发起飞书授权")
    state = await oauth.create_state(tenant_id, "feishu")
    params = httpx.QueryParams({
        "app_id": app_id(),
        "redirect_uri": redirect_uri(),
        "state": state,
        "scope": "wiki:wiki docx:document drive:drive search:docs:read",
    })
    return f"{AUTHORIZE_URL}?{params}"


async def exchange_code(code: str) -> dict:
    payload = {
        "grant_type": "authorization_code",
        "client_id": app_id(),
        "client_secret": app_secret(),
        "code": code,
        "redirect_uri": redirect_uri(),
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(TOKEN_URL, json=payload)
    body = resp.json() if resp.content else {}
    if resp.status_code >= 400 or body.get("code") not in (0, None):
        raise ExternalKBError(f"飞书换取 token 失败：{body.get('error_description') or body.get('msg') or resp.text[:200]}")
    if not body.get("access_token"):
        raise ExternalKBError("飞书返回中没有 access_token")
    return body


async def fetch_user_info(access_token: str) -> dict:
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.get(USERINFO_URL, headers={"Authorization": f"Bearer {access_token}"})
    body = resp.json() if resp.content else {}
    if body.get("code") not in (0, None):
        logger.warning("获取飞书用户信息失败：%s", body.get("msg"))
        return {}
    return body.get("data") or {}


async def search_documents(access_token: str, query: str, count: int = 20) -> list[dict]:
    payload = {"search_key": query, "count": min(count, 50), "offset": 0}
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            SEARCH_URL, json=payload,
            headers={"Authorization": f"Bearer {access_token}"},
        )
    body = resp.json() if resp.content else {}
    if body.get("code") not in (0, None):
        raise ExternalKBError(f"飞书文档搜索失败：{body.get('msg') or resp.text[:200]}")

    entities = (body.get("data") or {}).get("entities") or []
    results: list[dict] = []
    for item in entities:
        doc = item.get("docs_entity") or item
        token = doc.get("doc_token")
        if not token:
            continue
        doc_type = (doc.get("doc_type") or "").lower()
        results.append({
            "token": token,
            "title": doc.get("title") or token,
            "url": doc.get("url"),
            "doc_type": doc_type,
        })
    return results


async def fetch_raw_content(access_token: str, doc_token: str) -> str:
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(
            RAW_CONTENT_URL.format(token=doc_token),
            headers={"Authorization": f"Bearer {access_token}"},
        )
    body = resp.json() if resp.content else {}
    if body.get("code") not in (0, None):
        raise ExternalKBError(f"读取飞书文档 {doc_token} 失败：{body.get('msg') or resp.text[:200]}")
    return str((body.get("data") or {}).get("content") or "")


class FeishuAccountSource(BaseKnowledgeSource):
    """使用用户 OAuth 授权读取自己的飞书云文档。"""

    name = "feishu"
    label = "飞书知识库"

    def configured(self) -> bool:
        return configured()

    def config_hint(self) -> str:
        return "需要 FEISHU_APP_ID / FEISHU_APP_SECRET，然后在前端点「连接飞书」登录"

    async def list_documents(
        self, query: str, limit: int = 20, tenant_id: str = "default"
    ) -> list[ExternalDocument]:
        if not configured():
            raise ExternalKBError(self.config_hint())
        token = await oauth.get_token(tenant_id, "feishu")
        if not token:
            raise ExternalKBError("尚未连接飞书账号或授权已过期，请先点「连接飞书」")

        hits = await search_documents(token, query, limit)
        docs: list[ExternalDocument] = []
        for hit in hits[:limit]:
            if hit["doc_type"] not in ("docx", "doc"):
                logger.info("跳过非 docx 文档 %s（类型 %s）", hit["token"], hit["doc_type"])
                continue
            try:
                content = (await fetch_raw_content(token, hit["token"])).strip()
            except ExternalKBError as exc:
                logger.warning("读取飞书文档失败：%s", exc)
                continue
            if not content:
                continue
            docs.append(ExternalDocument(
                source_id=hit["token"],
                title=hit["title"],
                content=content,
                url=hit.get("url"),
                metadata={"doc_type": hit["doc_type"], "provider": "feishu"},
            ))
        return docs
