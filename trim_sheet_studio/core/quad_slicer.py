# -*- coding: utf-8 -*-
"""
Low-level 0-Ngon Quad Slicing Primitives.

Strictly lower-level than `placement.py` and `assembly.py` (zero circular imports):
- Connected autocut expansion & O(F) attribute-preserving dissolve
- Legacy single-panel fit-zone recovery & physical panel sizing
- Quad-ring splitting with topology/lock/non-quad safety checks
- Staged UV folding & sync execution on a BMesh draft
"""

import math
import bmesh
from mathutils import Vector

from ..schema.mesh_attrs import (
    ATTR_FACE_BEVEL,
    BEVEL_KIND_RING,
    BEVEL_KIND_DISC,
    ATTR_FACE_PHASE_MODE,
    ATTR_FACE_PHASE_U,
    ATTR_FACE_PHASE_V,
    ATTR_FACE_RIM,
    ATTR_FACE_SHEET_ID,
    ATTR_FACE_REGION_ID,
    ATTR_FACE_ORIENT,
    ATTR_FACE_FIT_MODE,
    ATTR_FACE_ZONE,
    ATTR_FACE_WEIGHT,
    ATTR_FACE_UV,
    ATTR_EDGE_AUTOCUT,
    ATTR_EDGE_LOCK,
    ATTR_EDGE_STRUCTURE,
    ALL_FACE_INT_ATTRS,
    ALL_FACE_FLOAT_ATTRS,
    ensure_bmesh_layers,
    copy_face_tss_attrs,
    decode_orient,
    encode_orient,
)
from ..schema.layout_schema import index_regions_by_id
from ..schema.rules import normalize_resize_mode, uv_limit_for_mode
from ..utils.uv_compat import ensure_bmesh_uv_layer, channel_id, uv_channels, bound_uv
from .layout_service import build_sheet_layout_map, resolve_layout_for_face
from .period_math import (
    compute_anchored_grid_coords,
    compute_target_panel_size,
    cycle,
    get_face_cut_period,
    panel_axis_specs,
    resolve_grid_axis_target,
    resolve_miter_cut_positions,
    uncut_phase,
    wrap_phase_cycles,
)
from .ring_topology import (
    trace_quad_ring,
    square_turn_strips,
    sampling_spans,
    get_quad_frame,
    is_adjacent_same_region_planar_bevel,
    phase,
    breakpoints,
)
from .uv_mapper import (
    compute_polygon_planar_axes,
    map_quad_face_uv,
    map_miter_tri_face_uv,
    map_non_quad_face_uv,
    map_spatial_polygon_face_uv,
)
from .solid_rim import adopt_legacy_rims
from .transaction import metric_matrix, has_active_links


def _quad_frame(face, mw, orient_mask, layers):
    return get_quad_frame(
        face,
        mw,
        orient_mask,
        rim_layer=layers[ATTR_FACE_RIM],
        bevel_layer=layers[ATTR_FACE_BEVEL],
        sheet_layer=layers[ATTR_FACE_SHEET_ID],
        region_layer=layers[ATTR_FACE_REGION_ID],
        autocut_layer=layers[ATTR_EDGE_AUTOCUT],
    )


def _is_bevel_non_quad(face, bevel_layer):
    """Return True for bevel-created corner caps or non-quads directly adjacent to bevel faces."""
    if len(face.verts) == 4 or bevel_layer is None:
        return False
    if face[bevel_layer]:
        return True
    return any(
        other != face and other[bevel_layer]
        for e in face.edges
        for other in e.link_faces
    )


def _is_spatial_phase_non_quad(face, phase_mode_layer):
    """Return True for broken/jagged non-quad polygons managed by spatial phase continuation."""
    return len(face.verts) != 4 and phase_mode_layer is not None and int(face[phase_mode_layer]) == 2


def _expand_via_autocuts(seed_faces, autocut_layer):
    """
    Expand seed face set across connected `tss_autocut == 1` edge networks so old cuts
    (including vertical cut lines continuing across welded courses) dissolve cleanly
    without leaking into unrelated vertex-adjacent faces (floors/roofs/triangles/N-gons).
    """
    expanded = set(seed_faces)
    queue = list(seed_faces)
    while queue:
        f = queue.pop()
        for e in f.edges:
            if int(e[autocut_layer]) != 1:
                continue
            # Follow faces directly across e AND faces sharing a continuing autocut edge at e's endpoints
            for nf in e.link_faces:
                if nf not in expanded:
                    expanded.add(nf)
                    queue.append(nf)
            for v in e.verts:
                for ne in v.link_edges:
                    if int(ne[autocut_layer]) == 1:
                        for nf in ne.link_faces:
                            if nf not in expanded:
                                expanded.add(nf)
                                queue.append(nf)
    return expanded


def recover_fit_zones(obj, bm, layers, targets, sheets):
    """Recover flat auto-cut islands re-tagged per fragment by legacy assignment.

    Only combine an isolated rectangular grid with a single material/UV source.
    Never remove a hand edge, affect a linked design zone or guess across UV sets.
    """
    auto = layers[ATTR_EDGE_AUTOCUT]
    zone = layers[ATTR_FACE_ZONE]
    sheet_layer = layers[ATTR_FACE_SHEET_ID]
    region_layer = layers[ATTR_FACE_REGION_ID]
    lock_layer = layers[ATTR_EDGE_LOCK]
    struct_layer = layers[ATTR_EDGE_STRUCTURE]
    weight_layer = layers[ATTR_FACE_WEIGHT]
    region_maps = {sid: index_regions_by_id(lay) for sid, lay in sheets.items()}
    bm.normal_update()
    pending = set(targets)
    while pending:
        seed = pending.pop()
        if not any(e[auto] for e in seed.edges):
            continue
        sid, rid = seed[sheet_layer], seed[region_layer]
        reg = region_maps.get(sid, {}).get(rid)
        if not reg or reg["tile_mode"] != "FIT_LOCKED":
            continue
        island = {seed}
        queue = [seed]
        while queue:
            for e in queue.pop().edges:
                if e[auto]:
                    for f in e.link_faces:
                        if f not in island:
                            island.add(f)
                            queue.append(f)
        if len({f[zone] for f in island}) < 2:
            pending.difference_update(island)
            continue
        if not island.issubset(pending | {seed}):
            # A partial assignment or different design may share automatic edges.
            pending.difference_update(island)
            continue
        pending.difference_update(island)
        if any(f[sheet_layer] != sid or f[region_layer] != rid for f in island):
            continue
        edges = {e for f in island for e in f.edges}
        verts = {v for f in island for v in f.verts}
        if has_active_links(obj) or len(bm.loops.layers.uv.keys()) > 1:
            raise ValueError("旧自动切线跨设计区，存在物体关联或多个 UV 层，请手动核对")
        if any(
            e[lock_layer]
            or e[struct_layer]
            or e.seam
            or not e.smooth
            or len(e.link_faces) != (2 if e[auto] else 1)
            for e in edges
        ):
            raise ValueError("旧自动切线遇到保护边或手工边，保留原网格")
        if any(any(f not in island for f in v.link_faces) for v in verts):
            raise ValueError("旧自动切线与其他设计区相接，请手动核对")
        for f in island:
            if (
                len(f.verts) != 4
                or f.normal.dot(seed.normal) < 0.999999
                or f.material_index != seed.material_index
                or f[weight_layer]
                or any(
                    f[layers[k]] != seed[layers[k]]
                    for k in (ATTR_FACE_ORIENT, ATTR_FACE_UV, ATTR_FACE_FIT_MODE)
                )
            ):
                raise ValueError("旧分区方向、形状、材质或手工设置不同，保留原网格")
        corners = 0
        for v in verts:
            boundary = [e for e in v.link_edges if e in edges and not e[auto]]
            if not boundary:
                continue
            if len(boundary) != 2:
                raise ValueError("旧分区边界不完整，保留原网格")
            a, b = [(e.other_vert(v).co - v.co).normalized() for e in boundary]
            if a.dot(b) > -0.999999:
                corners += 1
        if corners != 4:
            raise ValueError("旧分区外轮廓不是四边形，保留原网格")
        positive_zones = [f[zone] for f in island if f[zone] > 0]
        shared = min(positive_zones) if positive_zones else 0
        for f in island:
            f[zone] = shared


def _find_dissolvable_autocut_edges(bm, layers, target_faces=None):
    """Find internal `tss_autocut == 1` edges eligible for dissolution within `target_faces` scope."""
    autocut_layer = layers[ATTR_EDGE_AUTOCUT]
    sheet_layer = layers[ATTR_FACE_SHEET_ID]
    region_layer = layers[ATTR_FACE_REGION_ID]
    lock_layer = layers[ATTR_EDGE_LOCK]
    struct_layer = layers[ATTR_EDGE_STRUCTURE]

    if target_faces is not None:
        scope_faces = _expand_via_autocuts(set(target_faces), autocut_layer)
    else:
        scope_faces = set(bm.faces)

    edges_to_dissolve = []
    for e in bm.edges:
        if int(e[autocut_layer]) != 1:
            continue
        if len(e.link_faces) != 2:
            continue
        f0, f1 = e.link_faces[0], e.link_faces[1]
        if f0 not in scope_faces and f1 not in scope_faces:
            continue
        # Only dissolve between faces sharing the same sheet ID AND region ID
        if int(f0[region_layer]) != int(f1[region_layer]) or int(f0[sheet_layer]) != int(
            f1[sheet_layer]
        ):
            continue
        if (
            e[lock_layer]
            or e[struct_layer]
            or e.seam
            or not e.smooth
            or f0.material_index != f1.material_index
            or any(
                f0[layers[key]] != f1[layers[key]]
                for key in (
                    ATTR_FACE_RIM,
                    ATTR_FACE_BEVEL,
                    ATTR_FACE_PHASE_MODE,
                    ATTR_FACE_ZONE,
                    ATTR_FACE_ORIENT,
                    ATTR_FACE_UV,
                    ATTR_FACE_WEIGHT,
                )
            )
        ):
            continue
        pmode = int(f0[layers[ATTR_FACE_PHASE_MODE]])
        if pmode == 1 and (
            abs(float(f0[layers[ATTR_FACE_PHASE_U]]) - float(f1[layers[ATTR_FACE_PHASE_U]])) > 1e-5
            or abs(float(f0[layers[ATTR_FACE_PHASE_V]]) - float(f1[layers[ATTR_FACE_PHASE_V]])) > 1e-5
        ):
            continue
        if pmode == 2 and f0.normal.dot(f1.normal) < 0.9999:
            continue
        # Quick Turn crops the end fragments, while the middle may still
        # record FIT_NEAREST. A prior sampling result is not a design break.
        if f0[layers[ATTR_FACE_FIT_MODE]] != f1[layers[ATTR_FACE_FIT_MODE]]:
            if (len(f0.verts) != 4 or len(f1.verts) != 4
                    or f0.normal.dot(f1.normal) < 0.99999
                    or not f0[layers[ATTR_FACE_ZONE]]):
                continue
        edges_to_dissolve.append(e)
    # Never dissolve only the cap of an extruded cut or bevel boundary.
    # Legacy shells have unmarked walls, and a lock, seam or changed binding may
    # interrupt a newer ring. The resulting T-junction would leave an n-gon.
    rim = layers[ATTR_FACE_RIM]
    bevel = layers[ATTR_FACE_BEVEL]
    allowed = set(edges_to_dissolve)
    pending = [
        v for e in allowed for v in e.verts
        if not v.is_boundary and any(f[rim] or f[bevel] for f in v.link_faces)
    ]
    while pending:
        v = pending.pop()
        adjacent = [e for e in v.link_edges if e[autocut_layer]]
        if len(adjacent) == 2 and all(e in allowed for e in adjacent):
            continue
        for e in adjacent:
            if e in allowed:
                allowed.remove(e)
                other = e.other_vert(v)
                if not other.is_boundary:
                    pending.append(other)
    return [e for e in edges_to_dissolve if e in allowed], scope_faces


def dissolve_autocut_edges_in_bm(bm, layers, target_faces=None, mw=None):
    """
    Dissolve internal edges tagged `tss_autocut == 1`, preserving all TSS face attributes
    (region_id, orient, fit_mode, phase) across newly merged faces in O(F) time.
    Returns (dissolved_count, surviving_target_faces_set).
    """
    edges_to_dissolve, scope_faces = _find_dissolvable_autocut_edges(bm, layers, target_faces)
    dissolve_edge_set = set(edges_to_dissolve)

    if not edges_to_dissolve:
        return 0, scope_faces

    # Group faces merged via `dissolve_edge_set` and build a vert -> comp_idx inverted map for O(F) restore
    affected_faces = set()
    for e in edges_to_dissolve:
        affected_faces.add(e.link_faces[0])
        affected_faces.add(e.link_faces[1])

    untouched_scope = scope_faces - affected_faces
    comp_records = []
    vert_to_comps = {}
    visited = set()
    pmode_layer = layers[ATTR_FACE_PHASE_MODE]
    pu_layer = layers[ATTR_FACE_PHASE_U]
    pv_layer = layers[ATTR_FACE_PHASE_V]
    orient_layer = layers[ATTR_FACE_ORIENT]
    for seed in affected_faces:
        if seed in visited:
            continue
        comp = []
        queue = [seed]
        visited.add(seed)
        while queue:
            cur = queue.pop()
            comp.append(cur)
            for e in cur.edges:
                if e in dissolve_edge_set:
                    for nf in e.link_faces:
                        if nf in affected_faces and nf not in visited:
                            visited.add(nf)
                            queue.append(nf)
        rec_idx = len(comp_records)
        in_scope = any(cf in scope_faces for cf in comp)
        was_selected = any(cf.select for cf in comp)
        attrs = {key: comp[0][layers[key]] for key in (*ALL_FACE_INT_ATTRS, *ALL_FACE_FLOAT_ATTRS)}
        if int(attrs.get(ATTR_FACE_PHASE_MODE, 0)) == 2 and len(comp) > 1:
            pu_vals = {round(float(cf[pu_layer]), 5) for cf in comp}
            pv_vals = {round(float(cf[pv_layer]), 5) for cf in comp}
            if len(pu_vals) > 1 or len(pv_vals) > 1:
                from mathutils import Matrix

                eff_mw = mw if mw is not None else Matrix.Identity(4)
                axes = compute_polygon_planar_axes(comp[0], eff_mw, int(comp[0][orient_layer]))
                if axes is not None:
                    au, av, _n = axes
                    if len(pu_vals) > 1:
                        lead_u = min(comp, key=lambda cf: min((eff_mw @ v.co).dot(au) for v in cf.verts))
                        attrs[ATTR_FACE_PHASE_U] = float(lead_u[pu_layer])
                    if len(pv_vals) > 1:
                        lead_v = min(comp, key=lambda cf: min((eff_mw @ v.co).dot(av) for v in cf.verts))
                        attrs[ATTR_FACE_PHASE_V] = float(lead_v[pv_layer])
        comp_records.append((attrs, in_scope, was_selected))
        for cf in comp:
            for v in cf.verts:
                vert_to_comps.setdefault(v, set()).add(rec_idx)

    pre_existing_untouched = set(bm.faces) - affected_faces
    count = len(edges_to_dissolve)
    bmesh.ops.dissolve_edges(bm, edges=edges_to_dissolve, use_verts=True, use_face_split=False)

    # Restore TSS attributes and selection on newly merged faces using surviving corner vertices in O(F)
    surviving = {f for f in untouched_scope if f.is_valid}
    for f in bm.faces:
        if not f.is_valid or f in pre_existing_untouched:
            continue
        votes = {}
        for v in f.verts:
            for rec_idx in vert_to_comps.get(v, ()):
                votes[rec_idx] = votes.get(rec_idx, 0) + 1
        if not votes:
            continue
        best_idx, best_score = max(votes.items(), key=lambda kv: kv[1])
        if best_score >= 3:
            attrs, in_scope, was_selected = comp_records[best_idx]
            for key, value in attrs.items():
                f[layers[key]] = value
            if was_selected:
                f.select = True
            if in_scope:
                surviving.add(f)

    return count, surviving


