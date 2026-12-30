# -*- coding: utf-8 -*-
"""
Bevel Mode 3D Viewport GPU Overlay & Hit-Testing Cache (0.7.11):
- Zero BMesh reads during GPU draw or mouse hover/click hit-testing
- Cached clickable blue dashed corner guides (2D/3D square corners & 45-deg miter rings)
- Cached blue highlight wireframe + subtle fill for non-destructive off-mesh bevel preview
"""

import math
import bmesh
import bpy
import gpu
from gpu_extras.batch import batch_for_shader
from mathutils import Vector

from ..core.bevel_edit import detect_bevel_corner_guides
from ..utils.uv_compat import bind_line_shader

_STATE = {
    "owner": None,
    "mesh_sig": None,
    "guides": [],
    "selected_ids": set(),
    "hover_id": "",
    "preview_active": False,
    "preview_targets": None,
    "preview_wire_segments": [],
    "preview_tri_verts": [],
    "preview_face_count": 0,
    "preview_warning": "",
    "gpu_dirty": True,
    "batches": {},
}


def _matrix_sig(obj):
    m = obj.matrix_world
    return tuple(round(m[r][c], 5) for r in range(4) for c in range(4))


def _quant_local(vec):
    return (int(round(vec.x * 1000.0)), int(round(vec.y * 1000.0)), int(round(vec.z * 1000.0)))


def _guides_anchors_valid(bm, guides):
    """
    O(guides) live EditMesh anchor check (~0.005 ms even on 100k-face meshes):
    verifies cached guide vertex/face indices stay in bounds and their local coordinates have not moved.
    """
    if not guides:
        return True
    bm.verts.ensure_lookup_table()
    bm.faces.ensure_lookup_table()
    n_verts = len(bm.verts)
    n_faces = len(bm.faces)
    for g in guides:
        for fi in g.get("face_indices", ()):
            if fi < 0 or fi >= n_faces:
                return False
        vcoords = g.get("vert_coords_local")
        if vcoords:
            for vi, expected in vcoords.items():
                if vi < 0 or vi >= n_verts:
                    return False
                if _quant_local(bm.verts[vi].co) != expected:
                    return False
    return True


def _mesh_sig(obj):
    if obj is None or obj.type != "MESH" or obj.mode != "EDIT":
        return None
    me = obj.data
    bm = bmesh.from_edit_mesh(me)
    return (
        obj.as_pointer(),
        me.as_pointer(),
        me.total_vert_sel,
        me.total_edge_sel,
        me.total_face_sel,
        len(bm.verts),
        len(bm.edges),
        len(bm.faces),
        _matrix_sig(obj),
    )


def mark_guides_dirty():
    """Force the next refresh_guides call to re-scan live EditMesh geometry."""
    _STATE["mesh_sig"] = None


def reset_bevel_overlay():
    """Clear all transient bevel guides, preview geometry, and compiled GPU batches."""
    _STATE["owner"] = None
    _STATE["mesh_sig"] = None
    _STATE["guides"] = []
    _STATE["selected_ids"] = set()
    _STATE["hover_id"] = ""
    _STATE["preview_active"] = False
    _STATE["preview_targets"] = None
    _STATE["preview_wire_segments"] = []
    _STATE["preview_tri_verts"] = []
    _STATE["preview_face_count"] = 0
    _STATE["preview_warning"] = ""
    _STATE["gpu_dirty"] = True
    _STATE["batches"] = {}


def is_preview_active():
    return bool(_STATE["preview_active"])


def get_preview_targets():
    return _STATE["preview_targets"]


def get_selected_guide_ids():
    return set(_STATE["selected_ids"])


def get_cached_guides():
    return list(_STATE["guides"])


def set_selected_guide_ids(ids):
    new_set = set(ids)
    if new_set != _STATE["selected_ids"]:
        _STATE["selected_ids"] = new_set
        _STATE["gpu_dirty"] = True


def toggle_guide_selection(guide_id, extend=False):
    """Select or toggle a corner guide ID cleanly under Plan B (zero mesh topology change)."""
    if not guide_id:
        return False
    cur = set(_STATE["selected_ids"])
    if extend:
        if guide_id in cur:
            cur.remove(guide_id)
        else:
            cur.add(guide_id)
    else:
        cur = {guide_id}
    _STATE["selected_ids"] = cur
    _STATE["gpu_dirty"] = True
    return True


