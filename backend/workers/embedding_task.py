from __future__ import annotations

import base64
import re
from io import BytesIO

import dashscope
import asyncio
from docx import Document
from openpyxl import load_workbook
from PyPDF2 import PdfReader
from pptx import Presentation
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
import pypdfium2 as pdfium

from core.config import get_settings
from core.storage import get_minio_client
from workers.celery_app import celery_app

from agent_core.llm_provider import get_llm_provider

settings = get_settings()
sync_engine = create_engine(settings.DATABASE_SYNC_URL, pool_pre_ping=True,
                            connect_args={"connect_timeout": 5, "options": "-c statement_timeout=10000 -c lock_timeout=5000"})
SyncSessionLocal = sessionmaker(bind=sync_engine)
SUPPORTED_RESOURCE_TYPES = {"txt", "md", "py", "json", "csv", "pdf", "docx", "pptx", "xlsx"}


def generate_chunk_embeddings(chunks: list[str]) -> list[list[float]]:
    if not chunks:
        return []

    llm_provider = get_llm_provider("dashscope")
    batch_size = max(settings.EMBEDDING_BATCH_SIZE, 1)
    embeddings: list[list[float]] = []

    for start in range(0, len(chunks), batch_size):
        batch = chunks[start : start + batch_size]
        try:
            batch_embeddings = asyncio.run(llm_provider.embedding(batch))
        except Exception as exc:
            raise RuntimeError(
                f"chunk embedding generation failed for batch {start // batch_size + 1}: {exc}"
            ) from exc

        if len(batch_embeddings) != len(batch):
            raise RuntimeError(
                "chunk embedding generation returned an unexpected number of vectors: "
                f"expected {len(batch)}, got {len(batch_embeddings)}"
            )

        embeddings.extend(batch_embeddings)

    return embeddings


def split_text(content: str, chunk_size: int = 500, overlap: int = 100) -> list[str]:
    text = normalize_text(content)
    if not text:
        return []

    paragraphs = [part.strip() for part in re.split(r"\n\s*\n+", text) if part.strip()]
    if not paragraphs:
        paragraphs = [text]

    chunks: list[str] = []
    current = ""

    for paragraph in paragraphs:
        if len(paragraph) > chunk_size:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(split_large_block(paragraph, chunk_size, overlap))
            continue

        candidate = f"{current}\n\n{paragraph}".strip() if current else paragraph
        if len(candidate) <= chunk_size:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = paragraph

    if current:
        chunks.append(current)

    return chunks


def ensure_supported_resource_type(file_type: str) -> str:
    suffix = file_type.lower()
    if suffix not in SUPPORTED_RESOURCE_TYPES:
        supported = ", ".join(sorted(SUPPORTED_RESOURCE_TYPES))
        raise ValueError(f"Unsupported file type: {suffix}. Supported types: {supported}")
    return suffix


def ensure_readable_content(content: str, *, file_type: str) -> str:
    normalized = normalize_text(content)
    if normalized:
        return normalized

    suffix = file_type.lower()
    if suffix == "pdf":
        if settings.DASHSCOPE_API_KEY:
            raise ValueError("No readable text could be extracted from PDF after OCR. Please verify the document content.")
        raise ValueError(
            "No readable text could be extracted from PDF. The file may be image-only. "
            "Upload a text-based PDF or configure DASHSCOPE_API_KEY for OCR."
        )

    raise ValueError(f"No readable text could be extracted from {suffix.upper()}.")


def parse_resource_content(file_type: str, payload: bytes) -> str:
    suffix = ensure_supported_resource_type(file_type)
    if suffix in {"txt", "md", "py", "json", "csv"}:
        return payload.decode("utf-8", errors="ignore")

    if suffix == "pdf":
        return parse_pdf_content(payload)

    if suffix == "docx":
        return parse_docx_content(payload)

    if suffix == "pptx":
        return parse_pptx_content(payload)

    if suffix == "xlsx":
        return parse_xlsx_content(payload)

    return payload.decode("utf-8", errors="ignore")


def parse_xlsx_content(payload: bytes) -> str:
    workbook = load_workbook(BytesIO(payload), data_only=True)
    texts: list[str] = []

    try:
        for worksheet in workbook.worksheets:
            rows: list[str] = []
            for row in worksheet.iter_rows(values_only=True):
                values = [str(value).strip() for value in row if value not in (None, "")]
                if values:
                    rows.append(" | ".join(values))

            if rows:
                texts.append(f"[{worksheet.title}]\n" + "\n".join(rows))
    finally:
        workbook.close()

    return "\n\n".join(texts)


def parse_docx_content(payload: bytes) -> str:
    document = Document(BytesIO(payload))
    texts: list[str] = []

    texts.extend(paragraph.text.strip() for paragraph in document.paragraphs if paragraph.text.strip())

    for table in document.tables:
        for row in table.rows:
            values = [cell.text.strip() for cell in row.cells if cell.text.strip()]
            if values:
                texts.append(" | ".join(values))

    return "\n\n".join(texts)


