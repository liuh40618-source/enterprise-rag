"""RAG 编排：记忆召回 → 检索 → 组装上下文 → 生成答案 → 异步沉淀长期记忆。"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from uuid import UUID

from ..config import settings
from ..schemas import AskRequest, AskResponse, ChunkHit, SourceRef
from . import access, embeddings, llm, memory, retriever, runtime

# 寒暄白名单：只放行明确的打招呼/致谢/告别整句，绝不让含实质内容的提问被误判。
# 归一化后做精确匹配；任何带提问意图（吗/？/多少/怎么…）的句子都不在此列。
_SMALL_TALK = {
    "你好", "您好", "你好呀", "嗨", "哈喽", "hi", "hello", "hey",
    "在吗", "在不在", "早上好", "早", "下午好", "晚上好", "晚安",
    "谢谢", "多谢", "感谢", "谢谢你", "麻烦了", "好的", "收到",
    "再见", "拜拜", "bye", "你是谁", "你叫什么", "你叫什么名字",
}
_PUNCT_RE = re.compile(r"[\s，。！？、,.!?~～…—\-_]+")


def is_small_talk(query: str) -> bool:
    """整句归一化后精确命中寒暄词才返回 True。"""
    text = _PUNCT_RE.sub("", query).lower().strip()
    return text in _SMALL_TALK


async def _visible_kbs(req: AskRequest) -> list[dict]:
    """本次提问实际可见的知识库（用户勾选范围与权限取交集）。"""
    kbs = await access.list_accessible_kbs(req.tenant_id, req.user_id)
    if req.kb_ids:
        wanted = {k for k in req.kb_ids if k}
        kbs = [k for k in kbs if k.get("id") in wanted]
    return kbs


def _kb_label(kb: dict) -> str:
    return str(kb.get("name") or kb.get("id") or "知识库")


def _kb_topic(kb: dict) -> str:
    """从真实名称/描述里取一个短主题词，避免编造库外内容。"""
    desc = str(kb.get("description") or "").strip()
    if desc:
        first = re.split(r"[，,。；;、\n]", desc, maxsplit=1)[0].strip()
        if first:
            return first[:24]
    return _kb_label(kb)


def _scope_details(kbs: list[dict]) -> str:
    lines: list[str] = []
    for kb in kbs[:8]:
        desc = str(kb.get("description") or "").strip()
        lines.append(f"- {_kb_label(kb)}" + (f"：{desc}" if desc else ""))
    return "\n".join(lines)


def _doc_topics(hits: list[ChunkHit], limit: int = 4) -> list[str]:
    """从已召回片段里提取真实标题，作为可改问的库内主题。"""
    heads: list[str] = []
    for hit in hits:
        for line in (hit.content or "").splitlines():
            line = line.strip()
            if line.startswith("#"):
                title = line.lstrip("#").strip()
                if title and title not in heads:
                    heads.append(title)
    if heads:
        return heads[:limit]

    # 没有 Markdown 标题时退回外部文档标题或文件名，不编造主题
    fallback: list[str] = []
    for hit in hits:
        title = str(hit.metadata.get("source_title") or hit.filename.rsplit(".", 1)[0]).strip()
        if title and title not in fallback:
            fallback.append(title)
    return fallback[:limit]


def _scope_topics(kbs: list[dict], hits: list[ChunkHit] | None = None) -> str:
    topics = _doc_topics(hits or [])
    for kb in kbs[:3]:
        topic = _kb_topic(kb)
        if topic not in topics:
            topics.append(topic)
    return "、".join(topics[:4]) or "现有知识库"


def _out_of_scope_hint(kbs: list[dict], hits: list[ChunkHit] | None = None) -> str:
    """完全无召回时的直接引导文案。"""
    if not kbs:
        return (
            "知识库里暂时没有与这个问题相关的内容，也没有可用的知识库。"
            "请检查知识库是否已创建并完成授权。"
        )
    guide = f"可以换个问法，或直接问我{_scope_topics(kbs, hits)}等方面的内容。"
    return (
        "知识库里暂时没有与这个问题相关的内容。\n\n"
        "目前你可以查询这些知识库：\n" + _scope_details(kbs) + "\n\n" + guide
    )


async def build_out_of_scope_hint(req: AskRequest) -> str | None:
    """问题超出库内范围时，引导用户改问库里有的内容。

    文案只依据知识库的真实名称与描述，不编造库内不存在的数据或结论。
    """
    return _out_of_scope_hint(await _visible_kbs(req))


def _scope_hint(kbs: list[dict], hits: list[ChunkHit] | None = None) -> str:
    """给 LLM 的范围判断规则：库外问题改问库内主题，库内问题照常严格作答。"""
    if not kbs:
        return (
            "当前没有可用的知识库。只有当【参考资料】与【问题】明显无关、或资料不足以回答时，"
            "只回复：知识库里暂时没有与这个问题相关的内容，也没有可用的知识库，请检查知识库是否已创建并完成授权。"
        )
    guide = (
        "知识库里暂时没有与这个问题相关的内容。"
        f"可以换个问法，或直接问我{_scope_topics(kbs, hits)}等方面的内容。"
    )
    return (
        "当前用户可查询的知识库范围：\n" + _scope_details(kbs) + "\n\n"
        "【范围判断规则】\n"
        "1. 只有当【参考资料】与【问题】明显无关、或资料不足以回答问题时，才按下面的引导语回复，不要复述无关资料。\n"
        f"2. 引导语：{guide}\n"
        "3. 资料确实能回答的问题，仍按上面的严格度规则正常作答，不要套用引导语。\n"
        "4. 引导语中不要出现「另外说明」「根据现有资料无法确定答案」，也不要编造库外事实。"
    )


def _out_of_scope_tail(kbs: list[dict]) -> str:
    """有记忆但无资料时，在回答末尾补一句轻量引导。"""
    if not kbs:
        return ""
    return f"\n\n如果你想查知识库里已有的内容，可以直接问我{_scope_topics(kbs)}等方面的问题。"


def citation_check(answer: str, count: int) -> dict:
    indices = list(dict.fromkeys(int(i) for i in re.findall(r"\[(\d{1,9})\]", answer)))
    return {
        "cited_indices": [i for i in indices if 1 <= i <= count],
        "invalid_indices": [i for i in indices if not 1 <= i <= count],
    }


def _sources(hits: list[ChunkHit]) -> list[SourceRef]:
    refs: list[SourceRef] = []
    for i, hit in enumerate(hits, start=1):
        location = {
            key: value for key in ("page", "section", "char_start", "char_end", "row")
            if type(value := hit.metadata.get(key)) is int and value >= 0
        }
        refs.append(
            SourceRef(
                index=i,
                document_id=hit.document_id,
                ocr=hit.metadata.get("ocr") is True,
                sheet=hit.metadata.get("sheet") if isinstance(hit.metadata.get("sheet"), str) else None,
                rerank_position=hit.rerank_position,
                **location,
                filename=hit.filename,
                kb_id=hit.kb_id,
                kb_name=hit.kb_name,
                chunk_id=hit.chunk_id,
                ordinal=hit.ordinal,
                score=round(hit.score, 6),
                excerpt=hit.content,
            )
        )
    return refs


async def _prepare(req: AskRequest, *, evaluation: dict | None = None) -> tuple[list[ChunkHit], list, list[dict], UUID | None, dict | None, dict]:
    """公共前置：解析会话 → 召回历史与长期记忆 → 读取回溯锚点 → 向量检索。

    同时把该租户的运行时参数一并带出来，供检索与生成两段使用——
    一次问答只查一次参数，避免中途被管理端改动导致上下文错位。
    """
    params = evaluation if evaluation is not None else await runtime.get_settings(req.tenant_id)
    use_session = settings.memory_enabled and evaluation is None

    conversation_id = req.conversation_id
    if conversation_id is None and use_session:
        conversation_id = await memory.create_conversation(
            req.tenant_id, title=req.query[:30]
        )

    history: list = []
    memories: list[dict] = []
    embedding = None
    if use_session:
        if conversation_id:
            if not await memory.conversation_belongs(conversation_id, req.tenant_id):
                raise ValueError("会话不存在或不属于当前租户")
            history = await memory.get_recent_messages(
                conversation_id, turns=params.get("short_term_turns"), tenant_id=req.tenant_id
            )
        memory_top_k = int(params.get("memory_top_k", settings.memory_top_k))
        if req.use_memory and memory_top_k > 0:
            embedding = await embeddings.embed_query(req.query)
            memories = await memory.search_memories(
                req.query, req.tenant_id, top_k=memory_top_k,
                similarity_threshold=params.get("memory_similarity_threshold"),
                query_embedding=embedding,
            )

    # 二次提问锚点：用户显式选中某条历史记忆，作为本轮的明确上下文
    anchor: dict | None = None
    if req.anchor_memory_id:
        anchor = await memory.get_memory(req.anchor_memory_id, req.tenant_id)
        if anchor is None:
            raise ValueError("锚点记忆不存在或不属于该租户")
        # 锚点优先展示，避免被自动召回挤掉
        memories = [anchor] + [m for m in memories if m["id"] != anchor["id"]]

    # 范围由后端决定：用户勾选的 kb_ids 只是意图，先与该用户实际权限取交集
    allowed = await access.resolve_allowed_kbs(req.tenant_id, req.user_id, req.kb_ids)
    hits = await retriever.search(
        query=req.query,
        top_k=req.top_k,
        tenant_id=req.tenant_id,
        metadata_filter=req.metadata_filter,
        query_embedding=embedding,
        kb_ids=allowed,
        params=params,
        previous=next((m.content for m in reversed(history) if m.role == "user"), ""),
    )
    if params.get("expand_parents"):
        hits = await retriever.expand_parents(hits, req.tenant_id, req.metadata_filter)
    return hits, history, memories, conversation_id, anchor, params


async def _persist(
    req: AskRequest, conversation_id: UUID | None, answer: str,
    sources: list[SourceRef], hits: list[ChunkHit],
) -> None:
    """写短期消息 + 异步入队长期记忆抽取。"""
    if not settings.memory_enabled or conversation_id is None:
        return
    src_json = [s.model_dump(mode="json") for s in sources]
    await memory.append_message(conversation_id, req.tenant_id, "user", req.query)
    await memory.append_message(conversation_id, req.tenant_id, "assistant", answer, src_json)
    if req.use_memory:
        await memory.enqueue_memory_extraction(
            req.tenant_id, req.query, answer, conversation_id
        )


async def ask(req: AskRequest, *, evaluation: dict | None = None) -> AskResponse:
    # 寒暄/闲聊：跳过检索、记忆与严格提示词，避免"你好"也被逐字对照资料
    if is_small_talk(req.query):
        answer = await llm.small_talk_reply(req.query)
        return AskResponse(
            answer=answer, sources=[], model=settings.llm_model,
            retrieved=0, conversation_id=None, memories_used=0,
        )

    hits, history, memories, conversation_id, anchor, params = await _prepare(req, evaluation=evaluation)
    visible_kbs = await _visible_kbs(req)

    # 完全无召回、无记忆、无锚点：给出范围引导而非干巴巴的拒答
    if (not hits and not memories and not anchor
            and params.get("refuse_when_empty", True)):
        answer = _out_of_scope_hint(visible_kbs, hits) or llm.EMPTY_ANSWER
        return AskResponse(
            answer=answer, sources=[], model=settings.llm_model,
            retrieved=0, conversation_id=conversation_id, memories_used=0,
        )

    anchor_text = anchor["content"] if anchor else None
    answer = await llm.answer(
        req.query, hits, history, memories, anchor_text, params,
        scope_hint=_scope_hint(visible_kbs, hits),
    )
    if not hits and (memories or anchor):
        answer += _out_of_scope_tail(visible_kbs)
    sources = _sources(hits) if req.include_sources else []
    await _persist(req, conversation_id, answer, sources, hits)
    return AskResponse(
        answer=answer,
        sources=sources,
        **(citation_check(answer, len(hits)) if req.include_sources else {}),
        model=settings.llm_model,
        retrieved=len(hits),
        conversation_id=conversation_id,
        memories_used=len(memories),
        anchor=anchor["content"] if anchor else None,
    )


async def ask_stream(req: AskRequest) -> AsyncIterator[tuple[str, str]]:
    """产出 (event, data) 对：先 meta，再 delta 文本，最后 done。"""
    # 寒暄/闲聊：仍走同一套事件协议，但不检索、不注入资料/记忆
    if is_small_talk(req.query):
        yield "sources", json.dumps({
            "sources": [], "model": settings.llm_model, "retrieved": 0,
            "conversation_id": None, "memories_used": 0, "anchor": None,
            "strictness": 0, "temperature": 0.7,
        }, ensure_ascii=False)
        async for delta in llm.small_talk_reply_stream(req.query):
            yield "delta", delta
        yield "done", "[DONE]"
        return

    hits, history, memories, conversation_id, anchor, params = await _prepare(req)
    visible_kbs = await _visible_kbs(req)
    sources = _sources(hits) if req.include_sources else []
    yield (
        "sources",
        json.dumps(
            {
                "sources": [s.model_dump(mode="json") for s in sources],
                "model": settings.llm_model,
                "retrieved": len(hits),
                "conversation_id": str(conversation_id) if conversation_id else None,
                "memories_used": len(memories),
                "anchor": anchor["content"] if anchor else None,
                # 让前端能显示本轮实际生效的严格度，便于排查"为什么答得这么死"
                "strictness": int(params.get("strictness", 3)),
                "temperature": float(params.get("temperature", settings.llm_temperature)),
            },
            ensure_ascii=False,
        ),
    )
    # 完全无召回、无记忆、无锚点：推引导文案代替空拒答
    if (not hits and not memories and not anchor
            and params.get("refuse_when_empty", True)):
        hint = _out_of_scope_hint(visible_kbs, hits) or llm.EMPTY_ANSWER
        yield "delta", hint
        yield "done", "[DONE]"
        return

    chunks: list[str] = []
    anchor_text = anchor["content"] if anchor else None
    scope_hint = _scope_hint(visible_kbs, hits)
    async for delta in llm.answer_stream(
        req.query, hits, history, memories, anchor_text, params,
        scope_hint=scope_hint,
    ):
        chunks.append(delta)
        yield "delta", delta
    answer = "".join(chunks)

    # 有记忆但库内无资料：回答末尾追加一句引导，指向真实可查的知识库主题
    if not hits and (memories or anchor):
        tail = _out_of_scope_tail(visible_kbs)
        if tail:
            chunks.append(tail)
            answer += tail
            yield "delta", tail

    await _persist(req, conversation_id, answer, sources, hits)
    if req.include_sources:
        yield "citations", json.dumps(citation_check(answer, len(hits)))
    yield "done", "[DONE]"
