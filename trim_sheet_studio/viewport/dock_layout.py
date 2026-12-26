# -*- coding: utf-8 -*-
"""Geometry layout, hit-testing, and dual-axis ruler builder for the 3D docked Trim Map."""

import math
import bpy
import blf

from ..core.layout_service import list_trim_sheet_images
from ..core.placement import pending
from .batch_cache import get_cached_health_report


def get_dpi_scale():
    """Exact Blender UI pixel scale factor (combines OS DPI scaling + Blender UI Scale)."""
    try:
        dpi = float(bpy.context.preferences.system.dpi)
        if dpi > 10.0:
            return max(0.75, min(3.0, dpi / 72.0))
    except (AttributeError, RuntimeError, TypeError, ValueError):
        pass
    try:
        return max(0.75, float(bpy.context.preferences.system.ui_scale))
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return 1.0


def _health_height(active_obj=None):
    health = get_cached_health_report(active_obj)
    if not health:
        return 0.0
    if not health.get("ok"):
        return 26.0
    if health.get("issue_face_indices"):
        return 58.0
    return 0.0


def get_dock_map_rects(region, show_ruler=True, active_obj=None):
    """
    Compute pixel rects (x0, y0, x1, y1) anchored snugly right below the upper controls
    inside the Trim Sheet N-Panel (scrolls naturally with View2D).
    """
    s = get_dpi_scale()
    rw = float(getattr(region, "width", 300))
    rh = float(getattr(region, "height", 900))

    left_pad = max(10.0, 14.0 * s)
    right_pad = max(28.0, 32.0 * s)  # Keep Blender's right-side vertical tab strip clear
    header_h = 22.0 * s

    avail_w = max(120.0, rw - left_pad - right_pad)
    panel_w = avail_w

    top_view_px = rh
    view2d = getattr(region, "view2d", None)
    if view2d is not None:
        try:
            _vx, vy = view2d.view_to_region(0.0, 0.0, clip=False)
            if math.isfinite(vy) and vy >= rh * 0.45:
                top_view_px = float(vy)
        except (AttributeError, RuntimeError, TypeError, ValueError):
            top_view_px = rh

    if active_obj is None:
        active_obj = getattr(bpy.context, "active_object", None)
    upper_controls_h = (260.0 + (24.0 if pending(active_obj) else 0.0)) * s
    upper_controls_h += _health_height(active_obj) * s

    x0 = left_pad
    x1 = x0 + panel_w
    y1 = top_view_px - upper_controls_h

    if show_ruler:
        ruler_y_w = 32.0 * s
        ruler_x_h = 20.0 * s
        top_pad = 4.0 * s
        right_inner = 5.0 * s
        max_map_w = max(90.0, avail_w - ruler_y_w - right_inner - 2.0 * s)
        max_map_h = max(90.0, rh * 0.52 - header_h - ruler_x_h - top_pad - 2.0 * s)
        map_size = max(90.0, min(max_map_w, max_map_h))

        panel_h = header_h + top_pad + map_size + ruler_x_h + 2.0 * s
        y0 = y1 - panel_h

        content_w = ruler_y_w + map_size
        extra_x = max(0.0, 0.5 * (panel_w - content_w - right_inner))
        map_x0 = x0 + extra_x + ruler_y_w
        map_x1 = map_x0 + map_size
        map_y0 = y0 + ruler_x_h + 1.0 * s
        map_y1 = map_y0 + map_size

        ruler_x = (map_x0, y0, map_x1, map_y0)
        ruler_y = (x0, map_y0, map_x0, map_y1)
        pad_b = 2.0 * s
        unit_btn = (x0 + pad_b, y0 + pad_b, map_x0 - pad_b, map_y0 - pad_b)
    else:
        inner_pad = 5.0 * s
        max_map_w = max(100.0, avail_w - inner_pad * 2.0)
        max_map_h = max(100.0, rh * 0.52 - header_h - inner_pad * 2.0)
        map_size = max(100.0, min(max_map_w, max_map_h))

        panel_h = header_h + map_size + inner_pad * 2.0
        y0 = y1 - panel_h

        map_x0 = x0 + 0.5 * (panel_w - map_size)
        map_y0 = y0 + inner_pad
        map_x1 = map_x0 + map_size
        map_y1 = map_y0 + map_size

        ruler_x = None
        ruler_y = None
        unit_btn = None

    header = (x0, y1 - header_h, x1, y1)
    btn_w = max(22.0, 24.0 * s)
    prev_btn = (x0, y1 - header_h, x0 + btn_w, y1)
    next_btn = (x1 - btn_w, y1 - header_h, x1, y1)

    return {
        "panel": (x0, y0, x1, y1),
        "header": header,
        "prev_btn": prev_btn,
        "next_btn": next_btn,
        "map": (map_x0, map_y0, map_x1, map_y1),
        "ruler_x": ruler_x,
        "ruler_y": ruler_y,
        "unit_btn": unit_btn,
        "panel_h": panel_h,
        "dpi_scale": s,
    }


