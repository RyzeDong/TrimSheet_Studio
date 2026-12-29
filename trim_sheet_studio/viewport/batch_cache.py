# -*- coding: utf-8 -*-
"""
Thread-safe, debounced 3D GPU Batch Cache for Trim Sheet Studio.

ARCHITECTURE GUARANTEE:
- The 3D POST_VIEW draw callback NEVER accesses BMesh, NEVER compiles batches synchronously on rebuild
  starvation, and keys caches by scene, object, mesh, mode and transform so cross-file loads never
  display stale geometry or health banners.
- Handles non-uniform scale normals via inverse-transpose normal matrix and concave polygons via
  `mathutils.geometry.tessellate_polygon`.
"""

import logging
import time
import bpy
from mathutils import Vector, geometry as geom_utils

from . import density_checker
from ..schema.mesh_attrs import (
    ATTR_FACE_SHEET_ID,
    ATTR_FACE_REGION_ID,
    ATTR_EDGE_LOCK,
    ATTR_EDGE_STRUCTURE,
)
from ..schema.layout_schema import index_regions_by_id
from ..core.layout_service import get_layout, build_sheet_layout_map, resolve_layout_for_face
from ..core.slice_engine import preview_trim_cuts_for_object
from ..core.health_checker import check_object_trim_health
from ..core.transaction import bmesh_view, normal_matrix
from ..utils.uv_compat import get_builtin_gpu_shader, get_line_shader, tag_redraw_all

_LOG = logging.getLogger(__name__)
DEBOUNCE_SEC = 0.06

_CACHE = {
    "dirty": True,
    "dirty_since": 0.0,
    "timer_scheduled": False,
    "gpu_dirty": False,
    "cache_key": None,
    "obj_name": "",
    "mode": "",
    "region_tris": {},
    "cut_dashes": [],
    "non_quad_lines": [],
    "lock_lines": [],
    "structure_lines": [],
    "checker": None,
    "checker_shader": None,
    "issue_lines": [],
    "health_report": None,
    "health_obj_ptr": 0,
    "batches_region": [],
    "batch_cut_dashes": None,
    "batch_non_quad": None,
    "batch_lock_lines": None,
    "batch_structure_lines": None,
    "batch_checker": None,
    "batch_issue_lines": None,
}


def overlays_enabled(props):
    return props.show_id_overlay or props.show_cut_preview or props.show_health_overlay or props.show_density_checker


def overlay_key(scene, obj):
    # Geometry batches are in world space. Detect a transform even before the
    # depsgraph callback, without accessing EditMesh from a draw handler.
    return (scene.as_pointer(), obj.as_pointer(), obj.data.as_pointer(), obj.mode, obj.matrix_world.copy())


def get_draw_cache():
    """Called from POST_VIEW GPU draw handler: 100% pure dict read, ZERO BMesh access."""
    return _CACHE


def get_cached_health_report(obj=None):
    """Read-only health report for UI panels, verified against `obj` when provided."""
    if obj is not None and _CACHE["health_obj_ptr"] != obj.as_pointer():
        return None
    return _CACHE["health_report"]


def _clear_gpu_batches():
    _CACHE["batches_region"] = []
    _CACHE["batch_cut_dashes"] = None
    _CACHE["batch_non_quad"] = None
    _CACHE["batch_lock_lines"] = None
    _CACHE["batch_structure_lines"] = None
    _CACHE["batch_checker"] = None
    _CACHE["checker_shader"] = None
    _CACHE["batch_issue_lines"] = None
    _CACHE["gpu_dirty"] = False


def _clear_geometry_data():
    _CACHE["region_tris"] = {}
    _CACHE["cut_dashes"] = []
    _CACHE["non_quad_lines"] = []
    _CACHE["lock_lines"] = []
    _CACHE["structure_lines"] = []
    _CACHE["checker"] = None
    _CACHE["issue_lines"] = []


