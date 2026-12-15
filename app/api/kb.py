"""知识库注册与授权管理（管理端使用）。

读接口开放（前端要渲染选择器），写接口要求管理端 token——
否则任何人都能给自己授权、把知识库停用。
`ADMIN_ALLOW_ANON_WRITE=1` 时放行（本地调试默认开启），生产要关掉。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .. import db
from ..services import access
from .admin import audit_context, optional_admin

router = APIRouter(prefix="/kb", tags=["知识库与权限"])

Guarded = Depends(optional_admin)


class KBIn(BaseModel):
    tenant_id: str = "default"
    id: str
    name: str
    description: str = ""


class UserIn(BaseModel):
    tenant_id: str = "default"
    user_id: str
    display_name: str = ""
    role: str = "viewer"
    dept: str = ""


class GrantIn(BaseModel):
    tenant_id: str = "default"
    user_id: str
    kb_id: str


@router.get("/list")
async def list_kbs(tenant_id: str = "default") -> list[dict]:
    return await access.list_tenant_kbs(tenant_id)


@router.post("/create", status_code=201)
async def create_kb(body: KBIn, _: bool = Guarded) -> dict:
    if not body.id.strip() or not body.name.strip():
        raise HTTPException(status_code=400, detail="id 和 name 不能为空")
    result = await db.execute(
        "INSERT INTO knowledge_bases (tenant_id, id, name, description) VALUES ($1,$2,$3,$4) "
        "ON CONFLICT (tenant_id, id) DO UPDATE SET name=EXCLUDED.name, description=EXCLUDED.description",
        body.tenant_id, body.id.strip(), body.name.strip(), body.description,
    )
    return {"id": body.id, "created": result.endswith("1")}


@router.put("/{kb_id}/enabled")
async def set_kb_enabled(
    kb_id: str, enabled: bool, tenant_id: str = "default", _: bool = Guarded,
) -> dict:
    result = await db.execute(
        "UPDATE knowledge_bases SET is_enabled=$3 WHERE tenant_id=$1 AND id=$2",
        tenant_id, kb_id, enabled,
    )
    if result == "UPDATE 0":
        raise HTTPException(status_code=404, detail="知识库不存在")
    return {"id": kb_id, "is_enabled": enabled}


@router.get("/users")
async def list_users(tenant_id: str = "default") -> list[dict]:
    rows = await db.fetch(
        "SELECT user_id, display_name, role, dept, is_active FROM users "
        "WHERE tenant_id=$1 ORDER BY user_id", tenant_id,
    )
    return [dict(r) for r in rows]


@router.post("/users", status_code=201)
async def upsert_user(body: UserIn, _: bool = Guarded) -> dict:
    result = await db.execute(
        "INSERT INTO users (tenant_id, user_id, display_name, role, dept) VALUES ($1,$2,$3,$4,$5) "
        "ON CONFLICT (tenant_id, user_id) DO UPDATE SET "
        "display_name=EXCLUDED.display_name, role=EXCLUDED.role, dept=EXCLUDED.dept, is_active=TRUE",
        body.tenant_id, body.user_id, body.display_name, body.role, body.dept,
    )
    return {"user_id": body.user_id, "created": result.endswith("1")}


@router.get("/grants")
async def list_grants(tenant_id: str = "default") -> list[dict]:
    """全部授权关系，管理端用来渲染权限矩阵。"""
    rows = await db.fetch(
        "SELECT user_id, kb_id FROM kb_permissions WHERE tenant_id=$1 "
        "ORDER BY user_id, kb_id", tenant_id,
    )
    return [dict(r) for r in rows]


@router.post("/grant", status_code=201)
async def grant(
    body: GrantIn, ctx: dict = Depends(audit_context), _: bool = Guarded,
) -> dict:
    from ..services import audit

    kb = await db.fetchrow(
        "SELECT 1 FROM knowledge_bases WHERE tenant_id=$1 AND id=$2", body.tenant_id, body.kb_id
    )
    if not kb:
        raise HTTPException(status_code=404, detail="知识库不存在")
    user = await db.fetchrow(
        "SELECT 1 FROM users WHERE tenant_id=$1 AND user_id=$2", body.tenant_id, body.user_id
    )
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")
    await db.execute(
        "INSERT INTO kb_permissions (tenant_id, user_id, kb_id) VALUES ($1,$2,$3) "
        "ON CONFLICT DO NOTHING", body.tenant_id, body.user_id, body.kb_id,
    )
    await audit.record(
        body.tenant_id, audit.ACTION_GRANT, audit.RES_USER, body.user_id,
        actor=ctx["actor"], actor_role=ctx["actor_role"],
        ip_address=ctx["ip_address"], user_agent=ctx["user_agent"],
        summary=f"授权用户 {body.user_id} 访问知识库 {body.kb_id}",
        new_value={"kb_id": body.kb_id},
    )
    return {"user_id": body.user_id, "kb_id": body.kb_id}


@router.delete("/revoke", status_code=204)
async def revoke(
    body: GrantIn, ctx: dict = Depends(audit_context), _: bool = Guarded,
) -> None:
    from ..services import audit

    await db.execute(
        "DELETE FROM kb_permissions WHERE tenant_id=$1 AND user_id=$2 AND kb_id=$3",
        body.tenant_id, body.user_id, body.kb_id,
    )
    await audit.record(
        body.tenant_id, audit.ACTION_REVOKE, audit.RES_USER, body.user_id,
        actor=ctx["actor"], actor_role=ctx["actor_role"],
        ip_address=ctx["ip_address"], user_agent=ctx["user_agent"],
        summary=f"撤销用户 {body.user_id} 对知识库 {body.kb_id} 的访问",
        old_value={"kb_id": body.kb_id},
    )
