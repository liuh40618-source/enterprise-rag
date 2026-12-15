"""阶段1 安全测试：口令哈希 + token 租户绑定 + 跨租户写拦截。

纯离线：只测安全原语与依赖注入逻辑，不连数据库。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import Settings, settings  # noqa: E402
from app.services import security  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}" + (f" — {detail}" if detail else ""))
    else:
        FAIL += 1
        print(f"  [FAIL] {name}" + (f" — {detail}" if detail else ""))


def main() -> int:
    print("== 1. PBKDF2 哈希原语 ==")
    pw = "Super-Secret-2026!"
    h = security.hash_password(pw)
    check("哈希格式正确", h.startswith("pbkdf2_sha256$600000$"), h[:32])
    check("明文不出现在哈希里", pw not in h)
    check("正确口令通过", security.verify_password(pw, h)[0] is True)
    check("错误口令被拒", security.verify_password("wrong-password", h)[0] is False)
    check("空口令被拒", security.verify_password("", h)[0] is False)
    check("篡改哈希被拒", security.verify_password(pw, h[:-3] + "abc")[0] is False)

    h2 = security.hash_password(pw)
    check("同样口令产生不同哈希（salt 随机）", h != h2)

    old = security.hash_password(pw, iterations=100_000)
    ok, needs_rehash = security.verify_password(pw, old)
    check("低迭代数仍可验证", ok)
    check("低迭代数标记需升级", needs_rehash is True)

    try:
        security.verify_password(pw, "garbage")
        check("畸形哈希不抛异常", True)
    except Exception as e:                                    # noqa: BLE001
        check("畸形哈希不抛异常", False, repr(e))

    print("\n== 2. 门禁接受哈希配置 ==")
    s = Settings(
        admin_secret="b" * 48,
        admin_password_hash=h,
        admin_password="",
        postgres_password="strong-db-pass",
        llm_api_key="sk-real-key-abcdefghijklmnop",
        security_dev_mode=False,
        admin_allow_passwordless=False,
    )
    check("有哈希时无需明文口令", s.security_issues() == [], str(s.security_issues()))

    s2 = Settings(
        admin_secret="b" * 48,
        admin_password_hash=h,
        admin_password="plaintext-too",
        postgres_password="strong-db-pass",
        llm_api_key="sk-real-key-abcdefghijklmnop",
        security_dev_mode=False,
    )
    check("哈希与明文同时存在被拒",
          any("同时配置" in i for i in s2.security_issues()), str(s2.security_issues()))

    print("\n== 3. token 租户绑定 ==")
    # 用临时密钥，避免依赖 .env。
    # _secret() 在严格模式只认 settings.admin_secret；只改 _EPHEMERAL_SECRET
    # 在本地（有 .env）碰巧能过，CI 无 .env 时会直接 RuntimeError。
    original_secret = settings.admin_secret
    settings.admin_secret = "t" * 48
    try:
        tok, _ = security.issue_admin_token("tenant-a")
        payload = security.decode(tok)
        check("admin token 带 tenant 声明",
              bool(payload and payload.get("tenant") == "tenant-a"), str(payload))
        check("admin token 角色正确", bool(payload and payload.get("role") == "admin"))
        check("tenant-a 可写自己", security.admin_can_write(tok, "tenant-a"))
        check("tenant-a 不能写 tenant-b", not security.admin_can_write(tok, "tenant-b"))
        check("伪造 token 不能写", not security.admin_can_write("forged.token", "tenant-a"))

        tok_all, _ = security.issue_admin_token("*")
        check("超级管理员 token 可跨租户", security.admin_can_write(tok_all, "tenant-b"))

        # 老 token（无 tenant 字段）必须按最严格处理：不能跨租户
        from app.services.security import sign
        legacy = sign({"role": "admin", "iat": 1, "exp": 9_999_999_999})
        check("无 tenant 的老 token 被拒绝", not security.admin_can_write(legacy, "tenant-a"))

        user_ticket, _ = security.issue_user_ticket("tenant-a", "u1")
        check("用户票据不能当 admin token", not security.admin_can_write(user_ticket, "tenant-a"))
    finally:
        settings.admin_secret = original_secret

    print("\n" + "=" * 56)
    print(f"通过 {PASS} / 失败 {FAIL}")
    print("=" * 56)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