def split_ring(ring, cuts_t, layers, structural=False, edge_cuts_t=None, return_ranges=False):
    faces, edges = ring["faces"], ring["edges"]
    is_closed = ring["is_closed"]
    autocut_layer = layers[ATTR_EDGE_AUTOCUT]
    struct_layer = layers[ATTR_EDGE_STRUCTURE]
    lock_layer = layers[ATTR_EDGE_LOCK]
    if ring.get("invalid_topology"):
        raise ValueError(ring["invalid_topology"])
    if ring["hit_non_quad"] or any(len(e.link_faces) > 2 for e, _, _ in edges):
        raise ValueError("切线遇到非四边面或非流形边，已保留原网格")
    if any(e[lock_layer] for e, _, _ in edges):
        raise ValueError("切线将穿过手动锁边")

    num_cuts = len(cuts_t)
    per_edge = edge_cuts_t if edge_cuts_t is not None else [cuts_t] * len(edges)
    result = {}
    # Step 1: Split each ordered edge at its per-edge cut fractions (0.0/1.0 reuse existing corner verts)
    edge_split_verts = []
    for (edge, v_start, v_end), e_cuts in zip(edges, per_edge):
        cur_edge = edge
        cur_start = v_start
        was_seam = bool(edge.seam)
        prev_t = 0.0
        pts = []
        for t in e_cuts:
            if t <= 1e-7:
                pts.append(v_start)
                continue
            if t >= 1.0 - 1e-7:
                pts.append(v_end)
                continue
            rem = max(1e-6, 1.0 - prev_t)
            local_fac = max(1e-8, min(1.0 - 1e-8, (t - prev_t) / rem))
            new_edge, new_vert = bmesh.utils.edge_split(cur_edge, cur_start, local_fac)
            if was_seam:
                new_edge.seam = True
                cur_edge.seam = True
            pts.append(new_vert)
            if v_end in cur_edge.verts:
                cur_start = new_vert
            else:
                cur_edge = new_edge
                cur_start = new_vert
            prev_t = t
        edge_split_verts.append(pts)

    # Step 2: Split each face cleanly across matching pairs (pts_a[j], pts_b[j])
    num_edges = len(edge_split_verts)
    for i, orig_face in enumerate(faces):
        if not orig_face.is_valid:
            continue

        next_i = (i + 1) % num_edges if is_closed else i + 1
        pts_a = edge_split_verts[i]
        pts_b = edge_split_verts[next_i]

        cur_face = orig_face
        segment_faces = []
        seg_ranges = []
        prev_p = 0.0
        for j in range(num_cuts):
            va = pts_a[j]
            vb = pts_b[j]
            if va == vb or any(vb in e.verts for e in va.link_edges):
                continue
            nf, nl = bmesh.utils.face_split(cur_face, va, vb)
            ne = nl.edge
            ne[autocut_layer] = int(not structural)
            ne[struct_layer] = int(structural)
            ne[lock_layer] = 0
            copy_face_tss_attrs(orig_face, nf, layers)
            nf.smooth = orig_face.smooth
            nf.select = orig_face.select

            later_markers = []
            for k in range(j + 1, num_cuts):
                for mv in (pts_a[k], pts_b[k]):
                    if mv not in (va, vb):
                        later_markers.append(mv)
                if later_markers:
                    break
            if not later_markers:
                later_markers = [mv for mv in (edges[i][2], edges[next_i][2]) if mv not in (va, vb)]
            if any(m in cur_face.verts for m in later_markers):
                segment_faces.append(nf)
            else:
                segment_faces.append(cur_face)
                cur_face = nf
            seg_ranges.append((prev_p, cuts_t[j]))
            prev_p = cuts_t[j]

        segment_faces.append(cur_face)
        seg_ranges.append((prev_p, 1.0))
        result[orig_face] = list(zip(segment_faces, seg_ranges)) if return_ranges else segment_faces
    return result


def resolve_target_faces(bm, region_layer, face_indices=None, selected_only=False):
    """
    Resolve target assigned faces cleanly in Object or Edit Mode:
    1) Explicit `face_indices` if passed
    2) Selected faces (`f.select`)
    3) In Vertex/Edge select mode where no full face is selected, collect assigned faces touching selected verts/edges
    4) Fallback to all assigned faces on the object unless `selected_only`
    """
    if face_indices is not None:
        idx_set = set(face_indices)
        return [f for f_idx, f in enumerate(bm.faces) if f_idx in idx_set and int(f[region_layer]) > 0]

    sel_faces = [f for f in bm.faces if f.select and int(f[region_layer]) > 0]
    if sel_faces:
        return sel_faces

    touched = set()
    for e in bm.edges:
        if e.select:
            for f in e.link_faces:
                if int(f[region_layer]) > 0:
                    touched.add(f)
    if not touched:
        for v in bm.verts:
            if v.select:
                for f in v.link_faces:
                    if int(f[region_layer]) > 0:
                        touched.add(f)
    if touched:
        return list(touched)

    return [] if selected_only else [f for f in bm.faces if int(f[region_layer]) > 0]


def _aligned(frame, edge, start):
    i = frame["edges"].index(edge)
    axis = i % 2
    return axis, start == frame["corners"][(0, 1, 3, 0)[i]]


def _tile(f, layers, mw, layout, sheets, region_maps, mode, anchor, repeat, keep, scale, offsets, turn_strip=False):
    sid = f[layers[ATTR_FACE_SHEET_ID]]
    rid = f[layers[ATTR_FACE_REGION_ID]]
    lay = resolve_layout_for_face(sid, layout, sheets)
    rmap = region_maps.get(id(lay))
    if rmap is None:
        rmap = index_regions_by_id(lay)
        region_maps[id(lay)] = rmap
    reg = rmap.get(rid) if rid else None
    if rid and not reg:
        raise ValueError(f"图组或区块引用失效 {sid}/{rid}")
    fr = _quad_frame(f, mw, f[layers[ATTR_FACE_ORIENT]], layers)
    if not fr or min(fr["len_u"], fr["len_v"]) < 1e-6:
        raise ValueError("需要有效的四边面")
    rules = reg.get("rules", {}) if reg else {}
    phase_mode = int(f[layers[ATTR_FACE_PHASE_MODE]])
    phase_u = float(f[layers[ATTR_FACE_PHASE_U]])
    phase_v = float(f[layers[ATTR_FACE_PHASE_V]])
    # FIT_NEAREST would squeeze at least one whole period onto a small
    # corner or bevel strip, or distort a gap-bridged spatial phase continuation.
    if reg and reg["tile_mode"] in {"TILE_U", "TILE_V"}:
        rim = f[layers[ATTR_FACE_RIM]]
        bevel = f[layers[ATTR_FACE_BEVEL]]
        adj_bevel = is_adjacent_same_region_planar_bevel(
            f,
            layers[ATTR_FACE_BEVEL],
            layers[ATTR_FACE_SHEET_ID],
            layers[ATTR_FACE_REGION_ID],
            autocut_layer=layers[ATTR_EDGE_AUTOCUT],
        )
        if rim or bevel in (1, 2, 4) or adj_bevel:
            scale = "STRICT_TD"
        if turn_strip or phase_mode == 2 or ((rim or bevel in (1, 2, 4) or adj_bevel) and mode == "FIT_NEAREST"):
            mode = "STRICT_CROP"
    elif reg and reg["tile_mode"] == "TILE_UV" and phase_mode == 2:
        mode = "STRICT_CROP"
    mode = rules.get("crop", mode)
    if phase_mode == 2 and reg and reg.get("tile_mode") in {"TILE_U", "TILE_V", "TILE_UV"}:
        mode = "STRICT_CROP"
    repeat = rules.get("repeat", repeat)
    spans = sampling_spans(
        reg,
        fr,
        mode,
        anchor,
        keep or repeat == "MIRROR",
        scale,
        offsets.get(f[layers[ATTR_FACE_ZONE]]),
        phase_u=phase_u,
        phase_v=phase_v,
        phase_mode=phase_mode,
    )
    return reg, lay, mode, repeat, spans


def _metric_face_normal(fr, mw):
    c = fr["corners"]
    v0 = mw @ c[0].co
    n = ((mw @ c[1].co) - v0).cross((mw @ c[3].co) - v0)
    if n.length < 1e-12:
        return None
    n.normalize()
    return n


