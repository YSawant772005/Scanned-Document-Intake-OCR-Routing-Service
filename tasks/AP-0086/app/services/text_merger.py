from __future__ import annotations

import unicodedata
from dataclasses import dataclass

_BROKEN_CATEGORIES = {"Cc", "Cs", "Co", "Cn"}
_IOU_OVERLAP_THRESHOLD = 0.30
_CONTAINMENT_OVERLAP_THRESHOLD = 0.50


@dataclass(frozen=True)
class MergedPageResult:
    extracted_text: str
    extraction_metadata: dict
    confidence_score: float | None


def _is_broken_text(text: str) -> bool:
    if "\ufffd" in text:
        return True
    return any(
        not ch.isspace() and unicodedata.category(ch) in _BROKEN_CATEGORIES
        for ch in text
    )


def _normalize_bbox(
    bbox: object,
    page_size: tuple[float, float] | None = None,
) -> tuple[float, float, float, float] | None:
    if not isinstance(bbox, list | tuple) or len(bbox) != 4:
        return None
    x0, y0, x1, y1 = float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])
    if x1 <= x0 or y1 <= y0:
        return None
    if page_size is not None and page_size[0] > 0.0 and page_size[1] > 0.0:
        w, h = float(page_size[0]), float(page_size[1])
        return (x0 / w, y0 / h, x1 / w, y1 / h)
    return (x0, y0, x1, y1)


def _box_overlap(
    box_a: tuple[float, float, float, float],
    box_b: tuple[float, float, float, float],
) -> tuple[float, float]:
    ax0, ay0, ax1, ay1 = box_a
    bx0, by0, bx1, by1 = box_b
    area_a = (ax1 - ax0) * (ay1 - ay0)
    area_b = (bx1 - bx0) * (by1 - by0)
    if area_a <= 0.0 or area_b <= 0.0:
        return 0.0, 0.0

    ix0 = max(ax0, bx0)
    iy0 = max(ay0, by0)
    ix1 = min(ax1, bx1)
    iy1 = min(ay1, by1)
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0, 0.0

    inter = (ix1 - ix0) * (iy1 - iy0)
    union = area_a + area_b - inter
    iou = inter / union if union > 0.0 else 0.0
    containment = inter / min(area_a, area_b)
    return iou, containment


