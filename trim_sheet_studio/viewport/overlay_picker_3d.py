# -*- coding: utf-8 -*-
"""
Fixed Bottom Docked Visual Trim Map inside the 3D Viewport N-Panel (`UI` Region).

v0.5.4 Architecture:
- Zero timeout expiry! Uses exact same-frame `Panel.draw -> POST_PIXEL` latch so clicks always
  respond in 0ms on the very first click.
- Dual-axis physical length rulers (Left Y-axis & Bottom X-axis) with adaptive non-overlapping
  major/minor/micro ticks and an instant bottom-left origin unit switch pill (`m` / `cm` / `px`).
- Live hover projection highlight bars on both X & Y rulers when hovering any region block.
- Zero footer text clutter & zero native Blender hover tooltip popups over the map.
- Pre-compiled GPUBatch cache (0 VBO churn per idle/hover redraw).
"""

import math
import bpy
import gpu
import blf
from gpu_extras.batch import batch_for_shader

from ..core.layout_service import get_layout, get_active_trim_image, list_trim_sheet_images
from ..schema.layout_schema import get_region_by_id
from ..utils.uv_compat import get_builtin_gpu_shader

_DRAW_HANDLER_DOCK = None

DOCK_STATE = {
    "panel_drew_frame": {},   # region_ptr -> bool (latched True in Panel.draw, consumed in POST_PIXEL)
    "tab_active": {},         # region_ptr -> bool (persistent! NEVER expires on idle!)
    "hover_rid": 0,           # currently hovered region ID (0 = none)
    "hover_part": "NONE",     # 'NONE' | 'MAP' | 'UNIT_BTN' | 'PREV_SHEET' | 'NEXT_SHEET' | 'PANEL'
    "last_clicked_rid": 0,
    "last_click_time": 0.0,
}

# Pre-compiled GPU batch cache for the docked map & rulers (0 VBO churn per frame!)
_DOCK_GPU_CACHE = {
    "key": None,
    "frame_fills": [],      # list[(rgba, GPUBatch)]
    "frame_border": None,   # (rgba, width, GPUBatch)
    "img_batch": None,      # GPUBatch for TRI_FAN texture quad
    "region_fills": [],     # list[(rgba, GPUBatch)]
    "region_borders": [],   # list[(rgba, width, GPUBatch)]
    "ruler_axis_batch": None,
    "ruler_major_batch": None,
    "ruler_minor_batch": None,
    "unit_btn_fill": None,
    "unit_btn_border": None,
    "ruler_labels_x": [],   # list[(x, y, text)]
    "ruler_labels_y": [],   # list[(x, y, text)]
    "labels": [],           # list[(x, y, text, is_active)]
}


def _clear_dock_gpu_cache():
    _DOCK_GPU_CACHE["key"] = None
    _DOCK_GPU_CACHE["frame_fills"] = []
    _DOCK_GPU_CACHE["frame_border"] = None
    _DOCK_GPU_CACHE["img_batch"] = None
    _DOCK_GPU_CACHE["region_fills"] = []
    _DOCK_GPU_CACHE["region_borders"] = []
    _DOCK_GPU_CACHE["ruler_axis_batch"] = None
    _DOCK_GPU_CACHE["ruler_major_batch"] = None
    _DOCK_GPU_CACHE["ruler_minor_batch"] = None
    _DOCK_GPU_CACHE["unit_btn_fill"] = None
    _DOCK_GPU_CACHE["unit_btn_border"] = None
    _DOCK_GPU_CACHE["ruler_labels_x"] = []
    _DOCK_GPU_CACHE["ruler_labels_y"] = []
    _DOCK_GPU_CACHE["labels"] = []


def mark_dock_panel_visible(region):
    """Called from Panel.draw() (pure Python memory dict, zero Blender ID mutation)."""
    if region is not None:
        ptr = region.as_pointer()
        DOCK_STATE["panel_drew_frame"][ptr] = True
        DOCK_STATE["tab_active"][ptr] = True


def is_dock_visible_in_region(region, scene=None):
    """
    Return True iff the Trim Sheet N-panel tab is active in `region` and dock map is enabled.
    Does NOT expire on idle -> clicking the docked map always responds in 0ms on the very first click!
    """
    if region is None or region.type != "UI":
        return False
    sc = scene or getattr(bpy.context, "scene", None)
    props = getattr(sc, "tss_settings", None) if sc else None
    if props is None or not getattr(props, "show_docked_map", True):
        return False
    return bool(DOCK_STATE["tab_active"].get(region.as_pointer(), False))


