"""双端界面测试：用户端只问答、管理端登录 + 看板。

覆盖点：
- 两个页面各自可访问，且用户端不含任何管理入口
- 管理端鉴权：无 token / 伪造 token 被拒，正常 token 可读看板
- 免密模式（ADMIN_PASSWORD 为空）与密码模式两条分支
- 用户端依赖的流式问答契约（sources + delta）仍然成立

用法：
    .venv/Scripts/python.exe tests/smoke_dual_ui.py
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.config import settings
settings.security_dev_mode = True
settings.admin_allow_passwordless = True

TENANT = f"ui-test-{uuid.uuid4().hex[:8]}"
DOC = "# 差旅制度\n\n一线城市住宿标准为每晚 800 元，其他城市 500 元。\n"

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def main() -> int:
    from fastapi.testclient import TestClient

    from app.config import settings
    from app.services import ingestion, jobqueue

    async def fake_enqueue(job_type, tenant_id, payload, run_at=None):
        if job_type == jobqueue.JOB_INGEST:
            await ingestion.process_ingest_job(payload)
        return str(uuid.uuid4())

    async def fake_wait_job(job_id, timeout=180.0, poll=0.3):
        return {"status": "done"}

    jobqueue.enqueue = fake_enqueue
    jobqueue.wait_job = fake_wait_job

    original_password = settings.admin_password
    settings.admin_password = ""  # 调试模式显式验证免密分支
    from app.main import app

    try:
        with TestClient(app) as client:
            # ---------- 用户端 ----------
            user_page = client.get("/")
            check("用户端页面可访问", user_page.status_code == 200, f"HTTP {user_page.status_code}")
            html = user_page.text
            check("用户端有提问输入框", 'id="question"' in html, "")
            check(
                "用户端不含管理入口",
                not any(k in html for k in ("上传", "外部库", "记忆回溯", "历史会话", "拖拽文件")),
                "",
            )
            check("用户端不暴露租户输入", 'id="tenant"' not in html, "")

            # ---------- 管理端 ----------
            admin_page = client.get("/admin")
            check("管理端页面可访问", admin_page.status_code == 200, f"HTTP {admin_page.status_code}")
            admin_html = admin_page.text
            check("管理端有登录遮罩", 'id="loginMask"' in admin_html, "")
            check("管理端有概览看板", 'id="panel-overview"' in admin_html, "")
            check(
                "管理端保留数据管理面板",
                all(k in admin_html for k in ('id="panel-docs"', 'id="panel-external"',
                                              'id="panel-memories"', 'id="panel-convs"')),
                "",
            )

            # ---------- 免密登录 ----------
            login = client.post("/api/v1/admin/login", json={})
            check("免密模式登录成功", login.status_code == 200, f"HTTP {login.status_code}")
            body = login.json() if login.status_code == 200 else {}
            check("免密模式标记正确", body.get("passwordless") is True, str(body.get("passwordless")))
            token = body.get("token", "")
            check("登录返回 token", bool(token), token[:16] + "…")

            # ---------- 鉴权 ----------
            no_token = client.get("/api/v1/admin/overview")
            check("无 token 被拒", no_token.status_code in (401, 403), f"HTTP {no_token.status_code}")
            bad_token = client.get(
                "/api/v1/admin/overview", headers={"Authorization": "Bearer forged.sig"}
            )
            check("伪造 token 被拒", bad_token.status_code in (401, 403), f"HTTP {bad_token.status_code}")

            auth = {"Authorization": f"Bearer {token}"}
            session = client.get("/api/v1/admin/session", headers=auth)
            check("会话校验通过", session.status_code == 200, f"HTTP {session.status_code}")

            # ---------- 看板数据 ----------
            overview = client.get("/api/v1/admin/overview", params={"tenant_id": TENANT}, headers=auth)
            check("带 token 可读看板", overview.status_code == 200, f"HTTP {overview.status_code}")
            data = overview.json() if overview.status_code == 200 else {}
            counts = data.get("counts", {})
            check(
                "看板含计数字段",
                {"documents", "chunks", "conversations", "memories", "jobs_queued"} <= set(counts),
                str(sorted(counts)),
            )
            check("看板文档类型是列表", isinstance(data.get("doc_types"), list), str(type(data.get("doc_types"))))
            daily = data.get("daily_questions", [])
            check("近 7 天数据补齐", len(daily) == 7, f"{len(daily)} 个点")
            check(
                "近 7 天带标签与计数",
                all("label" in d and "count" in d for d in daily),
                str(daily[:2]),
            )
            check(
                "看板含最近上传与会话",
                isinstance(data.get("recent_documents"), list)
                and isinstance(data.get("recent_conversations"), list),
                "",
            )

            # ---------- 用户端问答链路 ----------
            up = client.post(
                "/api/v1/documents/upload",
                files={"files": ("制度.md", DOC.encode("utf-8"), "text/markdown")},
                data={"tenant_id": TENANT, "wait": "true"},
            )
            check("用户端所需文档入库", up.status_code == 202 and up.json()[0]["status"] == "ready",
                  up.text[:120])

            with client.stream(
                "POST", "/api/v1/query/ask/stream",
                json={"query": "一线城市住宿标准是多少？", "tenant_id": TENANT, "top_k": 5},
            ) as resp:
                check("用户端流式接口可调用", resp.status_code == 200, f"HTTP {resp.status_code}")
                events: list[str] = []
                raw = ""
                for line in resp.iter_lines():
                    if line.startswith("event: "):
                        events.append(line[7:].strip())
                    if line.startswith("data: "):
                        raw += line[6:]
                check("流式含 sources 事件", "sources" in events, str(events[:6]))
                check("流式含 delta 事件", events.count("delta") > 0, f"delta={events.count('delta')}")
                check("流式带正文", len(raw) > 10, raw[:60])

            # ---------- 密码模式 ----------
            settings.admin_password = "s3cret"
            empty_pw = client.post("/api/v1/admin/login", json={})
            check("配置密码后空密码被拒", empty_pw.status_code == 401, f"HTTP {empty_pw.status_code}")
            wrong_pw = client.post("/api/v1/admin/login", json={"password": "nope"})
            check("配置密码后错误密码被拒", wrong_pw.status_code == 401, f"HTTP {wrong_pw.status_code}")
            good_pw = client.post("/api/v1/admin/login", json={"password": "s3cret"})
            check("配置密码后正确密码通过", good_pw.status_code == 200, f"HTTP {good_pw.status_code}")
            if good_pw.status_code == 200:
                check("密码模式标记正确", good_pw.json().get("passwordless") is False,
                      str(good_pw.json().get("passwordless")))
                pw_auth = {"Authorization": "Bearer " + good_pw.json()["token"]}
                pw_overview = client.get(
                    "/api/v1/admin/overview", params={"tenant_id": TENANT}, headers=pw_auth
                )
                check("密码模式 token 同样可读看板", pw_overview.status_code == 200,
                      f"HTTP {pw_overview.status_code}")
    finally:
        settings.admin_password = original_password

    failed = [n for n, ok, _ in RESULTS if not ok]
    print("\n===== 汇总 =====")
    print(f"通过 {len(RESULTS) - len(failed)}/{len(RESULTS)}")
    if failed:
        print("失败项：" + "、".join(failed))
        return 1
    print("双端分离：用户端只问答，管理端登录后看板与数据管理均可用")
    return 0


if __name__ == "__main__":
    sys.exit(main())
