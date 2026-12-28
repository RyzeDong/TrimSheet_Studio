# -*- coding: utf-8 -*-
"""
Fixed Bottom Docked Visual Trim Map inside the 3D Viewport N-Panel (`UI` Region).

- Per-region GPUBatch caching (zero VBO churn even with multiple 3D Viewports or multi-sheet pagers)
- Native TRIS texture quads & POLYLINE_UNIFORM_COLOR thick lines for Metal/Vulkan/Core Profile
- Persistent load_pre cleanup and graceful handling of corrupt/future-version sheet layouts
"""

from collections import OrderedDict
import bpy
import gpu
import blf
from gpu_extras.batch import batch_for_shader

from ..core.layout_service import get_layout, get_active_trim_image, list_trim_sheet_images
from ..schema.layout_schema import get_region_by_id
from ..utils.uv_compat import (
    get_builtin_gpu_shader,
    get_line_shader,
    bind_line_shader,
    get_viewport_size,
)
from .dock_layout import (  # re-exported for backward compatibility
    get_dock_map_rects,
    hit_test_dock_map,
    make_rect_tris,
    make_rect_lines,
    format_sheet_total_size,
    fit_text_to_width,
    build_ruler_geometry,
)

_DRAW_HANDLER_DOCK = None
_MAX_CACHED_REGIONS = 8
_DOCK_GPU_CACHES = OrderedDict()  # region_ptr -> cache dict

DOCK_STATE = {
    "panel_drew_frame": {},   # region_ptr -> bool (latched True in Panel.draw, consumed in POST_PIXEL)
    "tab_active": {},         # region_ptr -> bool (persistent across idle)
    "hover_region_ptr": 0,    # region_ptr currently hovered
    "hover_rid": 0,           # currently hovered region ID (0 = none)
    "hover_part": "NONE",     # 'NONE' | 'MAP' | 'UNIT_BTN' | 'PREV_SHEET' | 'NEXT_SHEET' | 'PANEL'
}


def reset_dock_state():
    """Clear all docked map state and per-region GPU caches."""
    DOCK_STATE["panel_drew_frame"].clear()
    DOCK_STATE["tab_active"].clear()
    DOCK_STATE["hover_region_ptr"] = 0
    DOCK_STATE["hover_rid"] = 0
    DOCK_STATE["hover_part"] = "NONE"
    _DOCK_GPU_CACHES.clear()


def clear_dock_hover(region_ptr=None):
    """Clear hover state if matching `region_ptr` (or unconditionally when None). Returns True if changed."""
    if region_ptr is not None and DOCK_STATE["hover_region_ptr"] != region_ptr:
        return False
    changed = DOCK_STATE["hover_rid"] != 0 or DOCK_STATE["hover_part"] != "NONE"
    DOCK_STATE["hover_region_ptr"] = 0
    DOCK_STATE["hover_rid"] = 0
    DOCK_STATE["hover_part"] = "NONE"
    return changed


def mark_dock_panel_visible(region):
    """Called from Panel.draw() (pure Python memory dict, zero Blender ID mutation)."""
    if region is not None:
        ptr = region.as_pointer()
        DOCK_STATE["panel_drew_frame"][ptr] = True
        DOCK_STATE["tab_active"][ptr] = True


def is_dock_visible_in_region(region, scene=None):
    """Return True iff the Trim Sheet N-panel tab is active in `region` and dock map is enabled."""
    if region is None or region.type != "UI":
        return False
    sc = scene or getattr(bpy.context, "scene", None)
    props = getattr(sc, "tss_settings", None) if sc else None
    if props is None or not getattr(props, "show_docked_map", True):
        return False
    return bool(DOCK_STATE["tab_active"].get(region.as_pointer(), False))