def hit_test_dock_map(mx, my, region, layout, show_ruler=True, n_sheets=None, scene=None):
    """
    Test region-local pixel (mx, my) against the fixed bottom-docked Trim Map.
    Returns ('UNIT_BTN', 0), ('PREV_SHEET', 0), ('NEXT_SHEET', 0), ('MAP', rid), ('PANEL', 0), or ('NONE', 0).
    """
    rects = get_dock_map_rects(region, show_ruler=show_ruler)
    px0, py0, px1, py1 = rects["panel"]
    if not (px0 <= mx <= px1 and py0 <= my <= py1):
        return "NONE", 0

    ub = rects.get("unit_btn")
    if ub is not None:
        ux0, uy0, ux1, uy1 = ub
        if ux0 <= mx <= ux1 and uy0 <= my <= uy1:
            return "UNIT_BTN", 0

    if n_sheets is None:
        sc = scene or getattr(bpy.context, "scene", None)
        n_sheets = len(list_trim_sheet_images(sc)) if sc is not None else 0

    if n_sheets >= 2:
        lx0, ly0, lx1, ly1 = rects["prev_btn"]
        if lx0 <= mx <= lx1 and ly0 <= my <= ly1:
            return "PREV_SHEET", 0

        rx0, ry0, rx1, ry1 = rects["next_btn"]
        if rx0 <= mx <= rx1 and ry0 <= my <= ry1:
            return "NEXT_SHEET", 0

    mx0, my0, mx1, my1 = rects["map"]
    if mx0 <= mx <= mx1 and my0 <= my <= my1:
        u = (mx - mx0) / max(1.0, mx1 - mx0)
        v = (my - my0) / max(1.0, my1 - my0)
        ordered = sorted(
            layout.get("regions", []),
            key=lambda r: (r["rect_uv"][2] - r["rect_uv"][0]) * (r["rect_uv"][3] - r["rect_uv"][1]),
        )
        for r in ordered:
            u0, v0, u1, v1 = r["rect_uv"]
            if u0 <= u <= u1 and v0 <= v <= v1:
                return "MAP", int(r["id"])
        return "MAP", 0

    return "PANEL", 0


def make_rect_tris(rect):
    x0, y0, x1, y1 = rect
    return ((x0, y0), (x1, y0), (x1, y1), (x0, y0), (x1, y1), (x0, y1))


def make_rect_lines(rect):
    x0, y0, x1, y1 = rect
    return ((x0, y0), (x1, y0), (x1, y0), (x1, y1), (x1, y1), (x0, y1), (x0, y1), (x0, y0))


def choose_ruler_major_step(total_val, unit, axis_px, min_label_px):
    """Pick clean human-friendly major tick step so ruler labels never overlap."""
    if unit == "PX":
        candidates = (64.0, 128.0, 256.0, 512.0, 1024.0, 2048.0, 4096.0, 8192.0)
    elif unit == "CM":
        candidates = (10.0, 25.0, 50.0, 100.0, 200.0, 400.0, 500.0, 1000.0, 2000.0)
    else:  # "M"
        candidates = (0.125, 0.25, 0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 32.0)

    if total_val <= 1e-6:
        return 1.0

    for step in candidates:
        n_intervals = total_val / step
        if n_intervals * min_label_px <= axis_px * 1.12:
            return step
    return total_val


def format_ruler_val(val, unit):
    if abs(val) < 1e-6:
        return "0"
    if unit == "M":
        return f"{round(val, 3):g}"
    return str(int(round(val)))


def format_sheet_total_size(res_w, res_h, td, unit):
    if unit == "PX":
        return f"{int(res_w)}×{int(res_h)}px"
    pw_m = res_w / max(1.0, td)
    ph_m = res_h / max(1.0, td)
    if unit == "CM":
        return f"{int(round(pw_m * 100))}×{int(round(ph_m * 100))}cm"
    return f"{round(pw_m, 2):g}×{round(ph_m, 2):g}m"


