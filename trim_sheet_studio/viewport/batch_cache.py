# -*- coding: utf-8 -*-
"""
Crash-proof, zero-draw-BMesh cache for 3D GPU Overlays & health diagnostics.

Key stability invariants:
1. `_draw_3d_overlay()` NEVER accesses `bmesh.from_edit_mesh()` and NEVER creates new GPUBatches.
   It ONLY draws pre-built cached GPUBatches -> zero segfaults during UV/Mesh Transform modals!
2. Cache rebuilds happen strictly on the main thread via a debounced `bpy.app.timers` callback
   (`DEBOUNCE_SEC = 0.12s`), using read-only `enumerate(bm.faces)` with ZERO `index_update()`
   or `ensure_lookup_table()` mutations on live EditBMesh!
"""

import time
import bpy
import bmesh
from mathutils import Vector

from ..schema.mesh_attrs import ATTR_FACE_SHEET_ID, ATTR_FACE_REGION_ID
from ..schema.layout_schema import get_region_by_id
from ..core.layout_service import get_layout, build_sheet_layout_map, resolve_layout_for_face
from ..core.slice_engine import preview_trim_cuts_for_object
from ..core.health_checker import check_object_trim_health
from ..utils.uv_compat import get_builtin_gpu_shader, tag_redraw_all

DEBOUNCE_SEC = 0.12

_CACHE = {
    "dirty": True,
    "dirty_since": 0.0,
    "timer_scheduled": False,
    "obj_name": "",
    "mode": "",
    # Raw geometry data (also used by headless unit tests)
    "region_tris": {},      # region_id -> {"color": (r,g,b,a), "coords": [Vector, ...]}
    "cut_dashes": [],       # list[Vector]
    "non_quad_lines": [],   # list[Vector]
    "issue_tris": [],       # list[Vector]
    "issue_lines": [],      # list[Vector]
    # Pre-compiled GPU batches (drawn directly in POST_VIEW with 0 allocation)
    "batches_region": [],   # list[(r, g, b, GPUBatch)]
    "batch_issue_tris": None,
    "batch_issue_lines": None,
    "batch_cut_dashes": None,
    "batch_non_quad": None,
    "health_report": None,
}


def get_draw_cache():
    """Read-only accessor for POST_VIEW draw handler (NEVER touches BMesh or allocates GPU buffers)."""
    return _CACHE


def get_cached_health_report():
    """Return latest health report dict (or None if never built)."""
    return _CACHE.get("health_report")


def _clear_gpu_batches():
    _CACHE["batches_region"] = []
    _CACHE["batch_issue_tris"] = None
    _CACHE["batch_issue_lines"] = None
    _CACHE["batch_cut_dashes"] = None
    _CACHE["batch_non_quad"] = None


def _compile_gpu_batches():
    """Pre-compile GPUBatches on the main thread when a GPU context is active (skip in background mode)."""
    _clear_gpu_batches()
    if bpy.app.background:
        return
    try:
        from gpu_extras.batch import batch_for_shader
        shader = get_builtin_gpu_shader("UNIFORM_COLOR")
    except Exception:
        return

    batches_region = []
    for _rid, item in _CACHE["region_tris"].items():
        coords = item["coords"]
        if coords:
            r, g, b = item["color"][:3]
            batches_region.append((r, g, b, batch_for_shader(shader, "TRIS", {"pos": coords})))
    _CACHE["batches_region"] = batches_region

    if _CACHE["issue_tris"]:
        _CACHE["batch_issue_tris"] = batch_for_shader(shader, "TRIS", {"pos": _CACHE["issue_tris"]})
    if _CACHE["issue_lines"]:
        _CACHE["batch_issue_lines"] = batch_for_shader(shader, "LINES", {"pos": _CACHE["issue_lines"]})
    if _CACHE["cut_dashes"]:
        _CACHE["batch_cut_dashes"] = batch_for_shader(shader, "LINES", {"pos": _CACHE["cut_dashes"]})
    if _CACHE["non_quad_lines"]:
        _CACHE["batch_non_quad"] = batch_for_shader(shader, "LINES", {"pos": _CACHE["non_quad_lines"]})


