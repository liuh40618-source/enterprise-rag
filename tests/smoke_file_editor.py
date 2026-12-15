"""文件在线查看与编辑测试：编辑权限、保存重新入库、旧分块清理、乐观锁。

用法：
    .venv/Scripts/python.exe tests/smoke_file_editor.py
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
TENANT_ID = os.getenv("TENANT_ID", f"editor-test-{uuid.uuid4().hex[:8]}")
API = f"{BASE_URL}/api/v1"
AUTH = api_headers(TENANT_ID)

ORIGINAL = "# 测试制度\n\n原标准：每晚 800 元。\n关键词AlphaX。\n"
UPDATED = "# 测试制度\n\n新标准：每晚 1999 元。\n关键词BetaY。\n"

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def main() -> int:
    print(f"BASE_URL={BASE_URL}  TENANT_ID={TENANT_ID}")
    with httpx.Client(timeout=180.0, trust_env=False) as client:
        health = client.get(f"{BASE_URL}/health")
        check("服务健康检查", health.status_code == 200, f"HTTP {health.status_code}")
        if health.status_code != 200:
            return 1

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "制度.md"
            # 用 bytes 写入，避免 Windows 默认把 \n 转成 \r\n 导致内容比对失败
            path.write_bytes(ORIGINAL.encode("utf-8"))
            with path.open("rb") as fh:
                up = client.post(
                    f"{API}/documents/upload",
                    files={"files": ("制度.md", fh, "text/markdown")},
                    data={"tenant_id": TENANT_ID, "wait": "true"},
                    headers=AUTH,
                )
            check("文档上传入库", up.status_code in (200, 202), f"HTTP {up.status_code}")
            doc_id = up.json()[0]["document_id"]

            # 1. 读取原文
            got = client.get(f"{API}/documents/{doc_id}/content", params={"tenant_id": TENANT_ID}, headers=AUTH)
            check("读取文件成功", got.status_code == 200, f"HTTP {got.status_code}")
            info = got.json()
            check("纯文本标记为可编辑", info.get("editable") is True, str(info.get("editable_reason")))
            check("原文内容一致", info.get("content") == ORIGINAL, str(info.get("content"))[:60])
            old_sha = info["sha256"]

            # 2. 保存修改，同步重新入库
            saved = client.put(f"{API}/documents/{doc_id}/content", json={
                "content": UPDATED, "tenant_id": TENANT_ID, "expected_sha256": old_sha,
            }, headers=AUTH)
            check("保存修改成功", saved.status_code == 200, f"HTTP {saved.status_code}")
            if saved.status_code != 200:
                return 1
            check("重新入库有分块", saved.json()["document"]["chunk_count"] > 0, str(saved.json()["document"]["chunk_count"]))

            after = client.get(f"{API}/documents/{doc_id}/content", params={"tenant_id": TENANT_ID}, headers=AUTH).json()
            check("落盘内容已更新", after["content"] == UPDATED, str(after["content"])[:60])
            check("sha256 已刷新", after["sha256"] != old_sha, after["sha256"][:12])

            # 3. 关键：旧分块必须清掉，新内容必须可检索
            hit_new = client.post(f"{API}/query/search", json={
                "query": "关键词BetaY 新标准", "top_k": 10, "tenant_id": TENANT_ID,
            }, headers=AUTH).json()
            check("新内容可检索", any("1999" in h["content"] for h in hit_new), f"命中 {len(hit_new)} 条")

            hit_old = client.post(f"{API}/query/search", json={
                "query": "关键词AlphaX", "top_k": 10, "tenant_id": TENANT_ID,
            }, headers=AUTH).json()
            check("旧内容已从索引清除", not any("AlphaX" in h["content"] for h in hit_old), f"残留 {len(hit_old)} 条")

            # 4. 乐观锁：旧 sha 再提交必须被拒绝
            stale = client.put(f"{API}/documents/{doc_id}/content", json={
                "content": "覆盖内容", "tenant_id": TENANT_ID, "expected_sha256": old_sha,
            }, headers=AUTH)
            check("过期版本被拒绝", stale.status_code == 409, f"HTTP {stale.status_code}")

            # 5. 二进制文档只读
            try:
                from docx import Document
                docx_path = Path(tmp) / "只读.docx"
                d = Document()
                d.add_paragraph("这个文件只能查看不能改")
                d.save(docx_path)
                with docx_path.open("rb") as fh:
                    up2 = client.post(
                        f"{API}/documents/upload",
                        files={"files": ("只读.docx", fh, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
                        data={"tenant_id": TENANT_ID, "wait": "true"},
                        headers=AUTH,
                    )
                doc2_id = up2.json()[0]["document_id"]
                info2 = client.get(f"{API}/documents/{doc2_id}/content", params={"tenant_id": TENANT_ID}, headers=AUTH)
                check("DOCX 打开不报错", info2.status_code == 200, f"HTTP {info2.status_code}")
                if info2.status_code == 200:
                    d2 = info2.json()
                    check("DOCX 标记为只读", d2.get("editable") is False, str(d2.get("editable_reason")))
                denied = client.put(f"{API}/documents/{doc2_id}/content", json={
                    "content": "试图修改", "tenant_id": TENANT_ID,
                }, headers=AUTH)
                check("DOCX 修改被拒绝", denied.status_code == 400, f"HTTP {denied.status_code}")
            except ImportError:
                check("DOCX 只读测试", False, "python-docx 未安装")

    failed = [name for name, ok, _ in CHECKS if not ok]
    print("\n===== 汇总 =====")
    print(f"通过 {len(CHECKS) - len(failed)}/{len(CHECKS)}")
    if failed:
        print("失败项：" + "、".join(failed))
        return 1
    print("文件查看、编辑、重新入库闭环完整")
    return 0


if __name__ == "__main__":
    sys.exit(main())