def _build_tube_cross_rings(
    scope,
    cells,
    wrap_map,
    layers,
    mw,
    anchor_mode,
    keep_uv_in_01,
    strip_scale_mode,
    offsets,
):
    """
    Detect closed curved circumferential quad rings on tubes/pipes (rolled along the non-tiling
    cross axis of TILE_U / TILE_V, or along the curved axis of FIT_LOCKED) so all N ring facets
    share a seamless 0..1 (or N-wrap) cross-axis UV span and compute axial tiling periods against
    the full strip circumference rather than a single thin facet chord.
    Returns dict `{face: effective_cross_width_m}`.
    """
    orient_layer = layers[ATTR_FACE_ORIENT]
    sheet_layer = layers[ATTR_FACE_SHEET_ID]
    region_layer = layers[ATTR_FACE_REGION_ID]
    uv_key_layer = layers[ATTR_FACE_UV]
    zone_layer = layers[ATTR_FACE_ZONE]
    lock_layer = layers[ATTR_EDGE_LOCK]
    offset_zones = offsets or {}
    cross_len_override = {}

    def _curved_pair(fr_a, fr_b):
        na = _metric_face_normal(fr_a, mw)
        nb = _metric_face_normal(fr_b, mw)
        if na is None or nb is None:
            return False
        d = na.dot(nb)
        # Matches curved cylinder rings (N=5..198 facets); excludes flat walls (~1.0) and 90-deg boxes (~0.0)
        return 0.15 < d < 0.9995

    for cross_idx, cross_axis, valid_modes in (
        (1, "V", ("TILE_U", "FIT_LOCKED")),
        (0, "U", ("TILE_V", "FIT_LOCKED")),
    ):
        visited = set()

        def _edge_spec(fr, side):
            corners = fr["corners"]
            edges = fr["edges"]
            if cross_axis == "U":
                if side == "exit":
                    return edges[1], corners[1], corners[2]
                return edges[3], corners[0], corners[3]
            if side == "exit":
                return edges[2], corners[3], corners[2]
            return edges[0], corners[0], corners[1]

        def _ring_key(f, fr):
            if f not in scope or f not in cells or f[zone_layer] in offset_zones:
                return None
            reg, _lay, mode, repeat, _spans = cells[f]
            if reg is None or reg.get("tile_mode", "TILE_U") not in valid_modes:
                return None
            if fr is None or fr.get("miter") is not None:
                return None
            _rot, fu, fv = decode_orient(f[orient_layer])
            return (
                int(f[sheet_layer]),
                int(f[region_layer]),
                int(f.material_index),
                int(f[uv_key_layer]),
                mode,
                repeat,
                (fu, fv),
            )

        def _step(cur, cur_fr, cur_key, forward, seen, active_chain, allow_seed=None):
            out_side = "exit" if forward else "entry"
            in_side = "entry" if forward else "exit"
            e_shared, v_a, v_b = _edge_spec(cur_fr, out_side)
            if len(e_shared.link_faces) != 2 or e_shared[lock_layer] or e_shared.seam:
                return None
            nf = e_shared.link_faces[0] if e_shared.link_faces[1] == cur else e_shared.link_faces[1]
            if (
                nf in seen
                or (nf in active_chain and nf != allow_seed)
                or nf not in scope
                or nf not in cells
                or nf[zone_layer] in offset_zones
            ):
                return None
            nf_fr = get_quad_frame(nf, mw, nf[orient_layer], rim_layer=layers[ATTR_FACE_RIM])
            if nf_fr is None:
                return None
            ne, na, nb = _edge_spec(nf_fr, in_side)
            if (
                ne == e_shared
                and na == v_a
                and nb == v_b
                and _ring_key(nf, nf_fr) == cur_key
                and _curved_pair(cur_fr, nf_fr)
            ):
                return nf, nf_fr
            return None

        ordered_seeds = sorted((f for f in scope if f.is_valid), key=lambda f: f.index)
        for seed in ordered_seeds:
            if seed in visited or not seed.is_valid:
                continue
            seed_fr = get_quad_frame(seed, mw, seed[orient_layer], rim_layer=layers[ATTR_FACE_RIM])
            seed_key = _ring_key(seed, seed_fr)
            if seed_key is None:
                continue

            chain_set = {seed}
            fwd = []
            closed = False
            cur, cur_fr = seed, seed_fr
            while True:
                nxt = _step(cur, cur_fr, seed_key, True, visited, chain_set, allow_seed=seed)
                if nxt is None:
                    break
                nf, nf_fr = nxt
                if nf == seed:
                    closed = True
                    break
                chain_set.add(nf)
                fwd.append((nf, nf_fr))
                cur, cur_fr = nf, nf_fr

            bwd = []
            if not closed:
                cur, cur_fr = seed, seed_fr
                while True:
                    nxt = _step(cur, cur_fr, seed_key, False, visited, chain_set)
                    if nxt is None:
                        break
                    nf, nf_fr = nxt
                    chain_set.add(nf)
                    bwd.append((nf, nf_fr))
                    cur, cur_fr = nf, nf_fr

            chain = list(reversed(bwd)) + [(seed, seed_fr)] + fwd
            if len(chain) < 4:
                continue

            if not closed:
                # Check if ends meet across a single UV seam edge forming a closed curved tube ring
                ex_e, ex_a, ex_b = _edge_spec(chain[-1][1], "exit")
                en_e, en_a, en_b = _edge_spec(chain[0][1], "entry")
                if not (
                    ex_e == en_e
                    and ex_a == en_a
                    and ex_b == en_b
                    and not ex_e[lock_layer]
                    and _curved_pair(chain[-1][1], chain[0][1])
                ):
                    continue
            else:
                start_idx = min(range(len(chain)), key=lambda i: chain[i][0].index)
                chain = chain[start_idx:] + chain[:start_idx]

            visited.update(f for f, _ in chain)
            lens = [float(fr["len_v" if cross_idx == 1 else "len_u"]) for _, fr in chain]
            total_circ = sum(lens)
            if total_circ < 1e-6:
                continue

            reg0, _lay0, mode0, repeat0, _sp0 = cells[chain[0][0]]
            phys_cross = max(1e-6, float(reg0["physical_size_m"][cross_idx]))
            ratio = total_circ / phys_cross
            nearest_wraps = int(round(ratio))
            n_wraps = nearest_wraps if (nearest_wraps >= 1 and abs(ratio - nearest_wraps) <= 0.12) else 1
            eff_cross_w = total_circ / float(n_wraps)

            tile_idx = 1 - cross_idx
            tile_axis = "U" if tile_idx == 0 else "V"
            tile_mode_val = reg0.get("tile_mode", "TILE_U")
            full_span_tile = bool(reg0.get("full_span_u" if tile_idx == 0 else "full_span_v", False))
            cum = 0.0
            for (f_i, fr_i), seg_len in zip(chain, lens):
                r_i, l_i, m_i, rep_i, _sp_i = cells[f_i]
                eff_fr = dict(fr_i)
                eff_fr["len_v" if cross_idx == 1 else "len_u"] = eff_cross_w
                eff_keep = keep_uv_in_01 or rep_i == "MIRROR"
                new_sp = list(
                    sampling_spans(
                        r_i,
                        eff_fr,
                        m_i,
                        anchor_mode,
                        eff_keep,
                        strip_scale_mode,
                        offset_zones.get(f_i[zone_layer]),
                    )
                )
                new_sp[cross_idx] = (
                    float(n_wraps) * (cum / total_circ),
                    float(n_wraps) * (seg_len / total_circ),
                )
                cells[f_i] = (r_i, l_i, m_i, rep_i, tuple(new_sp))
                cross_len_override[f_i] = eff_cross_w

                if (not eff_keep) and full_span_tile and tile_mode_val != "FIT_LOCKED":
                    eff_period = get_face_cut_period(
                        r_i, tile_axis, True, strip_scale_mode, eff_fr["len_u"], eff_fr["len_v"]
                    )
                    if eff_period:
                        seg_tile_len = float(fr_i["len_u" if tile_idx == 0 else "len_v"])
                        entry = wrap_map.setdefault(f_i, [None, None])
                        entry[tile_idx] = (0.0, seg_tile_len / eff_period)
                cum += seg_len

    return cross_len_override


def _build_bevel_cross_strips(
    scope,
    cells,
    wrap_map,
    layers,
    mw,
    tile_for,
    anchor_mode,
    keep_uv_in_01,
    strip_scale_mode,
    offsets,
    cross_len_override=None,
):
    """
    Map multi-segment 3D edge bevel profiles (`tss_bevel == 2`) seamlessly across 0..1 of the
    Trim band's cross-axis so rounded fillets never squash/repeat the strip on every facet and
    stay 100% seam-free between bevel profile segments.
    """
    orient_layer = layers[ATTR_FACE_ORIENT]
    sheet_layer = layers[ATTR_FACE_SHEET_ID]
    region_layer = layers[ATTR_FACE_REGION_ID]
    uv_key_layer = layers[ATTR_FACE_UV]
    zone_layer = layers[ATTR_FACE_ZONE]
    lock_layer = layers[ATTR_EDGE_LOCK]
    bevel_layer = layers[ATTR_FACE_BEVEL]
    offset_zones = offsets or {}
    if cross_len_override is None:
        cross_len_override = {}

    for cross_idx, cross_axis, valid_modes in (
        (1, "V", ("TILE_U", "FIT_LOCKED")),
        (0, "U", ("TILE_V", "FIT_LOCKED")),
    ):
        visited = set()

        def _edge_spec(fr, side):
            corners = fr["corners"]
            edges = fr["edges"]
            if cross_axis == "U":
                if side == "exit":
                    return edges[1], corners[1], corners[2]
                return edges[3], corners[0], corners[3]
            if side == "exit":
                return edges[2], corners[3], corners[2]
            return edges[0], corners[0], corners[1]

        def _key(f, fr):
            if f not in scope or f not in cells or f[zone_layer] in offset_zones or f[bevel_layer] != 2:
                return None
            if f in cross_len_override:
                return None
            reg, _lay, mode, repeat, _spans = cells[f]
            if reg is None or reg.get("tile_mode", "TILE_U") not in valid_modes:
                return None
            if fr is None or fr.get("miter") is not None:
                return None
            _rot, fu, fv = decode_orient(f[orient_layer])
            return (
                int(f[sheet_layer]),
                int(f[region_layer]),
                int(f.material_index),
                int(f[uv_key_layer]),
                mode,
                repeat,
                (fu, fv),
            )

        def _step(cur, cur_fr, cur_key, forward, seen, active_chain):
            out_side = "exit" if forward else "entry"
            in_side = "entry" if forward else "exit"
            e_shared, v_a, v_b = _edge_spec(cur_fr, out_side)
            if len(e_shared.link_faces) != 2 or e_shared[lock_layer] or e_shared.seam:
                return None
            nf = e_shared.link_faces[0] if e_shared.link_faces[1] == cur else e_shared.link_faces[1]
            if (
                nf in seen
                or nf in active_chain
                or nf not in scope
                or nf not in cells
                or nf[zone_layer] in offset_zones
                or nf[bevel_layer] != 2
                or nf in cross_len_override
            ):
                return None
            nf_fr = _quad_frame(nf, mw, nf[orient_layer], layers)
            if nf_fr is not None:
                ne, na, nb = _edge_spec(nf_fr, in_side)
                if ne == e_shared and na == v_a and nb == v_b and _key(nf, nf_fr) == cur_key:
                    return nf, nf_fr
            # Auto-align bevel segment orientation so profile segments never flip 90 deg mid-fillet
            fu, fv = cur_key[6]
            for rot in (0, 1, 2, 3):
                mask = encode_orient(rot, fu, fv)
                cand_fr = _quad_frame(nf, mw, mask, layers)
                if cand_fr is None:
                    continue
                ne, na, nb = _edge_spec(cand_fr, in_side)
                if ne == e_shared and na == v_a and nb == v_b:
                    prev_mask = nf[orient_layer]
                    nf[orient_layer] = mask
                    if _key(nf, cand_fr) == cur_key:
                        cells[nf] = tile_for(nf)
                        return nf, cand_fr
                    nf[orient_layer] = prev_mask
            return None

        ordered_seeds = sorted((f for f in scope if f.is_valid and f[bevel_layer] == 2), key=lambda f: f.index)
        for seed in ordered_seeds:
            if seed in visited or not seed.is_valid:
                continue
            seed_fr = _quad_frame(seed, mw, seed[orient_layer], layers)
            seed_key = _key(seed, seed_fr)
            if seed_key is None:
                continue

            chain_set = {seed}
            fwd = []
            cur, cur_fr = seed, seed_fr
            while True:
                nxt = _step(cur, cur_fr, seed_key, True, visited, chain_set)
                if nxt is None:
                    break
                nf, nf_fr = nxt
                chain_set.add(nf)
                fwd.append((nf, nf_fr))
                cur, cur_fr = nf, nf_fr

            bwd = []
            cur, cur_fr = seed, seed_fr
            while True:
                nxt = _step(cur, cur_fr, seed_key, False, visited, chain_set)
                if nxt is None:
                    break
                nf, nf_fr = nxt
                chain_set.add(nf)
                bwd.append((nf, nf_fr))
                cur, cur_fr = nf, nf_fr

            chain = list(reversed(bwd)) + [(seed, seed_fr)] + fwd
            if len(chain) < 2:
                continue
            visited.update(f for f, _ in chain)
            lens = [float(fr["len_v" if cross_idx == 1 else "len_u"]) for _, fr in chain]
            total_w = sum(lens)
            if total_w < 1e-6:
                continue

            cum = 0.0
            for (f_i, fr_i), seg_w in zip(chain, lens):
                r_i, l_i, m_i, rep_i, sp_i = cells[f_i]
                new_sp = list(sp_i)
                new_sp[cross_idx] = (cum / total_w, seg_w / total_w)
                cells[f_i] = (r_i, l_i, m_i, rep_i, tuple(new_sp))
                cross_len_override[f_i] = total_w
                cum += seg_w

    return cross_len_override


