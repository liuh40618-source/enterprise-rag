"""文档解析：把上传的二进制文件转成带页码信息的文本片段。"""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass
class ParsedSection:
    text: str
    metadata: dict = field(default_factory=dict)


def parse_document(filename: str, content_type: str | None, data: bytes) -> list[ParsedSection]:
    suffix = Path(filename).suffix.lower()
    try:
        if suffix == ".pdf":
            return _parse_pdf(data)
        if suffix in (".docx", ".doc"):
            return _parse_docx(data)
        if suffix in (".html", ".htm"):
            return _parse_html(data)
        return _parse_plain(data)
    except Exception as exc:  # noqa: BLE001 - 解析失败要落到文档状态里
        logger.exception("解析文档失败: %s", filename)
        raise RuntimeError(f"文档解析失败：{exc}") from exc


def _parse_plain(data: bytes) -> list[ParsedSection]:
    for enc in ("utf-8", "utf-8-sig", "gb18030", "latin-1"):
        try:
            return [ParsedSection(text=data.decode(enc))]
        except UnicodeDecodeError:
            continue
    raise RuntimeError("无法识别文本编码")


def _parse_pdf(data: bytes) -> list[ParsedSection]:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    sections: list[ParsedSection] = []
    for idx, page in enumerate(reader.pages, start=1):
        text = (page.extract_text() or "").strip()
        if text:
            sections.append(ParsedSection(text=text, metadata={"page": idx}))
    if not sections:
        raise RuntimeError("PDF 没有可提取的文本（可能是扫描件，需先 OCR）")
    return sections


def _parse_docx(data: bytes) -> list[ParsedSection]:
    from docx import Document

    doc = Document(io.BytesIO(data))
    parts: list[str] = []
    for para in doc.paragraphs:
        text = para.text.strip()
        if text:
            parts.append(text)
    for table in doc.tables:
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
            if cells:
                parts.append(" | ".join(cells))
    if not parts:
        raise RuntimeError("DOCX 中没有可提取的文本")
    return [ParsedSection(text="\n".join(parts))]


def _parse_html(data: bytes) -> list[ParsedSection]:
    from bs4 import BeautifulSoup

    raw = _parse_plain(data)[0].text
    soup = BeautifulSoup(raw, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    text = soup.get_text(separator="\n", strip=True)
    if not text:
        raise RuntimeError("HTML 中没有可提取的文本")
    return [ParsedSection(text=text)]