def ensure_gpu_batches_compiled():
    """Compile GPU batches lazily inside an active GPU draw context (safe no-op in background mode)."""
    if not _CACHE["gpu_dirty"] or bpy.app.background:
        return
    try:
        from gpu_extras.batch import batch_for_shader

        fill_shader = get_builtin_gpu_shader("UNIFORM_COLOR")
        line_shader, _is_poly = get_line_shader(prefer_polyline=True)

        batches_region = []
        for entry in _CACHE["region_tris"].values():
            coords = entry["coords"]
            if coords:
                col = entry["color"]
                batches_region.append(
                    (col[0], col[1], col[2], batch_for_shader(fill_shader, "TRIS", {"pos": coords}))
                )
        _CACHE["batches_region"] = batches_region

        _CACHE["batch_cut_dashes"] = (
            batch_for_shader(line_shader, "LINES", {"pos": _CACHE["cut_dashes"]})
            if _CACHE["cut_dashes"]
            else None
        )
        _CACHE["batch_non_quad"] = (
            batch_for_shader(line_shader, "LINES", {"pos": _CACHE["non_quad_lines"]})
            if _CACHE["non_quad_lines"]
            else None
        )
        _CACHE["batch_lock_lines"] = (
            batch_for_shader(line_shader, "LINES", {"pos": _CACHE["lock_lines"]})
            if _CACHE["lock_lines"]
            else None
        )
        _CACHE["batch_structure_lines"] = (
            batch_for_shader(line_shader, "LINES", {"pos": _CACHE["structure_lines"]})
            if _CACHE["structure_lines"]
            else None
        )
        _CACHE["batch_checker"] = None
        if _CACHE["checker"]:
            try:
                if _CACHE["checker_shader"] is None:
                    _CACHE["checker_shader"] = density_checker.create_shader()
                _CACHE["batch_checker"] = batch_for_shader(
                    _CACHE["checker_shader"], "TRIS", _CACHE["checker"]
                )
            except Exception:
                # A driver failing to compile this optional shader must not hide diagnostics.
                _LOG.exception("Trim density checker unavailable")
        _CACHE["batch_issue_lines"] = (
            batch_for_shader(line_shader, "LINES", {"pos": _CACHE["issue_lines"]})
            if _CACHE["issue_lines"]
            else None
        )
        _CACHE["gpu_dirty"] = False
    except Exception:
        _clear_gpu_batches()
        _CACHE["gpu_dirty"] = True


def _subdivide_to_dashes(p0, p1, dash_len=0.06, gap_len=0.04):
    """Split a 3D line segment into crisp dashed sub-segments."""
    vec = p1 - p0
    total = vec.length
    if total < 1e-6:
        return []
    direction = vec / total
    step = dash_len + gap_len
    out = []
    pos = 0.0
    while pos < total:
        end = min(total, pos + dash_len)
        out.append(p0 + direction * pos)
        out.append(p0 + direction * end)
        pos += step
    return out


def _issue_outline(points):
    """Inset red dashes leave actual seam edges visible, even on a tiny corner."""
    center = sum(points, Vector()) / len(points)
    inset = [p.lerp(center, 0.095) for p in points]
    for a, b in zip(inset, inset[1:] + inset[:1]):
        count = max(3, min(32, round((b - a).length / 0.08)))
        for i in range(count):
            yield a.lerp(b, (i + 0.18) / count)
            yield a.lerp(b, (i + 0.82) / count)


def _triangulate_face_pts(off_pts):
    """Triangulate 3D polygon points safely (supports concave N-gons via tessellate_polygon)."""
    n = len(off_pts)
    if n < 3:
        return []
    if n == 3:
        return [off_pts[0], off_pts[1], off_pts[2]]
    if n == 4:
        return [off_pts[0], off_pts[1], off_pts[2], off_pts[0], off_pts[2], off_pts[3]]
    tris = geom_utils.tessellate_polygon([off_pts])
    out = []
    for i0, i1, i2 in tris:
        out.append(off_pts[i0])
        out.append(off_pts[i1])
        out.append(off_pts[i2])
    return out


