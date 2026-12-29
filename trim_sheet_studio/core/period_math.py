# -*- coding: utf-8 -*-
"""Pure-Python texture period, cycle phase, and cut breakpoint math (zero Blender dependencies)."""

from fractions import Fraction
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


def cycle(length, period, mode, anchor, offset=None, phase_shift=0.0, lock_phase=False):
    """Return starting phase and number of cycles, in texture-period units."""
    if not period:
        return 0.0, 1.0
    n = length / period
    if not math.isfinite(n) or n > 8192:
        raise ValueError("切线数超出安全范围，请检查模型单位和区块尺寸")
    shift = float(phase_shift or 0.0)
    if offset is not None:
        return offset / period + shift, n
    if lock_phase:
        return shift, n
    if mode != "STRICT_CROP":
        counts = {
            "FIT_CEIL": math.ceil(n - 1e-6),
            "FIT_FLOOR": math.floor(n + 1e-6),
            "FIT_NEAREST": round(n),
        }
        if mode not in counts:
            raise ValueError(f"无效的铺不整处理方式: {mode}")
        return shift, max(1, counts[mode])
    rem = n - math.floor(n)
    if rem < 1e-6 or 1.0 - rem < 1e-6:
        return shift, n
    if anchor == "CENTER":
        base = ((1.0 - n) / 2.0 if n < 1.0 else -rem / 2.0)
    else:
        base = (1.0 - rem if anchor == "END" else 0.0)
    return base + shift, n


def phase(span, a, b):
    start, count = span
    p, q = start + count * a, start + count * b
    idx = math.floor((p + q) / 2.0)
    if min(p, q) < idx - 1e-4 or max(p, q) > idx + 1.0001:
        raise ValueError("区块折回位置与切线不一致")
    return max(0.0, min(1.0, p - idx)), max(0.0, min(1.0, q - idx)), idx


def uncut_phase(span):
    """Keep a sub-tile's density when it crosses a seam, fit at most one tile."""
    start, count = span
    low, high = sorted((start, start + count))
    cycle_index = math.floor(low + 1e-6)
    if high <= cycle_index + 1.000001:
        return phase(span, 0.0, 1.0)
    length = min(abs(count), 1.0)
    return (0.0, length, cycle_index) if count >= 0 else (length, 0.0, cycle_index)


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


def sampling_spans(
    reg,
    fr,
    mode,
    anchor,
    keep,
    scale,
    run_offset=None,
    *,
    phase_u=0.0,
    phase_v=0.0,
    phase_mode=0,
):
    """Share the physical sampling interval between assignment, preview and final mapping."""
    rules = reg.get("rules", {}) if reg else {}
    tile_mode = reg.get("tile_mode", "TILE_U") if reg else "TILE_U"
    spans = []
    # A shortened rigid trim crops from the bottom of its artwork at native density.
    # A taller request cannot fit without distortion and must remain diagnosable.
    phys_w = max(1e-6, float(reg["physical_size_m"][0])) if reg else 1.0
    phys_h = max(1e-6, float(reg["physical_size_m"][1])) if reg else 1.0
    miter = fr.get("miter")
    if miter and miter.get("axis") == "U":
        eff_u = float(miter["span_u"])
        eff_v = float(miter["perp_v"])
    elif miter and miter.get("axis") == "V":
        eff_u = float(miter["perp_u"])
        eff_v = float(miter["span_v"])
    else:
        eff_u = float(fr["len_u"])
        eff_v = float(fr["len_v"])

    pmode = int(phase_mode or 0)
    pu = float(phase_u or 0.0)
    pv = float(phase_v or 0.0)

    crop_height = (
        rules.get("fixed_height")
        and mode == "STRICT_CROP"
        and eff_v < phys_h - 1e-5
    )
    spatial_crop_v = (
        pmode == 2
        and tile_mode == "TILE_U"
        and (eff_v < phys_h - 1e-5 or abs(pv) > 1e-6)
        and eff_v <= phys_h + 1e-4
    )
    spatial_crop_u = (
        pmode == 2
        and tile_mode == "TILE_V"
        and (eff_u < phys_w - 1e-5 or abs(pu) > 1e-6)
        and eff_u <= phys_w + 1e-4
    )
    if crop_height or spatial_crop_v or spatial_crop_u:
        scale = "STRICT_TD"
    for axis in "UV":
        if axis == "V" and (crop_height or spatial_crop_v):
            v_start = max(0.0, min(1.0 - 1e-6, pv)) if spatial_crop_v else 0.0
            v_span = min(1.0 - v_start, eff_v / phys_h) if spatial_crop_v else (eff_v / phys_h)
            spans.append((v_start, max(1e-6, v_span)))
            continue
        if axis == "U" and spatial_crop_u:
            u_start = max(0.0, min(1.0 - 1e-6, pu))
            u_span = min(1.0 - u_start, eff_u / phys_w)
            spans.append((u_start, max(1e-6, u_span)))
            continue
        offset = run_offset if axis == "U" else None
        period = get_face_cut_period(
            reg, axis, keep or offset is not None, scale, eff_u, eff_v
        )
        if offset is not None and not period:
            raise ValueError("连续铺设要求区块允许横向平铺")
        length = eff_u if axis == "U" else eff_v
        axis_tiles = (axis == "U" and tile_mode in ("TILE_U", "TILE_UV")) or (
            axis == "V" and tile_mode in ("TILE_V", "TILE_UV")
        )
        shift = (pu if axis == "U" else pv) if (axis_tiles and pmode > 0) else 0.0
        lock = bool(axis_tiles and pmode == 2)
        spans.append(cycle(length, period, mode, anchor, offset, phase_shift=shift, lock_phase=lock))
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


