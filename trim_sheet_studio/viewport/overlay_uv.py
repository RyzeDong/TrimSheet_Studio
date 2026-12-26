# -*- coding: utf-8 -*-
"""
UV Editor GPU Overlay:
- Colored trim boxes + inner padding safety guides
- Live drag/create preview box & cyan magnetic alignment snap guides
- 8 crisp pixel-space resize handles on the active region when canvas drag mode is active
- Floating live dimension HUD bubble next to cursor while dragging
"""

import bpy
import gpu
import blf
from gpu_extras.batch import batch_for_shader

from ..core.layout_service import get_layout
from ..schema.layout_schema import compute_padded_rect_uv, get_region_by_id
from ..utils.uv_compat import get_builtin_gpu_shader
from .uv_interact_state import UV_EDIT_STATE

_DRAW_HANDLER_UV_VIEW = None
_DRAW_HANDLER_UV_PIXEL = None
_UV_BATCH_CACHE = {"key": None, "fills": [], "borders": [], "pads": []}


def _clear_uv_batch_cache():
    _UV_BATCH_CACHE["key"] = None
    _UV_BATCH_CACHE["fills"] = []
    _UV_BATCH_CACHE["borders"] = []
    _UV_BATCH_CACHE["pads"] = []


def _draw_uv_boxes():
    context = bpy.context
    scene = getattr(context, "scene", None)
    props = getattr(scene, "tss_settings", None) if scene else None
    if props is None or not props.show_uv_overlay:
        return

    layout = get_layout(scene=scene)
    regions = layout.get("regions", [])
    shader = get_builtin_gpu_shader("UNIFORM_COLOR")
    active_rid = int(props.active_region_id)
    is_dragging_active = (
        UV_EDIT_STATE["active"]
        and UV_EDIT_STATE["drag_mode"] in ("MOVE", "RESIZE")
        and UV_EDIT_STATE["preview_rect_uv"] is not None
    )

    # Rebuild static UV region GPUBatches ONLY when layout/selection/drag changes (0 VBO churn while moving UVs!)
    cache_key = (
        active_rid,
        is_dragging_active,
        UV_EDIT_STATE["preview_rect_uv"] if is_dragging_active else None,
        tuple((int(r["id"]), tuple(r["rect_uv"]), tuple(r["color"][:3]), int(r.get("padding_px", 0))) for r in regions),
        tuple(layout["resolution"]),
    )
    if _UV_BATCH_CACHE["key"] != cache_key:
        fills = []
        borders = []
        pads = []
        for r in regions:
            rid = int(r["id"])
            is_active = (rid == active_rid)
            if is_active and is_dragging_active:
                u0, v0, u1, v1 = UV_EDIT_STATE["preview_rect_uv"]
            else:
                u0, v0, u1, v1 = r["rect_uv"]
            cr, cg, cb = r["color"][:3]

            fill_coords = [(u0, v0), (u1, v0), (u1, v1), (u0, v0), (u1, v1), (u0, v1)]
            fills.append(((cr, cg, cb, 0.28 if is_active else 0.14), batch_for_shader(shader, "TRIS", {"pos": fill_coords})))

            border_coords = [(u0, v0), (u1, v0), (u1, v0), (u1, v1), (u1, v1), (u0, v1), (u0, v1), (u0, v0)]
            b_col = (1.0, 1.0, 1.0, 0.98) if is_active else (cr, cg, cb, 0.90)
            borders.append((3.2 if is_active else 1.6, b_col, batch_for_shader(shader, "LINES", {"pos": border_coords})))

            if not (is_active and is_dragging_active):
                pu0, pv0, pu1, pv1 = compute_padded_rect_uv(r, layout["resolution"])
                if (pu0 > u0 + 1e-6) or (pv0 > v0 + 1e-6):
                    pad_coords = [(pu0, pv0), (pu1, pv0), (pu1, pv0), (pu1, pv1), (pu1, pv1), (pu0, pv1), (pu0, pv1), (pu0, pv0)]
                    pads.append(batch_for_shader(shader, "LINES", {"pos": pad_coords}))

        _UV_BATCH_CACHE["key"] = cache_key
        _UV_BATCH_CACHE["fills"] = fills
        _UV_BATCH_CACHE["borders"] = borders
        _UV_BATCH_CACHE["pads"] = pads

    gpu.state.blend_set("ALPHA")
    try:
        for col, b_fill in _UV_BATCH_CACHE["fills"]:
            shader.bind()
            shader.uniform_float("color", col)
            b_fill.draw(shader)

        for lw, col, b_border in _UV_BATCH_CACHE["borders"]:
            gpu.state.line_width_set(lw)
            shader.bind()
            shader.uniform_float("color", col)
            b_border.draw(shader)

        if _UV_BATCH_CACHE["pads"]:
            gpu.state.line_width_set(1.0)
            for b_pad in _UV_BATCH_CACHE["pads"]:
                shader.bind()
                shader.uniform_float("color", (1.0, 0.92, 0.35, 0.50))
                b_pad.draw(shader)

        # Live drag-to-create preview box
        if UV_EDIT_STATE["active"] and UV_EDIT_STATE["drag_mode"] == "CREATE" and UV_EDIT_STATE["preview_rect_uv"]:
            u0, v0, u1, v1 = UV_EDIT_STATE["preview_rect_uv"]
            fill_coords = [(u0, v0), (u1, v0), (u1, v1), (u0, v0), (u1, v1), (u0, v1)]
            batch_cf = batch_for_shader(shader, "TRIS", {"pos": fill_coords})
            shader.bind()
            shader.uniform_float("color", (0.20, 0.95, 0.55, 0.25))
            batch_cf.draw(shader)

            border_coords = [(u0, v0), (u1, v0), (u1, v0), (u1, v1), (u1, v1), (u0, v1), (u0, v1), (u0, v0)]
            gpu.state.line_width_set(2.8)
            batch_cb = batch_for_shader(shader, "LINES", {"pos": border_coords})
            shader.bind()
            shader.uniform_float("color", (0.25, 1.0, 0.58, 0.98))
            batch_cb.draw(shader)

        # Magnetic alignment smart guides (bright cyan spanning full UV tile)
        if UV_EDIT_STATE["active"]:
            guide_coords = []
            for gu in UV_EDIT_STATE["snap_guides_u"]:
                guide_coords.extend([(gu, -0.05), (gu, 1.05)])
            for gv in UV_EDIT_STATE["snap_guides_v"]:
                guide_coords.extend([(-0.05, gv), (1.05, gv)])
            if guide_coords:
                gpu.state.line_width_set(2.0)
                batch_g = batch_for_shader(shader, "LINES", {"pos": guide_coords})
                shader.bind()
                shader.uniform_float("color", (0.15, 0.95, 1.0, 0.95))
                batch_g.draw(shader)
    finally:
        gpu.state.line_width_set(1.0)
        gpu.state.blend_set("NONE")


