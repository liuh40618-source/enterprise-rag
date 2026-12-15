"""端到端冒烟测试：上传 -> 入库 -> 检索 -> 问答 -> 流式问答。

用法：
    .venv/Scripts/python.exe tests/smoke_e2e.py

可用环境变量覆盖：
    BASE_URL      默认 http://localhost:8000
    TENANT_ID     默认 smoke-test-<随机>
"""

from __future__ import annotations

import os
import sys
import tempfile
import uuid
from pathlib import Path

import httpx

from http_auth import api_headers

BASE_URL = os.getenv("BASE_URL", "http://localhost:8000").rstrip("/")
TENANT_ID = os.getenv("TENANT_ID", f"smoke-test-{uuid.uuid4().hex[:8]}")
API = f"{BASE_URL}/api/v1"
AUTH = api_headers(TENANT_ID)

DOC_TEXT = """# 差旅报销管理办法

## 一、住宿标准
员工因公出差，一线城市（北京、上海、广州、深圳）住宿费标准为每晚人民币 800 元；
其他城市住宿费标准为每晚人民币 500 元。超出标准部分需事前申请特批。

## 二、交通标准
出差乘坐高铁应优先选择二等座；机票原则上选择经济舱。
市内交通费实行包干制，每人每天 80 元，凭票据实报销。

## 三、餐费补贴
出差期间餐费补贴为每人每天 120 元，无需提供发票。
如由接待方统一安排用餐，当日餐费补贴不再发放。

## 四、报销流程
出差结束后 15 个工作日内提交报销申请。
报销单需附出差审批单、交通票据和住宿发票。
财务部门在收到完整材料后 5 个工作日内完成审核并打款。

## 五、特殊情况
如遇自然灾害等不可抗力导致行程变更，需在一周内向部门负责人书面说明。
"""

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def main() -> int:
    print(f"BASE_URL={BASE_URL}  TENANT_ID={TENANT_ID}")

    # trust_env=False：避免系统代理劫持 localhost 请求
    with httpx.Client(timeout=180.0, trust_env=False) as client:
        try:
            health = client.get(f"{BASE_URL}/health")
            check("服务健康检查", health.status_code == 200, f"HTTP {health.status_code}")
            if health.status_code != 200:
                return 1
        except httpx.HTTPError as exc:
            check("服务健康检查", False, str(exc))
            return 1

        with tempfile.TemporaryDirectory() as tmp:
            doc_path = Path(tmp) / "差旅报销管理办法.md"
            doc_path.write_text(DOC_TEXT, encoding="utf-8")

            # 1. 上传并同步等待入库
            with doc_path.open("rb") as fh:
                resp = client.post(
                    f"{API}/documents/upload",
                    files={"files": (doc_path.name, fh, "text/markdown")},
                    data={"tenant_id": TENANT_ID, "wait": "true"},
                    headers=AUTH,
                )
            check("上传接口成功", resp.status_code in (200, 202), f"HTTP {resp.status_code}")
            if resp.status_code not in (200, 202):
                return 1
            upload = resp.json()[0]
            doc_id = upload["document_id"]
            check("同步入库状态 ready", upload["status"] == "ready", str(upload))
            if upload["status"] != "ready":
                return 1
            check("生成了分块", upload.get("chunk_count", 0) > 0, f"chunk_count={upload.get('chunk_count')}")

            # 2. 文档列表与详情
            listing = client.get(f"{API}/documents", params={"tenant_id": TENANT_ID}, headers=AUTH).json()
            check("文档列表包含该文档", any(d["id"] == doc_id for d in listing), f"共 {len(listing)} 条")
            detail = client.get(
                f"{API}/documents/{doc_id}",
                params={"tenant_id": TENANT_ID},
                headers=AUTH,
            ).json()
            check("文档详情可读", detail["filename"] == doc_path.name, detail["status"])

            # 3. 重复上传幂等
            with doc_path.open("rb") as fh:
                dup = client.post(
                    f"{API}/documents/upload",
                    files={"files": (doc_path.name, fh, "text/markdown")},
                    data={"tenant_id": TENANT_ID},
                    headers=AUTH,
                ).json()[0]
            check("重复文件被去重", dup.get("duplicated") is True, str(dup))

            # 4. 检索
            query = "一线城市住宿费标准是多少？"
            search = client.post(
                f"{API}/query/search",
                json={"query": query, "top_k": 5, "tenant_id": TENANT_ID},
                headers=AUTH,
            )
            check("检索接口成功", search.status_code == 200, f"HTTP {search.status_code}")
            hits = search.json() if search.status_code == 200 else []
            check("检索命中非空", len(hits) > 0, f"命中 {len(hits)} 条")
            if hits:
                check(
                    "命中内容包含关键信息",
                    "800" in hits[0]["content"] or "住宿" in hits[0]["content"],
                    hits[0]["content"][:80].replace("\n", " "),
                )

            # 5. 问答（需要配置可用的 LLM）
            ask = client.post(
                f"{API}/query/ask",
                json={"query": query, "top_k": 5, "tenant_id": TENANT_ID},
                headers=AUTH,
            )
            check("问答接口 HTTP 状态", ask.status_code == 200, f"HTTP {ask.status_code}")
            if ask.status_code == 200:
                body = ask.json()
                check("答案非空", bool(body.get("answer", "").strip()), body.get("answer", "")[:100])
                check("返回引用来源", len(body.get("sources", [])) > 0, f"sources={len(body.get('sources', []))}")
                check("模型字段存在", bool(body.get("model")), body.get("model", ""))

            # 6. 流式问答
            with client.stream(
                "POST",
                f"{API}/query/ask/stream",
                json={"query": query, "top_k": 3, "tenant_id": TENANT_ID},
                headers=AUTH,
            ) as stream:
                check("流式接口 HTTP 状态", stream.status_code == 200, f"HTTP {stream.status_code}")
                events: list[str] = []
                chunks = 0
                for line in stream.iter_lines():
                    if line.startswith("event: "):
                        events.append(line[7:])
                    if line.startswith("data: ") and "[DONE]" not in line and '"sources"' not in line:
                        chunks += 1
                check("流式事件顺序正确", "sources" in events and "done" in events, str(events[:6]))
                check("流式有正文增量", chunks > 0, f"delta 行数={chunks}")

            # 7. 删除与检索隔离
            deleted = client.delete(
                f"{API}/documents/{doc_id}",
                params={"tenant_id": TENANT_ID},
                headers=AUTH,
            )
            check("删除文档成功", deleted.status_code == 204, f"HTTP {deleted.status_code}")
            after = client.post(
                f"{API}/query/search",
                json={"query": query, "top_k": 5, "tenant_id": TENANT_ID},
                headers=AUTH,
            ).json()
            check("删除后检索为空", len(after) == 0, f"剩余 {len(after)} 条")

    failed = [name for name, ok, _ in CHECKS if not ok]
    print("\n===== 汇总 =====")
    print(f"通过 {len(CHECKS) - len(failed)}/{len(CHECKS)}")
    if failed:
        print("失败项：" + "、".join(failed))
        return 1
    print("闭环完整：上传 -> 入库 -> 检索 -> 问答 -> 流式 -> 删除 全部跑通")
    return 0


if __name__ == "__main__":
    sys.exit(main())
