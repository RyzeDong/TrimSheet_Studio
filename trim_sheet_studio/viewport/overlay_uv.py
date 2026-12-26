# -*- coding: utf-8 -*-
"""
UV Editor GPU Overlay:
- Colored trim boxes + inner padding safety guides
- Live drag/create preview box & cyan magnetic alignment snap guides
- 8 crisp batched pixel-space resize handles on the active region when canvas drag mode is active
- HiDPI-scaled labels measured with blf.dimensions & floating live dimension HUD bubble
"""

import bpy
import gpu
import blf
from gpu_extras.batch import batch_for_shader

from ..core.layout_service import get_layout
from ..schema.layout_schema import compute_padded_rect_uv, get_region_by_id
from ..utils.uv_compat import (
    get_builtin_gpu_shader,
    get_line_shader,
    bind_line_shader,
    get_viewport_size,
)
from .dock_layout import get_dpi_scale, fit_text_to_width
from .uv_interact_state import UV_EDIT_STATE

_DRAW_HANDLER_UV_VIEW = None
_DRAW_HANDLER_UV_PIXEL = None
_UV_BATCH_CACHE = {"key": None, "fills": [], "borders": [], "pads": []}


def clear_uv_batch_cache():
    _UV_BATCH_CACHE["key"] = None
    _UV_BATCH_CACHE["fills"] = []
    _UV_BATCH_CACHE["borders"] = []
    _UV_BATCH_CACHE["pads"] = []


def _should_draw_in_image_editor(context, props):
    space = getattr(context, "space_data", None)
    if space is None:
        return True
    overlay = getattr(space, "overlay", None)
    if overlay is not None and not getattr(overlay, "show_overlays", True):
        return False
    mode = getattr(space, "mode", "UV")
    if mode == "UV":
        return True
    active_img = getattr(props, "active_image", None)
    space_img = getattr(space, "image", None)
    if mode == "VIEW" and active_img is not None and space_img == active_img:
        return True
    return False