def rebuild_cache_safe(context=None):
    """
    Rebuild all overlay geometry & health diagnostics safely from main-thread timer or operator.
    NEVER mutates live mesh or EditBMesh.
    """
    ctx = context or bpy.context
    scene = getattr(ctx, "scene", None)
    props = getattr(scene, "tss_settings", None) if scene else None
    obj = getattr(ctx, "active_object", None)

    _CACHE["dirty"] = False

    if props is None or obj is None or obj.type != "MESH" or not obj.visible_get():
        _clear_geometry_data()
        _CACHE["health_report"] = None
        _CACHE["health_obj_ptr"] = 0
        _CACHE["cache_key"] = None
        _CACHE["obj_name"] = ""
        _CACHE["mode"] = ""
        _clear_gpu_batches()
        return _CACHE

    if not overlays_enabled(props):
        _clear_geometry_data()
        _CACHE["health_report"] = None
        _CACHE["health_obj_ptr"] = 0
        _CACHE["cache_key"] = overlay_key(scene, obj)
        _CACHE["obj_name"] = obj.name
        _CACHE["mode"] = obj.mode
        _clear_gpu_batches()
        return _CACHE

    region_tris = {}
    checker = None
    issue_lines = []
    cut_dashes = []
    non_quad_lines = []
    lock_lines = []
    structure_lines = []

    try:
        layout = get_layout(scene=scene)
        sheet_layouts = build_sheet_layout_map(scene=scene)
        mw = obj.matrix_world
        n_mat = normal_matrix(mw)
        flip_sign = mw.to_3x3().determinant() < 0.0

        # 1. Health check (pure read-only enumerate, multi-sheet aware)
        health = check_object_trim_health(
            obj,
            layout,
            tolerance=float(props.drift_tolerance) / 100.0,
            uv_layer_name=props.target_uv_layer,
            keep_uv_in_01=props.effective_uv_limit,
            sheet_layouts=sheet_layouts,
        )
        issue_set = set(health.get("issue_face_indices", [])) if (health and health.get("ok")) else set()

        # 2. Cut preview segments (pure read-only, multi-sheet aware, matching apply_trim_sync)
        if props.show_cut_preview:
            from ..schema.rules import resize_mode_from_settings
            from ..operators.sync_ops import _default_frame_remainder_mode

            eff_rem = (
                _default_frame_remainder_mode(obj, props.remainder_mode)
                if props.remainder_mode == "FIT_NEAREST"
                else props.remainder_mode
            )
            prev = preview_trim_cuts_for_object(
                obj,
                layout,
                remainder_mode=eff_rem,
                repeat_mode=props.repeat_mode,
                anchor_mode=props.anchor_mode,
                uv_layer_name=props.target_uv_layer,
                keep_uv_in_01=props.effective_uv_limit,
                strip_scale_mode=props.strip_scale_mode,
                sheet_layouts=sheet_layouts,
                resize_mode=resize_mode_from_settings(props),
                selected_only=(obj.mode == "EDIT"),
            )
            if prev.get("ok"):
                for a, b in prev.get("segments", []):
                    cut_dashes.extend(_subdivide_to_dashes(a, b))

        # 3. Colored ID triangles, issue warnings & lock/structure edge highlights
        with bmesh_view(obj) as (bm, _is_edit):
            sheet_layer = bm.faces.layers.int.get(ATTR_FACE_SHEET_ID)
            region_layer = bm.faces.layers.int.get(ATTR_FACE_REGION_ID)
            lock_layer = bm.edges.layers.int.get(ATTR_EDGE_LOCK)
            struct_layer = bm.edges.layers.int.get(ATTR_EDGE_STRUCTURE)
            if props.show_density_checker:
                checker = density_checker.checker_triangles(
                    bm, layout, sheet_layouts, props.target_uv_layer, mw, n_mat, flip_sign
                )
            offset_id = 0.0018
            offset_warn = 0.0030
            region_maps = {}

            if lock_layer is not None or struct_layer is not None:
                for e in bm.edges:
                    if e.hide:
                        continue
                    is_lock = lock_layer is not None and int(e[lock_layer]) != 0
                    is_struct = struct_layer is not None and int(e[struct_layer]) != 0
                    if not (is_lock or is_struct):
                        continue
                    p0 = mw @ e.verts[0].co
                    p1 = mw @ e.verts[1].co
                    if is_lock:
                        lock_lines.append(p0)
                        lock_lines.append(p1)
                    else:
                        structure_lines.append(p0)
                        structure_lines.append(p1)

            if region_layer is not None and (props.show_id_overlay or (props.show_health_overlay and issue_set)):
                for f_idx, f in enumerate(bm.faces):
                    if f.hide:
                        continue
                    rid = int(f[region_layer])
                    is_issue = props.show_health_overlay and f_idx in issue_set
                    want_id = props.show_id_overlay and rid > 0
                    if not want_id and not is_issue:
                        continue

                    fn_w = n_mat @ f.normal
                    if flip_sign:
                        fn_w = -fn_w
                    fn_w = fn_w.normalized() if fn_w.length > 1e-8 else Vector((0.0, 0.0, 1.0))
                    pts = [mw @ v.co for v in f.verts]
                    if len(pts) < 3:
                        continue

                    if want_id:
                        sid = int(f[sheet_layer]) if sheet_layer is not None else 0
                        f_lay = resolve_layout_for_face(sid, layout, sheet_layouts)
                        rmap = region_maps.get(id(f_lay))
                        if rmap is None:
                            rmap = index_regions_by_id(f_lay)
                            region_maps[id(f_lay)] = rmap
                        reg = rmap.get(rid)
                        if reg is not None:
                            key = (sid, rid)
                            entry = region_tris.get(key)
                            if entry is None:
                                entry = {"color": reg["color"], "coords": []}
                                region_tris[key] = entry
                            off_pts = [p + fn_w * offset_id for p in pts]
                            entry["coords"].extend(_triangulate_face_pts(off_pts))

                    if is_issue:
                        off_pts = [p + fn_w * offset_warn for p in pts]
                        issue_lines.extend(_issue_outline(off_pts))
    except Exception as exc:
        _LOG.debug("Trim Sheet Studio overlay cache rebuild skipped: %s", exc)
        _clear_geometry_data()
        _clear_gpu_batches()
        _CACHE["health_report"] = {"ok": False, "healthy": False, "error": str(exc)} if isinstance(exc, ValueError) else None
        _CACHE["health_obj_ptr"] = obj.as_pointer() if isinstance(exc, ValueError) else 0
        _CACHE["cache_key"] = None
        _CACHE["obj_name"] = ""
        _CACHE["mode"] = ""
        return _CACHE

    _CACHE["cache_key"] = overlay_key(scene, obj)
    _CACHE["obj_name"] = obj.name
    _CACHE["mode"] = obj.mode
    _CACHE["health_report"] = health
    _CACHE["health_obj_ptr"] = obj.as_pointer()
    _CACHE["region_tris"] = region_tris
    _CACHE["cut_dashes"] = cut_dashes
    _CACHE["non_quad_lines"] = non_quad_lines
    _CACHE["lock_lines"] = lock_lines
    _CACHE["structure_lines"] = structure_lines
    _CACHE["checker"] = checker
    _CACHE["issue_lines"] = issue_lines
    _CACHE["gpu_dirty"] = True
    return _CACHE