def merge_uncertain_page_text(
    embedded_text: str,
    embedded_segments: list[dict],
    ocr_text: str,
    ocr_segments: list[dict],
    ocr_confidence: float | None,
    embedded_page_size: tuple[float, float] | None = None,
    ocr_image_size: tuple[int | float, int | float] | None = None,
) -> MergedPageResult:
    overlap_flags: list[dict] = []
    ocr_overlaps_valid_embedded: set[int] = set()
    broken_embedded_present = _is_broken_text(embedded_text)

    use_normalized_coords = (
        embedded_page_size is not None
        and ocr_image_size is not None
        and embedded_page_size[0] > 0.0
        and embedded_page_size[1] > 0.0
        and ocr_image_size[0] > 0
        and ocr_image_size[1] > 0
    )
    emb_scale = embedded_page_size if use_normalized_coords else None
    ocr_scale = (
        (float(ocr_image_size[0]), float(ocr_image_size[1]))  # type: ignore[index]
        if use_normalized_coords
        else None
    )

    embedded_broken_flags = [
        _is_broken_text(str(seg.get("text", ""))) for seg in embedded_segments
    ]
    if any(embedded_broken_flags):
        broken_embedded_present = True

    for ocr_idx, ocr_seg in enumerate(ocr_segments):
        ocr_box = _normalize_bbox(ocr_seg.get("bbox"), ocr_scale)
        if ocr_box is None:
            continue
        for emb_idx, emb_seg in enumerate(embedded_segments):
            emb_box = _normalize_bbox(emb_seg.get("bbox"), emb_scale)
            if emb_box is None:
                continue
            iou, containment = _box_overlap(ocr_box, emb_box)
            if iou >= _IOU_OVERLAP_THRESHOLD or containment >= _CONTAINMENT_OVERLAP_THRESHOLD:
                overlap_flags.append(
                    {
                        "ocr_index": ocr_idx,
                        "embedded_index": emb_idx,
                        "iou": round(iou, 4),
                        "containment": round(containment, 4),
                        "overlap_detected": True,
                        "ocr_text": str(ocr_seg.get("text", "")),
                        "embedded_text": str(emb_seg.get("text", "")),
                    }
                )
                if not embedded_broken_flags[emb_idx]:
                    ocr_overlaps_valid_embedded.add(ocr_idx)

    composed_items: list[tuple[float, float, int, str]] = []
    kept_embedded = 0
    kept_ocr = 0
    order_counter = 0

    for emb_idx, emb_seg in enumerate(embedded_segments):
        text = str(emb_seg.get("text", "")).strip()
        if not text:
            continue
        if embedded_broken_flags[emb_idx] and (ocr_segments or ocr_text.strip()):
            continue
        box = _normalize_bbox(emb_seg.get("bbox"), emb_scale)
        y0, x0 = (box[1], box[0]) if box is not None else (float("inf"), float("inf"))
        composed_items.append((round(y0, 4), round(x0, 4), order_counter, text))
        order_counter += 1
        kept_embedded += 1

    for ocr_idx, ocr_seg in enumerate(ocr_segments):
        if ocr_idx in ocr_overlaps_valid_embedded:
            continue
        text = str(ocr_seg.get("text", "")).strip()
        if not text:
            continue
        box = _normalize_bbox(ocr_seg.get("bbox"), ocr_scale)
        y0, x0 = (box[1], box[0]) if box is not None else (float("inf"), float("inf"))
        composed_items.append((round(y0, 4), round(x0, 4), order_counter, text))
        order_counter += 1
        kept_ocr += 1

    if composed_items:
        composed_items.sort(key=lambda item: (item[0], item[1], item[2]))
        extracted_text = "\n".join(item[3] for item in composed_items)
        if broken_embedded_present and kept_ocr > 0:
            merge_strategy = "ocr_supplemented_broken_embedded"
        elif kept_embedded > 0 and kept_ocr > 0:
            merge_strategy = "reading_order_hybrid"
        elif kept_embedded > 0:
            merge_strategy = "embedded_preferred_with_ocr_audit"
        else:
            merge_strategy = "ocr_only_segments"

        if not ocr_segments and ocr_text.strip() and ocr_text.strip() not in extracted_text:
            extracted_text = f"{extracted_text}\n{ocr_text.strip()}".strip()
            merge_strategy = "reading_order_hybrid"
    else:
        emb_clean = embedded_text.strip()
        ocr_clean = ocr_text.strip()
        if broken_embedded_present and ocr_clean:
            extracted_text = ocr_clean
            merge_strategy = "ocr_fallback_broken_embedded"
        elif emb_clean and ocr_clean:
            if emb_clean == ocr_clean:
                extracted_text = emb_clean
                merge_strategy = "exact_match_embedded"
            else:
                extracted_text = f"{emb_clean}\n{ocr_clean}"
                merge_strategy = "text_concat_no_segments"
        else:
            extracted_text = emb_clean or ocr_clean
            merge_strategy = "single_source_fallback"

    extraction_metadata = {
        "embedded_text": embedded_text,
        "ocr_text": ocr_text,
        "embedded_segments": list(embedded_segments),
        "ocr_segments": list(ocr_segments),
        "overlap_flags": overlap_flags,
        "overlap_detected": bool(overlap_flags),
        "merge_strategy": merge_strategy,
    }

    return MergedPageResult(
        extracted_text=extracted_text,
        extraction_metadata=extraction_metadata,
        confidence_score=ocr_confidence,
    )
