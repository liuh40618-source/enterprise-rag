"""按语义边界分块，保留重叠，避免切断关键上下文。"""

from __future__ import annotations

import re

from ..config import settings
from ..parsers import ParsedSection

_SENTENCE_END = "。！？!?；;\n"


def split_section(text: str, chunk_size: int, overlap: int) -> list[str]:
    """把一段文本切成带重叠的块。中文按字符计，约 1 字符 ≈ 1~2 token。"""
    text = re.sub(r"[ \t]+", " ", text).strip()
    if not text:
        return []
    if chunk_size <= 0:
        raise ValueError("chunk_size 必须大于 0")
    overlap = max(0, min(overlap, chunk_size // 2))

    atoms: list[str] = []
    for paragraph in re.split(r"\n{2,}", text):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        if len(paragraph) <= chunk_size:
            atoms.append(paragraph)
            continue
        # 段落过长：按句子切开
        buf: list[str] = []
        length = 0
        for ch in paragraph:
            buf.append(ch)
            length += 1
            if ch in _SENTENCE_END and length >= chunk_size // 3:
                atoms.append("".join(buf).strip())
                buf = []
                length = 0
        if buf:
            atoms.append("".join(buf).strip())

    chunks: list[str] = []
    current = ""
    for atom in atoms:
        if len(atom) > chunk_size:
            # 极端长句：硬切，仍保留重叠
            if current:
                chunks.append(current)
                current = ""
            step = chunk_size - overlap
            for i in range(0, len(atom), step):
                piece = atom[i : i + chunk_size]
                if len(piece) >= chunk_size // 4:
                    chunks.append(piece)
            continue

        candidate = f"{current}\n{atom}" if current else atom
        if len(candidate) <= chunk_size:
            current = candidate
        else:
            if current:
                chunks.append(current)
            # 用上一块的尾部做重叠上下文
            tail = current[-overlap:] if overlap > 0 else ""
            current = f"{tail}\n{atom}".strip() if tail else atom
    if current:
        chunks.append(current)
    return chunks


def build_chunks(sections: list[ParsedSection]) -> list[dict]:
    """返回 [{'content': str, 'metadata': dict}, ...]，ordinal 由调用方按序赋值。"""
    result: list[dict] = []
    for section in sections:
        for piece in split_section(section.text, settings.chunk_size, settings.chunk_overlap):
            meta = dict(section.metadata)
            meta["char_count"] = len(piece)
            result.append({"content": piece, "metadata": meta})
    return result
