"""外部连接器配置测试（不依赖任何平台凭证，不发送真实消息）。

用法：
    .venv/Scripts/python.exe tests/smoke_connectors.py
"""

from __future__ import annotations

import os
import sys

import httpx

from http_auth import api_headers

BASE_URL = os.getenv("BASE_URL", "http://localhost:8000").rstrip("/")
API = f"{BASE_URL}/api/v1"
AUTH = api_headers()
CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def main() -> int:
    with httpx.Client(timeout=30.0, trust_env=False) as client:
        try:
            r = client.get(f"{API}/connectors", headers=AUTH)
        except httpx.HTTPError as exc:
            check("连接器接口可达", False, str(exc))
            return 1
        check("连接器接口可达", r.status_code == 200, f"HTTP {r.status_code}")
        if r.status_code != 200:
            return 1

        items = r.json()
        by_platform = {i["platform"]: i for i in items}
        check("列出四个平台", set(by_platform) == {"feishu", "dingtalk", "wecom", "wechat"}, str(list(by_platform)))
        check("飞书/钉钉/企微标记支持", all(by_platform[p]["supported"] for p in ("feishu", "dingtalk", "wecom")), "")
        check("个人微信标记不支持", by_platform["wechat"]["supported"] is False, "")
        reason = by_platform["wechat"].get("reason", "")
        check("不支持原因说明官方 API", "官方" in reason and "API" in reason, reason[:60])
        check("不泄露凭证值", all("secret" not in str(i).lower() or i.get("required_env") for i in items), "")

        for p in ("feishu", "dingtalk", "wecom"):
            check(f"{p} 未配置时状态为 false", by_platform[p]["configured"] is False, str(by_platform[p]["configured"]))

        unconfigured = client.post(f"{API}/connectors/feishu/send", json={"text": "测试"}, headers=AUTH)
        check("未配置时推送返回 400", unconfigured.status_code == 400, f"HTTP {unconfigured.status_code}")

        wechat = client.post(f"{API}/connectors/wechat/send", json={"text": "测试"}, headers=AUTH)
        detail = wechat.json().get("detail", "") if wechat.status_code == 400 else ""
        check("个人微信推送被明确拒绝", wechat.status_code == 400 and "官方" in detail and "API" in detail, f"HTTP {wechat.status_code}")

        unknown = client.post(f"{API}/connectors/unknown/send", json={"text": "测试"}, headers=AUTH)
        check("未知平台被拒绝", unknown.status_code == 400, f"HTTP {unknown.status_code}")

    failed = [name for name, ok, _ in CHECKS if not ok]
    print("\n===== 汇总 =====")
    print(f"通过 {len(CHECKS) - len(failed)}/{len(CHECKS)}")
    if failed:
        print("失败项：" + "、".join(failed))
        return 1
    print("连接器配置与边界校验通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
