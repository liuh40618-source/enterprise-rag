"""按语义边界分块，保留重叠，避免切断关键上下文。"""

from __future__ import annotations

from collections.abc import Iterator

from ..config import settings
from ..parsers import ParsedSection

_SENTENCE_END = "。！？!?；;\n"


def _spans(text: str, chunk_size: int, overlap: int) -> Iterator[tuple[int, int]]:
    """在解析原文上滑窗，返回左闭右开的字符区间。"""
    if chunk_size <= 0:
        raise ValueError("chunk_size 必须大于 0")
    overlap = max(0, min(overlap, chunk_size // 2))
    start = covered = 0
    while covered < len(text):
        end = min(start + chunk_size, len(text))
        if end < len(text):
            # 边界至少越过上次窗口，避免大重叠时反复切在同一个标点。
            lower = max(covered, start + chunk_size // 2)
            boundary = text.rfind("\n\n", lower, end)
            if boundary < 0:
                boundary = max(text.rfind(ch, lower, end) for ch in _SENTENCE_END)
            if boundary >= 0:
                end = boundary + 1
        if text[covered:end].strip():
            left, right = start, end
            while text[left].isspace():
                left += 1
            while text[right - 1].isspace():
                right -= 1
            yield left, right
        covered = end
        start = end - overlap


def split_section(text: str, chunk_size: int, overlap: int) -> list[str]:
    return [text[a:b] for a, b in _spans(text, chunk_size, overlap)]


def build_chunks(sections: list[ParsedSection]) -> list[dict]:
    """返回 [{'content': str, 'metadata': dict}, ...]，ordinal 由调用方按序赋值。"""
    result: list[dict] = []
    for number, section in enumerate(sections, 1):
        hierarchical = settings.hierarchical_chunks
        size = settings.child_chunk_size if hierarchical else settings.chunk_size
        parents = (_spans(section.text, settings.parent_chunk_size, 0) if hierarchical
                   else [(0, len(section.text))])
        for left, right in parents:
            parent = section.text[left:right]
            spans = list(_spans(parent, size, settings.chunk_overlap))
            for a, b in spans:
                piece = parent[a:b]
                meta = dict(section.metadata)
                meta.update(section=number, char_start=left + a, char_end=left + b, char_count=len(piece))
                if hierarchical:
                    meta.update(_parent=f"{number}:{left}", _parent_end=right, _parent_count=len(spans))
                result.append({"content": piece, "metadata": meta})
    return result
