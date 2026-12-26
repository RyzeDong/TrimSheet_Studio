# -*- coding: utf-8 -*-
"""
Welded quad rings and per-region texture cycles.

Key invariants:
- Prioritizes 0 N-gon / pure-quad output by propagating cuts across welded quad rings.
- Stops naturally at disconnected mesh boundaries (boundary edges) and non-quad boundaries.
- When welded faces on the same ring have different trim periods (e.g. 1.0m wall + 0.5m base),
  combines the necessary cycle boundaries so topology remains 100% pure quads while each strip keeps its
  own UV period phase.
"""

import math
from mathutils import Vector

from ..schema.mesh_attrs import decode_orient


# ---------------------------------------------------------------------------
# Local Quad Frame (world-consistent U+ right, V+ up + user orientation memory)
# ---------------------------------------------------------------------------

def get_quad_frame(face, matrix_world, orient_mask=0):
    """
    Compute oriented corners & edges of a quad BMFace in world space.
    Returns dict:
        corners: (v_bl, v_br, v_tr, v_tl)
        edges: (e_bottom, e_right, e_top, e_left)
        len_u: average world length along U (bottom & top edges)
        len_v: average world length along V (left & right edges)
        base_idx: loop index of v_bl
    """
    if len(face.loops) != 4:
        return None

    loops = list(face.loops)
    # Remove translation before subtracting: large world coordinates otherwise
    # make equal periods on adjacent strips generate micrometre sliver faces.
    linear = matrix_world.to_3x3()
    w_pts = [linear @ (l.vert.co-loops[0].vert.co) for l in loops]

    # World face normal (handling non-uniform scale via cross product)
    e_a = w_pts[1] - w_pts[0]
    e_b = w_pts[3] - w_pts[0]
    n_w = e_a.cross(e_b)
    if n_w.length < 1e-8:
        n_w = (matrix_world.to_3x3() @ face.normal)
    if n_w.length < 1e-8:
        n_w = Vector((0.0, 0.0, 1.0))
    else:
        n_w.normalize()

    # Reference Up & Right (Right = Up x Normal in right-handed system)
    world_up = Vector((0.0, 0.0, 1.0))
    if abs(n_w.z) < 0.85:
        ref_up = world_up - n_w * world_up.dot(n_w)
    else:
        world_y = Vector((0.0, 1.0, 0.0))
        ref_up = world_y - n_w * world_y.dot(n_w)
    if ref_up.length < 1e-8:
        ref_up = Vector((1.0, 0.0, 0.0))
    else:
        ref_up.normalize()

    ref_right = ref_up.cross(n_w)
    if ref_right.length < 1e-8:
        ref_right = Vector((1.0, 0.0, 0.0))
    else:
        ref_right.normalize()

    # Pick edge most aligned with ref_right as default bottom edge (base_idx)
    best_idx = 0
    best_dot = -1e9
    for i in range(4):
        ev = w_pts[(i + 1) % 4] - w_pts[i]
        elen = ev.length
        if elen > 1e-8:
            d = (ev / elen).dot(ref_right)
            if d > best_dot:
                best_dot = d
                best_idx = i

    rot, _flip_u, _flip_v = decode_orient(orient_mask)
    base_idx = (best_idx + rot) % 4

    idx = [(base_idx + k) % 4 for k in range(4)]
    v_bl, v_br, v_tr, v_tl = [loops[i].vert for i in idx]
    e_bottom, e_right, e_top, e_left = [loops[i].edge for i in idx]

    len_bottom = (w_pts[idx[1]] - w_pts[idx[0]]).length
    len_top = (w_pts[idx[2]] - w_pts[idx[3]]).length
    len_left = (w_pts[idx[3]] - w_pts[idx[0]]).length
    len_right = (w_pts[idx[2]] - w_pts[idx[1]]).length

    return {
        "corners": (v_bl, v_br, v_tr, v_tl),
        "edges": (e_bottom, e_right, e_top, e_left),
        "len_u": 0.5 * (len_bottom + len_top),
        "len_v": 0.5 * (len_left + len_right),
        "len_bottom": len_bottom,
        "len_top": len_top,
        "len_left": len_left,
        "len_right": len_right,
        "base_idx": base_idx,
    }


