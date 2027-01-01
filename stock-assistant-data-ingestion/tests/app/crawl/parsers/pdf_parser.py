from io import BytesIO
from unittest.mock import MagicMock

import fitz
import pytest

from app.crawl.parsers import pdf_parser


def _make_pdf(*page_texts: str) -> bytes:
    """A PDF with one page per text; no texts gives a single blank page."""
    doc = fitz.open()
    for text in page_texts or ("",):
        page = doc.new_page()
        if text:
            page.insert_text((72, 72), text)
    content = doc.tobytes()
    doc.close()
    return content


def _make_encrypted_pdf() -> bytes:
    doc = fitz.open()
    doc.new_page().insert_text((72, 72), "Secret announcement")
    content = doc.tobytes(encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="pass")
    doc.close()
    return content


async def parse_pdf_success():
    """The text of every page is joined, and surrounding whitespace is stripped."""
    content = _make_pdf("  Announcement of results", "Dividend declared")

    text = await pdf_parser.parse_pdf(content)

    assert text == "Announcement of results\nDividend declared"


async def parse_pdf_encrypted():
    with pytest.raises(pdf_parser.PdfEncryptedException):
        await pdf_parser.parse_pdf(_make_encrypted_pdf())


async def parse_pdf_fallback(monkeypatch):
    """A PDF the primary parser finds no text in is read by the fallback parser."""
    content = _make_pdf()
    fallback = MagicMock(return_value="  Announcement of results\n")
    monkeypatch.setattr(pdf_parser, "pdfminer_extract_text", fallback)

    text = await pdf_parser.parse_pdf(content)

    assert text == "Announcement of results"
    fallback.assert_called_once()
    (stream,), _ = fallback.call_args
    assert isinstance(stream, BytesIO)
    assert stream.getvalue() == content


async def parse_pdf_fallback_failed(monkeypatch):
    error = Exception("unreadable layout")
    monkeypatch.setattr(
        pdf_parser, "pdfminer_extract_text", MagicMock(side_effect=error)
    )

    with pytest.raises(pdf_parser.PdfParseException) as excinfo:
        await pdf_parser.parse_pdf(_make_pdf())

    assert excinfo.value.__cause__ is error


async def parse_pdf_no_text():
    """A PDF neither parser finds any text in is a parse error."""
    with pytest.raises(pdf_parser.PdfParseException):
        await pdf_parser.parse_pdf(_make_pdf())