def _get_dpi_scale():
    """Exact Blender UI pixel scale factor (combines OS DPI scaling + Blender UI Scale)."""
    try:
        dpi = float(bpy.context.preferences.system.dpi)
        if dpi > 10.0:
            return max(0.75, min(3.0, dpi / 72.0))
    except Exception:
        pass
    try:
        return max(0.75, float(bpy.context.preferences.system.ui_scale))
    except Exception:
        return 1.0


def _health_height():
    from .batch_cache import get_cached_health_report
    health = get_cached_health_report()
    if not health:
        return 0.0
    if not health.get("ok"):
        return 26.0
    if health.get("issue_face_indices"):
        return 58.0
    return 26.0 if health.get("density_advisories") else 0.0


def get_dock_map_rects(region, show_ruler=True):
    """
    Compute pixel rects (x0, y0, x1, y1) anchored snugly right below the upper controls
    inside the Trim Sheet N-Panel (ZERO wasted gap! Scrolls naturally with View2D!).
    When `show_ruler=True`, reserves crisp left (Y) and bottom (X) ruler strips plus a
    bottom-left corner unit switcher pill (`m` / `cm` / `px`).
    """
    s = _get_dpi_scale()
    rw = float(getattr(region, "width", 300))
    rh = float(getattr(region, "height", 900))

    left_pad = max(10.0, 14.0 * s)
    right_pad = max(28.0, 32.0 * s)   # Keep Blender's right-side vertical tab strip clear
    header_h = 22.0 * s

    avail_w = max(120.0, rw - left_pad - right_pad)
    panel_w = avail_w

    # Anchor top edge directly beneath the upper controls using region.view2d so it follows scrolling!
    top_view_px = rh
    view2d = getattr(region, "view2d", None)
    if view2d is not None:
        try:
            _vx, vy = view2d.view_to_region(0.0, 0.0, clip=False)
            if math.isfinite(vy) and vy >= rh * 0.45:
                top_view_px = float(vy)
        except Exception:
            top_view_px = rh

    # Calibrated height of upper controls inside TSS_PT_main_3d (title + header + sheet box + action box)
    from ..core.placement import pending
    upper_controls_h = (260.0 + (24.0 if pending(getattr(bpy.context,"active_object",None)) else 0.0)) * s
    upper_controls_h += _health_height() * s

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


def hit_test_dock_map(mx, my, region, layout, show_ruler=True):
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


def _make_rect_tris(rect):
    x0, y0, x1, y1 = rect
    return ((x0, y0), (x1, y0), (x1, y1), (x0, y0), (x1, y1), (x0, y1))


def _make_rect_lines(rect):
    x0, y0, x1, y1 = rect
    return ((x0, y0), (x1, y0), (x1, y0), (x1, y1), (x1, y1), (x0, y1), (x0, y1), (x0, y0))


def _choose_ruler_major_step(total_val, unit, axis_px, min_label_px):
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


def _format_ruler_val(val, unit):
    if abs(val) < 1e-6:
        return "0"
    if unit == "M":
        return f"{round(val, 3):g}"
    return str(int(round(val)))


def _format_sheet_total_size(res_w, res_h, td, unit):
    if unit == "PX":
        return f"{int(res_w)}×{int(res_h)}px"
    pw_m = res_w / max(1.0, td)
    ph_m = res_h / max(1.0, td)
    if unit == "CM":
        return f"{int(round(pw_m * 100))}×{int(round(ph_m * 100))}cm"
    return f"{round(pw_m, 2):g}×{round(ph_m, 2):g}m"


