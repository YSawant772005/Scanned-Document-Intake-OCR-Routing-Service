from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from pathlib import Path

import fitz

from app.core.config import Settings
from app.core.exceptions import PDFValidationError

_GARBAGE_CATEGORIES = {"Cc", "Cs", "Co", "Cn"}


@dataclass(frozen=True)
class ClassificationConfig:
    blank_max_chars: int = 10
    blank_max_image_cov: float = 0.02
    digital_min_chars: int = 40
    digital_min_alnum_ratio: float = 0.60
    digital_max_replacement_ratio: float = 0.05
    digital_max_image_cov: float = 0.35
    scanned_max_chars: int = 25
    scanned_min_image_cov: float = 0.25


@dataclass(frozen=True)
class PageSignals:
    page_number: int
    width_pt: float
    height_pt: float
    printable_char_count: int
    word_count: int
    alnum_ratio: float
    replacement_ratio: float
    text_bbox_coverage: float
    image_coverage: float
    classification: str  # DIGITAL | SCANNED | BLANK | UNCERTAIN


@dataclass(frozen=True)
class DocumentInspectionResult:
    total_pages: int
    pages: list[PageSignals]


def _is_garbage_char(ch: str) -> bool:
    return ch == "\ufffd" or unicodedata.category(ch) in _GARBAGE_CATEGORIES


def _compute_union_coverage(
    rects: list[tuple[float, float, float, float]],
    page_rect: tuple[float, float, float, float],
) -> float:
    px0, py0, px1, py1 = page_rect
    page_area = (px1 - px0) * (py1 - py0)
    if page_area <= 0.0 or not rects:
        return 0.0

    clipped: list[tuple[float, float, float, float]] = []
    for x0, y0, x1, y1 in rects:
        cx0 = max(px0, min(px1, float(x0)))
        cy0 = max(py0, min(py1, float(y0)))
        cx1 = max(px0, min(px1, float(x1)))
        cy1 = max(py0, min(py1, float(y1)))
        if cx1 > cx0 and cy1 > cy0:
            clipped.append((cx0, cy0, cx1, cy1))

    if not clipped:
        return 0.0

    xs = sorted({r[0] for r in clipped} | {r[2] for r in clipped})
    union_area = 0.0
    for i in range(len(xs) - 1):
        x_left = xs[i]
        x_right = xs[i + 1]
        dx = x_right - x_left
        if dx <= 0.0:
            continue
        intervals = sorted((r[1], r[3]) for r in clipped if r[0] <= x_left and r[2] >= x_right)
        if not intervals:
            continue
        merged_dy = 0.0
        cur_start, cur_end = intervals[0]
        for y_start, y_end in intervals[1:]:
            if y_start <= cur_end:
                cur_end = max(cur_end, y_end)
            else:
                merged_dy += cur_end - cur_start
                cur_start, cur_end = y_start, y_end
        merged_dy += cur_end - cur_start
        union_area += dx * merged_dy

    return max(0.0, min(1.0, union_area / page_area))


def classify_page_signals(
    printable_char_count: int,
    word_count: int,
    alnum_ratio: float,
    replacement_ratio: float,
    text_bbox_coverage: float,
    image_coverage: float,
    config: ClassificationConfig | None = None,
) -> str:
    cfg = config or ClassificationConfig()

    # Broken-font / mojibake control or replacement glyphs
    if replacement_ratio > cfg.digital_max_replacement_ratio and (
        printable_char_count > cfg.blank_max_chars
        or text_bbox_coverage > 0.01
        or word_count > 0
    ):
        return "UNCERTAIN"

    # Blank page: negligible text and negligible raster image coverage
    if (
        printable_char_count <= cfg.blank_max_chars
        and image_coverage <= cfg.blank_max_image_cov
    ):
        return "BLANK"

    # Scanned page: minimal embedded text and substantial raster image coverage
    if (
        printable_char_count <= cfg.scanned_max_chars
        and image_coverage >= cfg.scanned_min_image_cov
    ):
        return "SCANNED"

    # Digital page vs mixed/ambiguous text+image or low-alnum symbol pages
    if printable_char_count >= cfg.digital_min_chars:
        if alnum_ratio < cfg.digital_min_alnum_ratio:
            return "UNCERTAIN"
        if image_coverage > cfg.digital_max_image_cov:
            return "UNCERTAIN"
        if word_count <= 0:
            return "UNCERTAIN"
        return "DIGITAL"

    return "UNCERTAIN"


