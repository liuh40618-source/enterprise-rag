"""管理端接口：登录 + 概览可视化数据。

严格模式下必须配置 ADMIN_PASSWORD；免密只在 SECURITY_DEV_MODE=1 时允许。
token 用独立 ADMIN_SECRET 做 HMAC-SHA256 签名，无状态、不落库。
"""

from __future__ import annotations

import logging
from datetime import datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel

from .. import db
from ..config import settings
from ..services import evaluation, jobqueue, runtime, security

logger = logging.getLogger(__name__)
router = APIRouter()


# ---------- token ----------

def issue_token() -> tuple[str, int]:
    return security.issue_admin_token()


def verify_token(token: str) -> bool:
    return security.verify_admin_token(token)


def _bearer(authorization: str | None) -> str | None:
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    return authorization.split(" ", 1)[1].strip() or None


async def require_admin(authorization: str | None = Header(default=None)) -> None:
    if not verify_token(_bearer(authorization)):
        raise HTTPException(status_code=401, detail="缺少管理端登录凭证或登录已过期")


async def optional_admin(authorization: str | None = Header(default=None)) -> bool:
    """写接口鉴权：严格模式必须带有效 token；仅调试模式放行匿名。"""
    if verify_token(_bearer(authorization)):
        return True
    if settings.security_dev_mode:
        return False
    raise HTTPException(status_code=401, detail="缺少管理端登录凭证")


async def audit_context(request: Request, authorization: str | None = Header(default=None)) -> dict:
    """给审计提供操作者上下文。取不到就降级为 anonymous，不阻断请求。"""
    token = _bearer(authorization)
    payload = security.decode(token)
    return {
        "actor": (payload.get("tenant") or "admin") if payload else "anonymous",
        "actor_role": "admin" if security.verify_admin_token(token) else "anonymous",
        "ip_address": request.client.host if request.client else None,
        "user_agent": request.headers.get("user-agent"),
    }


def require_scope(tenant_id: str, token: str | None) -> None:
    """租户范围校验。用于 tenant_id 藏在 body 里、依赖注入拿不到的接口。

    全局 token（tenant='*'）放行；租户限定 token 只能操作自己的租户。
    """
    if not security.admin_can_write(token, tenant_id):
        raise HTTPException(status_code=403, detail="该管理凭证无权操作此租户")


@router.post("/evaluations", status_code=202, dependencies=[Depends(require_admin)])
async def evaluate(body: evaluation.Batch, authorization: str | None = Header(None)) -> dict:
    require_scope(body.tenant_id, _bearer(authorization))
    job_id = await jobqueue.enqueue(
        jobqueue.JOB_EVALUATE, body.tenant_id, {"batch": body.model_dump(mode="json")}
    )
    return {"id": job_id}


@router.get("/evaluations", dependencies=[Depends(require_admin)])
async def list_evaluations(tenant_id: str = "default", authorization: str | None = Header(None)) -> list:
    require_scope(tenant_id, _bearer(authorization))
    rows = await db.fetch(
        """SELECT id, status, created_at, payload->'batch'->>'name' AS name,
                  payload->'batch'->>'ranking' AS ranking, payload->'report'->'summary' AS summary,
                  payload->'report'->>'dataset_hash' AS dataset_hash,
                  payload->'batch'->>'answers' AS answers
           FROM async_jobs WHERE tenant_id=$1 AND job_type=$2 ORDER BY created_at DESC LIMIT 50""",
        tenant_id, jobqueue.JOB_EVALUATE,
    )
    return [dict(row) for row in rows]


@router.get("/evaluations/{job_id}", dependencies=[Depends(require_admin)])
async def evaluation_detail(job_id: str, tenant_id: str = "default",
                            authorization: str | None = Header(None)) -> dict:
    require_scope(tenant_id, _bearer(authorization))
    row = await db.fetchrow(
        """SELECT payload FROM async_jobs
           WHERE tenant_id=$1 AND job_type=$2 AND id::text=$3""",
        tenant_id, jobqueue.JOB_EVALUATE, job_id,
    )
    if not row:
        raise HTTPException(404, "评测记录不存在")
    return row["payload"]


# ---------- 登录 ----------

class LoginRequest(BaseModel):
    password: str = ""


def _check_password(password: str) -> tuple[bool, str]:
    """返回 (是否通过, 使用的验证方式)。hash 优先，明文仅作兼容回退。"""
    if settings.admin_password_hash:
        ok, _needs_rehash = security.verify_password(password, settings.admin_password_hash)
        return ok, "hash"
    if settings.admin_password:
        # 明文比对仅保留给本地开发；生产由配置门禁拦住
        import hmac
        return hmac.compare_digest(password, settings.admin_password), "plaintext"
    return False, "none"


