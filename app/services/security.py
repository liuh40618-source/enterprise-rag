"""统一签名与安全策略：管理端 token、用户票据、Origin 白名单。

严格模式下不再回退到 LLM_API_KEY 作为签名密钥；本地调试模式由
SECURITY_DEV_MODE=1 显式放开，避免"默认不安全"。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

from ..config import settings

_EPHEMERAL_SECRET = secrets.token_urlsafe(32)

# OWASP 建议 PBKDF2-HMAC-SHA256 至少 600000 次迭代（2023 版）
PBKDF2_ITERATIONS = 600_000
_PASSWORD_ALGO = "pbkdf2_sha256"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _secret() -> bytes:
    secret = (settings.admin_secret or "").strip()
    if secret:
        return secret.encode()
    if settings.security_dev_mode:
        return _EPHEMERAL_SECRET.encode()
    raise RuntimeError("ADMIN_SECRET 未配置，拒绝以不安全密钥签发凭证")


def sign(payload: dict[str, Any]) -> str:
    body = _b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
    sig = _b64(hmac.new(_secret(), body.encode(), hashlib.sha256).digest())
    return f"{body}.{sig}"


def decode(token: str | None) -> dict[str, Any] | None:
    if not token:
        return None
    try:
        body, sig = token.split(".", 1)
    except ValueError:
        return None
    expected = _b64(hmac.new(_secret(), body.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        payload = json.loads(_unb64(body))
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or int(payload.get("exp", 0)) <= time.time():
        return None
    return payload


# ---------------------------------------------------------------- 口令哈希

def hash_password(password: str, iterations: int = PBKDF2_ITERATIONS) -> str:
    """生成可存进 .env 的口令哈希。

    格式：pbkdf2_sha256$迭代次数$salt$hash
    用标准库实现，不引入 bcrypt/passlib 依赖——少一个供应链面。
    """
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"{_PASSWORD_ALGO}${iterations}${_b64(salt)}${_b64(dk)}"


def verify_password(password: str, stored: str) -> tuple[bool, bool]:
    """校验口令。返回 (是否通过, 是否需要按更高迭代数重新哈希)。"""
    try:
        algo, iter_s, salt_s, hash_s = stored.strip().split("$", 3)
        if algo != _PASSWORD_ALGO:
            return False, False
        iterations = int(iter_s)
        if iterations < 1 or iterations > 10_000_000:
            return False, False
        expected = _unb64(hash_s)
        actual = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), _unb64(salt_s), iterations
        )
        return hmac.compare_digest(actual, expected), iterations < PBKDF2_ITERATIONS
    except (ValueError, TypeError, UnicodeDecodeError):
        return False, False


def issue_admin_token(tenant_id: str | None = None) -> tuple[str, int]:
    """签发管理端 token。

    tenant_id 是**可写范围**：
    - 具体租户：只能管这个租户（委托管理场景）
    - '*'：全局管理员，可管所有租户
    - None：默认 '*'，兼容现有登录流程

    注意：不写 tenant 字段的旧 token 会被 admin_can_write 视为无效，
    这是 fail-closed 的一部分——不能因为字段缺失就默认给全局权限。
    """
    scope = "*" if tenant_id is None else tenant_id
    now = int(time.time())
    exp = now + settings.admin_token_ttl
    return sign({"role": "admin", "tenant": scope, "iat": now, "exp": exp}), exp


def verify_admin_token(token: str | None) -> bool:
    payload = decode(token)
    return bool(payload and payload.get("role") == "admin")


def admin_can_write(token: str | None, tenant_id: str) -> bool:
    """判断 admin token 是否有权写指定租户。

    用户票据、伪造 token、缺少 tenant 声明的老 token 一律拒绝。
    """
    payload = decode(token)
    if not payload or payload.get("role") != "admin":
        return False
    scope = payload.get("tenant")
    if not isinstance(scope, str):
        return False           # 老 token 无声明 → fail closed
    return scope == "*" or scope == tenant_id


def admin_tenant_scope(token: str | None) -> str | None:
    """读 token 的租户范围，供接口做数据过滤。"""
    payload = decode(token)
    if not payload or payload.get("role") != "admin":
        return None
    scope = payload.get("tenant")
    return scope if isinstance(scope, str) else None


def issue_user_ticket(tenant_id: str, user_id: str) -> tuple[str, int]:
    exp = int(time.time()) + settings.user_ticket_ttl
    return sign({"role": "user", "tenant": tenant_id, "user": user_id,
                 "iat": int(time.time()), "exp": exp}), exp


def decode_user_ticket(token: str | None) -> dict[str, Any] | None:
    payload = decode(token)
    if not payload or payload.get("role") != "user":
        return None
    if not isinstance(payload.get("tenant"), str) or not isinstance(payload.get("user"), str):
        return None
    return payload


def cors_origins() -> list[str]:
    if settings.security_dev_mode:
        return ["*"]
    return [o.strip() for o in settings.cors_allow_origins.split(",") if o.strip()]


def origin_allowed(origin: str | None) -> bool:
    if settings.security_dev_mode:
        return True
    if not origin:
        return False
    return origin in cors_origins()