def _subdivide_to_dashes(p0, p1, dash_len=0.045, gap_len=0.025):
    vec = p1 - p0
    total = vec.length
    if total < 1e-5:
        return []
    direction = vec / total
    step = dash_len + gap_len
    if total < step * 2.0:
        dash_len = total * 0.14
        gap_len = total * 0.08
        step = dash_len + gap_len
    elif total > step * 40.0:
        scale = total / (step * 28.0)
        dash_len *= scale
        gap_len *= scale
        step = dash_len + gap_len

    out = []
    pos = 0.0
    while pos < total:
        end = min(total, pos + dash_len)
        out.append(p0 + direction * pos)
        out.append(p0 + direction * end)
        pos += step
    return out


def rebuild_cache_safe(context=None):
    """
    Safely rebuild overlay geometry & pre-compiled GPUBatches on the main thread.
    Strictly read-only on EditBMesh (NO index_update, NO ensure_lookup_table).
    """
    ctx = context or bpy.context
    obj = getattr(ctx, "active_object", None)
    scene = getattr(ctx, "scene", None)
    props = getattr(scene, "tss_settings", None) if scene else None

    _CACHE["dirty"] = False

    if obj is None or obj.type != "MESH" or props is None:
        _CACHE["region_tris"] = {}
        _CACHE["cut_dashes"] = []
        _CACHE["non_quad_lines"] = []
        _CACHE["issue_tris"] = []
        _CACHE["issue_lines"] = []
        _CACHE["health_report"] = None
        _CACHE["obj_name"] = ""
        _CACHE["mode"] = ""
        _clear_gpu_batches()
        return _CACHE

    if not (props.show_id_overlay or props.show_cut_preview or props.show_health_overlay):
        _CACHE["region_tris"] = {}
        _CACHE["cut_dashes"] = []
        _CACHE["non_quad_lines"] = []
        _CACHE["issue_tris"] = []
        _CACHE["issue_lines"] = []
        _clear_gpu_batches()
        return _CACHE

    _CACHE["obj_name"] = obj.name
    _CACHE["mode"] = obj.mode

    layout = get_layout(scene=scene)
    sheet_layouts = build_sheet_layout_map(scene=scene)
    mw = obj.matrix_world
    n_mat = mw.to_3x3()

    region_tris = {}
    issue_tris = []
    issue_lines = []
    cut_dashes = []
    non_quad_lines = []

    try:
        # 1. Health check (pure read-only enumerate, multi-sheet aware!)
        health = check_object_trim_health(
            obj,
            layout,
            tolerance=float(props.drift_tolerance) / 100.0,
            uv_layer_name=props.target_uv_layer,
            keep_uv_in_01=props.keep_uv_in_01,
            sheet_layouts=sheet_layouts,
        )
        _CACHE["health_report"] = health
        issue_set = set(health.get("issue_face_indices", [])) if (health and health.get("ok")) else set()

        # 2. Cut preview segments (pure read-only, multi-sheet aware!)
        if props.show_cut_preview:
            prev = preview_trim_cuts_for_object(
                obj,
                layout,
                remainder_mode=props.remainder_mode,
                anchor_mode=props.anchor_mode,
                keep_uv_in_01=props.keep_uv_in_01,
                strip_scale_mode=props.strip_scale_mode,
                sheet_layouts=sheet_layouts,
            )
            if prev.get("ok"):
                for (a, b) in prev.get("segments", []):
                    cut_dashes.extend(_subdivide_to_dashes(a, b))
                for (a, b) in prev.get("non_quad_edges", []):
                    non_quad_lines.append(a)
                    non_quad_lines.append(b)

        # 3. Colored ID triangles & issue warning geometry (pure read-only enumerate)
        is_edit = (obj.mode == "EDIT")
        if is_edit:
            bm = bmesh.from_edit_mesh(obj.data)
        else:
            bm = bmesh.new()
            bm.from_mesh(obj.data)

        try:
            sheet_layer = bm.faces.layers.int.get(ATTR_FACE_SHEET_ID)
            region_layer = bm.faces.layers.int.get(ATTR_FACE_REGION_ID)
            offset_id = 0.0018
            offset_warn = 0.0030
            if region_layer is not None and (props.show_id_overlay or (props.show_health_overlay and issue_set)):
                for f_idx, f in enumerate(bm.faces):
                    if f.hide:
                        continue
                    rid = int(f[region_layer])
                    is_issue = (props.show_health_overlay and f_idx in issue_set)
                    want_id = (props.show_id_overlay and rid > 0)
                    if not want_id and not is_issue:
                        continue

                    fn_w = (n_mat @ f.normal)
                    fn_w = fn_w.normalized() if fn_w.length > 1e-8 else Vector((0.0, 0.0, 1.0))
                    pts = [mw @ v.co for v in f.verts]
                    if len(pts) < 3:
                        continue

                    if want_id:
                        sid = int(f[sheet_layer]) if sheet_layer is not None else 0
                        f_lay = resolve_layout_for_face(sid, layout, sheet_layouts)
                        reg = get_region_by_id(f_lay, rid)
                        if reg is not None:
                            key = (sid, rid)
                            entry = region_tris.get(key)
                            if entry is None:
                                entry = {"color": reg["color"], "coords": []}
                                region_tris[key] = entry
                            off_pts = [p + fn_w * offset_id for p in pts]
                            p0 = off_pts[0]
                            for k in range(1, len(off_pts) - 1):
                                entry["coords"].append(p0)
                                entry["coords"].append(off_pts[k])
                                entry["coords"].append(off_pts[k + 1])

                    if is_issue:
                        off_pts = [p + fn_w * offset_warn for p in pts]
                        p0 = off_pts[0]
                        for k in range(1, len(off_pts) - 1):
                            issue_tris.append(p0)
                            issue_tris.append(off_pts[k])
                            issue_tris.append(off_pts[k + 1])
                        for k in range(len(off_pts)):
                            issue_lines.append(off_pts[k])
                            issue_lines.append(off_pts[(k + 1) % len(off_pts)])
        finally:
            if not is_edit:
                bm.free()
    except Exception:
        # Never allow overlay cache errors to crash Blender during modal operations
        return _CACHE

    _CACHE["region_tris"] = region_tris
    _CACHE["cut_dashes"] = cut_dashes
    _CACHE["non_quad_lines"] = non_quad_lines
    _CACHE["issue_tris"] = issue_tris
    _CACHE["issue_lines"] = issue_lines
    _compile_gpu_batches()
    return _CACHE


