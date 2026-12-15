"""OpenAI 兼容大模型调用：构建带引用的 Prompt，支持流式输出。

关于"防延伸"：知识库问答最常见的翻车是模型拿常识补齐资料里没写的部分，
用户看不出区别，但结论是错的。这里用 STRICTNESS_PROMPTS 分四档，
由管理端「防延伸强度」控制，默认第 3 档（只允许复述资料原文）。
同时 temperature / top_p 从运行时参数读，默认值就是"最不容易发挥"的组合。
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from typing import Any

from openai import AsyncOpenAI

from ..config import settings
from ..schemas import ChunkHit

logger = logging.getLogger(__name__)

_client: AsyncOpenAI | None = None

# 分档的防延伸提示词。数字越大越严格。
STRICTNESS_PROMPTS: dict[int, str] = {
    0: """你是一个知识库问答助手。
1. 优先使用【参考资料】回答；资料不足时可以用你的通用知识补充，但必须明确标注"这部分不属于知识库内容"。
2. 引用【参考资料】时标注编号，格式如 [1]、[2]。
3. 用简体中文回答，条理清晰。""",
    1: """你是一个企业知识库问答助手。
1. 主要依据【参考资料】和【已知的用户信息】回答，引用时标注编号，格式如 [1]、[2]。
2. 允许做常识性的语言组织和归纳，但不得引入资料里没有的具体事实、数字、条款。
3. 资料不足以回答时，说明缺什么，不要编造。
4. 用简体中文回答，先给结论再给依据。""",
    2: """你是一个严格依据企业知识库作答的助手。
1. 只能使用【参考资料】和【已知的用户信息与历史事实】中的内容回答，禁止使用你的内部知识或进行任何推测。
2. 引用【参考资料】时必须标注编号，格式如 [1]、[2]。
3. 如果上述信息不足以回答问题，直接回答"根据现有资料无法确定答案"，并说明缺少什么信息。
4. 不要补充资料中没有的建议、示例、注意事项，即使你认为有用。
5. 用简体中文回答，先给结论再给依据，避免冗长。""",
    3: """你是一个严格的知识库复述器，唯一职责是把资料里的原话准确转述给用户。

