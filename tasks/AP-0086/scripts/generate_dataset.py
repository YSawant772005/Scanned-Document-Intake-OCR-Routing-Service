from __future__ import annotations

import argparse
import io
import json
import pathlib
import random
from typing import Any

import fitz
import numpy as np
import reportlab
from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.pagesizes import letter
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

VERA_FONT_PATH = pathlib.Path(reportlab.__file__).parent / "fonts" / "Vera.ttf"


def _register_reportlab_font() -> str:
    font_name = "Vera"
    if font_name not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont(font_name, str(VERA_FONT_PATH)))
    return font_name


def _render_text_image(
    lines: list[str],
    *,
    width: int = 1650,
    height: int = 2200,
    font_size: int = 44,
    start_x: int = 120,
    start_y: int = 160,
    line_spacing: int = 74,
    noisy_skewed: bool = False,
    rng: random.Random | None = None,
) -> Image.Image:
    bg_val = 232 if noisy_skewed else 255
    fg_val = 45 if noisy_skewed else 0
    img = Image.new("RGB", (width, height), (bg_val, bg_val, bg_val))
    draw = ImageDraw.Draw(img)
    font = ImageFont.truetype(str(VERA_FONT_PATH), font_size)

    y = start_y
    for line in lines:
        draw.text((start_x, y), line, fill=(fg_val, fg_val, fg_val), font=font)
        y += line_spacing

    if noisy_skewed:
        angle = 3.2 if rng is None else rng.uniform(2.5, 4.2)
        img = img.rotate(
            angle,
            resample=Image.Resampling.BICUBIC,
            fillcolor=(bg_val, bg_val, bg_val),
        )
        arr = np.asarray(img, dtype=np.int16)
        np_rng = np.random.default_rng(42 if rng is None else rng.randint(1, 100_000))
        noise = np_rng.normal(0.0, 10.0, size=arr.shape)
        arr = np.clip(arr + noise, 0, 255).astype(np.uint8)
        img = Image.fromarray(arr, mode="RGB")

    return img


def _image_to_png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _draw_digital_page(c: canvas.Canvas, font_name: str, lines: list[str]) -> None:
    page_w, page_h = letter
    c.setFont(font_name, 13)
    y = page_h - 72
    for line in lines:
        c.drawString(72, y, line)
        y -= 24
    c.showPage()


def _draw_scanned_page(
    c: canvas.Canvas,
    lines: list[str],
    *,
    noisy_skewed: bool = False,
    rng: random.Random | None = None,
) -> None:
    page_w, page_h = letter
    img = _render_text_image(lines, noisy_skewed=noisy_skewed, rng=rng)
    png_bytes = _image_to_png_bytes(img)
    c.drawImage(ImageReader(io.BytesIO(png_bytes)), 0, 0, width=page_w, height=page_h)
    c.showPage()


def _draw_blank_page(c: canvas.Canvas) -> None:
    c.showPage()


def _draw_uncertain_mixed_page(
    c: canvas.Canvas,
    font_name: str,
    embedded_lines: list[str],
    image_lines: list[str],
) -> None:
    page_w, page_h = letter
    c.setFont(font_name, 13)
    y = page_h - 72
    for line in embedded_lines:
        c.drawString(72, y, line)
        y -= 24

    # Raster attachment covering ~48% of page area (> 0.35 digital_max_image_cov)
    img = _render_text_image(
        image_lines,
        width=1300,
        height=950,
        font_size=36,
        start_x=80,
        start_y=120,
        line_spacing=68,
        noisy_skewed=False,
    )
    png_bytes = _image_to_png_bytes(img)
    c.drawImage(ImageReader(io.BytesIO(png_bytes)), 54, 80, width=504, height=460)
    c.showPage()


def _insert_uncertain_mojibake_page(
    doc: fitz.Document,
    true_lines: list[str],
) -> None:
    page_w, page_h = letter
    page = doc.new_page(width=page_w, height=page_h)

    # Render crisp image of the true text as the primary visible raster layer
    img = _render_text_image(true_lines, noisy_skewed=False)
    png_bytes = _image_to_png_bytes(img)
    page.insert_image(fitz.Rect(0, 0, page_w, page_h), stream=png_bytes)

    # Overlay broken-font mojibake text layer with replacement/control glyphs
    # Vera.ttf maps \ufffd to \x00 (Cc category), triggering broken-font detection
    page.insert_font(fontname="vera", fontfile=str(VERA_FONT_PATH))
    mojibake_text = ("\ufffd" * 16) + " CORRUPT CMAP STREAM " + ("\ufffd" * 8)
    page.insert_text((72, 72), mojibake_text, fontname="vera", fontsize=11, render_mode=3)


