"""记忆与多进程队列验证。

前置：服务 + 至少 1 个 worker 进程运行中。
用法：.venv/Scripts/python.exe tests/smoke_memory.py
"""

from __future__ import annotations

import os
import sys
import time
import uuid
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from http_auth import api_headers

BASE_URL = os.getenv("BASE_URL", "http://localhost:8000").rstrip("/")
API = f"{BASE_URL}/api/v1"
TENANT = f"mem-test-{uuid.uuid4().hex[:8]}"
AUTH = api_headers(TENANT)

DOC = """# 员工福利制度

公司为全体员工提供年度体检，体检费用由公司全额承担。
员工每年享有 15 天带薪年假，入职满一年后按比例计算。
"""

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def main() -> int:
    with httpx.Client(timeout=180.0, trust_env=False) as c:
        # 1. 上传文档
        r = c.post(
            f"{API}/documents/upload",
            files={"files": ("福利.md", DOC.encode("utf-8"), "text/markdown")},
            data={"tenant_id": TENANT, "wait": "true"},
            headers=AUTH,
        )
        check("文档入库", r.status_code == 202 and r.json()[0]["status"] == "ready", r.text[:150])

        # 2. 多轮对话：短期记忆
        r1 = c.post(f"{API}/query/ask", json={
            "query": "公司有年度体检吗？", "tenant_id": TENANT, "top_k": 5
        }, headers=AUTH)
        check("首轮问答", r1.status_code == 200, f"HTTP {r1.status_code}")
        b1 = r1.json()
        conv_id = b1.get("conversation_id")
        check("自动创建会话", bool(conv_id), str(conv_id))
        check("首轮有答案", bool(b1["answer"].strip()), b1["answer"][:80])

        # 3. 指代型问题——考验短期记忆
        r2 = c.post(f"{API}/query/ask", json={
            "query": "它的费用谁承担？", "tenant_id": TENANT,
            "conversation_id": conv_id, "top_k": 5,
        }, headers=AUTH)
        b2 = r2.json()
        check("同会话第二轮问答", r2.status_code == 200, f"HTTP {r2.status_code}")
        check("短期记忆生效（理解'它'）", "公司" in b2["answer"] or "全额" in b2["answer"], b2["answer"][:120])
        check("会话 ID 保持一致", b2.get("conversation_id") == conv_id, str(b2.get("conversation_id")))

        # 4. 会话历史
        detail = c.get(f"{API}/conversations/{conv_id}", params={"tenant_id": TENANT}, headers=AUTH).json()
        msgs = detail.get("messages", [])
        check("会话历史含 4 条消息", len(msgs) == 4, f"实际 {len(msgs)} 条")
        check("历史角色顺序正确", [m["role"] for m in msgs] == ["user", "assistant", "user", "assistant"], str([m["role"] for m in msgs]))

        # 4.5 长期记忆只收「用户自身」的信息，不收文档事实。
        # 前两轮问的全是文档内容，按设计不该产生记忆；这里补一轮带用户身份的对话。
        r3 = c.post(f"{API}/query/ask", json={
            "query": "我是财务部刚入职的新员工，体检一般安排在什么时候？",
            "tenant_id": TENANT, "conversation_id": conv_id, "top_k": 5,
        }, headers=AUTH)
        check("带用户身份的一轮问答", r3.status_code == 200, f"HTTP {r3.status_code}")

        # 5. 长期记忆：等 worker 异步抽取完成
        print("  等待异步记忆抽取…")
        facts: list[dict] = []
        for _ in range(30):
            facts = c.get(f"{API}/conversations/memories/list", params={"tenant_id": TENANT}, headers=AUTH).json()
            if facts:
                break
            time.sleep(2)
        check("长期记忆已抽取并落库", len(facts) > 0, f"共 {len(facts)} 条")
        if facts:
            check("记忆内容非空", all(f["content"].strip() for f in facts), str(facts[:2]))

        # 6. 队列状态统计
        stats = c.get(f"{API}/documents/stats/summary", params={"tenant_id": TENANT}, headers=AUTH).json()
        check("统计含会话数", stats.get("conversation_count", 0) >= 1, str(stats))
        check("统计含记忆数", stats.get("memory_count", 0) >= 1, str(stats))

    failed = [n for n, ok, _ in RESULTS if not ok]
    print("\n===== 汇总 =====")
    print(f"通过 {len(RESULTS) - len(failed)}/{len(RESULTS)}")
    if failed:
        print("失败项：" + "、".join(failed))
        return 1
    print("多进程队列 + 短期记忆 + 长期记忆全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