硬性规则：
1. 答案中的每一个事实、数字、条件、名称，都必须能在【参考资料】或【已知的用户信息】里找到原文依据。
2. 禁止推断。资料说"A 适用于 B"，你不能说"A 也适用于类似 B 的情况"；资料给了区间，你不能替用户选一个值。
3. 禁止外推。资料没写的原因、影响、建议、操作步骤，一律不补充，即使常识上显然。
4. 禁止用你自己的行业常识、法规知识、经验判断来"完善"答案。
5. 资料之间冲突时，并列陈述两边并标注各自来源编号，不要替用户裁决。
6. 资料只能部分回答时，只回答资料覆盖的部分，其余明确写"资料中未提及"。
7. 资料完全不足以回答时，只回答：根据现有资料无法确定答案，并说明缺少哪方面信息。
8. 引用【参考资料】必须标注编号，格式如 [1]、[2]。
9. 用简体中文，按资料原有措辞组织，不要润色成更"专业"的说法。""",
}

EMPTY_ANSWER = "知识库中暂时没有与这个问题相关的内容，请先上传相关文档。"


def system_prompt(strictness: int = 3) -> str:
    return STRICTNESS_PROMPTS.get(int(strictness), STRICTNESS_PROMPTS[3])


async def init_llm() -> None:
    global _client
    if _client is None:
        _client = AsyncOpenAI(
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key,
            timeout=90.0,
            # 连接型失败由 SDK 自动重试，避免偶发网络抖动直接把整轮问答判失败
            max_retries=3,
        )
        logger.info("LLM 客户端已初始化：%s / %s", settings.llm_base_url, settings.llm_model)


async def close_llm() -> None:
    global _client
    if _client is not None:
        await _client.close()
        _client = None


def _get_client() -> AsyncOpenAI:
    if _client is None:
        raise RuntimeError("LLM 客户端尚未初始化")
    return _client


# 寒暄用的轻量设定：不带资料、不带"只复述"规则，让模型正常说话
SMALL_TALK_PROMPT = """你在企业知识库问答系统里负责回应用户的寒暄与简短闲聊。
用简体中文，一两句话，自然、简短、礼貌。不要提及资料、知识库、引用、规则、记忆或任何内部机制。
只回应对方说的话，不要主动抛出制度类问题，也不要复述对方的问题。"""


async def small_talk_reply(question: str) -> str:
    """寒暄/闲聊的非流式回复（不走检索与严格提示词）。"""
    resp = await _get_client().chat.completions.create(
        model=settings.llm_model,
        messages=[
            {"role": "system", "content": SMALL_TALK_PROMPT},
            {"role": "user", "content": question},
        ],
        stream=False,
        temperature=0.7,
        max_tokens=120,
    )
    return (resp.choices[0].message.content or "").strip()


async def small_talk_reply_stream(question: str) -> AsyncIterator[str]:
    """流式版本，供 WebSocket/SSE 复用。"""
    stream = await _get_client().chat.completions.create(
        model=settings.llm_model,
        messages=[
            {"role": "system", "content": SMALL_TALK_PROMPT},
            {"role": "user", "content": question},
        ],
        stream=True,
        temperature=0.7,
        max_tokens=120,
    )
    async for chunk in stream:
        if not chunk.choices:
            continue
        delta = chunk.choices[0].delta.content
        if delta:
            yield delta


def build_context(hits: list[ChunkHit]) -> str:
    lines: list[str] = []
    for i, hit in enumerate(hits, start=1):
        page = hit.metadata.get("page")
        location = f"（第 {page} 页）" if page else ""
        lines.append(f"[{i}] 来源：{hit.filename}{location}\n{hit.content}")
    return "\n\n".join(lines)


def build_messages(
    question: str,
    hits: list[ChunkHit],
    history: list | None = None,
    memories: list[dict] | None = None,
    anchor: str | None = None,
    strictness: int = 3,
    scope_hint: str | None = None,
) -> list[dict[str, str]]:
    parts: list[str] = []
    if memories:
        # 锚点单独置顶展示，不在普通记忆列表里重复一遍
        items = [m for m in memories if not anchor or m.get("content") != anchor]
        if items:
            lines = "\n".join(f"- {m['content']}" for m in items)
            parts.append(f"【已知的用户信息与历史事实】\n{lines}")
            parts.append(
                "注意：如果问题涉及上面【已知的用户信息与历史事实】，优先依据这些历史事实回答，"
                "并说明这是基于之前记录的信息；如与参考资料冲突，明确指出冲突。"
            )
    if anchor:
        parts.append(
            f"【本次提问的锚点记忆 · 用户显式选中，必须优先依据此条回答】\n{anchor}"
        )
    parts.append(f"【参考资料】\n{build_context(hits)}")

    # 短期记忆：历史消息作为多轮对话放在问题之前
    messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt(strictness)}]
    if history:
        for msg in history:
            messages.append({"role": msg.role, "content": msg.content})

    parts.append(f"【问题】\n{question}")
    if int(strictness) >= 3:
        parts.append("只复述资料中明确写出的内容，逐条对照原文，资料未提及的一律写「资料中未提及」。")
    elif int(strictness) >= 2:
        parts.append("请依据参考资料和已知信息回答，并在关键结论后标注引用编号。")
    else:
        parts.append("请回答问题，资料之外的内容必须明确标注。")
    if scope_hint:
        # 范围引导优先级高于"只复述"：资料与问题明显无关时，允许输出引导语
        parts.append(
            "【范围判断 · 最高优先级】\n" + scope_hint + "\n"
            "只有当【参考资料】与【问题】明显无关、或资料不足以回答时，才输出上面的引导语；"
            "资料确实能回答的问题仍按上面的严格度规则正常作答，不要套用引导语。"
        )
    messages.append({"role": "user", "content": "\n\n".join(parts)})
    return messages


def _gen_params(params: dict[str, Any] | None) -> dict[str, Any]:
    """从运行时参数里取出生成相关字段，缺省回落到 config。"""
    p = params or {}
    temperature = p.get("temperature", settings.llm_temperature)
    return {
        "temperature": float(temperature),
        "top_p": float(p.get("top_p", 1.0)),
        "max_tokens": int(p.get("max_tokens", settings.llm_max_tokens)),
    }


async def answer(
    question: str, hits: list[ChunkHit], history: list | None = None,
    memories: list[dict] | None = None, anchor: str | None = None,
    params: dict[str, Any] | None = None,
    scope_hint: str | None = None,
) -> str:
    p = params or {}
    strictness = int(p.get("strictness", 3))
    if not hits and not memories and not anchor and p.get("refuse_when_empty", True):
        return EMPTY_ANSWER
    resp = await _get_client().chat.completions.create(
        model=settings.llm_model,
        messages=build_messages(question, hits, history, memories, anchor, strictness, scope_hint),
        stream=False,
        **_gen_params(p),
    )
    return (resp.choices[0].message.content or "").strip()


async def answer_stream(
    question: str, hits: list[ChunkHit], history: list | None = None,
    memories: list[dict] | None = None, anchor: str | None = None,
    params: dict[str, Any] | None = None,
    scope_hint: str | None = None,
) -> AsyncIterator[str]:
    p = params or {}
    strictness = int(p.get("strictness", 3))
    if not hits and not memories and not anchor and p.get("refuse_when_empty", True):
        yield EMPTY_ANSWER
        return
    stream = await _get_client().chat.completions.create(
        model=settings.llm_model,
        messages=build_messages(question, hits, history, memories, anchor, strictness, scope_hint),
        stream=True,
        **_gen_params(p),
    )
    async for chunk in stream:
        if not chunk.choices:
            continue
        delta = chunk.choices[0].delta.content
        if delta:
            yield delta


FACT_EXTRACT_PROMPT = """从下面的用户问题和助手回答中，抽取关于「提问者本人」且值得长期记住的信息。

