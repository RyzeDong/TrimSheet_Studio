# -*- coding: utf-8 -*-
"""Pure-Python texture period, cycle phase, and cut breakpoint math (zero Blender dependencies)."""

import math


def get_face_cut_period(
    region,
    axis,
    keep_uv_in_01=True,
    strip_scale_mode="KEEP_ASPECT",
    face_len_u=None,
    face_len_v=None,
):
    """
    Return the physical tiling period (in meters) along `axis` ('U' or 'V') if this region
    requires auto-slicing along that axis; otherwise return None (no slicing needed).
    When `keep_uv_in_01=True` (default), even full-width strips slice & fold cleanly inside [0, 1]!
    """
    if region is None:
        return None
    tile_mode = region.get("tile_mode", "TILE_U")
    phys_w, phys_h = region.get("physical_size_m", [1.0, 1.0])
    pw = max(0.01, float(phys_w))
    ph = max(0.01, float(phys_h))

    if axis == "U":
        if tile_mode in ("TILE_U", "TILE_UV"):
            if keep_uv_in_01 or not region.get("full_span_u", False):
                if (
                    strip_scale_mode == "KEEP_ASPECT"
                    and tile_mode == "TILE_U"
                    and face_len_v is not None
                    and face_len_v > 1e-4
                ):
                    return max(0.01, pw * (float(face_len_v) / ph))
                return pw
    elif axis == "V":
        if tile_mode in ("TILE_V", "TILE_UV"):
            if keep_uv_in_01 or not region.get("full_span_v", False):
                if (
                    strip_scale_mode == "KEEP_ASPECT"
                    and tile_mode == "TILE_V"
                    and face_len_u is not None
                    and face_len_u > 1e-4
                ):
                    return max(0.01, ph * (float(face_len_u) / pw))
                return ph
    return None


def cycle(length, period, mode, anchor, offset=None):
    """Return starting phase and number of cycles, in texture-period units."""
    if not period:
        return 0.0, 1.0
    n = length / period
    if not math.isfinite(n) or n > 8192:
        raise ValueError("切线数超出安全范围，请检查模型单位和区块尺寸")
    if offset is not None:
        return offset / period, n
    if mode != "STRICT_CROP":
        counts = {
            "FIT_CEIL": math.ceil(n - 1e-6),
            "FIT_FLOOR": math.floor(n + 1e-6),
            "FIT_NEAREST": round(n),
        }
        if mode not in counts:
            raise ValueError(f"无效的铺不整处理方式: {mode}")
        return 0.0, max(1, counts[mode])
    rem = n - math.floor(n)
    if rem < 1e-6 or 1.0 - rem < 1e-6:
        return 0.0, n
    if anchor == "CENTER":
        return ((1.0 - n) / 2.0 if n < 1.0 else -rem / 2.0), n
    return (1.0 - rem if anchor == "END" else 0.0), n


def phase(span, a, b):
    start, count = span
    p, q = start + count * a, start + count * b
    idx = math.floor((p + q) / 2.0)
    if min(p, q) < idx - 1e-4 or max(p, q) > idx + 1.0001:
        raise ValueError("区块折回位置与切线不一致")
    return max(0.0, min(1.0, p - idx)), max(0.0, min(1.0, q - idx)), idx


def breakpoints(span):
    start, count = span
    if abs(count) < 1e-12:
        return []
    lo, hi = sorted((start, start + count))
    return [
        (k - start) / count
        for k in range(math.floor(lo) + 1, math.ceil(hi))
        if lo + 1e-6 < k < hi - 1e-6
    ]