def _build_ruler_geometry(rects, res_w, res_h, td, unit):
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
        (mx0, my0), (mx1, my0),  # Bottom X-axis line flush with map bottom
        (mx0, my0), (mx0, my1),  # Left Y-axis line flush with map left
    ]
    major_lines = []
    minor_lines = []
    labels_x = []
    labels_y = []

    font_id = 0
    font_px = max(8, int(round(9.0 * s)))
    blf.size(font_id, font_px)

    # --- Horizontal X-axis ruler (bottom) ---
    min_px_x = (42.0 if unit == "PX" else 34.0) * s
    step_x = _choose_ruler_major_step(total_w, unit, mw, min_px_x)
    sub_x = step_x * 0.25
    n_sub_x = max(1, int(round(total_w / max(1e-6, sub_x))))

    # Pre-measure end label so interior ticks never overlap right edge label
    end_txt_x = _format_ruler_val(total_w, unit)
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
        is_end = (abs(val - total_w) <= sub_x * 0.15)
        if k % 4 == 0 or is_end:
            major_lines.extend(((px, my0), (px, my0 - tick_maj)))
            txt = end_txt_x if is_end else _format_ruler_val(val, unit)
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

    # --- Vertical Y-axis ruler (left) ---
    min_px_y = 26.0 * s
    step_y = _choose_ruler_major_step(total_h, unit, mh, min_px_y)
    sub_y = step_y * 0.25
    n_sub_y = max(1, int(round(total_h / max(1e-6, sub_y))))

    end_txt_y = _format_ruler_val(total_h, unit)
    end_y_bot = my1 - font_px - 1.0 * s
    last_label_top_y = -1e9

    for k in range(n_sub_y + 1):
        val = k * sub_y
        if val > total_h + 1e-5:
            break
        t = min(1.0, val / max(1e-6, total_h))
        py = my0 + t * mh
        is_end = (abs(val - total_h) <= sub_y * 0.15)
        if k % 4 == 0 or is_end:
            major_lines.extend(((mx0, py), (mx0 - tick_maj, py)))
            txt = end_txt_y if is_end else _format_ruler_val(val, unit)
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


