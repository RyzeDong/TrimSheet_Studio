# -*- coding: utf-8 -*-
"""
Shared preflight & post-build integrity guard layer for Trim Sheet Studio modeling tools.

Centralizes:
- Strict Trim layout resolution (never masks corrupt JSON as layout=None)
- Connected-island splitting, true coplanarity, closed-shell & rectangular strip validation
- Welded neighbor edge conflict detection (prevents T-junctions, 5-gons & 3-face non-manifold edges)
- Pre-commit topology & UV degeneration guards
- Linked mesh (multi-user) instance counting & optional single-user detaching
- Side-strip physical width recommendation for Trim Solidify
"""

import bmesh
import bpy
from mathutils import Vector

from ..schema.mesh_attrs import (
    ATTR_FACE_ORIENT,
    ATTR_FACE_REGION_ID,
    ATTR_FACE_SHEET_ID,
)
from ..utils.uv_compat import bound_uv, uv_channels
from .layout_service import get_layout, resolve_layout_for_face
from .ring_topology import _find_opposite_edge_oriented, get_quad_frame
from .transaction import metric_matrix
from .trim_modeling_math import resolve_region_strip_width


def count_mesh_instances(obj):
    """Return `(user_count, linked_obj_names)` for objects sharing `obj.data`."""
    if obj is None or obj.type != "MESH" or obj.data is None:
        return 0, []
    me = obj.data
    names = [o.name for o in bpy.data.objects if o.type == "MESH" and o.data == me]
    return max(len(names), int(me.users)), names


def detach_linked_mesh_if_requested(obj, make_single_user=False):
    """
    When `make_single_user` is True and `obj.data` is shared across multiple instances,
    copy `obj.data` cleanly so the edit affects ONLY `obj` (preserving Edit Mode & selection).
    Returns `(detached_bool, remaining_affected_count, orig_data)`.
    """
    if obj is None or obj.type != "MESH" or obj.data is None:
        return False, 0, None
    orig_data = obj.data
    cnt, _names = count_mesh_instances(obj)
    if not make_single_user or cnt <= 1:
        return False, cnt, orig_data
    was_edit = obj.mode == "EDIT"
    if was_edit:
        bpy.ops.object.mode_set(mode="OBJECT")
    obj.data = orig_data.copy()
    if was_edit:
        bpy.ops.object.mode_set(mode="EDIT")
    return True, 1, orig_data


def restore_linked_mesh_copy(obj, orig_data):
    """Roll back a temporary single-user mesh copy when a modeling operator cancels."""
    if obj is None or obj.type != "MESH" or orig_data is None or obj.data == orig_data:
        return
    orphan = obj.data
    was_edit = obj.mode == "EDIT"
    if was_edit:
        bpy.ops.object.mode_set(mode="OBJECT")
    obj.data = orig_data
    if orphan is not None and orphan.users == 0:
        bpy.data.meshes.remove(orphan)
    if was_edit:
        bpy.ops.object.mode_set(mode="EDIT")


def object_has_assigned_trim_faces(obj):
    """Return True if `obj` already carries any Trim region or sheet assignment (Object & Edit Mode safe)."""
    if obj is None or obj.type != "MESH" or obj.data is None:
        return False
    if obj.mode == "EDIT":
        bm = bmesh.from_edit_mesh(obj.data)
        reg_layer = bm.faces.layers.int.get(ATTR_FACE_REGION_ID)
        if reg_layer is not None and any(int(f[reg_layer]) > 0 for f in bm.faces):
            return True
        sheet_layer = bm.faces.layers.int.get(ATTR_FACE_SHEET_ID)
        if sheet_layer is not None and any(int(f[sheet_layer]) != 0 for f in bm.faces):
            return True
        return False
    attrs = obj.data.attributes
    reg_attr = attrs.get(ATTR_FACE_REGION_ID)
    if reg_attr is not None and any(d.value > 0 for d in reg_attr.data):
        return True
    sheet_attr = attrs.get(ATTR_FACE_SHEET_ID)
    if sheet_attr is not None and any(d.value != 0 for d in sheet_attr.data):
        return True
    return False


