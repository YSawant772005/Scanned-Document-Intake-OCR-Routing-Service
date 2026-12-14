from __future__ import annotations

import cv2
import numpy as np

_CONTRAST_STD_THRESHOLD = 35.0
_MIN_SKEW_DEG = 1.0
_MAX_SKEW_DEG = 15.0
_COARSE_ROTATE_CODES = {
    90: cv2.ROTATE_90_CLOCKWISE,
    180: cv2.ROTATE_180,
    270: cv2.ROTATE_90_COUNTERCLOCKWISE,
}


def _line_alignment_asymmetry(bw: np.ndarray) -> tuple[float, float, int]:
    """Return (left_edge_std, right_edge_std, band_count) across horizontal text bands."""
    row_has_ink = bw.max(axis=1) > 0
    lefts: list[int] = []
    rights: list[int] = []
    in_band = False
    start_row = 0

    for idx, has_ink in enumerate(row_has_ink):
        if has_ink and not in_band:
            in_band = True
            start_row = idx
        elif not has_ink and in_band:
            in_band = False
            if idx - start_row >= 2:
                xs = np.where(bw[start_row:idx].max(axis=0) > 0)[0]
                if xs.size >= 4:
                    lefts.append(int(xs[0]))
                    rights.append(int(xs[-1]))

    if in_band and len(row_has_ink) - start_row >= 2:
        xs = np.where(bw[start_row:].max(axis=0) > 0)[0]
        if xs.size >= 4:
            lefts.append(int(xs[0]))
            rights.append(int(xs[-1]))

    if len(lefts) < 3:
        return 0.0, 0.0, len(lefts)

    return float(np.std(lefts)), float(np.std(rights)), len(lefts)


