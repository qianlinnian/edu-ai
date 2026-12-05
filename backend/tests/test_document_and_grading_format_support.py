from __future__ import annotations

import io
from types import SimpleNamespace

import pytest
from docx import Document
from fastapi import HTTPException
from openpyxl import Workbook
from pptx import Presentation
from PyPDF2 import PdfWriter
from PyPDF2.generic import DictionaryObject, NameObject, DecodedStreamObject
from starlette.datastructures import UploadFile

from api.routes import assignments
from models.assignment import Submission, SubmissionStatus
from models.user import UserRole
from workers.embedding_task import parse_resource_content
from workers.grading_task import _build_grading_content
from workers.embedding_task import settings as parsing_settings


SAMPLE_MARKERS = {
    "pdf": ("EduAI PDF parsing", "Independent fixture content"),
    "docx": ("EduAI DOCX parsing", "Table concept", "Recursion base case"),
    "xlsx": ("[Knowledge]", "Recursion", "85", "[Feedback]", "Check the base case"),
    "pptx": ("EduAI PPTX Parsing", "Format coverage evidence for grading input."),
}


@pytest.fixture(autouse=True)
def deterministic_pdf_settings(monkeypatch):
    monkeypatch.setattr(parsing_settings, "PDF_TEXT_MIN_LENGTH", 20)
    monkeypatch.setattr(parsing_settings, "PDF_TEXT_MIN_MEANINGFUL_RATIO", 0.5)
    monkeypatch.setattr(parsing_settings, "DASHSCOPE_API_KEY", "")


def _sample_payload(file_type: str) -> bytes:
    """Build real, small documents without depending on local teaching materials."""
    stream = io.BytesIO()
    if file_type == "pdf":
        writer = PdfWriter()
        writer.add_blank_page(width=612, height=792)
        page = writer.pages[0]
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
        })
        content = DecodedStreamObject()
        content.set_data(b"BT /F1 12 Tf 72 720 Td (EduAI PDF parsing) Tj 0 -20 Td (Independent fixture content) Tj ET")
        page[NameObject("/Contents")] = content
        writer.write(stream)
    elif file_type == "docx":
        document = Document()
        document.add_paragraph("EduAI DOCX parsing")
        table = document.add_table(rows=1, cols=2)
        table.cell(0, 0).text = "Table concept"
        table.cell(0, 1).text = "Recursion base case"
        document.save(stream)
    elif file_type == "xlsx":
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Knowledge"
        sheet.append(["Concept", "Score"])
        sheet.append(["Recursion", 85])
        sheet.append([None, None])
        workbook.create_sheet("Feedback").append(["Check the base case"])
        workbook.save(stream)
        workbook.close()
    elif file_type == "pptx":
        deck = Presentation()
        slide = deck.slides.add_slide(deck.slide_layouts[1])
        slide.shapes.title.text = "EduAI PPTX Parsing"
        slide.placeholders[1].text = "Format coverage evidence for grading input."
        deck.save(stream)
    else:
        raise AssertionError(f"Unsupported test file type: {file_type}")
    return stream.getvalue()


class _FakeMinioResponse:
    def __init__(self, payload: bytes):
        self._stream = io.BytesIO(payload)

    def read(self, size=-1):
        return self._stream.read(size)

    def close(self):
        self._stream.close()

    def release_conn(self):
        return None


class _FakeMinioClient:
    def __init__(self, payload: bytes):
        self._payload = payload

    def get_object(self, bucket, object_name):
        return _FakeMinioResponse(self._payload)


@pytest.mark.parametrize("file_type", ["pdf", "docx", "pptx", "xlsx"])
def test_parse_resource_content_extracts_text_from_rbs_formats(file_type: str):
    payload = _sample_payload(file_type)

    text = parse_resource_content(file_type, payload).strip()

    for marker in SAMPLE_MARKERS[file_type]:
        assert marker in text


