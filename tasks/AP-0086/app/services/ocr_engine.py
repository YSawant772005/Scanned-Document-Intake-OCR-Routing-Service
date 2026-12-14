from __future__ import annotations

import io
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from app.core.config import Settings
from app.core.exceptions import OCRExecutionError
from app.core.metrics import GPU_OOM_TOTAL

if TYPE_CHECKING:
    import numpy as np

ExecutionDevice = Literal["cuda:0", "cpu", "mock"]
ExtractionMethod = Literal["GPU_PADDLEOCR", "CPU_OCR_FALLBACK"]

T = TypeVar("T")


@dataclass(frozen=True)
class OCRPageOutput:
    text: str
    segments: list[dict[str, Any]]
    confidence_score: float
    execution_device: ExecutionDevice
    extraction_method: ExtractionMethod
    duration_ms: int


class OCRProvider(ABC):
    @property
    @abstractmethod
    def execution_device(self) -> ExecutionDevice:
        """Return explicit execution device identifier."""

    @abstractmethod
    def run_batch(self, images: list[bytes]) -> list[OCRPageOutput]:
        """Run OCR over a batch of encoded image bytes."""


def _is_cuda_available() -> bool:
    try:
        import paddle

        return bool(
            paddle.device.is_compiled_with_cuda() and paddle.device.cuda.device_count() > 0
        )
    except Exception:
        return False


def _is_oom_error(exc: BaseException) -> bool:
    if not isinstance(exc, RuntimeError | MemoryError):
        return False
    msg = str(exc).lower()
    return "out of memory" in msg or "cuda" in msg


def _run_with_oom_halving(
    items: list[T],
    run_chunk: Callable[[list[T]], list[OCRPageOutput]],
) -> list[OCRPageOutput]:
    try:
        return run_chunk(items)
    except OCRExecutionError:
        raise
    except (RuntimeError, MemoryError) as exc:
        if not _is_oom_error(exc):
            raise OCRExecutionError(f"OCR execution failed: {exc}") from exc
        if len(items) <= 1:
            GPU_OOM_TOTAL.labels(outcome="single_image_failed").inc()
            raise OCRExecutionError(f"OCR out of memory on single image: {exc}") from exc
        GPU_OOM_TOTAL.labels(outcome="batch_halved").inc()
        mid = len(items) // 2
        return _run_with_oom_halving(items[:mid], run_chunk) + _run_with_oom_halving(
            items[mid:], run_chunk
        )
    except Exception as exc:
        raise OCRExecutionError(f"OCR execution failed: {exc}") from exc


def _decode_image_bytes(image_bytes: bytes) -> np.ndarray:
    if not image_bytes:
        raise OCRExecutionError("Empty image bytes cannot be decoded for OCR")

    import numpy as np

    try:
        import cv2

        arr = np.frombuffer(image_bytes, dtype=np.uint8)
        decoded = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if decoded is not None:
            return decoded
    except ImportError:
        pass
    except Exception as exc:
        raise OCRExecutionError(f"Failed to decode image with OpenCV: {exc}") from exc

    try:
        from PIL import Image

        with Image.open(io.BytesIO(image_bytes)) as img:
            rgb = img.convert("RGB")
            return np.asarray(rgb, dtype=np.uint8)[:, :, ::-1].copy()
    except Exception as exc:
        raise OCRExecutionError(f"Failed to decode image bytes: {exc}") from exc


def _quad_to_bbox(raw_box: Any) -> list[float]:
    if (
        isinstance(raw_box, list | tuple)
        and len(raw_box) == 4
        and all(isinstance(v, int | float) for v in raw_box)
    ):
        return [float(raw_box[0]), float(raw_box[1]), float(raw_box[2]), float(raw_box[3])]

    xs = [float(pt[0]) for pt in raw_box]
    ys = [float(pt[1]) for pt in raw_box]
    return [min(xs), min(ys), max(xs), max(ys)]


def _seg_geom(seg: dict[str, Any]) -> tuple[float, float, float, float, float]:
    bbox = seg.get("bbox")
    if not isinstance(bbox, list | tuple) or len(bbox) != 4:
        return 0.0, 0.0, 0.0, 0.0, 1.0
    x0, y0, x1, y1 = (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))
    height = max(1.0, y1 - y0)
    y_center = 0.5 * (y0 + y1)
    return x0, x1, y_center, y0, height