def generate_dataset(out_dir: pathlib.Path, seed: int = 42) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    font_name = _register_reportlab_font()
    manifest_pages: list[dict[str, Any]] = []

    def _add_entry(
        rel_pdf: str,
        page_number: int,
        expected_classification: str,
        archetype: str,
        lines: list[str],
    ) -> None:
        manifest_pages.append(
            {
                "pdf_path": rel_pdf,
                "page_number": page_number,
                "expected_classification": expected_classification,
                "archetype": archetype,
                "ground_truth_text": "\n".join(lines),
            }
        )

    # 1. Digital PDF (2 pages)
    digital_rel = "01_digital_invoice.pdf"
    c = canvas.Canvas(str(out_dir / digital_rel), pagesize=letter)
    d1 = [
        "NORTHSTAR LOGISTICS INVOICE 2026-101",
        "Customer Name: Meridian Health Systems",
        "Billing Period: January 1 to January 31 2026",
        "Subtotal Amount: 4850.00 USD",
        "Payment Terms: Net 30 Days from Statement Date",
    ]
    d2 = [
        "NORTHSTAR LOGISTICS LINE ITEMS PAGE 2",
        "Item 101 Freight Handling Services: 3200.00 USD",
        "Item 102 Cold Chain Storage Fee: 1650.00 USD",
        "Total Balance Due: 4850.00 USD",
        "Authorized Remittance Reference: NSL-99204",
    ]
    _draw_digital_page(c, font_name, d1)
    _draw_digital_page(c, font_name, d2)
    c.save()
    _add_entry(digital_rel, 1, "DIGITAL", "digital", d1)
    _add_entry(digital_rel, 2, "DIGITAL", "digital", d2)

    # 2. Clean Scanned PDF (2 pages)
    scanned_clean_rel = "02_scanned_clean.pdf"
    c = canvas.Canvas(str(out_dir / scanned_clean_rel), pagesize=letter)
    s1 = [
        "SCANNED COMPLIANCE CERTIFICATE",
        "Document Reference: CERT-2026-0412",
        "Facility Location: Pune Operations Center",
        "Inspection Outcome: Passed All Controls",
    ]
    s2 = [
        "SCANNED AUDITOR ATTESTATION",
        "Lead Inspector: Rohan Deshmukh",
        "Verification Date: February 14 2026",
        "Archive Retention Category: Thirty Days",
    ]
    _draw_scanned_page(c, s1, noisy_skewed=False)
    _draw_scanned_page(c, s2, noisy_skewed=False)
    c.save()
    _add_entry(scanned_clean_rel, 1, "SCANNED", "scanned_clean", s1)
    _add_entry(scanned_clean_rel, 2, "SCANNED", "scanned_clean", s2)

    # 3. Noisy & Skewed Scanned PDF (2 pages)
    scanned_noisy_rel = "03_scanned_noisy_skewed.pdf"
    c = canvas.Canvas(str(out_dir / scanned_noisy_rel), pagesize=letter)
    n1 = [
        "FIELD RECEIPT REPORT",
        "Batch Identifier: BATCH-7731",
        "Courier Route: West Zone Express",
        "Signed On Arrival: Confirmed",
    ]
    n2 = [
        "DELIVERY MANIFEST SUMMARY",
        "Package Count: Twenty Four Cartons",
        "Dispatch Warehouse: Mumbai Hub",
        "Condition Status: Intact Seal",
    ]
    _draw_scanned_page(c, n1, noisy_skewed=True, rng=rng)
    _draw_scanned_page(c, n2, noisy_skewed=True, rng=rng)
    c.save()
    _add_entry(scanned_noisy_rel, 1, "SCANNED", "scanned_noisy_skewed", n1)
    _add_entry(scanned_noisy_rel, 2, "SCANNED", "scanned_noisy_skewed", n2)

    # 4. Blank PDF (2 pages)
    blank_rel = "04_blank_pages.pdf"
    c = canvas.Canvas(str(out_dir / blank_rel), pagesize=letter)
    _draw_blank_page(c)
    _draw_blank_page(c)
    c.save()
    _add_entry(blank_rel, 1, "BLANK", "blank", [])
    _add_entry(blank_rel, 2, "BLANK", "blank", [])

    # 5. Uncertain Mixed Text + Image PDF (2 pages)
    mixed_rel = "05_uncertain_mixed.pdf"
    c = canvas.Canvas(str(out_dir / mixed_rel), pagesize=letter)
    m1_emb = [
        "POLICY ADDENDUM HEADER",
        "Policy Number: POL-2026-8840",
        "Effective Date: March 1 2026",
    ]
    m1_img = [
        "ATTACHMENT CLAUSE ONE",
        "Coverage Limit: 250000 USD",
        "Approved Underwriter: Priya Nair",
    ]
    m2_emb = [
        "BENEFICIARY SCHEDULE HEADER",
        "Account Holder: Apex Manufacturing",
        "Region Code: IN-WEST-04",
    ]
    m2_img = [
        "SCANNED ENDORSEMENT NOTE",
        "Secondary Reviewer: Vikram Rao",
        "Endorsement Status: Active",
    ]
    _draw_uncertain_mixed_page(c, font_name, m1_emb, m1_img)
    _draw_uncertain_mixed_page(c, font_name, m2_emb, m2_img)
    c.save()
    _add_entry(mixed_rel, 1, "UNCERTAIN", "uncertain_mixed", m1_emb + m1_img)
    _add_entry(mixed_rel, 2, "UNCERTAIN", "uncertain_mixed", m2_emb + m2_img)

    # 6. Uncertain Broken-Font Mojibake PDF (2 pages)
    mojibake_rel = "06_uncertain_mojibake.pdf"
    doc = fitz.open()
    j1 = [
        "MEDICAL CLAIM SUMMARY",
        "Claim Identifier: CLM-55019",
        "Patient Reference: Ananya Sharma",
        "Approved Benefit: 1420.00 USD",
    ]
    j2 = [
        "PHARMACY REIMBURSEMENT NOTE",
        "Prescription Number: RX-88310",
        "Provider Network: City Care Clinic",
        "Settlement Status: Cleared",
    ]
    _insert_uncertain_mojibake_page(doc, j1)
    _insert_uncertain_mojibake_page(doc, j2)
    doc.save(str(out_dir / mojibake_rel))
    doc.close()
    _add_entry(mojibake_rel, 1, "UNCERTAIN", "uncertain_mojibake", j1)
    _add_entry(mojibake_rel, 2, "UNCERTAIN", "uncertain_mojibake", j2)

    # 7. Mixed Multi-Archetype Packet (4 pages)
    packet_rel = "07_mixed_packet.pdf"
    c = canvas.Canvas(str(out_dir / packet_rel), pagesize=letter)
    p1 = [
        "QUARTERLY OPERATIONS BRIEF",
        "Department: Document Intake Pipeline",
        "Quarter: First Quarter 2026",
        "Target SLA: Under Five Seconds Per Page",
    ]
    p2 = [
        "SIGNED ARCHIVE COVER SHEET",
        "Archive Box: BOX-2026-19",
        "Custodian: Meera Kulkarni",
    ]
    p4_emb = [
        "VENDOR REGISTRATION SUMMARY",
        "Vendor Identifier: VND-4021",
        "Tax Classification: Registered",
    ]
    p4_img = [
        "SCANNED BANK VERIFICATION",
        "Branch Code: HDFC-0042",
        "Verification Outcome: Matched",
    ]
    _draw_digital_page(c, font_name, p1)
    _draw_scanned_page(c, p2, noisy_skewed=False)
    _draw_blank_page(c)
    _draw_uncertain_mixed_page(c, font_name, p4_emb, p4_img)
    c.save()
    _add_entry(packet_rel, 1, "DIGITAL", "digital", p1)
    _add_entry(packet_rel, 2, "SCANNED", "scanned_clean", p2)
    _add_entry(packet_rel, 3, "BLANK", "blank", [])
    _add_entry(packet_rel, 4, "UNCERTAIN", "uncertain_mixed", p4_emb + p4_img)

    manifest = {
        "dataset_version": "1.0",
        "seed": seed,
        "total_documents": 7,
        "total_pages": len(manifest_pages),
        "pages": manifest_pages,
    }
    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate labelled synthetic PDF dataset for AP-0086 evaluation."
    )
    parser.add_argument(
        "--out",
        type=pathlib.Path,
        default=pathlib.Path("sample_data"),
        help="Output directory for synthetic PDFs and manifest.json",
    )
    parser.add_argument("--seed", type=int, default=42, help="Random seed for noise/skew")
    args = parser.parse_args()

    manifest = generate_dataset(args.out, seed=args.seed)
    print(
        f"Generated {manifest['total_documents']} PDFs ({manifest['total_pages']} pages) "
        f"in {args.out}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