def _draw_uv_boxes():
    context = bpy.context
    scene = getattr(context, "scene", None)
    props = getattr(scene, "tss_settings", None) if scene else None
    if props is None or not props.show_uv_overlay or not _should_draw_in_image_editor(context, props):
        return

    try:
        layout = get_layout(scene=scene)
    except ValueError:
        return

    regions = layout.get("regions", [])
    fill_shader = get_builtin_gpu_shader("UNIFORM_COLOR")
    line_shader, is_poly = get_line_shader(prefer_polyline=True)
    vp_size = get_viewport_size(context)

    active_rid = int(props.active_region_id)
    is_dragging_active = (
        UV_EDIT_STATE["active"]
        and UV_EDIT_STATE["drag_mode"] in ("MOVE", "RESIZE")
        and UV_EDIT_STATE["preview_rect_uv"] is not None
    )

    cache_key = (
        active_rid,
        is_dragging_active,
        UV_EDIT_STATE["preview_rect_uv"] if is_dragging_active else None,
        tuple((int(r["id"]), tuple(r["rect_uv"]), tuple(r["color"][:3]), int(r.get("padding_px", 0))) for r in regions),
        tuple(layout["resolution"]),
        is_poly,
    )
    if _UV_BATCH_CACHE["key"] != cache_key:
        fills = []
        borders = []
        pads = []
        for r in regions:
            rid = int(r["id"])
            is_active = rid == active_rid
            if is_active and is_dragging_active:
                u0, v0, u1, v1 = UV_EDIT_STATE["preview_rect_uv"]
            else:
                u0, v0, u1, v1 = r["rect_uv"]
            cr, cg, cb = r["color"][:3]

            fill_coords = [(u0, v0), (u1, v0), (u1, v1), (u0, v0), (u1, v1), (u0, v1)]
            fills.append(
                ((cr, cg, cb, 0.28 if is_active else 0.14), batch_for_shader(fill_shader, "TRIS", {"pos": fill_coords}))
            )

            border_coords = [(u0, v0), (u1, v0), (u1, v0), (u1, v1), (u1, v1), (u0, v1), (u0, v1), (u0, v0)]
            b_col = (1.0, 1.0, 1.0, 0.98) if is_active else (cr, cg, cb, 0.90)
            borders.append(
                (3.2 if is_active else 1.6, b_col, batch_for_shader(line_shader, "LINES", {"pos": border_coords}))
            )

            if not (is_active and is_dragging_active):
                pu0, pv0, pu1, pv1 = compute_padded_rect_uv(r, layout["resolution"])
                if (pu0 > u0 + 1e-6) or (pv0 > v0 + 1e-6):
                    pad_coords = [(pu0, pv0), (pu1, pv0), (pu1, pv0), (pu1, pv1), (pu1, pv1), (pu0, pv1), (pu0, pv1), (pu0, pv0)]
                    pads.append(batch_for_shader(fill_shader, "LINES", {"pos": pad_coords}))

        _UV_BATCH_CACHE["key"] = cache_key
        _UV_BATCH_CACHE["fills"] = fills
        _UV_BATCH_CACHE["borders"] = borders
        _UV_BATCH_CACHE["pads"] = pads

    prev_blend = gpu.state.blend_get()
    gpu.state.blend_set("ALPHA")
    try:
        for col, b_fill in _UV_BATCH_CACHE["fills"]:
            fill_shader.bind()
            fill_shader.uniform_float("color", col)
            b_fill.draw(fill_shader)

        for lw, col, b_border in _UV_BATCH_CACHE["borders"]:
            bind_line_shader(line_shader, is_poly, col, lw, vp_size)
            b_border.draw(line_shader)

        if _UV_BATCH_CACHE["pads"]:
            gpu.state.line_width_set(1.0)
            for b_pad in _UV_BATCH_CACHE["pads"]:
                fill_shader.bind()
                fill_shader.uniform_float("color", (1.0, 0.92, 0.35, 0.50))
                b_pad.draw(fill_shader)

        # Live drag-to-create preview box
        if UV_EDIT_STATE["active"] and UV_EDIT_STATE["drag_mode"] == "CREATE" and UV_EDIT_STATE["preview_rect_uv"]:
            u0, v0, u1, v1 = UV_EDIT_STATE["preview_rect_uv"]
            fill_coords = [(u0, v0), (u1, v0), (u1, v1), (u0, v0), (u1, v1), (u0, v1)]
            batch_cf = batch_for_shader(fill_shader, "TRIS", {"pos": fill_coords})
            fill_shader.bind()
            fill_shader.uniform_float("color", (0.20, 0.95, 0.55, 0.25))
            batch_cf.draw(fill_shader)

            border_coords = [(u0, v0), (u1, v0), (u1, v0), (u1, v1), (u1, v1), (u0, v1), (u0, v1), (u0, v0)]
            batch_cb = batch_for_shader(line_shader, "LINES", {"pos": border_coords})
            bind_line_shader(line_shader, is_poly, (0.25, 1.0, 0.58, 0.98), 2.8, vp_size)
            batch_cb.draw(line_shader)

        # Magnetic alignment smart guides (bright cyan spanning full UV tile)
        if UV_EDIT_STATE["active"]:
            guide_coords = []
            for gu in UV_EDIT_STATE["snap_guides_u"]:
                guide_coords.extend([(gu, -0.05), (gu, 1.05)])
            for gv in UV_EDIT_STATE["snap_guides_v"]:
                guide_coords.extend([(-0.05, gv), (1.05, gv)])
            if guide_coords:
                batch_g = batch_for_shader(line_shader, "LINES", {"pos": guide_coords})
                bind_line_shader(line_shader, is_poly, (0.15, 0.95, 1.0, 0.95), 2.0, vp_size)
                batch_g.draw(line_shader)
    finally:
        gpu.state.line_width_set(1.0)
        gpu.state.blend_set(prev_blend)


def _append_pixel_quad(tris_out, lines_out, cx, cy, half_size):
    x0, y0 = cx - half_size, cy - half_size
    x1, y1 = cx + half_size, cy + half_size
    tris_out.extend(((x0, y0), (x1, y0), (x1, y1), (x0, y0), (x1, y1), (x0, y1)))
    lines_out.extend(((x0, y0), (x1, y0), (x1, y0), (x1, y1), (x1, y1), (x0, y1), (x0, y1), (x0, y0)))