def _sort_and_format_ocr_segments(
    segments: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], str]:
    """Group OCR boxes into horizontal y-bands and sort left-to-right per row."""
    if not segments:
        return [], ""

    ordered = sorted(
        segments,
        key=lambda seg: (_seg_geom(seg)[2], _seg_geom(seg)[0]),
    )

    rows: list[list[dict[str, Any]]] = []
    row_centers: list[float] = []
    row_heights: list[float] = []

    for seg in ordered:
        _x0, _x1, cy, _y0, h = _seg_geom(seg)
        if not rows:
            rows.append([seg])
            row_centers.append(cy)
            row_heights.append(h)
            continue

        cur_center = row_centers[-1]
        cur_height = row_heights[-1]
        tol = max(cur_height, h) * 0.5
        if abs(cy - cur_center) <= tol:
            cur_row = rows[-1]
            cur_row.append(seg)
            n = len(cur_row)
            row_centers[-1] = ((cur_center * (n - 1)) + cy) / n
            row_heights[-1] = ((cur_height * (n - 1)) + h) / n
        else:
            rows.append([seg])
            row_centers.append(cy)
            row_heights.append(h)

    sorted_segments: list[dict[str, Any]] = []
    lines: list[str] = []
    for row in rows:
        row.sort(key=lambda seg: _seg_geom(seg)[0])
        sorted_segments.extend(row)
        parts: list[str] = []
        prev_x1: float | None = None
        prev_h = 12.0
        for seg in row:
            text_val = str(seg.get("text", "")).strip()
            if not text_val:
                continue
            x0, x1, _cy, _y0, h = _seg_geom(seg)
            if prev_x1 is not None:
                gap = x0 - prev_x1
                sep = "    " if gap > max(16.0, 0.8 * max(prev_h, h)) else " "
                parts.append(sep)
            parts.append(text_val)
            prev_x1 = max(prev_x1 or x1, x1)
            prev_h = h
        if parts:
            lines.append("".join(parts))

    return sorted_segments, "\n".join(lines)


def _build_page_output(
    segments: list[dict[str, Any]],
    *,
    execution_device: ExecutionDevice,
    extraction_method: ExtractionMethod,
    duration_ms: int,
) -> OCRPageOutput:
    ordered_segments, text = _sort_and_format_ocr_segments(segments)
    confidence = (
        round(sum(float(seg["confidence"]) for seg in ordered_segments) / len(ordered_segments), 6)
        if ordered_segments
        else 0.0
    )
    return OCRPageOutput(
        text=text,
        segments=ordered_segments,
        confidence_score=confidence,
        execution_device=execution_device,
        extraction_method=extraction_method,
        duration_ms=max(0, int(duration_ms)),
    )


def _normalize_paddle_page(raw_page: Any) -> list[dict[str, Any]]:
    if not raw_page:
        return []
    segments: list[dict[str, Any]] = []
    for item in raw_page:
        if not item or len(item) < 2:
            continue
        raw_box = item[0]
        rec = item[1]
        if isinstance(rec, list | tuple) and len(rec) >= 2:
            raw_text, raw_conf = rec[0], rec[1]
        elif len(item) >= 3:
            raw_text, raw_conf = item[1], item[2]
        else:
            continue
        cleaned = str(raw_text).strip()
        if not cleaned:
            continue
        segments.append(
            {
                "text": cleaned,
                "bbox": _quad_to_bbox(raw_box),
                "confidence": float(raw_conf),
                "source": "ocr",
            }
        )
    return segments


def _normalize_rapid_page(raw_page: Any) -> list[dict[str, Any]]:
    if not raw_page:
        return []
    segments: list[dict[str, Any]] = []
    for item in raw_page:
        if not item or len(item) < 3:
            continue
        raw_box, raw_text, raw_conf = item[0], item[1], item[2]
        cleaned = str(raw_text).strip()
        if not cleaned:
            continue
        segments.append(
            {
                "text": cleaned,
                "bbox": _quad_to_bbox(raw_box),
                "confidence": float(raw_conf),
                "source": "ocr",
            }
        )
    return segments


class PaddleOCRProvider(OCRProvider):
    def __init__(self, use_gpu: bool, lang: str = "en") -> None:
        self.lang = lang
        self._cuda_active = bool(use_gpu and _is_cuda_available())
        self._device: Literal["cuda:0", "cpu"] = "cuda:0" if self._cuda_active else "cpu"
        self._method: ExtractionMethod = (
            "GPU_PADDLEOCR" if self._cuda_active else "CPU_OCR_FALLBACK"
        )
        try:
            from paddleocr import PaddleOCR
        except ImportError as exc:
            raise OCRExecutionError(f"paddleocr is not installed: {exc}") from exc

        self._engine = PaddleOCR(
            use_angle_cls=True,
            lang=self.lang,
            use_gpu=self._cuda_active,
            show_log=False,
        )

    @property
    def execution_device(self) -> Literal["cuda:0", "cpu"]:
        return self._device

    def run_batch(self, images: list[bytes]) -> list[OCRPageOutput]:
        if not images:
            return []
        decoded = [_decode_image_bytes(img_bytes) for img_bytes in images]

        def _run_chunk(chunk: list[np.ndarray]) -> list[OCRPageOutput]:
            start = time.perf_counter()
            if len(chunk) == 1:
                raw_results = self._engine.ocr(chunk[0], cls=True)
                page_entries = raw_results if isinstance(raw_results, list) else [raw_results]
                if len(page_entries) > 1:
                    page_entries = [page_entries]
            else:
                raw_results = self._engine.ocr(chunk, cls=True)
                page_entries = list(raw_results or [])

            elapsed_ms = max(0, int((time.perf_counter() - start) * 1000))
            per_page_ms = elapsed_ms // len(chunk)
            outputs: list[OCRPageOutput] = []
            for idx in range(len(chunk)):
                raw_page = page_entries[idx] if idx < len(page_entries) else None
                segments = _normalize_paddle_page(raw_page)
                outputs.append(
                    _build_page_output(
                        segments,
                        execution_device=self._device,
                        extraction_method=self._method,
                        duration_ms=per_page_ms,
                    )
                )
            return outputs

        return _run_with_oom_halving(decoded, _run_chunk)