def _find_opposite_edge_oriented(quad_face, edge, v_start, v_end):
    """
    Given a quad face and one of its edges oriented as (v_start -> v_end),
    return (opp_edge, opp_start, opp_end) with strictly parallel orientation.
    """
    loops = list(quad_face.loops)
    e_idx = None
    for i, l in enumerate(loops):
        if l.edge == edge:
            e_idx = i
            break
    if e_idx is None:
        return None

    opp_idx = (e_idx + 2) % 4
    opp_edge = loops[opp_idx].edge

    # Side edge attached to v_start connects to opp_start
    side_a = loops[(e_idx + 1) % 4].edge
    side_b = loops[(e_idx + 3) % 4].edge

    if v_start in side_a.verts:
        opp_start = side_a.other_vert(v_start)
        opp_end = side_b.other_vert(v_end)
    else:
        opp_start = side_b.other_vert(v_start)
        opp_end = side_a.other_vert(v_end)

    return (opp_edge, opp_start, opp_end)


def trace_quad_ring(start_face, axis, matrix_world, orient_layer=None):
    """
    Trace the entire welded quad ring passing through start_face along cuts perpendicular to `axis`.
    - axis == 'U': cuts cross bottom & top edges (propagating vertically across welded strips)
    - axis == 'V': cuts cross left & right edges (propagating horizontally across welded strips)

    Returns dict:
        faces: ordered list of BMFaces [f_0, ..., f_{m-1}]
        edges: ordered list of (BMEdge, v_start, v_end) [e_0, ..., e_m] (or m items if closed)
        is_closed: bool
        hit_non_quad: list of non-quad BMFaces encountered at ring boundaries
    """
    orient_mask = start_face[orient_layer] if orient_layer is not None else 0
    frame = get_quad_frame(start_face, matrix_world, orient_mask)
    if frame is None:
        return None

    v_bl, v_br, v_tr, v_tl = frame["corners"]
    e_bottom, e_right, e_top, e_left = frame["edges"]

    if axis == "U":
        # Cut edges along U: bottom (v_bl -> v_br) and top (v_tl -> v_tr)
        e_neg = (e_bottom, v_bl, v_br)
        e_pos = (e_top, v_tl, v_tr)
    else:
        # Cut edges along V: left (v_bl -> v_tl) and right (v_br -> v_tr)
        e_neg = (e_left, v_bl, v_tl)
        e_pos = (e_right, v_br, v_tr)

    visited = {start_face}
    hit_non_quad = []
    is_closed = False

    # Propagate forward (pos direction)
    pos_faces = []
    pos_edges = [e_pos]
    cur_face = start_face
    cur_edge, cur_s, cur_e = e_pos

    while True:
        if len(cur_edge.link_faces) != 2:
            # Disconnected boundary or non-manifold -> stop cleanly
            break
        nf = cur_edge.link_faces[0] if cur_edge.link_faces[1] == cur_face else cur_edge.link_faces[1]
        if nf == start_face:
            is_closed = True
            break
        if nf in visited:
            break
        if len(nf.verts) != 4:
            hit_non_quad.append(nf)
            break
        opp = _find_opposite_edge_oriented(nf, cur_edge, cur_s, cur_e)
        if opp is None:
            break
        visited.add(nf)
        pos_faces.append(nf)
        opp_edge, opp_s, opp_e = opp
        if opp_edge == e_neg[0]:
            is_closed = True
            break
        pos_edges.append(opp)
        cur_face = nf
        cur_edge, cur_s, cur_e = opp

    # Propagate backward (neg direction) unless closed
    neg_faces = []
    neg_edges = [e_neg]
    if not is_closed:
        cur_face = start_face
        cur_edge, cur_s, cur_e = e_neg
        while True:
            if len(cur_edge.link_faces) != 2:
                break
            nf = cur_edge.link_faces[0] if cur_edge.link_faces[1] == cur_face else cur_edge.link_faces[1]
            if nf in visited:
                break
            if len(nf.verts) != 4:
                hit_non_quad.append(nf)
                break
            opp = _find_opposite_edge_oriented(nf, cur_edge, cur_s, cur_e)
            if opp is None:
                break
            visited.add(nf)
            neg_faces.append(nf)
            neg_edges.append(opp)
            cur_face = nf
            cur_edge, cur_s, cur_e = opp

    # Combine in strict spatial order: neg (reversed) -> start -> pos
    ordered_faces = list(reversed(neg_faces)) + [start_face] + pos_faces
    if is_closed:
        # Closed ring: m faces and m edges; edge[i] is between face[i-1] and face[i]
        ordered_edges = [e_neg] + pos_edges
    else:
        # Open ring: m faces and m+1 edges; face[i] sits between edges[i] and edges[i+1]
        ordered_edges = list(reversed(neg_edges)) + pos_edges

    return {
        "axis": axis,
        "faces": ordered_faces,
        "edges": ordered_edges,
        "is_closed": is_closed,
        "hit_non_quad": hit_non_quad,
    }


