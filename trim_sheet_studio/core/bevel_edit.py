# -*- coding: utf-8 -*-
"""
Non-destructive Bevel workflow helpers for Trim Sheet Studio (0.7.11):
- Pre-bevel EditMesh snapshot & session restore ('取消倒角')
- 2D/3D orthogonal square-corner & 45-degree miter corner guide detection (clickable blue dashed rings)
- High-performance local 2-ring off-mesh preview solver (blue highlight wireframe without modifying mesh)
- Lossless 2D/3D square-corner -> 45-degree miter ring conversion (with safe outer transition-edge dissolve)
- Sub-strip bevel classification separating corner arc strips (tss_bevel=1 + preserved tss_rim on top/bottom/inner/outer)
  from 3D edge fillets (tss_bevel=2), ensuring straightened seamless UVs across bevel & subsequent '更新模型与UV'.
"""

import bmesh
from mathutils import Vector

from ..schema.layout_schema import index_regions_by_id
from ..schema.mesh_attrs import (
    ATTR_EDGE_AUTOCUT,
    ATTR_EDGE_LOCK,
    ATTR_FACE_BEVEL,
    ATTR_FACE_ORIENT,
    ATTR_FACE_REGION_ID,
    ATTR_FACE_RIM,
    ATTR_FACE_SHEET_ID,
    ATTR_FACE_ZONE,
    ALL_FACE_FLOAT_ATTRS,
    ALL_FACE_INT_ATTRS,
    decode_orient,
    encode_orient,
    ensure_bmesh_layers,
    get_bmesh_layers,
)
from .edit_mesh import write_edit_mesh
from .layout_service import build_sheet_layout_map, get_image_sheet_id, resolve_layout_for_face
from .modeling_preflight import metric_face_area, metric_face_normal, split_face_islands
from .quad_slicer import stage_sync
from .ring_topology import _is_square_corner, get_quad_frame
from .transaction import metric_matrix


def _quant_pt(vec, scale=10000.0):
    return (int(round(vec.x * scale)), int(round(vec.y * scale)), int(round(vec.z * scale)))


def _stable_guide_id(kind, pts_local):
    coords = sorted(_quant_pt(p, 1000.0) for p in pts_local)
    return f"{kind}:" + ";".join(f"{x},{y},{z}" for x, y, z in coords)


def capture_edit_snapshot(obj):
    """Capture an independent BMesh copy of the current EditMesh (for '取消倒角')."""
    if obj is None or obj.type != "MESH" or obj.mode != "EDIT":
        return None
    bm = bmesh.from_edit_mesh(obj.data)
    ensure_bmesh_layers(bm)
    return bm.copy()


def restore_edit_snapshot(obj, snapshot_bm):
    """Restore a saved EditMesh snapshot cleanly in-place with full Undo/attribute preservation."""
    if obj is None or obj.type != "MESH" or obj.mode != "EDIT" or snapshot_bm is None:
        return False
    write_edit_mesh(obj.data, snapshot_bm)
    return True


def capture_pre_bevel_state(obj):
    """Record lightweight pre-bevel topology info to identify exact new bevel faces."""
    if obj is None or obj.type != "MESH" or obj.mode != "EDIT":
        return None
    bm = bmesh.from_edit_mesh(obj.data)
    layers = ensure_bmesh_layers(bm)
    bevel_layer = layers[ATTR_FACE_BEVEL]
    sel_face_sigs = set()
    for f in bm.faces:
        if f.select:
            sel_face_sigs.add((_quant_pt(f.calc_center_median()), _quant_pt(f.normal, 1000.0)))
    return {
        "face_count": len(bm.faces),
        "vert_count": len(bm.verts),
        "edge_count": len(bm.edges),
        "pre_bevel_count": sum(1 for f in bm.faces if f[bevel_layer]),
        "pre_sel_face_sigs": sel_face_sigs,
    }


# ---------------------------------------------------------------------------
# 2D & 3D Square-Corner + 45-deg Miter Ring Detection
# ---------------------------------------------------------------------------

def _find_square_face_spec(face, linear, lock_layer):
    """
    Detect an orthogonal 90-degree strip square corner face on either a 2D sheet (boundary outer edges)
    or a 3D solidified frame (perpendicular outer rim walls attached to outer edges).
    Returns dict or None.
    """
    if not face.is_valid or face.hide or len(face.verts) != 4:
        return None
    interior = []
    outer = []
    is_solid = False
    for e in face.edges:
        if e.is_boundary:
            outer.append((e, None))
        elif e.is_contiguous:
            other = next((lf for lf in e.link_faces if lf != face), None)
            if other is None or len(other.verts) != 4 or other.hide:
                return None
            dot = other.normal.dot(face.normal)
            if dot > 0.9995:
                interior.append((e, other))
            elif abs(dot) < 0.08:
                outer.append((e, other))
                is_solid = True
            else:
                return None
        else:
            return None

    if len(interior) != 2 or len(outer) != 2:
        return None
    # Both outer edges must be either boundary (2D) or perpendicular walls (3D)
    if is_solid and any(w is None for _, w in outer):
        return None

    (e_a, bar_a), (e_b, bar_b) = interior
    if bar_a == bar_b:
        return None
    if lock_layer is not None and (e_a[lock_layer] or e_b[lock_layer]):
        return None

    v_in = next((v for v in e_a.verts if v in e_b.verts), None)
    if v_in is None:
        return None
    if not _is_square_corner(face, v_in, linear):
        return None

    o_e0, o_w0 = outer[0]
    o_e1, o_w1 = outer[1]
    v_out = next((v for v in o_e0.verts if v in o_e1.verts), None)
    if v_out is None or v_out == v_in:
        return None

    v_a_out = e_a.other_vert(v_in)
    v_b_out = e_b.other_vert(v_in)
    if v_a_out not in (o_e0.verts[0], o_e0.verts[1], o_e1.verts[0], o_e1.verts[1]):
        return None
    if v_b_out not in (o_e0.verts[0], o_e0.verts[1], o_e1.verts[0], o_e1.verts[1]):
        return None
    # Coplanar face count at outer joints must be exactly 2 (square + bar) so grid corners are excluded
    copl_a = sum(1 for lf in v_a_out.link_faces if not lf.hide and lf.normal.dot(face.normal) > 0.9995)
    copl_b = sum(1 for lf in v_b_out.link_faces if not lf.hide and lf.normal.dot(face.normal) > 0.9995)
    if copl_a != 2 or copl_b != 2:
        return None

    # Pair outer edge/wall with bar_a vs bar_b
    if v_a_out in o_e0.verts:
        oe_a, ow_a = o_e0, o_w0
        oe_b, ow_b = o_e1, o_w1
    else:
        oe_a, ow_a = o_e1, o_w1
        oe_b, ow_b = o_e0, o_w0

    return {
        "face": face,
        "bar_a": bar_a,
        "bar_b": bar_b,
        "e_a": e_a,
        "e_b": e_b,
        "v_in": v_in,
        "v_out": v_out,
        "v_a_out": v_a_out,
        "v_b_out": v_b_out,
        "oe_a": oe_a,
        "oe_b": oe_b,
        "ow_a": ow_a,
        "ow_b": ow_b,
        "is_solid": is_solid,
    }


def _find_square_corner_spec(face, linear, lock_layer):
    """Backward-compatible helper returning tuple for 2D planar square corners."""
    spec = _find_square_face_spec(face, linear, lock_layer)
    if spec is None or spec["is_solid"]:
        return None
    return (spec["face"], spec["bar_a"], spec["bar_b"], spec["e_a"], spec["e_b"], spec["v_in"], spec["v_out"])


def _find_perp_edge_from_vert(vert, ref_normal, linear, *, prefer_faces=None, max_abs_dot=0.2):
    """Find a vertical/thickness edge leaving `vert` nearly parallel to `ref_normal` (perpendicular to cap plane)."""
    best = None
    best_score = -1.0
    for e in vert.link_edges:
        if e.hide:
            continue
        vec = linear @ (e.other_vert(vert).co - vert.co)
        elen = vec.length
        if elen < 1e-5:
            continue
        align = abs((vec / elen).dot(ref_normal))
        if align < 1.0 - max_abs_dot:
            continue
        bonus = 0.0
        if prefer_faces is not None:
            shared = sum(1 for lf in e.link_faces if lf in prefer_faces)
            if shared == 2:
                bonus = 2.0
            elif shared == 1:
                bonus = 0.5
        score = align + bonus
        if score > best_score:
            best_score = score
            best = e
    return best


