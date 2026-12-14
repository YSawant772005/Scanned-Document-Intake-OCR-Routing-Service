from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import time
from typing import Any

import fitz
import psutil

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.config import clear_settings_cache, get_settings  # noqa: E402
from app.services.cpu_extractor import render_page_to_png  # noqa: E402
from app.services.ocr_engine import get_ocr_provider, reset_ocr_provider  # noqa: E402
from app.services.pdf_inspector import inspect_pdf  # noqa: E402


def _read_gpu_vram_mb() -> dict[str, Any] | None:
    try:
        import pynvml

        pynvml.nvmlInit()
        try:
            if pynvml.nvmlDeviceGetCount() <= 0:
                return None
            handle = pynvml.nvmlDeviceGetHandleByIndex(0)
            name = pynvml.nvmlDeviceGetName(handle)
            if isinstance(name, bytes):
                name = name.decode("utf-8", errors="replace")
            mem = pynvml.nvmlDeviceGetMemoryInfo(handle)
            util = pynvml.nvmlDeviceGetUtilizationRates(handle)
            return {
                "gpu_name": str(name),
                "vram_used_mb": round(mem.used / (1024 * 1024), 2),
                "vram_total_mb": round(mem.total / (1024 * 1024), 2),
                "gpu_util_percent": int(util.gpu),
            }
        finally:
            pynvml.nvmlShutdown()
    except Exception:
        return None


def _collect_scanned_pngs(
    dataset_dir: pathlib.Path, dpi: int, max_pixels: int, limit: int
) -> list[bytes]:
    manifest_path = dataset_dir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"manifest.json not found in {dataset_dir}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    settings = get_settings()

    images: list[bytes] = []
    docs_cache: dict[str, fitz.Document] = {}
    inspected_pdfs: set[str] = set()
    try:
        for entry in manifest["pages"]:
            rel_pdf = str(entry["pdf_path"])
            page_num = int(entry["page_number"])
            pdf_path = dataset_dir / rel_pdf
            if rel_pdf not in inspected_pdfs:
                insp = inspect_pdf(pdf_path, settings)
                inspected_pdfs.add(rel_pdf)
                docs_cache[rel_pdf] = fitz.open(pdf_path)
                sig_map = {s.page_number: s.classification for s in insp.pages}
                entry_cls = sig_map.get(page_num, entry.get("expected_classification", "SCANNED"))
            else:
                entry_cls = entry.get("expected_classification", "SCANNED")
            if entry_cls not in ("SCANNED", "UNCERTAIN"):
                continue
            png_bytes, _sha = render_page_to_png(docs_cache[rel_pdf], page_num, dpi, max_pixels)
            images.append(png_bytes)
            if len(images) >= limit:
                break
    finally:
        for doc in docs_cache.values():
            doc.close()
    return images


def benchmark_batches(
    *,
    dataset_dir: pathlib.Path,
    batch_sizes: list[int],
    provider_name: str,
    use_gpu: bool,
    allow_non_gpu: bool,
    max_pages: int,
) -> dict[str, Any]:
    os.environ["OCR_PROVIDER"] = provider_name
    os.environ["OCR_USE_GPU"] = "true" if use_gpu else "false"
    clear_settings_cache()
    reset_ocr_provider()
    settings = get_settings()

    provider = get_ocr_provider(settings)
    is_genuine_gpu = provider.execution_device.startswith("cuda")
    if not is_genuine_gpu and not allow_non_gpu:
        raise RuntimeError(
            f"Refusing non-GPU benchmark run (execution_device={provider.execution_device!r}). "
            "Run on a CUDA host for Mode B measurements or pass --allow-non-gpu."
        )

    images = _collect_scanned_pngs(
        dataset_dir,
        dpi=settings.DEFAULT_OCR_DPI,
        max_pixels=settings.MAX_RENDER_PIXELS,
        limit=max_pages,
    )
    if not images:
        raise RuntimeError(f"No SCANNED/UNCERTAIN pages found in {dataset_dir}")

    # Warm-up 1 image so model initialization is excluded from batch timing
    provider.run_batch(images[:1])

    proc = psutil.Process(os.getpid())
    results: list[dict[str, Any]] = []
    for batch_size in batch_sizes:
        bs = max(1, int(batch_size))
        vram_before = _read_gpu_vram_mb()
        t0 = time.perf_counter()
        processed = 0
        for idx in range(0, len(images), bs):
            chunk = images[idx : idx + bs]
            outs = provider.run_batch(chunk)
            processed += len(outs)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        vram_after = _read_gpu_vram_mb()
        results.append(
            {
                "batch_size": bs,
                "pages_processed": processed,
                "total_ms": round(elapsed_ms, 2),
                "ms_per_page": round(elapsed_ms / max(1, processed), 2),
                "pages_per_sec": round(processed / max(1e-6, elapsed_ms / 1000.0), 3),
                "process_rss_mb": round(proc.memory_info().rss / (1024 * 1024), 2),
                "vram_before": vram_before,
                "vram_after": vram_after,
            }
        )

    return {
        "ocr_provider": provider_name,
        "requested_use_gpu": use_gpu,
        "observed_execution_device": provider.execution_device,
        "is_genuine_gpu": is_genuine_gpu,
        "dpi": settings.DEFAULT_OCR_DPI,
        "sample_images_count": len(images),
        "batches": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Mode B GPU OCR batch-size benchmark (throughput, latency, and VRAM)."
    )
    parser.add_argument("--dataset", type=pathlib.Path, default=pathlib.Path("sample_data"))
    parser.add_argument("--batch-sizes", type=int, nargs="+", default=[1, 2, 4, 8])
    parser.add_argument("--provider", choices=("paddle", "rapidocr", "mock"), default="paddle")
    parser.add_argument("--use-gpu", action="store_true", default=True)
    parser.add_argument("--no-gpu", dest="use_gpu", action="store_false")
    parser.add_argument("--allow-non-gpu", action="store_true")
    parser.add_argument("--max-pages", type=int, default=8)
    parser.add_argument("--output", type=pathlib.Path, default=None)
    args = parser.parse_args()

    report = benchmark_batches(
        dataset_dir=args.dataset,
        batch_sizes=args.batch_sizes,
        provider_name=args.provider,
        use_gpu=args.use_gpu,
        allow_non_gpu=args.allow_non_gpu,
        max_pages=args.max_pages,
    )
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
