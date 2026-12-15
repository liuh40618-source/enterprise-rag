"""闭环逻辑测试：不依赖 Docker/PostgreSQL/Ollama，用替身替换外部 IO，
但保留上传队列、解析分块、检索融合、问答编排、SSE 的真实代码路径。

记忆链路不在本测试覆盖范围（由 smoke_memory.py / smoke_revisit.py 用真实 DB 验证），
因此这里关闭 memory_enabled，避免替身 DB 去处理会话与记忆表。

用法：
    .venv/Scripts/python.exe tests/smoke_closed_loop.py
"""

from __future__ import annotations

import os
import sys
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["MEMORY_ENABLED"] = "false"
# 本测试验证的是"上传→入库→检索→问答"业务闭环，不是鉴权。
# 写接口在严格模式下要求 admin token，这里显式开启调试模式放行匿名写；
# 鉴权本身由 smoke_security.py / smoke_params.py 覆盖。
os.environ["SECURITY_DEV_MODE"] = "1"

from fastapi.testclient import TestClient

from app import db
from app.services import embeddings, llm

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


class Store:
    def __init__(self) -> None:
        self.docs: dict[UUID, dict] = {}
        self.chunks: list[dict] = []


STORE = Store()


def _doc_row(
    doc_id: UUID,
    tenant_id: str,
    kb_id: str,
    filename: str,
    content_type: str | None,
    size: int,
    digest: str,
    meta: dict,
) -> dict:
    now = datetime.now(timezone.utc)
    return {
        "id": doc_id,
        "tenant_id": tenant_id,
        "kb_id": kb_id,
        "is_enabled": True,
        "filename": filename,
        "content_type": content_type,
        "size_bytes": size,
        "sha256": digest,
        "status": "pending",
        "error": None,
        "chunk_count": 0,
        "metadata": meta,
        "created_at": now,
        "updated_at": now,
    }


class _Tx:
    async def __aenter__(self) -> "_Tx":
        return self

    async def __aexit__(self, *args) -> bool:
        return False


class FakeConn:
    def __init__(self, store: Store) -> None:
        self.store = store

    def transaction(self) -> _Tx:
        return _Tx()

    async def executemany(self, sql: str, rows: list[tuple]) -> None:
        assert "INSERT INTO chunks" in sql, sql
        for row in rows:
            self.store.chunks.append(
                # 真实 SQL 列序：
                # (id, document_id, tenant_id, kb_id, ordinal, content, char_count, metadata, embedding)
                {
                    "id": row[0],
                    "document_id": row[1],
                    "tenant_id": row[2],
                    "kb_id": row[3],
                    "ordinal": row[4],
                    "content": row[5],
                    "char_count": row[6],
                    "metadata": row[7] if isinstance(row[7], dict) else {"char_count": row[6]},
                    "embedding": row[8],
                }
            )

    async def execute(self, sql: str, *args) -> str:
        return await fake_execute(sql, *args)