# ---------------------------------------------------------------------------
# Cross-Period GCD & Cut Parameter Math
# ---------------------------------------------------------------------------

def get_face_cut_period(
    region,
    axis,
    keep_uv_in_01=True,
    strip_scale_mode="KEEP_ASPECT",
    face_len_u=None,
    face_len_v=None,
):
    """
    Return the physical tiling period (in meters) along `axis` ('U' or 'V') if this region
    requires auto-slicing along that axis; otherwise return None (no slicing needed).
    When `keep_uv_in_01=True` (default), even full-width strips slice & fold cleanly inside [0, 1]!
    """
    if region is None:
        return None
    tile_mode = region.get("tile_mode", "TILE_U")
    phys_w, phys_h = region.get("physical_size_m", [1.0, 1.0])
    pw = max(0.01, float(phys_w))
    ph = max(0.01, float(phys_h))

    if axis == "U":
        if tile_mode in ("TILE_U", "TILE_UV"):
            if keep_uv_in_01 or not region.get("full_span_u", False):
                if (
                    strip_scale_mode == "KEEP_ASPECT"
                    and tile_mode == "TILE_U"
                    and face_len_v is not None
                    and face_len_v > 1e-4
                ):
                    return max(0.01, pw * (float(face_len_v) / ph))
                return pw
    elif axis == "V":
        if tile_mode in ("TILE_V", "TILE_UV"):
            if keep_uv_in_01 or not region.get("full_span_v", False):
                if (
                    strip_scale_mode == "KEEP_ASPECT"
                    and tile_mode == "TILE_V"
                    and face_len_u is not None
                    and face_len_u > 1e-4
                ):
                    return max(0.01, ph * (float(face_len_u) / pw))
                return ph
    return None


def cycle(length, period, mode, anchor, offset=None):
    """Return starting phase and number of cycles, in texture-period units."""
    if not period:
        return 0., 1.
    n = length / period
    if not math.isfinite(n) or n > 8192:
        raise ValueError("切线数超出安全范围，请检查模型单位和区块尺寸")
    if offset is not None:
        return offset / period, n
    if mode != "STRICT_CROP":
        count = {"FIT_CEIL": math.ceil(n-1e-6), "FIT_FLOOR": math.floor(n+1e-6),
                 "FIT_NEAREST": round(n)}[mode]
        return 0., max(1, count)
    rem = n - math.floor(n)
    if rem < 1e-6 or 1-rem < 1e-6:
        return 0., n
    if anchor == "CENTER":
        return ((1-n)/2 if n < 1 else -rem/2), n
    return (1-rem if anchor == "END" else 0.), n


def phase(span, a, b):
    start, count = span
    p, q = start + count*a, start + count*b
    idx = math.floor((p+q)/2)
    if min(p, q) < idx-1e-4 or max(p, q) > idx+1.0001:
        raise ValueError("区块折回位置与切线不一致")
    return max(0., min(1., p-idx)), max(0., min(1., q-idx)), idx


def breakpoints(span):
    start, count = span
    lo, hi = sorted((start, start + count))
    return [(k-start)/count for k in range(math.floor(lo)+1, math.ceil(hi))
            if lo+1e-6 < k < hi-1e-6]


def sampling_spans(reg, fr, mode, anchor, keep, scale, run_offset=None):
    """Share the physical sampling interval between assignment, preview and final mapping."""
    rules = reg.get("rules", {}) if reg else {}
    spans = []
    # A shortened rigid trim uses the bottom of its artwork at native density.
    # A taller request cannot fit without distortion and must remain diagnosable.
    crop_height = (
        rules.get("fixed_height")
        and mode == "STRICT_CROP"
        and fr["len_v"] < reg["physical_size_m"][1] - 1e-5
    )
    if crop_height:
        scale = "STRICT_TD"
    for axis in "UV":
        if crop_height and axis == "V":
            spans.append((0.0, fr["len_v"] / reg["physical_size_m"][1]))
            continue
        offset = run_offset if axis == "U" else None
        period = get_face_cut_period(
            reg, axis, keep or offset is not None, scale, fr["len_u"], fr["len_v"]
        )
        if offset is not None and not period:
            raise ValueError("连续铺设要求区块允许横向平铺")
        length = fr["len_" + axis.lower()]
        spans.append(cycle(length, period, mode, anchor, offset))
    return spans