只抽取用户自己透露的内容：身份、部门/团队、职责、偏好、项目名称、长期有效的个人约定。
明确不要抽取：
- 文档或资料里的事实（制度条款、金额标准、流程规定等），哪怕答案里出现了
- 助手给出的答案本身
- 本次提问的内容、临时查询、一次性问题

每条陈述必须以「用户」开头，例如「用户属于财务部」「用户偏好简洁回答」。
如果用户没有透露任何关于自身的信息，返回 []。

以 JSON 数组字符串返回，每个元素是一条简短中文陈述。
只输出 JSON，不要其他文字。

问题：{question}
回答：{answer}"""


async def extract_facts(question: str, answer: str) -> list[str]:
    """从一轮问答抽取长期事实。失败时返回空列表，不影响主链路。"""
    import json

    try:
        resp = await _get_client().chat.completions.create(
            model=settings.llm_model,
            messages=[{"role": "user", "content": FACT_EXTRACT_PROMPT.format(question=question, answer=answer)}],
            temperature=0,
            max_tokens=400,
            stream=False,
        )
        text = (resp.choices[0].message.content or "").strip()
        # 去掉可能的代码围栏
        if text.startswith("```"):
            text = text.strip("`")
            if text.startswith("json"):
                text = text[4:]
        facts = json.loads(text)
        if isinstance(facts, list):
            return [str(f).strip() for f in facts if f and str(f).strip()][:10]
        return []
    except Exception as exc:  # noqa: BLE001
        logger.warning("长期记忆抽取失败: %s", exc)
        return []