def _ensure_dock_gpu_cache(rects, regions, active_rid, has_tex, show_ruler, ruler_unit, res_w, res_h, td, shader, img_shader):
    """Build and cache all GPU batches for the docked map & rulers ONLY when state changes."""
    cache_key = (
        rects["panel"],
        rects["map"],
        active_rid,
        has_tex,
        show_ruler,
        ruler_unit,
        int(res_w),
        int(res_h),
        round(float(td), 2),
        tuple((int(r["id"]), r["name"], tuple(r["rect_uv"]), tuple(r["color"][:3]), r["tile_mode"], r.get("rules",{}).get("role"),r.get("rules",{}).get("fixed_height")) for r in regions),
    )
    if _DOCK_GPU_CACHE["key"] == cache_key:
        return

    frame_fills = [
        ((0.11, 0.12, 0.15, 0.96), batch_for_shader(shader, "TRIS", {"pos": _make_rect_tris(rects["panel"])})),
        ((0.16, 0.18, 0.23, 0.98), batch_for_shader(shader, "TRIS", {"pos": _make_rect_tris(rects["header"])})),
        ((0.14, 0.14, 0.16, 1.00), batch_for_shader(shader, "TRIS", {"pos": _make_rect_tris(rects["map"])})),
    ]
    if show_ruler and rects.get("ruler_x") and rects.get("ruler_y"):
        frame_fills.append(
            ((0.09, 0.10, 0.13, 0.98), batch_for_shader(shader, "TRIS", {"pos": _make_rect_tris(rects["ruler_x"])}))
        )
        frame_fills.append(
            ((0.09, 0.10, 0.13, 0.98), batch_for_shader(shader, "TRIS", {"pos": _make_rect_tris(rects["ruler_y"])}))
        )

    frame_border = (
        (0.34, 0.40, 0.50, 0.95),
        1.4,
        batch_for_shader(shader, "LINES", {"pos": _make_rect_lines(rects["panel"])}),
    )

    mx0, my0, mx1, my1 = rects["map"]
    mw = mx1 - mx0
    mh = my1 - my0

    img_batch = None
    if img_shader is not None:
        img_batch = batch_for_shader(
            img_shader,
            "TRI_FAN",
            {
                "pos": ((mx0, my0), (mx1, my0), (mx1, my1), (mx0, my1)),
                "texCoord": ((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)),
            },
        )

    region_fills = []
    region_borders = []
    labels = []

    for r in regions:
        rid = int(r["id"])
        u0, v0, u1, v1 = r["rect_uv"]
        bx0 = mx0 + u0 * mw
        by0 = my0 + v0 * mh
        bx1 = mx0 + u1 * mw
        by1 = my0 + v1 * mh
        box_r = (bx0, by0, bx1, by1)

        cr, cg, cb = r["color"][:3]
        is_act = (rid == active_rid)

        if has_tex:
            fill_a = 0.24 if is_act else 0.10
        else:
            fill_a = 0.42 if is_act else 0.28

        region_fills.append(
            ((cr, cg, cb, fill_a), batch_for_shader(shader, "TRIS", {"pos": _make_rect_tris(box_r)}))
        )
        if is_act:
            region_borders.append(
                ((1.0, 0.94, 0.38, 1.0), 2.5, batch_for_shader(shader, "LINES", {"pos": _make_rect_lines(box_r)}))
            )
        else:
            region_borders.append(
                ((cr, cg, cb, 0.90), 1.3, batch_for_shader(shader, "LINES", {"pos": _make_rect_lines(box_r)}))
            )

        bw = bx1 - bx0
        bh = by1 - by0
        if bw >= 14 and bh >= 12:
            mode = r.get("rules",{}).get("role",r["tile_mode"])
            tag = {"FIT_LOCKED":"单块","TILE_U":"定高" if r.get("rules",{}).get("fixed_height") else "横铺","TILE_V":"纵铺","TILE_UV":"四方"}[mode]
            font_size = max(9, round(10.0 * rects["dpi_scale"]))
            blf.size(0, font_size)
            choices = (f"#{rid} {tag} · {r['name']}", f"#{rid} {tag}", f"{rid}{tag}", f"#{rid}")
            txt = next((t for t in choices if blf.dimensions(0, t)[0] <= bw-5), "")
            if txt and bh >= font_size + 2:
                labels.append((bx0 + 3, by1 - font_size - 2, txt, is_act))

    # Build cached ruler batches & tick labels
    ruler_axis_batch = None
    ruler_major_batch = None
    ruler_minor_batch = None
    unit_btn_fill = None
    unit_btn_border = None
    labels_x = []
    labels_y = []

    if show_ruler and rects.get("ruler_x") and rects.get("ruler_y"):
        axis_lines, major_lines, minor_lines, labels_x, labels_y = _build_ruler_geometry(
            rects, res_w, res_h, td, ruler_unit
        )
        if axis_lines:
            ruler_axis_batch = batch_for_shader(shader, "LINES", {"pos": axis_lines})
        if major_lines:
            ruler_major_batch = batch_for_shader(shader, "LINES", {"pos": major_lines})
        if minor_lines:
            ruler_minor_batch = batch_for_shader(shader, "LINES", {"pos": minor_lines})
        if rects.get("unit_btn"):
            unit_btn_fill = batch_for_shader(shader, "TRIS", {"pos": _make_rect_tris(rects["unit_btn"])})
            unit_btn_border = batch_for_shader(shader, "LINES", {"pos": _make_rect_lines(rects["unit_btn"])})

    _DOCK_GPU_CACHE["key"] = cache_key
    _DOCK_GPU_CACHE["frame_fills"] = frame_fills
    _DOCK_GPU_CACHE["frame_border"] = frame_border
    _DOCK_GPU_CACHE["img_batch"] = img_batch
    _DOCK_GPU_CACHE["region_fills"] = region_fills
    _DOCK_GPU_CACHE["region_borders"] = region_borders
    _DOCK_GPU_CACHE["ruler_axis_batch"] = ruler_axis_batch
    _DOCK_GPU_CACHE["ruler_major_batch"] = ruler_major_batch
    _DOCK_GPU_CACHE["ruler_minor_batch"] = ruler_minor_batch
    _DOCK_GPU_CACHE["unit_btn_fill"] = unit_btn_fill
    _DOCK_GPU_CACHE["unit_btn_border"] = unit_btn_border
    _DOCK_GPU_CACHE["ruler_labels_x"] = labels_x
    _DOCK_GPU_CACHE["ruler_labels_y"] = labels_y
    _DOCK_GPU_CACHE["labels"] = labels