def _build_3d_square_spec(top_spec, square_by_face, mw, linear, lock_layer):
    """Upgrade a solidified square face spec into a full 3D corner spec (closed or open back)."""
    f_top = top_spec["face"]
    n_top = metric_face_normal(f_top, mw)
    ow_a, ow_b = top_spec["ow_a"], top_spec["ow_b"]

    e_out_v = _find_perp_edge_from_vert(top_spec["v_out"], n_top, linear, prefer_faces={ow_a, ow_b})
    if e_out_v is None or (lock_layer is not None and e_out_v[lock_layer]):
        return None
    v_out_b = e_out_v.other_vert(top_spec["v_out"])
    out_dir = (linear @ (v_out_b.co - top_spec["v_out"].co))
    out_len = out_dir.length
    if out_len < 1e-5:
        return None
    out_dir_n = out_dir / out_len

    # Find matching inner thickness edge leaving v_in in the same direction
    e_in_v = None
    for e in top_spec["v_in"].link_edges:
        if e.hide or (lock_layer is not None and e[lock_layer]):
            continue
        vec = linear @ (e.other_vert(top_spec["v_in"]).co - top_spec["v_in"].co)
        elen = vec.length
        if elen > 1e-5 and (vec / elen).dot(out_dir_n) > 0.92 and abs(elen - out_len) <= max(1e-3, 0.25 * out_len):
            e_in_v = e
            break
    if e_in_v is None:
        return None
    v_in_b = e_in_v.other_vert(top_spec["v_in"])

    # Outer transition vertical edges (between corner outer walls and straight bar outer walls)
    e_va = _find_perp_edge_from_vert(top_spec["v_a_out"], n_top, linear, prefer_faces={ow_a})
    e_vb = _find_perp_edge_from_vert(top_spec["v_b_out"], n_top, linear, prefer_faces={ow_b})

    # Optional opposite (bottom) square face if solidified with closed back
    bot_spec = None
    for cand_f in v_out_b.link_faces:
        if cand_f == f_top or cand_f.hide or cand_f not in square_by_face:
            continue
        cs = square_by_face[cand_f]
        if cs["v_out"] == v_out_b and cs["v_in"] == v_in_b and metric_face_normal(cand_f, mw).dot(n_top) < -0.995:
            bot_spec = cs
            break

    return {
        "kind": "SQUARE_3D",
        "top": top_spec,
        "bot": bot_spec,
        "e_out_v": e_out_v,
        "e_in_v": e_in_v,
        "e_va": e_va,
        "e_vb": e_vb,
        "v_in_t": top_spec["v_in"],
        "v_out_t": top_spec["v_out"],
        "v_in_b": v_in_b,
        "v_out_b": v_out_b,
    }


def _is_miter_diagonal_edge(edge, linear, bevel_layer, lock_layer):
    """Return `(fa, fb, v0, v1)` if `edge` is a 45-degree miter corner edge between two coplanar strip quads."""
    if not edge.is_valid or edge.hide or not edge.is_contiguous:
        return None
    if lock_layer is not None and edge[lock_layer]:
        return None
    fa, fb = edge.link_faces[0], edge.link_faces[1]
    if fa.hide or fb.hide or len(fa.verts) != 4 or len(fb.verts) != 4:
        return None
    if bevel_layer is not None and (fa[bevel_layer] or fb[bevel_layer]):
        return None
    if fa.normal.dot(fb.normal) < 0.999:
        return None
    v0, v1 = edge.verts[0], edge.verts[1]
    d_vec = linear @ (v1.co - v0.co)
    d_len = d_vec.length
    if d_len < 1e-5:
        return None
    d_dir = d_vec / d_len

    def _adj_dir(face, v):
        for le in face.edges:
            if le != edge and v in le.verts:
                vec = linear @ (le.other_vert(v).co - v.co)
                if vec.length > 1e-5:
                    return vec.normalized()
        return None

    da0, db0 = _adj_dir(fa, v0), _adj_dir(fb, v0)
    da1, db1 = _adj_dir(fa, v1), _adj_dir(fb, v1)
    if not (da0 and db0 and da1 and db1):
        return None
    # Straight continuation cuts have da0 · db0 ≈ -1.0; a 90-deg miter corner has da0 · db0 ≈ 0.0 (range [-0.45, 0.45])
    if abs(da0.dot(db0)) > 0.45 or abs(da1.dot(db1)) > 0.45:
        return None
    # Diagonal edge must sit cleanly angled between the two bars (not collinear with either bar)
    for vec in (da0, db0, da1, db1):
        ad = abs(vec.dot(d_dir))
        if ad < 0.35 or ad > 0.94:
            return None
    return (fa, fb, v0, v1)


def detect_bevel_corner_guides(obj):
    """
    Scan EditMesh for all clickable blue-dashed corner guides:
    - SQUARE_3D: solidified 90-degree square corners (closed or open back)
    - SQUARE_2D: single-sheet 90-degree square corners
    - MITER_3D: solidified 45-degree miter corner rings (top + outer + bottom + inner edges)
    - MITER_2D: single-sheet 45-degree miter edges
    """
    if obj is None or obj.type != "MESH" or obj.mode != "EDIT":
        return []
    bm = bmesh.from_edit_mesh(obj.data)
    bm.normal_update()
    bm.verts.index_update()
    bm.edges.index_update()
    bm.faces.index_update()
    layers = get_bmesh_layers(bm)
    lock_layer = layers.get(ATTR_EDGE_LOCK)
    bevel_layer = layers.get(ATTR_FACE_BEVEL)
    mw = obj.matrix_world
    m_metric = metric_matrix(obj)
    linear = m_metric.to_3x3()

    guides = []

    # 1. Detect all 2D and 3D square corners
    square_by_face = {}
    for f in bm.faces:
        if bevel_layer is not None and f[bevel_layer]:
            continue
        spec = _find_square_face_spec(f, linear, lock_layer)
        if spec is not None:
            square_by_face[f] = spec

    used_squares = set()
    for f, spec in square_by_face.items():
        if f in used_squares:
            continue
        if not spec["is_solid"]:
            used_squares.add(f)
            v_in, v_out = spec["v_in"], spec["v_out"]
            p0, p1 = mw @ v_in.co, mw @ v_out.co
            guides.append({
                "id": _stable_guide_id("SQUARE_2D", (v_in.co, v_out.co)),
                "kind": "SQUARE_2D",
                "segments_world": [(p0, p1)],
                "face_indices": [f.index],
                "edge_indices": [],
                "vert_indices": [v_in.index, v_out.index],
                "center_world": 0.5 * (p0 + p1),
            })
            continue

        s3d = _build_3d_square_spec(spec, square_by_face, m_metric, linear, lock_layer)
        if s3d is None:
            continue
        used_squares.add(f)
        face_idxs = [f.index]
        if s3d["bot"] is not None:
            used_squares.add(s3d["bot"]["face"])
            face_idxs.append(s3d["bot"]["face"].index)

        p_it = mw @ s3d["v_in_t"].co
        p_ot = mw @ s3d["v_out_t"].co
        p_ob = mw @ s3d["v_out_b"].co
        p_ib = mw @ s3d["v_in_b"].co
        segs = [(p_it, p_ot), (p_ot, p_ob)]
        if s3d["bot"] is not None:
            segs.append((p_ob, p_ib))
        segs.append((p_ib, p_it))
        edge_idxs = [s3d["e_out_v"].index, s3d["e_in_v"].index]
        vert_idxs = [s3d["v_in_t"].index, s3d["v_out_t"].index, s3d["v_out_b"].index, s3d["v_in_b"].index]
        guides.append({
            "id": _stable_guide_id("SQUARE_3D", (s3d["v_in_t"].co, s3d["v_out_t"].co, s3d["v_out_b"].co, s3d["v_in_b"].co)),
            "kind": "SQUARE_3D",
            "segments_world": segs,
            "face_indices": sorted(face_idxs),
            "edge_indices": sorted(edge_idxs),
            "vert_indices": sorted(set(vert_idxs)),
            "center_world": 0.25 * (p_it + p_ot + p_ob + p_ib),
        })

    # 2. Detect existing 3D miter rings & 2D miter diagonal edges
    miter_edges = {}
    for e in bm.edges:
        info = _is_miter_diagonal_edge(e, linear, bevel_layer, lock_layer)
        if info is not None:
            miter_edges[e] = info

    used_miters = set()
    for e, (fa, _fb, v0, v1) in miter_edges.items():
        if e in used_miters:
            continue
        n_cap = metric_face_normal(fa, m_metric)
        ev0 = _find_perp_edge_from_vert(v0, n_cap, linear)
        ev1 = _find_perp_edge_from_vert(v1, n_cap, linear)

        # Verify ev0 and ev1 go in the same thickness direction with matching length
        is_3d_ring = False
        if ev0 is not None and ev1 is not None and ev0 != ev1:
            if (lock_layer is None or (not ev0[lock_layer] and not ev1[lock_layer])):
                vb0 = ev0.other_vert(v0)
                vb1 = ev1.other_vert(v1)
                d0 = linear @ (vb0.co - v0.co)
                d1 = linear @ (vb1.co - v1.co)
                if d0.length > 1e-5 and d1.length > 1e-5:
                    if d0.normalized().dot(d1.normalized()) > 0.92 and abs(d0.length - d1.length) <= max(1e-3, 0.25 * max(d0.length, d1.length)):
                        is_3d_ring = True

        if is_3d_ring:
            vb0 = ev0.other_vert(v0)
            vb1 = ev1.other_vert(v1)
            e_bot = bm.edges.get((vb0, vb1))
            used_miters.add(e)
            ring_edges = [e, ev1]
            if e_bot is not None and e_bot in miter_edges:
                used_miters.add(e_bot)
                ring_edges.append(e_bot)
            ring_edges.append(ev0)

            p0, p1, pb1, pb0 = mw @ v0.co, mw @ v1.co, mw @ vb1.co, mw @ vb0.co
            segs = [(p0, p1), (p1, pb1)]
            if e_bot is not None and e_bot in miter_edges:
                segs.append((pb1, pb0))
            segs.append((pb0, p0))
            guides.append({
                "id": _stable_guide_id("MITER_3D", (v0.co, v1.co, vb1.co, vb0.co)),
                "kind": "MITER_3D",
                "segments_world": segs,
                "face_indices": [],
                "edge_indices": sorted({re.index for re in ring_edges}),
                "vert_indices": sorted({v0.index, v1.index, vb0.index, vb1.index}),
                "center_world": 0.25 * (p0 + p1 + pb1 + pb0),
            })
        else:
            used_miters.add(e)
            p0, p1 = mw @ v0.co, mw @ v1.co
            guides.append({
                "id": _stable_guide_id("MITER_2D", (v0.co, v1.co)),
                "kind": "MITER_2D",
                "segments_world": [(p0, p1)],
                "face_indices": [],
                "edge_indices": [e.index],
                "vert_indices": sorted({v0.index, v1.index}),
                "center_world": 0.5 * (p0 + p1),
            })

    return guides