def sampling_spans(reg, fr, mode, anchor, keep, scale, run_offset=None):
    """Share the physical sampling interval between assignment, preview and final mapping."""
    rules = reg.get("rules", {}) if reg else {}
    spans = []
    # A shortened rigid trim crops from the bottom of its artwork at native density.
    # A taller request cannot fit without distortion and must remain diagnosable.
    phys_h = max(1e-6, float(reg["physical_size_m"][1])) if reg else 1.0
    crop_height = (
        rules.get("fixed_height")
        and mode == "STRICT_CROP"
        and fr["len_v"] < phys_h - 1e-5
    )
    if crop_height:
        scale = "STRICT_TD"
    for axis in "UV":
        if crop_height and axis == "V":
            spans.append((0.0, fr["len_v"] / phys_h))
            continue
        offset = run_offset if axis == "U" else None
        period = get_face_cut_period(
            reg, axis, keep or offset is not None, scale, fr["len_u"], fr["len_v"]
        )
        if offset is not None and not period:
            raise ValueError("连续铺设要求区块允许横向平铺")
        length = fr["len_" + axis.lower()]
        spans.append(cycle(length, period, mode, anchor, offset))
    return spans


def snap_tile_count(length, period, crop_mode="FIT_NEAREST"):
    """Compute positive integer tile count for continuous panel resizing."""
    p = max(1e-6, float(period))
    n = float(length) / p
    if not math.isfinite(n) or n > 8192:
        raise ValueError("切线数超出安全范围，请检查模型单位和区块尺寸")
    if crop_mode == "FIT_CEIL":
        count = math.ceil(n - 1e-6)
    elif crop_mode == "FIT_FLOOR":
        count = math.floor(n + 1e-6)
    elif crop_mode in ("FIT_NEAREST", "STRICT_CROP"):
        count = round(n)
    else:
        raise ValueError(f"无效的铺不整处理方式: {crop_mode}")
    return max(1, int(count))


def compute_target_panel_size(
    reg,
    len_u,
    len_v,
    resize_mode="NONE",
    crop_mode="FIT_NEAREST",
    strip_scale_mode="KEEP_ASPECT",
):
    """
    Compute target physical (width_u, height_v) in meters for an independent panel.

    - NONE: keep original (len_u, len_v)
    - SINGLE: match 1x region physical size (W, H) for every tile_mode (0 cuts)
    - CONTINUOUS: match exact region size on non-tiling axis and integer tile periods on tiling axis(es)
      * FIT_LOCKED -> (W, H)
      * TILE_U     -> (k * period_u, fixed_height_or_H)
      * TILE_V     -> (W, m * period_v)
      * TILE_UV    -> (k * W, m * H)
    """
    from ..schema.rules import height as rule_height, normalize_resize_mode

    mode = normalize_resize_mode(resize_mode)
    if reg is None or mode == "NONE":
        return float(len_u), float(len_v)

    pw, ph = reg.get("physical_size_m", [1.0, 1.0])
    w = float(pw)
    h = float(ph)
    if min(w, h) < 1e-6:
        return w, h

    if mode == "SINGLE":
        return w, h

    tile_mode = reg.get("tile_mode", "TILE_U")
    rules = reg.get("rules", {}) or {}
    eff_crop = rules.get("crop", crop_mode)

    if tile_mode == "FIT_LOCKED":
        return w, h
    if tile_mode == "TILE_U":
        target_v = float(rule_height(reg) or h)
        crop_height = (
            rules.get("fixed_height")
            and eff_crop == "STRICT_CROP"
            and target_v < h - 1e-5
        )
        eff_scale = "STRICT_TD" if crop_height else strip_scale_mode
        period_u = get_face_cut_period(reg, "U", True, eff_scale, len_u, target_v) or w
        k = snap_tile_count(len_u, period_u, eff_crop)
        return k * period_u, target_v
    if tile_mode == "TILE_V":
        target_u = w
        period_v = get_face_cut_period(reg, "V", True, strip_scale_mode, target_u, len_v) or h
        m = snap_tile_count(len_v, period_v, eff_crop)
        return target_u, m * period_v
    if tile_mode == "TILE_UV":
        k = snap_tile_count(len_u, w, eff_crop)
        m = snap_tile_count(len_v, h, eff_crop)
        if k * m > 1000000:
            raise ValueError("切线数量过大，请检查单位")
        return k * w, m * h
    return w, h