@pytest.mark.parametrize("file_type", ["pdf", "docx", "pptx", "xlsx"])
def test_build_grading_content_uses_supported_attachment_formats(monkeypatch, file_type: str):
    payload = _sample_payload(file_type)
    expected = parse_resource_content(file_type, payload).strip()
    submission = Submission(content=None, file_path=f"submissions/demo/sample.{file_type}")

    monkeypatch.setattr(
        "workers.embedding_task.get_minio_client",
        lambda: _FakeMinioClient(payload),
    )

    merged, warnings = _build_grading_content(submission)

    assert warnings == ""
    assert "[附件解析内容]" in merged
    assert expected[: min(len(expected), 200)] in merged


@pytest.mark.asyncio
async def test_get_grading_result_returns_worker_failure_prompt(monkeypatch):
    submission = Submission(status=SubmissionStatus.FAILED)

    async def fake_get_submission_context(db, submission_id):
        return submission, SimpleNamespace(), SimpleNamespace()

    monkeypatch.setattr(assignments, "_get_submission_context", fake_get_submission_context)
    monkeypatch.setattr(assignments, "ensure_submission_access", lambda submission, course, user: None)

    with pytest.raises(HTTPException) as exc:
        await assignments.get_grading_result(
            submission_id=1,
            db=SimpleNamespace(),
            user=SimpleNamespace(),
        )

    assert exc.value.status_code == 409
    assert exc.value.detail == "Grading failed"


@pytest.mark.asyncio
async def test_submit_assignment_returns_clear_upload_failure_prompt(monkeypatch):
    async def fake_get_assignment_course(db, assignment_id):
        return SimpleNamespace(id=assignment_id, course_id=3), SimpleNamespace(id=3, teacher_id=7)

    async def fake_ensure_course_access(db, *, course, user):
        return None

    async def fake_capability(db, *, course_id: int):
        return SimpleNamespace(has_grading=True)

    def fake_upload_bytes(*, object_name, data, content_type):
        raise RuntimeError("minio unavailable")

    monkeypatch.setattr(assignments, "_get_course_for_assignment", fake_get_assignment_course)
    monkeypatch.setattr(assignments, "ensure_course_access", fake_ensure_course_access)
    monkeypatch.setattr(assignments, "get_published_course_agent_capability", fake_capability)
    monkeypatch.setattr(assignments, "upload_bytes", fake_upload_bytes)

    file = UploadFile(filename="answer.pdf", file=io.BytesIO(b"fake payload"))

    with pytest.raises(HTTPException) as exc:
        await assignments.submit_assignment(
            assignment_id=5,
            content=None,
            file=file,
            db=SimpleNamespace(),
            user=SimpleNamespace(id=42, role=UserRole.STUDENT),
        )

    assert exc.value.status_code == 503
    assert exc.value.detail == "Submission storage is unavailable"


@pytest.mark.asyncio
async def test_submit_assignment_rejects_unsupported_file_type(monkeypatch):
    async def fake_get_assignment_course(db, assignment_id):
        return SimpleNamespace(id=assignment_id, course_id=3), SimpleNamespace(id=3, teacher_id=7)

    async def fake_ensure_course_access(db, *, course, user):
        return None

    async def fake_capability(db, *, course_id: int):
        return SimpleNamespace(has_grading=True)

    monkeypatch.setattr(assignments, "_get_course_for_assignment", fake_get_assignment_course)
    monkeypatch.setattr(assignments, "ensure_course_access", fake_ensure_course_access)
    monkeypatch.setattr(assignments, "get_published_course_agent_capability", fake_capability)

    file = UploadFile(filename="answer.zip", file=io.BytesIO(b"fake payload"))

    with pytest.raises(HTTPException) as exc:
        await assignments.submit_assignment(
            assignment_id=5,
            content=None,
            file=file,
            db=SimpleNamespace(),
            user=SimpleNamespace(id=42, role=UserRole.STUDENT),
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "不支持该文件类型：.zip"