class RapidOCRProvider(OCRProvider):
    def __init__(self) -> None:
        self._engine: Any = None
        self._lock = threading.Lock()

    @property
    def execution_device(self) -> Literal["cpu"]:
        return "cpu"

    def _get_engine(self) -> Any:
        if self._engine is None:
            with self._lock:
                if self._engine is None:
                    try:
                        from rapidocr_onnxruntime import RapidOCR
                    except ImportError as exc:
                        raise OCRExecutionError(
                            f"rapidocr_onnxruntime is not installed: {exc}"
                        ) from exc
                    self._engine = RapidOCR()
        return self._engine

    def run_batch(self, images: list[bytes]) -> list[OCRPageOutput]:
        if not images:
            return []
        engine = self._get_engine()
        outputs: list[OCRPageOutput] = []
        for img_bytes in images:
            start = time.perf_counter()
            decoded = _decode_image_bytes(img_bytes)
            try:
                raw_result, _elapse = engine(decoded)
            except Exception as exc:
                raise OCRExecutionError(f"RapidOCR execution failed: {exc}") from exc
            duration_ms = max(0, int((time.perf_counter() - start) * 1000))
            segments = _normalize_rapid_page(raw_result)
            outputs.append(
                _build_page_output(
                    segments,
                    execution_device="cpu",
                    extraction_method="CPU_OCR_FALLBACK",
                    duration_ms=duration_ms,
                )
            )
        return outputs


class MockOCRProvider(OCRProvider):
    def __init__(
        self,
        canned_text: str = "MOCK OCR TEXT",
        confidence: float = 0.99,
        fail_on_indices: set[int] | None = None,
        oom_once_on_batch_gt: int | None = None,
    ) -> None:
        self.canned_text = canned_text
        self.confidence = float(confidence)
        self.fail_on_indices = set(fail_on_indices) if fail_on_indices else set()
        self.oom_once_on_batch_gt = oom_once_on_batch_gt
        self._oom_triggered = False

    @property
    def execution_device(self) -> Literal["mock"]:
        return "mock"

    def run_batch(self, images: list[bytes]) -> list[OCRPageOutput]:
        if not images:
            return []
        indexed_items = list(enumerate(images))

        def _run_chunk(chunk: list[tuple[int, bytes]]) -> list[OCRPageOutput]:
            if (
                self.oom_once_on_batch_gt is not None
                and not self._oom_triggered
                and len(chunk) > self.oom_once_on_batch_gt
            ):
                self._oom_triggered = True
                raise RuntimeError("CUDA out of memory (simulated)")

            outputs: list[OCRPageOutput] = []
            for idx, _img_bytes in chunk:
                if idx in self.fail_on_indices:
                    raise OCRExecutionError(f"Mock OCR failure on index {idx}")
                segments = (
                    [
                        {
                            "text": self.canned_text,
                            "bbox": [0.0, 0.0, 100.0, 20.0],
                            "confidence": self.confidence,
                            "source": "ocr",
                        }
                    ]
                    if self.canned_text
                    else []
                )
                outputs.append(
                    _build_page_output(
                        segments,
                        execution_device="mock",
                        extraction_method="CPU_OCR_FALLBACK",
                        duration_ms=1,
                    )
                )
            return outputs

        return _run_with_oom_halving(indexed_items, _run_chunk)


_provider_lock = threading.Lock()
_cached_key: tuple[str, bool, str] | None = None
_cached_provider: OCRProvider | None = None


def get_ocr_provider(settings: Settings) -> OCRProvider:
    global _cached_key, _cached_provider
    key = (settings.OCR_PROVIDER, settings.OCR_USE_GPU, settings.OCR_LANG)
    with _provider_lock:
        if _cached_provider is not None and _cached_key == key:
            return _cached_provider

        if settings.OCR_PROVIDER == "paddle":
            provider: OCRProvider = PaddleOCRProvider(
                use_gpu=settings.OCR_USE_GPU,
                lang=settings.OCR_LANG,
            )
        elif settings.OCR_PROVIDER == "rapidocr":
            provider = RapidOCRProvider()
        elif settings.OCR_PROVIDER == "mock":
            provider = MockOCRProvider()
        else:
            raise OCRExecutionError(f"Unsupported OCR provider: {settings.OCR_PROVIDER}")

        _cached_key = key
        _cached_provider = provider
        return provider


def reset_ocr_provider() -> None:
    global _cached_key, _cached_provider
    with _provider_lock:
        _cached_key = None
        _cached_provider = None
