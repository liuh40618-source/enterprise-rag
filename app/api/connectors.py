"""外部平台连接器 API：推送、问答后推送、接收平台消息回调。"""

from __future__ import annotations

import hmac
import os

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..config import settings
from ..connectors import ConnectorError, get_connector, platform_status
from ..schemas import AskRequest
from ..services import qa
from .admin import optional_admin

router = APIRouter(prefix="/connectors", tags=["外部连接器"])
Guarded = Depends(optional_admin)


class SendRequest(BaseModel):
    text: str = Field(min_length=1, max_length=8000)


class ChannelAskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=4000)
    tenant_id: str = "default"
    top_k: int = Field(default=8, ge=1, le=30)
    include_sources: bool = True


def _format_answer(answer, include_sources: bool) -> str:
    text = answer.answer
    if include_sources and answer.sources:
        refs = "、".join(f"[{s.index}] {s.filename}" for s in answer.sources[:5])
        text += f"\n\n参考来源：{refs}"
    return text


def _ready(platform: str):
    connector = get_connector(platform)
    if not connector.configured():
        raise ConnectorError(f"{platform} 未配置凭证，请检查对应的环境变量")
    return connector


@router.get("")
async def list_connectors() -> list[dict]:
    """列出平台及配置状态。任何凭证值都不会出现在响应里。"""
    return platform_status()


@router.post("/{platform}/send")
async def send_text(platform: str, body: SendRequest, _: bool = Guarded) -> dict:
    """直接推送一条文本到平台群。"""
    try:
        connector = _ready(platform)
        result = await connector.send_text(body.text)
        return {"platform": platform, "delivered": True, "result": result}
    except (ConnectorError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{platform}/ask")
async def ask_and_send(platform: str, body: ChannelAskRequest, _: bool = Guarded) -> dict:
    """走完整 RAG 问答，把带引用的答案推送到平台群。"""
    try:
        connector = _ready(platform)
        answer = await qa.ask(AskRequest(
            query=body.question,
            tenant_id=body.tenant_id,
            top_k=body.top_k,
            include_sources=body.include_sources,
        ))
        result = await connector.send_text(_format_answer(answer, body.include_sources))
        return {
            "platform": platform,
            "delivered": True,
            "answer": answer.answer,
            "conversation_id": str(answer.conversation_id) if answer.conversation_id else None,
            "result": result,
        }
    except (ConnectorError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{platform}/webhook")
async def platform_webhook(platform: str, payload: dict, request: Request) -> dict:
    """接收平台消息回调，自动问答并回复到同一个群。

    严格模式要求 X-Webhook-Secret 与 CONNECTOR_WEBHOOK_SECRET 一致。
    """
    if not settings.security_dev_mode:
        secret = os.getenv("CONNECTOR_WEBHOOK_SECRET", "").strip()
        supplied = request.headers.get("x-webhook-secret", "")
        if not secret or not hmac.compare_digest(supplied, secret):
            raise HTTPException(status_code=401, detail="回调签名校验失败")
    try:
        connector = _ready(platform)
        question = connector.extract_question(payload)
        if not question:
            return {"ignored": True, "reason": "回调中没有可处理的文本消息"}
        tenant_id = payload.get("tenant_id") or "default"
        answer = await qa.ask(AskRequest(query=question, tenant_id=tenant_id, top_k=8))
        await connector.send_text(_format_answer(answer, True))
        return {"answered": True, "question": question, "answer": answer.answer}
    except (ConnectorError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