def _ensure_dock_gpu_cache(
    region_ptr,
    rects,
    regions,
    active_rid,
    has_tex,
    show_ruler,
    ruler_unit,
    n_sheets,
    res_w,
    res_h,
    td,
    shader,
    line_shader,
    img_shader,
):
    """Build and cache all GPU batches for one UI region ONLY when its state changes."""
    cache_key = (
        rects["panel"],
        rects["map"],
        active_rid,
        has_tex,
        show_ruler,
        ruler_unit,
        n_sheets >= 2,
        int(res_w),
        int(res_h),
        round(float(td), 2),
        tuple(
            (
                int(r["id"]),
                r["name"],
                tuple(r["rect_uv"]),
                tuple(r["color"][:3]),
                r["tile_mode"],
                r.get("rules", {}).get("role"),
                r.get("rules", {}).get("fixed_height"),
            )
            for r in regions
        ),
    )
    existing = _DOCK_GPU_CACHES.get(region_ptr)
    if existing is not None and existing["key"] == cache_key:
        _DOCK_GPU_CACHES.move_to_end(region_ptr)
        return existing

    frame_fills = [
        ((0.11, 0.12, 0.15, 0.96), batch_for_shader(shader, "TRIS", {"pos": make_rect_tris(rects["panel"])})),
        ((0.16, 0.18, 0.23, 0.98), batch_for_shader(shader, "TRIS", {"pos": make_rect_tris(rects["header"])})),
        ((0.14, 0.14, 0.16, 1.00), batch_for_shader(shader, "TRIS", {"pos": make_rect_tris(rects["map"])})),
    ]
    if show_ruler and rects.get("ruler_x") and rects.get("ruler_y"):
        frame_fills.append(
            ((0.09, 0.10, 0.13, 0.98), batch_for_shader(shader, "TRIS", {"pos": make_rect_tris(rects["ruler_x"])}))
        )
        frame_fills.append(
            ((0.09, 0.10, 0.13, 0.98), batch_for_shader(shader, "TRIS", {"pos": make_rect_tris(rects["ruler_y"])}))
        )

    pager_batch = None
    if n_sheets >= 2:
        pager_tris = make_rect_tris(rects["prev_btn"]) + make_rect_tris(rects["next_btn"])
        pager_batch = batch_for_shader(shader, "TRIS", {"pos": pager_tris})

    frame_border = (
        (0.34, 0.40, 0.50, 0.95),
        1.4,
        batch_for_shader(line_shader, "LINES", {"pos": make_rect_lines(rects["panel"])}),
    )

    mx0, my0, mx1, my1 = rects["map"]
    mw = mx1 - mx0
    mh = my1 - my0

    img_batch = None
    if img_shader is not None:
        img_batch = batch_for_shader(
            img_shader,
            "TRIS",
            {
                "pos": ((mx0, my0), (mx1, my0), (mx1, my1), (mx0, my0), (mx1, my1), (mx0, my1)),
                "texCoord": ((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 0.0), (1.0, 1.0), (0.0, 1.0)),
            },
        )

    region_fills = []
    region_borders = []
    labels = []
    font_size = max(9, round(10.0 * rects["dpi_scale"]))
    blf.size(0, font_size)

    for r in regions:
        rid = int(r["id"])
        u0, v0, u1, v1 = r["rect_uv"]
        bx0 = mx0 + u0 * mw
        by0 = my0 + v0 * mh
        bx1 = mx0 + u1 * mw
        by1 = my0 + v1 * mh
        box_r = (bx0, by0, bx1, by1)

        cr, cg, cb = r["color"][:3]
        is_act = rid == active_rid
        fill_a = (0.24 if is_act else 0.10) if has_tex else (0.42 if is_act else 0.28)

        region_fills.append(
            ((cr, cg, cb, fill_a), batch_for_shader(shader, "TRIS", {"pos": make_rect_tris(box_r)}))
        )
        if is_act:
            region_borders.append(
                ((1.0, 0.94, 0.38, 1.0), 2.5, batch_for_shader(line_shader, "LINES", {"pos": make_rect_lines(box_r)}))
            )
        else:
            region_borders.append(
                ((cr, cg, cb, 0.90), 1.3, batch_for_shader(line_shader, "LINES", {"pos": make_rect_lines(box_r)}))
            )

        bw = bx1 - bx0
        bh = by1 - by0
        if bw >= 14 and bh >= 12:
            mode = r.get("rules", {}).get("role", r.get("tile_mode", "TILE_U"))
            tag = {
                "FIT_LOCKED": "单块",
                "TILE_U": "定高" if r.get("rules", {}).get("fixed_height") else "横铺",
                "TILE_V": "纵铺",
                "TILE_UV": "四方",
            }.get(mode, "横铺")
            pw, ph = r.get("physical_size_m", [0.0, 0.0])
            size_tag = f"{pw:g}×{ph:g}m"
            name_str = r["name"]
            already_matches = (
                f"({ph:g}m)" in name_str
                or f"({ph:.1f}m)" in name_str
                or size_tag in name_str
            )
            full_label = f"#{rid} {tag} · {name_str}" if already_matches else f"#{rid} {tag} · {name_str} ({size_tag})"
            choices = (
                full_label,
                f"#{rid} {tag} · {name_str}",
                f"#{rid} {tag}",
                f"{rid}{tag}",
                f"#{rid}",
            )
            txt = next((t for t in choices if blf.dimensions(0, t)[0] <= bw - 5), "")
            if txt and bh >= font_size + 2:
                labels.append((bx0 + 3, by1 - font_size - 2, txt, is_act))

    ruler_axis_batch = None
    ruler_major_batch = None
    ruler_minor_batch = None
    unit_btn_fill = None
    unit_btn_border = None
    labels_x = []
    labels_y = []

    if show_ruler and rects.get("ruler_x") and rects.get("ruler_y"):
        axis_lines, major_lines, minor_lines, labels_x, labels_y = build_ruler_geometry(
            rects, res_w, res_h, td, ruler_unit
        )
        if axis_lines:
            ruler_axis_batch = batch_for_shader(line_shader, "LINES", {"pos": axis_lines})
        if major_lines:
            ruler_major_batch = batch_for_shader(line_shader, "LINES", {"pos": major_lines})
        if minor_lines:
            ruler_minor_batch = batch_for_shader(shader, "LINES", {"pos": minor_lines})
        if rects.get("unit_btn"):
            unit_btn_fill = batch_for_shader(shader, "TRIS", {"pos": make_rect_tris(rects["unit_btn"])})
            unit_btn_border = batch_for_shader(line_shader, "LINES", {"pos": make_rect_lines(rects["unit_btn"])})

    entry = {
        "key": cache_key,
        "frame_fills": frame_fills,
        "pager_batch": pager_batch,
        "frame_border": frame_border,
        "img_batch": img_batch,
        "region_fills": region_fills,
        "region_borders": region_borders,
        "ruler_axis_batch": ruler_axis_batch,
        "ruler_major_batch": ruler_major_batch,
        "ruler_minor_batch": ruler_minor_batch,
        "unit_btn_fill": unit_btn_fill,
        "unit_btn_border": unit_btn_border,
        "ruler_labels_x": labels_x,
        "ruler_labels_y": labels_y,
        "labels": labels,
    }
    _DOCK_GPU_CACHES[region_ptr] = entry
    _DOCK_GPU_CACHES.move_to_end(region_ptr)
    while len(_DOCK_GPU_CACHES) > _MAX_CACHED_REGIONS:
        _DOCK_GPU_CACHES.popitem(last=False)
    return entry