def _build_continuous_strips(
    scope,
    cells,
    wrap_map,
    layers,
    mw,
    tile_for,
    anchor_mode,
    keep_uv_in_01,
    strip_scale_mode,
    offsets,
    uv_for_face,
    cross_len_override=None,
):
    """
    Follow Strip (Core 2): trace connected same-region quad strips along U or V (including 90-degree
    wall corners, curved corners, arches, bevel ribbons, and closed 360-degree cylinders) so texture
    phase carries continuously across welded strip segments and turned horizontal/arch faces auto-align seamlessly.
    """
    orient_layer = layers[ATTR_FACE_ORIENT]
    sheet_layer = layers[ATTR_FACE_SHEET_ID]
    region_layer = layers[ATTR_FACE_REGION_ID]
    uv_key_layer = layers[ATTR_FACE_UV]
    zone_layer = layers[ATTR_FACE_ZONE]
    lock_layer = layers[ATTR_EDGE_LOCK]
    bevel_layer = layers[ATTR_FACE_BEVEL]
    phase_mode_layer = layers[ATTR_FACE_PHASE_MODE]
    phase_u_layer = layers[ATTR_FACE_PHASE_U]
    phase_v_layer = layers[ATTR_FACE_PHASE_V]
    offset_zones = offsets or {}
    cross_override = cross_len_override or {}
    rim_layer = layers[ATTR_FACE_RIM]

    for axis_idx, axis in ((0, "U"), (1, "V")):
        valid_modes = ("TILE_U", "TILE_UV") if axis == "U" else ("TILE_V", "TILE_UV")
        phase_layer = phase_u_layer if axis == "U" else phase_v_layer
        visited = set()

        def _edge_spec(fr, side):
            # side: 'exit' (+1) or 'entry' (-1)
            corners = fr["corners"]
            edges = fr["edges"]
            if axis == "U":
                if side == "exit":
                    return edges[1], corners[1], corners[2]  # e_right: BR -> TR
                return edges[3], corners[0], corners[3]  # e_left: BL -> TL
            if side == "exit":
                return edges[2], corners[3], corners[2]  # e_top: TL -> TR
            return edges[0], corners[0], corners[1]  # e_bottom: BL -> BR

        def _outside_phase(item, side):
            # A partial update must meet the UV already on the untouched end.
            f, frame = item
            edge, a, b = _edge_spec(frame, side)
            if not edge.is_contiguous or edge[lock_layer] or edge.seam:
                return None
            other = next(n for n in edge.link_faces if n != f)
            if other in scope or len(other.verts) != 4 or other.material_index != f.material_index:
                return None
            if any(f[key] != other[key] for key in (sheet_layer, region_layer, uv_key_layer, rim_layer)):
                return None
            if (f[bevel_layer] == 2) != (other[bevel_layer] == 2):
                return None
            if decode_orient(f[orient_layer])[1:] != decode_orient(other[orient_layer])[1:]:
                return None
            adjacent = _quad_frame(other, mw, other[orient_layer], layers)
            if _edge_spec(adjacent, "entry" if side == "exit" else "exit") != (edge, a, b):
                return None
            layer = uv_for_face(other)
            if layer is None:
                return None
            x, y = (loop[layer].uv[axis_idx] for loop in other.loops if loop.vert in (a, b))
            return x if math.isfinite(x) and abs(x - y) < 1e-5 else None

        def _effective_period(reg, mode, fr, face=None):
            rules = reg.get("rules", {}) if reg else {}
            phys_w = max(1e-6, float(reg["physical_size_m"][0]))
            phys_h = max(1e-6, float(reg["physical_size_m"][1]))
            miter_f = fr.get("miter")
            if miter_f and miter_f.get("axis") == "U":
                raw_u, raw_v = float(miter_f["span_u"]), float(miter_f["perp_v"])
            elif miter_f and miter_f.get("axis") == "V":
                raw_u, raw_v = float(miter_f["perp_u"]), float(miter_f["span_v"])
            else:
                raw_u, raw_v = float(fr["len_u"]), float(fr["len_v"])
            eff_len_u = cross_override.get(face, raw_u) if (face is not None and axis == "V") else raw_u
            eff_len_v = cross_override.get(face, raw_v) if (face is not None and axis == "U") else raw_v
            crop_height = (
                bool(rules.get("fixed_height"))
                and mode == "STRICT_CROP"
                and eff_len_v < phys_h - 1e-5
            )
            spatial_crop = False
            if face is not None and int(face[phase_mode_layer]) == 2:
                tm = reg.get("tile_mode", "TILE_U")
                if tm == "TILE_U" and (eff_len_v < phys_h - 1e-5 or abs(float(face[phase_v_layer])) > 1e-6) and eff_len_v <= phys_h + 1e-4:
                    spatial_crop = True
                elif tm == "TILE_V" and (eff_len_u < phys_w - 1e-5 or abs(float(face[phase_u_layer])) > 1e-6) and eff_len_u <= phys_w + 1e-4:
                    spatial_crop = True
            strict_strip = face is not None and (
                face[rim_layer]
                or face[bevel_layer] in (1, 2, 4)
                or is_adjacent_same_region_planar_bevel(
                    face, bevel_layer, sheet_layer, region_layer, autocut_layer=layers[ATTR_EDGE_AUTOCUT]
                )
            )
            eff_scale = "STRICT_TD" if crop_height or spatial_crop or strict_strip else strip_scale_mode
            return get_face_cut_period(reg, axis, True, eff_scale, eff_len_u, eff_len_v)

        def _edge_is_perp_miter(fr, side_name):
            """Return True when `side_name` ('entry' or 'exit') is a constant-coordinate perpendicular edge."""
            if fr is None:
                return False
            miter = fr.get("miter")
            if miter is None:
                return True
            if miter.get("axis") != axis:
                return False
            if axis == "U":
                fracs = miter["u_fracs"]
                i0, i1 = (0, 3) if side_name == "entry" else (1, 2)
            else:
                fracs = miter["v_fracs"]
                i0, i1 = (0, 1) if side_name == "entry" else (3, 2)
            return abs(fracs[i0] - fracs[i1]) < 1e-4

        def _frame_axis_span(fr):
            miter = fr.get("miter")
            if miter and miter.get("axis") == axis:
                return float(miter["span_u" if axis == "U" else "span_v"])
            return float(fr["len_u" if axis == "U" else "len_v"])

        def _strip_key(f, fr):
            if f not in scope or f not in cells or f[zone_layer] in offset_zones:
                return None
            reg, _lay, mode, repeat, _spans = cells[f]
            if reg is None or reg.get("tile_mode", "TILE_U") not in valid_modes:
                return None
            if fr is None:
                return None
            miter = fr.get("miter")
            if miter is not None and miter.get("axis") != axis:
                return None
            period = _effective_period(reg, mode, fr, face=f)
            if not period:
                return None
            _rot, fu, fv = decode_orient(f[orient_layer])
            pmode = int(f[phase_mode_layer])
            p_tag = round(float(f[phase_layer]), 4) if pmode == 1 else 0.0
            return (
                int(f[sheet_layer]),
                int(f[region_layer]),
                int(f.material_index),
                int(f[uv_key_layer]),
                mode,
                repeat,
                (fu, fv),
                round(float(period), 4),
                1 if f[bevel_layer] == 2 else 0,
                pmode,
                p_tag,
            )

        def _keys_compatible(cur, nf, cur_key, nf_key):
            if cur_key is None or nf_key is None:
                return False
            if cur_key == nf_key:
                return True
            # Corner bevel arcs (tss_bevel == 1, both planar fans and curved side walls) join
            # seamlessly with straight bars/walls across smooth dihedral angles (dot > 0.35)
            # even if a scaled bar uses KEEP_ASPECT while the bevel defaults to STRICT_TD.
            if (cur[bevel_layer] == 1 or nf[bevel_layer] == 1) and cur.normal.dot(nf.normal) > 0.35:
                return (
                    cur_key[:4] == nf_key[:4]
                    and cur_key[5:7] == nf_key[5:7]
                    and cur_key[8:] == nf_key[8:]
                )
            return False

        def _spatial_phases_continuous(cur, cur_fr, nf, nf_fr, forward):
            if int(cur[phase_mode_layer]) != 2:
                return True
            reg_c, _lay_c, mode_c, _rep_c, _sp_c = cells[cur]
            per = _effective_period(reg_c, mode_c, cur_fr, face=cur)
            if not per:
                return False
            if forward:
                expected = wrap_phase_cycles(float(cur[phase_layer]) + _frame_axis_span(cur_fr) / per, 2.0)
                actual = wrap_phase_cycles(float(nf[phase_layer]), 2.0)
            else:
                expected = wrap_phase_cycles(float(nf[phase_layer]) + _frame_axis_span(nf_fr) / per, 2.0)
                actual = wrap_phase_cycles(float(cur[phase_layer]), 2.0)
            diff = abs((expected - actual + 1.0) % 2.0 - 1.0)
            return diff < 2e-3

        def _step(cur, cur_fr, cur_key, forward, seen, active_chain, allow_seed=None):
            out_side = "exit" if forward else "entry"
            in_side = "entry" if forward else "exit"
            if not _edge_is_perp_miter(cur_fr, out_side):
                return None
            e_shared, v_a, v_b = _edge_spec(cur_fr, out_side)
            if len(e_shared.link_faces) != 2 or e_shared[lock_layer] or e_shared.seam:
                return None
            nf = e_shared.link_faces[0] if e_shared.link_faces[1] == cur else e_shared.link_faces[1]
            if (
                nf in seen
                or (nf in active_chain and nf != allow_seed)
                or nf not in scope
                or nf not in cells
                or nf[zone_layer] in offset_zones
            ):
                return None
            if cur[rim_layer] != nf[rim_layer]:
                return None
            if (cur[bevel_layer] == 2) != (nf[bevel_layer] == 2):
                return None
            nf_fr = _quad_frame(nf, mw, nf[orient_layer], layers)
            if nf_fr is not None:
                ne, na, nb = _edge_spec(nf_fr, in_side)
                if (
                    ne == e_shared
                    and na == v_a
                    and nb == v_b
                    and _edge_is_perp_miter(nf_fr, in_side)
                    and _keys_compatible(cur, nf, cur_key, _strip_key(nf, nf_fr))
                    and _spatial_phases_continuous(cur, cur_fr, nf, nf_fr, forward)
                ):
                    return nf, nf_fr
            # Auto-align unrotated horizontal/arch turns, curved bevel/path faces (including rim walls),
            # and straight bars exiting a corner bevel arc so the full strip straightens with 0 seams.
            is_bevel_or_path = nf[bevel_layer] in (1, 2, 4)
            exiting_corner_arc = (
                cur[bevel_layer] == 1
                and nf[bevel_layer] == 0
                and cur.normal.dot(nf.normal) > 0.35
            )
            allow_auto_rot = (
                nf != allow_seed
                and int(nf[phase_mode_layer]) != 2
                and (
                    is_bevel_or_path
                    or exiting_corner_arc
                    or (not nf[rim_layer] and int(nf[orient_layer]) == 0 and cur_key[6] == (0, 0))
                )
            )
            if allow_auto_rot:
                fu, fv = cur_key[6]
                for rot in ((0, 1, 2, 3) if (is_bevel_or_path or exiting_corner_arc) else (1, 2, 3)):
                    mask = encode_orient(rot, fu, fv)
                    cand_fr = _quad_frame(nf, mw, mask, layers)
                    if cand_fr is None:
                        continue
                    ne, na, nb = _edge_spec(cand_fr, in_side)
                    if (
                        ne == e_shared
                        and na == v_a
                        and nb == v_b
                        and _edge_is_perp_miter(cand_fr, in_side)
                    ):
                        prev_mask = nf[orient_layer]
                        nf[orient_layer] = mask
                        if _keys_compatible(cur, nf, cur_key, _strip_key(nf, cand_fr)):
                            cells[nf] = tile_for(nf)
                            return nf, cand_fr
                        nf[orient_layer] = prev_mask
            return None

        ordered_seeds = sorted(
            (f for f in scope if f.is_valid),
            key=lambda f: (
                0 if (f[bevel_layer] == 0 and int(f[orient_layer]) != 0) else (1 if f[bevel_layer] == 0 else 2),
                f.index,
            ),
        )
        for seed in ordered_seeds:
            if seed in visited or not seed.is_valid:
                continue
            seed_fr = _quad_frame(seed, mw, seed[orient_layer], layers)
            seed_key = _strip_key(seed, seed_fr)
            if seed_key is None:
                continue

            chain_set = {seed}
            fwd = []
            closed = False
            cur, cur_fr = seed, seed_fr
            while True:
                nxt = _step(cur, cur_fr, seed_key, True, visited, chain_set, allow_seed=seed)
                if nxt is None:
                    break
                nf, nf_fr = nxt
                if nf == seed:
                    closed = True
                    break
                chain_set.add(nf)
                fwd.append((nf, nf_fr))
                cur, cur_fr = nf, nf_fr

            bwd = []
            if not closed:
                cur, cur_fr = seed, seed_fr
                while True:
                    nxt = _step(cur, cur_fr, seed_key, False, visited, chain_set)
                    if nxt is None:
                        break
                    nf, nf_fr = nxt
                    chain_set.add(nf)
                    bwd.append((nf, nf_fr))
                    cur, cur_fr = nf, nf_fr

            chain = list(reversed(bwd)) + [(seed, seed_fr)] + fwd
            if len(chain) < 2:
                reg, _, _, repeat, _ = cells[seed]
                if keep_uv_in_01 or repeat == "MIRROR" or not reg.get("full_span_" + axis.lower()):
                    continue
            visited.update(f for f, _ in chain)

            if closed:
                # BMesh renumbers faces on dissolve. Keep a solid's seam at
                # the same physical corner even after a cut / undo / recut.
                if seed[rim_layer] or seed[bevel_layer]:
                    start_idx = min(range(len(chain)), key=lambda i: chain[i][1]["corners"][0].co[:])
                else:
                    start_idx = min(range(len(chain)), key=lambda i: chain[i][0].index)
                chain = chain[start_idx:] + chain[:start_idx]

            lens = [_frame_axis_span(fr) for _, fr in chain]
            total_len = sum(lens)
            if total_len < 1e-6:
                continue
            # Prefer a straight non-bevel bar in the chain as period reference so scaled bars and
            # planar 2D bevel corners stay 100% matched in scale with zero seams.
            ref_face, ref_fr = next(
                ((f_c, fr_c) for f_c, fr_c in chain if f_c[bevel_layer] == 0
                 and not is_adjacent_same_region_planar_bevel(
                     f_c, bevel_layer, sheet_layer, region_layer, autocut_layer=layers[ATTR_EDGE_AUTOCUT]
                 )),
                chain[0],
            )
            reg, _lay, mode, repeat, _ = cells[ref_face]
            period = _effective_period(reg, mode, ref_fr, face=ref_face)
            if not period:
                continue

            chain_pmode = int(chain[0][0][phase_mode_layer])
            chain_phase = float(chain[0][0][phase_layer]) if chain_pmode > 0 else 0.0
            keep_axis = keep_uv_in_01 or repeat == "MIRROR"
            full_span_axis = bool(reg.get("full_span_u" if axis == "U" else "full_span_v", False))
            if keep_axis or not full_span_axis:
                strip_start, strip_count = cycle(
                    total_len,
                    period,
                    mode,
                    anchor_mode,
                    offset=None,
                    phase_shift=chain_phase,
                    lock_phase=(chain_pmode == 2),
                )
                cum = 0.0
                for (f_i, _fr_i), seg_len in zip(chain, lens):
                    r_i, l_i, m_i, rep_i, sp_i = cells[f_i]
                    new_sp = list(sp_i)
                    new_sp[axis_idx] = (
                        strip_start + strip_count * (cum / total_len),
                        strip_count * (seg_len / total_len),
                    )
                    cells[f_i] = (r_i, l_i, m_i, rep_i, new_sp)
                    cum += seg_len
            else:
                # Flip the whole strip once. Reversing each face independently
                # produces a jump at every shared edge for unequal lengths.
                flipped = seed_key[6][axis_idx]
                direction = -1 if flipped else 1
                if chain_pmode > 0:
                    start = (1.0 - chain_phase) if flipped else chain_phase
                else:
                    start = None if closed else _outside_phase(chain[0], "entry")
                    if start is None:
                        end = None if closed else _outside_phase(chain[-1], "exit")
                        if end is not None:
                            start = end - direction * total_len / period
                        else:
                            start = total_len / period if flipped else 0.0
                for (f_i, _fr_i), seg_len in zip(chain, lens):
                    end = start + direction * seg_len / period
                    # map_quad_face_uv applies the stored flip after reading the interval.
                    entry = wrap_map.setdefault(f_i, [None, None])
                    entry[axis_idx] = (end, start) if flipped else (start, end)
                    start = end


def _normalize_miter_span_if_straddling(span_val, a, b, eps=1e-5):
    """Keep a snapped 45-degree corner cap (3-vert or companion 4-vert) strictly inside a single 0..1 cycle at native density."""
    start, count = float(span_val[0]), float(span_val[1])
    lo, hi = sorted((start, start + count))
    if math.floor(lo + eps) == math.floor(hi - eps):
        return (start, count)
    abs_c = abs(count)
    if abs_c >= 1.0 - eps:
        return (0.0, 1.0)
    if a <= eps and b < 1.0 - eps:
        return (1.0 - abs_c, abs_c)
    return (0.0, abs_c)