@router.post("/login")
async def login(body: LoginRequest, request: Request) -> dict:
    from ..services import audit

    passwordless = (
        settings.admin_allow_passwordless
        and not settings.admin_password_hash
        and not settings.admin_password
    )
    if not passwordless:
        ok, _how = _check_password(body.password)
        if not ok:
            await audit.record(
                settings.default_tenant_id, audit.ACTION_LOGIN_FAILED, "auth", "admin",
                summary="管理端登录失败：口令错误",
                ip_address=request.client.host if request.client else None,
                user_agent=request.headers.get("user-agent"),
            )
            raise HTTPException(status_code=401, detail="密码不正确")
    token, expires = issue_token()
    logger.info("管理端登录成功（%s）", "免密模式" if passwordless else "密码校验")
    await audit.record(
        settings.default_tenant_id, audit.ACTION_LOGIN, "auth", "admin",
        summary="管理端登录成功" + ("（免密）" if passwordless else ""),
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    return {
        "token": token,
        "passwordless": passwordless,
        "expires_at": datetime.fromtimestamp(expires).isoformat(timespec="seconds"),
    }


@router.get("/session")
async def session(_: None = Depends(require_admin)) -> dict:
    return {"ok": True, "passwordless": settings.admin_allow_passwordless and not settings.admin_password}


@router.get("/user-ticket")
async def admin_user_ticket(
    tenant_id: str = "default", user_id: str = "anonymous",
    authorization: str | None = Header(default=None),
) -> dict:
    """管理端为指定租户/用户签发短期票据，用于调试或受控接入。

    租户限定 token 只能给自己租户签票据，防止委托管理员越权扩权。
    """
    if not security.admin_can_write(_bearer(authorization), tenant_id):
        raise HTTPException(status_code=403, detail="该管理凭证无权操作此租户")
    ticket, expires = security.issue_user_ticket(tenant_id, user_id)
    return {
        "ticket": ticket,
        "tenant_id": tenant_id,
        "user_id": user_id,
        "expires_at": datetime.fromtimestamp(expires).isoformat(timespec="seconds"),
    }


# ---------- 概览 ----------

@router.get("/overview")
async def overview(
    tenant_id: str = "default", authorization: str | None = Header(default=None),
) -> dict:
    if not security.admin_can_write(_bearer(authorization), tenant_id):
        raise HTTPException(status_code=403, detail="该管理凭证无权查看此租户")
    counts = await db.fetchrow(
        """
        SELECT
          (SELECT count(*) FROM documents WHERE tenant_id = $1)                       AS documents,
          (SELECT count(*) FROM documents WHERE tenant_id = $1 AND status = 'ready')  AS ready,
          (SELECT count(*) FROM documents WHERE tenant_id = $1 AND status = 'failed') AS failed,
          (SELECT coalesce(sum(size_bytes), 0) FROM documents WHERE tenant_id = $1)   AS total_bytes,
          (SELECT count(*) FROM chunks WHERE tenant_id = $1)                          AS chunks,
          (SELECT count(*) FROM conversations WHERE tenant_id = $1)                   AS conversations,
          (SELECT count(*) FROM memories WHERE tenant_id = $1)                        AS memories,
          (SELECT count(*) FROM async_jobs
            WHERE tenant_id = $1 AND status = 'queued')                              AS jobs_queued,
          (SELECT count(*) FROM async_jobs
            WHERE tenant_id = $1 AND status = 'running')                             AS jobs_running,
          (SELECT count(*) FROM async_jobs
            WHERE tenant_id = $1 AND status = 'failed')                              AS jobs_failed
        """,
        tenant_id,
    )

    messages = await db.fetchrow(
        """
        SELECT count(*) AS total,
               count(*) FILTER (WHERE m.role = 'user') AS questions
        FROM conversation_messages m
        JOIN conversations c ON c.id = m.conversation_id
        WHERE c.tenant_id = $1
        """,
        tenant_id,
    )

    # 文档类型分布：取扩展名，没扩展名的归 other
    doc_types = await db.fetch(
        """
        SELECT lower(coalesce(nullif(substring(filename from '\\.([^.]+)$'), ''), 'other')) AS ext,
               count(*) AS count
        FROM documents WHERE tenant_id = $1
        GROUP BY 1 ORDER BY 2 DESC, 1
        """,
        tenant_id,
    )

    # 近 7 天提问量，用 generate_series 补齐没有数据的日期
    daily = await db.fetch(
        """
        SELECT to_char(d.day, 'MM-DD') AS label, count(q.id) AS count
        FROM generate_series(current_date - 6, current_date, interval '1 day') AS d(day)
        LEFT JOIN (
            SELECT m.id, m.created_at
            FROM conversation_messages m
            JOIN conversations c ON c.id = m.conversation_id
            WHERE c.tenant_id = $1 AND m.role = 'user'
        ) q ON q.created_at::date = d.day
        GROUP BY d.day ORDER BY d.day
        """,
        tenant_id,
    )

    recent_documents = await db.fetch(
        """
        SELECT id, filename, status, chunk_count, size_bytes, created_at
        FROM documents WHERE tenant_id = $1
        ORDER BY created_at DESC LIMIT 5
        """,
        tenant_id,
    )

    recent_conversations = await db.fetch(
        """
        SELECT c.id, c.title, c.created_at,
               (SELECT count(*) FROM conversation_messages m
                 WHERE m.conversation_id = c.id) AS message_count
        FROM conversations c WHERE c.tenant_id = $1
        ORDER BY c.created_at DESC LIMIT 5
        """,
        tenant_id,
    )

    return {
        "tenant_id": tenant_id,
        "counts": {
            "documents": counts["documents"],
            "ready": counts["ready"],
            "failed": counts["failed"],
            # sum(bigint) 在 asyncpg 里是 Decimal，直接序列化会变成字符串，
            # 前端拿到 "388" 再做算术就会炸，这里统一转成 int
            "total_bytes": int(counts["total_bytes"] or 0),
            "chunks": counts["chunks"],
            "conversations": counts["conversations"],
            "messages": messages["total"] if messages else 0,
            "questions": messages["questions"] if messages else 0,
            "memories": counts["memories"],
            "jobs_queued": counts["jobs_queued"],
            "jobs_running": counts["jobs_running"],
            "jobs_failed": counts["jobs_failed"],
        },
        "doc_types": [{"ext": r["ext"], "count": r["count"]} for r in doc_types],
        "daily_questions": [{"label": r["label"], "count": r["count"]} for r in daily],
        "recent_documents": [
            {
                "id": str(r["id"]),
                "filename": r["filename"],
                "status": r["status"],
                "chunk_count": r["chunk_count"],
                "size_bytes": r["size_bytes"],
                "created_at": r["created_at"].isoformat(timespec="seconds"),
            }
            for r in recent_documents
        ],
        "recent_conversations": [
            {
                "id": str(r["id"]),
                "title": r["title"],
                "message_count": r["message_count"],
                "created_at": r["created_at"].isoformat(timespec="seconds"),
            }
            for r in recent_conversations
        ],
    }


# ---------- 运行时参数 ----------

class SettingsUpdate(BaseModel):
    tenant_id: str = "default"
    # 只传要改的字段，没传的保持不变
    values: dict[str, float | int | bool | str] = {}


@router.get("/settings")
async def get_settings(tenant_id: str = "default", _: None = Depends(require_admin)) -> dict:
    """返回全部可调参数：当前生效值、默认值、是否被覆盖、取值范围。"""
    resolved = await runtime.get_settings(tenant_id)
    return {
        "tenant_id": tenant_id,
        "items": runtime.describe(tenant_id, resolved),
        "audit": await runtime.audit_log(tenant_id, limit=15),
    }


@router.put("/settings")
async def put_settings(body: SettingsUpdate, _: None = Depends(require_admin)) -> dict:
    try:
        resolved = await runtime.update_settings(body.tenant_id, body.values)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "tenant_id": body.tenant_id,
        "items": runtime.describe(body.tenant_id, resolved),
        "audit": await runtime.audit_log(body.tenant_id, limit=15),
        "message": f"已更新 {len(body.values)} 项参数，下一轮问答立即生效",
    }


