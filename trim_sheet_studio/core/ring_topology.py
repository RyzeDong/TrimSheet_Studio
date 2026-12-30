# -*- coding: utf-8 -*-
"""
Welded quad rings and per-region texture cycles.

Key invariants:
- Prioritizes 0 N-gon / pure-quad output by propagating cuts across welded quad rings.
- Stops naturally at disconnected mesh boundaries (boundary edges) and non-quad boundaries.
- Rejects self-intersecting rings and orientation-reversing (Mobius) closed rings safely.
- When welded faces on the same ring have different trim periods (e.g. 1.0m wall + 0.5m base),
  combines the necessary cycle boundaries so topology remains 100% pure quads while each strip keeps its
  own UV period phase.
"""

from mathutils import Vector

from ..schema.mesh_attrs import ATTR_FACE_REGION_ID, ATTR_FACE_SHEET_ID, decode_orient
from .transaction import normal_matrix
from .period_math import (  # re-exported for backward compatibility
    get_face_cut_period,
    cycle,
    phase,
    breakpoints,
    sampling_spans,
)


# ---------------------------------------------------------------------------
# Local Quad Frame (world-consistent U+ right, V+ up + user orientation memory)
# ---------------------------------------------------------------------------

def _edge_is_slanted_in_quad(face, edge):
    """Return True if `edge` is NOT perpendicular to `face`'s two adjacent rail edges (e.g. 45-deg slanted bevel seam)."""
    if len(face.verts) != 4:
        return False
    ev = edge.verts[1].co - edge.verts[0].co
    elen = ev.length
    if elen < 1e-6:
        return False
    e_dir = ev / elen
    for v in edge.verts:
        for le in face.edges:
            if le == edge or v not in le.verts:
                continue
            rv = le.other_vert(v).co - v.co
            rlen = rv.length
            if rlen > 1e-6 and abs(e_dir.dot(rv / rlen)) > 0.08:
                return True
    return False


def is_adjacent_same_region_planar_bevel(
    face,
    bevel_layer,
    sheet_layer=None,
    region_layer=None,
    autocut_layer=None,
):
    """
    Return True when an ordinary face (or a coplanar autocut fragment of the same straight bar)
    shares a smooth, NON-perpendicular (slanted) contiguous edge with a same-region corner bevel arc.
    Concentric 90-degree arc bevels have strictly perpendicular boundaries and do NOT need bar rectification.
    """
    if bevel_layer is None or face[bevel_layer]:
        return False
    ref_n = face.normal
    ref_rid = face[region_layer] if region_layer is not None else None
    ref_sid = face[sheet_layer] if sheet_layer is not None else None
    visited = {face}
    stack = [face]
    while stack:
        cur = stack.pop()
        for edge in cur.edges:
            if not edge.is_contiguous:
                continue
            is_auto = autocut_layer is not None and int(edge[autocut_layer]) == 1
            for other in edge.link_faces:
                if other == cur:
                    continue
                if region_layer is not None and other[region_layer] != ref_rid:
                    continue
                if sheet_layer is not None and other[sheet_layer] != ref_sid:
                    continue
                if other[bevel_layer] == 1:
                    # Smooth corner arcs (coplanar fan = 1.0, curved side wall >= 0.707) stay > 0.35;
                    # 90-deg cap-to-wall intersections sit near 0.0 and remain strictly isolated.
                    # Only rectify straight bars when the bevel seam itself is slanted (legacy native bevel).
                    if other.normal.dot(cur.normal) > 0.35 and _edge_is_slanted_in_quad(cur, edge):
                        return True
                elif (
                    is_auto
                    and other not in visited
                    and len(other.verts) == 4
                    and other[bevel_layer] == 0
                    and other.normal.dot(ref_n) > 0.995
                ):
                    visited.add(other)
                    stack.append(other)
    return False