def _slice_axis(
    bm,
    cells,
    slice_seeds,
    axis,
    layers,
    mw,
    tile_for,
    report,
    wrap_map=None,
    miter_tri_frames=None,
    visited_axes=None,
    uncut_faces=None,
    skip_faces=None,
):
    if visited_axes is None:
        visited_axes = set()
    if uncut_faces is None:
        uncut_faces = set()
    skip_set = skip_faces or ()
    target_dim = (0 if axis == "U" else 1) if isinstance(axis, str) else int(axis)
    axis_label = "U" if target_dim == 0 else "V"
    orient = layers[ATTR_FACE_ORIENT]
    bevel_layer = layers[ATTR_FACE_BEVEL]
    ordered_seeds = sorted((f for f in slice_seeds if f.is_valid), key=lambda face: face.index)
    for f in ordered_seeds:
        if not f.is_valid or len(f.verts) != 4 or (f, target_dim) in visited_axes:
            continue
        rot = decode_orient(f[orient])[0]
        raw_axis = ("U" if target_dim == 0 else "V") if (rot % 2 == 0) else ("V" if target_dim == 0 else "U")
        ring = trace_quad_ring(f, raw_axis, mw)
        if not ring:
            raise ValueError("无法识别四边面环带")
        if skip_set and any(face in skip_set for face in ring["faces"]):
            for face in ring["faces"]:
                if face in cells:
                    uncut_faces.add(face)
                    visited_axes.add((face, target_dim))
            msg = "检测到退化/重叠倒角面，已跳过切分并建议调小倒角宽度或开启“钳制重叠”"
            if msg not in report["warnings"]:
                report["warnings"].append(msg)
            continue
        parts = {}
        face_raw_bps = {}
        edge_bounds = [None] * len(ring["edges"])
        miter_axes_by_face = {}
        cross_miter_info = {}
        has_miter_cut = False
        for i, face in enumerate(ring["faces"]):
            frame = _quad_frame(face, mw, face[orient], layers)
            edge, start, _ = ring["edges"][i]
            dim, forward = _aligned(frame, edge, start)
            tile = cells.get(face) or tile_for(face)
            span = tile[-1][dim]
            parts[face] = (i, dim, forward, tile)
            visited_axes.add((face, dim))
            face_raw_bps[face] = [x if forward else 1.0 - x for x in breakpoints(span)]
            miter = frame.get("miter")
            if miter and miter.get("axis") == ("U" if dim == 0 else "V"):
                has_miter_cut = True
                miter_axes_by_face[face] = (miter["axis_u"], miter["axis_v"])
                fracs = miter["u_fracs"] if dim == 0 else miter["v_fracs"]
                v_frac = {v: fr for v, fr in zip(frame["corners"], fracs)}
                next_i = (i + 1) % len(ring["edges"]) if ring["is_closed"] else i + 1
                for e_idx in (i, next_i):
                    _e, vs, ve = ring["edges"][e_idx]
                    if vs in v_frac and ve in v_frac:
                        fs, fe = v_frac[vs], v_frac[ve]
                        if not forward:
                            fs, fe = 1.0 - fs, 1.0 - fe
                        if abs(fe - fs) > 1e-6:
                            edge_bounds[e_idx] = (fs, fe)
            elif miter and miter.get("axis") == ("V" if dim == 0 else "U"):
                other_dim = 1 - dim
                ax_o = miter["axis_u"] if other_dim == 0 else miter["axis_v"]
                sp_o = float(miter["span_u"] if other_dim == 0 else miter["span_v"])
                projs = [(mw @ v.co).dot(ax_o) for v in face.verts]
                cross_miter_info[face] = (other_dim, ax_o, min(projs), sp_o)

        bounds = [b if b is not None else (0.0, 1.0) for b in edge_bounds]
        num_ring_edges = len(ring["edges"])

        def _face_env_bounds(face, f_idx):
            if (not has_miter_cut) or face in miter_axes_by_face:
                return 0.0, 1.0
            n_idx = (f_idx + 1) % num_ring_edges if ring["is_closed"] else f_idx + 1
            b0, b1 = bounds[f_idx], bounds[n_idx]
            return 0.5 * (b0[0] + b1[0]), 0.5 * (b0[1] + b1[1])

        positions = []
        for face, (f_idx, _dim, _fwd, _tile) in parts.items():
            fs, fe = _face_env_bounds(face, f_idx)
            for rf in face_raw_bps[face]:
                positions.append(fs + rf * (fe - fs))

        cuts = []
        length = _quad_frame(f, mw, 0, layers)["len_" + raw_axis.lower()]
        epsilon = min(1e-5, 1e-5 / max(length, 1e-6))
        for t in sorted(positions):
            if t < epsilon or 1.0 - t < epsilon:
                continue
            if not cuts or t - cuts[-1] > epsilon:
                cuts.append(t)
        edge_cuts_t = None
        if cuts and has_miter_cut:
            cuts, edge_cuts_t, _inner_idxs = resolve_miter_cut_positions(cuts, bounds, eps=epsilon)
            if not cuts:
                # Stubby miter with no rectangular body (inner edge collapsed): normalize straddling spans safely
                for orig, (_fi, dim, _fwd, tile) in parts.items():
                    sp_list = list(tile[-1])
                    sp_list[dim] = _normalize_miter_span_if_straddling(sp_list[dim], 0.0, 1.0)
                    cells[orig] = (*tile[:-1], sp_list)
        if not cuts:
            continue
        if (
            ring["hit_non_quad"]
            and not ring.get("invalid_topology")
            and not any(len(e.link_faces) > 2 for e, _, _ in ring["edges"])
            and all(
                _is_bevel_non_quad(nf, bevel_layer)
                or _is_spatial_phase_non_quad(nf, layers[ATTR_FACE_PHASE_MODE])
                for nf in ring["hit_non_quad"]
            )
        ):
            # Bevel-born cap polygons and spatial-phase broken polygons must not block UV updates
            # or receive T-junction splits: keep the ring uncut and map its UVs cleanly.
            uncut_faces.update(parts.keys())
            msg = "部分切线遇倒角/破损封口面已跳过切分，已同步更新 UV"
            if msg not in report["warnings"]:
                report["warnings"].append(msg)
            continue
        if len(cuts) > 8192 or len(bm.faces) + len(cuts) * len(parts) > 1000000:
            raise ValueError("切线数量过大，请检查单位")
        report["rings"].append(
            {
                "axis": axis_label,
                "cut_count": len(cuts),
                "face_count": len(parts),
                "cuts_t": cuts,
                "ring_len_m": length,
            }
        )
        split_res = split_ring(ring, cuts, layers, edge_cuts_t=edge_cuts_t, return_ranges=True)
        for orig, child_entries in split_res.items():
            f_idx, dim, forward, tile = parts[orig]
            fs, fe = _face_env_bounds(orig, f_idx)
            start, count = tile[-1][dim]
            was_seed = orig in slice_seeds
            orig_wrap = wrap_map.get(orig) if wrap_map else None
            orig_miter_axes = miter_axes_by_face.get(orig)
            orig_cross_miter = cross_miter_info.get(orig)
            for child, (a, b) in child_entries:
                if abs(fe - fs) > 1e-6 and (fs != 0.0 or fe != 1.0):
                    a = max(0.0, min(1.0, (a - fs) / (fe - fs)))
                    b = max(0.0, min(1.0, (b - fs) / (fe - fs)))
                if not forward:
                    a, b = 1.0 - b, 1.0 - a
                spans = list(tile[-1])
                child_span = (start + count * a, count * (b - a))
                if has_miter_cut:
                    child_span = _normalize_miter_span_if_straddling(child_span, a, b)
                if len(child.verts) == 3 and miter_tri_frames is not None and orig_miter_axes is not None:
                    miter_tri_frames[child] = orig_miter_axes
                spans[dim] = child_span
                cw = list(orig_wrap) if orig_wrap is not None else None
                if cw is not None and cw[dim] is not None:
                    w0, w1 = cw[dim]
                    cw[dim] = (w0 + (w1 - w0) * a, w0 + (w1 - w0) * b)
                if orig_cross_miter is not None and child.is_valid:
                    od, ax_o, o_lo, o_span = orig_cross_miter
                    if o_span > 1e-6:
                        c_projs = [(mw @ v.co).dot(ax_o) for v in child.verts]
                        fa = max(0.0, min(1.0, (min(c_projs) - o_lo) / o_span))
                        fb = max(0.0, min(1.0, (max(c_projs) - o_lo) / o_span))
                        if fb - fa > 1e-6:
                            os_, oc_ = spans[od]
                            spans[od] = (os_ + oc_ * fa, oc_ * (fb - fa))
                            if cw is not None and cw[od] is not None:
                                wo0, wo1 = cw[od]
                                cw[od] = (wo0 + (wo1 - wo0) * fa, wo0 + (wo1 - wo0) * fb)
                cells[child] = (*tile[:-1], spans)
                if cw is not None:
                    wrap_map[child] = cw
                if was_seed and len(child.verts) == 4:
                    slice_seeds.add(child)
                visited_axes.add((child, dim))
        report["new_cut_edges"] += sum(max(0, len(entries) - 1) for entries in split_res.values())


def slice_spatial_polygon_face(
    bm,
    face,
    reg,
    mw,
    layers,
    *,
    keep_uv_in_01=True,
    repeat_mode="REPEAT",
    report=None,
):
    """
    Safely bisect a broken/jagged spatial-phase non-quad polygon along exact world-space
    integer texture cycle planes so every fragment stays inside [0, 1] with zero stretching
    and autocut edges remain cleanly dissolvable via `clear_autocuts`.
    """
    if not face.is_valid or reg is None or len(face.verts) < 3:
        return [face] if face.is_valid else []
    tile_mode = reg.get("tile_mode", "TILE_U")
    eff_keep = keep_uv_in_01 or repeat_mode == "MIRROR"
    slice_u = tile_mode in ("TILE_U", "TILE_UV") and (eff_keep or not reg.get("full_span_u", False))
    slice_v = tile_mode in ("TILE_V", "TILE_UV") and (eff_keep or not reg.get("full_span_v", False))
    if not slice_u and not slice_v:
        return [face]

    orient_layer = layers[ATTR_FACE_ORIENT]
    phase_u_layer = layers[ATTR_FACE_PHASE_U]
    phase_v_layer = layers[ATTR_FACE_PHASE_V]
    autocut_layer = layers[ATTR_EDGE_AUTOCUT]
    struct_layer = layers[ATTR_EDGE_STRUCTURE]
    lock_layer = layers[ATTR_EDGE_LOCK]

    axes = compute_polygon_planar_axes(face, mw, int(face[orient_layer]))
    if axes is None:
        return [face]
    au, av, _n_w = axes

    w_pts = [mw @ v.co for v in face.verts]
    us = [p.dot(au) for p in w_pts]
    vs = [p.dot(av) for p in w_pts]
    orig_u_lo, orig_u_hi = min(us), max(us)
    orig_v_lo, orig_v_hi = min(vs), max(vs)
    phys_w = max(1e-6, float(reg["physical_size_m"][0]))
    phys_h = max(1e-6, float(reg["physical_size_m"][1]))
    orig_ph_u = float(face[phase_u_layer])
    orig_ph_v = float(face[phase_v_layer])

    planes = []
    if slice_u:
        c_lo = orig_ph_u
        c_hi = orig_ph_u + (orig_u_hi - orig_u_lo) / phys_w
        eps_c = max(1e-5, 1e-4 / phys_w)
        for k in range(math.floor(c_lo) + 1, math.ceil(c_hi)):
            if c_lo + eps_c < k < c_hi - eps_c:
                planes.append((au, orig_u_lo + (k - orig_ph_u) * phys_w))
    if slice_v:
        c_lo = orig_ph_v
        c_hi = orig_ph_v + (orig_v_hi - orig_v_lo) / phys_h
        eps_c = max(1e-5, 1e-4 / phys_h)
        for k in range(math.floor(c_lo) + 1, math.ceil(c_hi)):
            if c_lo + eps_c < k < c_hi - eps_c:
                planes.append((av, orig_v_lo + (k - orig_ph_v) * phys_h))

    if not planes:
        return [face]
    if abs(mw.determinant()) < 1e-12:
        return [face]

    mw_inv = mw.inverted()
    mw_lin_t = mw.to_3x3().transposed()
    orig_attrs = {key: face[layers[key]] for key in (*ALL_FACE_INT_ATTRS, *ALL_FACE_FLOAT_ATTRS)}
    orig_mat = face.material_index
    orig_smooth = face.smooth
    orig_sel = face.select
    p_anchor = w_pts[0]

    group = [face]
    new_cut_count = 0
    for axis_vec, plane_d in planes:
        group = [f for f in group if f.is_valid]
        if not group:
            break
        group_set = set(group)
        group_edges = {e for f in group for e in f.edges}
        # Guard: never bisect an edge shared with an outside face (would create a T-junction/N-gon outside)
        blocked = False
        for e in group_edges:
            if e[lock_layer] or any(nf not in group_set for nf in e.link_faces):
                d0 = (mw @ e.verts[0].co).dot(axis_vec) - plane_d
                d1 = (mw @ e.verts[1].co).dot(axis_vec) - plane_d
                if d0 * d1 < -1e-10:
                    blocked = True
                    break
        if blocked:
            if report is not None:
                msg = "破损多边形与未选邻面或锁边相连，已跳过跨周期切分并保留原网格"
                if msg not in report["warnings"]:
                    report["warnings"].append(msg)
            continue

        group_verts = {v for f in group for v in f.verts}
        plane_pt_w = p_anchor + axis_vec * (plane_d - p_anchor.dot(axis_vec))
        plane_co_l = mw_inv @ plane_pt_w
        plane_no_l = (mw_lin_t @ axis_vec)
        if plane_no_l.length < 1e-8:
            continue
        plane_no_l.normalize()

        before_faces = set(bm.faces)
        before_edges = set(bm.edges)
        res = bmesh.ops.bisect_plane(
            bm,
            geom=list(group_verts) + list(group_edges) + group,
            dist=1e-5,
            plane_co=plane_co_l,
            plane_no=plane_no_l,
            use_snap_center=False,
            clear_outer=False,
            clear_inner=False,
        )
        new_faces = [f for f in bm.faces if f.is_valid and f not in before_faces]
        for nf in new_faces:
            for key, val in orig_attrs.items():
                nf[layers[key]] = val
            nf.material_index = orig_mat
            nf.smooth = orig_smooth
            nf.select = orig_sel
        group = [f for f in group if f.is_valid] + new_faces
        cur_group_set = set(group)
        cut_edges = set()
        for item in res.get("geom_cut", ()):
            if isinstance(item, bmesh.types.BMEdge) and item.is_valid and len(item.link_faces) == 2:
                if all(lf in cur_group_set for lf in item.link_faces):
                    cut_edges.add(item)
        for e in bm.edges:
            if e.is_valid and e not in before_edges and len(e.link_faces) == 2:
                if all(lf in cur_group_set for lf in e.link_faces):
                    cut_edges.add(e)
        for ce in cut_edges:
            ce[autocut_layer] = 1
            ce[struct_layer] = 0
            ce[lock_layer] = 0
        new_cut_count += len(cut_edges)

    if report is not None and new_cut_count:
        report["new_cut_edges"] += new_cut_count

    # Refresh each fragment's leading-edge phase so individual pieces stay self-consistent on resync
    group = [f for f in group if f.is_valid]
    if len(group) > 1:
        for sf in group:
            s_pts = [mw @ v.co for v in sf.verts]
            sf_u_lo = min(p.dot(au) for p in s_pts)
            sf_v_lo = min(p.dot(av) for p in s_pts)
            if tile_mode in ("TILE_U", "TILE_UV"):
                sf[phase_u_layer] = wrap_phase_cycles(orig_ph_u + (sf_u_lo - orig_u_lo) / phys_w, 2.0)
            else:
                du_off = (sf_u_lo - orig_u_lo) / phys_w
                if abs(orig_ph_u) > 1e-6 or du_off > 1e-5:
                    sf[phase_u_layer] = max(0.0, min(1.0 - 1e-5, orig_ph_u + du_off))
            if tile_mode in ("TILE_V", "TILE_UV"):
                sf[phase_v_layer] = wrap_phase_cycles(orig_ph_v + (sf_v_lo - orig_v_lo) / phys_h, 2.0)
            else:
                dv_off = (sf_v_lo - orig_v_lo) / phys_h
                if abs(orig_ph_v) > 1e-6 or dv_off > 1e-5:
                    sf[phase_v_layer] = max(0.0, min(1.0 - 1e-5, orig_ph_v + dv_off))
    return group