def set_hover_guide_id(guide_id):
    gid = guide_id or ""
    if gid != _STATE["hover_id"]:
        _STATE["hover_id"] = gid
        _STATE["gpu_dirty"] = True
        return True
    return False


def refresh_guides(obj, *, force=False):
    """Refresh cached corner guides when live EditMesh topology/anchors/transform changed or forced."""
    if obj is None or obj.type != "MESH" or obj.mode != "EDIT":
        if _STATE["guides"] or _STATE["preview_active"]:
            reset_bevel_overlay()
        return []
    sig = _mesh_sig(obj)
    if (not force) and sig == _STATE["mesh_sig"] and _STATE["guides"] is not None:
        bm = bmesh.from_edit_mesh(obj.data)
        if _guides_anchors_valid(bm, _STATE["guides"]):
            return _STATE["guides"]
    guides = detect_bevel_corner_guides(obj)
    valid_ids = {g["id"] for g in guides}
    _STATE["guides"] = guides
    _STATE["mesh_sig"] = sig
    _STATE["selected_ids"] = _STATE["selected_ids"].intersection(valid_ids)
    if _STATE["hover_id"] not in valid_ids:
        _STATE["hover_id"] = ""
    _STATE["gpu_dirty"] = True
    return guides


def set_preview_state(active, *, targets=None, wire_segments=(), tri_verts=(), face_count=0, warning=""):
    _STATE["preview_active"] = bool(active)
    if not active:
        _STATE["preview_targets"] = None
        _STATE["preview_wire_segments"] = []
        _STATE["preview_tri_verts"] = []
        _STATE["preview_face_count"] = 0
        _STATE["preview_warning"] = ""
    else:
        _STATE["preview_targets"] = targets
        _STATE["preview_wire_segments"] = list(wire_segments)
        _STATE["preview_tri_verts"] = list(tri_verts)
        _STATE["preview_face_count"] = int(face_count)
        _STATE["preview_warning"] = str(warning or "")
    _STATE["gpu_dirty"] = True


def _dash_segments(segments_world, dash_m=0.035, gap_m=0.022):
    """Convert 3D segments into crisp evenly spaced world-space dashes."""
    out = []
    for p0, p1 in segments_world:
        vec = p1 - p0
        length = vec.length
        if length < 1e-6:
            continue
        # Adapt dash density smoothly for very short or very large corners
        eff_dash = min(dash_m, max(0.008, length / 7.0))
        eff_gap = eff_dash * (gap_m / dash_m)
        step = eff_dash + eff_gap
        d = vec / length
        pos = 0.0
        while pos < length - 1e-6:
            end = min(length, pos + eff_dash)
            out.append(tuple(p0 + d * pos))
            out.append(tuple(p0 + d * end))
            pos += step
    return out


def _solid_segments(segments_world):
    out = []
    for p0, p1 in segments_world:
        out.append(tuple(p0))
        out.append(tuple(p1))
    return out


def _compile_batches(line_shader, fill_shader):
    batches = {}
    if _STATE["preview_active"]:
        wire_pts = _solid_segments(_STATE["preview_wire_segments"])
        if wire_pts:
            batches["preview_wire"] = batch_for_shader(line_shader, "LINES", {"pos": wire_pts})
        tri_pts = [tuple(p) for p in _STATE["preview_tri_verts"]]
        if tri_pts:
            batches["preview_fill"] = batch_for_shader(fill_shader, "TRIS", {"pos": tri_pts})
    else:
        idle_segs = []
        hover_segs = []
        sel_segs = []
        sel_ids = _STATE["selected_ids"]
        hover_id = _STATE["hover_id"]
        for g in _STATE["guides"]:
            gid = g["id"]
            if gid in sel_ids:
                sel_segs.extend(g["segments_world"])
            elif gid == hover_id:
                hover_segs.extend(g["segments_world"])
            else:
                idle_segs.extend(g["segments_world"])
        idle_pts = _dash_segments(idle_segs)
        if idle_pts:
            batches["guide_idle"] = batch_for_shader(line_shader, "LINES", {"pos": idle_pts})
        hover_pts = _dash_segments(hover_segs, dash_m=0.042, gap_m=0.016)
        if hover_pts:
            batches["guide_hover"] = batch_for_shader(line_shader, "LINES", {"pos": hover_pts})
        sel_pts = _solid_segments(sel_segs)
        if sel_pts:
            batches["guide_sel"] = batch_for_shader(line_shader, "LINES", {"pos": sel_pts})
    _STATE["batches"] = batches
    _STATE["gpu_dirty"] = False


