"""固定题集评测。每次冻结参数，复用线上 ACL 和问答路径，不创建会话。"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import time
from datetime import UTC, datetime
from statistics import mean
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..config import settings
from ..schemas import AskRequest
from . import access, qa, retriever, runtime

logger = logging.getLogger(__name__)


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    query: str = Field(min_length=1, max_length=4000)
    documents: list[str] = Field(default_factory=list, max_length=30)
    reference: str = Field(default="", max_length=4000)
    keywords: list[str] = Field(default_factory=list, max_length=30)
    refuse: bool = False
    kb_ids: list[str] | None = None

    @model_validator(mode="after")
    def validate_labels(self):
        if self.refuse == bool(self.documents) or any(not s for s in self.documents + self.keywords):
            raise ValueError("可回答题需填写来源文件名，拒答题需留空来源，标签不可为空")
        return self


class Batch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: str = "default"
    user_id: str = "anonymous"
    name: str = Field(min_length=1, max_length=100)
    cases: list[Case] = Field(min_length=1, max_length=100)
    answers: bool = False
    ranking: Literal["rrf", "rerank"] = "rrf"
    top_k: int = Field(default=8, ge=5, le=30)


def score(case: Case, files: list[str], answer: str | None) -> dict:
    expected = set(case.documents)
    metrics = {}
    if expected:
        metrics["recall_at_5"] = len(expected.intersection(files[:5])) / len(expected)
        metrics["mrr"] = next((1 / i for i, f in enumerate(files, 1) if f in expected), 0)
    if answer is None:
        return metrics
    refused = any(s in answer for s in (
        "知识库里暂时没有", "知识库中暂时没有", "根据现有资料无法确定答案", "资料中未提及",
    ))
    metrics["refusal_accuracy"] = int(bool(answer.strip()) and refused == case.refuse)
    if expected:
        numbers = [int(n) for n in re.findall(r"\[(\d{1,9})\]", answer)]
        correct = sum(1 for n in numbers if 1 <= n <= len(files) and files[n - 1] in expected)
        metrics["citation_accuracy"] = correct / max(1, len(numbers))
        cited = {files[n - 1] for n in numbers if 1 <= n <= len(files)}
        metrics["citation_coverage"] = len(expected.intersection(cited)) / len(expected)
        if case.keywords:
            text = re.sub(r"\[\d+\]|\s+", "", answer).casefold()
            metrics["keyword_coverage"] = mean(
                "".join(k.split()).casefold() in text for k in case.keywords
            )
    return metrics


def summarize(rows: list[dict]) -> dict:
    valid = [row for row in rows if "error" not in row]
    latencies = sorted(row["ms"] for row in rows)
    keys = sorted({k for row in valid for k in row["metrics"]})
    return {
        "total": len(rows), "errors": len(rows) - len(valid),
        "fallbacks": sum(bool(r.get("rerank_fallback")) for r in rows),
        "p95_ms": latencies[math.ceil(len(rows) * .95) - 1] if rows else None,
        **{k: round(mean(r["metrics"][k] for r in valid if k in r["metrics"]), 4) for k in keys},
    }


async def run(batch: Batch) -> dict:
    params = dict(await runtime.get_settings(batch.tenant_id))
    params.update(top_k=batch.top_k, rerank_enabled=batch.ranking == "rerank")
    cases = [case.model_dump() for case in batch.cases]
    digest = hashlib.sha256(json.dumps(cases, sort_keys=True).encode()).hexdigest()
    rows = []
    for case in batch.cases:
        req = AskRequest(query=case.query, tenant_id=batch.tenant_id, user_id=batch.user_id,
                         kb_ids=case.kb_ids, use_memory=False)
        started = time.perf_counter()
        row = {"query": case.query}
        try:
            if batch.answers:
                response = await qa.ask(req, evaluation=params)
                sources = response.sources
                answer = response.answer
            else:
                allowed = await access.resolve_allowed_kbs(req.tenant_id, req.user_id, req.kb_ids)
                sources = await retriever.search(req.query, tenant_id=req.tenant_id, kb_ids=allowed, params=params)
                answer = None
            files = [s.filename for s in sources]
            row.update(files=files, answer=answer, metrics=score(case, files, answer))
            if params["rerank_enabled"] and len(sources) > 1 and sources[0].rerank_position is None:
                row["rerank_fallback"] = True
        except Exception as exc:
            logger.exception("评测第 %d 题失败", len(rows) + 1)
            row["error"] = type(exc).__name__
        row["ms"] = round((time.perf_counter() - started) * 1000, 2)
        rows.append(row)
    return {
        **batch.model_dump(), "dataset_hash": digest, "params": params,
        "time": datetime.now(UTC).isoformat(timespec="seconds"),
        "embedding": settings.embedding_model, "llm": settings.llm_model if batch.answers else None,
        "reranker": settings.rerank_model if params["rerank_enabled"] else None,
        "rows": rows, "summary": summarize(rows),
    }