def parse_pptx_content(payload: bytes) -> str:
    presentation = Presentation(BytesIO(payload))
    texts: list[str] = []

    for slide_index, slide in enumerate(presentation.slides, start=1):
        slide_texts: list[str] = []
        for shape in slide.shapes:
            slide_texts.extend(extract_shape_text(shape))

        if slide_texts:
            texts.append(f"[Slide {slide_index}]\n" + "\n".join(slide_texts))

    return "\n\n".join(texts)


def parse_pdf_content(payload: bytes) -> str:
    reader = PdfReader(BytesIO(payload))
    texts = [(page.extract_text() or "").strip() for page in reader.pages]
    extracted_text = "\n".join(text for text in texts if text)
    if is_meaningful_text(extracted_text):
        return extracted_text

    return ocr_pdf_content(payload)


def ocr_pdf_content(payload: bytes) -> str:
    if not settings.DASHSCOPE_API_KEY:
        return ""

    pdf = pdfium.PdfDocument(BytesIO(payload))
    texts: list[str] = []

    try:
        page_total = len(pdf)
        max_pages = settings.PDF_OCR_MAX_PAGES
        page_count = page_total if max_pages <= 0 else min(page_total, max_pages)

        for page_index in range(page_count):
            try:
                page = pdf[page_index]
                pil_image = page.render(scale=2).to_pil()
                buffer = BytesIO()
                pil_image.save(buffer, format="PNG")
                image_base64 = base64.b64encode(buffer.getvalue()).decode("utf-8")

                response = dashscope.MultiModalConversation.call(
                    model=settings.QWEN_VL_MODEL,
                    api_key=settings.DASHSCOPE_API_KEY,
                    timeout=settings.LLM_REQUEST_TIMEOUT_SECONDS,
                    messages=[
                        {
                            "role": "user",
                            "content": [
                                {"image": f"data:image/png;base64,{image_base64}"},
                                {"text": "请提取这页中的文字内容，直接返回纯文本，不要解释。"},
                            ],
                        }
                    ],
                )
            except Exception:
                print(f"[Embedding][OCR] page={page_index + 1} request unavailable")
                continue

            if response.status_code != 200:
                print(f"[Embedding][OCR] page={page_index + 1} request failed")
                continue

            try:
                content = response.output.choices[0].message.content
                page_text_parts: list[str] = []
                if isinstance(content, list):
                    for item in content:
                        if isinstance(item, dict) and item.get("text"):
                            page_text_parts.append(item["text"].strip())
                elif isinstance(content, str):
                    page_text_parts.append(content.strip())
            except Exception:
                print(f"[Embedding][OCR] page={page_index + 1} response parse failed")
                continue

            page_text = "\n".join(part for part in page_text_parts if part)
            if page_text:
                texts.append(page_text)
    finally:
        pdf.close()

    return "\n\n".join(texts)


def prepare_resource(resource):
    """Read, parse and embed without an open database session."""
    client = get_minio_client()
    response = client.get_object(settings.MINIO_BUCKET, resource.file_path)
    try:
        payload = response.read(32 * 1024 * 1024 + 1)
    finally:
        response.close()
        response.release_conn()
    if len(payload) > 32 * 1024 * 1024:
        raise ValueError("Resource exceeds the 32 MiB processing limit")
    content = ensure_readable_content(parse_resource_content(resource.file_type, payload), file_type=resource.file_type)
    chunks = split_text(content)
    if not chunks:
        raise ValueError("No readable course content remained after chunking")
    embeddings = generate_chunk_embeddings(chunks)
    return chunks, embeddings


@celery_app.task(name="workers.embedding_task.process_resource", ignore_result=True,
                 acks_late=True, reject_on_worker_lost=True, soft_time_limit=540, time_limit=600)
def process_resource(resource_id: int):
    from workers.job_task import enqueue_legacy
    return enqueue_legacy(SyncSessionLocal, kind="resource_embedding", target_id=resource_id)


def normalize_text(content: str) -> str:
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    normalized = re.sub(r"[ \t]+\n", "\n", normalized)
    normalized = re.sub(r"\n{3,}", "\n\n", normalized)
    return normalized.strip()


def split_large_block(text: str, chunk_size: int, overlap: int) -> list[str]:
    chunks: list[str] = []
    step = max(chunk_size - overlap, 1)
    start = 0

    while start < len(text):
        end = min(start + chunk_size, len(text))
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= len(text):
            break
        start += step

    return chunks


def is_meaningful_text(text: str) -> bool:
    normalized = normalize_text(text)
    if len(normalized) < settings.PDF_TEXT_MIN_LENGTH:
        return False

    meaningful_chars = sum(char.isalnum() or "\u4e00" <= char <= "\u9fff" for char in normalized)
    ratio = meaningful_chars / max(len(normalized), 1)
    return ratio >= settings.PDF_TEXT_MIN_MEANINGFUL_RATIO


def extract_shape_text(shape) -> list[str]:
    texts: list[str] = []

    if hasattr(shape, "text") and shape.text:
        text = shape.text.strip()
        if text:
            texts.append(text)

    if hasattr(shape, "shapes"):
        for child in shape.shapes:
            texts.extend(extract_shape_text(child))

    return texts