def _draw_dock_base(cache, shader, line_shader, is_poly, vp_size, has_tex, img_shader, tex):
    for rgba, batch in cache["frame_fills"]:
        shader.bind()
        shader.uniform_float("color", rgba)
        batch.draw(shader)

    if cache["frame_border"] is not None:
        rgba, lw, batch = cache["frame_border"]
        bind_line_shader(line_shader, is_poly, rgba, lw, vp_size)
        batch.draw(line_shader)

    if has_tex and cache["img_batch"] is not None:
        img_shader.bind()
        img_shader.uniform_sampler("image", tex)
        cache["img_batch"].draw(img_shader)

    for rgba, batch in cache["region_fills"]:
        shader.bind()
        shader.uniform_float("color", rgba)
        batch.draw(shader)

    for rgba, lw, batch in cache["region_borders"]:
        bind_line_shader(line_shader, is_poly, rgba, lw, vp_size)
        batch.draw(line_shader)


def _draw_dock_hover(region_ptr, rects, layout, show_ruler, shader, line_shader, is_poly, vp_size):
    if DOCK_STATE.get("hover_region_ptr", 0) != region_ptr:
        return
    hover_rid = int(DOCK_STATE.get("hover_rid", 0))
    if hover_rid <= 0:
        return
    h_reg = get_region_by_id(layout, hover_rid)
    if h_reg is None:
        return

    s = rects.get("dpi_scale", 1.0)
    mx0, my0, mx1, my1 = rects["map"]
    mw = mx1 - mx0
    mh = my1 - my0
    u0, v0, u1, v1 = h_reg["rect_uv"]
    bx0, by0 = mx0 + u0 * mw, my0 + v0 * mh
    bx1, by1 = mx0 + u1 * mw, my0 + v1 * mh
    hbox = (bx0, by0, bx1, by1)

    b_hf = batch_for_shader(shader, "TRIS", {"pos": make_rect_tris(hbox)})
    shader.bind()
    shader.uniform_float("color", (1.0, 1.0, 1.0, 0.26))
    b_hf.draw(shader)

    b_hb = batch_for_shader(line_shader, "LINES", {"pos": make_rect_lines(hbox)})
    bind_line_shader(line_shader, is_poly, (1.0, 1.0, 1.0, 1.0), 3.0, vp_size)
    b_hb.draw(line_shader)

    if show_ruler and rects.get("ruler_x") and rects.get("ruler_y"):
        bar_t = 3.0 * s
        span_tris = make_rect_tris((bx0, my0 - bar_t, bx1, my0)) + make_rect_tris((mx0 - bar_t, by0, mx0, by1))
        b_sp = batch_for_shader(shader, "TRIS", {"pos": span_tris})
        shader.bind()
        shader.uniform_float("color", (0.35, 0.85, 1.0, 0.92))
        b_sp.draw(shader)


