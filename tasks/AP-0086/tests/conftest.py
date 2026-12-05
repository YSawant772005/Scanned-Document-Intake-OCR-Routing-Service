from __future__ import annotations

import io
import pathlib
from collections.abc import Iterator

import fitz
import pytest
from PIL import Image, ImageDraw

from app.core.config import Settings, clear_settings_cache
from app.services.ocr_engine import reset_ocr_provider


@pytest.fixture(autouse=True)
def _reset_caches() -> Iterator[None]:
    clear_settings_cache()
    reset_ocr_provider()
    yield
    clear_settings_cache()
    reset_ocr_provider()


@pytest.fixture
def unit_settings(tmp_path: pathlib.Path) -> Settings:
    upload_dir = tmp_path / "uploads"
    storage_dir = tmp_path / "storage"
    upload_dir.mkdir(parents=True, exist_ok=True)
    storage_dir.mkdir(parents=True, exist_ok=True)
    return Settings(
        APP_ENV="test",
        STORAGE_BACKEND="local",
        LOCAL_STORAGE_DIR=str(storage_dir),
        UPLOAD_TEMP_DIR=str(upload_dir),
        OCR_PROVIDER="mock",
        OCR_USE_GPU=False,
        PREPROCESS_ENABLED=False,
    )


def make_text_png_bytes(
    lines: list[str] | None = None,
    *,
    width: int = 800,
    height: int = 1000,
    bg_color: tuple[int, int, int] = (255, 255, 255),
    fg_color: tuple[int, int, int] = (0, 0, 0),
    rotate_deg: float = 0.0,
) -> bytes:
    img = Image.new("RGB", (width, height), bg_color)
    draw = ImageDraw.Draw(img)
    y = 80
    for line in lines or ["AP-0086 SCANNED DOCUMENT LINE ONE", "INVOICE TOTAL 1250.00 USD"]:
        draw.text((60, y), line, fill=fg_color)
        y += 50
    if rotate_deg:
        img = img.rotate(rotate_deg, resample=Image.Resampling.BICUBIC, fillcolor=bg_color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def build_digital_pdf(path: pathlib.Path, pages_text: list[str]) -> pathlib.Path:
    doc = fitz.open()
    try:
        for text in pages_text:
            page = doc.new_page(width=612, height=792)
            page.insert_text((72, 72), text, fontsize=12)
        doc.save(str(path))
    finally:
        doc.close()
    return path


def build_scanned_pdf(
    path: pathlib.Path,
    page_images: list[bytes],
    *,
    width: float = 612.0,
    height: float = 792.0,
) -> pathlib.Path:
    doc = fitz.open()
    try:
        for img_bytes in page_images:
            page = doc.new_page(width=width, height=height)
            page.insert_image(fitz.Rect(0, 0, width, height), stream=img_bytes)
        doc.save(str(path))
    finally:
        doc.close()
    return path


def build_blank_pdf(path: pathlib.Path, num_pages: int = 1) -> pathlib.Path:
    doc = fitz.open()
    try:
        for _ in range(num_pages):
            doc.new_page(width=612, height=792)
        doc.save(str(path))
    finally:
        doc.close()
    return path