# ---------------------------------------------------------------------------
# 2D & 3D Square-Corner -> 45-deg Miter Ring Conversion (Shared by Preview & Execute)
# ---------------------------------------------------------------------------

def _convert_2d_square_in_bm(bm, spec, layers):
    """Convert one 2D planar square corner in `bm` into a 45-deg miter edge; returns the new diagonal edge or None."""
    autocut_layer = layers[ATTR_EDGE_AUTOCUT]
    lock_layer = layers[ATTR_EDGE_LOCK]
    f = spec["face"]
    bar_a, bar_b = spec["bar_a"], spec["bar_b"]
    e_a, e_b = spec["e_a"], spec["e_b"]
    v_in, v_out = spec["v_in"], spec["v_out"]
    if not (f.is_valid and bar_a.is_valid and bar_b.is_valid and e_a.is_valid and e_b.is_valid):
        return None

    bar_a_attrs = {k: bar_a[layers[k]] for k in (*ALL_FACE_INT_ATTRS, *ALL_FACE_FLOAT_ATTRS)}
    bar_b_attrs = {k: bar_b[layers[k]] for k in (*ALL_FACE_INT_ATTRS, *ALL_FACE_FLOAT_ATTRS)}
    bar_a_meta = (bar_a.material_index, bool(bar_a.smooth), set(bar_a.verts) - set(e_a.verts))
    bar_b_meta = (bar_b.material_index, bool(bar_b.smooth), set(bar_b.verts) - set(e_b.verts))

    _nf, nl = bmesh.utils.face_split(f, v_in, v_out)
    nl.edge[autocut_layer] = 0
    nl.edge[lock_layer] = 0

    bmesh.ops.dissolve_edges(bm, edges=[e_a, e_b], use_verts=True, use_face_split=False)
    bm.normal_update()

    diag_edge = bm.edges.get((v_in, v_out))
    if diag_edge is None or not diag_edge.is_valid:
        return None
    diag_edge[autocut_layer] = 0
    for lf in diag_edge.link_faces:
        lf_verts = set(lf.verts)
        if bar_a_meta[2] and bar_a_meta[2].issubset(lf_verts):
            for k, val in bar_a_attrs.items():
                lf[layers[k]] = val
            lf.material_index = bar_a_meta[0]
            lf.smooth = bar_a_meta[1]
        elif bar_b_meta[2] and bar_b_meta[2].issubset(lf_verts):
            for k, val in bar_b_attrs.items():
                lf[layers[k]] = val
            lf.material_index = bar_b_meta[0]
            lf.smooth = bar_b_meta[1]
    return diag_edge


def _convert_3d_square_in_bm(bm, s3d, layers):
    """
    Convert one solidified 3D square corner in `bm` cleanly into a 45-deg miter ring
    (top diagonal + outer vertical + optional bottom diagonal + inner vertical), safely
    dissolving redundant outer transition vertical edges so large bevel radii never collide.
    Returns list of valid BMEdges forming the new corner ring.
    """
    autocut_layer = layers[ATTR_EDGE_AUTOCUT]
    lock_layer = layers[ATTR_EDGE_LOCK]
    sheet_layer = layers[ATTR_FACE_SHEET_ID]
    region_layer = layers[ATTR_FACE_REGION_ID]
    rim_layer = layers[ATTR_FACE_RIM]

    top = s3d["top"]
    bot = s3d["bot"]
    v_in_t, v_out_t = s3d["v_in_t"], s3d["v_out_t"]
    v_in_b, v_out_b = s3d["v_in_b"], s3d["v_out_b"]
    if not (top["face"].is_valid and v_in_t.is_valid and v_out_t.is_valid and v_in_b.is_valid and v_out_b.is_valid):
        return []

    # Record restoration metadata for every straight bar & outer wall that will absorb a corner triangle/facet
    restore_specs = []

    def _record_donor(donor_face, dissolve_edge):
        if donor_face is None or not donor_face.is_valid:
            return
        far_verts = set(donor_face.verts) - set(dissolve_edge.verts)
        if not far_verts:
            return
        attrs = {k: donor_face[layers[k]] for k in (*ALL_FACE_INT_ATTRS, *ALL_FACE_FLOAT_ATTRS)}
        restore_specs.append((far_verts, attrs, donor_face.material_index, bool(donor_face.smooth)))

    dissolve_edges = []
    for cap in (top, bot):
        if cap is None or not cap["face"].is_valid:
            continue
        _record_donor(cap["bar_a"], cap["e_a"])
        _record_donor(cap["bar_b"], cap["e_b"])
        dissolve_edges.extend((cap["e_a"], cap["e_b"]))

    # Safely dissolve outer transition vertical edges (between corner outer cap wall and straight outer bar wall)
    for trans_e, corner_wall in ((s3d["e_va"], top["ow_a"]), (s3d["e_vb"], top["ow_b"])):
        if trans_e is None or not trans_e.is_valid or not trans_e.is_contiguous:
            continue
        if trans_e[lock_layer] or trans_e.seam or not corner_wall.is_valid:
            continue
        other_wall = next((lf for lf in trans_e.link_faces if lf != corner_wall), None)
        if other_wall is None or not other_wall.is_valid or len(other_wall.verts) != 4:
            continue
        if other_wall.normal.dot(corner_wall.normal) < 0.999:
            continue
        if (
            other_wall[sheet_layer] == corner_wall[sheet_layer]
            and other_wall[region_layer] == corner_wall[region_layer]
            and other_wall[rim_layer] == corner_wall[rim_layer]
            and other_wall.material_index == corner_wall.material_index
        ):
            _record_donor(other_wall, trans_e)
            dissolve_edges.append(trans_e)

    # Split top (and optional bottom) square corner along exact 45-degree diagonal
    _nf_t, nl_t = bmesh.utils.face_split(top["face"], v_in_t, v_out_t)
    nl_t.edge[autocut_layer] = 0
    nl_t.edge[lock_layer] = 0

    if bot is not None and bot["face"].is_valid:
        _nf_b, nl_b = bmesh.utils.face_split(bot["face"], v_in_b, v_out_b)
        nl_b.edge[autocut_layer] = 0
        nl_b.edge[lock_layer] = 0

    valid_diss = list(dict.fromkeys(e for e in dissolve_edges if e.is_valid))
    if valid_diss:
        bmesh.ops.dissolve_edges(bm, edges=valid_diss, use_verts=True, use_face_split=False)
    bm.normal_update()

    ring_pairs = [(v_in_t, v_out_t), (v_out_t, v_out_b), (v_in_b, v_in_t)]
    if bot is not None:
        ring_pairs.insert(2, (v_out_b, v_in_b))

    ring_edges = []
    touched_faces = set()
    for va, vb in ring_pairs:
        if va.is_valid and vb.is_valid:
            ed = bm.edges.get((va, vb))
            if ed is not None and ed.is_valid:
                ed[autocut_layer] = 0
                ring_edges.append(ed)
                touched_faces.update(ed.link_faces)

    # Restore donor attributes onto all merged quads touching the new miter ring
    for lf in touched_faces:
        if not lf.is_valid:
            continue
        lf_verts = set(lf.verts)
        for far_verts, attrs, mat_idx, smooth in restore_specs:
            if all(v.is_valid for v in far_verts) and far_verts.issubset(lf_verts):
                for k, val in attrs.items():
                    lf[layers[k]] = val
                lf.material_index = mat_idx
                lf.smooth = smooth
                break

    return ring_edges