def _debounced_timer_cb():
    """Main-thread timer callback: waits until interactive drags pause for DEBOUNCE_SEC, then rebuilds safely."""
    now = time.monotonic()
    elapsed = now - _CACHE["dirty_since"]
    if elapsed < DEBOUNCE_SEC:
        return max(0.03, DEBOUNCE_SEC - elapsed)

    _CACHE["timer_scheduled"] = False
    if _CACHE["dirty"]:
        rebuild_cache_safe()
        tag_redraw_all()
    return None


def mark_dirty(immediate=False):
    """
    Mark 3D overlay cache dirty and schedule a safe debounced main-thread rebuild.
    During rapid UV/Vertex dragging, this debounces cleanly so BMesh is NEVER touched mid-drag!
    """
    _CACHE["dirty"] = True
    _CACHE["dirty_since"] = time.monotonic()

    if immediate:
        rebuild_cache_safe()
        return

    if not _CACHE["timer_scheduled"] or not bpy.app.timers.is_registered(_debounced_timer_cb):
        _CACHE["timer_scheduled"] = True
        try:
            bpy.app.timers.register(_debounced_timer_cb, first_interval=DEBOUNCE_SEC)
        except Exception:
            _CACHE["timer_scheduled"] = False


def cancel_pending_timer():
    """Cancel any pending debounce timer on addon unregister."""
    _CACHE["timer_scheduled"] = False
    _CACHE["dirty"] = False
    _clear_gpu_batches()
    try:
        if bpy.app.timers.is_registered(_debounced_timer_cb):
            bpy.app.timers.unregister(_debounced_timer_cb)
    except Exception:
        pass


# Backwards-compatible alias for unit tests
def ensure_cache(context=None):
    return rebuild_cache_safe(context)