def _draw_docked_trim_map():
    context = bpy.context
    region = getattr(context, "region", None)
    scene = getattr(context, "scene", None)
    if region is None or region.type != "UI" or scene is None:
        return

    props = getattr(scene, "tss_settings", None)
    ptr = region.as_pointer()

    # Exact same-frame tab visibility latch
    if props is None or not props.show_docked_map:
        DOCK_STATE["panel_drew_frame"][ptr] = False
        DOCK_STATE["tab_active"][ptr] = False
        return

    if DOCK_STATE["panel_drew_frame"].get(ptr, False):
        DOCK_STATE["panel_drew_frame"][ptr] = False
        DOCK_STATE["tab_active"][ptr] = True
    else:
        DOCK_STATE["tab_active"][ptr] = False
        return

    show_ruler = bool(getattr(props, "show_dock_ruler", True))
    ruler_unit = str(getattr(props, "ruler_unit", "M"))
    rects = get_dock_map_rects(region, show_ruler=show_ruler)
    s = rects.get("dpi_scale", 1.0)

    layout = get_layout(scene=scene)
    regions = layout.get("regions", [])
    res_w, res_h = layout.get("resolution", [2048, 2048])
    td = max(1.0, float(layout.get("texel_density_px_per_m", props.texel_density)))
    active_rid = int(props.active_region_id)

    shader = get_builtin_gpu_shader("UNIFORM_COLOR")
    img = get_active_trim_image(scene)
    tex = None
    img_shader = None
    if img is not None and img.size[0] > 0 and img.size[1] > 0:
        try:
            tex = gpu.texture.from_image(img)
            img_shader = get_builtin_gpu_shader("IMAGE")
        except Exception:
            tex = None
            img_shader = None

    has_tex = (tex is not None and img_shader is not None)
    _ensure_dock_gpu_cache(
        rects, regions, active_rid, has_tex, show_ruler, ruler_unit, res_w, res_h, td, shader, img_shader
    )

    gpu.state.blend_set("ALPHA")
    try:
        # 1. Cached outer frame, header & ruler strip backgrounds
        for rgba, batch in _DOCK_GPU_CACHE["frame_fills"]:
            shader.bind()
            shader.uniform_float("color", rgba)
            batch.draw(shader)

        if _DOCK_GPU_CACHE["frame_border"] is not None:
            rgba, lw, batch = _DOCK_GPU_CACHE["frame_border"]
            gpu.state.line_width_set(lw)
            shader.bind()
            shader.uniform_float("color", rgba)
            batch.draw(shader)

        # 2. Cached texture image quad
        if has_tex and _DOCK_GPU_CACHE["img_batch"] is not None:
            img_shader.bind()
            img_shader.uniform_sampler("image", tex)
            _DOCK_GPU_CACHE["img_batch"].draw(img_shader)

        # 3. Cached colored region boxes & borders
        for rgba, batch in _DOCK_GPU_CACHE["region_fills"]:
            shader.bind()
            shader.uniform_float("color", rgba)
            batch.draw(shader)

        for rgba, lw, batch in _DOCK_GPU_CACHE["region_borders"]:
            gpu.state.line_width_set(lw)
            shader.bind()
            shader.uniform_float("color", rgba)
            batch.draw(shader)

        # 3.5 Instant hover highlight + X/Y ruler dimension projection bar!
        hover_rid = int(DOCK_STATE.get("hover_rid", 0))
        hover_part = DOCK_STATE.get("hover_part", "NONE")
        if hover_rid > 0:
            h_reg = get_region_by_id(layout, hover_rid)
            if h_reg is not None:
                mx0, my0, mx1, my1 = rects["map"]
                mw = mx1 - mx0
                mh = my1 - my0
                u0, v0, u1, v1 = h_reg["rect_uv"]
                bx0 = mx0 + u0 * mw
                by0 = my0 + v0 * mh
                bx1 = mx0 + u1 * mw
                by1 = my0 + v1 * mh
                hbox = (bx0, by0, bx1, by1)

                b_hf = batch_for_shader(shader, "TRIS", {"pos": _make_rect_tris(hbox)})
                shader.bind()
                shader.uniform_float("color", (1.0, 1.0, 1.0, 0.26))
                b_hf.draw(shader)

                gpu.state.line_width_set(3.0)
                b_hb = batch_for_shader(shader, "LINES", {"pos": _make_rect_lines(hbox)})
                shader.bind()
                shader.uniform_float("color", (1.0, 1.0, 1.0, 1.0))
                b_hb.draw(shader)

                # Project hovered block's exact X & Y span onto the dual rulers!
                if show_ruler and rects.get("ruler_x") and rects.get("ruler_y"):
                    bar_t = 3.0 * s
                    span_x = (bx0, my0 - bar_t, bx1, my0)
                    span_y = (mx0 - bar_t, by0, mx0, by1)
                    b_sx = batch_for_shader(shader, "TRIS", {"pos": _make_rect_tris(span_x)})
                    b_sy = batch_for_shader(shader, "TRIS", {"pos": _make_rect_tris(span_y)})
                    shader.bind()
                    shader.uniform_float("color", (0.35, 0.85, 1.0, 0.92))
                    b_sx.draw(shader)
                    b_sy.draw(shader)

        # 4. Cached dual-axis ruler ticks & clickable bottom-left unit switch pill
        if show_ruler:
            if _DOCK_GPU_CACHE["ruler_minor_batch"] is not None:
                gpu.state.line_width_set(1.0)
                shader.bind()
                shader.uniform_float("color", (0.50, 0.56, 0.66, 0.60))
                _DOCK_GPU_CACHE["ruler_minor_batch"].draw(shader)

            if _DOCK_GPU_CACHE["ruler_major_batch"] is not None:
                gpu.state.line_width_set(1.3)
                shader.bind()
                shader.uniform_float("color", (0.80, 0.86, 0.95, 0.92))
                _DOCK_GPU_CACHE["ruler_major_batch"].draw(shader)

            if _DOCK_GPU_CACHE["ruler_axis_batch"] is not None:
                gpu.state.line_width_set(1.2)
                shader.bind()
                shader.uniform_float("color", (0.48, 0.56, 0.68, 0.95))
                _DOCK_GPU_CACHE["ruler_axis_batch"].draw(shader)

            if _DOCK_GPU_CACHE["unit_btn_fill"] is not None:
                is_u_hov = (hover_part == "UNIT_BTN")
                shader.bind()
                shader.uniform_float(
                    "color",
                    (0.30, 0.54, 0.84, 0.98) if is_u_hov else (0.20, 0.25, 0.34, 0.96),
                )
                _DOCK_GPU_CACHE["unit_btn_fill"].draw(shader)

            if _DOCK_GPU_CACHE["unit_btn_border"] is not None:
                is_u_hov = (hover_part == "UNIT_BTN")
                gpu.state.line_width_set(1.4 if is_u_hov else 1.0)
                shader.bind()
                shader.uniform_float(
                    "color",
                    (0.82, 0.93, 1.0, 1.0) if is_u_hov else (0.42, 0.52, 0.68, 0.90),
                )
                _DOCK_GPU_CACHE["unit_btn_border"].draw(shader)

        # 5. Crisp text labels (Header + Region names + Ruler graduations + Unit pill)
        font_id = 0
        hx0, hy0, hx1, hy1 = rects["header"]
        sheets = list_trim_sheet_images(scene)
        cur_img = get_active_trim_image(scene)
        n_sheets = len(sheets)

        if n_sheets >= 2:
            for btn_key in ("prev_btn", "next_btn"):
                b_btn = batch_for_shader(shader, "TRIS", {"pos": _make_rect_tris(rects[btn_key])})
                shader.bind()
                shader.uniform_float("color", (0.24, 0.28, 0.36, 0.92))
                b_btn.draw(shader)

        blf.size(font_id, max(10, int(round(11.0 * s))))
        if n_sheets >= 2:
            cur_idx = (sheets.index(cur_img) + 1) if (cur_img in sheets) else 1
            cur_name = cur_img.name if cur_img else "Trim"
            header_title = f"{cur_name} ({cur_idx}/{n_sheets})"
            lx0, ly0, lx1, ly1 = rects["prev_btn"]
            rx0, ry0, rx1, ry1 = rects["next_btn"]
            blf.color(font_id, 0.95, 0.98, 1.0, 1.0)
            blf.position(font_id, lx0 + 7 * s, ly0 + 5 * s, 0)
            blf.draw(font_id, "◀")
            blf.position(font_id, rx0 + 7 * s, ry0 + 5 * s, 0)
            blf.draw(font_id, "▶")
            tw, _th = blf.dimensions(font_id, header_title)
            mid_w = max(20.0, rx0 - lx1 - 8.0)
            if tw > mid_w:
                max_ch = max(4, int(mid_w / (8.5 * s)))
                header_title = header_title[:max_ch - 1] + "…"
                tw, _th = blf.dimensions(font_id, header_title)
            tx = lx1 + max(4.0, 0.5 * ((rx0 - lx1) - tw))
            blf.position(font_id, tx, hy0 + 6 * s, 0)
            blf.draw(font_id, header_title)
        else:
            blf.color(font_id, 0.92, 0.95, 1.0, 1.0)
            size_str = _format_sheet_total_size(res_w, res_h, td, ruler_unit)
            base_name = cur_img.name if cur_img else "Trim 分区图"
            title = f"{base_name} · {size_str}"
            tw, _th = blf.dimensions(font_id, title)
            max_hdr_w = max(40.0, (hx1 - hx0) - 14.0 * s)
            if tw > max_hdr_w:
                title = f"{base_name[:max(4, int(max_hdr_w / (9.0 * s)) - len(size_str) - 2)]}… · {size_str}"
            blf.position(font_id, hx0 + 7 * s, hy0 + 6 * s, 0)
            blf.draw(font_id, title)

        # Region labels inside map blocks
        blf.size(font_id, max(9, int(round(10.0 * s))))
        for lx, ly, txt, is_act in _DOCK_GPU_CACHE["labels"]:
            blf.color(font_id, 0.02, 0.02, 0.04, 0.88)
            blf.position(font_id, lx + 1, ly - 1, 0)
            blf.draw(font_id, txt)
            if is_act:
                blf.color(font_id, 1.0, 1.0, 0.78, 1.0)
            else:
                blf.color(font_id, 1.0, 1.0, 1.0, 0.95)
            blf.position(font_id, lx, ly, 0)
            blf.draw(font_id, txt)

        # Dual-axis ruler graduation numbers & bottom-left unit pill text
        if show_ruler:
            blf.size(font_id, max(8, int(round(9.0 * s))))
            blf.color(font_id, 0.78, 0.84, 0.92, 0.95)
            for rx_x, rx_y, rtxt in _DOCK_GPU_CACHE["ruler_labels_x"]:
                blf.position(font_id, rx_x, rx_y, 0)
                blf.draw(font_id, rtxt)
            for ry_x, ry_y, rtxt in _DOCK_GPU_CACHE["ruler_labels_y"]:
                blf.position(font_id, ry_x, ry_y, 0)
                blf.draw(font_id, rtxt)

            ub = rects.get("unit_btn")
            if ub is not None:
                ux0, uy0, ux1, uy1 = ub
                unit_txt = {"M": "m", "CM": "cm", "PX": "px"}.get(ruler_unit, "m")
                blf.size(font_id, max(9, int(round(9.5 * s))))
                tw, th = blf.dimensions(font_id, unit_txt)
                utx = ux0 + 0.5 * ((ux1 - ux0) - tw)
                uty = uy0 + 0.5 * ((uy1 - uy0) - th) + 0.5 * s
                blf.color(font_id, 1.0, 1.0, 1.0, 1.0)
                blf.position(font_id, utx, uty, 0)
                blf.draw(font_id, unit_txt)
    finally:
        gpu.state.line_width_set(1.0)
        gpu.state.blend_set("NONE")


def _on_load_pre(_dummy):
    DOCK_STATE["panel_drew_frame"].clear()
    DOCK_STATE["tab_active"].clear()
    DOCK_STATE["hover_rid"] = 0
    DOCK_STATE["hover_part"] = "NONE"
    _clear_dock_gpu_cache()


def register_picker_overlay():
    global _DRAW_HANDLER_DOCK
    if not bpy.app.background and _DRAW_HANDLER_DOCK is None:
        _DRAW_HANDLER_DOCK = bpy.types.SpaceView3D.draw_handler_add(
            _draw_docked_trim_map, (), "UI", "POST_PIXEL"
        )
    if _on_load_pre not in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.append(_on_load_pre)


def unregister_picker_overlay():
    global _DRAW_HANDLER_DOCK
    DOCK_STATE["panel_drew_frame"].clear()
    DOCK_STATE["tab_active"].clear()
    _clear_dock_gpu_cache()
    if _DRAW_HANDLER_DOCK is not None:
        try:
            bpy.types.SpaceView3D.draw_handler_remove(_DRAW_HANDLER_DOCK, "UI")
        except Exception:
            pass
        _DRAW_HANDLER_DOCK = None
    if _on_load_pre in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.remove(_on_load_pre)
