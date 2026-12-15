"""OAuth 账号授权：state 管理、token 存取、连接状态。"""

from __future__ import annotations

import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from .. import db

logger = logging.getLogger(__name__)


async def create_state(tenant_id: str, provider: str) -> str:
    state = secrets.token_urlsafe(24)
    await db.execute(
        "INSERT INTO oauth_states (state, tenant_id, provider) VALUES ($1, $2, $3)",
        state, tenant_id, provider,
    )
    return state


async def consume_state(state: str, provider: str) -> str | None:
    """一次性使用，取到就删；provider 不匹配直接失败。"""
    row = await db.fetchrow(
        "DELETE FROM oauth_states WHERE state=$1 AND provider=$2 "
        "AND created_at > now() - interval '10 minutes' RETURNING tenant_id",
        state, provider,
    )
    return row["tenant_id"] if row else None


async def save_account(
    tenant_id: str, provider: str, token: dict[str, Any],
    account_id: str | None = None, account_name: str | None = None,
) -> None:
    expires_in = int(token.get("expires_in") or 0)
    expires_at = (
        datetime.now(timezone.utc) + timedelta(seconds=expires_in) if expires_in else None
    )
    await db.execute(
        """
        INSERT INTO external_accounts
            (tenant_id, provider, account_id, account_name,
             access_token, refresh_token, expires_at, scope, updated_at)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, now())
        ON CONFLICT (tenant_id, provider) DO UPDATE SET
            account_id = EXCLUDED.account_id,
            account_name = EXCLUDED.account_name,
            access_token = EXCLUDED.access_token,
            refresh_token = EXCLUDED.refresh_token,
            expires_at = EXCLUDED.expires_at,
            scope = EXCLUDED.scope,
            updated_at = now()
        """,
        tenant_id, provider, account_id, account_name,
        token["access_token"], token.get("refresh_token"),
        expires_at, token.get("scope"),
    )


async def get_token(tenant_id: str, provider: str) -> str | None:
    row = await db.fetchrow(
        "SELECT access_token, expires_at FROM external_accounts "
        "WHERE tenant_id=$1 AND provider=$2",
        tenant_id, provider,
    )
    if row is None:
        return None
    expires_at = row["expires_at"]
    if expires_at and expires_at <= datetime.now(timezone.utc):
        logger.warning("%s 的 %s 授权已过期，需要重新登录", tenant_id, provider)
        return None
    return row["access_token"]


async def account_status(tenant_id: str, provider: str) -> dict:
    row = await db.fetchrow(
        "SELECT provider, account_id, account_name, expires_at, scope, created_at, updated_at "
        "FROM external_accounts WHERE tenant_id=$1 AND provider=$2",
        tenant_id, provider,
    )
    if row is None:
        return {"provider": provider, "connected": False}
    expires_at = row["expires_at"]
    expired = bool(expires_at and expires_at <= datetime.now(timezone.utc))
    return {
        "provider": provider,
        "connected": not expired,
        "expired": expired,
        "account_id": row["account_id"],
        "account_name": row["account_name"],
        "expires_at": expires_at.isoformat() if expires_at else None,
        "scope": row["scope"],
        "connected_at": row["created_at"].isoformat() if row["created_at"] else None,
    }


async def delete_account(tenant_id: str, provider: str) -> bool:
    result = await db.execute(
        "DELETE FROM external_accounts WHERE tenant_id=$1 AND provider=$2",
        tenant_id, provider,
    )
    return result != "DELETE 0"
