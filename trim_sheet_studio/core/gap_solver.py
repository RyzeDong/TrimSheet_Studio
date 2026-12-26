# -*- coding: utf-8 -*-
"""Pure-Python UV gap solver and magnetic snap helpers (zero Blender dependencies)."""


def find_empty_gap_rect(layout_dict, click_u, click_v, eps=1e-4):
    """
    Given a point (click_u, click_v) in empty UV space [0, 1]^2, compute the largest
    non-overlapping empty rectangle containing that point by comparing horizontal-first
    and vertical-first ray expansions against neighbor regions and [0, 1] borders.
    Returns (u0, v0, u1, v1) or None if point lies inside an existing region.
    """
    cu = max(0.0, min(1.0, float(click_u)))
    cv = max(0.0, min(1.0, float(click_v)))
    regions = layout_dict.get("regions", [])

    # Check if point is already inside an existing region
    for r in regions:
        u0, v0, u1, v1 = r["rect_uv"]
        if (u0 + eps) < cu < (u1 - eps) and (v0 + eps) < cv < (v1 - eps):
            return None

    # Candidate A: vertical bounds at cu -> expand horizontally
    v_bot_a, v_top_a = 0.0, 1.0
    for r in regions:
        u0, v0, u1, v1 = r["rect_uv"]
        if (u0 + eps) < cu < (u1 - eps):
            if v1 <= cv + eps:
                v_bot_a = max(v_bot_a, v1)
            if v0 >= cv - eps:
                v_top_a = min(v_top_a, v0)
    u_left_a, u_right_a = 0.0, 1.0
    for r in regions:
        u0, v0, u1, v1 = r["rect_uv"]
        if v1 > v_bot_a + eps and v0 < v_top_a - eps:
            if u1 <= cu + eps:
                u_left_a = max(u_left_a, u1)
            if u0 >= cu - eps:
                u_right_a = min(u_right_a, u0)
    area_a = max(0.0, u_right_a - u_left_a) * max(0.0, v_top_a - v_bot_a)

    # Candidate B: horizontal bounds at cv -> expand vertically
    u_left_b, u_right_b = 0.0, 1.0
    for r in regions:
        u0, v0, u1, v1 = r["rect_uv"]
        if (v0 + eps) < cv < (v1 - eps):
            if u1 <= cu + eps:
                u_left_b = max(u_left_b, u1)
            if u0 >= cu - eps:
                u_right_b = min(u_right_b, u0)
    v_bot_b, v_top_b = 0.0, 1.0
    for r in regions:
        u0, v0, u1, v1 = r["rect_uv"]
        if u1 > u_left_b + eps and u0 < u_right_b - eps:
            if v1 <= cv + eps:
                v_bot_b = max(v_bot_b, v1)
            if v0 >= cv - eps:
                v_top_b = min(v_top_b, v0)
    area_b = max(0.0, u_right_b - u_left_b) * max(0.0, v_top_b - v_bot_b)

    if max(area_a, area_b) < 1e-4:
        return None
    if area_a >= area_b:
        return (round(u_left_a, 6), round(v_bot_a, 6), round(u_right_a, 6), round(v_top_a, 6))
    return (round(u_left_b, 6), round(v_bot_b, 6), round(u_right_b, 6), round(v_top_b, 6))


def find_largest_empty_gap(layout_dict):
    """Automatically probe candidate centers across the layout to find the biggest empty gap."""
    regions = layout_dict.get("regions", [])
    rects = [r["rect_uv"] for r in regions]
    xs = sorted({0.0, 1.0, *(r[0] for r in rects), *(r[2] for r in rects)})
    ys = sorted({0.0, 1.0, *(r[1] for r in rects), *(r[3] for r in rects)})

    best_rect = None
    best_area = 0.0
    eps = 1e-4
    for i in range(len(xs) - 1):
        cx = 0.5 * (xs[i] + xs[i + 1])
        x_bands = [r for r in rects if (r[0] + eps) < cx < (r[2] - eps)]
        for j in range(len(ys) - 1):
            cy = 0.5 * (ys[j] + ys[j + 1])
            if any((r[1] + eps) < cy < (r[3] - eps) for r in x_bands):
                continue
            rect = find_empty_gap_rect(layout_dict, cx, cy)
            if rect is not None:
                area = (rect[2] - rect[0]) * (rect[3] - rect[1])
                if area > best_area:
                    best_area = area
                    best_rect = rect
    return best_rect


def snap_value_with_guides(val, neighbor_coords, snap_uv_tol, res_px, grid_snap_px=32, disable_snap=False):
    """
    Snap a 0..1 UV coordinate:
    1) Magnetic snap to neighbor region edges or [0.0, 1.0] if within `snap_uv_tol`
    2) Otherwise snap to pixel grid (`grid_snap_px`)
    Returns (snapped_val, hit_guide_or_None).
    """
    v = max(0.0, min(1.0, float(val)))
    if disable_snap:
        return round(v, 6), None

    best_cand = None
    best_dist = snap_uv_tol
    for c in neighbor_coords:
        d = abs(v - c)
        if d <= best_dist:
            best_dist = d
            best_cand = c
    if best_cand is not None:
        return round(best_cand, 6), best_cand

    if grid_snap_px and grid_snap_px > 0 and res_px > 0:
        px = round((v * res_px) / float(grid_snap_px)) * float(grid_snap_px)
        snapped = max(0.0, min(1.0, px / float(res_px)))
        return round(snapped, 6), None

    return round(v, 6), None