def non_quad_guard_map(bm, layers, allow_autocut_tris=True, target_faces=None):
    """
    Capture pre-existing non-quad faces that must remain untouched.
    When `allow_autocut_tris` is True, excludes ONLY 3-vert autocut miter corner caps
    and spatial-phase broken polygons connected to edges actually eligible for dissolution
    within `target_faces` scope.
    """
    dissolving_faces = set()
    if allow_autocut_tris:
        dissolve_edges, _scope = _find_dissolvable_autocut_edges(bm, layers, target_faces)
        for e in dissolve_edges:
            dissolving_faces.add(e.link_faces[0])
            dissolving_faces.add(e.link_faces[1])
    phase_mode_layer = layers.get(ATTR_FACE_PHASE_MODE)
    result = {}
    for f in bm.faces:
        if len(f.verts) == 4:
            continue
        if len(f.verts) == 3 and f in dissolving_faces:
            continue
        if f in dissolving_faces and _is_spatial_phase_non_quad(f, phase_mode_layer):
            continue
        result[f] = set(f.verts)
    return result


def check_quads(bm, previous, allowed_miter_tris=None):
    bm.normal_update()
    allowed_tris = allowed_miter_tris or ()
    phase_mode_layer = bm.faces.layers.int.get(ATTR_FACE_PHASE_MODE)
    for f in bm.faces:
        if f in previous:
            continue
        if f.calc_area() < 1e-12:
            raise ValueError("调整会产生非四边面或退化面，已取消")
        if len(f.verts) == 4:
            continue
        if len(f.verts) == 3 and f in allowed_tris:
            continue
        if _is_spatial_phase_non_quad(f, phase_mode_layer):
            continue
        raise ValueError("调整会产生非四边面或退化面，已取消")
    for face, vertices in previous.items():
        if not face.is_valid or set(face.verts) != vertices:
            raise ValueError("相邻的非四边面会被破坏")


def _cluster_1d(values, tol=1e-4):
    """Cluster 1D metric coordinates within `tol` meters and return sorted cluster means."""
    ordered = sorted(float(v) for v in values)
    if not ordered:
        return []
    clusters = [[ordered[0]]]
    for val in ordered[1:]:
        if val - clusters[-1][-1] <= tol:
            clusters[-1].append(val)
        else:
            clusters.append([val])
    return [sum(grp) / len(grp) for grp in clusters]


def _collect_vertex_island(seed_face):
    """Collect the full vertex-connected face island containing `seed_face`."""
    island = {seed_face}
    stack = [seed_face]
    while stack:
        cur = stack.pop()
        for v in cur.verts:
            for nf in v.link_faces:
                if nf not in island:
                    island.add(nf)
                    stack.append(nf)
    return island


def _face_world_normal(face, linear):
    loops = list(face.loops)
    if len(loops) < 3:
        return None
    p0 = loops[0].vert.co
    e_a = linear @ (loops[1].vert.co - p0)
    e_b = linear @ (loops[-1].vert.co - p0)
    n_w = e_a.cross(e_b)
    if linear.determinant() < 0.0:
        n_w = -n_w
    if n_w.length < 1e-8:
        return None
    return n_w.normalized()


def _extract_coplanar_rect_grid(seed_face, island, mw, layers):
    """
    Validate and index a vertex-connected island as an exact R x C coplanar rectangular quad grid.
    Returns `(grid_dict, None)` on success, or `(None, human_readable_skip_reason)` if ineligible.
    """
    if any(not f.is_valid or len(f.verts) != 4 or f.calc_area() < 1e-12 for f in island):
        return None, "面片与非四边面或退化面相连，已跳过自动调尺寸"

    island_verts = {v for f in island for v in f.verts}
    island_edges = {e for f in island for e in f.edges}
    lock_layer = layers[ATTR_EDGE_LOCK]
    if any(e[lock_layer] for e in island_edges):
        return None, "遇到手动锁边，已跳过自动调尺寸（可在“关联与锁边”中解除）"
    if any(len(e.link_faces) > 2 for e in island_edges):
        return None, "面片包含非流形边，已跳过自动调尺寸"

    frame0 = get_quad_frame(seed_face, mw, 0)
    if frame0 is None or min(frame0["len_u"], frame0["len_v"]) < 1e-6:
        return None, "非有效四边面，已跳过自动调尺寸"

    linear = mw.to_3x3()
    v_bl, v_br, _v_tr, v_tl = frame0["corners"]
    dx0 = linear @ (v_br.co - v_bl.co)
    dy0 = linear @ (v_tl.co - v_bl.co)
    if dx0.length < 1e-6 or dy0.length < 1e-6:
        return None, "非有效四边面，已跳过自动调尺寸"
    dir_x = dx0.normalized()
    dir_y = dy0.normalized()
    if abs(dir_x.dot(dir_y)) > 1e-4:
        return None, "非矩形面片，已跳过自动调尺寸"
    n_plane = dir_x.cross(dir_y)
    if n_plane.length < 1e-6:
        return None, "非有效四边面，已跳过自动调尺寸"
    n_plane.normalize()
    seed_n = _face_world_normal(seed_face, linear) or n_plane

    o_local = v_bl.co.copy()
    coords = {}
    for v in island_verts:
        rel = linear @ (v.co - o_local)
        if abs(rel.dot(n_plane)) > 1e-4:
            return None, "面片与立体/转角结构相连，已跳过自动调尺寸"
        coords[v] = (rel.dot(dir_x), rel.dot(dir_y))

    for e in island_edges:
        x0, y0 = coords[e.verts[0]]
        x1, y1 = coords[e.verts[1]]
        adx = abs(x1 - x0)
        ady = abs(y1 - y0)
        if not ((adx <= 1e-4 and ady > 1e-6) or (ady <= 1e-4 and adx > 1e-6)):
            return None, "非矩形面片，已跳过自动调尺寸"

    xs = _cluster_1d((c[0] for c in coords.values()), tol=1e-4)
    ys = _cluster_1d((c[1] for c in coords.values()), tol=1e-4)
    num_c = len(xs) - 1
    num_r = len(ys) - 1
    if num_c < 1 or num_r < 1:
        return None, "非矩形面片，已跳过自动调尺寸"
    if len(island_verts) != (num_r + 1) * (num_c + 1) or len(island) != num_r * num_c:
        return None, "非规则矩形网格（如 L 形或开洞），已跳过自动调尺寸"

    vert_grid = [[None] * (num_c + 1) for _ in range(num_r + 1)]
    vert_pos = {}
    for v, (vx, vy) in coords.items():
        ci = next((i for i, gx in enumerate(xs) if abs(vx - gx) <= 1e-4), None)
        ri = next((j for j, gy in enumerate(ys) if abs(vy - gy) <= 1e-4), None)
        if ci is None or ri is None or vert_grid[ri][ci] is not None:
            return None, "非规则矩形网格（如 L 形或开洞），已跳过自动调尺寸"
        vert_grid[ri][ci] = v
        vert_pos[v] = (ci, ri)

    face_grid = [[None] * num_c for _ in range(num_r)]
    for f in island:
        f_n = _face_world_normal(f, linear)
        if f_n is None or f_n.dot(seed_n) < 1.0 - 1e-4:
            return None, "面片法线方向不一致，已跳过自动调尺寸"
        pts = [vert_pos[v] for v in f.verts]
        cs = {p[0] for p in pts}
        rs = {p[1] for p in pts}
        if len(cs) != 2 or len(rs) != 2:
            return None, "非规则矩形网格（如 L 形或开洞），已跳过自动调尺寸"
        c0, c1 = min(cs), max(cs)
        r0, r1 = min(rs), max(rs)
        if c1 - c0 != 1 or r1 - r0 != 1 or len(set(pts)) != 4 or face_grid[r0][c0] is not None:
            return None, "非规则矩形网格（如 L 形或开洞），已跳过自动调尺寸"
        face_grid[r0][c0] = f

    return {
        "R": num_r,
        "C": num_c,
        "xs": xs,
        "ys": ys,
        "dir_x": dir_x,
        "dir_y": dir_y,
        "vert_grid": vert_grid,
        "face_grid": face_grid,
    }, None


