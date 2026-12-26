# -*- coding: utf-8 -*-
"""
3D Viewport GPU Overlay:
100% pure GPU draw-only handler (ZERO BMesh access, ZERO per-frame batch allocation).
All geometry & health updates are safely debounced on the main thread via `batch_cache.py`.
"""

import bpy
import gpu

from ..utils.uv_compat import get_builtin_gpu_shader
from .batch_cache import get_draw_cache, mark_dirty, cancel_pending_timer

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
    if obj is None or obj.type != "MESH":
        return

    cache = get_draw_cache()
    # If active object or mode switched, schedule a safe debounced rebuild and skip stale draw
    if cache["obj_name"] != obj.name or cache["mode"] != obj.mode:
        mark_dirty()
        return

    shader = get_builtin_gpu_shader("UNIFORM_COLOR")
    gpu.state.blend_set("ALPHA")
    gpu.state.depth_test_set("LESS_EQUAL")
    gpu.state.depth_mask_set(False)

    try:
        # 1. Pre-built semi-transparent Trim Region ID batches
        if props.show_id_overlay and cache["batches_region"]:
            alpha = float(props.id_opacity)
            for (r, g, b, batch) in cache["batches_region"]:
                shader.bind()
                shader.uniform_float("color", (r, g, b, alpha))
                batch.draw(shader)

        # 2. Pre-built issue / stretch warning batches
        if props.show_health_overlay and cache["batch_issue_tris"] is not None:
            shader.bind()
            shader.uniform_float("color", (0.98, 0.22, 0.14, 0.30))
            cache["batch_issue_tris"].draw(shader)

            if cache["batch_issue_lines"] is not None:
                gpu.state.line_width_set(2.5)
                shader.bind()
                shader.uniform_float("color", (1.0, 0.25, 0.15, 0.95))
                cache["batch_issue_lines"].draw(shader)

        # 3. Pre-built bright green dashed cut preview lines
        if props.show_cut_preview and cache["batch_cut_dashes"] is not None:
            gpu.state.depth_test_set("NONE")
            gpu.state.line_width_set(2.8)
            shader.bind()
            shader.uniform_float("color", (0.18, 0.96, 0.38, 0.95))
            cache["batch_cut_dashes"].draw(shader)

        # 4. Pre-built yellow warning lines for non-quad faces
        if props.show_cut_preview and cache["batch_non_quad"] is not None:
            gpu.state.depth_test_set("NONE")
            gpu.state.line_width_set(2.2)
            shader.bind()
            shader.uniform_float("color", (1.0, 0.82, 0.12, 0.92))
            cache["batch_non_quad"].draw(shader)
    finally:
        gpu.state.line_width_set(1.0)
        gpu.state.depth_mask_set(True)
        gpu.state.depth_test_set("NONE")
        gpu.state.blend_set("NONE")


@bpy.app.handlers.persistent
def _on_depsgraph_update(scene, depsgraph):
    # Only schedule lightweight debounced rebuild (zero BMesh work here!)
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
        except Exception:
            pass
        _DRAW_HANDLER_3D = None
    if _on_depsgraph_update in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(_on_depsgraph_update)