def resolve_modeling_layout(scene, active_obj=None):
    """
    Resolve active Trim layout strictly for modeling operators:
    - If a valid layout exists -> `{"ok": True, "layout": layout, "has_trim": True}`.
    - If `get_layout` fails AND (`props.active_image` is set OR `active_obj` already has assigned Trim faces)
      -> returns `{"ok": False, "error": ...}` so corrupt JSON NEVER silently drops UVs!
    - Only if no Trim image is configured and the mesh has no Trim assignments -> pure geometry mode
      (`{"ok": True, "layout": None, "has_trim": False}`).
    """
    props = getattr(scene, "tss_settings", None) if scene is not None else None
    has_active_img = props is not None and getattr(props, "active_image", None) is not None
    has_assigned = object_has_assigned_trim_faces(active_obj)
    try:
        layout = get_layout(scene=scene)
        return {"ok": True, "layout": layout, "has_trim": True}
    except ValueError as exc:
        if has_active_img or has_assigned:
            return {
                "ok": False,
                "error": f"当前贴图布局损坏或不可读，已取消以保护原模型与 UV：{exc}",
            }
        return {"ok": True, "layout": None, "has_trim": False}


def check_non_singular_metric_matrix(obj, op_label="建模"):
    """Compute `(mw, mw_inv, error_msg)` in 1:1 metric world space, rejecting zero-scale singular matrices."""
    mw = metric_matrix(obj)
    if abs(mw.to_3x3().determinant()) < 1e-12:
        return None, None, f"物体世界变换矩阵奇异（存在零缩放），无法执行{op_label}"
    return mw, mw.inverted(), ""


def validate_faces_layouts(faces, layers, layout, sheets):
    """
    Verify that every assigned face in `faces` resolves to a valid, non-corrupt Trim layout.
    Prevents silent UV collapse when `layout=None` or a referenced sheet JSON is broken.
    """
    region_layer = layers[ATTR_FACE_REGION_ID]
    sheet_layer = layers[ATTR_FACE_SHEET_ID]
    for f in faces:
        if not f.is_valid:
            continue
        rid = int(f[region_layer])
        if rid <= 0:
            continue
        if layout is None:
            return "目标面已分配 Trim 区块，但当前缺少有效贴图布局，已取消以保护原 UV"
        sid = int(f[sheet_layer])
        f_lay = resolve_layout_for_face(sid, layout, sheets)
        if f_lay is None or f_lay.get("corrupt") or f_lay.get("ambiguous"):
            return "目标面绑定的贴图布局损坏或冲突，已取消以保护原模型与 UV"
    return ""


def find_turn_closure(face, entry, plan, mw, layers, *, attached=None, snap=0.0):
    """Trace a simple rectangular U backwards, including any straight UV subdivisions."""
    width = plan["width_m"]
    tol = max(1e-5, width * 1e-5)
    fwd = Vector(plan["corner_axis_long"])
    turn = Vector(plan["bar_axis_long"])
    directions = (-fwd, turn, fwd)
    linear = mw.to_3x3()
    origin = entry.verts[0].co.copy()
    leg = 0
    seen = set()
    sheet, region = layers[ATTR_FACE_SHEET_ID], layers[ATTR_FACE_REGION_ID]
    binding = (face[sheet], face[region])
    while face not in seen:
        seen.add(face)
        if face.hide or len(face.verts) != 4 or any(e.hide or len(e.link_faces) > 2 for e in face.edges):
            return None
        if face[region] and (face[sheet], face[region]) != binding:
            return None
        # Each face must advance along the expected axis at both ends. This
        # rejects sheared, folded and off-plane strips even if the tips meet.
        a, b = entry.verts
        opposite, c, d = _find_opposite_edge_oriented(face, entry, a, b)
        axis = directions[leg]
        span = linear @ (b.co - a.co)
        step = linear @ (c.co - a.co)
        depth = step.dot(axis)
        if (abs(span.length - width) > tol or abs(span.dot(axis)) > tol
                or depth <= tol or (step - depth * axis).length > tol
                or (linear @ (d.co - b.co) - step).length > tol):
            return None

        onward = [e for e in face.edges if e != entry and e != attached and not e.is_boundary]
        if not onward:
            if leg != 2 or depth < width - tol or any(len(v.link_edges) != 2 for v in (c, d)):
                return None
            # The outer rail must line up exactly with the free starting tip.
            near, far = sorted((c, d), key=lambda v: (linear @ (v.co - origin)).dot(turn))
            delta = linear @ (near.co - origin) - Vector(plan["inset_edge_points"][1])
            gap = delta.dot(turn)
            offset = delta - gap * turn
            if (gap <= tol or offset.length > max(tol, snap)
                    or (offset - offset.dot(fwd) * fwd).length > tol
                    or (linear @ (far.co - near.co) - width * turn).length > tol):
                return None
            return {"face": face, "near": near, "far": far, "depth": depth, "gap": gap, "path": seen, "offset": offset}
        if len(onward) != 1 or not onward[0].is_contiguous:
            return None
        exit_edge = onward[0]
        if exit_edge != opposite:
            # At a corner only the side facing the next leg is valid.
            if leg == 2 or abs(depth - width) > tol:
                return None
            leg += 1
            across = span if b in exit_edge.verts else -span
            if (across - width * directions[leg]).length > tol:
                return None
        face = next(f for f in exit_edge.link_faces if f != face)
        entry = exit_edge
    return None


