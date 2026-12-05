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
