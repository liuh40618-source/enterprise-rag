"""记忆回溯与二次提问测试。

覆盖：记忆列表 / 语义搜索 / 单条读取 / 会话回放 / 锚点回显 /
      锚点真正影响回答（冲突事实对照）/ SSE 锚点 / 非法与跨租户锚点。

用法：
    .venv/Scripts/python.exe tests/smoke_revisit.py

需要本机 API 已启动，且 DATABASE_URL / OLLAMA_BASE_URL 已正确覆盖为本机地址。
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from http_auth import api_headers, user_headers

BASE_URL = os.getenv("BASE_URL", "http://localhost:8000").rstrip("/")
TENANT_ID = os.getenv("TENANT_ID", f"revisit-test-{uuid.uuid4().hex[:8]}")
API = f"{BASE_URL}/api/v1"
AUTH = api_headers(TENANT_ID)

DOC_TEXT = """# 差旅报销管理办法

## 一、住宿标准
员工因公出差，一线城市住宿费标准为每晚人民币 800 元。
其他城市住宿费标准为每晚人民币 500 元。

## 二、餐费补贴
出差期间餐费补贴为每人每天 120 元，无需提供发票。
"""

# 锚点用的用户事实，与文档标准不冲突，只用于验证锚点注入与回显
BASE_FACT = "用户所属部门为财务部，长期关注差旅住宿标准。"

# 与文档 800 元明确冲突，用于验证锚点确实压过检索结果
CONFLICT_FACT = "用户所在部门的差旅住宿标准已调整为每晚 1500 元，2026 年新规，适用于全体部门。"

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


async def insert_memory(tenant_id: str, fact: str) -> str:
    """直接写入一条可控记忆，不依赖 LLM 抽取。

    这个用例验证的是锚点注入与冲突覆盖，记忆本身由测试准备，
    避免被抽取策略的波动（或「文档事实不该进记忆」的规则）影响。
    """
    from app import db
    from app.services import embeddings

    await db.init_db()
    await embeddings.init_embeddings()
    memory_id = str(uuid.uuid4())
    vector = await embeddings.embed_query(fact)
    try:
        await db.execute(
            "INSERT INTO memories (id, tenant_id, source_conversation_id, content, embedding) "
            "VALUES ($1, $2, NULL, $3, $4::vector)",
            uuid.UUID(memory_id), tenant_id, fact, db.vector_literal(vector),
        )
    finally:
        await embeddings.close_embeddings()
        await db.close_db()
    return memory_id


def wait_for_memory(client: httpx.Client, min_count: int = 1, timeout: float = 90.0) -> list[dict]:
    deadline = time.time() + timeout
    last: list[dict] = []
    while time.time() < deadline:
        r = client.get(f"{API}/conversations/memories/list", params={"tenant_id": TENANT_ID}, headers=AUTH)
        if r.status_code == 200:
            last = r.json()
            if len(last) >= min_count:
                return last
        time.sleep(1)
    return last


def main() -> int:
    print(f"BASE_URL={BASE_URL}  TENANT_ID={TENANT_ID}")

    with httpx.Client(timeout=180.0, trust_env=False) as client:
        health = client.get(f"{BASE_URL}/health")
        check("服务健康检查", health.status_code == 200, f"HTTP {health.status_code}")
        if health.status_code != 200:
            return 1

        with tempfile.TemporaryDirectory() as tmp:
            doc_path = Path(tmp) / "差旅制度.md"
            doc_path.write_text(DOC_TEXT, encoding="utf-8")
            with doc_path.open("rb") as fh:
                up = client.post(
                    f"{API}/documents/upload",
                    files={"files": ("差旅制度.md", fh, "text/markdown")},
                    data={"tenant_id": TENANT_ID, "wait": "true"},
                    headers=AUTH,
                )
            check("文档同步入库", up.status_code in (200, 202), f"HTTP {up.status_code}")
            if up.status_code not in (200, 202):
                return 1

        # 1. 连续两轮问答，生成会话与自动抽取的长期记忆
        q1 = client.post(f"{API}/query/ask", json={
            "query": "公司差旅住宿标准是多少？", "tenant_id": TENANT_ID, "top_k": 5,
        }, headers=AUTH)
        check("首轮问答成功", q1.status_code == 200, f"HTTP {q1.status_code}")
        conv_id = q1.json().get("conversation_id") if q1.status_code == 200 else None
        check("自动创建会话", bool(conv_id), str(conv_id))

        q2 = client.post(f"{API}/query/ask", json={
            "query": "那餐费补贴是多少？", "tenant_id": TENANT_ID,
            "top_k": 5, "conversation_id": conv_id,
        }, headers=AUTH)
        check("第二轮问答成功", q2.status_code == 200, f"HTTP {q2.status_code}")

        # 2. 会话回放
        detail = client.get(f"{API}/conversations/{conv_id}", params={"tenant_id": TENANT_ID}, headers=AUTH)
        check("会话回放接口成功", detail.status_code == 200, f"HTTP {detail.status_code}")
        if detail.status_code == 200:
            msgs = detail.json()["messages"]
            roles = [m["role"] for m in msgs]
            check("回放消息完整", len(msgs) == 4, f"共 {len(msgs)} 条")
            check("回放顺序正确", roles == ["user", "assistant", "user", "assistant"], str(roles))

        # 3. 锚点记忆直接写入。前两轮问的都是文档内容，按抽取规则本就不该产出记忆，
        #    所以这里不能等 worker 抽，而应由测试自己准备锚点。
        print("  写入锚点记忆…")
        base_memory_id = asyncio.run(insert_memory(TENANT_ID, BASE_FACT))
        memories = wait_for_memory(client)
        check("长期记忆已落库", any(m["id"] == base_memory_id for m in memories),
              f"共 {len(memories)} 条")
        if not any(m["id"] == base_memory_id for m in memories):
            return 1
        mem = next(m for m in memories if m["id"] == base_memory_id)

        # 4. 语义回溯
        search = client.post(f"{API}/conversations/memories/search", json={
            "query": "差旅住宿标准", "tenant_id": TENANT_ID, "top_k": 10,
        }, headers=AUTH)
        check("记忆语义搜索成功", search.status_code == 200, f"HTTP {search.status_code}")
        if search.status_code == 200:
            hits = search.json()
            check("语义搜索命中记忆", len(hits) > 0, f"命中 {len(hits)} 条")
            check("搜索结果带相关度", all("score" in h for h in hits), str(hits[:1]))

        one = client.get(f"{API}/conversations/memories/{mem['id']}", params={"tenant_id": TENANT_ID}, headers=AUTH)
        check("单条记忆读取成功", one.status_code == 200, f"HTTP {one.status_code}")
        if one.status_code == 200:
            check("单条记忆不泄露向量", "embedding" not in one.json(), str(one.json().keys()))

        # 5. 锚点二次提问：回显 anchor
        anchored = client.post(f"{API}/query/ask", json={
            "query": "根据之前的记录，差旅住宿标准是多少？", "tenant_id": TENANT_ID,
            "top_k": 5, "anchor_memory_id": mem["id"], "conversation_id": conv_id,
        }, headers=AUTH)
        check("带锚点问答成功", anchored.status_code == 200, f"HTTP {anchored.status_code}")
        if anchored.status_code == 200:
            body = anchored.json()
            check("响应回显锚点内容", body.get("anchor") == mem["content"], str(body.get("anchor")))
            check("记忆计数含锚点", body.get("memories_used", 0) >= 1, str(body.get("memories_used")))

        # 6. SSE 锚点回显
        meta: dict = {}
        with client.stream("POST", f"{API}/query/ask/stream", json={
            "query": "再说一次住宿标准", "tenant_id": TENANT_ID,
            "top_k": 5, "anchor_memory_id": mem["id"],
        }, headers=AUTH) as resp:
            check("SSE 带锚点 HTTP 正常", resp.status_code == 200, f"HTTP {resp.status_code}")
            for line in resp.iter_lines():
                if line.startswith("event: sources"):
                    pass
                if line.startswith("data: {") and "anchor" in line:
                    import json
                    meta = json.loads(line[6:])
                    break
        check("SSE sources 含锚点", meta.get("anchor") == mem["content"], str(meta.get("anchor")))

        # 7. 非法锚点与跨租户隔离
        bad = client.post(f"{API}/query/ask", json={
            "query": "测试非法锚点", "tenant_id": TENANT_ID,
            "anchor_memory_id": str(uuid.uuid4()),
        }, headers=AUTH)
        check("不存在锚点返回 400", bad.status_code == 400, f"HTTP {bad.status_code}")

        other = TENANT_ID + "-other"
        cross = client.post(f"{API}/query/ask", json={
            "query": "测试跨租户锚点", "tenant_id": other,
            "anchor_memory_id": mem["id"],
        }, headers=user_headers(other))
        check("跨租户锚点被拒绝", cross.status_code == 400, f"HTTP {cross.status_code}")

        # 8. 强验证：冲突记忆必须改变回答
        conflict_id = asyncio.run(insert_memory(TENANT_ID, CONFLICT_FACT))
        # 对照组关闭自动记忆召回，否则冲突记忆会被语义召回，无法区分锚点作用
        plain = client.post(f"{API}/query/ask", json={
            "query": "我所在部门的差旅住宿标准是多少？", "tenant_id": TENANT_ID,
            "top_k": 5, "use_memory": False,
        }, headers=AUTH).json().get("answer", "")
        conflicted = client.post(f"{API}/query/ask", json={
            "query": "我所在部门的差旅住宿标准是多少？", "tenant_id": TENANT_ID,
            "top_k": 5, "anchor_memory_id": conflict_id,
        }, headers=AUTH).json().get("answer", "")
        check("无锚点时按文档答 800", "800" in plain and "1500" not in plain, plain[:80])
        check("带冲突锚点时改用 1500", "1500" in conflicted, conflicted[:120])

        # 清理测试记忆
        client.delete(f"{API}/conversations/memories/{conflict_id}", params={"tenant_id": TENANT_ID}, headers=AUTH)

    failed = [name for name, ok, _ in CHECKS if not ok]
    print("\n===== 汇总 =====")
    print(f"通过 {len(CHECKS) - len(failed)}/{len(CHECKS)}")
    if failed:
        print("失败项：" + "、".join(failed))
        return 1
    print("记忆回溯与二次提问闭环完整")
    return 0


if __name__ == "__main__":
    sys.exit(main())
