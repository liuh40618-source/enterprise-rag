"""外部知识库：账号授权（OAuth）、预览、同步，以及库的增删改。"""

from __future__ import annotations

import html
import json

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from ..external_kb import (
    ExternalKBError,
    oauth,
    preview_source,
    source_status,
    supports_oauth,
    sync_source,
)
from ..external_kb import feishu_oauth
from ..services import external_library
from ..services.external_library import ExternalLibraryError
from .admin import audit_context, optional_admin

router = APIRouter(prefix="/external", tags=["外部知识库"])

# 外部库的增删改都是管理端操作，必须带 token（本地调试由 ADMIN_ALLOW_ANON_WRITE 放开）
Guarded = Depends(optional_admin)

_CALLBACK_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>授权结果</title></head>
<body style="margin:0;height:100vh;display:flex;align-items:center;justify-content:center;
background:#0f1115;color:#e6e8ec;font-family:system-ui,-apple-system,'Segoe UI','PingFang SC',sans-serif">
<div style="text-align:center;max-width:420px;padding:24px">
  <div style="font-size:40px;margin-bottom:12px">{icon}</div>
  <h2 style="margin:0 0 10px;font-weight:600">{title}</h2>
  <p style="color:#8b93a3;line-height:1.7;margin:0">{detail}</p>