async def fake_execute(sql: str, *args) -> str:
    s = " ".join(sql.split())
    if "INSERT INTO audit_log" in s:
        # 审计写入失败也不该阻断业务，替身直接吞掉
        return "INSERT 0 1"
    if "INSERT INTO documents" in s:
        # 真实 SQL: (id, tenant_id, kb_id, filename, content_type, size_bytes, sha256, metadata)
        # VALUES:   ($1, $2,       $7,    $3,        $4,           $5,          $6,     $8)
        # 参数顺序刻意打乱过，替身必须按占位符位置取，不能按出现顺序。
        doc_id = args[0]
        STORE.docs[doc_id] = _doc_row(
            doc_id, args[1], args[6], args[2], args[3], args[4], args[5], args[7],
        )
        return "INSERT 0 1"
    if "UPDATE documents SET status='pending'" in s:
        doc = STORE.docs[args[0]]
        doc["status"] = "pending"
        doc["filename"] = args[1]
        return "UPDATE 1"
    if "UPDATE documents SET status='processing'" in s:
        STORE.docs[args[0]]["status"] = "processing"
        return "UPDATE 1"
    if "UPDATE documents SET status='ready'" in s:
        STORE.docs[args[0]].update(status="ready", chunk_count=args[1], error=None)
        return "UPDATE 1"
    if "UPDATE documents SET status='failed'" in s:
        STORE.docs[args[0]].update(status="failed", error=args[1])
        return "UPDATE 1"
    if "DELETE FROM chunks WHERE document_id" in s:
        STORE.chunks = [c for c in STORE.chunks if c["document_id"] != args[0]]
        return "DELETE 1"
    if "DELETE FROM documents WHERE id" in s:
        doc_id = args[0]
        if doc_id not in STORE.docs:
            return "DELETE 0"
        STORE.docs.pop(doc_id)
        STORE.chunks = [c for c in STORE.chunks if c["document_id"] != doc_id]
        return "DELETE 1"
    raise AssertionError(f"未处理的 SQL: {sql}")


async def fake_fetchrow(sql: str, *args):
    s = " ".join(sql.split())
    if "tenant_id=$1 AND sha256=$2" in s:
        for doc in STORE.docs.values():
            if doc["tenant_id"] == args[0] and doc["sha256"] == args[1]:
                return dict(doc)
        return None
    if "SELECT status, chunk_count, error FROM documents WHERE id=$1" in s:
        doc = STORE.docs.get(args[0])
        return dict(doc) if doc else None
    if "SELECT * FROM documents WHERE id = $1" in s:
        doc = STORE.docs.get(args[0])
        return dict(doc) if doc else None
    if "SELECT kb_id, metadata FROM documents WHERE id=$1" in s:
        doc = STORE.docs.get(args[0])
        return dict(doc) if doc and doc["tenant_id"] == args[1] else None
    if "SELECT is_active FROM users WHERE tenant_id" in s:
        # access.resolve_scope 检查调用者是否激活；离线闭环用默认活跃用户
        return {"is_active": True}
    if "SELECT filename" in s and "FROM documents WHERE id = $1 AND tenant_id = $2" in s:
        # 删除接口多取了 kb_id 用于审计摘要，替身按列名返回即可
        doc = STORE.docs.get(args[0])
        if doc:
            row = {"filename": doc["filename"]}
            if "kb_id" in s:
                row["kb_id"] = doc.get("kb_id", "default")
            return row
        return None
    if "SELECT 1 FROM knowledge_bases WHERE tenant_id" in s:
        return {"1": 1}
    if "v_knowledge_stats" in s:
        docs = [d for d in STORE.docs.values() if d["tenant_id"] == args[0]]
        if not docs:
            return None
        return {
            "tenant_id": args[0],
            "document_count": len(docs),
            "ready_count": sum(d["status"] == "ready" for d in docs),
            "failed_count": sum(d["status"] == "failed" for d in docs),
            "chunk_count": sum(d["chunk_count"] for d in docs),
            "total_bytes": sum(d["size_bytes"] for d in docs),
        }
    raise AssertionError(f"未处理的 fetchrow SQL: {sql}")