def metric_face_normal(face, mw):
    """Compute outward metric world unit normal (Newell method) for any polygon face."""
    verts = list(face.verts)
    if len(verts) < 3:
        return Vector((0.0, 0.0, 1.0))
    pts = [mw @ v.co for v in verts]
    n = Vector((0.0, 0.0, 0.0))
    cnt = len(pts)
    for i in range(cnt):
        a = pts[i]
        b = pts[(i + 1) % cnt]
        n.x += (a.y - b.y) * (a.z + b.z)
        n.y += (a.z - b.z) * (a.x + b.x)
        n.z += (a.x - b.x) * (a.y + b.y)
    if n.length < 1e-12:
        return Vector((0.0, 0.0, 1.0))
    n.normalize()
    return n


def metric_face_area(face, mw):
    """Compute metric world area of a polygon face."""
    pts = [mw @ v.co for v in face.verts]
    if len(pts) < 3:
        return 0.0
    area = 0.0
    p0 = pts[0]
    for i in range(1, len(pts) - 1):
        area += 0.5 * (pts[i] - p0).cross(pts[i + 1] - p0).length
    return area


def split_face_islands(faces, by_verts=False):
    """Partition `faces` into connected islands `list[list[BMFace]]` (by shared edge or shared vertex)."""
    target_set = set(faces)
    visited = set()
    islands = []
    for f in faces:
        if not f.is_valid or f in visited:
            continue
        comp = []
        stack = [f]
        visited.add(f)
        while stack:
            cur = stack.pop()
            comp.append(cur)
            elems = cur.verts if by_verts else cur.edges
            for elem in elems:
                for nf in elem.link_faces:
                    if nf in target_set and nf not in visited:
                        visited.add(nf)
                        stack.append(nf)
        islands.append(comp)
    return islands


def extract_island_boundary_loops(island_set):
    """
    Chain boundary edges of a single edge-connected face island into ordered loops.
    Returns list of `(vert_list, edge_list)` tuples.
    """
    outgoing = {}
    boundary_edges = []
    for f in island_set:
        for lp in f.loops:
            e = lp.edge
            if sum(1 for lf in e.link_faces if lf in island_set) == 1:
                v0 = lp.vert
                v1 = lp.link_loop_next.vert
                outgoing.setdefault(v0, []).append((v1, e, f))
                boundary_edges.append(e)

    visited_edges = set()
    loops = []
    for e_seed in boundary_edges:
        if e_seed in visited_edges:
            continue
        start_v = None
        for v_a, items in outgoing.items():
            for _v_b, e_i, _f_i in items:
                if e_i == e_seed:
                    start_v = v_a
                    break
            if start_v is not None:
                break
        if start_v is None:
            continue

        verts_loop = []
        edges_loop = []
        cur_v = start_v
        while True:
            nxt = None
            for cand in outgoing.get(cur_v, ()):
                if cand[1] not in visited_edges:
                    nxt = cand
                    break
            if nxt is None:
                break
            v_next, e_cur, _f_cur = nxt
            visited_edges.add(e_cur)
            verts_loop.append(cur_v)
            edges_loop.append(e_cur)
            cur_v = v_next
            if cur_v == start_v:
                break
        if verts_loop:
            loops.append((verts_loop, edges_loop))
    return loops