def panel_axis_specs(
    reg,
    len_u,
    len_v,
    resize_mode="NONE",
    crop_mode="FIT_NEAREST",
    strip_scale_mode="KEEP_ASPECT",
    *,
    resolved_u=None,
    resolved_v=None,
):
    """
    Return per-axis resize specs `(spec_u, spec_v)` for a face.

    Each spec is a dict:
        target: target physical length (m) for this face alone
        is_tiling: True if this face tiles along this axis (flexible integer periods)
        period: tiling period (m) along this axis when `is_tiling` is True, else `target`
        crop: effective remainder crop mode for this face
    """
    from ..schema.rules import height as rule_height, normalize_resize_mode

    mode = normalize_resize_mode(resize_mode)
    if reg is None or mode == "NONE":
        return (
            {"target": float(len_u), "is_tiling": False, "period": float(len_u), "crop": crop_mode},
            {"target": float(len_v), "is_tiling": False, "period": float(len_v), "crop": crop_mode},
        )

    pw, ph = reg.get("physical_size_m", [1.0, 1.0])
    w = float(pw)
    h = float(ph)
    if min(w, h) < 1e-6:
        return (
            {"target": w, "is_tiling": False, "period": w, "crop": crop_mode},
            {"target": h, "is_tiling": False, "period": h, "crop": crop_mode},
        )

    tile_mode = reg.get("tile_mode", "TILE_U")
    rules = reg.get("rules", {}) or {}
    eff_crop = rules.get("crop", crop_mode)

    if tile_mode == "FIT_LOCKED":
        return (
            {"target": w, "is_tiling": False, "period": w, "crop": eff_crop},
            {"target": h, "is_tiling": False, "period": h, "crop": eff_crop},
        )

    if tile_mode == "TILE_U":
        target_v = h if mode == "SINGLE" else float(rule_height(reg) or h)
        ref_v = float(resolved_v) if resolved_v is not None else target_v
        crop_height = (
            rules.get("fixed_height")
            and eff_crop == "STRICT_CROP"
            and ref_v < h - 1e-5
        )
        eff_scale = "STRICT_TD" if crop_height else strip_scale_mode
        if mode == "SINGLE" and resolved_v is None:
            period_u = w
            target_u = w
        else:
            period_u = get_face_cut_period(reg, "U", True, eff_scale, len_u, ref_v) or w
            target_u = period_u if mode == "SINGLE" else snap_tile_count(len_u, period_u, eff_crop) * period_u
        return (
            {"target": target_u, "is_tiling": True, "period": period_u, "crop": eff_crop},
            {"target": target_v, "is_tiling": False, "period": target_v, "crop": eff_crop},
        )

    if tile_mode == "TILE_V":
        target_u = w
        ref_u = float(resolved_u) if resolved_u is not None else target_u
        if mode == "SINGLE" and resolved_u is None:
            period_v = h
            target_v = h
        else:
            period_v = get_face_cut_period(reg, "V", True, strip_scale_mode, ref_u, len_v) or h
            target_v = period_v if mode == "SINGLE" else snap_tile_count(len_v, period_v, eff_crop) * period_v
        return (
            {"target": target_u, "is_tiling": False, "period": target_u, "crop": eff_crop},
            {"target": target_v, "is_tiling": True, "period": period_v, "crop": eff_crop},
        )

    if tile_mode == "TILE_UV":
        if mode == "SINGLE":
            target_u, target_v = w, h
        else:
            k = snap_tile_count(len_u, w, eff_crop)
            m = snap_tile_count(len_v, h, eff_crop)
            if k * m > 1000000:
                raise ValueError("切线数量过大，请检查单位")
            target_u, target_v = k * w, m * h
        return (
            {"target": target_u, "is_tiling": True, "period": w, "crop": eff_crop},
            {"target": target_v, "is_tiling": True, "period": h, "crop": eff_crop},
        )

    return (
        {"target": w, "is_tiling": False, "period": w, "crop": eff_crop},
        {"target": h, "is_tiling": False, "period": h, "crop": eff_crop},
    )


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
    spec_u, spec_v = panel_axis_specs(
        reg,
        len_u,
        len_v,
        resize_mode=resize_mode,
        crop_mode=crop_mode,
        strip_scale_mode=strip_scale_mode,
    )
    return spec_u["target"], spec_v["target"]


