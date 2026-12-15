"""知识库范围与权限解析。

核心原则：**范围决定权永远在后端**。
前端传来的 kb_ids 只是"想要什么"，不是"能拿到什么"；后端先算出该用户
在租户内真正有权访问的 kb_id 集合，再与请求取交集。交集为空 = 查不到任何东西。

兼容策略：
- 租户没注册任何知识库（老数据）→ 视为单库模式，只放行 default。
- 一旦注册了知识库 → 必须存在 active 用户且有授权记录，否则一律拒绝（fail closed）。
"""

from __future__ import annotations

import logging
from typing import Any

from .. import db

logger = logging.getLogger(__name__)


async def list_tenant_kbs(tenant_id: str) -> list[dict[str, Any]]:
    rows = await db.fetch(
        """
        SELECT id, name, description, is_enabled
        FROM knowledge_bases WHERE tenant_id = $1
        ORDER BY is_enabled DESC, name, id
        """,
        tenant_id,
    )
    return [dict(r) for r in rows]


async def list_accessible_kbs(tenant_id: str, user_id: str) -> list[dict[str, Any]]:
    """返回该用户可见的知识库，供前端渲染选择器。"""
    tenant_kbs = await list_tenant_kbs(tenant_id)
    if not tenant_kbs:
        # 老租户：没有知识库注册表，对外仍表现为一个 default 库
        return [{"id": "default", "name": "默认知识库", "description": "", "is_enabled": True}]

    user = await db.fetchrow(
        "SELECT is_active FROM users WHERE tenant_id = $1 AND user_id = $2",
        tenant_id, user_id,
    )
    if not user or not user["is_active"]:
        return []

    granted = await db.fetch(
        """
        SELECT p.kb_id FROM kb_permissions p
        JOIN knowledge_bases k ON k.tenant_id = p.tenant_id AND k.id = p.kb_id
        WHERE p.tenant_id = $1 AND p.user_id = $2 AND k.is_enabled
        """,
        tenant_id, user_id,
    )
    allowed = {r["kb_id"] for r in granted}
    return [k for k in tenant_kbs if k["is_enabled"] and k["id"] in allowed]


async def resolve_allowed_kbs(
    tenant_id: str,
    user_id: str,
    requested_kb_ids: list[str] | None = None,
) -> list[str]:
    """算出本次查询真正允许访问的 kb_id 列表。

    requested_kb_ids 为用户勾选；None / 空列表表示查全部有权限的库。
    返回空列表表示无权访问任何库，调用方应直接返回空结果。
    """
    accessible = await list_accessible_kbs(tenant_id, user_id)
    allowed = [k["id"] for k in accessible]
    if not allowed:
        logger.info("拒绝检索：tenant=%s user=%s 无任何可访问知识库", tenant_id, user_id)
        return []

    if requested_kb_ids:
        wanted = {k for k in requested_kb_ids if k}
        if not wanted:
            return allowed
        intersected = [k for k in allowed if k in wanted]
        if len(intersected) != len(wanted):
            logger.info(
                "知识库范围收敛：tenant=%s user=%s 请求=%s 允许=%s 实际=%s",
                tenant_id, user_id, sorted(wanted), allowed, intersected,
            )
        return intersected

    return allowed


def route_kbs(query: str, accessible: list[dict[str, Any]]) -> list[str] | None:
    """轻量领域路由：只在知识库名字/描述与问题词面明显吻合时收窄范围。

    不确定就返回 None，让调用方在全部有权限的库里召回——宁可多召回，
    也不要因为猜错领域导致查不到。真正的语义路由应该交给单独的分类器。
    """
    if len(accessible) < 2:
        return None
    text = query.strip().lower()
    if not text:
        return None

    scored: list[tuple[int, str]] = []
    for kb in accessible:
        terms = {t.lower() for t in (kb.get("name", "") + " " + kb.get("description", "")).split() if len(t) >= 2}
        # 中文没有空格，额外把整串名字/描述作为子串匹配
        hit = sum(1 for t in terms if t in text)
        for field in ("name", "description"):
            value = (kb.get(field) or "").strip().lower()
            if value and len(value) >= 2 and value in text:
                hit += 2
        if hit:
            scored.append((hit, kb["id"]))

    if len(scored) == 1:
        return [scored[0][1]]
    return None