def _estimate_coarse_rotation_deg(gray: np.ndarray) -> int:
    """Detect coarse 90/180/270 clockwise correction needed to orient text upright."""
    h, w = gray.shape[:2]
    if h < 24 or w < 24 or int(np.ptp(gray)) < 5:
        return 0

    scale = min(1.0, 500.0 / max(h, w))
    small = cv2.resize(
        gray,
        (max(1, int(w * scale)), max(1, int(h * scale))),
        interpolation=cv2.INTER_AREA,
    )
    _, bw = cv2.threshold(small, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    if cv2.countNonZero(bw) < 20:
        return 0

    row_var = float(np.var(bw.sum(axis=1, dtype=np.float64)))
    col_var = float(np.var(bw.sum(axis=0, dtype=np.float64)))

    # Sideways scans have much higher column projection variance than row variance.
    if col_var > row_var * 1.25:
        best_deg = 270
        best_score = -1e18
        for deg in (270, 90):
            cand = cv2.rotate(bw, _COARSE_ROTATE_CODES[deg])
            ch, _cw = cand.shape
            left_std, right_std, bands = _line_alignment_asymmetry(cand)
            row_ink = cand.sum(axis=1, dtype=np.float64)
            total_ink = float(row_ink.sum()) or 1.0
            y_center = (
                float(np.dot(np.arange(ch, dtype=np.float64), row_ink) / total_ink)
                / max(1, ch)
            )
            # Prefer left-aligned starts (smaller left_std vs right_std) and top-weighted pages.
            align_score = (right_std - left_std) if bands >= 3 else 0.0
            top_bias = (0.5 - y_center) * 20.0
            score = align_score + top_bias
            if score > best_score:
                best_score = score
                best_deg = deg
        return best_deg

    # Already horizontal: only flip 180 deg when LTR margin asymmetry is clearly inverted.
    left_std, right_std, bands = _line_alignment_asymmetry(bw)
    if bands >= 3 and left_std > (right_std * 1.8 + 8.0):
        return 180

    return 0


def _estimate_skew_deg(gray: np.ndarray) -> float:
    h, w = gray.shape[:2]
    if h < 16 or w < 16 or int(np.ptp(gray)) < 5:
        return 0.0

    scale = min(1.0, 500.0 / max(h, w))
    small = cv2.resize(
        gray,
        (max(1, int(w * scale)), max(1, int(h * scale))),
        interpolation=cv2.INTER_AREA,
    )
    _, bw = cv2.threshold(small, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    if cv2.countNonZero(bw) < 20:
        return 0.0

    sh, sw = bw.shape
    center = (sw / 2.0, sh / 2.0)

    def _proj_variance(angle: float) -> float:
        mat = cv2.getRotationMatrix2D(center, angle, 1.0)
        rotated = cv2.warpAffine(bw, mat, (sw, sh), flags=cv2.INTER_NEAREST, borderValue=0)
        proj = rotated.sum(axis=1, dtype=np.float64)
        return float(np.var(proj))

    zero_var = _proj_variance(0.0)
    coarse_angles = np.arange(-18.0, 18.5, 1.0)
    best_angle = float(max(coarse_angles, key=_proj_variance))

    fine_angles = np.arange(
        max(-18.0, best_angle - 1.0),
        min(18.0, best_angle + 1.0) + 0.05,
        0.2,
    )
    best_angle = float(max(fine_angles, key=_proj_variance))
    best_var = _proj_variance(best_angle)

    if zero_var > 0.0 and best_var <= zero_var * 1.02:
        return 0.0
    if zero_var == 0.0 and best_var == 0.0:
        return 0.0

    skew_deg = -best_angle
    return round(0.0 if abs(skew_deg) < 0.05 else skew_deg, 2)


def _apply_light_contrast(img: np.ndarray) -> np.ndarray:
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
    l_ch, a_ch, b_ch = cv2.split(lab)
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    l_norm = clahe.apply(l_ch)
    merged = cv2.merge((l_norm, a_ch, b_ch))
    return cv2.cvtColor(merged, cv2.COLOR_LAB2BGR)


def _apply_deskew(img: np.ndarray, skew_deg: float) -> np.ndarray:
    h, w = img.shape[:2]
    center = (w / 2.0, h / 2.0)
    mat = cv2.getRotationMatrix2D(center, -skew_deg, 1.0)
    return cv2.warpAffine(
        img,
        mat,
        (w, h),
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_REPLICATE,
    )


def preprocess_image_if_needed(png_bytes: bytes, enabled: bool = True) -> tuple[bytes, dict]:
    if not enabled:
        return png_bytes, {
            "preprocessed": False,
            "coarse_rotation_deg": 0,
            "skew_deg": 0.0,
            "contrast_std": 0.0,
        }

    arr = np.frombuffer(png_bytes, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None or img.size == 0:
        return png_bytes, {
            "preprocessed": False,
            "coarse_rotation_deg": 0,
            "skew_deg": 0.0,
            "contrast_std": 0.0,
        }

    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    contrast_std = float(np.std(gray))
    coarse_rotation_deg = _estimate_coarse_rotation_deg(gray)

    work_img = img
    work_gray = gray
    if coarse_rotation_deg in _COARSE_ROTATE_CODES:
        work_img = cv2.rotate(img, _COARSE_ROTATE_CODES[coarse_rotation_deg])
        work_gray = cv2.rotate(gray, _COARSE_ROTATE_CODES[coarse_rotation_deg])

    skew_deg = _estimate_skew_deg(work_gray)

    needs_contrast = contrast_std < _CONTRAST_STD_THRESHOLD and int(np.ptp(work_gray)) > 0
    needs_coarse_rotate = coarse_rotation_deg != 0
    needs_deskew = _MIN_SKEW_DEG < abs(skew_deg) <= _MAX_SKEW_DEG

    diagnostics = {
        "preprocessed": bool(needs_contrast or needs_coarse_rotate or needs_deskew),
        "coarse_rotation_deg": coarse_rotation_deg,
        "skew_deg": skew_deg,
        "contrast_std": round(contrast_std, 4),
    }

    if not diagnostics["preprocessed"]:
        return png_bytes, diagnostics

    out = work_img
    if needs_contrast:
        out = _apply_light_contrast(out)
    if needs_deskew:
        out = _apply_deskew(out, skew_deg)

    ok, encoded = cv2.imencode(".png", out)
    if not ok:
        return png_bytes, {
            "preprocessed": False,
            "coarse_rotation_deg": 0,
            "skew_deg": skew_deg,
            "contrast_std": round(contrast_std, 4),
        }

    return encoded.tobytes(), diagnostics
