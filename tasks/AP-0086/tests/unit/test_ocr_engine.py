from __future__ import annotations

import ast
import pathlib
import sys
import types

import pytest

from app.core.config import Settings
from app.core.exceptions import OCRExecutionError
from app.core.metrics import GPU_OOM_TOTAL
from app.services.ocr_engine import (
    MockOCRProvider,
    PaddleOCRProvider,
    RapidOCRProvider,
    get_ocr_provider,
)
from tests.conftest import make_text_png_bytes

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_mock_ocr_provider_oom_batch_halving_and_single_fail() -> None:
    halved_before = GPU_OOM_TOTAL.labels(outcome="batch_halved")._value.get()
    single_fail_before = GPU_OOM_TOTAL.labels(outcome="single_image_failed")._value.get()

    provider = MockOCRProvider(canned_text="LINE A", confidence=0.98, oom_once_on_batch_gt=2)
    assert provider.execution_device == "mock"
    outputs = provider.run_batch([b"img1", b"img2", b"img3", b"img4"])
    assert len(outputs) == 4
    assert all(out.execution_device == "mock" for out in outputs)
    assert all(out.extraction_method == "CPU_OCR_FALLBACK" for out in outputs)
    assert GPU_OOM_TOTAL.labels(outcome="batch_halved")._value.get() == halved_before + 1

    # Single-image OOM raises OCRExecutionError
    single_oom = MockOCRProvider(oom_once_on_batch_gt=0)
    with pytest.raises(OCRExecutionError, match="out of memory on single image"):
        single_oom.run_batch([b"only-one"])
    assert (
        GPU_OOM_TOTAL.labels(outcome="single_image_failed")._value.get()
        == single_fail_before + 1
    )

    # fail_on_indices raises OCRExecutionError
    failing = MockOCRProvider(fail_on_indices={1})
    with pytest.raises(OCRExecutionError, match="index 1"):
        failing.run_batch([b"a", b"b"])


def test_rapidocr_provider_mocked(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeRapidOCR:
        def __call__(self, _img):
            raw = [
                ([[10, 20], [120, 20], [120, 45], [10, 45]], "RAPID TEXT", 0.93),
            ]
            return raw, [0.01]

    fake_mod = types.ModuleType("rapidocr_onnxruntime")
    fake_mod.RapidOCR = FakeRapidOCR  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", fake_mod)

    provider = RapidOCRProvider()
    assert provider.execution_device == "cpu"
    png = make_text_png_bytes()
    outputs = provider.run_batch([png])
    assert len(outputs) == 1
    assert outputs[0].text == "RAPID TEXT"
    assert outputs[0].execution_device == "cpu"
    assert outputs[0].extraction_method == "CPU_OCR_FALLBACK"


def test_paddleocr_provider_mocked_devices_and_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakePaddleOCR:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def ocr(self, data, cls=True):
            if isinstance(data, list):
                return [
                    [([[0, 0], [10, 0], [10, 10], [0, 10]], ("PAGE", 0.95))]
                    for _ in data
                ]
            return [[([[0, 0], [10, 0], [10, 10], [0, 10]], ("SINGLE", 0.91))]]

    fake_paddleocr_mod = types.ModuleType("paddleocr")
    fake_paddleocr_mod.PaddleOCR = FakePaddleOCR  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "paddleocr", fake_paddleocr_mod)

    # Case 1: CUDA available and use_gpu=True -> cuda:0 / GPU_PADDLEOCR
    monkeypatch.setattr("app.services.ocr_engine._is_cuda_available", lambda: True)
    gpu_provider = PaddleOCRProvider(use_gpu=True, lang="en")
    assert gpu_provider.execution_device == "cuda:0"
    png = make_text_png_bytes()
    res_gpu = gpu_provider.run_batch([png, png])
    assert len(res_gpu) == 2
    assert res_gpu[0].execution_device == "cuda:0"
    assert res_gpu[0].extraction_method == "GPU_PADDLEOCR"

    # Case 2: CUDA unavailable -> cpu / CPU_OCR_FALLBACK
    monkeypatch.setattr("app.services.ocr_engine._is_cuda_available", lambda: False)
    cpu_provider = PaddleOCRProvider(use_gpu=True, lang="en")
    assert cpu_provider.execution_device == "cpu"
    res_cpu = cpu_provider.run_batch([png])
    assert res_cpu[0].execution_device == "cpu"
    assert res_cpu[0].extraction_method == "CPU_OCR_FALLBACK"

    # Singleton factory test
    s = Settings(OCR_PROVIDER="mock", OCR_USE_GPU=False)
    p1 = get_ocr_provider(s)
    p2 = get_ocr_provider(s)
    assert p1 is p2


def test_rule4_gpu_worker_zero_db_or_storage_imports() -> None:
    tasks_gpu_path = PROJECT_ROOT / "app" / "workers" / "tasks_gpu.py"
    tree = ast.parse(tasks_gpu_path.read_text(encoding="utf-8"))
    imported_modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module)

    forbidden_prefixes = (
        "app.database",
        "app.storage",
        "sqlalchemy",
        "psycopg",
        "asyncpg",
        "boto3",
    )
    for mod in imported_modules:
        assert not mod.startswith(forbidden_prefixes), (
            f"Rule 4 violation: tasks_gpu.py imports forbidden module {mod!r}"
        )

    req_gpu = (PROJECT_ROOT / "requirements-gpu.txt").read_text(encoding="utf-8").lower()
    for pkg in ("sqlalchemy", "psycopg", "asyncpg", "boto3", "alembic"):
        assert pkg not in req_gpu, f"Rule 4 violation: {pkg} found in requirements-gpu.txt"


def test_row_aware_ocr_segment_ordering() -> None:
    from app.services.ocr_engine import _build_page_output

    # Shuffled table / multi-column segments across 2 horizontal rows
    raw_segments = [
        {"text": "4850.00", "bbox": [450.0, 102.0, 540.0, 124.0], "confidence": 0.98},
        {"text": "Item 202", "bbox": [60.0, 150.0, 160.0, 172.0], "confidence": 0.97},
        {"text": "Item 101", "bbox": [60.0, 100.0, 160.0, 122.0], "confidence": 0.99},
        {"text": "Freight", "bbox": [168.0, 101.0, 240.0, 123.0], "confidence": 0.96},
        {"text": "1200.00", "bbox": [450.0, 151.0, 540.0, 173.0], "confidence": 0.95},
    ]
    out = _build_page_output(
        raw_segments,
        execution_device="cpu",
        extraction_method="CPU_OCR_FALLBACK",
        duration_ms=12,
    )
    lines = out.text.splitlines()
    assert lines == [
        "Item 101 Freight    4850.00",
        "Item 202    1200.00",
    ]
    assert [s["text"] for s in out.segments] == [
        "Item 101",
        "Freight",
        "4850.00",
        "Item 202",
        "1200.00",
    ]
