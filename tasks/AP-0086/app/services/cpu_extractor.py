from __future__ import annotations

import hashlib
import math
import time

import fitz

from app.core.exceptions import PDFValidationError


def _validate_page_number(doc: fitz.Document, page_number: int) -> fitz.Page:
    if page_number < 1 or page_number > doc.page_count:
        raise PDFValidationError(
            f"page_number {page_number} out of range [1, {doc.page_count}]"
        )
    return doc.load_page(page_number - 1)


def extract_digital_page(doc: fitz.Document, page_number: int) -> tuple[str, list[dict], int]:
    start = time.perf_counter()
    page = _validate_page_number(doc, page_number)
    text_dict = page.get_text("dict", sort=True)

    segments: list[dict] = []
    for block in text_dict.get("blocks", []):
        if block.get("type") != 0:
            continue
        lines_text: list[str] = []
        for line in block.get("lines", []):
            line_str = "".join(span.get("text", "") for span in line.get("spans", []))
            if line_str.strip():
                lines_text.append(line_str.strip())
        block_text = "\n".join(lines_text).strip()
        if not block_text:
            continue
        bbox = block.get("bbox", (0.0, 0.0, 0.0, 0.0))
        segments.append(
            {
                "text": block_text,
                "bbox": [float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])],
                "source": "embedded",
            }
        )

    segments.sort(key=lambda seg: (round(seg["bbox"][1], 2), round(seg["bbox"][0], 2)))
    ordered_text = "\n".join(seg["text"] for seg in segments)
    duration_ms = max(0, int(round((time.perf_counter() - start) * 1000)))
    return ordered_text, segments, duration_ms


def render_page_to_png(
    doc: fitz.Document,
    page_number: int,
    dpi: int,
    max_render_pixels: int,
) -> tuple[bytes, str]:
    if dpi <= 0:
        raise PDFValidationError(f"dpi must be positive, got {dpi}")
    if max_render_pixels <= 0:
        raise PDFValidationError(
            f"max_render_pixels must be positive, got {max_render_pixels}"
        )

    page = _validate_page_number(doc, page_number)
    rect = page.rect
    width_pt = max(float(rect.width), 1.0)
    height_pt = max(float(rect.height), 1.0)

    scale = float(dpi) / 72.0
    est_pixels = (width_pt * scale) * (height_pt * scale)
    if est_pixels > max_render_pixels:
        scale *= math.sqrt(max_render_pixels / est_pixels)
        while (
            math.ceil(width_pt * scale) * math.ceil(height_pt * scale) > max_render_pixels
            and scale > 1e-4
        ):
            scale *= 0.99

    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
    if pix.width * pix.height > max_render_pixels and pix.width > 0 and pix.height > 0:
        scale *= math.sqrt(max_render_pixels / (pix.width * pix.height)) * 0.98
        pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)

    png_bytes = pix.tobytes("png")
    sha256_hex = hashlib.sha256(png_bytes).hexdigest()
    return png_bytes, sha256_hex
