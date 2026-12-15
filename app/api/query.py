from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from ..config import settings
from ..schemas import AskRequest, AskResponse, ChunkHit, SearchRequest
from ..services import access, qa, retriever, runtime, security

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/query", tags=["检索与问答"])


@router.get("/ticket")
async def user_ticket(request: Request) -> dict:
    """签发绑定默认 tenant/user 的短期票据，供用户端与 /ws 使用。"""
    # 浏览器对同源 GET 通常不带 Origin；只有显式带跨源 Origin 时才校验白名单
    origin = request.headers.get("origin")
    if origin is not None and not settings.security_dev_mode and not security.origin_allowed(origin):
        raise HTTPException(status_code=403, detail="不允许的来源")
    auth = request.headers.get("authorization")
    if auth and auth.lower().startswith("bearer ") and security.verify_admin_token(auth.split(" ", 1)[1].strip()):
        tenant_id = request.query_params.get("tenant_id") or settings.default_tenant_id
        user_id = request.query_params.get("user_id") or settings.default_user_id
    else:
        tenant_id, user_id = settings.default_tenant_id, settings.default_user_id
    ticket, expires = security.issue_user_ticket(tenant_id, user_id)
    return {
        "ticket": ticket,
        "tenant_id": tenant_id,
        "user_id": user_id,
        "expires_at": expires,
    }


@router.get("/accessible-kbs")
async def accessible_kbs(tenant_id: str = "default", user_id: str = "anonymous") -> list[dict]:
    """返回该用户在租户内实际有权访问的知识库，供前端渲染选择器。"""
    return await access.list_accessible_kbs(tenant_id, user_id)


@router.post("/search", response_model=list[ChunkHit])
async def search(req: SearchRequest) -> list[ChunkHit]:
    """只做召回，便于调试检索质量，不调用大模型。"""
    allowed = await access.resolve_allowed_kbs(req.tenant_id, req.user_id, req.kb_ids)
    params = await runtime.get_settings(req.tenant_id)
    return await retriever.search(
        query=req.query,
        top_k=req.top_k,
        tenant_id=req.tenant_id,
        metadata_filter=req.metadata_filter,
        kb_ids=allowed,
        params=params,
    )


@router.post("/ask", response_model=AskResponse)
async def ask(req: AskRequest) -> AskResponse:
    """带引用的知识库问答。"""
    try:
        return await qa.ask(req)
    except ValueError as exc:
        # 目前唯一的业务校验：anchor_memory_id 不存在或不属于该租户
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/ask/stream")
async def ask_stream(req: AskRequest) -> StreamingResponse:
    """SSE 流式问答：先发 sources 事件，再逐字输出 delta，最后 done。"""

    async def event_generator():
        try:
            async for event, data in qa.ask_stream(req):
                lines = data.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\ndata: ")
                yield f"event: {event}\ndata: {lines}\n\n"
        except Exception:  # noqa: BLE001 - SSE 中只回脱敏提示
            logger.exception("流式问答失败")
            yield "event: error\ndata: 回答生成失败，请稍后重试\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
