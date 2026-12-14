from __future__ import annotations

import hashlib
import io
import pathlib
import struct

import fitz
import pytest
from PIL import Image, ImageDraw

from app.core.exceptions import PDFValidationError
from app.services.cpu_extractor import extract_digital_page, render_page_to_png
from app.services.preprocessor import preprocess_image_if_needed
from tests.conftest import make_text_png_bytes


def test_extract_digital_page_reading_order_and_bounds(tmp_path: pathlib.Path) -> None:
    pdf_path = tmp_path / "ordered.pdf"
    doc = fitz.open()
    try:
        page = doc.new_page(width=612, height=792)
        # Insert lower line first to verify reading-order sort puts top line first
        page.insert_text((72, 300), "SECOND LINE AT BOTTOM", fontsize=12)
        page.insert_text((72, 100), "FIRST LINE AT TOP", fontsize=12)
        doc.save(str(pdf_path))
    finally:
        doc.close()

    doc = fitz.open(pdf_path)
    try:
        text, segments, duration_ms = extract_digital_page(doc, 1)
        assert text.index("FIRST LINE AT TOP") < text.index("SECOND LINE AT BOTTOM")
        assert len(segments) == 2
        assert all(seg["source"] == "embedded" and len(seg["bbox"]) == 4 for seg in segments)
        assert duration_ms >= 0

        with pytest.raises(PDFValidationError, match="out of range"):
            extract_digital_page(doc, 2)
    finally:
        doc.close()


def test_render_page_to_png_dpi_clamp_and_sha256(tmp_path: pathlib.Path) -> None:
    pdf_path = tmp_path / "large.pdf"
    doc = fitz.open()
    try:
        doc.new_page(width=2000, height=2000)
        doc.save(str(pdf_path))
    finally:
        doc.close()

    doc = fitz.open(pdf_path)
    try:
        max_pixels = 500_000
        png_bytes, sha = render_page_to_png(doc, 1, dpi=300, max_render_pixels=max_pixels)
        assert png_bytes[:8] == b"\x89PNG\r\n\x1a\n"
        w, h = struct.unpack(">II", png_bytes[16:24])
        assert w * h <= max_pixels
        assert sha == hashlib.sha256(png_bytes).hexdigest()

        with pytest.raises(PDFValidationError):
            render_page_to_png(doc, 1, dpi=0, max_render_pixels=max_pixels)
    finally:
        doc.close()


def test_preprocessor_conditional_behavior() -> None:
    crisp_png = make_text_png_bytes(
        ["CRISP LINE ONE", "CRISP LINE TWO", "CRISP LINE THREE"],
        bg_color=(255, 255, 255),
        fg_color=(0, 0, 0),
        rotate_deg=0.0,
    )
    out_bytes, diag = preprocess_image_if_needed(crisp_png, enabled=False)
    assert out_bytes == crisp_png
    assert diag["preprocessed"] is False

    # Low-contrast grey-on-grey image triggers contrast normalization
    low_contrast_png = make_text_png_bytes(
        ["LOW CONTRAST TEXT LINE", "ANOTHER FADED LINE"],
        bg_color=(140, 140, 140),
        fg_color=(115, 115, 115),
        rotate_deg=0.0,
    )
    proc_low, diag_low = preprocess_image_if_needed(low_contrast_png, enabled=True)
    assert diag_low["contrast_std"] < 35.0
    assert diag_low["preprocessed"] is True
    assert proc_low[:8] == b"\x89PNG\r\n\x1a\n"

    # Crisp high-contrast unskewed horizontal stripes (contrast_std >= 35, skew=0) stay untouched
    high_contrast_img = Image.new("RGB", (400, 400), (255, 255, 255))
    draw = ImageDraw.Draw(high_contrast_img)
    for y in range(40, 360, 40):
        draw.rectangle([40, y, 360, y + 18], fill=(0, 0, 0))
    buf = io.BytesIO()
    high_contrast_img.save(buf, format="PNG")
    high_contrast_crisp_png = buf.getvalue()

    out_crisp, diag_crisp = preprocess_image_if_needed(high_contrast_crisp_png, enabled=True)
    assert diag_crisp["contrast_std"] >= 35.0
    assert diag_crisp["preprocessed"] is False
    assert out_crisp == high_contrast_crisp_png


def test_preprocessor_coarse_orientation_90_180_270() -> None:
    import cv2
    import numpy as np

    upright_png = make_text_png_bytes(
        [
            "INVOICE HEADER SUMMARY",
            "Customer: Meridian Health Systems Ltd",
            "Amount Due: 4850.00 USD",
            "Term: Net 30",
            "Code: A1",
        ],
        bg_color=(255, 255, 255),
        fg_color=(0, 0, 0),
        rotate_deg=0.0,
    )
    arr = np.frombuffer(upright_png, dtype=np.uint8)
    upright = cv2.imdecode(arr, cv2.IMREAD_COLOR)

    for rot_code, expected_correction in (
        (cv2.ROTATE_90_CLOCKWISE, 270),
        (cv2.ROTATE_90_COUNTERCLOCKWISE, 90),
        (cv2.ROTATE_180, 180),
    ):
        rotated = cv2.rotate(upright, rot_code)
        ok, enc = cv2.imencode(".png", rotated)
        assert ok
        proc_bytes, diag = preprocess_image_if_needed(enc.tobytes(), enabled=True)
        assert diag["preprocessed"] is True
        assert diag["coarse_rotation_deg"] == expected_correction
        proc_arr = cv2.imdecode(np.frombuffer(proc_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
        # Sideways rotations restore portrait dimensions
        if expected_correction in (90, 270):
            assert proc_arr.shape[:2] == upright.shape[:2]