def _draw_uv_pixel_layer():
    context = bpy.context
    scene = getattr(context, "scene", None)
    props = getattr(scene, "tss_settings", None) if scene else None
    region = getattr(context, "region", None)
    if (
        props is None
        or not props.show_uv_overlay
        or region is None
        or not _should_draw_in_image_editor(context, props)
    ):
        return

    try:
        layout = get_layout(scene=scene)
    except ValueError:
        return

    regions = layout.get("regions", [])
    view2d = region.view2d
    active_rid = int(props.active_region_id)
    s = get_dpi_scale()
    fill_shader = get_builtin_gpu_shader("UNIFORM_COLOR")
    line_shader, is_poly = get_line_shader(prefer_polyline=True)
    vp_size = get_viewport_size(context)

    # 1. Draw crisp HiDPI region labels measured with blf.dimensions
    font_id = 0
    main_px = max(11, int(round(13.0 * s)))
    sub_px = max(9, int(round(11.0 * s)))
    blf.size(font_id, main_px)
    is_dragging_active = (
        UV_EDIT_STATE["active"]
        and UV_EDIT_STATE["drag_mode"] in ("MOVE", "RESIZE")
        and UV_EDIT_STATE["preview_rect_uv"] is not None
    )

    for r in regions:
        rid = int(r["id"])
        is_active = rid == active_rid
        if is_active and is_dragging_active:
            u0, v0, u1, v1 = UV_EDIT_STATE["preview_rect_uv"]
            res_w, res_h = layout["resolution"]
            td = max(1.0, float(layout["texel_density_px_per_m"]))
            pw = (u1 - u0) * res_w / td
            ph = (v1 - v0) * res_h / td
        else:
            u0, v0, u1, v1 = r["rect_uv"]
            pw, ph = r.get("physical_size_m", [0.0, 0.0])

        x0, y0 = view2d.view_to_region(u0, v0, clip=False)
        x1, y1 = view2d.view_to_region(u1, v1, clip=False)
        box_w = abs(x1 - x0)
        box_h = abs(y1 - y0)
        if box_w < 26 * s or box_h < 16 * s:
            continue

        max_w = max(12.0, box_w - 10.0 * s)
        full_label = f"#{rid} {r['name']}"
        if blf.dimensions(font_id, full_label)[0] <= max_w:
            label = full_label
        else:
            short_id = f"#{rid}"
            label = (
                fit_text_to_width(font_id, full_label, max_w)
                if blf.dimensions(font_id, short_id)[0] + 18 * s <= max_w
                else short_id
            )
        sub = f"{pw:g}m × {ph:g}m" if (box_h >= 36 * s and box_w >= 82 * s) else ""

        tx = min(x0, x1) + 6 * s
        ty = max(y0, y1) - (main_px + 5 * s)
        blf.color(font_id, 1.0 if is_active else 0.96, 1.0 if is_active else 0.96, 0.72 if is_active else 0.96, 1.0 if is_active else 0.92)
        blf.position(font_id, tx, ty, 0)
        blf.draw(font_id, label)

        if sub:
            blf.size(font_id, sub_px)
            blf.color(font_id, 0.85, 0.92, 1.0, 0.85)
            blf.position(font_id, tx, ty - (sub_px + 3 * s), 0)
            blf.draw(font_id, sub)
            blf.size(font_id, main_px)

    # 2. Draw batched 8 resize handles on active region while canvas drag mode is active
    if UV_EDIT_STATE["active"]:
        prev_blend = gpu.state.blend_get()
        gpu.state.blend_set("ALPHA")
        try:
            active_reg = get_region_by_id(layout, active_rid)
            if active_reg is not None:
                if is_dragging_active:
                    u0, v0, u1, v1 = UV_EDIT_STATE["preview_rect_uv"]
                else:
                    u0, v0, u1, v1 = active_reg["rect_uv"]
                x0, y0 = view2d.view_to_region(u0, v0, clip=False)
                x1, y1 = view2d.view_to_region(u1, v1, clip=False)
                lx, rx = min(x0, x1), max(x0, x1)
                by, ty = min(y0, y1), max(y0, y1)
                mx_c, my_c = 0.5 * (lx + rx), 0.5 * (by + ty)

                handles = (
                    ("BL", lx, by), ("BR", rx, by), ("TL", lx, ty), ("TR", rx, ty),
                    ("L", lx, my_c), ("R", rx, my_c), ("B", mx_c, by), ("T", mx_c, ty),
                )
                hov = UV_EDIT_STATE["hover_handle"]
                norm_tris, hov_tris, all_lines = [], [], []
                for tag, hx, hy in handles:
                    is_hov = UV_EDIT_STATE["hover_region_id"] == active_rid and hov == tag
                    half = (5.5 if is_hov else 4.5) * s
                    _append_pixel_quad(hov_tris if is_hov else norm_tris, all_lines, hx, hy, half)

                if norm_tris:
                    b_nf = batch_for_shader(fill_shader, "TRIS", {"pos": norm_tris})
                    fill_shader.bind()
                    fill_shader.uniform_float("color", (1.0, 1.0, 1.0, 0.98))
                    b_nf.draw(fill_shader)
                if hov_tris:
                    b_hf = batch_for_shader(fill_shader, "TRIS", {"pos": hov_tris})
                    fill_shader.bind()
                    fill_shader.uniform_float("color", (0.18, 0.96, 0.48, 1.0))
                    b_hf.draw(fill_shader)
                if all_lines:
                    b_hl = batch_for_shader(line_shader, "LINES", {"pos": all_lines})
                    bind_line_shader(line_shader, is_poly, (0.05, 0.05, 0.08, 1.0), 1.5, vp_size)
                    b_hl.draw(line_shader)

            # 3. Draw floating dimension HUD bubble near cursor during drag
            hud = UV_EDIT_STATE.get("hud_text")
            pos = UV_EDIT_STATE.get("hud_pos_px")
            if hud and pos:
                blf.size(font_id, main_px)
                tw, th = blf.dimensions(font_id, hud)
                bx0 = min(region.width - tw - 20 * s, max(8 * s, pos[0]))
                by0 = min(region.height - th - 16 * s, max(8 * s, pos[1]))
                bx1 = bx0 + tw + 14 * s
                by1 = by0 + th + 10 * s
                tris = [(bx0, by0), (bx1, by0), (bx1, by1), (bx0, by0), (bx1, by1), (bx0, by1)]
                b_bg = batch_for_shader(fill_shader, "TRIS", {"pos": tris})
                fill_shader.bind()
                fill_shader.uniform_float("color", (0.08, 0.10, 0.14, 0.88))
                b_bg.draw(fill_shader)

                blf.color(font_id, 0.95, 1.0, 0.88, 1.0)
                blf.position(font_id, bx0 + 7 * s, by0 + 5 * s, 0)
                blf.draw(font_id, hud)
        finally:
            gpu.state.line_width_set(1.0)
            gpu.state.blend_set(prev_blend)