def convert_selected_square_corners_to_miter(obj):
    """
    Convert selected 2D or 3D orthogonal square-corner quads (or their interior edges) in Edit Mode
    cleanly into 45-degree miter rings and select those edges in EDGE mode.
    Returns count of converted corners.
    """
    if obj is None or obj.type != "MESH" or obj.mode != "EDIT":
        return 0
    bm = bmesh.from_edit_mesh(obj.data)
    bm.normal_update()
    layers = ensure_bmesh_layers(bm)
    lock_layer = layers[ATTR_EDGE_LOCK]
    mw = metric_matrix(obj)
    linear = mw.to_3x3()

    square_by_face = {}
    for f in bm.faces:
        spec = _find_square_face_spec(f, linear, lock_layer)
        if spec is not None:
            square_by_face[f] = spec
    if not square_by_face:
        return 0

    candidate_faces = []
    sel_faces = [f for f in bm.faces if f.select and not f.hide]
    if sel_faces:
        if all(f in square_by_face for f in sel_faces):
            candidate_faces = list(sel_faces)
    elif "EDGE" in bm.select_mode:
        sel_edges = {e for e in bm.edges if e.select and not e.hide}
        if len(sel_edges) >= 2:
            touched = {f for e in sel_edges for f in e.link_faces if f in square_by_face}
            matched = []
            consumed = set()
            for f in touched:
                sp = square_by_face[f]
                if sp["e_a"] in sel_edges and sp["e_b"] in sel_edges:
                    matched.append(f)
                    consumed.add(sp["e_a"])
                    consumed.add(sp["e_b"])
            if matched and consumed == sel_edges:
                candidate_faces = matched

    if not candidate_faces:
        return 0

    ring_vert_pairs = []
    converted_count = 0
    handled = set()
    for corner in candidate_faces:
        if not corner.is_valid or corner in handled:
            continue
        spec = _find_square_face_spec(corner, linear, lock_layer)
        if spec is None:
            continue
        if not spec["is_solid"]:
            handled.add(corner)
            ed = _convert_2d_square_in_bm(bm, spec, layers)
            if ed is not None:
                ring_vert_pairs.append((ed.verts[0], ed.verts[1]))
                converted_count += 1
        else:
            # Refresh live square map for 3D pairing
            live_sq = {f: _find_square_face_spec(f, linear, lock_layer) for f in bm.faces if f.is_valid}
            live_sq = {f: sp for f, sp in live_sq.items() if sp is not None}
            s3d = _build_3d_square_spec(spec, live_sq, mw, linear, lock_layer)
            if s3d is None:
                continue
            handled.add(corner)
            if s3d["bot"] is not None:
                handled.add(s3d["bot"]["face"])
            edges = _convert_3d_square_in_bm(bm, s3d, layers)
            if edges:
                for ed in edges:
                    ring_vert_pairs.append((ed.verts[0], ed.verts[1]))
                converted_count += 1

    if not converted_count:
        return 0

    bm.select_history.clear()
    bm.faces.active = None
    for domain in (bm.faces, bm.edges, bm.verts):
        for elem in domain:
            if elem.select:
                elem.select_set(False)
    bm.select_mode = {"EDGE"}
    selected_edges = []
    for va, vb in ring_vert_pairs:
        if va.is_valid and vb.is_valid:
            ed = bm.edges.get((va, vb))
            if ed is not None and not ed.hide:
                ed.select_set(True)
                selected_edges.append(ed)
    bm.select_flush_mode()
    if selected_edges:
        bm.select_history.add(selected_edges[-1])
    bm.normal_update()
    bmesh.update_edit_mesh(obj.data, loop_triangles=True, destructive=True)
    return converted_count


# ---------------------------------------------------------------------------
# Preview Target Collection & High-Performance 2-Ring Off-Mesh Preview Solver
# ---------------------------------------------------------------------------

def collect_bevel_preview_targets(obj, guides=None, selected_guide_ids=None):
    """
    Build a lightweight, index-only target payload from clicked blue corner guides (Plan B)
    or manual Edit-Mode selection (edges / vertices / square-corner faces).
    Returns `(targets_dict, error_message)`.
    """
    if obj is None or obj.type != "MESH" or obj.mode != "EDIT":
        return None, "请在编辑模式下使用倒角"

    bm = bmesh.from_edit_mesh(obj.data)
    bm.verts.index_update()
    bm.edges.index_update()
    bm.faces.index_update()

    chosen_guides = []
    if guides and selected_guide_ids:
        id_set = set(selected_guide_ids)
        chosen_guides = [g for g in guides if g["id"] in id_set]

    if chosen_guides:
        return {
            "source": "GUIDES",
            "guides": [
                {
                    "id": g["id"],
                    "kind": g["kind"],
                    "face_indices": list(g["face_indices"]),
                    "edge_indices": list(g["edge_indices"]),
                    "vert_indices": list(g["vert_indices"]),
                }
                for g in chosen_guides
            ],
            "edge_indices": [],
            "vert_indices": [],
            "affect": "EDGES",
        }, ""

    # Fallback: check if user manually selected square-corner faces or their interior edges
    layers = get_bmesh_layers(bm)
    lock_layer = layers.get(ATTR_EDGE_LOCK)
    mw = metric_matrix(obj)
    linear = mw.to_3x3()
    sel_faces = [f for f in bm.faces if f.select and not f.hide]
    if sel_faces:
        all_guides = guides if guides is not None else detect_bevel_corner_guides(obj)
        sel_f_idxs = {f.index for f in sel_faces}
        matched_sq = [
            g for g in all_guides
            if g["kind"] in ("SQUARE_2D", "SQUARE_3D") and set(g["face_indices"]).intersection(sel_f_idxs)
        ]
        if matched_sq and all(
            _find_square_face_spec(f, linear, lock_layer) is not None for f in sel_faces
        ):
            return {
                "source": "GUIDES",
                "guides": [
                    {
                        "id": g["id"],
                        "kind": g["kind"],
                        "face_indices": list(g["face_indices"]),
                        "edge_indices": list(g["edge_indices"]),
                        "vert_indices": list(g["vert_indices"]),
                    }
                    for g in matched_sq
                ],
                "edge_indices": [],
                "vert_indices": [],
                "affect": "EDGES",
            }, ""

    sel_edges = [e.index for e in bm.edges if e.select and not e.hide]
    if sel_edges:
        return {
            "source": "EDGES",
            "guides": [],
            "edge_indices": sel_edges,
            "vert_indices": [],
            "affect": "EDGES",
        }, ""

    sel_verts = [v.index for v in bm.verts if v.select and not v.hide]
    if sel_verts:
        return {
            "source": "VERTS",
            "guides": [],
            "edge_indices": [],
            "vert_indices": sel_verts,
            "affect": "VERTICES",
        }, ""

    return None, "请先点击蓝色转角虚线选圈，或选中要倒角的边/顶点"