def resize_panel_grid(
    obj,
    island,
    scope,
    layout,
    sheets,
    region_maps,
    mw,
    layers,
    *,
    resize_mode="SINGLE",
    remainder_mode="FIT_NEAREST",
    strip_scale_mode="KEEP_ASPECT",
    strict=False,
):
    """
    Resize a single quad OR an R x C coplanar welded rectangular quad grid together.

    Shared columns resize their width together (e.g. baseboard + wall extend together)
    and shared rows resize their height together, preserving all welded seams without tearing.
    Returns `(resized_entries, skipped_entries, warnings, extra_scope_faces)`.
    """
    mode = normalize_resize_mode(resize_mode)
    if mode == "NONE":
        return [], [], [], set()

    sheet_layer = layers[ATTR_FACE_SHEET_ID]
    region_layer = layers[ATTR_FACE_REGION_ID]
    orient_layer = layers[ATTR_FACE_ORIENT]
    scoped_in_island = [f for f in island if f in scope]
    if not scoped_in_island:
        return [], [], [], set()

    def _skip_all(reason):
        if strict:
            raise ValueError(reason)
        skipped = [
            {
                "face_index": int(f.index),
                "region_id": int(f[region_layer]),
                "reason": reason,
            }
            for f in scoped_in_island
        ]
        return [], skipped, [reason], set()

    # Fast check: if every scoped face in this island already matches its target size, no resize is needed.
    needs_any_change = False
    for f in scoped_in_island:
        rid = int(f[region_layer])
        if rid <= 0:
            continue
        ref = resolve_layout_for_face(f[sheet_layer], layout, sheets)
        rmap = region_maps.get(id(ref))
        if rmap is None:
            rmap = index_regions_by_id(ref)
            region_maps[id(ref)] = rmap
        reg = rmap.get(rid)
        if reg is None:
            continue
        fr = get_quad_frame(f, mw, f[orient_layer])
        if fr is None:
            needs_any_change = True
            break
        try:
            tu, tv = compute_target_panel_size(
                reg,
                fr["len_u"],
                fr["len_v"],
                mode,
                crop_mode=remainder_mode,
                strip_scale_mode=strip_scale_mode,
            )
        except ValueError as exc:
            return _skip_all(str(exc))
        if abs(tu - fr["len_u"]) > 1e-5 or abs(tv - fr["len_v"]) > 1e-5:
            needs_any_change = True
            break
    if not needs_any_change:
        return [], [], [], set()

    if any(f[layers[ATTR_FACE_RIM]] for f in island):
        return _skip_all("加厚结构保留轮廓与厚度，仅适配 UV")
    if any(f[layers[ATTR_FACE_BEVEL]] for f in island):
        return _skip_all("倒角或路径结构保留轮廓，仅适配 UV")
    if any(f[layers[ATTR_FACE_PHASE_MODE]] == 2 for f in island):
        return _skip_all("空间续接面保留破损轮廓，仅适配 UV")
    if obj.data.users > 1:
        return _skip_all("共享网格无法自动调尺寸，已跳过并保留原尺寸")
    if has_active_links(obj):
        return _skip_all("存在关联物体，已跳过自动调尺寸")

    seed_face = scoped_in_island[0]
    grid, err = _extract_coplanar_rect_grid(seed_face, island, mw, layers)
    if grid is None:
        return _skip_all(err)

    num_r = grid["R"]
    num_c = grid["C"]
    xs = grid["xs"]
    ys = grid["ys"]
    dir_y = grid["dir_y"]
    vert_grid = grid["vert_grid"]
    face_grid = grid["face_grid"]
    cur_w = [xs[ci + 1] - xs[ci] for ci in range(num_c)]
    cur_h = [ys[ri + 1] - ys[ri] for ri in range(num_r)]
    linear = mw.to_3x3()

    cell_info = {}
    for ri in range(num_r):
        for ci in range(num_c):
            f = face_grid[ri][ci]
            rid = int(f[region_layer])
            if rid <= 0:
                continue
            fr = get_quad_frame(f, mw, f[orient_layer])
            if fr is None:
                continue
            u_vec = linear @ (fr["corners"][1].co - fr["corners"][0].co)
            swapped = bool(u_vec.length > 1e-8 and abs(u_vec.normalized().dot(dir_y)) > 0.99)
            reg = None
            if f in scope:
                ref = resolve_layout_for_face(f[sheet_layer], layout, sheets)
                rmap = region_maps.get(id(ref))
                if rmap is None:
                    rmap = index_regions_by_id(ref)
                    region_maps[id(ref)] = rmap
                reg = rmap.get(rid)
            cell_info[(ri, ci)] = (f, rid, reg, swapped, fr)

    def _solve_axes(override_w=None, override_h=None):
        col_reqs = [[] for _ in range(num_c)]
        row_reqs = [[] for _ in range(num_r)]
        for (ri, ci), (f, _rid, reg, swapped, fr) in cell_info.items():
            if reg is None:
                continue
            res_u = (
                (override_h[ri] if swapped else override_w[ci])
                if (override_w is not None and override_h is not None)
                else None
            )
            res_v = (
                (override_w[ci] if swapped else override_h[ri])
                if (override_w is not None and override_h is not None)
                else None
            )
            spec_u, spec_v = panel_axis_specs(
                reg,
                fr["len_u"],
                fr["len_v"],
                resize_mode=mode,
                crop_mode=remainder_mode,
                strip_scale_mode=strip_scale_mode,
                resolved_u=res_u,
                resolved_v=res_v,
            )
            spec_x, spec_y = (spec_v, spec_u) if swapped else (spec_u, spec_v)
            col_reqs[ci].append(spec_x)
            row_reqs[ri].append(spec_y)

        tw, cw = [], []
        for ci in range(num_c):
            val, warn = resolve_grid_axis_target(
                col_reqs[ci], cur_w[ci], mode, remainder_mode, axis_label="X"
            )
            tw.append(val)
            cw.append(warn)
        th, rw = [], []
        for ri in range(num_r):
            val, warn = resolve_grid_axis_target(
                row_reqs[ri], cur_h[ri], mode, remainder_mode, axis_label="Y"
            )
            th.append(val)
            rw.append(warn)
        return tw, th, cw, rw

    try:
        target_w, target_h, col_warns, row_warns = _solve_axes()
        # Pass 2: refine KEEP_ASPECT tiling periods if a shared rigid cross-axis constrained the row/col
        if num_r > 1 or num_c > 1:
            target_w, target_h, col_warns, row_warns = _solve_axes(target_w, target_h)
    except ValueError as exc:
        return _skip_all(str(exc))

    if min(*target_w, *target_h, *cur_w, *cur_h) < 1e-6:
        return _skip_all("零尺寸面或区块，已跳过自动调尺寸")

    col_changed = [abs(target_w[ci] - cur_w[ci]) > 1e-5 for ci in range(num_c)]
    row_changed = [abs(target_h[ri] - cur_h[ri]) > 1e-5 for ri in range(num_r)]

    resized = []
    skipped = []
    warnings = []
    extra_scope = set()

    for wmsg in (*col_warns, *row_warns):
        if wmsg and wmsg not in warnings:
            warnings.append(wmsg)

    if any(col_changed) or any(row_changed):
        origin_local = vert_grid[0][0].co.copy()
        rel_pivot = linear @ (-origin_local)
        pivot_x = xs[0] + rel_pivot.dot(grid["dir_x"])
        pivot_y = ys[0] + rel_pivot.dot(dir_y)
        new_xs = compute_anchored_grid_coords(xs, target_w, pivot_coord=pivot_x)
        new_ys = compute_anchored_grid_coords(
            ys,
            target_h,
            pivot_coord=pivot_y,
            prefer_end=(num_r > 1 and dir_y.z < -0.85),
        )

        step_x_local = (vert_grid[0][num_c].co - vert_grid[0][0].co) / (xs[num_c] - xs[0])
        step_y_local = (vert_grid[num_r][0].co - vert_grid[0][0].co) / (ys[num_r] - ys[0])
        for ri in range(num_r + 1):
            dy_m = new_ys[ri] - ys[0]
            for ci in range(num_c + 1):
                dx_m = new_xs[ci] - xs[0]
                vert_grid[ri][ci].co = origin_local + step_x_local * dx_m + step_y_local * dy_m

        for ri in range(num_r):
            for ci in range(num_c):
                if not (col_changed[ci] or row_changed[ri]):
                    continue
                info = cell_info.get((ri, ci))
                if info is None:
                    continue
                f, rid, _reg, swapped, _fr = info
                old_u, old_v = (cur_h[ri], cur_w[ci]) if swapped else (cur_w[ci], cur_h[ri])
                new_u, new_v = (target_h[ri], target_w[ci]) if swapped else (target_w[ci], target_h[ri])
                resized.append(
                    {
                        "region_id": rid,
                        "mode": mode,
                        "from_m": [round(old_u, 6), round(old_v, 6)],
                        "to_m": [round(new_u, 6), round(new_v, 6)],
                    }
                )
                if f not in scope:
                    extra_scope.add(f)

    if warnings:
        for ri in range(num_r):
            for ci in range(num_c):
                f = face_grid[ri][ci]
                if f not in scope:
                    continue
                axis_warn = col_warns[ci] or row_warns[ri]
                if axis_warn and not (col_changed[ci] or row_changed[ri]):
                    skipped.append(
                        {
                            "face_index": int(f.index),
                            "region_id": int(f[region_layer]),
                            "reason": axis_warn,
                        }
                    )

    return resized, skipped, warnings, extra_scope


def resize_panel(
    obj,
    face,
    reg,
    mw,
    layers,
    *,
    resize_mode="SINGLE",
    remainder_mode="FIT_NEAREST",
    strip_scale_mode="KEEP_ASPECT",
    strict=False,
):
    """
    Resize an independent rectangular quad while keeping its Object Origin (pivot) anchored.

    Supports all four tile modes:
    - SINGLE: match 1x region physical size (W, H) without cuts.
    - CONTINUOUS: match exact non-tiling axis and integer periods on tiling axis(es) (sliced next).
    When `strict=False`, ineligible faces (welded neighbors, non-rectangles, shared meshes,
    locked/structural edges, or active links) are skipped cleanly with a human-readable reason.
    """
    mode = normalize_resize_mode(resize_mode)
    if mode == "NONE" or reg is None:
        return None, None

    def _fail(reason):
        if strict:
            raise ValueError(reason)
        return None, reason

    frame = get_quad_frame(face, mw, face[layers[ATTR_FACE_ORIENT]])
    if frame is None:
        return _fail("非有效四边面，已跳过自动调尺寸")
    u, v = frame["len_u"], frame["len_v"]
    try:
        target_u, target_v = compute_target_panel_size(
            reg,
            u,
            v,
            mode,
            crop_mode=remainder_mode,
            strip_scale_mode=strip_scale_mode,
        )
    except ValueError as exc:
        return _fail(str(exc))

    if min(target_u, target_v, u, v) < 1e-6:
        return _fail("零尺寸面或区块，已跳过自动调尺寸")
    if abs(target_u - u) < 1e-5 and abs(target_v - v) < 1e-5:
        return None, None
    if obj.data.users > 1:
        return _fail("共享网格无法自动调尺寸，已跳过并保留原尺寸")
    if any(e[layers[ATTR_EDGE_LOCK]] for e in face.edges):
        return _fail("遇到手动锁边，已跳过自动调尺寸（可在“关联与锁边”中解除）")
    if any(e[layers[ATTR_EDGE_STRUCTURE]] for e in face.edges):
        return _fail("遇到条带结构边，已跳过自动调尺寸（可在“关联与锁边”中解除）")
    if any(len(p.link_edges) != 2 or len(p.link_faces) != 1 for p in face.verts):
        return _fail("面片与相邻结构相连，已跳过自动调尺寸")
    if has_active_links(obj):
        return _fail("存在关联物体，已跳过自动调尺寸")

    a, b, c, d = frame["corners"]
    axis_u = b.co - a.co
    axis_v = d.co - a.co
    linear = mw.to_3x3()
    dir_u = (linear @ axis_u).normalized()
    dir_v = (linear @ axis_v).normalized()
    if abs(dir_u.dot(dir_v)) > 1e-4 or (linear @ ((c.co - d.co) - axis_u)).length > 1e-5:
        return _fail("非矩形面片，已跳过自动调尺寸")

    origin_local = a.co.copy()
    rel_pivot = linear @ (-origin_local)
    new_us = compute_anchored_grid_coords([0.0, u], [target_u], pivot_coord=rel_pivot.dot(dir_u))
    new_vs = compute_anchored_grid_coords([0.0, v], [target_v], pivot_coord=rel_pivot.dot(dir_v))
    step_u = axis_u / u
    step_v = axis_v / v
    for point, (pu, pv) in zip(
        (a, b, c, d),
        ((new_us[0], new_vs[0]), (new_us[1], new_vs[0]), (new_us[1], new_vs[1]), (new_us[0], new_vs[1])),
    ):
        point.co = origin_local + step_u * pu + step_v * pv
    return {
        "region_id": reg["id"],
        "mode": mode,
        "from_m": [round(u, 6), round(v, 6)],
        "to_m": [round(target_u, 6), round(target_v, 6)],
    }, None


def size_single_panel(obj, face, reg, mw, layers):
    """Backward-compatible strict 1x single-panel sizer anchored to Object Origin."""
    change, _ = resize_panel(obj, face, reg, mw, layers, resize_mode="SINGLE", strict=True)
    return change


