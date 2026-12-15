"""用临时租户和本地模型对比 RRF 与精排，不调用线上 LLM。"""
import argparse
import asyncio
import base64
import json
import os
import sys
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import db
from app.config import settings
from app.services import embeddings, evaluation, ingestion, llm


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--answers", action="store_true")
    parser.add_argument("--model", default="qwen2.5:7b")
    parser.add_argument("--output", type=Path, default=ROOT / ".run" / "evaluation.json")
    parser.add_argument("--rescore", type=Path, help="用已有逐题记录重新计分，不调用模型")
    args = parser.parse_args()
    if args.rescore:
        runs = json.loads(args.rescore.read_text(encoding="utf-8"))
        for report in runs:
            for item, row in zip(report["cases"], report["rows"], strict=True):
                if row.get("error") == "精排未生效，已回退 RRF":
                    del row["error"]
                    row["rerank_fallback"] = True
                if "error" not in row:
                    row["metrics"] = evaluation.score(evaluation.Case(**item), row["files"], row["answer"])
            report["summary"] = evaluation.summarize(report["rows"])
            print(report["ranking"], report["summary"])
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(runs, ensure_ascii=False, indent=2), encoding="utf-8")
        return 0
    fixtures = ROOT / "tests" / "fixtures"
    cases = json.loads((fixtures / "rag_cases.json").read_text(encoding="utf-8"))
    tenant = f"eval-{uuid4().hex}"
    if not os.getenv("DATABASE_URL") and settings.postgres_host == "postgres":
        settings.postgres_host = "localhost"
    settings.llm_base_url = settings.ollama_base_url.rstrip("/") + "/v1"
    settings.llm_api_key = "ollama"
    settings.llm_model = args.model
    await db.init_db()
    try:
        await embeddings.init_embeddings()
        if args.answers:
            await llm.init_llm()
        for path in sorted((fixtures / "corpus").glob("*.md")):
            doc_id = uuid4()
            await db.execute(
                "INSERT INTO documents(id, tenant_id, filename, metadata) VALUES ($1,$2,$3,$4::jsonb)",
                doc_id, tenant, path.name, {"suite": "rag"},
            )
            await ingestion.process_ingest_job({
                "tenant_id": tenant, "filename": path.name, "document_id": str(doc_id),
                "data_b64": base64.b64encode(path.read_bytes()).decode(),
            })
        runs = []
        for answers in ([False, True] if args.answers else [False]):
            for ranking in ("rrf", "rerank"):
                batch = evaluation.Batch(name="制度样例", cases=cases, tenant_id=tenant,
                                         answers=answers, ranking=ranking)
                report = await evaluation.run(batch)
                print(ranking, "问答" if answers else "检索", report["summary"], flush=True)
                runs.append(report)
                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.write_text(json.dumps(runs, ensure_ascii=False, indent=2), encoding="utf-8")
        return int(any(r["summary"]["errors"] for r in runs))
    finally:
        try:
            await db.execute("DELETE FROM documents WHERE tenant_id=$1", tenant)
        finally:
            await llm.close_llm()
            await embeddings.close_embeddings()
            await db.close_db()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