def _rational_lcm_period(periods, max_mult=4.0):
    """Compute bounded rational LCM of positive tiling periods (e.g. 1m & 2m -> 2m, 1.5m & 2m -> 6m)."""
    uniq = []
    for p in sorted(float(v) for v in periods if float(v) > 1e-6):
        if not uniq or abs(p - uniq[-1]) > 1e-4:
            uniq.append(p)
    if not uniq:
        return 0.0
    if len(uniq) == 1:
        return uniq[0]
    max_p = uniq[-1]
    fracs = []
    for p in uniq:
        f = Fraction(p).limit_denominator(64)
        if abs(float(f) - p) > 1e-4 * max(1.0, p):
            return max_p
        fracs.append(f)
    acc = fracs[0]
    for f in fracs[1:]:
        acc = Fraction(math.lcm(acc.numerator, f.numerator), math.gcd(acc.denominator, f.denominator))
        if float(acc) > max_mult * max_p + 1e-6:
            return max_p
    return float(acc)


def resolve_grid_axis_target(
    requests,
    cur_len,
    resize_mode="SINGLE",
    crop_mode="FIT_NEAREST",
    axis_label="",
):
    """
    Resolve one shared column width or shared row height across welded coplanar faces.

    Rules:
    - No requests on this column/row -> preserve `cur_len` (allows partial selection to keep unselected axis height).
    - Rigid (non-tiling) requests govern over tiling requests on the same column/row.
      If multiple rigid requests disagree (> 0.1 mm), preserve `cur_len` with a human-readable warning.
    - All-tiling requests:
      * SINGLE -> max period (exact common multiple for standard 1/2/4m Trim Sheets without multi-tile blowup).
      * CONTINUOUS -> snap `cur_len` to integer multiple of bounded rational LCM period so every course stays healthy.
    """
    from ..schema.rules import normalize_resize_mode

    cur = float(cur_len)
    if not requests:
        return cur, None
    mode = normalize_resize_mode(resize_mode)
    if mode == "NONE":
        return cur, None

    rigid = [r for r in requests if not r.get("is_tiling", False)]
    tiling = [r for r in requests if r.get("is_tiling", False)]

    if rigid:
        lo = min(float(r["target"]) for r in rigid)
        hi = max(float(r["target"]) for r in rigid)
        if hi - lo <= 1e-4:
            return 0.5 * (lo + hi), None
        if axis_label == "X":
            return cur, "同一列存在不同固定宽度的区块，已保留原宽度"
        if axis_label == "Y":
            return cur, "同一行存在不同固定高度的区块，已保留原高度"
        return cur, "同行/列存在不同固定尺寸的区块，已保留该轴原尺寸"

    periods = [float(r["period"]) for r in tiling if float(r.get("period", 0.0)) > 1e-6]
    if not periods:
        return max(float(r["target"]) for r in tiling), None
    if mode == "SINGLE":
        return max(periods), None

    shared_p = _rational_lcm_period(periods)
    crops = {r.get("crop", crop_mode) for r in tiling}
    eff_crop = next(iter(crops)) if len(crops) == 1 else crop_mode
    k = snap_tile_count(cur, shared_p, eff_crop)
    return k * shared_p, None


