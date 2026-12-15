"""文档解析：把上传的二进制文件转成带页码信息的文本片段。"""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass, field
from functools import lru_cache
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
        if suffix == ".xlsx":
            return _parse_xlsx(data)
        if suffix == ".pptx":
            return _parse_pptx(data)
        if suffix in (".jpg", ".jpeg", ".png"):
            text = _recognize(data)
            if not text:
                raise ValueError("图片未识别出文字")
            return [ParsedSection(text, {"ocr": True})]
        if suffix in (".docx", ".doc"):
            return _parse_docx(data)
        if suffix in (".html", ".htm"):
            return _parse_html(data)
        return _parse_plain(data)
    except Exception as exc:
        logger.exception("解析文档失败: %s", filename)
        raise RuntimeError(f"文档解析失败：{exc}") from exc


def _parse_plain(data: bytes) -> list[ParsedSection]:
    for enc in ("utf-8", "utf-8-sig", "gb18030", "latin-1"):
        try:
            return [ParsedSection(text=data.decode(enc))]
        except UnicodeDecodeError:
            continue
    raise RuntimeError("无法识别文本编码")


@lru_cache(maxsize=1)
def _ocr_engine():
    from rapidocr_onnxruntime import RapidOCR
    return RapidOCR()


def _recognize(data: bytes) -> str:
    from PIL import Image

    with Image.open(io.BytesIO(data)) as image:
        if image.width * image.height > 32_000_000:
            raise ValueError("图片尺寸超过 OCR 上限")
    lines, _ = _ocr_engine()(data)
    return "\n".join(item[1] for item in lines or [])


def _parse_pdf(data: bytes) -> list[ParsedSection]:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    sections: list[ParsedSection] = []
    pdf = None
    try:
        for idx, page in enumerate(reader.pages, start=1):
            text = (page.extract_text() or "").strip()
            meta = {"page": idx}
            if not text:
                import pypdfium2
                if pdf is None:
                    pdf = pypdfium2.PdfDocument(data)
                rendered = pdf[idx - 1]
                try:
                    scale = min(2.5, 2600 / max(rendered.get_size()))
                    image = rendered.render(scale=scale).to_pil()
                    buffer = io.BytesIO()
                    image.save(buffer, format="PNG")
                    text = _recognize(buffer.getvalue())
                    meta["ocr"] = True
                finally:
                    rendered.close()
            if text:
                sections.append(ParsedSection(text=text, metadata=meta))
    finally:
        if pdf is not None:
            pdf.close()
    if not sections:
        raise RuntimeError("PDF 文字层和 OCR 均未提取到文本")
    return sections


def _parse_xlsx(data: bytes) -> list[ParsedSection]:
    from openpyxl import load_workbook

    book = load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
    sections = []
    try:
        for sheet in book.worksheets:
            if sheet.sheet_state != "visible":
                continue
            header = []
            for number, row in enumerate(sheet.iter_rows(values_only=True), 1):
                cells = [str(v).strip() if v is not None else "" for v in row]
                if not any(cells):
                    continue
                if not header:
                    header = cells
                    text = " | ".join(cells)
                else:
                    pairs = []
                    for i, value in enumerate(cells):
                        label = header[i] if i < len(header) and header[i] else f"列{i + 1}"
                        if value:
                            pairs.append(f"{label}：{value}")
                    text = " | ".join(pairs)
                sections.append(ParsedSection(f"{sheet.title}\n{text}", {"sheet": sheet.title, "row": number}))
    finally:
        book.close()
    if not sections:
        raise ValueError("工作簿未找到可见数据")
    return sections


def _parse_pptx(data: bytes) -> list[ParsedSection]:
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    def lines(shapes):
        for shape in shapes:
            if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
                yield from lines(shape.shapes)
            elif shape.has_text_frame:
                yield shape.text.strip()
            elif shape.has_table:
                for row in shape.table.rows:
                    yield " | ".join(cell.text.strip() for cell in row.cells)

    sections = []
    for idx, slide in enumerate(Presentation(io.BytesIO(data)).slides, 1):
        text = "\n".join(filter(None, lines(slide.shapes)))
        if text:
            sections.append(ParsedSection(text, {"page": idx}))
    if not sections:
        raise ValueError("幻灯片未找到可提取的文字或表格")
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
