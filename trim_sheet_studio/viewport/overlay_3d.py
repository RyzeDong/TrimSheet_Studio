# -*- coding: utf-8 -*-
"""
3D Viewport GPU Overlay:
100% pure GPU draw-only handler (ZERO BMesh access, lazy batch compilation in active GPU context).
All geometry & health updates are safely debounced on the main thread via `batch_cache.py`.
"""

import bpy
import gpu

from ..utils.uv_compat import (
    get_builtin_gpu_shader,
    get_line_shader,
    bind_line_shader,
    get_viewport_size,
)
from .batch_cache import (
    get_draw_cache,
    ensure_gpu_batches_compiled,
    mark_dirty,
    cancel_pending_timer,
)

_DRAW_HANDLER_3D = None


def _draw_3d_overlay():
    context = bpy.context
    scene = getattr(context, "scene", None)
    props = getattr(scene, "tss_settings", None) if scene else None
    if props is None:
        return
    if not (props.show_id_overlay or props.show_cut_preview or props.show_health_overlay):
        return

    obj = getattr(context, "active_object", None)
    if obj is None or obj.type != "MESH" or not obj.visible_get():
        return

    cache = get_draw_cache()
    expected_key = (scene.as_pointer(), obj.as_pointer(), obj.data.as_pointer(), obj.mode)
    if cache["cache_key"] != expected_key:
        # Never push back an already-pending debounce rebuild while the user orbits continuously
        mark_dirty(reset_debounce=False)
        return

    if cache["gpu_dirty"]:
        ensure_gpu_batches_compiled()

    fill_shader = get_builtin_gpu_shader("UNIFORM_COLOR")
    line_shader, is_poly = get_line_shader(prefer_polyline=True)
    vp_size = get_viewport_size(context)

    prev_blend = gpu.state.blend_get()
    prev_depth_test = gpu.state.depth_test_get()
    prev_depth_mask = gpu.state.depth_mask_get()

    gpu.state.blend_set("ALPHA")
    gpu.state.depth_test_set("LESS_EQUAL")
    gpu.state.depth_mask_set(False)

    try:
        # 1. Pre-built semi-transparent Trim Region ID batches
        if props.show_id_overlay and cache["batches_region"]:
            alpha = float(props.id_opacity)
            for r, g, b, batch in cache["batches_region"]:
                fill_shader.bind()
                fill_shader.uniform_float("color", (r, g, b, alpha))
                batch.draw(fill_shader)

        # 2. Pre-built issue / stretch warning batches
        if props.show_health_overlay and cache["batch_issue_tris"] is not None:
            fill_shader.bind()
            fill_shader.uniform_float("color", (0.98, 0.22, 0.14, 0.30))
            cache["batch_issue_tris"].draw(fill_shader)

            if cache["batch_issue_lines"] is not None:
                bind_line_shader(line_shader, is_poly, (1.0, 0.25, 0.15, 0.95), 2.5, vp_size)
                cache["batch_issue_lines"].draw(line_shader)

        # 3. Pre-built bright green dashed cut preview lines
        if props.show_cut_preview and cache["batch_cut_dashes"] is not None:
            gpu.state.depth_test_set("NONE")
            bind_line_shader(line_shader, is_poly, (0.18, 0.96, 0.38, 0.95), 2.8, vp_size)
            cache["batch_cut_dashes"].draw(line_shader)

        # 4. Pre-built yellow warning lines for non-quad faces
        if props.show_cut_preview and cache["batch_non_quad"] is not None:
            gpu.state.depth_test_set("NONE")
            bind_line_shader(line_shader, is_poly, (1.0, 0.82, 0.12, 0.92), 2.2, vp_size)
            cache["batch_non_quad"].draw(line_shader)

        # 5. Pre-built cyan manual lock edges & magenta strip structure edges (always visible when overlays active)
        if cache.get("batch_structure_lines") is not None:
            gpu.state.depth_test_set("NONE")
            bind_line_shader(line_shader, is_poly, (0.88, 0.30, 0.98, 0.92), 2.4, vp_size)
            cache["batch_structure_lines"].draw(line_shader)
        if cache.get("batch_lock_lines") is not None:
            gpu.state.depth_test_set("NONE")
            bind_line_shader(line_shader, is_poly, (0.12, 0.85, 1.0, 0.96), 2.8, vp_size)
            cache["batch_lock_lines"].draw(line_shader)
    finally:
        gpu.state.line_width_set(1.0)
        gpu.state.depth_mask_set(prev_depth_mask)
        gpu.state.depth_test_set(prev_depth_test)
        gpu.state.blend_set(prev_blend)


@bpy.app.handlers.persistent
def _on_depsgraph_update(scene, depsgraph):
    """Schedule a debounced rebuild only when active mesh/image/scene actually changed."""
    props = getattr(scene, "tss_settings", None)
    if props is None:
        return
    if not (props.show_id_overlay or props.show_cut_preview or props.show_health_overlay):
        return
    ctx = getattr(bpy, "context", None)
    obj = getattr(ctx, "active_object", None) if ctx else None
    if obj is None or obj.type != "MESH":
        return

    relevant = {obj.original, obj.data.original}
    if props.active_image is not None:
        relevant.add(props.active_image.original)
    updates = getattr(depsgraph, "updates", None)
    if updates:
        if not any(getattr(u.id, "original", u.id) in relevant for u in updates):
            return
    mark_dirty()


def register_3d_overlay():
    global _DRAW_HANDLER_3D
    if not bpy.app.background and _DRAW_HANDLER_3D is None:
        _DRAW_HANDLER_3D = bpy.types.SpaceView3D.draw_handler_add(
            _draw_3d_overlay, (), "WINDOW", "POST_VIEW"
        )
    if _on_depsgraph_update not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(_on_depsgraph_update)


def unregister_3d_overlay():
    global _DRAW_HANDLER_3D
    cancel_pending_timer()
    if _DRAW_HANDLER_3D is not None:
        try:
            bpy.types.SpaceView3D.draw_handler_remove(_DRAW_HANDLER_3D, "WINDOW")
        except (RuntimeError, ValueError):
            pass
        _DRAW_HANDLER_3D = None
    if _on_depsgraph_update in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(_on_depsgraph_update)