def has_active_bevel_overlay(context):
    """Return True when Bevel mode overlay should draw (even if standard Trim overlays are toggled off)."""
    from ..operators.quick_edit import active_tool

    if active_tool(context) != "trim_bevel":
        return False
    return bool(_STATE["preview_active"] or _STATE["guides"])


def draw_bevel_overlay_3d(context, line_shader, is_poly, fill_shader, vp_size):
    """Pure GPU draw-only handler for clickable blue corner guides and bevel preview wireframe."""
    if not has_active_bevel_overlay(context):
        return
    if _STATE["gpu_dirty"]:
        _compile_batches(line_shader, fill_shader)
    batches = _STATE["batches"]
    if not batches:
        return

    if _STATE["preview_active"]:
        if "preview_fill" in batches:
            gpu.state.depth_test_set("LESS_EQUAL")
            fill_shader.bind()
            fill_shader.uniform_float("color", (0.16, 0.58, 1.0, 0.22))
            batches["preview_fill"].draw(fill_shader)
        if "preview_wire" in batches:
            gpu.state.depth_test_set("NONE")
            for color, width in (((0.03, 0.14, 0.36, 0.85), 4.4), ((0.24, 0.80, 1.0, 1.0), 2.5)):
                bind_line_shader(line_shader, is_poly, color, width, vp_size)
                batches["preview_wire"].draw(line_shader)
        return

    gpu.state.depth_test_set("NONE")
    if "guide_idle" in batches:
        for color, width in (((0.03, 0.12, 0.30, 0.78), 4.2), ((0.20, 0.64, 1.0, 0.94), 2.4)):
            bind_line_shader(line_shader, is_poly, color, width, vp_size)
            batches["guide_idle"].draw(line_shader)
    if "guide_hover" in batches:
        for color, width in (((0.04, 0.18, 0.42, 0.90), 5.6), ((0.46, 0.88, 1.0, 1.0), 3.4)):
            bind_line_shader(line_shader, is_poly, color, width, vp_size)
            batches["guide_hover"].draw(line_shader)
    if "guide_sel" in batches:
        for color, width in (((0.04, 0.20, 0.48, 0.92), 5.8), ((0.26, 0.94, 1.0, 1.0), 3.4)):
            bind_line_shader(line_shader, is_poly, color, width, vp_size)
            batches["guide_sel"].draw(line_shader)


def _point_to_seg_dist_2d(px, py, ax, ay, bx, by):
    dx = bx - ax
    dy = by - ay
    len_sq = dx * dx + dy * dy
    if len_sq < 1e-9:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / len_sq))
    cx = ax + t * dx
    cy = ay + t * dy
    return math.hypot(px - cx, py - cy)


def hit_test_bevel_guide(context, mouse_x, mouse_y, threshold_px=15.0):
    """
    Fast pure-2D screen projection hit-test against cached corner guide segments (zero BMesh access).
    Returns matched `guide_id` or "" if cursor is not near any guide.
    """
    guides = _STATE["guides"]
    if not guides or _STATE["preview_active"]:
        return ""
    region = getattr(context, "region", None)
    rv3d = getattr(context, "region_data", None)
    if region is None or rv3d is None or region.type != "WINDOW":
        return ""

    from bpy_extras.view3d_utils import location_3d_to_region_2d

    view_inv = rv3d.view_matrix.inverted()
    cam_pos = view_inv.translation
    cam_fwd = -view_inv.to_3x3().col[2]

    mx, my = float(mouse_x), float(mouse_y)
    best_id = ""
    best_score = (1e9, 1e9)
    for g in guides:
        min_dist = 1e9
        best_depth = 1e9
        for p0, p1 in g["segments_world"]:
            s0 = location_3d_to_region_2d(region, rv3d, p0)
            s1 = location_3d_to_region_2d(region, rv3d, p1)
            if s0 is None or s1 is None:
                continue
            d = _point_to_seg_dist_2d(mx, my, s0.x, s0.y, s1.x, s1.y)
            if d < min_dist:
                min_dist = d
                mid = 0.5 * (p0 + p1)
                best_depth = (mid - cam_pos).dot(cam_fwd)
        if min_dist <= threshold_px:
            # Prefer closer screen hit, breaking close ties by foreground depth
            score = (round(min_dist / 3.0), best_depth, min_dist)
            if score < best_score:
                best_score = score
                best_id = g["id"]
    return best_id
