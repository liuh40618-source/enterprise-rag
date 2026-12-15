"""全量操作审计。

原则：
1. 审计失败绝不能让主操作失败——企业系统宁可丢一条日志，也不能让
   用户删文档失败。所以 record() 内部吞掉所有异常，只记 warning。
2. 敏感字段永不入日志。调用方只传资源标识和动作，不传 token/密码。
3. 用应用层写库而不是 DB 触发器：触发器拿不到 HTTP 上下文（IP/UA/actor），
   而且无法区分"系统自动同步"和"管理员手动操作"。
"""

from __future__ import annotations

import ipaddress
import logging
from typing import Any

from .. import db

logger = logging.getLogger(__name__)

# 动作枚举，统一命名便于查询与告警
ACTION_CREATE = "create"
ACTION_UPDATE = "update"
ACTION_DELETE = "delete"
ACTION_ENABLE = "enable"
ACTION_DISABLE = "disable"
ACTION_GRANT = "grant"
ACTION_REVOKE = "revoke"
ACTION_UPLOAD = "upload"
ACTION_SYNC = "sync"
ACTION_LOGIN = "login"
ACTION_LOGIN_FAILED = "login_failed"

# 资源类型
RES_DOCUMENT = "document"
RES_KB = "knowledge_base"
RES_USER = "user"
RES_EXTERNAL_LIBRARY = "external_library"
RES_SETTINGS = "settings"
RES_CONNECTOR = "connector"


async def record(
    tenant_id: str,
    action: str,
    resource_type: str,
    resource_id: str | None = None,
    *,
    actor: str = "admin",
    actor_role: str = "admin",
    summary: str = "",
    old_value: Any = None,
    new_value: Any = None,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> bool:
    """记一条审计。返回是否成功，永不抛异常。"""
    try:
        await db.execute(
            """
            INSERT INTO audit_log
                (tenant_id, actor, actor_role, action, resource_type, resource_id,
                 summary, old_value, new_value, ip_address, user_agent)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8::jsonb,$9::jsonb,$10::inet,$11)
            """,
            tenant_id, actor, actor_role, action, resource_type, resource_id,
            summary[:500] if summary else "",
            _json(old_value), _json(new_value), _ip(ip_address),
            (user_agent or "")[:500] or None,
        )
        return True
    except Exception as exc:                              # noqa: BLE001
        logger.warning("审计写入失败（不影响主操作）：%s", exc)
        return False


def _json(value: Any) -> Any:
    """与 runtime.py 同样：jsonb 列必须传原生值，传 str 会变成 JSON 字符串。"""
    return value


def _ip(value: str | None) -> str | None:
    """inet 列只收合法 IP；TestClient 的 'testclient' 等占位值直接丢弃。"""
    if not value:
        return None
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


async def query(
    tenant_id: str,
    *,
    limit: int = 50,
    offset: int = 0,
    action: str | None = None,
    resource_type: str | None = None,
    resource_id: str | None = None,
) -> list[dict]:
    """查审计日志。管理端排查问题用。"""
    where = ["tenant_id = $1"]
    args: list[Any] = [tenant_id]
    if action:
        args.append(action)
        where.append(f"action = ${len(args)}")
    if resource_type:
        args.append(resource_type)
        where.append(f"resource_type = ${len(args)}")
    if resource_id:
        args.append(resource_id)
        where.append(f"resource_id = ${len(args)}")
    args.extend([limit, offset])
    sql = (
        "SELECT id, tenant_id, actor, action, resource_type, resource_id, "
        "summary, old_value, new_value, created_at FROM audit_log "
        "WHERE " + " AND ".join(where) +
        f" ORDER BY created_at DESC, id DESC LIMIT ${len(args)-1} OFFSET ${len(args)}"
    )
    rows = await db.fetch(sql, *args)
    return [
        {
            **dict(r),
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        }
        for r in rows
    ]
