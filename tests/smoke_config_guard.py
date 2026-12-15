"""启动配置门禁测试：不安全配置必须被拦住。

纯单元测试，不启动服务、不连数据库。用 monkeypatch 改 Settings 实例字段，
逐项验证 security_issues() / assert_production_ready() 的判断。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402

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


def safe() -> Settings:
    return Settings(
        admin_secret="a" * 48,
        admin_password="Strong-Pass-2026!",
        postgres_password="db-strong-pass",
        llm_api_key="sk-real-key-abcdefghijklmnop",
        security_dev_mode=False,
        admin_allow_passwordless=False,
        strict_security=True,
    )


def main() -> int:
    print("== 1. 安全配置应通过 ==")
    s = safe()
    check("全项合规时无问题", s.security_issues() == [], str(s.security_issues()))
    check("严格模式启动不抛异常", s.assert_production_ready(strict=True) == [])

    print("\n== 2. 逐项拦截 ==")
    cases = [
        ("调试模式", {"security_dev_mode": True}, "SECURITY_DEV_MODE"),
        ("免密登录", {"admin_allow_passwordless": True}, "ADMIN_ALLOW_PASSWORDLESS"),
        ("密钥缺失", {"admin_secret": ""}, "ADMIN_SECRET"),
        ("密钥过短", {"admin_secret": "short"}, "ADMIN_SECRET"),
        ("口令为空", {"admin_password": ""}, "ADMIN_PASSWORD"),
        ("口令过短", {"admin_password": "123456"}, "ADMIN_PASSWORD"),
        ("口令为弱口令", {"admin_password": "password123456"}, "ADMIN_PASSWORD"),
        ("数据库默认口令", {"postgres_password": "rag123"}, "POSTGRES_PASSWORD"),
        ("LLM key 占位符", {"llm_api_key": "sk-替换我"}, "LLM_API_KEY"),
    ]
    for name, patch, keyword in cases:
        s = safe()
        for k, v in patch.items():
            setattr(s, k, v)
        issues = s.security_issues()
        check(f"{name} 被识别", any(keyword in i for i in issues), str(issues))

    print("\n== 3. 严格与非严格 ==")
    s = safe()
    s.admin_password = "123456"
    try:
        s.assert_production_ready(strict=True)
        check("严格模式拒绝启动", False, "没有抛异常")
    except RuntimeError as e:
        check("严格模式拒绝启动", True, str(e).splitlines()[0])
    issues = s.assert_production_ready(strict=False)
    check("非严格模式只返回问题", bool(issues), f"{len(issues)} 条")

    print("\n== 4. 调试模式跳过门禁 ==")
    s = safe()
    s.security_dev_mode = True
    s.admin_password = ""          # 故意不安全
    s.admin_secret = ""
    check("调试模式跳过检查", s.assert_production_ready(strict=True) == [])

    print("\n" + "=" * 56)
    print(f"通过 {PASS} / 失败 {FAIL}")
    print("=" * 56)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
