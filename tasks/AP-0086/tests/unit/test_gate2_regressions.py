from __future__ import annotations

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_gpu_worker_bootstrap_uses_lf_line_endings() -> None:
    """Mode B Linux bash script must not contain CRLF (\\r\\n) line endings."""
    script_path = PROJECT_ROOT / "scripts" / "gpu_worker_bootstrap.sh"
    raw = script_path.read_bytes()
    assert b"\r\n" not in raw, (
        "scripts/gpu_worker_bootstrap.sh contains CRLF line endings, "
        "which breaks bash execution on Linux CUDA hosts"
    )


def test_benchmark_gpu_batches_refuses_non_gpu_by_default() -> None:
    """Rule 5 & Rule 17: GPU batch benchmark must refuse CPU/mock unless opted in."""
    import pytest

    from scripts.benchmark_gpu_batches import benchmark_batches

    with pytest.raises(RuntimeError, match="Refusing non-GPU benchmark run"):
        benchmark_batches(
            dataset_dir=PROJECT_ROOT / "sample_data",
            batch_sizes=[1],
            provider_name="mock",
            use_gpu=False,
            allow_non_gpu=False,
            max_pages=2,
        )

    dry = benchmark_batches(
        dataset_dir=PROJECT_ROOT / "sample_data",
        batch_sizes=[1, 2],
        provider_name="mock",
        use_gpu=False,
        allow_non_gpu=True,
        max_pages=2,
    )
    assert dry["is_genuine_gpu"] is False
    assert dry["observed_execution_device"] == "mock"
    assert [b["batch_size"] for b in dry["batches"]] == [1, 2]