async def fake_fetch(sql: str, *args):
    if "FROM knowledge_bases WHERE tenant_id" in sql:
        # 上传接口会加载可选知识库列表，替身里只有一个默认库
        return [{"id": "default", "name": "默认知识库", "description": "", "is_enabled": True}]
    if "FROM kb_permissions p" in sql:
        # 权限交集查询：替身里所有用户都能访问默认库
        return [{"kb_id": "default"}]
    if "FROM app_settings WHERE tenant_id = ANY" in sql:
        # 运行时参数覆盖层：离线测试用 .env 默认值，不模拟管理端调参
        return []
    if "WITH vector_hits AS" in sql:
        tenant_id = args[1]
        limit = args[6]
        candidates = [c for c in STORE.chunks if c["tenant_id"] == tenant_id]
        filename_by_id = {d["id"]: d["filename"] for d in STORE.docs.values()}
        rows = []
        for i, c in enumerate(candidates[:limit]):
            rows.append(
                {
                    "id": c["id"],
                    "document_id": c["document_id"],
                    "ordinal": c["ordinal"],
                    "content": c["content"],
                    "metadata": c["metadata"],
                    "filename": filename_by_id.get(c["document_id"], ""),
                    "kb_id": c.get("kb_id", "default"),
                    "kb_name": "默认知识库",
                    "score": 1.0 / (60 + i + 1),
                    "vector_score": 0.9 - i * 0.01,
                    "text_score": None,
                }
            )
        return rows

    s = " ".join(sql.split())
    if "SELECT * FROM documents WHERE tenant_id" in s:
        docs = [d for d in STORE.docs.values() if d["tenant_id"] == args[0]]
        if "AND status = $2" in s:
            docs = [d for d in docs if d["status"] == args[1]]
        docs.sort(key=lambda d: d["created_at"], reverse=True)
        limit = args[-2] if len(args) >= 3 else 50
        offset = args[-1] if len(args) >= 3 else 0
        return [dict(d) for d in docs[offset : offset + limit]]
    raise AssertionError(f"未处理的 fetch SQL: {sql}")


@asynccontextmanager
async def fake_acquire():
    yield FakeConn(STORE)


async def noop() -> None:
    return None


async def fake_embed_texts(texts: list[str]) -> list[list[float]]:
    return [[0.1] * 1024 for _ in texts]


async def fake_enqueue(job_type, tenant_id, payload, run_at=None):
    """把队列作业同步执行掉，模拟 worker 立即消费。"""
    from app.services import ingestion

    if job_type == ingestion.jobqueue.JOB_INGEST:
        await ingestion.process_ingest_job(payload)
    return str(uuid.uuid4())


async def fake_wait_job(job_id, timeout=180.0, poll=0.3):
    return {"status": "done"}


async def fake_answer(question, hits, history=None, memories=None, anchor=None,
                      params=None, **kwargs) -> str:
    # params 由 qa.ask 以位置参数传入，scope_hint 等以关键字传入；
    # 替身显式接住位置参数、用 **kwargs 吸收新增关键字，避免签名一扩展就挂
    return "一线城市住宿费标准为每晚 800 元 [1]。"


async def fake_answer_stream(question, hits, history=None, memories=None, anchor=None,
                             params=None, **kwargs):
    for token in ["一线城市住宿费", "标准为每晚", " 800 元 [1]。"]:
        yield token


DOC_TEXT = """# 差旅报销管理办法

## 一、住宿标准
员工因公出差，一线城市（北京、上海、广州、深圳）住宿费标准为每晚人民币 800 元；
其他城市住宿费标准为每晚人民币 500 元。

## 二、餐费补贴
出差期间餐费补贴为每人每天 120 元，无需提供发票。

## 三、报销流程
出差结束后 15 个工作日内提交报销申请，财务部门在 5 个工作日内完成审核并打款。
"""


