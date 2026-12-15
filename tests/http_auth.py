"""集成测试用的本机鉴权头（严格模式下也能跑）。

这只是测试辅助：用与服务端相同的 ADMIN_SECRET 直接签发 token / 用户票据，
避免测试去猜 .env 里的管理密码。生产代码里没有任何绕过鉴权的后门。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.services import security  # noqa: E402


def user_headers(tenant_id: str = "default", user_id: str = "anonymous") -> dict[str, str]:
    """用户端票据：身份中间件要求每个 /api/v1 请求都带。"""
    ticket, _ = security.issue_user_ticket(tenant_id, user_id)
    return {"X-RAG-Ticket": ticket}


def admin_headers(tenant_id: str = "*") -> dict[str, str]:
    """管理端 token：写接口要求，租户 '*' 表示全局管理员。"""
    token, _ = security.issue_admin_token(tenant_id)
    return {"Authorization": f"Bearer {token}"}


def api_headers(tenant_id: str = "default", user_id: str = "anonymous") -> dict[str, str]:
    """同时带管理 token 与用户票据，覆盖读写接口。"""
    return {**user_headers(tenant_id, user_id), **admin_headers()}
