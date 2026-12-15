"""对本机 API 和 Worker 验证评测队列，不调用生成模型。"""
import time
from uuid import uuid4

import httpx
from http_auth import admin_headers


def main():
    tenant = "eval-test-" + uuid4().hex
    with httpx.Client(base_url="http://127.0.0.1:8000/api/v1/", headers=admin_headers(tenant),
                      timeout=180, trust_env=False) as client:
        upload = client.post("documents/upload", data={"tenant_id": tenant, "wait": "true",
                             "metadata": '{"category":"travel"}'},
                             files={"files": ("travel.md", "差旅费 800 元".encode(), "text/markdown")})
        doc = upload.raise_for_status().json()[0]
        try:
            assert doc["status"] == "ready", doc["message"]
            query = {"tenant_id": tenant, "query": "差旅费"}
            for category, count in [("travel", 1), ("other", 0)]:
                result = client.post("query/search", json={**query, "metadata_filter": {"category": category}})
                hits = result.raise_for_status().json()
                assert len(hits) == count
                if hits:
                    assert hits[0]["fusion_position"] == 1
            path = "admin/evaluations"
            job = client.post(path, json={"tenant_id": tenant, "name": "本地回归",
                              "cases": [{"query": "差旅费", "documents": ["travel.md"]}]})
            job_id = job.raise_for_status().json()["id"]
            for _ in range(60):
                jobs = client.get(path, params={"tenant_id": tenant}).raise_for_status().json()
                if jobs and jobs[0]["status"] in ("done", "failed"):
                    break
                time.sleep(.5)
            assert jobs[0]["status"] == "done", jobs
            detail = client.get(f"{path}/{job_id}", params={"tenant_id": tenant}).raise_for_status().json()
            assert detail["report"]["summary"]["recall_at_5"] == 1
            assert client.get(f"{path}/{job_id}", params={"tenant_id": tenant + "-other"}).status_code == 403
            assert client.get("conversations", params={"tenant_id": tenant}).json() == []
            print("通过 7")
        finally:
            client.delete(f"documents/{doc['document_id']}", params={"tenant_id": tenant}).raise_for_status()


if __name__ == "__main__":
    main()