def compute_anchored_grid_coords(
    old_coords,
    target_spans,
    pivot_coord=None,
    *,
    prefer_end=False,
    tol=1e-3,
):
    """
    Compute new 1D grid-line coordinates from `old_coords` and `target_spans` while keeping
    the Object Origin (pivot) anchored in place so resizing never shifts a panel off its pivot.

    Priority:
    1) Pivot at start edge `c_0` -> pin `c_0` (grow forward)
    2) Pivot at end edge `c_N` -> pin `c_N` (grow backward)
    3) Pivot at center `(c_0 + c_N) / 2` -> symmetric resize around center
    4) Pivot on an internal grid seam `c_k` -> pin `c_k`
    5) Pivot strictly inside `(c_0, c_N)` -> preserve proportional pivot ratio `t`
    6) Pivot outside `[c_0, c_N]` or None -> pin `c_N` if `prefer_end` else `c_0`
    """
    coords = [float(v) for v in old_coords]
    spans = [float(s) for s in target_spans]
    n = len(spans)
    if len(coords) != n + 1 or n < 1:
        raise ValueError("网格坐标与段数不匹配")
    c0, cn = coords[0], coords[-1]
    total_old = cn - c0
    total_new = sum(spans)

    def _from_start(start_val):
        out = [start_val]
        for s in spans:
            out.append(out[-1] + s)
        return out

    def _from_end(end_val):
        out = [0.0] * (n + 1)
        out[n] = end_val
        for i in range(n - 1, -1, -1):
            out[i] = out[i + 1] - spans[i]
        return out

    if pivot_coord is not None:
        piv = float(pivot_coord)
        if abs(piv - c0) <= tol:
            return _from_start(c0)
        if abs(piv - cn) <= tol:
            return _from_end(cn)
        mid = 0.5 * (c0 + cn)
        if abs(piv - mid) <= tol:
            return _from_start(mid - 0.5 * total_new)
        for k in range(1, n):
            if abs(piv - coords[k]) <= tol:
                return _from_start(coords[k] - sum(spans[:k]))
        if c0 < piv < cn and total_old > 1e-6:
            t = (piv - c0) / total_old
            return _from_start(piv - t * total_new)

    return _from_end(cn) if prefer_end else _from_start(c0)


def resolve_miter_cut_positions(raw_cuts, edge_bounds, eps=1e-5):
    """
    Resolve cycle cut fractions `raw_cuts` (in 0..1 of outer miter envelope) against per-edge
    normalized bounds `edge_bounds = [(fs, fe), ...]` so cuts NEVER slice into a 45-degree
    miter diagonal edge (Image 3 "错误位置").

    Instead:
    - Cuts strictly inside the rectangular body `(body_lo, body_hi)` stay exact interior vertical cuts.
    - Cuts falling inside the left or right miter triangle (`t <= body_lo` or `t >= body_hi`)
      snap cleanly to the exact inner-corner vertex (`body_lo` / `body_hi`, Image 3 red line),
      splitting off an intact 45-degree corner triangle without creating T-junctions or N-gons.

    Returns `(final_cuts, edge_cuts_t, inner_corner_indices)`:
    - `final_cuts`: sorted deduplicated list of envelope cut fractions in `(0, 1)`.
    - `edge_cuts_t`: per-edge cut fractions in `[0.0, 1.0]` (`0.0`/`1.0` means existing endpoint vertex).
    - `inner_corner_indices`: set of indices in `final_cuts` that snapped to an inner corner.
    """
    if not raw_cuts or not edge_bounds:
        return [], [], set()

    body_lo = max(min(float(fs), float(fe)) for fs, fe in edge_bounds)
    body_hi = min(max(float(fs), float(fe)) for fs, fe in edge_bounds)
    if body_hi <= body_lo + 2.0 * eps:
        return [], [], set()

    snapped = []
    for raw_t in sorted(float(x) for x in raw_cuts):
        if raw_t <= eps or raw_t >= 1.0 - eps:
            continue
        is_inner = False
        if body_lo + eps < raw_t < body_hi - eps:
            t = raw_t
        elif raw_t <= body_lo + eps:
            if body_lo <= eps:
                continue
            t = body_lo
            is_inner = True
        else:
            if 1.0 - body_hi <= eps:
                continue
            t = body_hi
            is_inner = True
        if snapped and abs(t - snapped[-1][0]) <= eps:
            if is_inner:
                snapped[-1] = (snapped[-1][0], True)
            continue
        snapped.append((t, is_inner))

    if not snapped:
        return [], [], set()

    final_cuts = [t for t, _ in snapped]
    inner_indices = {idx for idx, (_, is_in) in enumerate(snapped) if is_in}
    edge_cuts_t = []
    for fs, fe in edge_bounds:
        fs_f, fe_f = float(fs), float(fe)
        denom = fe_f - fs_f
        per_e = []
        for t in final_cuts:
            et = (t - fs_f) / denom
            if et <= eps:
                et = 0.0
            elif et >= 1.0 - eps:
                et = 1.0
            per_e.append(et)
        edge_cuts_t.append(per_e)
    return final_cuts, edge_cuts_t, inner_indices