def analyze_island_planarity(island, mw, normal_dot_tol=0.99, plane_dist_tol_m=1e-3):
    """
    Measure true metric coplanarity (both face normal alignment AND signed distance to mean plane).
    Catches parallel-but-offset strips and folded non-planar bends cleanly.
    """
    n_sum = Vector((0.0, 0.0, 0.0))
    normals = []
    areas = []
    for f in island:
        nf = metric_face_normal(f, mw)
        af = metric_face_area(f, mw)
        normals.append(nf)
        areas.append(af)
        n_sum += nf * max(af, 1e-8)
    n_avg = n_sum.normalized() if n_sum.length > 1e-12 else Vector((0.0, 0.0, 1.0))
    min_dot = min((nf.dot(n_avg) for nf in normals), default=1.0)
    min_abs_dot = min((abs(nf.dot(n_avg)) for nf in normals), default=1.0)

    verts = {v for f in island for v in f.verts}
    dists = [(mw @ v.co).dot(n_avg) for v in verts]
    if dists:
        mean_d = sum(dists) / float(len(dists))
        max_dev = max(abs(d - mean_d) for d in dists)
    else:
        mean_d = 0.0
        max_dev = 0.0

    is_planar = (min_abs_dot >= normal_dot_tol) and (max_dev <= plane_dist_tol_m)
    return {
        "normal": n_avg,
        "plane_offset": mean_d,
        "min_dot": min_dot,
        "min_abs_dot": min_abs_dot,
        "max_plane_dev_m": max_dev,
        "total_area_m2": sum(areas),
        "is_planar": is_planar,
    }


def analyze_strip_island_for_tube(island, layers, mw):
    """
    Validate a single connected face island as a clean planar rectangular strip suitable for
    rolling into a tube (no holes, no step gaps, true coplanarity, consistent region/material).
    """
    if any(len(f.verts) != 4 for f in island):
        return {"ok": False, "error": "仅支持将纯四边面平面条带卷成圆管"}

    planarity = analyze_island_planarity(island, mw, normal_dot_tol=0.985, plane_dist_tol_m=1e-3)
    if not planarity["is_planar"]:
        return {"ok": False, "error": "存在非共面或折弯面片，仅支持将平坦平面条带卷成圆管"}

    island_set = set(island)
    loops = extract_island_boundary_loops(island_set)
    if len(loops) != 1:
        return {"ok": False, "error": "选中面片包含封闭立体或内部孔洞，无法直接卷成圆管"}

    region_layer = layers[ATTR_FACE_REGION_ID]
    sheet_layer = layers[ATTR_FACE_SHEET_ID]
    orient_layer = layers[ATTR_FACE_ORIENT]

    assigned_keys = {
        (int(f[sheet_layer]), int(f[region_layer]), int(f.material_index))
        for f in island
        if int(f[region_layer]) > 0
    }
    if len(assigned_keys) > 1:
        return {"ok": False, "error": "同一连通条带混用了多个不同区块或材质，请先统一或分片选中后再卷成圆管"}

    src_face = next((f for f in island if int(f[region_layer]) > 0), island[0])
    fr0 = get_quad_frame(src_face, mw, int(src_face[orient_layer]))
    if fr0 is None:
        return {"ok": False, "error": "无法识别平面条带的方向坐标系"}
    c0 = fr0["corners"]
    axis_u_w = ((mw @ c0[1].co) - (mw @ c0[0].co)).normalized()
    axis_v_w = ((mw @ c0[3].co) - (mw @ c0[0].co)).normalized()

    all_verts = {v for f in island for v in f.verts}
    pts_w = [mw @ v.co for v in all_verts]
    u_vals = [p.dot(axis_u_w) for p in pts_w]
    v_vals = [p.dot(axis_v_w) for p in pts_w]
    span_u = max(u_vals) - min(u_vals)
    span_v = max(v_vals) - min(v_vals)
    if span_u <= 1e-5 or span_v <= 1e-5:
        return {"ok": False, "error": "选中面片尺寸退化，无法卷成圆管"}

    rect_area = span_u * span_v
    if abs(planarity["total_area_m2"] - rect_area) > max(1e-4, 0.025 * rect_area):
        return {"ok": False, "error": "选中条带存在缺口或 L/T 形异形轮廓，请仅选中规则矩形条带卷成圆管"}

    return {
        "ok": True,
        "src_face": src_face,
        "normal": planarity["normal"],
        "axis_u_w": axis_u_w,
        "axis_v_w": axis_v_w,
        "span_u": span_u,
        "span_v": span_v,
        "u_min": min(u_vals),
        "u_max": max(u_vals),
        "v_min": min(v_vals),
        "v_max": max(v_vals),
        "all_verts": all_verts,
        "pts_w": pts_w,
    }


