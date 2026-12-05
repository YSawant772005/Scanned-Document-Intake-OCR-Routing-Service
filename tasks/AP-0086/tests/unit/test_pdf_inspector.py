from __future__ import annotations

import pathlib

import fitz
import pytest
import reportlab

from app.core.config import Settings
from app.core.exceptions import PDFValidationError
from app.services.pdf_inspector import ClassificationConfig, classify_page_signals, inspect_pdf
from tests.conftest import (
    build_blank_pdf,
    build_digital_pdf,
    build_scanned_pdf,
    make_text_png_bytes,
)


def test_classify_page_signals_all_categories() -> None:
    cfg = ClassificationConfig()
    assert classify_page_signals(0, 0, 0.0, 0.0, 0.0, 0.0, cfg) == "BLANK"
    assert classify_page_signals(5, 1, 0.8, 0.0, 0.01, 0.01, cfg) == "BLANK"
    assert classify_page_signals(120, 20, 0.85, 0.0, 0.25, 0.10, cfg) == "DIGITAL"
    assert classify_page_signals(0, 0, 0.0, 0.0, 0.0, 0.80, cfg) == "SCANNED"
    # Mixed: valid text + large image coverage
    assert classify_page_signals(120, 20, 0.85, 0.0, 0.20, 0.50, cfg) == "UNCERTAIN"
    # Low alphanumeric ratio
    assert classify_page_signals(100, 15, 0.20, 0.0, 0.20, 0.0, cfg) == "UNCERTAIN"
    # Broken-font mojibake replacement ratio
    assert classify_page_signals(50, 8, 0.70, 0.25, 0.10, 0.0, cfg) == "UNCERTAIN"
    # Sparse middle ground (between blank and digital without big image)
    assert classify_page_signals(25, 4, 0.80, 0.0, 0.05, 0.10, cfg) == "UNCERTAIN"


def test_inspect_pdf_blank_digital_scanned_mixed_and_mojibake(
    tmp_path: pathlib.Path, unit_settings: Settings
) -> None:
    blank_pdf = build_blank_pdf(tmp_path / "blank.pdf", num_pages=1)
    assert inspect_pdf(blank_pdf, unit_settings).pages[0].classification == "BLANK"

    digital_pdf = build_digital_pdf(
        tmp_path / "digital.pdf",
        ["Invoice 2026-001 Total Amount Due 1500.00 USD Net 30 Days Payment Terms"],
    )
    dig_res = inspect_pdf(digital_pdf, unit_settings)
    assert dig_res.total_pages == 1
    assert dig_res.pages[0].classification == "DIGITAL"
    assert dig_res.pages[0].printable_char_count >= 40

    scanned_pdf = build_scanned_pdf(tmp_path / "scanned.pdf", [make_text_png_bytes()])
    scan_res = inspect_pdf(scanned_pdf, unit_settings)
    assert scan_res.pages[0].classification == "SCANNED"
    assert scan_res.pages[0].image_coverage >= 0.9

    # Mixed/uncertain page: digital text + raster image covering > 35% of page
    mixed_path = tmp_path / "mixed.pdf"
    doc = fitz.open()
    try:
        page = doc.new_page(width=612, height=792)
        page.insert_text(
            (72, 72),
            "Policy Header Summary Clause Number 123456 Effective Immediately Across Regions",
            fontsize=12,
        )
        page.insert_image(fitz.Rect(50, 200, 560, 700), stream=make_text_png_bytes())
        doc.save(str(mixed_path))
    finally:
        doc.close()
    assert inspect_pdf(mixed_path, unit_settings).pages[0].classification == "UNCERTAIN"

    # Broken-font mojibake page with Vera.ttf (\ufffd maps to Cc \x00 glyph)
    vera_font = pathlib.Path(reportlab.__file__).parent / "fonts" / "Vera.ttf"
    mojibake_path = tmp_path / "mojibake.pdf"
    doc = fitz.open()
    try:
        page = doc.new_page(width=612, height=792)
        page.insert_font(fontname="vera", fontfile=str(vera_font))
        page.insert_text(
            (72, 72),
            ("\ufffd" * 16) + " CORRUPT STREAM " + ("\ufffd" * 8),
            fontname="vera",
            fontsize=12,
        )
        doc.save(str(mojibake_path))
    finally:
        doc.close()
    moji_res = inspect_pdf(mojibake_path, unit_settings)
    assert moji_res.pages[0].classification == "UNCERTAIN"
    assert moji_res.pages[0].replacement_ratio > 0.05


def test_inspect_pdf_validation_errors(tmp_path: pathlib.Path, unit_settings: Settings) -> None:
    with pytest.raises(PDFValidationError, match="not found"):
        inspect_pdf(tmp_path / "missing.pdf", unit_settings)

    corrupt_path = tmp_path / "corrupt.pdf"
    corrupt_path.write_bytes(b"%PDF-1.7\ngarbage-xref-corrupted-stream")
    with pytest.raises(PDFValidationError):
        inspect_pdf(corrupt_path, unit_settings)

    # Encrypted PDF
    enc_path = tmp_path / "encrypted.pdf"
    plain_path = build_digital_pdf(
        tmp_path / "plain.pdf",
        ["Secret document text with enough characters to be valid digital page"],
    )
    doc = fitz.open(plain_path)
    try:
        doc.save(
            str(enc_path),
            encryption=fitz.PDF_ENCRYPT_AES_256,
            user_pw="user123",
            owner_pw="owner123",
        )
    finally:
        doc.close()
    with pytest.raises(PDFValidationError, match="Encrypted"):
        inspect_pdf(enc_path, unit_settings)

    # Exceeds MAX_PDF_PAGES
    small_limit = unit_settings.model_copy(update={"MAX_PDF_PAGES": 2})
    three_pages = build_blank_pdf(tmp_path / "three.pdf", num_pages=3)
    with pytest.raises(PDFValidationError, match="exceeds maximum"):
        inspect_pdf(three_pages, small_limit)

    # Dimension bomb exceeding MAX_PDF_PAGE_WIDTH_PT
    bomb_path = tmp_path / "bomb.pdf"
    doc = fitz.open()
    try:
        doc.new_page(width=20_000, height=792)
        doc.save(str(bomb_path))
    finally:
        doc.close()
    with pytest.raises(PDFValidationError, match="exceed limits"):
        inspect_pdf(bomb_path, unit_settings)