def wrap_phase_cycles(val, modulus=2.0, eps=1e-6):
    """Wrap a cycle phase into [0, modulus), snapping values within eps of 0 or modulus cleanly to 0.0."""
    mod = float(modulus)
    if mod <= 0.0:
        return float(val)
    wrapped = float(val) % mod
    if wrapped < eps or mod - wrapped < eps:
        return 0.0
    return wrapped


def solve_linear_phase_from_samples(pts_2d, vals):
    """
    Fit a 2D affine scalar field z(x, y) = c0 + gx * x + gy * y from >= 3 non-collinear samples.
    Returns `(c0, gx, gy, max_residual)` or None if degenerate.
    """
    n = len(pts_2d)
    if n < 3 or len(vals) != n:
        return None
    mx = sum(float(p[0]) for p in pts_2d) / n
    my = sum(float(p[1]) for p in pts_2d) / n
    mz = sum(float(z) for z in vals) / n
    sxx = sxy = syy = sxz = syz = 0.0
    for (x, y), z in zip(pts_2d, vals):
        dx = float(x) - mx
        dy = float(y) - my
        dz = float(z) - mz
        sxx += dx * dx
        sxy += dx * dy
        syy += dy * dy
        sxz += dx * dz
        syz += dy * dz
    det = sxx * syy - sxy * sxy
    if abs(det) < 1e-12:
        return None
    gx = (syy * sxz - sxy * syz) / det
    gy = (sxx * syz - sxy * sxz) / det
    c0 = mz - gx * mx - gy * my
    max_err = max(
        abs((c0 + gx * float(x) + gy * float(y)) - float(z))
        for (x, y), z in zip(pts_2d, vals)
    )
    return (c0, gx, gy, max_err)


def _dot3(a, b):
    return float(a[0]) * float(b[0]) + float(a[1]) * float(b[1]) + float(a[2]) * float(b[2])


def _sub3(a, b):
    return (float(a[0]) - float(b[0]), float(a[1]) - float(b[1]), float(a[2]) - float(b[2]))