def register_uv_overlay():
    global _DRAW_HANDLER_UV_VIEW, _DRAW_HANDLER_UV_PIXEL
    if bpy.app.background:
        return
    if _DRAW_HANDLER_UV_VIEW is None:
        _DRAW_HANDLER_UV_VIEW = bpy.types.SpaceImageEditor.draw_handler_add(
            _draw_uv_boxes, (), "WINDOW", "POST_VIEW"
        )
    if _DRAW_HANDLER_UV_PIXEL is None:
        _DRAW_HANDLER_UV_PIXEL = bpy.types.SpaceImageEditor.draw_handler_add(
            _draw_uv_pixel_layer, (), "WINDOW", "POST_PIXEL"
        )


def unregister_uv_overlay():
    global _DRAW_HANDLER_UV_VIEW, _DRAW_HANDLER_UV_PIXEL
    clear_uv_batch_cache()
    if _DRAW_HANDLER_UV_VIEW is not None:
        try:
            bpy.types.SpaceImageEditor.draw_handler_remove(_DRAW_HANDLER_UV_VIEW, "WINDOW")
        except (RuntimeError, ValueError):
            pass
        _DRAW_HANDLER_UV_VIEW = None
    if _DRAW_HANDLER_UV_PIXEL is not None:
        try:
            bpy.types.SpaceImageEditor.draw_handler_remove(_DRAW_HANDLER_UV_PIXEL, "WINDOW")
        except (RuntimeError, ValueError):
            pass
        _DRAW_HANDLER_UV_PIXEL = None