@router.delete("/settings")
async def delete_settings(
    tenant_id: str = "default",
    keys: str = Query(default="", description="逗号分隔的参数名，留空=恢复全部默认"),
    _: None = Depends(require_admin),
) -> dict:
    key_list = [k.strip() for k in keys.split(",") if k.strip()] or None
    resolved = await runtime.reset_settings(tenant_id, key_list)
    return {
        "tenant_id": tenant_id,
        "items": runtime.describe(tenant_id, resolved),
        "audit": await runtime.audit_log(tenant_id, limit=15),
        "message": "已恢复默认值" if key_list is None else f"已恢复 {len(key_list)} 项默认值",
    }


@router.get("/settings/preview-prompt")
async def preview_prompt(
    tenant_id: str = "default",
    strictness: int | None = None,
    _: None = Depends(require_admin),
) -> dict:
    """把当前档位的系统提示词原文给管理端看，改严格度前先确认措辞。"""
    resolved = await runtime.get_settings(tenant_id)
    level = int(strictness if strictness is not None else resolved.get("strictness", 3))
    from ..services.llm import system_prompt

    return {"strictness": level, "system_prompt": system_prompt(level)}


# ---------- 全量审计日志 ----------

@router.get("/audit")
async def list_audit(
    tenant_id: str = "default",
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    action: str | None = None,
    resource_type: str | None = None,
    resource_id: str | None = None,
    _: None = Depends(require_admin),
) -> dict:
    """全量操作审计。参数变更的历史仍在 settings 接口下。"""
    from ..services import audit
    rows = await audit.query(
        tenant_id, limit=limit, offset=offset, action=action,
        resource_type=resource_type, resource_id=resource_id,
    )
    return {"tenant_id": tenant_id, "items": rows, "count": len(rows)}
