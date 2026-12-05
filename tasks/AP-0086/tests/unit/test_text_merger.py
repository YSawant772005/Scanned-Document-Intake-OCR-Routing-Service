from __future__ import annotations

from app.services.text_merger import merge_uncertain_page_text


def test_merge_preserves_both_sources_and_normalizes_bbox_overlap() -> None:
    # Page size 600x800 pt; rendered image 1200x1600 px (2x scale)
    # Embedded block at normalized y=[0.10, 0.15], x=[0.10, 0.50]
    embedded_segments = [
        {"text": "Policy Header Title", "bbox": [60.0, 80.0, 300.0, 120.0], "source": "embedded"},
    ]
    # OCR has 1 overlapping segment (same region in px) + 1 unique segment lower down
    ocr_segments = [
        {
            "text": "Policy Header Title (OCR)",
            "bbox": [120.0, 160.0, 600.0, 240.0],
            "confidence": 0.96,
            "source": "ocr",
        },
        {
            "text": "Scanned Clause Total 500 USD",
            "bbox": [120.0, 640.0, 700.0, 720.0],
            "confidence": 0.94,
            "source": "ocr",
        },
    ]

    result = merge_uncertain_page_text(
        embedded_text="Policy Header Title",
        embedded_segments=embedded_segments,
        ocr_text="Policy Header Title (OCR)\nScanned Clause Total 500 USD",
        ocr_segments=ocr_segments,
        ocr_confidence=0.95,
        embedded_page_size=(600.0, 800.0),
        ocr_image_size=(1200, 1600),
    )

    assert result.confidence_score == 0.95
    assert "Policy Header Title" in result.extracted_text
    assert "Scanned Clause Total 500 USD" in result.extracted_text
    assert "Policy Header Title (OCR)" not in result.extracted_text
    assert result.extracted_text.index("Policy Header Title") < result.extracted_text.index(
        "Scanned Clause Total 500 USD"
    )

    meta = result.extraction_metadata
    assert meta["embedded_text"] == "Policy Header Title"
    assert "Policy Header Title (OCR)" in meta["ocr_text"]
    assert len(meta["embedded_segments"]) == 1
    assert len(meta["ocr_segments"]) == 2
    assert meta["overlap_detected"] is True
    assert len(meta["overlap_flags"]) == 1
    assert meta["overlap_flags"][0]["iou"] >= 0.30
    assert meta["merge_strategy"] == "reading_order_hybrid"


def test_merge_broken_font_supplements_with_ocr_and_keeps_raw_embedded() -> None:
    broken_text = "\ufffd\ufffd\ufffd CORRUPT"
    embedded_segments = [
        {"text": broken_text, "bbox": [50.0, 50.0, 250.0, 90.0], "source": "embedded"},
    ]
    ocr_segments = [
        {
            "text": "ACTUAL READABLE CLAIM TEXT",
            "bbox": [50.0, 50.0, 250.0, 90.0],
            "confidence": 0.97,
            "source": "ocr",
        },
    ]

    result = merge_uncertain_page_text(
        embedded_text=broken_text,
        embedded_segments=embedded_segments,
        ocr_text="ACTUAL READABLE CLAIM TEXT",
        ocr_segments=ocr_segments,
        ocr_confidence=0.97,
    )

    assert "ACTUAL READABLE CLAIM TEXT" in result.extracted_text
    assert "\ufffd" not in result.extracted_text
    assert result.extraction_metadata["embedded_text"] == broken_text
    assert result.extraction_metadata["ocr_text"] == "ACTUAL READABLE CLAIM TEXT"
    assert result.extraction_metadata["merge_strategy"] == "ocr_supplemented_broken_embedded"