def stage_sync(
    obj,
    bm,
    layout,
    targets,
    remainder_mode="FIT_NEAREST",
    repeat_mode="REPEAT",
    anchor_mode="START",
    uv_layer_name="",
    strip_scale_mode="KEEP_ASPECT",
    keep_uv_in_01=True,
    sheet_layouts=None,
    offsets=None,
    dissolve=True,
    prefer_bindings=False,
    resize_mode="NONE",
    strict_resize=False,
    allow_cuts=True,
):
    layers = ensure_bmesh_layers(bm)
    # Restore the physical end even when a recut replaces its edge.
    tip_pair = None
    if obj.mode == "EDIT" and bm.select_mode == {"EDGE"} and obj.data.total_edge_sel == 1:
        chosen = [e for e in bm.edges if e.select]
        if len(chosen) == 1 and chosen[0].is_boundary:
            tip_pair = tuple(chosen[0].verts)
    eff_resize_mode = normalize_resize_mode(resize_mode)
    keep_uv_in_01 = uv_limit_for_mode(eff_resize_mode, keep_uv_in_01)
    bevel_layer = layers[ATTR_FACE_BEVEL]
    phase_mode_layer = layers[ATTR_FACE_PHASE_MODE]
    previous = non_quad_guard_map(bm, layers, allow_autocut_tris=dissolve, target_faces=targets)
    bevel_non_quads = [f for f in (targets or ()) if f in previous and _is_bevel_non_quad(f, bevel_layer)]
    spatial_non_quads = [f for f in (targets or ()) if _is_spatial_phase_non_quad(f, phase_mode_layer)]
    bevel_nq_set = set(bevel_non_quads)
    spatial_nq_set = set(spatial_non_quads)
    quad_targets = [f for f in (targets or ()) if f not in bevel_nq_set]
    if not targets or any(f in previous and f not in spatial_nq_set for f in quad_targets):
        raise ValueError("请先选中已分配的四边面")
    circular_ring_targets = [f for f in quad_targets if int(f[bevel_layer]) == BEVEL_KIND_RING]
    circular_disc_targets = [f for f in quad_targets if int(f[bevel_layer]) == BEVEL_KIND_DISC]
    circular_set = set(circular_ring_targets) | set(circular_disc_targets)
    generic_quad_targets = [f for f in quad_targets if f not in circular_set]
    mw = metric_matrix(obj)
    channels = uv_channels(bm)
    # Batch saves can touch unrelated meshes with different UV channel names.
    # Resolve the scene default lazily, only for faces with no existing binding.
    uv = None if prefer_bindings else ensure_bmesh_uv_layer(bm, uv_layer_name)
    sheets = sheet_layouts if sheet_layouts is not None else build_sheet_layout_map()
    adopt_legacy_rims(obj, bm, layers, mw, layout, sheets)
    if dissolve and generic_quad_targets:
        recover_fit_zones(obj, bm, layers, [f for f in generic_quad_targets if len(f.verts) == 4], sheets)
    removed, raw_scope = (
        dissolve_autocut_edges_in_bm(bm, layers, generic_quad_targets, mw=mw)
        if (dissolve and generic_quad_targets)
        else (0, generic_quad_targets)
    )
    check_quads(bm, previous)
    region_maps = {}
    sheet_layer = layers[ATTR_FACE_SHEET_ID]
    region_layer = layers[ATTR_FACE_REGION_ID]
    uv_key_layer = layers[ATTR_FACE_UV]
    zone_layer = layers[ATTR_FACE_ZONE]
    autocut_layer = layers[ATTR_EDGE_AUTOCUT]

    # Restrict staged quad scope strictly to valid quad faces; guard degenerate bevel slivers cleanly
    report = dict(
        ok=True,
        rings=[],
        segments=[],
        warnings=[],
        new_cut_edges=0,
        mapped_faces=0,
        dissolved_old_cuts=removed,
        resized=[],
        resize_skipped=[],
    )
    scope = set()
    degen_bevel_faces = set()
    valid_spatial_nq = []
    for f in raw_scope:
        if not f.is_valid or int(f[region_layer]) <= 0:
            continue
        if _is_spatial_phase_non_quad(f, phase_mode_layer):
            valid_spatial_nq.append(f)
            continue
        if len(f.verts) != 4:
            continue
        if f[bevel_layer]:
            fr_chk = _quad_frame(f, mw, f[layers[ATTR_FACE_ORIENT]], layers)
            if fr_chk is None or min(fr_chk["len_u"], fr_chk["len_v"]) < 1e-6 or f.calc_area() < 1e-10:
                degen_bevel_faces.add(f)
                previous[f] = set(f.verts)
                msg = "检测到退化/重叠倒角面，已跳过并建议调小倒角宽度或开启“钳制重叠”"
                if msg not in report["warnings"]:
                    report["warnings"].append(msg)
                continue
        scope.add(f)

    valid_bevel_nq = [f for f in bevel_non_quads if f.is_valid and int(f[region_layer]) > 0]
    valid_ring_targets = [f for f in circular_ring_targets if f.is_valid and int(f[region_layer]) > 0]
    valid_disc_targets = [f for f in circular_disc_targets if f.is_valid and int(f[region_layer]) > 0]
    if not scope and not valid_bevel_nq and not valid_spatial_nq and not valid_ring_targets and not valid_disc_targets:
        raise ValueError("请先选中已分配的四边面")

    if eff_resize_mode != "NONE" and scope:
        bm.faces.index_update()
        visited_islands = set()
        extra_scope = set()
        for f in list(bm.faces):
            if f not in scope or f in visited_islands:
                continue
            island = _collect_vertex_island(f)
            visited_islands.update(island)
            resized_list, skipped_list, warns, extras = resize_panel_grid(
                obj,
                island,
                scope,
                layout,
                sheets,
                region_maps,
                mw,
                layers,
                resize_mode=eff_resize_mode,
                remainder_mode=remainder_mode,
                strip_scale_mode=strip_scale_mode,
                strict=strict_resize,
            )
            report["resized"].extend(resized_list)
            report["resize_skipped"].extend(skipped_list)
            for wmsg in warns:
                if wmsg not in report["warnings"]:
                    report["warnings"].append(wmsg)
            extra_scope.update(extras)
        if extra_scope:
            scope.update(extra_scope)

    turns = square_turn_strips(scope, layers, mw) if (remainder_mode == "FIT_NEAREST" and scope) else set()
    # Propagate STRICT_CROP across coplanar/curved strips connected to a corner bevel or path strip
    # (crosses region/sheet boundaries cleanly while keeping caps, outer rims, and inner rims isolated).
    if remainder_mode == "FIT_NEAREST" and scope:
        bevel_seeds = [f for f in scope if f[bevel_layer] in (1, 4)]
        if bevel_seeds:
            rim_layer = layers[ATTR_FACE_RIM]
            seen_b = set(bevel_seeds)
            stack_b = list(bevel_seeds)
            while stack_b:
                cur_b = stack_b.pop()
                turns.add(cur_b)
                b_rim = cur_b[rim_layer]
                for e in cur_b.edges:
                    if not e.is_contiguous:
                        continue
                    for nb in e.link_faces:
                        if (
                            nb != cur_b
                            and nb in scope
                            and nb not in seen_b
                            and len(nb.verts) == 4
                            and nb[bevel_layer] != 2
                            and nb[rim_layer] == b_rim
                            and nb.normal.dot(cur_b.normal) > 0.35
                        ):
                            seen_b.add(nb)
                            stack_b.append(nb)

    def tile_for(f):
        return _tile(
            f,
            layers,
            mw,
            layout,
            sheets,
            region_maps,
            remainder_mode,
            anchor_mode,
            repeat_mode,
            keep_uv_in_01,
            strip_scale_mode,
            offsets or {},
            turn_strip=f in turns,
        )

    bm.faces.index_update()
    cells = {f: tile_for(f) for f in bm.faces if f in scope}
    wrap_map = {}
    cross_len_override = _build_tube_cross_rings(
        scope,
        cells,
        wrap_map,
        layers,
        mw,
        anchor_mode,
        keep_uv_in_01,
        strip_scale_mode,
        offsets,
    )
    _build_bevel_cross_strips(
        scope,
        cells,
        wrap_map,
        layers,
        mw,
        tile_for,
        anchor_mode,
        keep_uv_in_01,
        strip_scale_mode,
        offsets,
        cross_len_override=cross_len_override,
    )

    def uv_for_face(face):
        if uv_layer_name and not prefer_bindings:
            return uv
        return bound_uv(face, layers, channels, uv)

    if scope:
        _build_continuous_strips(
            scope,
            cells,
            wrap_map,
            layers,
            mw,
            tile_for,
            anchor_mode,
            keep_uv_in_01,
            strip_scale_mode,
            offsets,
            uv_for_face=uv_for_face,
            cross_len_override=cross_len_override,
        )
    miter_tri_frames = {}
    uncut_faces = set()
    if allow_cuts and scope:
        visited_axes = set()
        slice_seeds = set(scope)
        for target_dim in (0, 1):
            bm.faces.index_update()
            _slice_axis(
                bm,
                cells,
                slice_seeds,
                target_dim,
                layers,
                mw,
                tile_for,
                report,
                wrap_map=wrap_map,
                miter_tri_frames=miter_tri_frames,
                visited_axes=visited_axes,
                uncut_faces=uncut_faces,
                skip_faces=degen_bevel_faces,
            )
    check_quads(bm, previous, allowed_miter_tris=set(miter_tri_frames.keys()))

    edges = set()
    for f, (reg, lay, mode, repeat, spans) in cells.items():
        if not f.is_valid:
            continue
        edges.update(e for e in f.edges if e[autocut_layer])
        if reg is None:
            continue
        # A single quad cannot represent a discontinuous atlas wrap.
        use_cut_phase = allow_cuts and (f not in uncut_faces)
        u, v = [phase(s, 0.0, 1.0) if use_cut_phase else uncut_phase(s) for s in spans]
        if prefer_bindings and f[uv_key_layer]:
            target = bound_uv(f, layers, channels, None)
        else:
            if uv is None:
                uv = ensure_bmesh_uv_layer(bm, uv_layer_name)
            target = uv if uv_layer_name else bound_uv(f, layers, channels, uv)
        f[uv_key_layer] = channel_id(target.name)
        f_wrap = wrap_map.get(f)
        eff_keep = keep_uv_in_01 or repeat == "MIRROR" or f[zone_layer] in (offsets or {})
        strict_td_face = bool(
            f[layers[ATTR_FACE_RIM]]
            or f[bevel_layer] in (1, 2, 4)
            or is_adjacent_same_region_planar_bevel(
                f, bevel_layer, sheet_layer, region_layer, autocut_layer=autocut_layer
            )
        )
        # Ensure miter quads or standalone faces with persistent phase shifts preserve their offset in wrap mode
        if (not eff_keep) and int(f[phase_mode_layer]) > 0 and f_wrap is None and len(f.verts) == 4:
            fr_w = _quad_frame(f, mw, f[layers[ATTR_FACE_ORIENT]], layers)
            if fr_w is not None:
                _r, fu_w, fv_w = decode_orient(f[layers[ATTR_FACE_ORIENT]])
                miter_w = fr_w.get("miter")
                if miter_w and miter_w.get("axis") == "U":
                    elu, elv = float(miter_w["span_u"]), float(miter_w["perp_v"])
                elif miter_w and miter_w.get("axis") == "V":
                    elu, elv = float(miter_w["perp_u"]), float(miter_w["span_v"])
                else:
                    elu, elv = float(fr_w["len_u"]), float(fr_w["len_v"])
                tm_w = reg.get("tile_mode", "TILE_U")
                eff_sc = "STRICT_TD" if (strict_td_face or int(f[phase_mode_layer]) == 2) else strip_scale_mode
                wu = wv = None
                if tm_w in ("TILE_U", "TILE_UV") and reg.get("full_span_u", False):
                    per_u = get_face_cut_period(reg, "U", True, eff_sc, elu, elv)
                    if per_u:
                        ph_u = float(f[layers[ATTR_FACE_PHASE_U]])
                        du_c = elu / per_u
                        wu = (1.0 - ph_u - du_c, 1.0 - ph_u) if fu_w else (ph_u, ph_u + du_c)
                if tm_w in ("TILE_V", "TILE_UV") and reg.get("full_span_v", False):
                    per_v = get_face_cut_period(reg, "V", True, eff_sc, elu, elv)
                    if per_v:
                        ph_v = float(f[layers[ATTR_FACE_PHASE_V]])
                        dv_c = elv / per_v
                        wv = (1.0 - ph_v - dv_c, 1.0 - ph_v) if fv_w else (ph_v, ph_v + dv_c)
                if wu is not None or wv is not None:
                    f_wrap = [wu, wv]
        if len(f.verts) == 3 and f in miter_tri_frames:
            ax_u, ax_v = miter_tri_frames[f]
            map_miter_tri_face_uv(
                f,
                reg,
                lay,
                mw,
                target,
                layers,
                ax_u,
                ax_v,
                u_phase=u[:2],
                v_phase=v[:2],
                u_cycle=u[2],
                v_cycle=v[2],
                repeat_mode=repeat,
                fit_mode=mode,
                keep_uv_in_01=eff_keep,
                u_wrap_span=f_wrap[0] if f_wrap else None,
                v_wrap_span=f_wrap[1] if f_wrap else None,
            )
        else:
            map_quad_face_uv(
                f,
                reg,
                lay,
                mw,
                target,
                layers,
                u_phase=u[:2],
                v_phase=v[:2],
                u_cycle=u[2],
                v_cycle=v[2],
                repeat_mode=repeat,
                fit_mode=mode,
                strip_scale_mode="STRICT_TD" if strict_td_face else strip_scale_mode,
                keep_uv_in_01=eff_keep,
                u_wrap_span=f_wrap[0] if f_wrap else None,
                v_wrap_span=f_wrap[1] if f_wrap else None,
            )
        report["mapped_faces"] += 1

    for nf in valid_bevel_nq:
        if not nf.is_valid:
            continue
        rid = int(nf[region_layer])
        if rid <= 0:
            continue
        lay = resolve_layout_for_face(nf[sheet_layer], layout, sheets)
        rmap = region_maps.get(id(lay))
        if rmap is None:
            rmap = index_regions_by_id(lay)
            region_maps[id(lay)] = rmap
        reg = rmap.get(rid)
        if reg is None:
            continue
        if prefer_bindings and nf[uv_key_layer]:
            target = bound_uv(nf, layers, channels, None)
        else:
            if uv is None:
                uv = ensure_bmesh_uv_layer(bm, uv_layer_name)
            target = uv if uv_layer_name else bound_uv(nf, layers, channels, uv)
        nf[uv_key_layer] = channel_id(target.name)
        if map_non_quad_face_uv(nf, reg, lay, mw, target, layers):
            report["mapped_faces"] += 1

    for snf in valid_spatial_nq:
        if not snf.is_valid:
            continue
        rid = int(snf[region_layer])
        if rid <= 0:
            continue
        lay = resolve_layout_for_face(snf[sheet_layer], layout, sheets)
        rmap = region_maps.get(id(lay))
        if rmap is None:
            rmap = index_regions_by_id(lay)
            region_maps[id(lay)] = rmap
        reg = rmap.get(rid)
        if reg is None:
            continue
        rules = reg.get("rules", {}) or {}
        eff_rep = rules.get("repeat", repeat_mode)
        eff_keep_sn = keep_uv_in_01 or eff_rep == "MIRROR"
        if allow_cuts:
            previous.pop(snf, None)
            frags = slice_spatial_polygon_face(
                bm,
                snf,
                reg,
                mw,
                layers,
                keep_uv_in_01=eff_keep_sn,
                repeat_mode=eff_rep,
                report=report,
            )
        else:
            frags = [snf]
        for frag in frags:
            if not frag.is_valid:
                continue
            edges.update(e for e in frag.edges if e[autocut_layer])
            if prefer_bindings and frag[uv_key_layer]:
                target = bound_uv(frag, layers, channels, None)
            else:
                if uv is None:
                    uv = ensure_bmesh_uv_layer(bm, uv_layer_name)
                target = uv if uv_layer_name else bound_uv(frag, layers, channels, uv)
            frag[uv_key_layer] = channel_id(target.name)
            if map_spatial_polygon_face_uv(
                frag,
                reg,
                lay,
                mw,
                target,
                layers,
                repeat_mode=eff_rep,
                fit_mode="STRICT_CROP",
                keep_uv_in_01=eff_keep_sn,
            ):
                report["mapped_faces"] += 1

    if valid_ring_targets or valid_disc_targets:
        from .circle_modeling import sync_circular_disc_islands, sync_circular_ring_islands

        if valid_ring_targets:
            ring_rep = {"added_cuts": 0, "removed_cuts": 0, "warnings": report["warnings"]}
            ring_mapped, ring_cuts = sync_circular_ring_islands(
                obj,
                bm,
                valid_ring_targets,
                layers,
                layout,
                sheets,
                region_maps,
                mw,
                channels,
                uv,
                uv_layer_name,
                prefer_bindings,
                repeat_mode=repeat_mode,
                strip_scale_mode=strip_scale_mode,
                keep_uv_in_01=keep_uv_in_01,
                dissolve=dissolve,
                allow_cuts=allow_cuts,
                report=ring_rep,
            )
            report["mapped_faces"] += ring_mapped
            report["new_cut_edges"] += int(ring_rep.get("added_cuts", 0))
            report["dissolved_old_cuts"] += int(ring_rep.get("removed_cuts", 0))
            edges.update(e for e in ring_cuts if e.is_valid)

        if valid_disc_targets:
            disc_mapped = sync_circular_disc_islands(
                obj,
                bm,
                valid_disc_targets,
                layers,
                layout,
                sheets,
                region_maps,
                mw,
                channels,
                uv,
                uv_layer_name,
                prefer_bindings,
                keep_uv_in_01=keep_uv_in_01,
                report=report,
            )
            report["mapped_faces"] += disc_mapped

    report["segments"] = [tuple(obj.matrix_world @ v.co for v in e.verts) for e in edges]
    if tip_pair and all(v.is_valid for v in tip_pair):
        tip = bm.edges.get(tip_pair)
        if tip and tip.is_boundary and not tip.hide:
            tip.select_set(True)
            bm.select_history.clear()
            bm.select_history.add(tip)
    if not report["mapped_faces"]:
        raise ValueError("没有可更新的区块")
    return report