def _extract_local_sub_bmesh(src_bm, seed_vert_indices, max_full_copy_faces=1500):
    """
    Extract a fast 2-ring local sub-BMesh around `seed_vert_indices` so preview updates stay <1ms
    even on dense 100k-face meshes. Returns `(sub_bm, vert_map_orig_to_sub, edge_map, face_map)`.
    """
    src_bm.verts.ensure_lookup_table()
    src_bm.edges.ensure_lookup_table()
    src_bm.faces.ensure_lookup_table()

    if len(src_bm.faces) <= max_full_copy_faces:
        sub = src_bm.copy()
        sub.verts.ensure_lookup_table()
        sub.edges.ensure_lookup_table()
        sub.faces.ensure_lookup_table()
        v_map = {i: sub.verts[i] for i in range(len(sub.verts))}
        e_map = {i: sub.edges[i] for i in range(len(sub.edges))}
        f_map = {i: sub.faces[i] for i in range(len(sub.faces))}
        return sub, v_map, e_map, f_map

    # 2-ring face neighborhood around seed vertices
    ring_verts = {src_bm.verts[i] for i in seed_vert_indices if 0 <= i < len(src_bm.verts)}
    local_faces = set()
    for _hop in range(2):
        next_verts = set(ring_verts)
        for v in ring_verts:
            for f in v.link_faces:
                if f not in local_faces:
                    local_faces.add(f)
                    next_verts.update(f.verts)
        ring_verts = next_verts

    sub = bmesh.new()
    src_layers = get_bmesh_layers(src_bm)
    sub_layers = ensure_bmesh_layers(sub)
    v_map = {}
    for v in ring_verts:
        nv = sub.verts.new(v.co)
        v_map[v.index] = nv
    sub.verts.ensure_lookup_table()

    f_map = {}
    for f in local_faces:
        try:
            nf = sub.faces.new([v_map[v.index] for v in f.verts])
        except ValueError:
            continue
        nf.material_index = f.material_index
        nf.smooth = f.smooth
        for key in (*ALL_FACE_INT_ATTRS, *ALL_FACE_FLOAT_ATTRS):
            sl = src_layers.get(key)
            if sl is not None:
                nf[sub_layers[key]] = f[sl]
        f_map[f.index] = nf

    e_map = {}
    for e in src_bm.edges:
        va = v_map.get(e.verts[0].index)
        vb = v_map.get(e.verts[1].index)
        if va is not None and vb is not None:
            ne = sub.edges.get((va, vb))
            if ne is not None:
                for key in (ATTR_EDGE_AUTOCUT, ATTR_EDGE_LOCK):
                    sl = src_layers.get(key)
                    if sl is not None:
                        ne[sub_layers[key]] = e[sl]
                e_map[e.index] = ne

    sub.normal_update()
    return sub, v_map, e_map, f_map


def _prepare_bevel_geom_in_bm(bm, targets, v_map, e_map, f_map, mw, layers):
    """
    Convert any SQUARE_2D / SQUARE_3D guide targets in `bm` into 45-deg miter rings and return
    `(geom_list, converted_square_count, error_msg)`.
    """
    linear = mw.to_3x3()
    lock_layer = layers[ATTR_EDGE_LOCK]

    if targets["source"] == "VERTS":
        verts = [v_map[i] for i in targets["vert_indices"] if i in v_map and v_map[i].is_valid]
        return verts, 0, "" if verts else "未找到可倒角的顶点"

    if targets["source"] == "EDGES":
        edges = [e_map[i] for i in targets["edge_indices"] if i in e_map and e_map[i].is_valid]
        return edges, 0, "" if edges else "未找到可倒角的边"

    # source == "GUIDES"
    bevel_edges = []
    converted = 0
    for g in targets["guides"]:
        kind = g["kind"]
        if kind in ("MITER_2D", "MITER_3D"):
            for ei in g["edge_indices"]:
                ed = e_map.get(ei)
                if ed is not None and ed.is_valid:
                    bevel_edges.append(ed)
        elif kind == "SQUARE_2D":
            f0 = f_map.get(g["face_indices"][0]) if g["face_indices"] else None
            if f0 is None or not f0.is_valid:
                continue
            sp = _find_square_face_spec(f0, linear, lock_layer)
            if sp is not None and not sp["is_solid"]:
                ed = _convert_2d_square_in_bm(bm, sp, layers)
                if ed is not None and ed.is_valid:
                    bevel_edges.append(ed)
                    converted += 1
        elif kind == "SQUARE_3D":
            f0 = f_map.get(g["face_indices"][0]) if g["face_indices"] else None
            if f0 is None or not f0.is_valid:
                continue
            live_sq = {}
            for lf in bm.faces:
                if lf.is_valid:
                    sp_c = _find_square_face_spec(lf, linear, lock_layer)
                    if sp_c is not None:
                        live_sq[lf] = sp_c
            sp0 = live_sq.get(f0)
            if sp0 is not None and sp0["is_solid"]:
                s3d = _build_3d_square_spec(sp0, live_sq, mw, linear, lock_layer)
                if s3d is not None:
                    ring_eds = _convert_3d_square_in_bm(bm, s3d, layers)
                    bevel_edges.extend(ring_eds)
                    converted += 1

    # Deduplicate valid edges
    unique_edges = list(dict.fromkeys(e for e in bevel_edges if e.is_valid))
    if not unique_edges:
        return [], converted, "所选转角已发生变化，请重新点选蓝色虚线"
    return unique_edges, converted, ""


def _run_bmesh_bevel(bm, geom, params, *, is_vertex_mode=False):
    """Invoke `bmesh.ops.bevel` cleanly with Blender 4.2~5.3 compatible keyword arguments."""
    offset = max(0.0, float(params.get("offset", 0.05)))
    offset_type = str(params.get("offset_type", "OFFSET") or "OFFSET")
    segments = max(1, min(64, int(params.get("segments", 3))))
    profile = max(0.0, min(1.0, float(params.get("profile", 0.5))))
    clamp_overlap = bool(params.get("clamp_overlap", True))
    affect = "VERTICES" if is_vertex_mode else str(params.get("affect", "EDGES") or "EDGES")
    if offset <= 1e-7:
        return {"faces": [], "edges": [], "verts": []}
    return bmesh.ops.bevel(
        bm,
        geom=list(geom),
        offset=offset,
        offset_type=offset_type,
        segments=segments,
        profile=profile,
        affect=affect,
        clamp_overlap=clamp_overlap,
        loop_slide=True,
        miter_outer="SHARP",
        miter_inner="SHARP",
    )


def compute_bevel_preview(obj, targets, params):
    """
    Fast non-destructive off-mesh bevel preview solver (2-ring local ROI).
    Never mutates the live EditMesh; returns world-space blue wireframe segments & light fill tris.
    """
    if obj is None or obj.type != "MESH" or obj.mode != "EDIT" or not targets:
        return {"ok": False, "wire_segments": [], "tri_verts": [], "face_count": 0, "warning": ""}

    src_bm = bmesh.from_edit_mesh(obj.data)
    src_bm.verts.ensure_lookup_table()
    src_bm.edges.ensure_lookup_table()
    src_bm.faces.ensure_lookup_table()

    seed_verts = set()
    if targets["source"] == "GUIDES":
        for g in targets["guides"]:
            seed_verts.update(g["vert_indices"])
            for fi in g["face_indices"]:
                if 0 <= fi < len(src_bm.faces):
                    seed_verts.update(v.index for v in src_bm.faces[fi].verts)
            for ei in g["edge_indices"]:
                if 0 <= ei < len(src_bm.edges):
                    seed_verts.update(v.index for v in src_bm.edges[ei].verts)
    elif targets["source"] == "EDGES":
        for ei in targets["edge_indices"]:
            if 0 <= ei < len(src_bm.edges):
                seed_verts.update(v.index for v in src_bm.edges[ei].verts)
    elif targets["source"] == "VERTS":
        seed_verts.update(targets["vert_indices"])

    if not seed_verts:
        return {"ok": False, "wire_segments": [], "tri_verts": [], "face_count": 0, "warning": "未找到有效预切目标"}

    mw = obj.matrix_world
    m_metric = metric_matrix(obj)
    sub_bm, v_map, e_map, f_map = _extract_local_sub_bmesh(src_bm, seed_verts)
    try:
        sub_layers = ensure_bmesh_layers(sub_bm)
        geom, _conv, err = _prepare_bevel_geom_in_bm(sub_bm, targets, v_map, e_map, f_map, m_metric, sub_layers)
        if err or not geom:
            return {"ok": False, "wire_segments": [], "tri_verts": [], "face_count": 0, "warning": err}

        res = _run_bmesh_bevel(sub_bm, geom, params, is_vertex_mode=(targets.get("affect") == "VERTICES"))
        new_faces = [f for f in res.get("faces", ()) if f.is_valid]
        degen_faces, overlap_verts = _detect_bevel_degeneracy(new_faces, m_metric)
        warn = ""
        if degen_faces or overlap_verts:
            warn = "当前参数可能产生重叠或退化面，建议调小宽度或开启“钳制重叠”"

        seen_edges = set()
        wire_segments = []
        tri_verts = []
        for f in new_faces:
            for e in f.edges:
                if e not in seen_edges:
                    seen_edges.add(e)
                    wire_segments.append((mw @ e.verts[0].co, mw @ e.verts[1].co))
            pts = [mw @ v.co for v in f.verts]
            if len(pts) >= 3:
                p0 = pts[0]
                for i in range(1, len(pts) - 1):
                    tri_verts.extend((p0, pts[i], pts[i + 1]))

        return {
            "ok": True,
            "wire_segments": wire_segments,
            "tri_verts": tri_verts,
            "face_count": len(new_faces),
            "degen_faces": degen_faces,
            "overlap_verts": overlap_verts,
            "warning": warn,
        }
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "wire_segments": [], "tri_verts": [], "face_count": 0, "warning": str(exc)}
    finally:
        sub_bm.free()


