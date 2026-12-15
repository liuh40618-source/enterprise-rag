"""外部知识库测试：MCP 预览、同步入库、来源标记、OAuth 边界。

用替身 MCP 工具，不依赖任何外部平台凭证；DB / Embedding 走真实链路。

用法：
    .venv/Scripts/python.exe tests/smoke_external_kb.py
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.config import settings
settings.security_dev_mode = True
settings.admin_allow_passwordless = True

TENANT = f"ext-test-{uuid.uuid4().hex[:8]}"

# 通用 MCP 源配置（钉钉槽位），指向替身工具
os.environ["DINGTALK_MCP_COMMAND"] = "fake-mcp"
os.environ["DINGTALK_MCP_ARGS"] = "--fake"
os.environ["DINGTALK_MCP_LIST_TOOL"] = "list_docs"
os.environ["DINGTALK_MCP_READ_TOOL"] = "read_doc"
os.environ["DINGTALK_MCP_QUERY_ARG"] = "query"
os.environ["DINGTALK_MCP_ID_ARG"] = "document_token"
os.environ.pop("FEISHU_APP_ID", None)
os.environ.pop("FEISHU_APP_SECRET", None)

from fastapi.testclient import TestClient

from app.external_kb import mcp_client
from app.services import ingestion, jobqueue

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


class FakeText:
    def __init__(self, text: str) -> None:
        self.text = text


class FakeResult:
    def __init__(self, text: str) -> None:
        self.content = [FakeText(text)]
        self.structuredContent = None


LIST_PAYLOAD = {
    "items": [
        {"document_token": "doc-a", "title": "外部制度A", "url": "https://example.com/a"},
        {"document_token": "doc-b", "title": "外部制度B"},
    ]
}
BODY = {
    "doc-a": "外部知识库：住宿标准为每晚 777 元。",
    "doc-b": "外部知识库：餐费补贴为每天 88 元。",
}


async def fake_call_tool(command, args, tool_name, arguments, env=None, timeout=120.0):
    if tool_name == "list_docs":
        return FakeResult(json.dumps(LIST_PAYLOAD, ensure_ascii=False))
    if tool_name == "read_doc":
        token = arguments.get("document_token")
        return FakeResult(BODY.get(token, ""))
    raise AssertionError(f"未预期的工具：{tool_name}")


async def fake_enqueue(job_type, tenant_id, payload, run_at=None):
    if job_type == jobqueue.JOB_INGEST:
        await ingestion.process_ingest_job(payload)
    return str(uuid.uuid4())


async def fake_wait_job(job_id, timeout=180.0, poll=0.3):
    return {"status": "done"}


def main() -> int:
    mcp_client.call_tool = fake_call_tool
    jobqueue.enqueue = fake_enqueue
    jobqueue.wait_job = fake_wait_job

    from app.main import app

    with TestClient(app) as client:
        sources = client.get("/api/v1/external/sources", params={"tenant_id": TENANT}).json()
        by_name = {s["name"]: s for s in sources}
        check("列出外部知识源", {"feishu", "dingtalk", "wecom", "generic", "wechat"} <= set(by_name), str(list(by_name)))
        check("钉钉 MCP 已配置", by_name["dingtalk"]["configured"] is True, str(by_name["dingtalk"]))
        check("飞书未配置应用凭证", by_name["feishu"]["configured"] is False, str(by_name["feishu"]))
        check("个人微信不支持", by_name["wechat"]["supported"] is False, "")

        preview = client.post("/api/v1/external/dingtalk/preview", json={
            "query": "制度", "limit": 10, "tenant_id": TENANT,
        })
        check("预览接口成功", preview.status_code == 200, f"HTTP {preview.status_code}")
        docs = preview.json().get("documents", []) if preview.status_code == 200 else []
        check("预览返回两篇", len(docs) == 2, str([d["title"] for d in docs]))
        check("预览带正文摘要", all(d["char_count"] > 0 for d in docs), str([d["char_count"] for d in docs]))

        synced = client.post("/api/v1/external/dingtalk/sync", json={
            "query": "制度", "limit": 10, "tenant_id": TENANT, "wait": True,
        })
        check("同步接口成功", synced.status_code == 200, f"HTTP {synced.status_code}")
        if synced.status_code != 200:
            return 1
        body = synced.json()
        check("同步入库两篇", body["fetched"] == 2 and len(body["results"]) == 2, str(body["message"]))

        listing = client.get("/api/v1/documents", params={"tenant_id": TENANT}).json()
        check("文档列表可见外部文档", len(listing) == 2, f"共 {len(listing)} 条")
        metas = [d.get("metadata", {}) for d in listing]
        check("metadata 标记来源", all(m.get("source") == "dingtalk" for m in metas), str(metas[:1]))
        check("metadata 带外部 id", all(m.get("source_id") for m in metas), str([m.get("source_id") for m in metas]))
        check("metadata 带来源链接", any(m.get("source_url") for m in metas), "")

        search = client.post("/api/v1/query/search", json={
            "query": "住宿标准 777", "top_k": 10, "tenant_id": TENANT,
        }).json()
        check("外部内容可检索", any("777" in h["content"] for h in search), f"命中 {len(search)} 条")

        # OAuth 边界
        no_app = client.get("/api/v1/external/feishu/oauth/url", params={"tenant_id": TENANT})
        check("飞书未配置时拒绝发起授权", no_app.status_code == 400, f"HTTP {no_app.status_code}")

        os.environ["FEISHU_APP_ID"] = "cli_fake"
        os.environ["FEISHU_APP_SECRET"] = "fake-secret"
        configured_sources = client.get(
            "/api/v1/external/sources", params={"tenant_id": TENANT}
        ).text
        check("不泄露密钥值", "fake-secret" not in configured_sources, "")

        url_resp = client.get("/api/v1/external/feishu/oauth/url", params={"tenant_id": TENANT})
        check("配置后可生成授权地址", url_resp.status_code == 200, f"HTTP {url_resp.status_code}")
        if url_resp.status_code == 200:
            url = url_resp.json()["url"]
            check("授权地址含 state", "state=" in url and "open.feishu.cn" in url, url[:90])

        bad_cb = client.get("/api/v1/external/feishu/oauth/callback", params={"code": "x", "state": "invalid"})
        check("无效 state 被拒绝", bad_cb.status_code == 400 and "授权" in bad_cb.text, f"HTTP {bad_cb.status_code}")

        unsupported = client.get("/api/v1/external/wecom/oauth/url", params={"tenant_id": TENANT})
        check("企微 OAuth 明确不支持", unsupported.status_code == 400, f"HTTP {unsupported.status_code}")

        status = client.get("/api/v1/external/feishu/oauth/status", params={"tenant_id": TENANT}).json()
        check("未登录时 connected=false", status.get("connected") is False, str(status))

        unconfigured = client.post("/api/v1/external/wecom/preview", json={
            "query": "x", "tenant_id": TENANT,
        })
        check("未配置源预览返回 400", unconfigured.status_code == 400, f"HTTP {unconfigured.status_code}")

    failed = [n for n, ok, _ in RESULTS if not ok]
    print("\n===== 汇总 =====")
    print(f"通过 {len(RESULTS) - len(failed)}/{len(RESULTS)}")
    if failed:
        print("失败项：" + "、".join(failed))
        return 1
    print("外部知识库：预览 -> 同步 -> 入库 -> 检索 闭环完整")
    return 0


if __name__ == "__main__":
    sys.exit(main())