def compute_spatial_phase_projection(
    ref_origin,
    ref_axis_u,
    ref_axis_v,
    ref_phase_u,
    ref_phase_v,
    period_u,
    period_v,
    target_pts,
    *,
    tile_mode="TILE_U",
    ref_u_bounds=(0.0, 1.0),
    ref_v_bounds=(0.0, 1.0),
    modulus=2.0,
    eps=1e-5,
):
    """
    Project 3D target polygon vertices onto a reference strip's world-space axes to compute
    gap-bridging continuous phase offsets and exact integer-cycle bisect planes.
    """
    if not target_pts:
        raise ValueError("缺少目标顶点")
    pu = max(1e-6, float(period_u))
    pv = max(1e-6, float(period_v))
    rpu = float(ref_phase_u)
    rpv = float(ref_phase_v)

    u_proj_m = [_dot3(_sub3(pt, ref_origin), ref_axis_u) for pt in target_pts]
    v_proj_m = [_dot3(_sub3(pt, ref_origin), ref_axis_v) for pt in target_pts]
    u_lo_m, u_hi_m = min(u_proj_m), max(u_proj_m)
    v_lo_m, v_hi_m = min(v_proj_m), max(v_proj_m)
    span_u_m = max(0.0, u_hi_m - u_lo_m)
    span_v_m = max(0.0, v_hi_m - v_lo_m)

    tiles_u = tile_mode in ("TILE_U", "TILE_UV")
    tiles_v = tile_mode in ("TILE_V", "TILE_UV")

    if tiles_u:
        u_cycles = [rpu + x / pu for x in u_proj_m]
        phase_u = wrap_phase_cycles(rpu + u_lo_m / pu, modulus=modulus)
        c_lo_u = rpu + u_lo_m / pu
        c_hi_u = rpu + u_hi_m / pu
        eps_cu = max(1e-5, eps / pu)
        u_cut_planes_m = [
            (k - rpu) * pu
            for k in range(math.floor(c_lo_u) + 1, math.ceil(c_hi_u))
            if c_lo_u + eps_cu < k < c_hi_u - eps_cu
        ]
    else:
        ref_u0, ref_u1 = float(ref_u_bounds[0]), float(ref_u_bounds[1])
        ref_u_span = max(1e-6, ref_u1 - ref_u0)
        # Non-tiling axis: keep exact crop offset if chipped narrower than reference band
        if span_u_m < ref_u_span - 1e-4 and u_lo_m >= ref_u0 - 1e-3 and u_hi_m <= ref_u1 + 1e-3:
            off_u = max(0.0, min(1.0 - 1e-5, (u_lo_m - ref_u0) / ref_u_span))
            phase_u = 0.0 if off_u < 1e-5 else off_u
            u_cycles = [phase_u + (x - u_lo_m) / ref_u_span for x in u_proj_m]
        else:
            phase_u = 0.0
            denom_u = max(1e-6, span_u_m)
            u_cycles = [(x - u_lo_m) / denom_u for x in u_proj_m]
        u_cut_planes_m = []

    if tiles_v:
        v_cycles = [rpv + y / pv for y in v_proj_m]
        phase_v = wrap_phase_cycles(rpv + v_lo_m / pv, modulus=modulus)
        c_lo_v = rpv + v_lo_m / pv
        c_hi_v = rpv + v_hi_m / pv
        eps_cv = max(1e-5, eps / pv)
        v_cut_planes_m = [
            (k - rpv) * pv
            for k in range(math.floor(c_lo_v) + 1, math.ceil(c_hi_v))
            if c_lo_v + eps_cv < k < c_hi_v - eps_cv
        ]
    else:
        ref_v0, ref_v1 = float(ref_v_bounds[0]), float(ref_v_bounds[1])
        ref_v_span = max(1e-6, ref_v1 - ref_v0)
        if span_v_m < ref_v_span - 1e-4 and v_lo_m >= ref_v0 - 1e-3 and v_hi_m <= ref_v1 + 1e-3:
            off_v = max(0.0, min(1.0 - 1e-5, (v_lo_m - ref_v0) / ref_v_span))
            phase_v = 0.0 if off_v < 1e-5 else off_v
            v_cycles = [phase_v + (y - v_lo_m) / ref_v_span for y in v_proj_m]
        else:
            phase_v = 0.0
            denom_v = max(1e-6, span_v_m)
            v_cycles = [(y - v_lo_m) / denom_v for y in v_proj_m]
        v_cut_planes_m = []

    return {
        "u_proj_m": u_proj_m,
        "v_proj_m": v_proj_m,
        "u_lo_m": u_lo_m,
        "u_hi_m": u_hi_m,
        "v_lo_m": v_lo_m,
        "v_hi_m": v_hi_m,
        "span_u_m": span_u_m,
        "span_v_m": span_v_m,
        "phase_u": phase_u,
        "phase_v": phase_v,
        "u_cycles": u_cycles,
        "v_cycles": v_cycles,
        "u_cut_planes_m": u_cut_planes_m,
        "v_cut_planes_m": v_cut_planes_m,
    }