# ---------------------------------------------------------------------------
# Sub-strip Classification & Seamless Straightened UV Post-Processing
# ---------------------------------------------------------------------------

def _identify_new_bevel_faces(bm, pre_state):
    """Identify faces created by a native `MESH_OT_bevel` call (legacy compatibility path)."""
    sel_faces = [f for f in bm.faces if f.is_valid and f.select and not f.hide]
    if not sel_faces:
        return []
    if not pre_state:
        return sel_faces
    delta = len(bm.faces) - int(pre_state.get("face_count", 0))
    pre_sigs = pre_state.get("pre_sel_face_sigs") or set()
    if pre_sigs and delta > 0 and len(sel_faces) > delta:
        filtered = [
            f for f in sel_faces
            if (_quant_pt(f.calc_center_median()), _quant_pt(f.normal, 1000.0)) not in pre_sigs
        ]
        if filtered:
            return filtered
    return sel_faces


def _split_bevel_sub_strips(new_quads, mw):
    """
    Partition newly created bevel quads into smooth sub-strips by dihedral continuity (`dot > 0.60`),
    cleanly separating a solidified corner bevel ring into 4 distinct bands:
    top fan strip, bottom fan strip, outer curved wall strip, and inner curved wall strip.
    """
    quad_set = set(new_quads)
    normals = {f: metric_face_normal(f, mw) for f in new_quads}
    visited = set()
    strips = []
    for seed in new_quads:
        if seed in visited or not seed.is_valid:
            continue
        comp = []
        queue = [seed]
        visited.add(seed)
        while queue:
            cur = queue.pop()
            comp.append(cur)
            cur_n = normals[cur]
            for e in cur.edges:
                if not e.is_contiguous:
                    continue
                other = next((lf for lf in e.link_faces if lf != cur), None)
                if other is None or other not in quad_set or other in visited:
                    continue
                # Smooth segments within the same bevel fan/arc stay above dot > 0.35 (~69 deg);
                # top/bottom caps meet vertical side walls at 90 deg (dot ~= 0.0) and split cleanly!
                if cur_n.dot(normals[other]) > 0.35:
                    visited.add(other)
                    queue.append(other)
        strips.append(comp)
    return strips


def _sub_strip_external_ends(strip, strip_set, new_face_set):
    """
    Collect external non-bevel neighbor faces touching `strip` and identify whether any
    neighbor (including adjacent side faces) is a non-quad cap (e.g., 5-gon cap on a 3D box fillet).
    """
    ext_neighbors = []
    seen = set()
    has_non_quad_neighbor = False
    for f in strip:
        for e in f.edges:
            if not e.is_contiguous:
                continue
            other = next((lf for lf in e.link_faces if lf != f), None)
            if other is None or not other.is_valid or other in strip_set:
                continue
            if len(other.verts) != 4:
                has_non_quad_neighbor = True
            if other not in new_face_set and other not in seen:
                seen.add(other)
                ext_neighbors.append((e, f, other))
    return ext_neighbors, has_non_quad_neighbor


def _orient_3d_bevel_island(island, island_set, mw, layers, layout, sheets):
    """
    Align every quad in a 3D edge-bevel island (tss_bevel == 2) so its tiling axis runs lengthwise
    along the beveled edge rather than sideways across the fillet profile.
    """
    orient_layer = layers[ATTR_FACE_ORIENT]
    sheet_layer = layers[ATTR_FACE_SHEET_ID]
    region_layer = layers[ATTR_FACE_REGION_ID]
    linear = mw.to_3x3()

    quads = [f for f in island if len(f.verts) == 4]
    if not quads:
        return

    axis_by_face = {}
    queue = []
    for f in quads:
        rail_edges = []
        f_edges = list(f.edges)
        for e_idx, e in enumerate(f_edges):
            if not e.is_contiguous:
                continue
            other = next((lf for lf in e.link_faces if lf != f), None)
            if other is None:
                continue
            if other not in island_set:
                opp = f_edges[(e_idx + 2) % 4]
                opp_other = next((lf for lf in opp.link_faces if lf != f), None)
                if opp_other is not None:
                    if len(other.verts) == 4 or (opp_other in island_set):
                        rail_edges.append(e)
        if rail_edges:
            best_e = max(
                rail_edges,
                key=lambda ed: (
                    1 if any(
                        opp_lf in island_set
                        for opp_lf in f_edges[(f_edges.index(ed) + 2) % 4].link_faces
                        if opp_lf != f
                    ) else 0,
                    (linear @ (ed.verts[1].co - ed.verts[0].co)).length,
                ),
            )
            vec = linear @ (best_e.verts[1].co - best_e.verts[0].co)
            if vec.length > 1e-6:
                axis_by_face[f] = vec.normalized()
                queue.append(f)

    while queue:
        cur = queue.pop(0)
        cur_ax = axis_by_face[cur]
        for e in cur.edges:
            if not e.is_contiguous:
                continue
            e_vec = linear @ (e.verts[1].co - e.verts[0].co)
            if e_vec.length <= 1e-6:
                continue
            other = next((lf for lf in e.link_faces if lf != cur), None)
            if other is None or other not in island_set or other in axis_by_face or len(other.verts) != 4:
                continue
            if abs(e_vec.normalized().dot(cur_ax)) > 0.75:
                axis_by_face[other] = e_vec.normalized()
                queue.append(other)

    for f in quads:
        rid = int(f[region_layer])
        f_lay = resolve_layout_for_face(int(f[sheet_layer]), layout, sheets) if layout else None
        reg = index_regions_by_id(f_lay).get(rid) if (f_lay and rid > 0) else None
        tile_mode = str(reg.get("tile_mode") or "TILE_U") if reg else "TILE_U"
        fr0 = get_quad_frame(
            f,
            mw,
            0,
            rim_layer=layers[ATTR_FACE_RIM],
            bevel_layer=layers[ATTR_FACE_BEVEL],
            sheet_layer=sheet_layer,
            region_layer=region_layer,
        )
        if fr0 is None:
            continue
        ax = axis_by_face.get(f)
        if ax is not None:
            e_u = linear @ (fr0["corners"][1].co - fr0["corners"][0].co)
            e_v = linear @ (fr0["corners"][3].co - fr0["corners"][0].co)
            du = abs(e_u.normalized().dot(ax)) if e_u.length > 1e-6 else 0.0
            dv = abs(e_v.normalized().dot(ax)) if e_v.length > 1e-6 else 0.0
            want_v_along = tile_mode == "TILE_V"
            rot = (1 if du > dv else 0) if want_v_along else (1 if dv > du else 0)
        else:
            rot = 0
            if tile_mode == "TILE_U" and fr0["len_v"] > fr0["len_u"] + 1e-4:
                rot = 1
            elif tile_mode == "TILE_V" and fr0["len_u"] > fr0["len_v"] + 1e-4:
                rot = 1
        _old_rot, fu, fv = decode_orient(f[orient_layer])
        f[orient_layer] = encode_orient(rot, fu, fv)


def _detect_bevel_degeneracy(faces, mw):
    """Check bevel faces for zero-area slivers, tiny edges, or coincident overlapping vertices."""
    linear = mw.to_3x3()
    verts = set()
    degen_faces = 0
    for f in faces:
        if not f.is_valid:
            continue
        if metric_face_area(f, mw) < 1e-8 or any((linear @ (e.verts[1].co - e.verts[0].co)).length < 1e-5 for e in f.edges):
            degen_faces += 1
        verts.update(f.verts)
    buckets = {}
    overlap_verts = 0
    for v in verts:
        key = _quant_pt(mw @ v.co, 10000.0)
        if key in buckets:
            overlap_verts += 1
        else:
            buckets[key] = v
    return degen_faces, overlap_verts


