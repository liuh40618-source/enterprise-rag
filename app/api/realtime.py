"""实时双向通道：WebSocket。

客户端 -> 服务端：
  {"type":"ping"}
  {"type":"ask","query":"...","request_id":"...","conversation_id":null,"kb_ids":[],"top_k":8}
  {"type":"subscribe","stats":true|false,"interval":秒}   # 控制状态推送

服务端 -> 客户端：
  {"type":"hello","tenant_id":"...","ts":...}
  {"type":"stats","data":{...},"jobs":[...],"ts":...}
  {"type":"ack","request_id":"...","status":"accepted|busy"}
  {"type":"event","event":"sources|delta|done","data":"...","request_id":"..."}
  {"type":"ask_done","request_id":"..."}
  {"type":"error","message":"...","request_id":"..."}
  {"type":"pong","ts":...}
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from ..config import settings
from ..schemas import AskRequest
from ..services import qa, realtime, security

logger = logging.getLogger(__name__)
router = APIRouter(tags=["实时通道"])


def _now() -> float:
    return time.time()


async def _send(ws: WebSocket, payload: dict[str, Any]) -> None:
    await ws.send_text(json.dumps(payload, ensure_ascii=False))


async def _stats_loop(ws: WebSocket, tenant_id: str, state: dict[str, Any]) -> None:
    """定时推送系统状态与最近任务；出错不中断连接。"""
    try:
        while True:
            await asyncio.sleep(state["interval"])
            if not state["stats_on"]:
                continue
            try:
                data = await realtime.system_stats(tenant_id)
                jobs = await realtime.recent_jobs(tenant_id)
                await _send(ws, {"type": "stats", "data": data, "jobs": jobs, "ts": _now()})
            except Exception:  # noqa: BLE001 - 推送失败不应杀掉连接
                logger.exception("WebSocket 状态推送失败")
    except asyncio.CancelledError:
        return


@router.websocket("/ws")
async def realtime_ws(ws: WebSocket) -> None:
    tenant_id = ws.query_params.get("tenant") or settings.default_tenant_id
    user_id = settings.default_user_id
    if not settings.security_dev_mode:
        if not security.origin_allowed(ws.headers.get("origin")):
            await ws.close(code=1008, reason="来源不被允许")
            return
        auth = ws.headers.get("authorization")
        admin_token = auth.split(" ", 1)[1].strip() if auth and auth.lower().startswith("bearer ") else None
        ticket = ws.query_params.get("ticket")
        identity = security.decode_user_ticket(ticket)
        if identity is not None:
            tenant_id, user_id = identity["tenant"], identity["user"]
        elif security.verify_admin_token(admin_token):
            tenant_id = ws.query_params.get("tenant") or settings.default_tenant_id
        else:
            await ws.close(code=1008, reason="缺少有效凭证")
            return
    await ws.accept()
    await _send(ws, {"type": "hello", "tenant_id": tenant_id, "ts": _now()})

    state: dict[str, Any] = {"stats_on": True, "interval": 3.0, "busy": False}
    stats_task = asyncio.create_task(_stats_loop(ws, tenant_id, state))

    try:
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except ValueError:
                await _send(ws, {"type": "error", "message": "消息不是合法 JSON"})
                continue

            if not isinstance(msg, dict):
                await _send(ws, {"type": "error", "message": "消息必须是 JSON 对象"})
                continue

            mtype = msg.get("type")
            req_id = msg.get("request_id")

            if mtype == "ping":
                await _send(ws, {"type": "pong", "ts": _now()})

            elif mtype == "subscribe":
                if "stats" in msg:
                    state["stats_on"] = bool(msg["stats"])
                if "interval" in msg:
                    try:
                        state["interval"] = max(1.0, min(30.0, float(msg["interval"])))
                    except (TypeError, ValueError):
                        pass
                await _send(ws, {
                    "type": "subscribed", "stats": state["stats_on"],
                    "interval": state["interval"],
                })

            elif mtype == "ask":
                query = str(msg.get("query") or "").strip()
                if not query:
                    await _send(ws, {"type": "error", "message": "query 不能为空", "request_id": req_id})
                    continue
                if state["busy"]:
                    await _send(ws, {"type": "ack", "request_id": req_id, "status": "busy"})
                    continue

                state["busy"] = True
                await _send(ws, {"type": "ack", "request_id": req_id, "status": "accepted"})
                try:
                    req = AskRequest(
                        query=query,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        top_k=msg.get("top_k"),
                        include_sources=msg.get("include_sources", True),
                        conversation_id=msg.get("conversation_id"),
                        kb_ids=msg.get("kb_ids") or [],
                    )
                    async for event, data in qa.ask_stream(req):
                        await _send(ws, {
                            "type": "event", "event": event,
                            "data": data, "request_id": req_id,
                        })
                    await _send(ws, {"type": "ask_done", "request_id": req_id})
                except Exception:  # noqa: BLE001 - 把脱敏错误回给前端
                    logger.exception("WebSocket 问答失败")
                    await _send(ws, {
                        "type": "error", "message": "回答生成失败，请稍后重试", "request_id": req_id,
                    })
                finally:
                    state["busy"] = False

            else:
                await _send(ws, {"type": "error", "message": f"未知消息类型：{mtype}"})

    except WebSocketDisconnect:
        pass
    finally:
        stats_task.cancel()
        try:
            await stats_task
        except asyncio.CancelledError:
            pass