def _draw_pixel_quad(shader, cx, cy, half_size, fill_rgba, border_rgba):
    x0, y0 = cx - half_size, cy - half_size
    x1, y1 = cx + half_size, cy + half_size
    tris = [(x0, y0), (x1, y0), (x1, y1), (x0, y0), (x1, y1), (x0, y1)]
    b_fill = batch_for_shader(shader, "TRIS", {"pos": tris})
    shader.bind()
    shader.uniform_float("color", fill_rgba)
    b_fill.draw(shader)

    lines = [(x0, y0), (x1, y0), (x1, y0), (x1, y1), (x1, y1), (x0, y1), (x0, y1), (x0, y0)]
    gpu.state.line_width_set(1.5)
    b_line = batch_for_shader(shader, "LINES", {"pos": lines})
    shader.bind()
    shader.uniform_float("color", border_rgba)
    b_line.draw(shader)


def _draw_uv_pixel_layer():
    context = bpy.context
    scene = getattr(context, "scene", None)
    props = getattr(scene, "tss_settings", None) if scene else None
    region = getattr(context, "region", None)
    if props is None or not props.show_uv_overlay or region is None:
        return

    layout = get_layout(scene=scene)
    regions = layout.get("regions", [])
    view2d = region.view2d
    active_rid = int(props.active_region_id)
    shader = get_builtin_gpu_shader("UNIFORM_COLOR")

    # 1. Draw crisp region labels
    font_id = 0
    blf.size(font_id, 13)
    is_dragging_active = (
        UV_EDIT_STATE["active"]
        and UV_EDIT_STATE["drag_mode"] in ("MOVE", "RESIZE")
        and UV_EDIT_STATE["preview_rect_uv"] is not None
    )

    for r in regions:
        rid = int(r["id"])
        is_active = (rid == active_rid)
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
        if box_w < 26 or box_h < 16:
            continue

        label = f"#{rid} {r['name']}"
        max_chars = max(3, int((box_w - 10) / 10))
        if len(label) > max_chars:
            label = f"#{rid}"
        sub = f"{pw:g}m × {ph:g}m" if (box_h >= 36 and box_w >= 82) else ""

        tx = min(x0, x1) + 6
        ty = max(y0, y1) - 18
        if is_active:
            blf.color(font_id, 1.0, 1.0, 0.72, 1.0)
        else:
            blf.color(font_id, 0.96, 0.96, 0.96, 0.92)
        blf.position(font_id, tx, ty, 0)
        blf.draw(font_id, label)

        if sub:
            blf.size(font_id, 11)
            blf.color(font_id, 0.85, 0.92, 1.0, 0.85)
            blf.position(font_id, tx, ty - 14, 0)
            blf.draw(font_id, sub)
            blf.size(font_id, 13)

    # 2. Draw 8 resize handles on active region while canvas drag mode is active
    if UV_EDIT_STATE["active"]:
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
                for tag, hx, hy in handles:
                    is_hov = (UV_EDIT_STATE["hover_region_id"] == active_rid and hov == tag)
                    fill = (0.18, 0.96, 0.48, 1.0) if is_hov else (1.0, 1.0, 1.0, 0.98)
                    _draw_pixel_quad(shader, hx, hy, 5.5 if is_hov else 4.5, fill, (0.05, 0.05, 0.08, 1.0))

            # 3. Draw floating dimension HUD bubble near cursor during drag
            hud = UV_EDIT_STATE.get("hud_text")
            pos = UV_EDIT_STATE.get("hud_pos_px")
            if hud and pos:
                blf.size(font_id, 13)
                tw, th = blf.dimensions(font_id, hud)
                bx0 = min(region.width - tw - 20, max(8, pos[0]))
                by0 = min(region.height - th - 16, max(8, pos[1]))
                bx1 = bx0 + tw + 14
                by1 = by0 + th + 10
                tris = [(bx0, by0), (bx1, by0), (bx1, by1), (bx0, by0), (bx1, by1), (bx0, by1)]
                b_bg = batch_for_shader(shader, "TRIS", {"pos": tris})
                shader.bind()
                shader.uniform_float("color", (0.08, 0.10, 0.14, 0.88))
                b_bg.draw(shader)

                blf.color(font_id, 0.95, 1.0, 0.88, 1.0)
                blf.position(font_id, bx0 + 7, by0 + 5, 0)
                blf.draw(font_id, hud)
        finally:
            gpu.state.line_width_set(1.0)
            gpu.state.blend_set("NONE")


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
    _clear_uv_batch_cache()
    if _DRAW_HANDLER_UV_VIEW is not None:
        try:
            bpy.types.SpaceImageEditor.draw_handler_remove(_DRAW_HANDLER_UV_VIEW, "WINDOW")
        except Exception:
            pass
        _DRAW_HANDLER_UV_VIEW = None
    if _DRAW_HANDLER_UV_PIXEL is not None:
        try:
            bpy.types.SpaceImageEditor.draw_handler_remove(_DRAW_HANDLER_UV_PIXEL, "WINDOW")
        except Exception:
            pass
        _DRAW_HANDLER_UV_PIXEL = None
