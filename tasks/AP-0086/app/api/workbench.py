from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException, status
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

router = APIRouter(tags=["workbench"])

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_STATIC_WORKBENCH = Path(__file__).resolve().parents[1] / "static" / "workbench.html"
_SAMPLE_DATA_DIR = _PROJECT_ROOT / "sample_data"


@router.get("/", include_in_schema=False)
async def root_redirect() -> RedirectResponse:
    return RedirectResponse(url="/workbench", status_code=status.HTTP_307_TEMPORARY_REDIRECT)


@router.get("/workbench", response_class=HTMLResponse, include_in_schema=False)
async def workbench_page() -> HTMLResponse:
    if not _STATIC_WORKBENCH.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workbench UI asset not found",
        )
    return HTMLResponse(content=_STATIC_WORKBENCH.read_text(encoding="utf-8"))


@router.get("/api/v1/workbench/samples")
async def list_sample_pdfs() -> dict[str, list[dict[str, object]]]:
    if not _SAMPLE_DATA_DIR.is_dir():
        return {"samples": []}
    items: list[dict[str, object]] = []
    for path in sorted(_SAMPLE_DATA_DIR.glob("*.pdf")):
        if path.is_file():
            items.append({"filename": path.name, "size_bytes": path.stat().st_size})
    return {"samples": items}


@router.get("/api/v1/workbench/samples/{filename}")
async def get_sample_pdf(filename: str) -> FileResponse:
    if "/" in filename or "\\" in filename or ".." in filename or not filename.endswith(".pdf"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid sample filename",
        )
    if not _SAMPLE_DATA_DIR.is_dir():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sample data unavailable")
    base = _SAMPLE_DATA_DIR.resolve()
    target = (base / filename).resolve()
    if target.parent != base or not target.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sample PDF not found")
    return FileResponse(path=target, media_type="application/pdf", filename=filename)