def _classify_and_sync_bevel_faces(
    obj,
    bm,
    new_faces,
    layout,
    *,
    fallback_region_id=0,
    image=None,
    uv_layer_name="",
    repeat_mode="REPEAT",
    anchor_mode="START",
    strip_scale_mode="KEEP_ASPECT",
    keep_uv_in_01=True,
):
    """
    Core post-bevel classifier & UV synchronizer shared by both `execute_bevel_with_params`
    and legacy `postprocess_native_bevel`.

    Crucially classifies by smooth dihedral sub-strip so solidified L/frame corner bevels keep
    top, bottom, outer wall (rim=1), and inner wall (rim=2) as separate `tss_bevel=1` continuous
    arc strips (zero 90-deg flips, zero seams, zero giant squashed checkers), while preserving
    `tss_bevel=2` on standalone 3D edge fillets (such as box edges with 5-gon caps).
    """
    mw = metric_matrix(obj)
    if abs(mw.to_3x3().determinant()) < 1e-12:
        return {"ok": False, "count": 0, "warning": "物体存在零缩放，无法自动对齐倒角 UV"}

    bm.normal_update()
    layers = ensure_bmesh_layers(bm)
    bevel_layer = layers[ATTR_FACE_BEVEL]
    rim_layer = layers[ATTR_FACE_RIM]
    sheet_layer = layers[ATTR_FACE_SHEET_ID]
    region_layer = layers[ATTR_FACE_REGION_ID]
    zone_layer = layers[ATTR_FACE_ZONE]
    autocut_layer = layers[ATTR_EDGE_AUTOCUT]

    new_faces = [f for f in new_faces if f.is_valid]
    if not new_faces:
        return {"ok": False, "count": 0}
    new_face_set = set(new_faces)

    sheets = build_sheet_layout_map()
    fallback_sid = get_image_sheet_id(image, persist=False) if image is not None else 0
    next_zone = max((int(f[zone_layer]) for f in bm.faces), default=0) + 1

    # Clear inherited autocut flags on every edge of new bevel faces so bevels can never be dissolved
    for nf in new_faces:
        for e in nf.edges:
            if e[autocut_layer]:
                e[autocut_layer] = 0

    new_non_quads = [f for f in new_faces if len(f.verts) != 4]
    new_quads = [f for f in new_faces if len(f.verts) == 4]

    # Mark bevel-created non-quad caps (e.g. vertex bevel or 3-edge corner patch)
    for nqf in new_non_quads:
        nqf[bevel_layer] = 3

    sub_strips = _split_bevel_sub_strips(new_quads, mw)
    strip_infos = []
    for strip in sub_strips:
        sset = set(strip)
        ext_entries, has_nq_nb = _sub_strip_external_ends(strip, sset, new_face_set)
        strip_infos.append({
            "faces": strip,
            "set": sset,
            "ext_entries": ext_entries,
            "has_nq_nb": has_nq_nb,
            "kind": None,  # "PLANAR_ARC" | "WALL_ARC" | "EDGE_FILLET"
            "donor": None,
            "rim_val": 0,
        })

    # Pass 1: Identify 2D planar corner fan strips (top / bottom caps of 2D or 3D corner bevels)
    planar_arc_faces = set()
    for info in strip_infos:
        strip = info["faces"]
        ref_n = metric_face_normal(strip[0], mw)
        if not all(metric_face_normal(f, mw).dot(ref_n) > 0.999 for f in strip):
            continue
        copl_exts = [other for _e, _f, other in info["ext_entries"] if metric_face_normal(other, mw).dot(ref_n) > 0.999]
        all_copl_or_perp = all(
            metric_face_normal(other, mw).dot(ref_n) > 0.999
            or abs(metric_face_normal(other, mw).dot(ref_n)) < 0.35
            for _e, _f, other in info["ext_entries"]
        )
        if copl_exts and all_copl_or_perp:
            info["kind"] = "PLANAR_ARC"
            donor = next((o for o in copl_exts if int(o[region_layer]) > 0), copl_exts[0])
            info["donor"] = donor
            info["rim_val"] = int(donor[rim_layer])
            planar_arc_faces.update(strip)

    # Pass 2: Identify curved corner side walls (inner/outer walls of solidified L/frame corners)
    for info in strip_infos:
        if info["kind"] is not None:
            continue
        strip = info["faces"]
        if info["has_nq_nb"]:
            continue
        ext_quads = [other for _e, _f, other in info["ext_entries"] if len(other.verts) == 4]
        if len(ext_quads) < 2:
            continue
        # Check if this curved strip runs alongside a Pass-1 planar fan strip (solidified frame corner!)
        touches_planar_arc = any(
            lf in planar_arc_faces
            for f in strip
            for e in f.edges
            if e.is_contiguous
            for lf in e.link_faces
            if lf != f
        )
        # Group external quad ends by (sheet, region, rim) to check matching continuous straight walls
        by_key = {}
        for o in ext_quads:
            key = (int(o[sheet_layer]), int(o[region_layer]), int(o[rim_layer]))
            by_key.setdefault(key, []).append(o)
        best_key, best_group = max(by_key.items(), key=lambda kv: len(kv[1]))
        if touches_planar_arc and len(best_group) >= 2:
            info["kind"] = "WALL_ARC"
            info["donor"] = best_group[0]
            info["rim_val"] = best_key[2]
        elif len(best_group) >= 2 and best_key[1] > 0 and best_key[2] > 0:
            # Solidified rim strip turning a corner even when only the rim wall was beveled
            info["kind"] = "WALL_ARC"
            info["donor"] = best_group[0]
            info["rim_val"] = best_key[2]

    # Pass 3: Remaining sub-strips are true 3D edge fillets (tss_bevel = 2)
    corner_arc_seeds = set()
    touched_neighbors = set()
    fillet_faces = []
    for info in strip_infos:
        strip = info["faces"]
        ext_faces = [other for _e, _f, other in info["ext_entries"]]
        touched_neighbors.update(ext_faces)
        if info["kind"] in ("PLANAR_ARC", "WALL_ARC"):
            donor = info["donor"]
            rim_val = info["rim_val"]
            for nf in strip:
                if donor is not None and int(donor[region_layer]) > 0:
                    nf[sheet_layer] = donor[sheet_layer]
                    nf[region_layer] = donor[region_layer]
                    nf.material_index = donor.material_index
                elif int(nf[region_layer]) <= 0 and layout is not None and fallback_region_id > 0:
                    nf[sheet_layer] = fallback_sid
                    nf[region_layer] = int(fallback_region_id)
                nf[bevel_layer] = 1
                nf[rim_layer] = rim_val
                corner_arc_seeds.add(nf)
        else:
            info["kind"] = "EDGE_FILLET"
            donor = next((o for o in ext_faces if int(o[region_layer]) > 0), None)
            ext_rims = {int(o[rim_layer]) for o in ext_faces}
            shared_rim = next(iter(ext_rims)) if len(ext_rims) == 1 else 0
            for nf in strip:
                if int(nf[region_layer]) <= 0:
                    if donor is not None:
                        nf[sheet_layer] = donor[sheet_layer]
                        nf[region_layer] = donor[region_layer]
                        nf.material_index = donor.material_index
                    elif layout is not None and fallback_region_id > 0:
                        nf[sheet_layer] = fallback_sid
                        nf[region_layer] = int(fallback_region_id)
                nf[bevel_layer] = 2
                nf[zone_layer] = next_zone
                if shared_rim == 0:
                    nf[rim_layer] = 0
                fillet_faces.append(nf)
            next_zone += 1

    if fillet_faces:
        for island in split_face_islands(fillet_faces):
            _orient_3d_bevel_island(island, set(island), mw, layers, layout, sheets)

    degen_faces, overlap_verts = _detect_bevel_degeneracy(new_faces, mw)
    warnings = []
    if degen_faces or overlap_verts:
        warnings.append("倒角存在重叠点或极窄退化面，建议调小宽度或开启“钳制重叠”")

    # Expand corner arc strips across their full connected straight bars & walls (same region + same rim + smooth dihedral)
    sync_scope = set(new_faces) | {f for f in touched_neighbors if f.is_valid and int(f[region_layer]) > 0}
    if corner_arc_seeds:
        seen_c = set(corner_arc_seeds)
        stack_c = list(corner_arc_seeds)
        while stack_c:
            cur = stack_c.pop()
            sync_scope.add(cur)
            cur_key = (cur[sheet_layer], cur[region_layer], cur[rim_layer])
            cur_n = metric_face_normal(cur, mw)
            for e in cur.edges:
                if not e.is_contiguous:
                    continue
                for nb in e.link_faces:
                    if (
                        nb != cur
                        and nb.is_valid
                        and nb not in seen_c
                        and len(nb.verts) == 4
                        and nb[bevel_layer] != 2
                        and (nb[sheet_layer], nb[region_layer], nb[rim_layer]) == cur_key
                        and metric_face_normal(nb, mw).dot(cur_n) > 0.35
                    ):
                        seen_c.add(nb)
                        stack_c.append(nb)

    assigned_targets = [f for f in sync_scope if f.is_valid and int(f[region_layer]) > 0]
    mapped = 0
    if layout is not None and assigned_targets:
        try:
            rep = stage_sync(
                obj,
                bm,
                layout,
                assigned_targets,
                remainder_mode="STRICT_CROP",
                repeat_mode=repeat_mode,
                anchor_mode=anchor_mode,
                uv_layer_name=uv_layer_name,
                strip_scale_mode=strip_scale_mode,
                keep_uv_in_01=False,
                sheet_layouts=sheets,
                dissolve=False,
                allow_cuts=False,
                resize_mode="NONE",
            )
            mapped = int(rep.get("mapped_faces", 0))
            for w in rep.get("warnings", ()):
                if w not in warnings:
                    warnings.append(w)
        except (ValueError, RuntimeError) as exc:
            warnings.append(str(exc))

    return {
        "ok": True,
        "count": len(new_faces),
        "mapped_faces": mapped,
        "warnings": warnings,
        "degen_faces": degen_faces,
        "overlap_verts": overlap_verts,
    }