def inspect_pdf(
    pdf_path: Path | str,
    settings: Settings,
    config: ClassificationConfig | None = None,
) -> DocumentInspectionResult:
    path = Path(pdf_path)
    if not path.is_file():
        raise PDFValidationError(f"PDF file not found: {path}")

    cfg = config or ClassificationConfig()

    try:
        doc = fitz.open(path)
    except Exception as exc:
        raise PDFValidationError(f"Failed to open PDF: {exc}") from exc

    try:
        if doc.needs_pass:
            raise PDFValidationError("Encrypted or password-protected PDF is not supported")

        total_pages = doc.page_count
        if total_pages <= 0:
            raise PDFValidationError("PDF contains zero pages")
        if total_pages > settings.MAX_PDF_PAGES:
            raise PDFValidationError(
                f"PDF page count {total_pages} exceeds maximum allowed {settings.MAX_PDF_PAGES}"
            )

        pages: list[PageSignals] = []
        for idx in range(total_pages):
            try:
                page = doc.load_page(idx)
                rect = page.rect
                width_pt = float(rect.width)
                height_pt = float(rect.height)
                if width_pt <= 0.0 or height_pt <= 0.0:
                    raise PDFValidationError(
                        f"Page {idx + 1} has invalid dimensions ({width_pt}x{height_pt} pt)"
                    )
                if (
                    width_pt > settings.MAX_PDF_PAGE_WIDTH_PT
                    or height_pt > settings.MAX_PDF_PAGE_HEIGHT_PT
                ):
                    raise PDFValidationError(
                        f"Page {idx + 1} dimensions {width_pt}x{height_pt} pt exceed limits "
                        f"({settings.MAX_PDF_PAGE_WIDTH_PT}x{settings.MAX_PDF_PAGE_HEIGHT_PT} pt)"
                    )

                text_dict = page.get_text("dict")
                words = page.get_text("words")
                image_infos = page.get_image_info(xrefs=True)
            except PDFValidationError:
                raise
            except Exception as exc:
                raise PDFValidationError(
                    f"Corrupt or unreadable PDF page {idx + 1}: {exc}"
                ) from exc

            page_bounds = (float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1))
            text_rects: list[tuple[float, float, float, float]] = []
            image_rects: list[tuple[float, float, float, float]] = []
            chars: list[str] = []

            for block in text_dict.get("blocks", []):
                b_type = block.get("type")
                if b_type == 0:
                    for line in block.get("lines", []):
                        for span in line.get("spans", []):
                            span_text = span.get("text", "")
                            if span_text:
                                chars.extend(span_text)
                            if span_text.strip() and "bbox" in span:
                                b = span["bbox"]
                                text_rects.append(
                                    (float(b[0]), float(b[1]), float(b[2]), float(b[3]))
                                )
                elif b_type == 1 and "bbox" in block:
                    b = block["bbox"]
                    image_rects.append((float(b[0]), float(b[1]), float(b[2]), float(b[3])))

            for info in image_infos:
                bbox = info.get("bbox")
                if bbox and len(bbox) == 4:
                    image_rects.append(
                        (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))
                    )

            non_ws = [ch for ch in chars if not ch.isspace()]
            total_non_ws = len(non_ws)
            printable_char_count = sum(1 for ch in non_ws if ch.isprintable())
            alnum_count = sum(1 for ch in non_ws if ch.isalnum())
            replacement_count = sum(1 for ch in non_ws if _is_garbage_char(ch))

            alnum_ratio = (alnum_count / total_non_ws) if total_non_ws > 0 else 0.0
            replacement_ratio = (replacement_count / total_non_ws) if total_non_ws > 0 else 0.0
            word_count = len(words)

            text_bbox_coverage = _compute_union_coverage(text_rects, page_bounds)
            image_coverage = _compute_union_coverage(image_rects, page_bounds)

            classification = classify_page_signals(
                printable_char_count=printable_char_count,
                word_count=word_count,
                alnum_ratio=alnum_ratio,
                replacement_ratio=replacement_ratio,
                text_bbox_coverage=text_bbox_coverage,
                image_coverage=image_coverage,
                config=cfg,
            )

            pages.append(
                PageSignals(
                    page_number=idx + 1,
                    width_pt=width_pt,
                    height_pt=height_pt,
                    printable_char_count=printable_char_count,
                    word_count=word_count,
                    alnum_ratio=alnum_ratio,
                    replacement_ratio=replacement_ratio,
                    text_bbox_coverage=text_bbox_coverage,
                    image_coverage=image_coverage,
                    classification=classification,
                )
            )

        return DocumentInspectionResult(total_pages=total_pages, pages=pages)
    finally:
        doc.close()