def find_external_shared_boundary_edges(target_faces):
    """
    Return boundary edges of `target_faces` that are still welded to unselected faces in the mesh.
    Solidifying across such edges would create 3-face non-manifold edges unless detached first.
    """
    target_set = set(target_faces)
    conflicts = []
    seen = set()
    for f in target_faces:
        for e in f.edges:
            if e in seen:
                continue
            seen.add(e)
            in_cnt = sum(1 for lf in e.link_faces if lf in target_set)
            if in_cnt == 1 and len(e.link_faces) > 1:
                conflicts.append(e)
    return conflicts


def count_non_manifold_edges(bm):
    """Count edges in `bm` shared by more than 2 faces (3+ face non-manifold edges)."""
    return sum(1 for e in bm.edges if e.is_valid and len(e.link_faces) > 2)


def verify_post_build_integrity(bm, prev_triple_count, mapped_faces, layers, layout, uv_layer_name=""):
    """
    Pre-commit topology & UV integrity guard:
    1) Rejects any newly introduced 3+ face non-manifold edge.
    2) Rejects missing UV layer or collapsed degenerate UVs on faces that required Trim mapping.
    """
    if count_non_manifold_edges(bm) > prev_triple_count:
        raise ValueError("检测到将新增三面共边（非流形冲突），已取消并保持原网格不变")

    if layout is None or not mapped_faces:
        return

    region_layer = layers[ATTR_FACE_REGION_ID]
    channels = uv_channels(bm)
    explicit_uv = bm.loops.layers.uv.get(uv_layer_name) if uv_layer_name else None
    fallback_uv = explicit_uv if explicit_uv is not None else bm.loops.layers.uv.active

    for f in mapped_faces:
        if not f.is_valid or int(f[region_layer]) <= 0:
            continue
        uv_layer = explicit_uv if uv_layer_name else bound_uv(f, layers, channels, fallback_uv)
        if uv_layer is None:
            raise ValueError("新生成面缺少有效 UV 层，已取消以保护原网格")
        uvs = [(lp[uv_layer].uv.x, lp[uv_layer].uv.y) for lp in f.loops]
        area2 = 0.0
        n = len(uvs)
        for i in range(n):
            x0, y0 = uvs[i]
            x1, y1 = uvs[(i + 1) % n]
            area2 += x0 * y1 - x1 * y0
        if abs(0.5 * area2) < 1e-9:
            raise ValueError("新生成面 UV 退化为单点或零面积，已取消以保护原网格")


def recommend_side_region_for_thickness(layout, thickness_m, fallback_width=0.25):
    """
    Find the Trim region in `layout` whose strip physical width best matches `thickness_m`.
    Returns `(best_region_dict, best_width_m, rel_diff)` or `(None, 0.0, 1.0)`.
    """
    if not layout or not layout.get("regions"):
        return None, 0.0, 1.0
    target = max(1e-4, float(thickness_m))
    best_reg = None
    best_w = 0.0
    best_diff = float("inf")
    for reg in layout["regions"]:
        if reg.get("tile_mode") not in ("TILE_U", "TILE_V"):
            continue
        w_m = resolve_region_strip_width(reg, fallback=fallback_width)
        # Same relative density deviation as the post-padding health check.
        diff = abs(w_m / target - 1.0)
        if diff < best_diff - 1e-6 or (abs(diff - best_diff) <= 1e-6 and best_reg is None):
            best_diff = diff
            best_reg = reg
            best_w = w_m
    return best_reg, best_w, best_diff


def side_band_hint(layout, thickness_m, tolerance):
    reg, width, error = recommend_side_region_for_thickness(layout, thickness_m)
    if reg is None or error > tolerance:
        return f"请单独规划 {thickness_m * 100:g} cm 侧面带"
    return f"可选 #{reg['id']}（{width * 100:g} cm，偏差 {error:.1%}）"
