from __future__ import annotations

import cv2
import numpy as np

_CONTRAST_STD_THRESHOLD = 35.0
_MIN_SKEW_DEG = 1.0
_MAX_SKEW_DEG = 15.0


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
        return png_bytes, {"preprocessed": False, "skew_deg": 0.0, "contrast_std": 0.0}

    arr = np.frombuffer(png_bytes, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None or img.size == 0:
        return png_bytes, {"preprocessed": False, "skew_deg": 0.0, "contrast_std": 0.0}

    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    contrast_std = float(np.std(gray))
    skew_deg = _estimate_skew_deg(gray)

    needs_contrast = contrast_std < _CONTRAST_STD_THRESHOLD and int(np.ptp(gray)) > 0
    needs_deskew = _MIN_SKEW_DEG < abs(skew_deg) <= _MAX_SKEW_DEG

    diagnostics = {
        "preprocessed": bool(needs_contrast or needs_deskew),
        "skew_deg": skew_deg,
        "contrast_std": round(contrast_std, 4),
    }

    if not diagnostics["preprocessed"]:
        return png_bytes, diagnostics

    out = img
    if needs_contrast:
        out = _apply_light_contrast(out)
    if needs_deskew:
        out = _apply_deskew(out, skew_deg)

    ok, encoded = cv2.imencode(".png", out)
    if not ok:
        return png_bytes, {
            "preprocessed": False,
            "skew_deg": skew_deg,
            "contrast_std": round(contrast_std, 4),
        }

    return encoded.tobytes(), diagnostics