def _editing_uv_transform(context):
    """Do not access EditMesh while Blender owns live transform data in a UV workspace."""
    wm = getattr(context, "window_manager", None)
    for window in getattr(wm, "windows", ()):
        screen = window.screen
        if screen and any(a.type == "IMAGE_EDITOR" and a.ui_type == "UV" for a in screen.areas):
            if any(op.bl_idname.startswith(("TRANSFORM_OT_", "UV_OT_"))
                   for op in getattr(window, "modal_operators", ())):
                return True
    return False


def _debounced_timer_cb():
    """Main-thread timer callback: waits until interactive drags pause for DEBOUNCE_SEC, then rebuilds safely."""
    now = time.monotonic()
    elapsed = now - _CACHE["dirty_since"]
    if elapsed < DEBOUNCE_SEC:
        return max(0.03, DEBOUNCE_SEC - elapsed)

    if _CACHE["dirty"] and _editing_uv_transform(bpy.context):
        return DEBOUNCE_SEC
    _CACHE["timer_scheduled"] = False
    if _CACHE["dirty"]:
        rebuild_cache_safe()
        tag_redraw_all()
    return None


def _unregister_timer():
    _CACHE["timer_scheduled"] = False
    try:
        if bpy.app.timers.is_registered(_debounced_timer_cb):
            bpy.app.timers.unregister(_debounced_timer_cb)
    except (RuntimeError, ValueError):
        pass


def mark_dirty(immediate=False, reset_debounce=True):
    """
    Mark 3D overlay cache dirty and schedule a safe debounced main-thread rebuild.
    Pass `reset_debounce=False` from draw handlers so continuous orbiting never starves rebuilds.
    """
    was_dirty = _CACHE["dirty"]
    _CACHE["dirty"] = True
    if reset_debounce or not was_dirty:
        _CACHE["dirty_since"] = time.monotonic()

    if immediate:
        _unregister_timer()
        rebuild_cache_safe()
        return

    if not _CACHE["timer_scheduled"] or not bpy.app.timers.is_registered(_debounced_timer_cb):
        _CACHE["timer_scheduled"] = True
        try:
            bpy.app.timers.register(_debounced_timer_cb, first_interval=DEBOUNCE_SEC)
        except (RuntimeError, ValueError):
            _CACHE["timer_scheduled"] = False


def reset_cache():
    """Cancel timers and wipe all cached geometry, GPU batches, and health reports (call on load_pre / unregister)."""
    _unregister_timer()
    _CACHE["dirty"] = False
    _CACHE["cache_key"] = None
    _CACHE["obj_name"] = ""
    _CACHE["mode"] = ""
    _CACHE["health_report"] = None
    _CACHE["health_obj_ptr"] = 0
    _clear_geometry_data()
    _clear_gpu_batches()


def cancel_pending_timer():
    """Cancel any pending debounce timer and reset GPU cache on addon unregister."""
    reset_cache()


# Backwards-compatible alias for unit tests
def ensure_cache(context=None):
    return rebuild_cache_safe(context)
