"""权限与范围测试：用户只能查到被授权知识库里、已就绪且上架的内容。

覆盖：
- 后端权限交集（前端传什么都不能越权）
- 未授权用户 / 交集为空 → 空结果
- 结果标注来源知识库
- 文档下架、切片禁用、文档未就绪 → 一律不可检索
- 无知识库注册表的老租户仍按单库兼容
- 跨租户隔离

用法：
    .venv/Scripts/python.exe tests/smoke_acl.py
"""

from __future__ import annotations

import subprocess
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.config import settings
settings.security_dev_mode = True
settings.admin_allow_passwordless = True

TENANT = f"acl-test-{uuid.uuid4().hex[:8]}"
OTHER = TENANT + "-other"
DOC_A = "# 知识库甲制度\n\n住宿标准为每晚 111 元，仅适用于知识库甲。\n"
DOC_B = "# 知识库乙制度\n\n住宿标准为每晚 222 元，仅适用于知识库乙。\n"

RESULTS: list[tuple[str, bool, str]] = []


def sql(statement: str) -> None:
    """用独立 psql 进程改测试数据，避免和 TestClient 的事件循环抢连接池。"""
    subprocess.run(
        ["docker", "exec", "rag-postgres", "psql", "-U", "rag", "-d", "rag", "-c", statement],
        check=True, capture_output=True, text=True,
    )


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def main() -> int:
    from fastapi.testclient import TestClient

    from app.services import ingestion, jobqueue

    async def fake_enqueue(job_type, tenant_id, payload, run_at=None):
        if job_type == jobqueue.JOB_INGEST:
            await ingestion.process_ingest_job(payload)
        return str(uuid.uuid4())

    async def fake_wait_job(job_id, timeout=180.0, poll=0.3):
        return {"status": "done"}

    jobqueue.enqueue = fake_enqueue
    jobqueue.wait_job = fake_wait_job

    from app.main import app

    with TestClient(app) as client:
        # ---------- 注册知识库 ----------
        for kb in ("kb-a", "kb-b"):
            r = client.post("/api/v1/kb/create", json={
                "tenant_id": TENANT, "id": kb, "name": "知识库" + kb[-1],
                "description": kb,
            })
            check(f"创建 {kb}", r.status_code == 201, f"HTTP {r.status_code}")

        # ---------- 注册用户与授权 ----------
        for user, display in (("user-a", "甲用户"), ("user-b", "乙用户"), ("user-none", "无权限用户")):
            r = client.post("/api/v1/kb/users", json={
                "tenant_id": TENANT, "user_id": user, "display_name": display,
            })
            check(f"创建用户 {user}", r.status_code == 201, f"HTTP {r.status_code}")

        r = client.post("/api/v1/kb/grant", json={
            "tenant_id": TENANT, "user_id": "user-a", "kb_id": "kb-a",
        })
        check("授权 user-a → kb-a", r.status_code == 201, f"HTTP {r.status_code}")
        r = client.post("/api/v1/kb/grant", json={
            "tenant_id": TENANT, "user_id": "user-b", "kb_id": "kb-b",
        })
        check("授权 user-b → kb-b", r.status_code == 201, f"HTTP {r.status_code}")

        # ---------- 可访问列表 ----------
        kbs_a = client.get("/api/v1/query/accessible-kbs", params={
            "tenant_id": TENANT, "user_id": "user-a",
        }).json()
        check("user-a 只看到 kb-a", [k["id"] for k in kbs_a] == ["kb-a"], str(kbs_a))
        kbs_none = client.get("/api/v1/query/accessible-kbs", params={
            "tenant_id": TENANT, "user_id": "user-none",
        }).json()
        check("无授权用户看不到任何库", kbs_none == [], str(kbs_none))

        # ---------- 两库各灌一篇 ----------
        def upload(filename: str, text: str, kb_id: str) -> str:
            up = client.post("/api/v1/documents/upload",
                files={"files": (filename, text.encode("utf-8"), "text/markdown")},
                data={"tenant_id": TENANT, "kb_id": kb_id, "wait": "true"})
            if up.status_code != 202:
                raise AssertionError(up.text[:200])
            return str(up.json()[0]["document_id"])

        doc_a = upload("甲的制度.md", DOC_A, "kb-a")
        doc_b = upload("乙的制度.md", DOC_B, "kb-b")
        check("两个知识库各入库一篇", bool(doc_a and doc_b), f"{doc_a[:8]} / {doc_b[:8]}")

        def search(user: str, kb_ids: list[str] | None = None, tenant: str | None = None):
            payload = {
                "query": "住宿标准", "tenant_id": tenant or TENANT,
                "user_id": user, "top_k": 10,
            }
            if kb_ids is not None:
                payload["kb_ids"] = kb_ids
            r = client.post("/api/v1/query/search", json=payload)
            return r.status_code, r.json()

        # ---------- 权限交集 ----------
        status, hits = search("user-a")
        check("user-a 只召回 kb-a", status == 200 and all(h["kb_id"] == "kb-a" for h in hits)
              and len(hits) > 0, f"status={status} hits={[h['kb_id'] for h in hits]}")
        check("结果标注知识库名", all(h["kb_name"] for h in hits),
              str([h["kb_name"] for h in hits[:2]]))

        status, hits = search("user-b")
        check("user-b 只召回 kb-b", status == 200 and all(h["kb_id"] == "kb-b" for h in hits)
              and len(hits) > 0, f"status={status} hits={[h['kb_id'] for h in hits]}")

        status, hits = search("user-a", ["kb-b"])
        check("显式请求未授权库返回空", status == 200 and hits == [], f"status={status} hits={len(hits)}")

        status, hits = search("user-a", ["kb-a", "kb-b"])
        check("混合请求被收敛到授权库", status == 200 and all(h["kb_id"] == "kb-a" for h in hits),
              str([h["kb_id"] for h in hits]))

        status, hits = search("user-none")
        check("无授权用户查不到任何内容", status == 200 and hits == [], f"status={status} hits={len(hits)}")

        status, hits = search("user-a", tenant=OTHER)
        check("跨租户隔离", status == 200 and hits == [], f"status={status} hits={len(hits)}")

        # ---------- 上下架与启用标记 ----------
        sql(f"UPDATE documents SET is_enabled=FALSE WHERE id='{doc_a}'")
        status, hits = search("user-a")
        check("下架文档不可检索", status == 200 and all(h["kb_id"] != "kb-a" for h in hits),
              str([h["kb_id"] for h in hits]))

        sql(f"UPDATE documents SET is_enabled=TRUE WHERE id='{doc_a}'")
        status, hits = search("user-a")
        check("重新上架后可检索", status == 200 and any(h["kb_id"] == "kb-a" for h in hits),
              str([h["kb_id"] for h in hits]))

        sql(f"UPDATE chunks SET is_active=FALSE WHERE document_id='{doc_a}'")
        status, hits = search("user-a")
        check("禁用切片不可检索", status == 200 and all(h["kb_id"] != "kb-a" for h in hits),
              str([h["kb_id"] for h in hits]))
        sql(f"UPDATE chunks SET is_active=TRUE WHERE document_id='{doc_a}'")

        sql(f"UPDATE documents SET status='pending' WHERE id='{doc_a}'")
        status, hits = search("user-a")
        check("未就绪文档不可检索", status == 200 and all(h["kb_id"] != "kb-a" for h in hits),
              str([h["kb_id"] for h in hits]))
        sql(f"UPDATE documents SET status='ready' WHERE id='{doc_a}'")

        # ---------- 整个知识库禁用 / 撤销授权 ----------
        client.put("/api/v1/kb/kb-a/enabled", params={"enabled": False, "tenant_id": TENANT})
        kbs_a = client.get("/api/v1/query/accessible-kbs", params={
            "tenant_id": TENANT, "user_id": "user-a",
        }).json()
        check("禁用的知识库不出现在可访问列表", kbs_a == [], str(kbs_a))
        status, hits = search("user-a")
        check("禁用的知识库不可检索", status == 200 and hits == [], str([h["kb_id"] for h in hits]))
        client.put("/api/v1/kb/kb-a/enabled", params={"enabled": True, "tenant_id": TENANT})

        client.request("DELETE", "/api/v1/kb/revoke", json={
            "tenant_id": TENANT, "user_id": "user-a", "kb_id": "kb-a",
        })
        status, hits = search("user-a")
        check("撤销授权后查不到", status == 200 and hits == [], str([h["kb_id"] for h in hits]))

        # ---------- 老租户兼容 ----------
        legacy = TENANT + "-legacy"
        up = client.post("/api/v1/documents/upload",
            files={"files": ("老租户.md", "# 老租户\n\n住宿标准为每晚 333 元。\n".encode("utf-8"), "text/markdown")},
            data={"tenant_id": legacy, "wait": "true"})
        check("老租户可上传（无知识库注册表）", up.status_code == 202, up.text[:120])
        legacy_kbs = client.get("/api/v1/query/accessible-kbs", params={
            "tenant_id": legacy, "user_id": "whoever",
        }).json()
        check("老租户兼容默认单库", [k["id"] for k in legacy_kbs] == ["default"], str(legacy_kbs))
        legacy_hits = client.post("/api/v1/query/search", json={
            "query": "住宿标准", "tenant_id": legacy, "user_id": "whoever", "top_k": 5,
        }).json()
        check("老租户检索正常", len(legacy_hits) > 0 and all(h["kb_id"] == "default" for h in legacy_hits),
              str([h["kb_id"] for h in legacy_hits]))

    failed = [n for n, ok, _ in RESULTS if not ok]
    print("\n===== 汇总 =====")
    print(f"通过 {len(RESULTS) - len(failed)}/{len(RESULTS)}")
    if failed:
        print("失败项：" + "、".join(failed))
        return 1
    print("权限与范围：越权查不到，下架/未就绪/禁用切片均被 SQL 预过滤排除")
    return 0


if __name__ == "__main__":
    sys.exit(main())