def get_quad_frame(
    face,
    matrix_world,
    orient_mask=0,
    *,
    rim_layer=None,
    bevel_layer=None,
    sheet_layer=None,
    region_layer=None,
    autocut_layer=None,
):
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
    w_pts = [linear @ (l.vert.co - loops[0].vert.co) for l in loops]

    # World face normal (handling non-uniform and negative/mirrored scales accurately)
    e_a = w_pts[1] - w_pts[0]
    e_b = w_pts[3] - w_pts[0]
    n_w = e_a.cross(e_b)
    if linear.determinant() < 0.0:
        n_w = -n_w
    if n_w.length < 1e-8:
        n_w = normal_matrix(matrix_world) @ face.normal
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

    p_bl, p_br, p_tr, p_tl = (w_pts[i] for i in idx)
    vec_b = p_br - p_bl
    vec_t = p_tr - p_tl
    vec_l = p_tl - p_bl
    vec_r = p_tr - p_br
    len_bottom = vec_b.length
    len_top = vec_t.length
    len_left = vec_l.length
    len_right = vec_r.length

    # Rectify solidified tube ends, bevel strips, curved path strips, and straight
    # bars directly meeting a same-region 2D corner bevel so shared edges stay seamless.
    miter = None
    rectify = False
    if rim_layer is not None and face[rim_layer]:
        def joins_rim(edge):
            return any(other != face and other[rim_layer] == face[rim_layer]
                       and other.normal.dot(face.normal) > 0.99999 for other in edge.link_faces)
        rectify = ((joins_rim(e_left) and joins_rim(e_right))
                   or (joins_rim(e_top) and joins_rim(e_bottom)))
    if not rectify and bevel_layer is not None:
        if face[bevel_layer] in (1, 2, 4):
            rectify = True
        elif is_adjacent_same_region_planar_bevel(
            face, bevel_layer, sheet_layer, region_layer, autocut_layer=autocut_layer
        ):
            rectify = True
    if not rectify and len_bottom > 1e-6 and len_top > 1e-6 and len_left > 1e-6 and len_right > 1e-6:
        par_u = (vec_b / len_bottom).dot(vec_t / len_top) > 0.995
        par_v = (vec_l / len_left).dot(vec_r / len_right) > 0.995
        try_u = par_u and (not par_v or max(len_bottom, len_top) >= max(len_left, len_right))
        try_v = par_v and not try_u
        if try_u:
            axis_u = (vec_b + vec_t).normalized()
            u_bl = 0.0
            u_br = (p_br - p_bl).dot(axis_u)
            u_tr = (p_tr - p_bl).dot(axis_u)
            u_tl = (p_tl - p_bl).dot(axis_u)
            skew_u = max(abs(u_tl - u_bl), abs(u_tr - u_br))
            if skew_u > 1e-3 * max(len_bottom, len_top) and u_br > u_bl + 1e-6 and u_tr > u_tl + 1e-6:
                u_lo = min(u_bl, u_tl)
                u_hi = max(u_br, u_tr)
                span_u = u_hi - u_lo
                perp_vec_l = (p_tl - p_bl) - axis_u * u_tl
                perp_vec_r = (p_tr - p_br) - axis_u * (u_tr - u_br)
                perp_l = perp_vec_l.length
                perp_r = perp_vec_r.length
                perp_v = 0.5 * (perp_l + perp_r)
                axis_v_vec = (perp_vec_l + perp_vec_r)
                if span_u > 1e-6 and perp_v > 1e-6 and axis_v_vec.length > 1e-6:
                    miter = {
                        "axis": "U",
                        "span_u": span_u,
                        "perp_v": perp_v,
                        "axis_u": axis_u.copy(),
                        "axis_v": axis_v_vec.normalized(),
                        "u_fracs": (
                            (u_bl - u_lo) / span_u,
                            (u_br - u_lo) / span_u,
                            (u_tr - u_lo) / span_u,
                            (u_tl - u_lo) / span_u,
                        ),
                    }
        elif try_v:
            axis_v = (vec_l + vec_r).normalized()
            pv_bl = 0.0
            pv_br = (p_br - p_bl).dot(axis_v)
            pv_tr = (p_tr - p_bl).dot(axis_v)
            pv_tl = (p_tl - p_bl).dot(axis_v)
            skew_v = max(abs(pv_br - pv_bl), abs(pv_tr - pv_tl))
            if skew_v > 1e-3 * max(len_left, len_right) and pv_tl > pv_bl + 1e-6 and pv_tr > pv_br + 1e-6:
                v_lo = min(pv_bl, pv_br)
                v_hi = max(pv_tl, pv_tr)
                span_v = v_hi - v_lo
                perp_vec_b = (p_br - p_bl) - axis_v * pv_br
                perp_vec_t = (p_tr - p_tl) - axis_v * (pv_tr - pv_tl)
                perp_b = perp_vec_b.length
                perp_t = perp_vec_t.length
                perp_u = 0.5 * (perp_b + perp_t)
                axis_u_vec = (perp_vec_b + perp_vec_t)
                if span_v > 1e-6 and perp_u > 1e-6 and axis_u_vec.length > 1e-6:
                    miter = {
                        "axis": "V",
                        "span_v": span_v,
                        "perp_u": perp_u,
                        "axis_u": axis_u_vec.normalized(),
                        "axis_v": axis_v.copy(),
                        "v_fracs": (
                            (pv_bl - v_lo) / span_v,
                            (pv_br - v_lo) / span_v,
                            (pv_tr - v_lo) / span_v,
                            (pv_tl - v_lo) / span_v,
                        ),
                    }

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
        "miter": miter,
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
        invalid_topology: str error message if ring is self-intersecting or orientation-reversing
    """
    orient_mask = start_face[orient_layer] if orient_layer is not None else 0
    frame = get_quad_frame(start_face, matrix_world, orient_mask)
    if frame is None:
        return None

    v_bl, v_br, v_tr, v_tl = frame["corners"]
    e_bottom, e_right, e_top, e_left = frame["edges"]

    if axis == "U":
        e_neg = (e_bottom, v_bl, v_br)
        e_pos = (e_top, v_tl, v_tr)
    else:
        e_neg = (e_left, v_bl, v_tl)
        e_pos = (e_right, v_br, v_tr)

    visited = {start_face}
    hit_non_quad = []
    is_closed = False
    invalid_topology = ""

    # Propagate forward (pos direction)
    pos_faces = []
    pos_edges = [e_pos]
    cur_face = start_face
    cur_edge, cur_s, cur_e = e_pos

    while True:
        if len(cur_edge.link_faces) != 2:
            break
        nf = cur_edge.link_faces[0] if cur_edge.link_faces[1] == cur_face else cur_edge.link_faces[1]
        if nf == start_face:
            # Reaching start_face here means cur_edge != e_neg[0] (perpendicular re-entry)
            invalid_topology = "环带从垂直边回环自交，无法安全切线"
            break
        if nf in visited:
            invalid_topology = "环带存在自交拓扑，无法安全切线"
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
            if opp_s != e_neg[1] or opp_e != e_neg[2]:
                invalid_topology = "闭合环带方向翻转，无法安全切线"
            else:
                is_closed = True
            break
        pos_edges.append(opp)
        cur_face = nf
        cur_edge, cur_s, cur_e = opp

    # Propagate backward (neg direction) unless closed or already invalid
    neg_faces = []
    neg_edges = [e_neg]
    if not is_closed and not invalid_topology:
        cur_face = start_face
        cur_edge, cur_s, cur_e = e_neg
        while True:
            if len(cur_edge.link_faces) != 2:
                break
            nf = cur_edge.link_faces[0] if cur_edge.link_faces[1] == cur_face else cur_edge.link_faces[1]
            if nf in visited:
                invalid_topology = "环带存在自交拓扑，无法安全切线"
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
        "invalid_topology": invalid_topology,
    }


def _is_square_corner(face, pivot, linear):
    # A rectangular grid also has square faces with two neighbours. Its
    # interior vertex has a fourth coplanar face where a turn has a gap.
    if sum(face.normal.dot(f.normal) > 0.99999 for f in pivot.link_faces) != 3:
        return False
    edges = [linear @ (e.verts[0].co - e.verts[1].co) for e in face.edges]
    width = edges[0].length
    tol = max(1e-5, width * 1e-4)
    return (
        width > tol
        and abs(edges[0].dot(edges[1])) <= tol * width
        and all(abs(edge.length - width) <= tol for edge in edges[1:])
    )


def square_turn_strips(scope, layers, mw):
    """Find planar strips containing a square turn, including unmarked 0.7.3 meshes.

    Inspect neighbours even for a single-face repair. Never expand the write
    scope. Opposite shared edges continue a strip, adjacent ones must turn.
    """
    sheet = layers[ATTR_FACE_SHEET_ID]
    region = layers[ATTR_FACE_REGION_ID]
    linear = mw.to_3x3()
    visited = set()
    turns = set()
    for seed in scope:
        if seed in visited:
            continue
        binding = (seed[sheet], seed[region])
        stack = [seed]
        members = set()
        has_turn = False
        while stack:
            face = stack.pop()
            if face in visited:
                continue
            visited.add(face)
            links = {}
            for edge in face.edges:
                if not edge.is_contiguous:
                    continue
                other = next(f for f in edge.link_faces if f != face)
                if (len(other.verts) == 4 and (other[sheet], other[region]) == binding
                        and face.normal.dot(other.normal) > 0.99999):
                    links[edge] = other
            if not links or len(links) > 2:
                continue
            if len(links) == 2:
                a, b = links
                pivot = next((v for v in a.verts if v in b.verts), None)
                if pivot is not None:
                    if not _is_square_corner(face, pivot, linear):
                        continue
                    has_turn = True
            members.add(face)
            stack.extend(links.values())
        if has_turn:
            turns.update(members & scope)
    return turns