def fit_text_to_width(font_id, text, max_w, suffix=""):
    """Truncate `text` accurately using blf.dimensions so CJK labels never overflow."""
    full = f"{text}{suffix}"
    if blf.dimensions(font_id, full)[0] <= max_w:
        return full
    lo, hi = 0, len(text)
    best = f"…{suffix}"
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = f"{text[:mid]}…{suffix}"
        if blf.dimensions(font_id, cand)[0] <= max_w:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def build_ruler_geometry(rects, res_w, res_h, td, unit):
    """Build line vertex lists and pre-aligned label coordinates for X & Y length rulers."""
    s = rects.get("dpi_scale", 1.0)
    mx0, my0, mx1, my1 = rects["map"]
    mw = mx1 - mx0
    mh = my1 - my0
    rx = rects.get("ruler_x")
    ry = rects.get("ruler_y")
    if rx is None or ry is None:
        return [], [], [], [], []

    if unit == "PX":
        total_w = float(res_w)
        total_h = float(res_h)
    elif unit == "CM":
        total_w = (float(res_w) / max(1.0, td)) * 100.0
        total_h = (float(res_h) / max(1.0, td)) * 100.0
    else:
        total_w = float(res_w) / max(1.0, td)
        total_h = float(res_h) / max(1.0, td)

    axis_lines = [
        (mx0, my0), (mx1, my0),
        (mx0, my0), (mx0, my1),
    ]
    major_lines = []
    minor_lines = []
    labels_x = []
    labels_y = []

    font_id = 0
    font_px = max(8, int(round(9.0 * s)))
    blf.size(font_id, font_px)

    # Horizontal X-axis ruler (bottom)
    min_px_x = (42.0 if unit == "PX" else 34.0) * s
    step_x = choose_ruler_major_step(total_w, unit, mw, min_px_x)
    sub_x = step_x * 0.25
    n_sub_x = max(1, int(round(total_w / max(1e-6, sub_x))))

    end_txt_x = format_ruler_val(total_w, unit)
    end_w_x, _ = blf.dimensions(font_id, end_txt_x)
    end_x_left = mx1 - end_w_x - 1.0 * s
    last_label_right_x = -1e9

    tick_maj = 5.5 * s
    tick_mid = 3.8 * s
    tick_min = 2.2 * s
    lbl_y_x = rx[1] + 3.0 * s

    for k in range(n_sub_x + 1):
        val = k * sub_x
        if val > total_w + 1e-5:
            break
        t = min(1.0, val / max(1e-6, total_w))
        px = mx0 + t * mw
        is_end = abs(val - total_w) <= sub_x * 0.15
        if k % 4 == 0 or is_end:
            major_lines.extend(((px, my0), (px, my0 - tick_maj)))
            txt = end_txt_x if is_end else format_ruler_val(val, unit)
            tw, _ = blf.dimensions(font_id, txt)
            if k == 0:
                tx = mx0 + 1.0 * s
            elif is_end:
                tx = end_x_left
            else:
                tx = px - 0.5 * tw
            if is_end or (tx >= last_label_right_x + 4.0 * s and (tx + tw) <= end_x_left - 4.0 * s):
                labels_x.append((tx, lbl_y_x, txt))
                last_label_right_x = tx + tw
        elif k % 2 == 0:
            minor_lines.extend(((px, my0), (px, my0 - tick_mid)))
        else:
            minor_lines.extend(((px, my0), (px, my0 - tick_min)))

    # Vertical Y-axis ruler (left)
    min_px_y = 26.0 * s
    step_y = choose_ruler_major_step(total_h, unit, mh, min_px_y)
    sub_y = step_y * 0.25
    n_sub_y = max(1, int(round(total_h / max(1e-6, sub_y))))

    end_txt_y = format_ruler_val(total_h, unit)
    end_y_bot = my1 - font_px - 1.0 * s
    last_label_top_y = -1e9

    for k in range(n_sub_y + 1):
        val = k * sub_y
        if val > total_h + 1e-5:
            break
        t = min(1.0, val / max(1e-6, total_h))
        py = my0 + t * mh
        is_end = abs(val - total_h) <= sub_y * 0.15
        if k % 4 == 0 or is_end:
            major_lines.extend(((mx0, py), (mx0 - tick_maj, py)))
            txt = end_txt_y if is_end else format_ruler_val(val, unit)
            tw, th = blf.dimensions(font_id, txt)
            tx = max(ry[0] + 2.0 * s, mx0 - tick_maj - 2.5 * s - tw)
            if k == 0:
                ty = my0 + 1.5 * s
            elif is_end:
                ty = end_y_bot
            else:
                ty = py - 0.35 * th
            if is_end or (ty >= last_label_top_y + 3.0 * s and (ty + font_px) <= end_y_bot - 3.0 * s):
                labels_y.append((tx, ty, txt))
                last_label_top_y = ty + font_px
        elif k % 2 == 0:
            minor_lines.extend(((mx0, py), (mx0 - tick_mid, py)))
        else:
            minor_lines.extend(((mx0, py), (mx0 - tick_min, py)))

    return axis_lines, major_lines, minor_lines, labels_x, labels_y