def postprocess_native_bevel(
    obj,
    layout,
    pre_state=None,
    *,
    fallback_region_id=0,
    image=None,
    uv_layer_name="",
    repeat_mode="REPEAT",
    anchor_mode="START",
    strip_scale_mode="KEEP_ASPECT",
    keep_uv_in_01=True,
):
    """Post-process bevel faces already created on the live EditMesh."""
    if obj is None or obj.type != "MESH" or obj.mode != "EDIT":
        return {"ok": False, "count": 0}
    bm = bmesh.from_edit_mesh(obj.data)
    new_faces = _identify_new_bevel_faces(bm, pre_state)
    if not new_faces:
        return {"ok": False, "count": 0}
    res = _classify_and_sync_bevel_faces(
        obj,
        bm,
        new_faces,
        layout,
        fallback_region_id=fallback_region_id,
        image=image,
        uv_layer_name=uv_layer_name,
        repeat_mode=repeat_mode,
        anchor_mode=anchor_mode,
        strip_scale_mode=strip_scale_mode,
        keep_uv_in_01=keep_uv_in_01,
    )
    bmesh.update_edit_mesh(obj.data, loop_triangles=False, destructive=False)
    return res


def execute_bevel_with_params(
    obj,
    targets,
    params,
    layout,
    *,
    fallback_region_id=0,
    image=None,
    uv_layer_name="",
    repeat_mode="REPEAT",
    anchor_mode="START",
    strip_scale_mode="KEEP_ASPECT",
    keep_uv_in_01=True,
):
    """
    Commit the previewed bevel onto the live EditMesh in one atomic step:
    1. Convert any targeted 2D/3D square corners into 45-degree miter rings
    2. Run `bmesh.ops.bevel` with the exact preview parameters
    3. Sub-strip classify & map straightened seamless UVs across all bevel & connected strips
    4. Select the resulting bevel faces cleanly.
    """
    if obj is None or obj.type != "MESH" or obj.mode != "EDIT":
        return {"ok": False, "error": "请在编辑模式下执行倒角"}
    if not targets:
        return {"ok": False, "error": "没有待执行的倒角目标"}
    if float(params.get("offset", 0.05)) <= 1e-7:
        return {"ok": False, "error": "倒角宽度过小，请调大宽度后再执行"}

    bm = bmesh.from_edit_mesh(obj.data)
    bm.verts.ensure_lookup_table()
    bm.edges.ensure_lookup_table()
    bm.faces.ensure_lookup_table()
    layers = ensure_bmesh_layers(bm)
    mw = metric_matrix(obj)

    v_map = {i: bm.verts[i] for i in range(len(bm.verts))}
    e_map = {i: bm.edges[i] for i in range(len(bm.edges))}
    f_map = {i: bm.faces[i] for i in range(len(bm.faces))}

    geom, converted, err = _prepare_bevel_geom_in_bm(bm, targets, v_map, e_map, f_map, mw, layers)
    if err or not geom:
        return {"ok": False, "error": err or "没有可倒角的边或转角"}

    try:
        res_bev = _run_bmesh_bevel(bm, geom, params, is_vertex_mode=(targets.get("affect") == "VERTICES"))
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}

    new_faces = [f for f in res_bev.get("faces", ()) if f.is_valid]
    if not new_faces:
        return {"ok": False, "error": "倒角宽度过小或无法生成倒角面"}

    res = _classify_and_sync_bevel_faces(
        obj,
        bm,
        new_faces,
        layout,
        fallback_region_id=fallback_region_id,
        image=image,
        uv_layer_name=uv_layer_name,
        repeat_mode=repeat_mode,
        anchor_mode=anchor_mode,
        strip_scale_mode=strip_scale_mode,
        keep_uv_in_01=keep_uv_in_01,
    )

    # Select resulting bevel faces cleanly so user can immediately replace regions if desired
    bm.select_history.clear()
    bm.faces.active = None
    for domain in (bm.faces, bm.edges, bm.verts):
        for elem in domain:
            if elem.select:
                elem.select_set(False)
    bm.select_mode = {"FACE"}
    valid_new = [f for f in new_faces if f.is_valid and not f.hide]
    for f in valid_new:
        f.select = True
    if valid_new:
        bm.faces.active = valid_new[0]
        bm.select_history.add(valid_new[0])
    bm.select_flush_mode()
    bm.normal_update()
    bmesh.update_edit_mesh(obj.data, loop_triangles=True, destructive=True)

    res["converted_corners"] = converted
    return res


def collect_bevel_face_indices(obj, scope_mode="BEVEL", fallback_region_id=0, fallback_sheet_id=0):
    """
    Collect Edit-Mode face indices for the Bevel action panel's quick selectors:
    - 'BEVEL': all `tss_bevel > 0` faces in the selected connected component (or whole mesh).
    - 'SAME_REGION': all visible faces sharing the active/selected face's `(sheet_id, region_id)`.
    """
    if obj is None or obj.type != "MESH" or obj.mode != "EDIT":
        return [], "请在编辑模式下操作"
    bm = bmesh.from_edit_mesh(obj.data)
    layers = get_bmesh_layers(bm)
    if scope_mode == "BEVEL":
        bevel_layer = layers.get(ATTR_FACE_BEVEL)
        if bevel_layer is None:
            return [], "当前模型尚未生成可识别的倒角面"
        scope = {f for f in bm.faces if f.select}
        stack = list(scope)
        while stack:
            for e in stack.pop().edges:
                for other in e.link_faces:
                    if other not in scope:
                        scope.add(other)
                        stack.append(other)
        indices = [
            i for i, f in enumerate(bm.faces)
            if not f.hide and (not scope or f in scope) and f[bevel_layer] in (1, 2, 3)
        ]
        if not indices:
            return [], "未找到倒角面，请先执行倒角"
        return indices, ""

    # scope_mode == "SAME_REGION"
    region_layer = layers.get(ATTR_FACE_REGION_ID)
    sheet_layer = layers.get(ATTR_FACE_SHEET_ID)
    if region_layer is None:
        return [], "当前模型尚未分配过 Trim 分区"
    target = bm.faces.active if (bm.faces.active is not None and bm.faces.active.select) else None
    if target is None or int(target[region_layer]) <= 0:
        target = next((f for f in bm.faces if f.select and int(f[region_layer]) > 0), None)
    if target is not None:
        rid = int(target[region_layer])
        sid = int(target[sheet_layer]) if sheet_layer is not None else 0
    elif int(fallback_region_id) > 0:
        rid = int(fallback_region_id)
        sid = int(fallback_sheet_id)
    else:
        return [], "请先选中一个已分配区块的面"

    indices = [
        i for i, f in enumerate(bm.faces)
        if not f.hide
        and int(f[region_layer]) == rid
        and (sid <= 0 or sheet_layer is None or int(f[sheet_layer]) in (0, sid))
    ]
    if not indices:
        return [], f"未找到区块 #{rid} 的面"
    return indices, ""
