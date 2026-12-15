"""严格模式安全回归：登录、票据、Origin、WS、匿名写。

    python tests/smoke_security.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import settings

settings.security_dev_mode = False
settings.admin_allow_passwordless = False
settings.admin_password = "security-test-pw"
settings.cors_allow_origins = "http://127.0.0.1:8000,http://localhost:8000"

PASS = FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[PASS] {name}" + (f" — {detail}" if detail else ""))
    else:
        FAIL += 1
        print(f"[FAIL] {name}" + (f" — {detail}" if detail else ""))


def main() -> int:
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as client:
        empty = client.post("/api/v1/admin/login", json={})
        check("空密码被拒", empty.status_code == 401, f"HTTP {empty.status_code}")
        wrong = client.post("/api/v1/admin/login", json={"password": "bad"})
        check("错误密码被拒", wrong.status_code == 401, f"HTTP {wrong.status_code}")
        good = client.post("/api/v1/admin/login", json={"password": "security-test-pw"})
        check("正确密码通过", good.status_code == 200, f"HTTP {good.status_code}")
        token = good.json().get("token", "") if good.status_code == 200 else ""
        check("签发 token", bool(token))
        auth = {"Authorization": f"Bearer {token}"}

        no_ticket = client.get("/api/v1/query/accessible-kbs")
        check("无票据用户接口被拒", no_ticket.status_code == 401, f"HTTP {no_ticket.status_code}")

        evil = client.get("/health", headers={"Origin": "https://evil.example"})
        check("恶意 Origin 无 CORS 放行", "access-control-allow-origin" not in evil.headers,
              evil.headers.get("access-control-allow-origin", ""))
        allowed = client.get("/health", headers={"Origin": "http://localhost:8000"})
        check("白名单 Origin 放行", allowed.headers.get("access-control-allow-origin") == "http://localhost:8000")

        ticket_resp = client.get("/api/v1/query/ticket", headers={"Origin": "http://localhost:8000"})
        check("签发用户票据", ticket_resp.status_code == 200, f"HTTP {ticket_resp.status_code}")
        ticket = ticket_resp.json().get("ticket", "") if ticket_resp.status_code == 200 else ""
        check("票据绑定默认租户", ticket_resp.json().get("tenant_id") == "default")

        spoof = client.get("/api/v1/query/accessible-kbs?tenant_id=other",
                           headers={"X-RAG-Ticket": ticket, "Origin": "http://localhost:8000"})
        check("票据与租户不匹配被拒", spoof.status_code == 403, f"HTTP {spoof.status_code}")

        anon_write = client.post("/api/v1/kb/create", json={"id": "x", "name": "x"})
        check("匿名写被拒", anon_write.status_code == 401, f"HTTP {anon_write.status_code}")

        admin_ticket = client.get("/api/v1/admin/user-ticket?tenant_id=t1&user_id=u1", headers=auth)
        check("管理端可签发指定身份票据", admin_ticket.status_code == 200, f"HTTP {admin_ticket.status_code}")

        try:
            with client.websocket_connect("/ws", headers={"Origin": "https://evil.example",
                                                          "X-RAG-Ticket": ticket}) as ws:
                ws.receive_text()
            check("恶意 Origin WS 被拒", False, "连接未被拒绝")
        except Exception:
            check("恶意 Origin WS 被拒", True)

        try:
            with client.websocket_connect(f"/ws?ticket={ticket}",
                                         headers={"Origin": "http://localhost:8000"}) as ws:
                hello = ws.receive_json()
            check("合法票据 WS 握手成功", hello.get("type") == "hello", str(hello))
        except Exception as exc:
            check("合法票据 WS 握手成功", False, str(exc)[:120])

    print(f"\n通过 {PASS}/{PASS + FAIL}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