def _draw_dock_rulers(region_ptr, cache, shader, line_shader, is_poly, vp_size):
    is_u_hov = (
        DOCK_STATE.get("hover_region_ptr", 0) == region_ptr
        and DOCK_STATE.get("hover_part", "NONE") == "UNIT_BTN"
    )
    if cache["ruler_minor_batch"] is not None:
        gpu.state.line_width_set(1.0)
        shader.bind()
        shader.uniform_float("color", (0.50, 0.56, 0.66, 0.60))
        cache["ruler_minor_batch"].draw(shader)

    if cache["ruler_major_batch"] is not None:
        bind_line_shader(line_shader, is_poly, (0.80, 0.86, 0.95, 0.92), 1.3, vp_size)
        cache["ruler_major_batch"].draw(line_shader)

    if cache["ruler_axis_batch"] is not None:
        bind_line_shader(line_shader, is_poly, (0.48, 0.56, 0.68, 0.95), 1.2, vp_size)
        cache["ruler_axis_batch"].draw(line_shader)

    if cache["unit_btn_fill"] is not None:
        shader.bind()
        shader.uniform_float("color", (0.30, 0.54, 0.84, 0.98) if is_u_hov else (0.20, 0.25, 0.34, 0.96))
        cache["unit_btn_fill"].draw(shader)

    if cache["unit_btn_border"] is not None:
        bind_line_shader(
            line_shader,
            is_poly,
            (0.82, 0.93, 1.0, 1.0) if is_u_hov else (0.42, 0.52, 0.68, 0.90),
            1.4 if is_u_hov else 1.0,
            vp_size,
        )
        cache["unit_btn_border"].draw(line_shader)


def _draw_dock_text(cache, rects, scene, show_ruler, ruler_unit, res_w, res_h, td, shader):
    font_id = 0
    s = rects.get("dpi_scale", 1.0)
    hx0, hy0, hx1, hy1 = rects["header"]
    sheets = list_trim_sheet_images(scene)
    cur_img = get_active_trim_image(scene)
    n_sheets = len(sheets)

    if n_sheets >= 2 and cache["pager_batch"] is not None:
        shader.bind()
        shader.uniform_float("color", (0.24, 0.28, 0.36, 0.92))
        cache["pager_batch"].draw(shader)

    blf.size(font_id, max(10, int(round(11.0 * s))))
    if n_sheets >= 2:
        cur_idx = (sheets.index(cur_img) + 1) if (cur_img in sheets) else 1
        cur_name = cur_img.name if cur_img else "Trim"
        lx0, ly0, lx1, _ly1 = rects["prev_btn"]
        rx0, ry0, _rx1, _ry1 = rects["next_btn"]
        blf.color(font_id, 0.95, 0.98, 1.0, 1.0)
        blf.position(font_id, lx0 + 7 * s, ly0 + 5 * s, 0)
        blf.draw(font_id, "◀")
        blf.position(font_id, rx0 + 7 * s, ry0 + 5 * s, 0)
        blf.draw(font_id, "▶")
        mid_w = max(20.0, rx0 - lx1 - 8.0)
        header_title = fit_text_to_width(font_id, cur_name, mid_w, suffix=f" ({cur_idx}/{n_sheets})")
        tw, _th = blf.dimensions(font_id, header_title)
        tx = lx1 + max(4.0, 0.5 * ((rx0 - lx1) - tw))
        blf.position(font_id, tx, hy0 + 6 * s, 0)
        blf.draw(font_id, header_title)
    else:
        blf.color(font_id, 0.92, 0.95, 1.0, 1.0)
        size_str = format_sheet_total_size(res_w, res_h, td, ruler_unit)
        base_name = cur_img.name if cur_img else "Trim 分区图"
        max_hdr_w = max(40.0, (hx1 - hx0) - 14.0 * s)
        title = fit_text_to_width(font_id, base_name, max_hdr_w, suffix=f" · {size_str}")
        blf.position(font_id, hx0 + 7 * s, hy0 + 6 * s, 0)
        blf.draw(font_id, title)

    blf.size(font_id, max(9, int(round(10.0 * s))))
    for lx, ly, txt, is_act in cache["labels"]:
        blf.color(font_id, 0.02, 0.02, 0.04, 0.88)
        blf.position(font_id, lx + 1, ly - 1, 0)
        blf.draw(font_id, txt)
        blf.color(font_id, 1.0, 1.0, 0.78 if is_act else 1.0, 1.0 if is_act else 0.95)
        blf.position(font_id, lx, ly, 0)
        blf.draw(font_id, txt)

    if show_ruler:
        blf.size(font_id, max(8, int(round(9.0 * s))))
        blf.color(font_id, 0.78, 0.84, 0.92, 0.95)
        for rx_x, rx_y, rtxt in cache["ruler_labels_x"]:
            blf.position(font_id, rx_x, rx_y, 0)
            blf.draw(font_id, rtxt)
        for ry_x, ry_y, rtxt in cache["ruler_labels_y"]:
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