</div>
<script>
try {{
  if (window.opener) window.opener.postMessage(
    {{type:'external-oauth-done', provider:{provider_js}, ok:{ok}}}, window.location.origin);
}} catch (e) {{}}
if ({ok}) setTimeout(function () {{ window.close(); }}, 1500);
</script>
</body></html>"""


def _callback_html(icon: str, title: str, detail: str, provider: str, ok: bool) -> str:
    """所有插入值统一转义，避免 provider / 异常文本造成反射型 XSS。"""
    return _CALLBACK_HTML.format(
        icon=html.escape(icon),
        title=html.escape(title),
        detail=html.escape(str(detail)),
        provider_js=json.dumps(provider),
        ok="true" if ok else "false",
    )


class PreviewRequest(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    limit: int = Field(default=20, ge=1, le=100)
    tenant_id: str = "default"


class SyncRequest(PreviewRequest):
    wait: bool = True


# ---------------------------------------------------------------- 外部库管理
#
# 注意：这些固定路径必须定义在 `/{provider}/...` 之前。
# FastAPI 按注册顺序匹配，`/external/libraries` 先撞上 `/{provider}` 的话
# 会被当成 provider="libraries"，直接 404。


class LibraryIn(BaseModel):
    tenant_id: str = "default"
    kb_id: str = Field(min_length=1, max_length=64, description="本地知识库 id，作为该外部库的标识")
    provider: str = Field(description="feishu / dingtalk / wecom / generic")
    name: str = Field(min_length=1, max_length=100)
    description: str = ""
    default_query: str = ""
    sync_limit: int = Field(default=50, ge=1, le=500)


class LibraryPatch(BaseModel):
    name: str | None = None
    description: str | None = None
    default_query: str | None = None
    sync_limit: int | None = Field(default=None, ge=1, le=500)
    is_enabled: bool | None = None


@router.get("/libraries")
async def list_libraries(tenant_id: str = "default") -> dict:
    """已登记的外部知识库。读接口不要求 token，前端渲染列表要用。"""
    items = await external_library.list_libraries(tenant_id)
    return {
        "items": items,
        "total": len(items),
        "providers": external_library.PROVIDERS,
        "orphans": await external_library.orphan_documents(tenant_id),
    }


@router.post("/libraries", status_code=201)
async def create_library(body: LibraryIn, _: bool = Guarded) -> dict:
    """登记一个外部知识库。不自动授权给任何用户——新库默认谁都不能查。"""
    try:
        return await external_library.create_library(
            body.tenant_id, body.kb_id, body.provider, body.name,
            body.description, body.default_query, body.sync_limit,
        )
    except ExternalLibraryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/libraries/{kb_id}")
async def get_library(kb_id: str, tenant_id: str = "default") -> dict:
    try:
        return await external_library.get_library(tenant_id, kb_id)
    except ExternalLibraryError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.patch("/libraries/{kb_id}")
async def update_library(kb_id: str, body: LibraryPatch, tenant_id: str = "default",
                         _: bool = Guarded) -> dict:
    try:
        return await external_library.update_library(
            tenant_id, kb_id, body.name, body.description,
            body.default_query, body.sync_limit, body.is_enabled,
        )
    except ExternalLibraryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/libraries/{kb_id}")
async def delete_library(
    kb_id: str,
    tenant_id: str = "default",
    purge_kb: bool = Query(
        default=False,
        description="false=只删外部同步来的文档，本地文档保留；true=连知识库一起删",
    ),
    ctx: dict = Depends(audit_context),
    _: bool = Guarded,
) -> dict:
    from ..services import audit

    try:
        result = await external_library.delete_library(tenant_id, kb_id, purge_kb)
    except ExternalLibraryError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    await audit.record(
        tenant_id, audit.ACTION_DELETE, audit.RES_EXTERNAL_LIBRARY, kb_id,
        actor=ctx["actor"], actor_role=ctx["actor_role"],
        ip_address=ctx["ip_address"], user_agent=ctx["user_agent"],
        summary=(
            f"删除外部库 {kb_id}，清理 {result['deleted_documents']} 篇文档"
            + ("（连知识库一起删）" if purge_kb else "（保留知识库）")
        ),
        old_value={"purge_kb": purge_kb, "deleted_documents": result["deleted_documents"]},
    )
    return result


@router.get("/libraries/{kb_id}/documents")
async def list_library_documents(
    kb_id: str,
    tenant_id: str = "default",
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict:
    """列出该外部库里的文档，供管理端逐篇查看/编辑/删除。"""
    try:
        return await external_library.list_documents(tenant_id, kb_id, limit, offset)
    except ExternalLibraryError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/libraries/{kb_id}/documents/{document_id}")
async def delete_library_document(
    kb_id: str, document_id: str, tenant_id: str = "default", _: bool = Guarded,
) -> dict:
    try:
        return await external_library.delete_document(tenant_id, kb_id, document_id)
    except ExternalLibraryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/libraries/{kb_id}/sync")
async def sync_library(
    kb_id: str, tenant_id: str = "default", query: str | None = None,
    _: bool = Guarded,
) -> dict:
    """按该库登记的平台与默认查询词同步。query 为空则用登记时的 default_query。"""
    try:
        lib = await external_library.get_library(tenant_id, kb_id)
    except ExternalLibraryError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if not lib["is_enabled"]:
        raise HTTPException(status_code=400, detail="该外部库已停用，请先启用再同步")

    q = (query or lib["default_query"] or "").strip()
    try:
        result = await sync_source(
            lib["provider"], q, tenant_id, lib["sync_limit"], wait=True, kb_id=kb_id,
        )
    except ExternalKBError as exc:
        await external_library.mark_synced(tenant_id, kb_id, 0, "failed")
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await external_library.mark_synced(
        tenant_id, kb_id, int(result.get("fetched") or 0), "ok",
    )
    return {"library": await external_library.get_library(tenant_id, kb_id),
            "result": result}


# ---------------------------------------------------------------- 账号授权


@router.get("/sources")
async def list_sources(tenant_id: str = "default") -> list[dict]:
    """列出外部知识源、配置与账号连接状态，不返回任何凭证。"""
    return await source_status(tenant_id)


@router.get("/{provider}/oauth/url")
async def oauth_url(provider: str, tenant_id: str = "default", _: bool = Guarded) -> dict:
    """返回平台授权页地址，前端打开后由用户登录自己的账号。"""
    if not supports_oauth(provider):
        raise HTTPException(status_code=400, detail=f"{provider} 暂不支持账号授权，请用 MCP 配置接入")
    try:
        return {"url": await feishu_oauth.build_authorize_url(tenant_id)}
    except ExternalKBError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/{provider}/oauth/callback", include_in_schema=False)
async def oauth_callback(provider: str, code: str, state: str) -> HTMLResponse:
    """平台授权后回调。校验 state → 换 token → 取用户信息 → 落库。"""
    if not supports_oauth(provider):
        return HTMLResponse(
            _callback_html("✕", "不支持的平台", provider, provider, False),
            status_code=400,
        )
    tenant_id = await oauth.consume_state(state, provider)
    if tenant_id is None:
        return HTMLResponse(
            _callback_html("✕", "授权已失效",
                           "state 无效或已被使用，请回到页面重新发起授权。", provider, False),
            status_code=400,
        )
    try:
        token = await feishu_oauth.exchange_code(code)
        info = await feishu_oauth.fetch_user_info(token["access_token"])
        await oauth.save_account(
            tenant_id, provider, token,
            account_id=info.get("open_id"), account_name=info.get("name") or info.get("en_name"),
        )
    except ExternalKBError as exc:
        return HTMLResponse(
            _callback_html("✕", "授权失败", str(exc), provider, False),
            status_code=400,
        )

    name = info.get("name") or "你的账号"
    return HTMLResponse(
        _callback_html("✓", "授权成功",
                       f"已连接 {name}，可以关闭此窗口回到知识库页面。", provider, True)
    )


@router.get("/{provider}/oauth/status")
async def oauth_status(provider: str, tenant_id: str = "default") -> dict:
    return await oauth.account_status(tenant_id, provider)


@router.delete("/{provider}/oauth", status_code=204)
async def oauth_disconnect(provider: str, tenant_id: str = "default") -> None:
    await oauth.delete_account(tenant_id, provider)


@router.post("/{source}/preview")
async def preview(source: str, body: PreviewRequest) -> dict:
    """只拉取文档清单，不入库。"""
    try:
        return await preview_source(source, body.query, body.limit, body.tenant_id)
    except ExternalKBError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{source}/sync")
async def sync(source: str, body: SyncRequest, kb_id: str = "default",
               _: bool = Guarded) -> dict:
    """拉取外部文档并入库，metadata 会标记 source/source_id/source_url。"""
    try:
        return await sync_source(
            source, body.query, body.tenant_id, body.limit, body.wait, kb_id=kb_id,
        )
    except ExternalKBError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
