from __future__ import annotations

import argparse
import json
import math
import os
import pathlib
import struct
import sys
import time
import tracemalloc
from collections import defaultdict
from typing import Any

import fitz
import psutil

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.config import clear_settings_cache, get_settings  # noqa: E402
from app.services.cpu_extractor import extract_digital_page, render_page_to_png  # noqa: E402
from app.services.ocr_engine import get_ocr_provider, reset_ocr_provider  # noqa: E402
from app.services.pdf_inspector import inspect_pdf  # noqa: E402
from app.services.preprocessor import preprocess_image_if_needed  # noqa: E402
from app.services.text_merger import merge_uncertain_page_text  # noqa: E402


def _levenshtein_distance(seq_a: str | list[str], seq_b: str | list[str]) -> int:
    if seq_a == seq_b:
        return 0
    la, lb = len(seq_a), len(seq_b)
    if la == 0:
        return lb
    if lb == 0:
        return la
    if la < lb:
        seq_a, seq_b = seq_b, seq_a
        la, lb = lb, la

    prev = list(range(lb + 1))
    for i, item_a in enumerate(seq_a, start=1):
        curr = [i]
        for j, item_b in enumerate(seq_b, start=1):
            cost = 0 if item_a == item_b else 1
            curr.append(min(curr[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def _normalize_text(text: str) -> str:
    return " ".join(text.split())


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    low = int(math.floor(rank))
    high = int(math.ceil(rank))
    if low == high:
        return sorted_vals[low]
    frac = rank - low
    return sorted_vals[low] * (1.0 - frac) + sorted_vals[high] * frac


def evaluate_dataset(
    dataset_dir: pathlib.Path,
    *,
    ocr_provider_name: str | None = None,
    use_gpu: bool | None = None,
) -> dict[str, Any]:
    manifest_path = dataset_dir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"manifest.json not found in {dataset_dir}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    pages_spec: list[dict[str, Any]] = manifest["pages"]

    if ocr_provider_name is not None:
        os.environ["OCR_PROVIDER"] = ocr_provider_name
    elif "OCR_PROVIDER" not in os.environ:
        os.environ["OCR_PROVIDER"] = "rapidocr"
    if use_gpu is not None:
        os.environ["OCR_USE_GPU"] = "true" if use_gpu else "false"

    clear_settings_cache()
    reset_ocr_provider()
    settings = get_settings()

    pages_by_pdf: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for entry in pages_spec:
        pages_by_pdf[entry["pdf_path"]].append(entry)

    process = psutil.Process(os.getpid())
    tracemalloc.start()
    peak_rss_bytes = process.memory_info().rss

    ocr_provider = None
    confusion: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    device_counts: dict[str, int] = defaultdict(int)
    archetype_totals: dict[str, dict[str, int]] = defaultdict(
        lambda: {
            "pages": 0,
            "routing_correct": 0,
            "char_edits": 0,
            "ref_chars": 0,
            "word_edits": 0,
            "ref_words": 0,
        }
    )

    page_results: list[dict[str, Any]] = []
    latencies_ms: list[float] = []
    total_char_edits = 0
    total_ref_chars = 0
    total_word_edits = 0
    total_ref_words = 0
    routing_correct = 0

    try:
        for rel_pdf, entries in pages_by_pdf.items():
            pdf_path = dataset_dir / rel_pdf
            inspect_start = time.perf_counter()
            inspection = inspect_pdf(pdf_path, settings)
            inspect_total_ms = (time.perf_counter() - inspect_start) * 1000.0
            inspect_per_page_ms = inspect_total_ms / max(1, inspection.total_pages)

            signals_by_page = {sig.page_number: sig for sig in inspection.pages}

            doc = fitz.open(pdf_path)
            try:
                for entry in sorted(entries, key=lambda e: int(e["page_number"])):
                    page_num = int(entry["page_number"])
                    expected_cls = str(entry["expected_classification"])
                    archetype = str(entry["archetype"])
                    gt_text = str(entry.get("ground_truth_text") or "")

                    sig = signals_by_page[page_num]
                    predicted_cls = sig.classification

                    t0 = time.perf_counter()
                    extracted_text = ""
                    exec_device = "none"
                    preprocessed = False

                    if predicted_cls == "BLANK":
                        extracted_text = ""
                        exec_device = "none"
                    elif predicted_cls == "DIGITAL":
                        extracted_text, _segs, _dur = extract_digital_page(doc, page_num)
                        exec_device = "cpu"
                    elif predicted_cls in ("SCANNED", "UNCERTAIN"):
                        if ocr_provider is None:
                            ocr_provider = get_ocr_provider(settings)
                        png_bytes, _sha = render_page_to_png(
                            doc,
                            page_num,
                            settings.DEFAULT_OCR_DPI,
                            settings.MAX_RENDER_PIXELS,
                        )
                        proc_png, diag = preprocess_image_if_needed(
                            png_bytes, enabled=settings.PREPROCESS_ENABLED
                        )
                        preprocessed = bool(diag.get("preprocessed", False))
                        ocr_out = ocr_provider.run_batch([proc_png])[0]
                        exec_device = ocr_out.execution_device
                        if predicted_cls == "UNCERTAIN":
                            emb_text, emb_segs, _dur = extract_digital_page(doc, page_num)
                            img_size = (
                                struct.unpack(">II", proc_png[16:24])
                                if len(proc_png) >= 24 and proc_png[:8] == b"\x89PNG\r\n\x1a\n"
                                else None
                            )
                            merged = merge_uncertain_page_text(
                                embedded_text=emb_text,
                                embedded_segments=emb_segs,
                                ocr_text=ocr_out.text,
                                ocr_segments=ocr_out.segments,
                                ocr_confidence=ocr_out.confidence_score,
                                embedded_page_size=(sig.width_pt, sig.height_pt),
                                ocr_image_size=img_size,
                            )
                            extracted_text = merged.extracted_text
                        else:
                            extracted_text = ocr_out.text

                    page_ms = round(inspect_per_page_ms + (time.perf_counter() - t0) * 1000.0, 2)
                    latencies_ms.append(page_ms)

                    peak_rss_bytes = max(peak_rss_bytes, process.memory_info().rss)
                    is_route_ok = predicted_cls == expected_cls
                    if is_route_ok:
                        routing_correct += 1
                    confusion[expected_cls][predicted_cls] += 1
                    device_counts[exec_device] += 1

                    ref_norm = _normalize_text(gt_text)
                    hyp_norm = _normalize_text(extracted_text)
                    char_edits = _levenshtein_distance(ref_norm, hyp_norm)
                    ref_words = ref_norm.split()
                    hyp_words = hyp_norm.split()
                    word_edits = _levenshtein_distance(ref_words, hyp_words)

                    total_char_edits += char_edits
                    total_ref_chars += len(ref_norm)
                    total_word_edits += word_edits
                    total_ref_words += len(ref_words)

                    arch_stat = archetype_totals[archetype]
                    arch_stat["pages"] += 1
                    arch_stat["routing_correct"] += int(is_route_ok)
                    arch_stat["char_edits"] += char_edits
                    arch_stat["ref_chars"] += len(ref_norm)
                    arch_stat["word_edits"] += word_edits
                    arch_stat["ref_words"] += len(ref_words)

                    page_cer = (
                        round(char_edits / len(ref_norm), 4)
                        if len(ref_norm) > 0
                        else (0.0 if len(hyp_norm) == 0 else 1.0)
                    )
                    page_wer = (
                        round(word_edits / len(ref_words), 4)
                        if len(ref_words) > 0
                        else (0.0 if len(hyp_words) == 0 else 1.0)
                    )

                    page_results.append(
                        {
                            "pdf_path": rel_pdf,
                            "page_number": page_num,
                            "archetype": archetype,
                            "expected_classification": expected_cls,
                            "predicted_classification": predicted_cls,
                            "routing_correct": is_route_ok,
                            "execution_device": exec_device,
                            "preprocessed": preprocessed,
                            "cer": page_cer,
                            "wer": page_wer,
                            "latency_ms": page_ms,
                        }
                    )
            finally:
                doc.close()
    finally:
        _current_bytes, peak_traced_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

    total_pages = len(page_results)
    sorted_lat = sorted(latencies_ms)
    per_archetype: dict[str, dict[str, Any]] = {}
    for arch, st in sorted(archetype_totals.items()):
        p_cnt = st["pages"]
        per_archetype[arch] = {
            "pages": p_cnt,
            "routing_accuracy": round(st["routing_correct"] / max(1, p_cnt), 4),
            "cer": round(st["char_edits"] / max(1, st["ref_chars"]), 4)
            if st["ref_chars"] > 0
            else (0.0 if st["char_edits"] == 0 else 1.0),
            "wer": round(st["word_edits"] / max(1, st["ref_words"]), 4)
            if st["ref_words"] > 0
            else (0.0 if st["word_edits"] == 0 else 1.0),
        }

    return {
        "dataset_dir": str(dataset_dir),
        "ocr_provider": settings.OCR_PROVIDER,
        "ocr_use_gpu": settings.OCR_USE_GPU,
        "total_pages": total_pages,
        "routing_accuracy": round(routing_correct / max(1, total_pages), 4),
        "overall_cer": round(total_char_edits / max(1, total_ref_chars), 4),
        "overall_wer": round(total_word_edits / max(1, total_ref_words), 4),
        "latency_ms": {
            "p50": round(_percentile(sorted_lat, 50.0), 2),
            "p95": round(_percentile(sorted_lat, 95.0), 2),
            "mean": round(sum(sorted_lat) / max(1, len(sorted_lat)), 2),
            "max": round(max(sorted_lat) if sorted_lat else 0.0, 2),
        },
        "memory": {
            "tracemalloc_peak_mb": round(peak_traced_bytes / (1024 * 1024), 2),
            "process_peak_rss_mb": round(peak_rss_bytes / (1024 * 1024), 2),
        },
        "execution_devices_observed": dict(device_counts),
        "routing_confusion_matrix": {k: dict(v) for k, v in confusion.items()},
        "per_archetype": per_archetype,
        "pages": page_results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Evaluate AP-0086 routing accuracy, CER, WER, latency, and memory."
    )
    parser.add_argument(
        "--dataset",
        type=pathlib.Path,
        default=pathlib.Path("sample_data"),
        help="Dataset directory containing manifest.json",
    )
    parser.add_argument(
        "--output",
        type=pathlib.Path,
        default=None,
        help="Optional output path for JSON evaluation report",
    )
    parser.add_argument(
        "--provider",
        choices=("paddle", "rapidocr", "mock"),
        default=None,
        help="Override OCR_PROVIDER (defaults to env or rapidocr)",
    )
    parser.add_argument(
        "--use-gpu",
        action="store_true",
        help="Enable OCR_USE_GPU=true",
    )
    args = parser.parse_args()

    report = evaluate_dataset(
        args.dataset,
        ocr_provider_name=args.provider,
        use_gpu=True if args.use_gpu else None,
    )

    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print("=== AP-0086 Accuracy Evaluation Summary ===")
    print(f"Provider          : {report['ocr_provider']} (gpu={report['ocr_use_gpu']})")
    print(f"Pages evaluated   : {report['total_pages']}")
    print(f"Routing accuracy  : {report['routing_accuracy'] * 100:.2f}%")
    print(f"Overall CER       : {report['overall_cer'] * 100:.2f}%")
    print(f"Overall WER       : {report['overall_wer'] * 100:.2f}%")
    print(
        f"Latency (ms)      : P50={report['latency_ms']['p50']} "
        f"P95={report['latency_ms']['p95']} Max={report['latency_ms']['max']}"
    )
    print(
        f"Memory (MB)       : tracemalloc_peak={report['memory']['tracemalloc_peak_mb']} "
        f"rss_peak={report['memory']['process_peak_rss_mb']}"
    )
    print(f"Devices observed  : {report['execution_devices_observed']}")
    for arch, stats in report["per_archetype"].items():
        print(
            f"  - {arch:22s}: pages={stats['pages']} "
            f"route_acc={stats['routing_accuracy'] * 100:.1f}% "
            f"cer={stats['cer'] * 100:.2f}% wer={stats['wer'] * 100:.2f}%"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