def _draw_docked_trim_map():
    context = bpy.context
    region = getattr(context, "region", None)
    scene = getattr(context, "scene", None)
    if region is None or region.type != "UI" or scene is None:
        return

    props = getattr(scene, "tss_settings", None)
    ptr = region.as_pointer()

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

    try:
        layout = get_layout(scene=scene)
    except ValueError:
        return

    show_ruler = bool(getattr(props, "show_dock_ruler", True))
    ruler_unit = str(getattr(props, "ruler_unit", "M"))
    rects = get_dock_map_rects(region, show_ruler=show_ruler, active_obj=getattr(context, "active_object", None))

    regions = layout.get("regions", [])
    res_w, res_h = layout.get("resolution", [2048, 2048])
    td = max(1.0, float(layout.get("texel_density_px_per_m", props.texel_density)))
    active_rid = int(props.active_region_id)
    n_sheets = len(list_trim_sheet_images(scene))

    shader = get_builtin_gpu_shader("UNIFORM_COLOR")
    line_shader, is_poly = get_line_shader(prefer_polyline=True)
    vp_size = get_viewport_size(context)

    img = get_active_trim_image(scene)
    tex = None
    img_shader = None
    if img is not None and img.size[0] > 0 and img.size[1] > 0:
        try:
            tex = gpu.texture.from_image(img)
            img_shader = get_builtin_gpu_shader("IMAGE")
        except (RuntimeError, ValueError):
            tex = None
            img_shader = None

    has_tex = tex is not None and img_shader is not None
    cache = _ensure_dock_gpu_cache(
        ptr,
        rects,
        regions,
        active_rid,
        has_tex,
        show_ruler,
        ruler_unit,
        n_sheets,
        res_w,
        res_h,
        td,
        shader,
        line_shader,
        img_shader,
    )

    prev_blend = gpu.state.blend_get()
    gpu.state.blend_set("ALPHA")
    try:
        _draw_dock_base(cache, shader, line_shader, is_poly, vp_size, has_tex, img_shader, tex)
        _draw_dock_hover(ptr, rects, layout, show_ruler, shader, line_shader, is_poly, vp_size)
        if show_ruler:
            _draw_dock_rulers(ptr, cache, shader, line_shader, is_poly, vp_size)
        _draw_dock_text(cache, rects, scene, show_ruler, ruler_unit, res_w, res_h, td, shader)
    finally:
        gpu.state.line_width_set(1.0)
        gpu.state.blend_set(prev_blend)


@bpy.app.handlers.persistent
def _on_load_pre(_dummy):
    reset_dock_state()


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
    reset_dock_state()
    if _DRAW_HANDLER_DOCK is not None:
        try:
            bpy.types.SpaceView3D.draw_handler_remove(_DRAW_HANDLER_DOCK, "UI")
        except (RuntimeError, ValueError):
            pass
        _DRAW_HANDLER_DOCK = None
    if _on_load_pre in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.remove(_on_load_pre)
