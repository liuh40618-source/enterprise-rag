"""RAG 数据完整性与运行时行为回归。"""
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import db
from app.config import settings
from app.parsers import ParsedSection, parse_document
from app.schemas import AskRequest, ChunkHit
from app.services import (
    chunking,
    embeddings,
    evaluation,
    ingestion,
    memory,
    qa,
    rerank,
    retriever,
    runtime,
)


class Quality(unittest.IsolatedAsyncioTestCase):
    def test_spans(self):
        for size in (1, 2, 10, 30, 800):
            for overlap in (-1, 0, 2, 120, 999):
                text = "A" * size + "尾\n\n" + "甲。\t乙\n丙" * 80 + "末"
                with patch.object(settings, "chunk_size", size), patch.object(settings, "chunk_overlap", overlap):
                    chunks = chunking.build_chunks([ParsedSection(text, {"page": 2})])
                covered = set()
                for chunk in chunks:
                    m = chunk["metadata"]
                    a, b = m["char_start"], m["char_end"]
                    self.assertEqual(m["page"], 2)
                    self.assertEqual(chunk["content"], text[a:b])
                    self.assertTrue(0 < b - a <= size)
                    covered.update(range(a, b))
                self.assertTrue(all(i in covered or c.isspace() for i, c in enumerate(text)))

    async def test_memory(self):
        params = {"short_term_turns": 0, "memory_top_k": 8, "memory_similarity_threshold": 0.0}
        with (
            patch.object(settings, "memory_enabled", True),
            patch.object(runtime, "get_settings", return_value=params),
            patch.object(memory, "create_conversation", return_value=uuid4()),
            patch.object(memory, "conversation_belongs", return_value=True),
            patch.object(qa.access, "resolve_allowed_kbs", return_value=["default"]),
            patch.object(embeddings, "embed_query", return_value=[0.5]) as embed,
            patch.object(db, "fetch", return_value=[]) as fetch,
        ):
            await qa._prepare(AskRequest(query="报销"))
            embed.assert_awaited_once()
            first, second = fetch.await_args_list
            self.assertEqual(first.args[1:], ("[0.5]", "default", 0.0, 8))
            self.assertEqual(second.args[1], first.args[1])
            params["memory_top_k"] = 0
            fetch.reset_mock()
            with patch.object(retriever, "embed_query", return_value=[0.5]):
                await qa._prepare(AskRequest(query="报销"))
            fetch.assert_awaited_once()

    async def test_filter(self):
        def row(v, t):
            return {"id": uuid4(), "document_id": uuid4(), "filename": "制度", "ordinal": 0,
                    "content": "报销", "metadata": {}, "score": 0.01, "vector_score": v,
                    "text_score": t, "kb_id": "default", "kb_name": "默认"}

        rows = [row(.1, None), row(.2, .9), row(.9, None)]

        async def fetch(sql, *args):
            self.assertEqual(args[2], {"type": "HR"})
            return rows[:args[6]]

        with patch.object(db, "fetch", fetch):
            hits = await retriever.search("报销", query_embedding=[0.5], metadata_filter={"type": "HR"},
                                          params={"similarity_threshold": .8, "top_k": 1})
        self.assertEqual([h.chunk_id for h in hits], [rows[1]["id"]])

    async def test_hidden_sources(self):
        async def stream(*args, **kwargs):
            yield "回答"

        with (
            patch.object(qa, "_prepare", return_value=([object()], [], [], None, None, {})),
            patch.object(qa, "_visible_kbs", return_value=[]),
            patch.object(qa.llm, "answer_stream", stream),
            patch.object(qa.llm, "answer", return_value="回答"),
        ):
            req = AskRequest(query="报销", include_sources=False)
            self.assertIsNone(req.top_k)
            self.assertEqual((await qa.ask(req)).sources, [])
            events = [item async for item in qa.ask_stream(req)]
            self.assertEqual(json.loads(events[0][1])["sources"], [])

    def test_metrics(self):
        self.assertEqual(qa.citation_check("[2][2][0][9]", 2), {"cited_indices": [2], "invalid_indices": [0, 9]})
        case = evaluation.Case(query="报销", documents=["a", "b"], keywords=["800元"])
        metrics = evaluation.score(case, ["c", "a", "a", "d", "e", "b"], "800 元[2][9]")
        self.assertEqual(metrics, {"recall_at_5": .5, "mrr": .5, "citation_accuracy": .5, "citation_coverage": .5,
                                   "keyword_coverage": 1, "refusal_accuracy": 1})
        refused = evaluation.Case(query="其他", refuse=True)
        self.assertEqual(evaluation.score(refused, [], "根据现有资料无法确定答案"), {"refusal_accuracy": 1})
        summary = evaluation.summarize([{"metrics": metrics, "ms": 8, "rerank_fallback": True},
                                        {"error": "timeout", "ms": 100}])
        self.assertEqual((summary["p95_ms"], summary["errors"], summary["fallbacks"]), (100, 1, 1))

    async def test_rerank_and_location(self):
        hits = [ChunkHit(chunk_id=uuid4(), document_id=uuid4(), filename="制度", ordinal=i,
                         content="原文" * 140, score=.02, metadata={"page": 2, "char_start": 10, "char_end": 290})
                for i in range(2)]
        with patch.object(rerank.httpx.AsyncClient, "post") as post:
            def response(order):
                return rerank.httpx.Response(200, request=rerank.httpx.Request("POST", "http://localhost"),
                                             json={"message": {"content": order}})
            post.side_effect = [response("[2,1]"), response("[1,1]"), TimeoutError()]
            ranked = await rerank.rank("报销", hits)
            self.assertEqual([h.ordinal for h in ranked], [1, 0])
            ref = qa._sources(ranked)[0]
            self.assertEqual((ref.index, ref.page, ref.char_start, ref.char_end), (1, 2, 10, 290))
            self.assertEqual(ref.excerpt, hits[1].content)
            self.assertEqual(ref.document_id, hits[1].document_id)
            self.assertIs(await rerank.rank("报销", hits), hits)
            self.assertIs(await rerank.rank("报销", hits), hits)

    def test_office(self):
        from openpyxl import Workbook
        from pptx import Presentation

        book = Workbook()
        book.active.append(["城市", "标准"])
        book.active.append(["上海", 0])
        buf = io.BytesIO()
        book.save(buf)
        section = parse_document("财务.xlsx", None, buf.getvalue())[1]
        self.assertIn("标准：0", section.text)
        self.assertEqual(section.metadata["row"], 2)
        slides = Presentation()
        slide = slides.slides.add_slide(slides.slide_layouts[6])
        slide.shapes.add_table(1, 1, 0, 0, 1000000, 1000000).table.cell(0, 0).text = "住宿"
        buf = io.BytesIO()
        slides.save(buf)
        section = parse_document("课件.pptx", None, buf.getvalue())[0]
        self.assertEqual((section.text, section.metadata["page"]), ("住宿", 1))

    async def test_parent(self):
        text = "制度" * 550
        with patch.object(settings, "hierarchical_chunks", True):
            chunks = chunking.build_chunks([ParsedSection(text)])
        doc = uuid4()
        rows = [{"id": uuid4(), "document_id": doc, "key": c["metadata"]["_parent"], "valid": True,
                 "start_at": c["metadata"]["char_start"], "content": c["content"]} for c in chunks]
        hits = [ChunkHit(chunk_id=row["id"], document_id=doc, filename="制度", ordinal=i, score=.02,
                         **chunks[i]) for i, row in enumerate(rows)]
        with patch.object(db, "fetch", return_value=rows):
            expanded = await retriever.expand_parents(hits, "t", None)
            self.assertEqual([h.content for h in expanded], [text])
            rows[0]["valid"] = False
            self.assertEqual(await retriever.expand_parents(hits[1:], "t", None), hits[1:])

    async def test_incremental(self):
        with (
            patch.object(db, "fetch", return_value=[{"content": "旧", "vector": "[1]"}]),
            patch.object(ingestion, "embed_texts", return_value=[[2]]) as embed,
        ):
            values = await ingestion._chunk_vectors(uuid4(), "t", [{"content": v} for v in "旧新新"], True)
            embed.assert_awaited_once_with(["新"])
            self.assertEqual(values, ["[1]", "[2]", "[2]"])

    async def test_rewrite(self):
        with patch.object(retriever, "_recall", return_value=[]) as recall:
            await retriever.search("那试用期呢？", previous="请假怎么算？", params={"rewrite_enabled": True})
            self.assertEqual([c.args[0] for c in recall.await_args_list], ["那试用期呢？", "请假怎么算？ 那试用期呢"])


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    print(f"通过 {result.testsRun - len(result.failures) - len(result.errors)}")
    sys.exit(not result.wasSuccessful())