def main() -> int:
    db.init_db = noop
    db.close_db = noop
    db.fetch = fake_fetch
    db.fetchrow = fake_fetchrow
    db.execute = fake_execute
    db.acquire = fake_acquire

    embeddings.init_embeddings = noop
    embeddings.close_embeddings = noop
    embeddings.embed_texts = fake_embed_texts

    from app.services import jobqueue

    jobqueue.enqueue = fake_enqueue
    jobqueue.wait_job = fake_wait_job

    llm.init_llm = noop
    llm.close_llm = noop
    llm.answer = fake_answer
    llm.answer_stream = fake_answer_stream

    from app.main import app

    with TestClient(app) as client:
        health = client.get("/health")
        check("服务启动与健康检查", health.status_code == 200, str(health.json()))

        resp = client.post(
            "/api/v1/documents/upload",
            files={"files": ("差旅制度.md", DOC_TEXT.encode("utf-8"), "text/markdown")},
            data={"tenant_id": "t1", "wait": "true", "metadata": '{"department":"finance"}'},
        )
        check("上传接口成功", resp.status_code in (200, 202), f"HTTP {resp.status_code}")
        if resp.status_code not in (200, 202):
            return 1
        upload = resp.json()[0]
        doc_id = upload["document_id"]
        check("后台摄取完成且状态 ready", upload["status"] == "ready", str(upload))
        check("分块入库数量大于 0", upload.get("chunk_count", 0) > 0, str(upload.get("chunk_count")))

        listing = client.get("/api/v1/documents", params={"tenant_id": "t1"}).json()
        check("文档列表可见", any(d["id"] == doc_id for d in listing), f"共 {len(listing)} 条")
        stats = client.get("/api/v1/documents/stats/summary", params={"tenant_id": "t1"}).json()
        check("统计接口返回分块数", stats["chunk_count"] > 0, str(stats))

        dup = client.post(
            "/api/v1/documents/upload",
            files={"files": ("差旅制度.md", DOC_TEXT.encode("utf-8"), "text/markdown")},
            data={"tenant_id": "t1"},
        ).json()[0]
        check("重复上传幂等去重", dup.get("duplicated") is True, str(dup))

        query = "一线城市住宿费标准是多少？"
        search = client.post(
            "/api/v1/query/search",
            json={"query": query, "top_k": 3, "tenant_id": "t1"},
        )
        hits = search.json() if search.status_code == 200 else []
        check("检索命中非空", len(hits) > 0, f"命中 {len(hits)} 条")
        check("分块继承文档元数据", hits[0]["metadata"].get("department") == "finance")
        check("命中内容含关键信息", bool(hits) and "800" in hits[0]["content"], hits[0]["content"][:60] if hits else "")

        ask = client.post(
            "/api/v1/query/ask",
            json={"query": query, "top_k": 3, "tenant_id": "t1"},
        )
        check("问答接口成功", ask.status_code == 200, f"HTTP {ask.status_code}")
        if ask.status_code == 200:
            body = ask.json()
            check("答案非空", bool(body["answer"].strip()), body["answer"])
            check("引用来源非空", len(body["sources"]) > 0, f"sources={len(body['sources'])}")

        with client.stream(
            "POST",
            "/api/v1/query/ask/stream",
            json={"query": query, "top_k": 3, "tenant_id": "t1"},
        ) as stream:
            events: list[str] = []
            delta_lines = 0
            for line in stream.iter_lines():
                if line.startswith("event: "):
                    events.append(line[7:])
                if line.startswith("data: ") and "[DONE]" not in line and "sources" not in line:
                    delta_lines += 1
            check("SSE 事件顺序正确", "sources" in events and "done" in events, str(events[:5]))
            check("SSE 有正文增量", delta_lines > 0, f"delta={delta_lines}")

        deleted = client.delete(f"/api/v1/documents/{doc_id}")
        check("删除文档成功", deleted.status_code == 204, f"HTTP {deleted.status_code}")
        after = client.post(
            "/api/v1/query/search",
            json={"query": query, "top_k": 3, "tenant_id": "t1"},
        ).json()
        check("删除后检索隔离", len(after) == 0, f"剩余 {len(after)} 条")

    failed = [name for name, ok, _ in RESULTS if not ok]
    print("\n===== 汇总 =====")
    print(f"通过 {len(RESULTS) - len(failed)}/{len(RESULTS)}")
    if failed:
        print("失败项：" + "、".join(failed))
        return 1
    print("逻辑闭环完整：上传 -> 后台摄取 -> 检索 -> 问答 -> 流式 -> 删除")
    return 0


if __name__ == "__main__":
    sys.exit(main())
