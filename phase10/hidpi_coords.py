"""Pure-stdlib HiDPI (100%..250%) and multi-monitor coordinate normalization.

Safety guarantees:
- Pure geometry math only: zero Win32/COM calls, zero screen capture, zero
  input synthesis, and zero blind pixel clicking.
- Every output explicitly sets ``clickable=False``.
- Strictly rejects non-finite, boolean, non-positive, out-of-range DPI scales
  (outside [1.0, 2.5]), collapsed/inverted rectangles, and out-of-bounds
  points or rectangles relative to verified window bounds.
- Supports negative secondary monitor origins (e.g., ``left=-1920``).
"""

from __future__ import annotations

import math
from typing import Any

MIN_DPI_SCALE = 1.0
MAX_DPI_SCALE = 2.5
_CONTAIN_EPS = 1e-6


def _is_finite_real(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def validate_dpi_scale(dpi_scale: Any) -> float:
    """Validate a DPI scale factor strictly within [1.0, 2.5] (100%..250%)."""
    if not _is_finite_real(dpi_scale):
        raise ValueError(f"Invalid dpi_scale {dpi_scale!r}: must be a finite real number.")
    scale = float(dpi_scale)
    if scale < MIN_DPI_SCALE or scale > MAX_DPI_SCALE:
        raise ValueError(
            f"Invalid dpi_scale {scale!r}: must be within [{MIN_DPI_SCALE}, {MAX_DPI_SCALE}] (100%..250%)."
        )
    return scale


def _validate_rect(rect: Any, name: str = "rect") -> tuple[float, float, float, float]:
    if not isinstance(rect, (tuple, list)) or len(rect) != 4:
        raise ValueError(f"Invalid {name}: expected 4-tuple (left, top, right, bottom).")
    if not all(_is_finite_real(v) for v in rect):
        raise ValueError(f"Invalid {name}: all coordinates must be finite real numbers.")
    left, top, right, bottom = (float(v) for v in rect)
    if right <= left or bottom <= top:
        raise ValueError(f"Invalid {name}: collapsed or inverted bounds {rect!r}.")
    return (left, top, right, bottom)


def _validate_origin(origin: Any) -> tuple[float, float]:
    if not isinstance(origin, (tuple, list)) or len(origin) != 2:
        raise ValueError("Invalid monitor_origin: expected 2-tuple (origin_x, origin_y).")
    if not all(_is_finite_real(v) for v in origin):
        raise ValueError("Invalid monitor_origin: coordinates must be finite real numbers.")
    return (float(origin[0]), float(origin[1]))


def verify_monitor_point_in_window(
    x: Any,
    y: Any,
    window_bounds: Any,
    dpi_scale: Any = 1.0,
) -> tuple[bool, str | None]:
    """Verify that (x, y) is finite and contained within valid window_bounds."""
    try:
        validate_dpi_scale(dpi_scale)
        left, top, right, bottom = _validate_rect(window_bounds, "window_bounds")
    except ValueError as exc:
        return False, str(exc)
    if not (_is_finite_real(x) and _is_finite_real(y)):
        return False, "Point coordinates must be finite real numbers."
    fx, fy = float(x), float(y)
    if fx < left - _CONTAIN_EPS or fx > right + _CONTAIN_EPS or fy < top - _CONTAIN_EPS or fy > bottom + _CONTAIN_EPS:
        return False, "Point falls outside verified window bounds."
    return True, None


def normalize_monitor_rect(
    rect: Any,
    dpi_scale: Any = 1.0,
    *,
    window_bounds: Any = None,
    monitor_origin: Any = None,
) -> dict[str, Any]:
    """Normalize a monitor-space rectangle (supporting negative origins) with HiDPI scaling.

    Never clamps out-of-bounds rectangles and never marks results clickable.
    """
    scale = validate_dpi_scale(dpi_scale)
    left, top, right, bottom = _validate_rect(rect, "rect")
    width_px = right - left
    height_px = bottom - top

    normalized_to_window: tuple[float, float, float, float] | None = None
    verified_bounds: tuple[float, float, float, float] | None = None
    if window_bounds is not None:
        wl, wt, wr, wb = _validate_rect(window_bounds, "window_bounds")
        if (
            left < wl - _CONTAIN_EPS
            or top < wt - _CONTAIN_EPS
            or right > wr + _CONTAIN_EPS
            or bottom > wb + _CONTAIN_EPS
        ):
            raise ValueError("Rectangle falls outside verified window_bounds.")
        ww = wr - wl
        wh = wb - wt
        normalized_to_window = (
            min(1.0, max(0.0, (left - wl) / ww)),
            min(1.0, max(0.0, (top - wt) / wh)),
            min(1.0, max(0.0, (right - wl) / ww)),
            min(1.0, max(0.0, (bottom - wt) / wh)),
        )
        verified_bounds = (wl, wt, wr, wb)

    origin: tuple[float, float] | None = None
    monitor_relative_logical: tuple[float, float, float, float] | None = None
    if monitor_origin is not None:
        ox, oy = _validate_origin(monitor_origin)
        origin = (ox, oy)
        monitor_relative_logical = (
            (left - ox) / scale,
            (top - oy) / scale,
            (right - ox) / scale,
            (bottom - oy) / scale,
        )

    return {
        "physical": (left, top, right, bottom),
        "logical": (left / scale, top / scale, right / scale, bottom / scale),
        "width_px": width_px,
        "height_px": height_px,
        "width_logical": width_px / scale,
        "height_logical": height_px / scale,
        "dpi_scale": scale,
        "dpi_percent": round(scale * 100),
        "negative_origin": bool(left < 0.0 or top < 0.0),
        "window_bounds": verified_bounds,
        "normalized_to_window": normalized_to_window,
        "monitor_origin": origin,
        "monitor_relative_logical": monitor_relative_logical,
        "clickable": False,
    }


def dpi_scale_point(
    norm_x: Any,
    norm_y: Any,
    window_bounds: Any,
    dpi_scale: Any = 1.0,
    *,
    target_dpi_scale: Any = None,
    monitor_origin: Any = None,
) -> dict[str, Any]:
    """Map normalized [0, 1] coordinates into verified window bounds and DPI scale.

    Pure geometry calculation only (``clickable=False``). When ``monitor_origin``
    is supplied, ``target_dpi_point`` scales relative to that monitor origin so
    negative-origin secondary displays (e.g., ``left=-1920``) stay anchored.
    """
    scale = validate_dpi_scale(dpi_scale)
    tscale = validate_dpi_scale(target_dpi_scale) if target_dpi_scale is not None else None
    left, top, right, bottom = _validate_rect(window_bounds, "window_bounds")

    if not (_is_finite_real(norm_x) and _is_finite_real(norm_y)):
        raise ValueError("Normalized coordinates must be finite real numbers.")
    nx, ny = float(norm_x), float(norm_y)
    if not (0.0 <= nx <= 1.0 and 0.0 <= ny <= 1.0):
        raise ValueError(f"Normalized coordinates must be within [0.0, 1.0], got ({nx!r}, {ny!r}).")

    phys_x = left + nx * (right - left)
    phys_y = top + ny * (bottom - top)
    ok, reason = verify_monitor_point_in_window(phys_x, phys_y, (left, top, right, bottom), scale)
    if not ok:
        raise ValueError(reason or "Mapped point outside verified window bounds.")

    origin: tuple[float, float] | None = None
    target_dpi_point: tuple[float, float] | None = None
    if monitor_origin is not None:
        origin = _validate_origin(monitor_origin)
    if tscale is not None:
        ratio = tscale / scale
        if origin is not None:
            ox, oy = origin
            target_dpi_point = (ox + (phys_x - ox) * ratio, oy + (phys_y - oy) * ratio)
        else:
            target_dpi_point = (phys_x * ratio, phys_y * ratio)

    return {
        "physical": (phys_x, phys_y),
        "logical": (phys_x / scale, phys_y / scale),
        "target_dpi_point": target_dpi_point,
        "window_bounds": (left, top, right, bottom),
        "dpi_scale": scale,
        "target_dpi_scale": tscale,
        "monitor_origin": origin,
        "negative_origin": bool(left < 0.0 or top < 0.0),
        "clickable": False,
    }
