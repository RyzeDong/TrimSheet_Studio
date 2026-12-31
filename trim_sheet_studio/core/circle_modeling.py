# -*- coding: utf-8 -*-
"""
Circular Trim Ring & Pure-Quad Circular Disc modeling, bidirectional Ring<->Disc matching,
and dedicated non-straightening UV/texel-density synchronization for `stage_sync`.
"""

import math
import bmesh
import bpy
from mathutils import Quaternion, Vector

from ..schema.layout_schema import compute_padded_rect_uv, index_regions_by_id
from ..schema.mesh_attrs import (
    ATTR_EDGE_AUTOCUT,
    ATTR_FACE_BEVEL,
    ATTR_FACE_FIT_MODE,
    ATTR_FACE_ORIENT,
    ATTR_FACE_REGION_ID,
    ATTR_FACE_RIM,
    ATTR_FACE_SHEET_ID,
    ATTR_FACE_SYNCED_U,
    ATTR_FACE_SYNCED_V,
    ATTR_FACE_UV,
    ATTR_FACE_ZONE,
    BEVEL_KIND_DISC,
    BEVEL_KIND_RING,
    FIT_MODE_TO_INT,
    decode_orient,
    ensure_bmesh_layers,
)
from ..utils.uv_compat import bound_uv, channel_id, ensure_bmesh_uv_layer, uv_channels
from .circle_math import (
    build_ortho_basis,
    compute_circular_ring_recipe,
    compute_planar_disc_uvs,
    compute_quad_disc_recipe,
    compute_ring_from_strip_params,
    fit_circle_from_loop_points,
)
from .layout_service import build_sheet_layout_map, resolve_layout_for_face
from .modeling_preflight import (
    analyze_island_planarity,
    analyze_strip_island_for_tube,
    check_non_singular_metric_matrix,
    count_non_manifold_edges,
    extract_island_boundary_loops,
    metric_face_normal,
    split_face_islands,
    validate_faces_layouts,
    verify_post_build_integrity,
)
from .period_math import get_face_cut_period
from .ring_topology import _find_opposite_edge_oriented, get_quad_frame
from .transaction import commit_group, draft, material_slot, metric_matrix
from .trim_modeling import (
    _commit_modeling,
    _extract_ordered_edge_chains,
    _planned_material_slot,
    _resolve_sheet_and_region,
    select_modeling_result,
)
from .blockout_generator import ensure_trim_material_for_image


# =========================================================================
# 1. Dedicated Sync Handlers (called by quad_slicer.stage_sync)
# =========================================================================


def _dissolve_collinear_ring_autocuts(bm, island_set, autocut_layer, mw):
    """
    Remove only collinear radial `tss_autocut == 1` edges inside a circular ring island
    so repeated '更新模型与UV' calls remain 100% geometry-invariant (never delete circle vertices).
    """
    candidates = []
    seen = set()
    for f in island_set:
        if not f.is_valid:
            continue
        for e in f.edges:
            if e in seen or not e.is_valid or int(e[autocut_layer]) != 1:
                continue
            seen.add(e)
            if len(e.link_faces) != 2 or not all(lf in island_set for lf in e.link_faces):
                continue
            # Both endpoints must sit cleanly on a straight chord between their 2 ring neighbors
            collinear = True
            for v in e.verts:
                nb_edges = [ne for ne in v.link_edges if ne != e and any(lf in island_set for lf in ne.link_faces)]
                if len(nb_edges) != 2:
                    collinear = False
                    break
                p = mw @ v.co
                d0 = (mw @ nb_edges[0].other_vert(v).co) - p
                d1 = (mw @ nb_edges[1].other_vert(v).co) - p
                if d0.length < 1e-7 or d1.length < 1e-7:
                    collinear = False
                    break
                if d0.normalized().dot(d1.normalized()) > -0.9995:
                    collinear = False
                    break
            if collinear:
                candidates.append(e)
    if not candidates:
        return 0, []
    before_faces = set(bm.faces)
    bmesh.ops.dissolve_edges(bm, edges=candidates, use_verts=True, use_face_split=False)
    merged = [f for f in bm.faces if f not in before_faces and f.is_valid]
    return len(candidates), merged


def _trace_ring_quad_chain(island_faces, mw):
    """
    Order a circular ring or arc island of quads into a sequential chain:
    returns `(chain, closed)` where each entry is `(face, v_in0, v_out0, v_in1, v_out1)`.
    """
    iset = set(island_faces)
    if not iset or any(len(f.verts) != 4 for f in iset):
        return None, False

    def _internal_edges(face):
        return [
            e for e in face.edges
            if len(e.link_faces) == 2 and all(lf in iset for lf in e.link_faces)
        ]

    ends = [f for f in island_faces if len(_internal_edges(f)) == 1]
    if len(ends) == 2:
        closed = False
        seed = ends[0]
        next_edge = _internal_edges(seed)[0]
        # Start edge is the opposite boundary edge of `next_edge`
        va, vb = next_edge.verts
        start_edge, sa, sb = _find_opposite_edge_oriented(seed, next_edge, va, vb)
    elif len(ends) == 0:
        closed = True
        seed = island_faces[0]
        int_edges = _internal_edges(seed)
        if len(int_edges) != 2:
            return None, False
        start_edge = int_edges[0]
        sa, sb = start_edge.verts
        next_edge, _na, _nb = _find_opposite_edge_oriented(seed, start_edge, sa, sb)
        if next_edge not in int_edges:
            return None, False
    elif len(island_faces) == 1:
        closed = False
        seed = island_faces[0]
        # Single quad: pick shorter opposite pair as radial edges
        es = list(seed.edges)
        len0 = ((mw @ es[0].verts[0].co) - (mw @ es[0].verts[1].co)).length
        len1 = ((mw @ es[1].verts[0].co) - (mw @ es[1].verts[1].co)).length
        start_edge = es[0] if len0 <= len1 else es[1]
        sa, sb = start_edge.verts
        next_edge, _na, _nb = _find_opposite_edge_oriented(seed, start_edge, sa, sb)
    else:
        return None, False

    # Compute island centroid to determine inner vs outer side consistently
    all_verts = {v for f in island_faces for v in f.verts}
    centroid = sum((mw @ v.co for v in all_verts), Vector((0.0, 0.0, 0.0))) / float(len(all_verts))

    # Determine which of (sa, sb) is inner vs outer using distance from centroid (and arc chord lengths)
    da = ((mw @ sa.co) - centroid).length
    db = ((mw @ sb.co) - centroid).length
    if da <= db:
        v_in0, v_out0 = sa, sb
    else:
        v_in0, v_out0 = sb, sa

    # Walk around the ring consistently
    chain = []
    visited = set()
    cur_face = seed
    cur_edge = start_edge
    ci, co = v_in0, v_out0
    while cur_face is not None and cur_face not in visited:
        visited.add(cur_face)
        opp_edge, ni, no = _find_opposite_edge_oriented(cur_face, cur_edge, ci, co)
        chain.append((cur_face, ci, co, ni, no))
        nxt_faces = [lf for lf in opp_edge.link_faces if lf != cur_face and lf in iset]
        if not nxt_faces:
            break
        cur_face = nxt_faces[0]
        cur_edge = opp_edge
        ci, co = ni, no

    if len(visited) != len(iset):
        return None, False
    return chain, closed


def _write_ring_quad_uv(
    face,
    v_in0,
    v_out0,
    v_in1,
    v_out1,
    p0,
    p1,
    padded_rect,
    uv_layer,
    along_is_v,
    flip_u,
    flip_v,
    layers,
    mw,
    orient_mask,
):
    """Map rectangular strip UV `[p0, p1] x [0, 1]` onto a single circular ring quad."""
    x0, y0, x1, y1 = padded_rect
    u_span = x1 - x0
    v_span = y1 - y0

    a0, a1 = (1.0 - p0, 1.0 - p1) if (flip_v if along_is_v else flip_u) else (p0, p1)
    c0, c1 = (1.0, 0.0) if (flip_u if along_is_v else flip_v) else (0.0, 1.0)

    def _to_uv(along_t, cross_t):
        if along_is_v:
            return (x0 + cross_t * u_span, y0 + along_t * v_span)
        return (x0 + along_t * u_span, y0 + cross_t * v_span)

    uv_by_vert = {
        v_in0: _to_uv(a0, c0),
        v_out0: _to_uv(a0, c1),
        v_out1: _to_uv(a1, c1),
        v_in1: _to_uv(a1, c0),
    }
    for lp in face.loops:
        uv_xy = uv_by_vert.get(lp.vert)
        if uv_xy is not None:
            lp[uv_layer].uv = uv_xy

    # Store synced physical dimensions matching get_quad_frame so health_checker sees zero drift
    fr = get_quad_frame(
        face,
        mw,
        orient_mask,
        rim_layer=layers.get(ATTR_FACE_RIM),
        bevel_layer=layers.get(ATTR_FACE_BEVEL),
        sheet_layer=layers.get(ATTR_FACE_SHEET_ID),
        region_layer=layers.get(ATTR_FACE_REGION_ID),
        autocut_layer=layers.get(ATTR_EDGE_AUTOCUT),
    )
    if fr is not None:
        face[layers[ATTR_FACE_SYNCED_U]] = float(fr["len_u"])
        face[layers[ATTR_FACE_SYNCED_V]] = float(fr["len_v"])
    face[layers[ATTR_FACE_FIT_MODE]] = FIT_MODE_TO_INT["STRICT_CROP"]


def sync_circular_ring_islands(
    obj,
    bm,
    ring_faces,
    layers,
    layout,
    sheets,
    region_maps,
    mw,
    channels,
    uv_fallback,
    uv_layer_name,
    prefer_bindings,
    *,
    repeat_mode="REPEAT",
    strip_scale_mode="KEEP_ASPECT",
    keep_uv_in_01=True,
    dissolve=True,
    allow_cuts=True,
    report=None,
):
    """
    Synchronize `BEVEL_KIND_RING` (5) circular trim rings without ever straightening their 3D
    circular silhouette. Recomputes exact pixel-density UVs along midline arc lengths and
    cleanly folds across texture period boundaries when `keep_uv_in_01=True`.
    """
    sheet_layer = layers[ATTR_FACE_SHEET_ID]
    region_layer = layers[ATTR_FACE_REGION_ID]
    orient_layer = layers[ATTR_FACE_ORIENT]
    autocut_layer = layers[ATTR_EDGE_AUTOCUT]
    uv_key_layer = layers[ATTR_FACE_UV]
    bevel_layer = layers[ATTR_FACE_BEVEL]

    valid_rings = [f for f in ring_faces if f.is_valid and int(f[region_layer]) > 0]
    if not valid_rings:
        return 0, set()

    # Group by connected island (and same sheet/region binding)
    raw_islands = split_face_islands(valid_rings, by_verts=False)
    mapped_count = 0
    autocut_edges = set()

    for raw_island in raw_islands:
        # Partition further by (sheet_id, region_id) in case adjacent rings share an edge
        by_key = {}
        for f in raw_island:
            if not f.is_valid:
                continue
            key = (int(f[sheet_layer]), int(f[region_layer]))
            by_key.setdefault(key, []).append(f)

        for (sid, rid), sub_faces in by_key.items():
            sub_faces = [f for f in sub_faces if f.is_valid]
            if not sub_faces:
                continue
            lay = resolve_layout_for_face(sid, layout, sheets)
            if lay is None or lay.get("corrupt") or lay.get("ambiguous"):
                continue
            rmap = region_maps.get(id(lay))
            if rmap is None:
                rmap = index_regions_by_id(lay)
                region_maps[id(lay)] = rmap
            reg = rmap.get(rid)
            if reg is None:
                continue

            sub_set = set(sub_faces)
            if dissolve:
                removed, merged = _dissolve_collinear_ring_autocuts(bm, sub_set, autocut_layer, mw)
                if report is not None and removed:
                    report["removed_cuts"] = report.get("removed_cuts", 0) + removed
                kept = [f for f in sub_faces if f.is_valid]
                kept_set = set(kept)
                for mf in merged:
                    if mf not in kept_set:
                        mf[bevel_layer] = BEVEL_KIND_RING
                        kept.append(mf)
                        kept_set.add(mf)
                sub_faces = kept
                if not sub_faces:
                    continue

            chain, _closed = _trace_ring_quad_chain(sub_faces, mw)
            if not chain:
                continue

            # Resolve UV target layer
            seed_face = chain[0][0]
            if prefer_bindings and seed_face[uv_key_layer]:
                target_uv = bound_uv(seed_face, layers, channels, None)
            else:
                if uv_fallback is None:
                    uv_fallback = ensure_bmesh_uv_layer(bm, uv_layer_name)
                target_uv = uv_fallback if uv_layer_name else bound_uv(seed_face, layers, channels, uv_fallback)
            if target_uv is None:
                continue
            uv_cid = channel_id(target_uv.name)

            padded_rect = compute_padded_rect_uv(reg, lay["resolution"])
            tile_mode = reg.get("tile_mode", "TILE_U")
            rules = reg.get("rules", {}) or {}
            eff_repeat = rules.get("repeat", repeat_mode)
            orient_mask = int(seed_face[orient_layer])
            rot_steps, flip_u, flip_v = decode_orient(orient_mask)
            along_is_v = (tile_mode == "TILE_V") ^ (rot_steps % 2 == 1)

            # Measure midline arc lengths and mean radial width
            seg_lengths = []
            seg_widths = []
            for _f, vi0, vo0, vi1, vo1 in chain:
                l_in = ((mw @ vi1.co) - (mw @ vi0.co)).length
                l_out = ((mw @ vo1.co) - (mw @ vo0.co)).length
                w0 = ((mw @ vo0.co) - (mw @ vi0.co)).length
                w1 = ((mw @ vo1.co) - (mw @ vi1.co)).length
                seg_lengths.append(max(1e-6, 0.5 * (l_in + l_out)))
                seg_widths.append(max(1e-6, 0.5 * (w0 + w1)))
            total_arc = sum(seg_lengths)
            mean_width = sum(seg_widths) / float(len(seg_widths))

            along_axis = "V" if tile_mode == "TILE_V" else "U"
            if tile_mode in ("SINGLE", "FIT_LOCKED"):
                period_m = max(1e-5, total_arc)
                allow_wrap = False
            else:
                eff_sc = "STRICT_TD" if strip_scale_mode == "STRICT_TD" else "KEEP_ASPECT"
                per = get_face_cut_period(
                    reg,
                    along_axis,
                    keep_uv_in_01=True,
                    strip_scale_mode=eff_sc,
                    face_len_u=mean_width if along_axis == "V" else total_arc,
                    face_len_v=mean_width if along_axis == "U" else total_arc,
                )
                period_m = max(1e-5, float(per)) if per else max(1e-5, total_arc)
                full_span_flag = bool(reg.get("full_span_v" if along_axis == "V" else "full_span_u", False))
                allow_wrap = (not keep_uv_in_01) and (eff_repeat != "MIRROR") and full_span_flag

            # Build final sub-quads: if UV must stay inside [0, 1] and a quad straddles an integer
            # period boundary, split it cleanly along a radial chord with `ATTR_EDGE_AUTOCUT = 1`.
            final_entries = []
            acc = 0.0
            for (face, vi0, vo0, vi1, vo1), seg_len in zip(chain, seg_lengths):
                t0 = acc / period_m
                t1 = (acc + seg_len) / period_m
                acc += seg_len

                if allow_wrap or (not allow_cuts):
                    final_entries.append((face, vi0, vo0, vi1, vo1, t0, t1))
                    continue

                # Find integer period crossings strictly inside (t0, t1)
                first_k = math.floor(t0 + 1e-5) + 1
                last_k = math.ceil(t1 - 1e-5) - 1
                if first_k > last_k:
                    final_entries.append((face, vi0, vo0, vi1, vo1, t0, t1))
                    continue

                # Iteratively split `cur_face` along radial chords at each integer crossing `k`
                cur_f = face
                c_vi0, c_vo0, c_vi1, c_vo1 = vi0, vo0, vi1, vo1
                c_t0 = t0
                for k in range(first_k, last_k + 1):
                    frac = (float(k) - c_t0) / max(t1 - c_t0, 1e-9)
                    frac = max(1e-4, min(1.0 - 1e-4, frac))
                    e_in = bm.edges.get((c_vi0, c_vi1))
                    e_out = bm.edges.get((c_vo0, c_vo1))
                    if e_in is None or e_out is None:
                        break
                    # Split inner and outer chord edges at exact proportional fraction without invalidating ring verts
                    _e_in_new, vm_in = bmesh.utils.edge_split(e_in, c_vi0, frac)
                    _e_out_new, vm_out = bmesh.utils.edge_split(e_out, c_vo0, frac)
                    f_new, split_loop = bmesh.utils.face_split(cur_f, vm_in, vm_out)
                    split_e = split_loop.edge if split_loop is not None else bm.edges.get((vm_in, vm_out))
                    if split_e is None or f_new is None:
                        break
                    split_e[autocut_layer] = 1
                    autocut_edges.add(split_e)
                    if report is not None:
                        report["added_cuts"] = report.get("added_cuts", 0) + 1
                    f_left = next((lf for lf in split_e.link_faces if c_vi0 in lf.verts), None)
                    f_right = next((lf for lf in split_e.link_faces if c_vi1 in lf.verts and lf != f_left), None)
                    if f_left is None or f_right is None:
                        break
                    f_left[bevel_layer] = BEVEL_KIND_RING
                    f_right[bevel_layer] = BEVEL_KIND_RING
                    final_entries.append((f_left, c_vi0, c_vo0, vm_in, vm_out, c_t0, float(k)))
                    cur_f = f_right
                    c_vi0, c_vo0 = vm_in, vm_out
                    c_t0 = float(k)
                final_entries.append((cur_f, c_vi0, c_vo0, c_vi1, c_vo1, c_t0, t1))

            for face, vi0, vo0, vi1, vo1, t0, t1 in final_entries:
                if not face.is_valid:
                    continue
                if allow_wrap:
                    p0, p1 = t0, t1
                else:
                    idx = math.floor(0.5 * (t0 + t1))
                    p0 = max(0.0, min(1.0, t0 - idx))
                    p1 = max(0.0, min(1.0, t1 - idx))
                    if eff_repeat == "MIRROR" and (idx % 2 != 0):
                        p0, p1 = 1.0 - p0, 1.0 - p1
                face[uv_key_layer] = uv_cid
                _write_ring_quad_uv(
                    face,
                    vi0,
                    vo0,
                    vi1,
                    vo1,
                    p0,
                    p1,
                    padded_rect,
                    target_uv,
                    along_is_v,
                    flip_u,
                    flip_v,
                    layers,
                    mw,
                    int(face[orient_layer]),
                )
                for ed in face.edges:
                    if ed.is_valid and int(ed[autocut_layer]) == 1:
                        autocut_edges.add(ed)
                mapped_count += 1

    return mapped_count, autocut_edges


def sync_circular_disc_islands(
    obj,
    bm,
    disc_faces,
    layers,
    layout,
    sheets,
    region_maps,
    mw,
    channels,
    uv_fallback,
    uv_layer_name,
    prefer_bindings,
    *,
    keep_uv_in_01=True,
    report=None,
):
    """
    Synchronize `BEVEL_KIND_DISC` (6) circular discs strictly by their live physical
    radius/diameter and the assigned Trim region's real pixel density.
    Never alters the disc's 3D geometry.
    """
    sheet_layer = layers[ATTR_FACE_SHEET_ID]
    region_layer = layers[ATTR_FACE_REGION_ID]
    orient_layer = layers[ATTR_FACE_ORIENT]
    uv_key_layer = layers[ATTR_FACE_UV]

    valid_discs = [f for f in disc_faces if f.is_valid and int(f[region_layer]) > 0]
    if not valid_discs:
        return 0

    raw_islands = split_face_islands(valid_discs, by_verts=False)
    mapped_count = 0

    for raw_island in raw_islands:
        by_key = {}
        for f in raw_island:
            if not f.is_valid:
                continue
            key = (int(f[sheet_layer]), int(f[region_layer]))
            by_key.setdefault(key, []).append(f)

        for (sid, rid), sub_faces in by_key.items():
            sub_faces = [f for f in sub_faces if f.is_valid]
            if not sub_faces:
                continue
            lay = resolve_layout_for_face(sid, layout, sheets)
            if lay is None or lay.get("corrupt") or lay.get("ambiguous"):
                continue
            rmap = region_maps.get(id(lay))
            if rmap is None:
                rmap = index_regions_by_id(lay)
                region_maps[id(lay)] = rmap
            reg = rmap.get(rid)
            if reg is None:
                continue

            sub_set = set(sub_faces)
            loops = extract_island_boundary_loops(sub_set)
            if not loops:
                continue
            # Use the outer boundary loop to fit exact center, plane normal, and radius
            outer_verts = max(loops, key=lambda pair: len(pair[0]))[0]
            loop_pts = [tuple(mw @ v.co) for v in outer_verts]
            try:
                fit = fit_circle_from_loop_points(loop_pts)
            except ValueError:
                continue

            # Align plane normal with actual face normals and pick a stable world tangent basis
            nsum = sum((metric_face_normal(f, mw) for f in sub_faces), Vector((0.0, 0.0, 0.0)))
            plane_n = nsum.normalized() if nsum.length > 1e-6 else Vector(fit["normal"])
            # Stable world-aligned U hint so rotating/scaling keeps predictable texture orientation
            hint_u = (1.0, 0.0, 0.0) if abs(plane_n.x) < 0.9 else (0.0, 1.0, 0.0)
            tu_t, tv_t, _n_t = build_ortho_basis(tuple(plane_n), hint_u=hint_u)
            tu = Vector(tu_t)
            tv = Vector(tv_t)
            center = Vector(fit["center"])

            seed_face = sub_faces[0]
            if prefer_bindings and seed_face[uv_key_layer]:
                target_uv = bound_uv(seed_face, layers, channels, None)
            else:
                if uv_fallback is None:
                    uv_fallback = ensure_bmesh_uv_layer(bm, uv_layer_name)
                target_uv = uv_fallback if uv_layer_name else bound_uv(seed_face, layers, channels, uv_fallback)
            if target_uv is None:
                continue
            uv_cid = channel_id(target_uv.name)

            padded_rect = compute_padded_rect_uv(reg, lay["resolution"])
            phys_size_m = reg.get("physical_size_m", [1.0, 1.0])
            tile_mode = reg.get("tile_mode", "SINGLE")
            allow_u_wrap = (not keep_uv_in_01) and bool(reg.get("full_span_u", False)) and tile_mode in ("TILE_U", "TILE_UV")
            allow_v_wrap = (not keep_uv_in_01) and bool(reg.get("full_span_v", False)) and tile_mode in ("TILE_V", "TILE_UV")

            orient_mask = int(seed_face[orient_layer])
            rot_steps, flip_u, flip_v = decode_orient(orient_mask)

            island_verts = list({v for f in sub_faces for v in f.verts})
            pts_2d = [(((mw @ v.co) - center).dot(tu), ((mw @ v.co) - center).dot(tv)) for v in island_verts]
            uv_res = compute_planar_disc_uvs(
                pts_2d,
                fit["radius_m"],
                padded_rect,
                phys_size_m,
                rot_steps=rot_steps,
                flip_u=flip_u,
                flip_v=flip_v,
                allow_u_wrap=allow_u_wrap,
                allow_v_wrap=allow_v_wrap,
            )
            uv_by_vert = dict(zip(island_verts, uv_res["uvs"]))

            for f in sub_faces:
                f[uv_key_layer] = uv_cid
                for lp in f.loops:
                    lp[target_uv].uv = uv_by_vert[lp.vert]
                if len(f.verts) == 4:
                    fr = get_quad_frame(
                        f,
                        mw,
                        int(f[orient_layer]),
                        rim_layer=layers.get(ATTR_FACE_RIM),
                        bevel_layer=layers.get(ATTR_FACE_BEVEL),
                        sheet_layer=layers.get(ATTR_FACE_SHEET_ID),
                        region_layer=layers.get(ATTR_FACE_REGION_ID),
                        autocut_layer=layers.get(ATTR_EDGE_AUTOCUT),
                    )
                    if fr is not None:
                        f[layers[ATTR_FACE_SYNCED_U]] = float(fr["len_u"])
                        f[layers[ATTR_FACE_SYNCED_V]] = float(fr["len_v"])
                f[layers[ATTR_FACE_FIT_MODE]] = FIT_MODE_TO_INT["STRICT_CROP"]
                mapped_count += 1

            if uv_res["clamped"] and report is not None:
                msg = (
                    f"圆形面片直径 {uv_res['diameter_m']:.3g} m 超出区块物理尺寸 "
                    f"{uv_res['max_fit_diam_m']:.3g} m，UV 已等比贴合区块防越界"
                )
                if msg not in report["warnings"]:
                    report["warnings"].append(msg)

    return mapped_count


# =========================================================================
# 2. Modeling Operators Core: Ring, Disc, and Bidirectional Ring <-> Disc
# =========================================================================


def _resolve_region_default_width(reg, fallback_width=0.25):
    if not reg:
        return max(0.01, float(fallback_width))
    pw, ph = reg.get("physical_size_m", [1.0, 0.25])
    tile_mode = reg.get("tile_mode", "TILE_U")
    if tile_mode == "TILE_U":
        return max(0.01, float(ph))
    if tile_mode == "TILE_V":
        return max(0.01, float(pw))
    return max(0.01, min(float(pw), float(ph)))


def _resolve_region_period(reg):
    if not reg:
        return None
    pw, ph = reg.get("physical_size_m", [1.0, 1.0])
    tile_mode = reg.get("tile_mode", "TILE_U")
    if tile_mode == "TILE_U":
        return max(0.01, float(pw))
    if tile_mode == "TILE_V":
        return max(0.01, float(ph))
    if tile_mode == "TILE_UV":
        return max(0.01, float(pw))
    return None


def _create_mesh_object_from_recipe(
    context,
    name_prefix,
    verts_3d,
    faces_idx,
    bevel_kind,
    layout,
    rid,
    sid,
    img,
    *,
    uv_layer_name="",
    repeat_mode="REPEAT",
    anchor_mode="START",
    strip_scale_mode="KEEP_ASPECT",
    keep_uv_in_01=True,
    auto_assign_material=True,
):
    from .quad_slicer import stage_sync

    mesh = bpy.data.meshes.new(name_prefix)
    new_obj = bpy.data.objects.new(name_prefix, mesh)
    try:
        mesh.from_pydata(verts_3d, [], faces_idx)
        mesh.update()
        mat_idx = None
        mats_to_append = ()
        if auto_assign_material and img is not None and rid > 0:
            mat = ensure_trim_material_for_image(img, uv_name=uv_layer_name)
            if mat is not None:
                mat_idx, mats_to_append = material_slot(new_obj, mat)

        with draft(new_obj) as bm_new:
            bm_new.faces.ensure_lookup_table()
            if uv_layer_name and bm_new.loops.layers.uv.get(uv_layer_name) is None:
                bm_new.loops.layers.uv.new(uv_layer_name)
            layers = ensure_bmesh_layers(bm_new)
            for f in bm_new.faces:
                f[layers[ATTR_FACE_BEVEL]] = bevel_kind
                f[layers[ATTR_FACE_ZONE]] = 1
                if rid > 0:
                    f[layers[ATTR_FACE_SHEET_ID]] = sid
                    f[layers[ATTR_FACE_REGION_ID]] = rid
                    if mat_idx is not None:
                        f.material_index = mat_idx

            mapped = 0
            warnings = []
            if layout is not None and rid > 0:
                rep = stage_sync(
                    new_obj,
                    bm_new,
                    layout,
                    list(bm_new.faces),
                    remainder_mode="STRICT_CROP",
                    repeat_mode=repeat_mode,
                    anchor_mode=anchor_mode,
                    uv_layer_name=uv_layer_name,
                    strip_scale_mode=strip_scale_mode,
                    keep_uv_in_01=keep_uv_in_01,
                    dissolve=False,
                    allow_cuts=True,
                    resize_mode="NONE",
                )
                mapped = int(rep.get("mapped_faces", 0))
                warnings = list(rep.get("warnings", []))
            commit_group([(new_obj, bm_new, mats_to_append)])
    except (ValueError, RuntimeError):
        bpy.data.objects.remove(new_obj, do_unlink=True)
        bpy.data.meshes.remove(mesh)
        raise

    if context.active_object is not None and context.active_object.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    col = getattr(context, "collection", None) or context.scene.collection
    col.objects.link(new_obj)
    for other in list(context.selected_objects):
        try:
            other.select_set(False)
        except RuntimeError:
            pass
    new_obj.select_set(True)
    context.view_layer.objects.active = new_obj
    context.view_layer.update()
    return new_obj, mapped, warnings


def build_circular_ring(
    context,
    obj,
    layout,
    *,
    segments=32,
    angle_deg=360.0,
    snap_to_period=True,
    radius_m=None,
    width_m=None,
    extend_side="AUTO",
    flip_normal=False,
    region_id=0,
    image=None,
    uv_layer_name="",
    repeat_mode="REPEAT",
    anchor_mode="START",
    strip_scale_mode="KEEP_ASPECT",
    keep_uv_in_01=True,
    auto_assign_material=True,
):
    """
    Create or convert a circular Trim ring (`BEVEL_KIND_RING = 5`):
      1) Edit Mode + selected planar strip face(s) -> bend in-place into flat circular ring.
      2) Edit Mode + selected closed circular edge loop -> extend a flush concentric ring.
      3) Object Mode or Edit Mode with empty selection -> create a fresh circular ring at 3D cursor.
    """
    from .quad_slicer import stage_sync

    sheets = build_sheet_layout_map()
    img, sid, reg = _resolve_sheet_and_region(layout, region_id, image=image) if layout else (image, 0, None)
    rid = int(reg["id"]) if reg else 0
    default_width = _resolve_region_default_width(reg, 0.25)
    eff_width_fallback = float(width_m) if (width_m is not None and float(width_m) > 1e-4) else default_width

    is_edit = obj is not None and obj.type == "MESH" and obj.mode == "EDIT"

    if not is_edit:
        # Object Mode -> build new mesh object at 3D cursor
        period_m = _resolve_region_period(reg)
        use_r = float(radius_m) if (radius_m is not None and float(radius_m) > 1e-4) else max(
            eff_width_fallback * 1.5,
            (period_m / (2.0 * math.pi)) if period_m else 0.75,
        )
        rec = compute_circular_ring_recipe(
            use_r,
            eff_width_fallback,
            segments=segments,
            angle_deg=angle_deg,
            radius_mode="MID",
            snap_to_period=snap_to_period and (radius_m is None),
            period_m=period_m,
            flip_normal=flip_normal,
        )
        cursor = context.scene.cursor.location.copy()
        verts_3d = [(cursor.x + x, cursor.y + y, cursor.z) for x, y in rec["verts_2d"]]
        try:
            new_obj, mapped, warns = _create_mesh_object_from_recipe(
                context,
                "TSS_TrimRing",
                verts_3d,
                rec["faces"],
                BEVEL_KIND_RING,
                layout,
                rid,
                sid,
                img,
                uv_layer_name=uv_layer_name,
                repeat_mode=repeat_mode,
                anchor_mode=anchor_mode,
                strip_scale_mode=strip_scale_mode,
                keep_uv_in_01=keep_uv_in_01,
                auto_assign_material=auto_assign_material,
            )
        except (ValueError, RuntimeError) as exc:
            return {"ok": False, "error": str(exc)}
        return {
            "ok": True,
            "mode": "CREATE_OBJECT",
            "object_name": new_obj.name,
            "face_count": len(rec["faces"]),
            "inner_radius_m": round(rec["inner_radius_m"], 6),
            "mid_radius_m": round(rec["mid_radius_m"], 6),
            "outer_radius_m": round(rec["outer_radius_m"], 6),
            "width_m": round(rec["width_m"], 6),
            "segments": rec["segments"],
            "mapped_faces": mapped,
            "mapped_uv": bool(layout is not None and mapped > 0),
            "warnings": warns,
        }

    # Edit Mode on active mesh
    mw, mw_inv, mat_err = check_non_singular_metric_matrix(obj, "生成圆环")
    if mat_err:
        return {"ok": False, "error": mat_err}
    fallback_mat_idx = _planned_material_slot(obj, img, uv_layer_name, auto_assign_material and rid > 0)

    try:
        with draft(obj) as bm:
            layers = ensure_bmesh_layers(bm)
            prev_triple = count_non_manifold_edges(bm)
            sheet_layer = layers[ATTR_FACE_SHEET_ID]
            region_layer = layers[ATTR_FACE_REGION_ID]
            orient_layer = layers[ATTR_FACE_ORIENT]
            zone_layer = layers[ATTR_FACE_ZONE]
            bevel_layer = layers[ATTR_FACE_BEVEL]
            uv_key_layer = layers[ATTR_FACE_UV]

            sel_faces = [f for f in bm.faces if f.select and not f.hide]
            sel_edges = [e for e in bm.edges if e.select and not e.hide]
            next_zone = max((int(f[zone_layer]) for f in bm.faces), default=0) + 1
            start_zone = next_zone
            used_fallback_mat = False
            new_faces = []
            last_rec = None
            op_mode = "CREATE_IN_EDIT"

            if sel_faces:
                # Context 1: Convert selected planar strip face island(s) in-place into flat circular ring(s)
                lay_err = validate_faces_layouts(sel_faces, layers, layout, sheets)
                if lay_err:
                    return {"ok": False, "error": lay_err}
                islands = split_face_islands(sel_faces, by_verts=True)
                validated = []
                for island in islands:
                    info = analyze_strip_island_for_tube(island, layers, mw)
                    if not info.get("ok"):
                        return {"ok": False, "error": info["error"].replace("卷成圆管", "转为圆环")}
                    validated.append((island, info))

                op_mode = "STRIP_TO_RING"
                for island, info in validated:
                    src_f = info["src_face"]
                    src_sid = int(src_f[sheet_layer])
                    src_rid = int(src_f[region_layer])
                    src_orient = int(src_f[orient_layer])
                    src_uv_key = int(src_f[uv_key_layer])
                    src_mat = int(src_f.material_index)
                    src_smooth = bool(src_f.smooth)

                    if src_rid > 0 and layout is not None:
                        f_lay = resolve_layout_for_face(src_sid, layout, sheets)
                        f_reg = index_regions_by_id(f_lay).get(src_rid) if f_lay else None
                        eff_sid, eff_rid, eff_reg = src_sid, src_rid, f_reg
                        eff_mat = src_mat
                    else:
                        eff_sid, eff_rid, eff_reg = sid, rid, reg
                        eff_mat = fallback_mat_idx if (fallback_mat_idx is not None and rid > 0) else src_mat
                        if fallback_mat_idx is not None and rid > 0:
                            used_fallback_mat = True

                    # Determine strip length vs strip width from region tile_mode & span
                    span_u, span_v = info["span_u"], info["span_v"]
                    tile_mode = eff_reg.get("tile_mode", "TILE_U") if eff_reg else "TILE_U"
                    if tile_mode == "TILE_V":
                        strip_len, strip_w = span_v, span_u
                    elif tile_mode == "TILE_U":
                        strip_len, strip_w = span_u, span_v
                    else:
                        strip_len, strip_w = (span_u, span_v) if span_u >= span_v else (span_v, span_u)

                    use_w = float(width_m) if (width_m is not None and float(width_m) > 1e-4) else strip_w
                    period_m = _resolve_region_period(eff_reg)
                    if radius_m is not None and float(radius_m) > 1e-4:
                        rec = compute_circular_ring_recipe(
                            float(radius_m),
                            use_w,
                            segments=segments,
                            angle_deg=angle_deg,
                            radius_mode="MID",
                            snap_to_period=False,
                            period_m=period_m,
                            flip_normal=flip_normal,
                        )
                    else:
                        rec = compute_ring_from_strip_params(
                            strip_len,
                            use_w,
                            segments=segments,
                            angle_deg=angle_deg,
                            snap_to_period=snap_to_period,
                            period_m=period_m,
                            flip_normal=flip_normal,
                        )

                    # Place ring centered on the original strip's center and aligned to its plane
                    u_mid = 0.5 * (info["u_min"] + info["u_max"])
                    v_mid = 0.5 * (info["v_min"] + info["v_max"])
                    # Reconstruct world center on strip plane
                    ref_p = info["pts_w"][0]
                    n_vec = info["normal"]
                    au = info["axis_u_w"]
                    av = info["axis_v_w"]
                    plane_off = ref_p.dot(n_vec)
                    center = au * u_mid + av * v_mid + n_vec * plane_off
                    tu, tv, _n = build_ortho_basis(tuple(n_vec), hint_u=tuple(au))
                    tu_v, tv_v = Vector(tu), Vector(tv)

                    # Delete original strip faces & orphaned verts/edges
                    old_verts = list(info["all_verts"])
                    bmesh.ops.delete(bm, geom=list(island), context="FACES_ONLY")
                    orphan_edges = [e for e in list(bm.edges) if e.is_valid and not e.link_faces]
                    if orphan_edges:
                        bmesh.ops.delete(bm, geom=orphan_edges, context="EDGES")
                    orphan_verts = [v for v in old_verts if v.is_valid and not v.link_edges]
                    if orphan_verts:
                        bmesh.ops.delete(bm, geom=orphan_verts, context="VERTS")

                    bm_verts = [bm.verts.new(mw_inv @ (center + tu_v * x + tv_v * y)) for x, y in rec["verts_2d"]]
                    for f_ids in rec["faces"]:
                        nf = bm.faces.new([bm_verts[idx] for idx in f_ids])
                        nf[bevel_layer] = BEVEL_KIND_RING
                        nf[zone_layer] = next_zone
                        nf.smooth = src_smooth
                        if eff_rid > 0:
                            nf[sheet_layer] = eff_sid
                            nf[region_layer] = eff_rid
                            nf[orient_layer] = src_orient & 12
                            if src_uv_key and not uv_layer_name:
                                nf[uv_key_layer] = src_uv_key
                            if eff_mat is not None:
                                nf.material_index = eff_mat
                        new_faces.append(nf)
                    next_zone += 1
                    last_rec = rec

            elif sel_edges:
                # Context 2: Selected closed circular edge loop -> concentric ring extension
                raw_chains, err = _extract_ordered_edge_chains(sel_edges)
                if err:
                    return {"ok": False, "error": err}
                closed_chains = [(vs, closed) for vs, closed in raw_chains if closed and len(vs) >= 6]
                if not closed_chains:
                    return {"ok": False, "error": "请选中平面条带面片，或选中一条闭合圆形边环来续接同心圆环"}

                op_mode = "CONCENTRIC_EXTEND"
                for verts, _is_closed in closed_chains:
                    pts = [tuple(mw @ v.co) for v in verts]
                    fit = fit_circle_from_loop_points(pts)
                    # Determine natural plane normal from adjacent faces if any
                    vset = set(verts)
                    adj_faces = {
                        f for e in sel_edges
                        if e.verts[0] in vset and e.verts[1] in vset
                        for f in e.link_faces if f.is_valid
                    }
                    if adj_faces:
                        nsum = sum((metric_face_normal(af, mw) for af in adj_faces), Vector((0.0, 0.0, 0.0)))
                        plane_n = nsum.normalized() if nsum.length > 1e-6 else Vector(fit["normal"])
                    else:
                        plane_n = Vector(fit["normal"])

                    # Auto-detect whether this loop is an inner hole or outer rim of adjacent faces
                    side = str(extend_side or "AUTO").upper()
                    if side == "AUTO":
                        if adj_faces:
                            adj_other = [v for f in adj_faces for v in f.verts if v not in vset]
                            if adj_other:
                                c_vec = Vector(fit["center"])
                                avg_other_r = sum(((mw @ v.co) - c_vec).length for v in adj_other) / float(len(adj_other))
                                side = "INWARD" if avg_other_r > fit["radius_m"] else "OUTWARD"
                            else:
                                side = "OUTWARD"
                        else:
                            side = "OUTWARD"

                    r_mode = "OUTER" if side == "INWARD" else "INNER"
                    use_segs = max(6, int(fit.get("corner_count", len(verts))))
                    rec = compute_circular_ring_recipe(
                        fit["radius_m"],
                        eff_width_fallback,
                        segments=use_segs,
                        angle_deg=angle_deg,
                        radius_mode=r_mode,
                        snap_to_period=False,
                        flip_normal=flip_normal,
                    )
                    c_vec = Vector(fit["center"])
                    hint_u = Vector(fit["first_corner"]) - c_vec
                    tu, tv, _n = build_ortho_basis(tuple(plane_n), hint_u=tuple(hint_u))
                    tu_v, tv_v = Vector(tu), Vector(tv)

                    bm_verts = [bm.verts.new(mw_inv @ (c_vec + tu_v * x + tv_v * y)) for x, y in rec["verts_2d"]]
                    for f_ids in rec["faces"]:
                        nf = bm.faces.new([bm_verts[idx] for idx in f_ids])
                        nf[bevel_layer] = BEVEL_KIND_RING
                        nf[zone_layer] = next_zone
                        if rid > 0:
                            nf[sheet_layer] = sid
                            nf[region_layer] = rid
                            if fallback_mat_idx is not None:
                                nf.material_index = fallback_mat_idx
                                used_fallback_mat = True
                        new_faces.append(nf)
                    next_zone += 1
                    last_rec = rec
            else:
                # Context 3: Edit Mode with empty selection -> create new ring at 3D cursor
                period_m = _resolve_region_period(reg)
                use_r = float(radius_m) if (radius_m is not None and float(radius_m) > 1e-4) else max(
                    eff_width_fallback * 1.5,
                    (period_m / (2.0 * math.pi)) if period_m else 0.75,
                )
                rec = compute_circular_ring_recipe(
                    use_r,
                    eff_width_fallback,
                    segments=segments,
                    angle_deg=angle_deg,
                    radius_mode="MID",
                    snap_to_period=snap_to_period and (radius_m is None),
                    period_m=period_m,
                    flip_normal=flip_normal,
                )
                cursor = context.scene.cursor.location.copy()
                bm_verts = [bm.verts.new(mw_inv @ Vector((cursor.x + x, cursor.y + y, cursor.z))) for x, y in rec["verts_2d"]]
                for f_ids in rec["faces"]:
                    nf = bm.faces.new([bm_verts[idx] for idx in f_ids])
                    nf[bevel_layer] = BEVEL_KIND_RING
                    nf[zone_layer] = next_zone
                    if rid > 0:
                        nf[sheet_layer] = sid
                        nf[region_layer] = rid
                        if fallback_mat_idx is not None:
                            nf.material_index = fallback_mat_idx
                            used_fallback_mat = True
                    new_faces.append(nf)
                next_zone += 1
                last_rec = rec

            bm.normal_update()
            mapped = 0
            warnings = []
            assigned = [f for f in new_faces if f.is_valid and int(f[region_layer]) > 0]
            if layout is not None and assigned:
                rep = stage_sync(
                    obj,
                    bm,
                    layout,
                    assigned,
                    remainder_mode="STRICT_CROP",
                    repeat_mode=repeat_mode,
                    anchor_mode=anchor_mode,
                    uv_layer_name=uv_layer_name,
                    strip_scale_mode=strip_scale_mode,
                    keep_uv_in_01=keep_uv_in_01,
                    dissolve=False,
                    allow_cuts=True,
                    resize_mode="NONE",
                    sheet_layouts=sheets,
                )
                mapped = int(rep.get("mapped_faces", 0))
                warnings = list(rep.get("warnings", []))

            final_faces = [f for f in bm.faces if f.is_valid and start_zone <= int(f[zone_layer]) < next_zone]
            verify_post_build_integrity(bm, prev_triple, final_faces, layers, layout, uv_layer_name=uv_layer_name)
            select_modeling_result(bm, "FACE", final_faces or new_faces)
            _commit_modeling(obj, bm, img, uv_layer_name, fallback_mat_idx if used_fallback_mat else None)
            return {
                "ok": True,
                "mode": op_mode,
                "object_name": obj.name,
                "face_count": len(final_faces or new_faces),
                "inner_radius_m": round(last_rec["inner_radius_m"], 6),
                "mid_radius_m": round(last_rec["mid_radius_m"], 6),
                "outer_radius_m": round(last_rec["outer_radius_m"], 6),
                "width_m": round(last_rec["width_m"], 6),
                "segments": last_rec["segments"],
                "mapped_faces": mapped,
                "mapped_uv": bool(layout is not None and mapped > 0),
                "warnings": warnings,
            }
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


def build_circular_disc(
    context,
    obj,
    layout,
    *,
    segments=32,
    radius_m=None,
    flip_normal=False,
    region_id=0,
    image=None,
    uv_layer_name="",
    repeat_mode="REPEAT",
    anchor_mode="START",
    strip_scale_mode="KEEP_ASPECT",
    keep_uv_in_01=True,
    auto_assign_material=True,
):
    """
    Create or convert a pure-quad circular disc (`BEVEL_KIND_DISC = 6`):
      1) Edit Mode + selected standalone face(s) -> convert in-place to inscribed pure-quad disc.
      2) Edit Mode + selected closed circular edge loop -> fill with flush pure-quad disc.
      3) Object Mode or Edit Mode with empty selection -> create a fresh disc at 3D cursor.
    """
    from .quad_slicer import stage_sync

    sheets = build_sheet_layout_map()
    img, sid, reg = _resolve_sheet_and_region(layout, region_id, image=image) if layout else (image, 0, None)
    rid = int(reg["id"]) if reg else 0
    if reg:
        pw, ph = reg.get("physical_size_m", [1.0, 1.0])
        default_radius = max(0.05, 0.5 * min(float(pw), float(ph)))
    else:
        default_radius = 0.5

    is_edit = obj is not None and obj.type == "MESH" and obj.mode == "EDIT"

    if not is_edit:
        use_r = float(radius_m) if (radius_m is not None and float(radius_m) > 1e-4) else default_radius
        rec = compute_quad_disc_recipe(use_r, segments=segments, flip_normal=flip_normal)
        cursor = context.scene.cursor.location.copy()
        verts_3d = [(cursor.x + x, cursor.y + y, cursor.z) for x, y in rec["verts_2d"]]
        try:
            new_obj, mapped, warns = _create_mesh_object_from_recipe(
                context,
                "TSS_TrimDisc",
                verts_3d,
                rec["faces"],
                BEVEL_KIND_DISC,
                layout,
                rid,
                sid,
                img,
                uv_layer_name=uv_layer_name,
                repeat_mode=repeat_mode,
                anchor_mode=anchor_mode,
                strip_scale_mode=strip_scale_mode,
                keep_uv_in_01=keep_uv_in_01,
                auto_assign_material=auto_assign_material,
            )
        except (ValueError, RuntimeError) as exc:
            return {"ok": False, "error": str(exc)}
        return {
            "ok": True,
            "mode": "CREATE_OBJECT",
            "object_name": new_obj.name,
            "face_count": len(rec["faces"]),
            "radius_m": round(rec["radius_m"], 6),
            "diameter_m": round(rec["diameter_m"], 6),
            "segments": rec["segments"],
            "mapped_faces": mapped,
            "mapped_uv": bool(layout is not None and mapped > 0),
            "warnings": warns,
        }

    mw, mw_inv, mat_err = check_non_singular_metric_matrix(obj, "生成圆形面片")
    if mat_err:
        return {"ok": False, "error": mat_err}
    fallback_mat_idx = _planned_material_slot(obj, img, uv_layer_name, auto_assign_material and rid > 0)

    try:
        with draft(obj) as bm:
            layers = ensure_bmesh_layers(bm)
            prev_triple = count_non_manifold_edges(bm)
            sheet_layer = layers[ATTR_FACE_SHEET_ID]
            region_layer = layers[ATTR_FACE_REGION_ID]
            orient_layer = layers[ATTR_FACE_ORIENT]
            zone_layer = layers[ATTR_FACE_ZONE]
            bevel_layer = layers[ATTR_FACE_BEVEL]
            uv_key_layer = layers[ATTR_FACE_UV]

            sel_faces = [f for f in bm.faces if f.select and not f.hide]
            sel_edges = [e for e in bm.edges if e.select and not e.hide]
            next_zone = max((int(f[zone_layer]) for f in bm.faces), default=0) + 1
            start_zone = next_zone
            used_fallback_mat = False
            new_faces = []
            last_rec = None
            op_mode = "CREATE_IN_EDIT"

            if sel_faces:
                # Context 1: Convert selected standalone planar face island(s) into pure-quad circular disc(s)
                lay_err = validate_faces_layouts(sel_faces, layers, layout, sheets)
                if lay_err:
                    return {"ok": False, "error": lay_err}
                islands = split_face_islands(sel_faces, by_verts=True)
                op_mode = "FACE_TO_DISC"
                for island in islands:
                    # Reject if welded to unselected faces so we don't rip open surrounding topology
                    iset = set(island)
                    if any(any(lf not in iset for lf in e.link_faces) for f in island for e in f.edges):
                        return {
                            "ok": False,
                            "error": "选中面片与未选中面焊接在一起，请先分离为独立面片再转为圆形面片",
                        }
                    planarity = analyze_island_planarity(island, mw, normal_dot_tol=0.98, plane_dist_tol_m=1e-3)
                    if not planarity["is_planar"]:
                        return {"ok": False, "error": "仅支持将平坦独立面片转换为圆形面片"}

                    src_f = next((f for f in island if int(f[region_layer]) > 0), island[0])
                    src_sid = int(src_f[sheet_layer])
                    src_rid = int(src_f[region_layer])
                    src_orient = int(src_f[orient_layer])
                    src_uv_key = int(src_f[uv_key_layer])
                    src_mat = int(src_f.material_index)
                    src_smooth = bool(src_f.smooth)

                    if src_rid > 0 and layout is not None:
                        eff_sid, eff_rid, eff_mat = src_sid, src_rid, src_mat
                    else:
                        eff_sid, eff_rid = sid, rid
                        eff_mat = fallback_mat_idx if (fallback_mat_idx is not None and rid > 0) else src_mat
                        if fallback_mat_idx is not None and rid > 0:
                            used_fallback_mat = True

                    # Compute planar bounding box for inscribed radius and exact center
                    n_vec = planarity["normal"]
                    # Pick edge direction from first face as hint_u for clean alignment
                    e0 = src_f.edges[0]
                    hint_u = (mw @ e0.verts[1].co) - (mw @ e0.verts[0].co)
                    tu, tv, _n = build_ortho_basis(tuple(n_vec), hint_u=tuple(hint_u))
                    tu_v, tv_v = Vector(tu), Vector(tv)

                    all_verts = list({v for f in island for v in f.verts})
                    pts_w = [mw @ v.co for v in all_verts]
                    u_vals = [p.dot(tu_v) for p in pts_w]
                    v_vals = [p.dot(tv_v) for p in pts_w]
                    span_u = max(u_vals) - min(u_vals)
                    span_v = max(v_vals) - min(v_vals)
                    inscribed_r = 0.5 * min(span_u, span_v)
                    if inscribed_r < 1e-4:
                        return {"ok": False, "error": "选中面片尺寸退化，无法转为圆形面片"}

                    use_r = float(radius_m) if (radius_m is not None and float(radius_m) > 1e-4) else inscribed_r
                    rec = compute_quad_disc_recipe(use_r, segments=segments, flip_normal=flip_normal)

                    u_mid = 0.5 * (min(u_vals) + max(u_vals))
                    v_mid = 0.5 * (min(v_vals) + max(v_vals))
                    center = tu_v * u_mid + tv_v * v_mid + n_vec * planarity["plane_offset"]

                    bmesh.ops.delete(bm, geom=list(island), context="FACES_ONLY")
                    orphan_edges = [e for e in list(bm.edges) if e.is_valid and not e.link_faces]
                    if orphan_edges:
                        bmesh.ops.delete(bm, geom=orphan_edges, context="EDGES")
                    orphan_verts = [v for v in all_verts if v.is_valid and not v.link_edges]
                    if orphan_verts:
                        bmesh.ops.delete(bm, geom=orphan_verts, context="VERTS")

                    bm_verts = [bm.verts.new(mw_inv @ (center + tu_v * x + tv_v * y)) for x, y in rec["verts_2d"]]
                    for f_ids in rec["faces"]:
                        nf = bm.faces.new([bm_verts[idx] for idx in f_ids])
                        nf[bevel_layer] = BEVEL_KIND_DISC
                        nf[zone_layer] = next_zone
                        nf.smooth = src_smooth
                        if eff_rid > 0:
                            nf[sheet_layer] = eff_sid
                            nf[region_layer] = eff_rid
                            nf[orient_layer] = src_orient
                            if src_uv_key and not uv_layer_name:
                                nf[uv_key_layer] = src_uv_key
                            if eff_mat is not None:
                                nf.material_index = eff_mat
                        new_faces.append(nf)
                    next_zone += 1
                    last_rec = rec

            elif sel_edges:
                # Context 2: Selected closed circular edge loop -> fill with flush pure-quad disc
                raw_chains, err = _extract_ordered_edge_chains(sel_edges)
                if err:
                    return {"ok": False, "error": err}
                closed_chains = [(vs, closed) for vs, closed in raw_chains if closed and len(vs) >= 6]
                if not closed_chains:
                    return {"ok": False, "error": "请选中独立平面面片，或选中一条闭合圆形边环来生成圆形面片"}

                op_mode = "FILL_LOOP_DISC"
                for verts, _is_closed in closed_chains:
                    pts = [tuple(mw @ v.co) for v in verts]
                    fit = fit_circle_from_loop_points(pts)
                    vset = set(verts)
                    adj_faces = {
                        f for e in sel_edges
                        if e.verts[0] in vset and e.verts[1] in vset
                        for f in e.link_faces if f.is_valid
                    }
                    if adj_faces:
                        nsum = sum((metric_face_normal(af, mw) for af in adj_faces), Vector((0.0, 0.0, 0.0)))
                        plane_n = nsum.normalized() if nsum.length > 1e-6 else Vector(fit["normal"])
                    else:
                        plane_n = Vector(fit["normal"])

                    use_r = float(radius_m) if (radius_m is not None and float(radius_m) > 1e-4) else fit["radius_m"]
                    use_segs = len(verts) if len(verts) % 2 == 0 and len(verts) >= 8 else segments
                    rec = compute_quad_disc_recipe(use_r, segments=use_segs, flip_normal=flip_normal)
                    c_vec = Vector(fit["center"])
                    hint_u = (mw @ verts[0].co) - c_vec
                    tu, tv, _n = build_ortho_basis(tuple(plane_n), hint_u=tuple(hint_u))
                    tu_v, tv_v = Vector(tu), Vector(tv)

                    bm_verts = [bm.verts.new(mw_inv @ (c_vec + tu_v * x + tv_v * y)) for x, y in rec["verts_2d"]]
                    for f_ids in rec["faces"]:
                        nf = bm.faces.new([bm_verts[idx] for idx in f_ids])
                        nf[bevel_layer] = BEVEL_KIND_DISC
                        nf[zone_layer] = next_zone
                        if rid > 0:
                            nf[sheet_layer] = sid
                            nf[region_layer] = rid
                            if fallback_mat_idx is not None:
                                nf.material_index = fallback_mat_idx
                                used_fallback_mat = True
                        new_faces.append(nf)
                    next_zone += 1
                    last_rec = rec
            else:
                # Context 3: Edit Mode with empty selection -> create new disc at 3D cursor
                use_r = float(radius_m) if (radius_m is not None and float(radius_m) > 1e-4) else default_radius
                rec = compute_quad_disc_recipe(use_r, segments=segments, flip_normal=flip_normal)
                cursor = context.scene.cursor.location.copy()
                bm_verts = [bm.verts.new(mw_inv @ Vector((cursor.x + x, cursor.y + y, cursor.z))) for x, y in rec["verts_2d"]]
                for f_ids in rec["faces"]:
                    nf = bm.faces.new([bm_verts[idx] for idx in f_ids])
                    nf[bevel_layer] = BEVEL_KIND_DISC
                    nf[zone_layer] = next_zone
                    if rid > 0:
                        nf[sheet_layer] = sid
                        nf[region_layer] = rid
                        if fallback_mat_idx is not None:
                            nf.material_index = fallback_mat_idx
                            used_fallback_mat = True
                    new_faces.append(nf)
                next_zone += 1
                last_rec = rec

            bm.normal_update()
            mapped = 0
            warnings = []
            assigned = [f for f in new_faces if f.is_valid and int(f[region_layer]) > 0]
            if layout is not None and assigned:
                rep = stage_sync(
                    obj,
                    bm,
                    layout,
                    assigned,
                    remainder_mode="STRICT_CROP",
                    repeat_mode=repeat_mode,
                    anchor_mode=anchor_mode,
                    uv_layer_name=uv_layer_name,
                    strip_scale_mode=strip_scale_mode,
                    keep_uv_in_01=keep_uv_in_01,
                    dissolve=False,
                    allow_cuts=False,
                    resize_mode="NONE",
                    sheet_layouts=sheets,
                )
                mapped = int(rep.get("mapped_faces", 0))
                warnings = list(rep.get("warnings", []))

            final_faces = [f for f in bm.faces if f.is_valid and start_zone <= int(f[zone_layer]) < next_zone]
            verify_post_build_integrity(bm, prev_triple, final_faces, layers, layout, uv_layer_name=uv_layer_name)
            select_modeling_result(bm, "FACE", final_faces or new_faces)
            _commit_modeling(obj, bm, img, uv_layer_name, fallback_mat_idx if used_fallback_mat else None)
            return {
                "ok": True,
                "mode": op_mode,
                "object_name": obj.name,
                "face_count": len(final_faces or new_faces),
                "radius_m": round(last_rec["radius_m"], 6),
                "diameter_m": round(last_rec["diameter_m"], 6),
                "segments": last_rec["segments"],
                "mapped_faces": mapped,
                "mapped_uv": bool(layout is not None and mapped > 0),
                "warnings": warnings,
            }
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


def _classify_circular_island(island, mw, bevel_layer):
    """
    Analyze a face island and classify it as either:
      - `kind == "RING"`: planar circular annulus (2 concentric boundary loops -> inner & outer radius)
      - `kind == "DISC"`: planar circular disc (1 circular boundary loop -> outer radius)
      - `None`: not a recognizable circular ring or disc.
    """
    if not island:
        return None
    iset = set(island)
    loops = extract_island_boundary_loops(iset)
    if not loops:
        return None

    bevel_vals = {int(f[bevel_layer]) for f in island} if bevel_layer is not None else set()
    nsum = sum((metric_face_normal(f, mw) for f in island), Vector((0.0, 0.0, 0.0)))
    face_n = nsum.normalized() if nsum.length > 1e-6 else Vector((0.0, 0.0, 1.0))

    if len(loops) == 2:
        fits = []
        for l_verts, _l_edges in loops:
            if len(l_verts) < 6:
                return None
            try:
                fits.append(fit_circle_from_loop_points([tuple(mw @ v.co) for v in l_verts]))
            except ValueError:
                return None
        fits.sort(key=lambda d: d["radius_m"])
        inner_fit, outer_fit = fits[0], fits[1]
        if outer_fit["radius_m"] - inner_fit["radius_m"] <= 1e-4:
            return None
        c_in = Vector(inner_fit["center"])
        c_out = Vector(outer_fit["center"])
        if (c_out - c_in).length > max(0.02, 0.15 * outer_fit["radius_m"]):
            return None
        if BEVEL_KIND_RING not in bevel_vals and (
            inner_fit["max_rel_dev"] > 0.10 or outer_fit["max_rel_dev"] > 0.10
        ):
            return None
        return {
            "kind": "RING",
            "faces": list(island),
            "verts": list({v for f in island for v in f.verts}),
            "center": 0.5 * (c_in + c_out),
            "normal": face_n,
            "inner_radius_m": inner_fit["radius_m"],
            "outer_radius_m": outer_fit["radius_m"],
            "width_m": outer_fit["radius_m"] - inner_fit["radius_m"],
        }

    if len(loops) == 1:
        l_verts, _l_edges = loops[0]
        if len(l_verts) < 6:
            return None
        try:
            fit = fit_circle_from_loop_points([tuple(mw @ v.co) for v in l_verts])
        except ValueError:
            return None
        if BEVEL_KIND_DISC not in bevel_vals and fit["max_rel_dev"] > 0.10:
            return None
        return {
            "kind": "DISC",
            "faces": list(island),
            "verts": list({v for f in island for v in f.verts}),
            "center": Vector(fit["center"]),
            "normal": face_n,
            "radius_m": fit["radius_m"],
        }

    return None


def _align_normal_quat(src_normal, dst_normal):
    """Return minimal rotation Quaternion aligning `src_normal` to `dst_normal`."""
    sn = src_normal.normalized()
    dn = dst_normal.normalized()
    dot = max(-1.0, min(1.0, sn.dot(dn)))
    if dot > 1.0 - 1e-6:
        return Quaternion((1.0, 0.0, 0.0, 0.0))
    if dot < -1.0 + 1e-6:
        # 180-degree flip around an arbitrary orthogonal in-plane axis
        axis = Vector((1.0, 0.0, 0.0)) if abs(sn.x) < 0.9 else Vector((0.0, 1.0, 0.0))
        axis = (axis - sn * axis.dot(sn)).normalized()
        return Quaternion(axis, math.pi)
    return sn.rotation_difference(dn)


def match_ring_and_disc(
    context,
    objs,
    layout,
    *,
    direction="DISC_TO_RING",
    align_plane=True,
    uv_layer_name="",
    repeat_mode="REPEAT",
    anchor_mode="START",
    strip_scale_mode="KEEP_ASPECT",
    keep_uv_in_01=True,
):
    """
    Bidirectionally match a circular Trim ring A and a circular disc B:
      - `direction == "DISC_TO_RING"` (圆片 B -> 圆环 A):
          Keep Ring A and its 2-way tiling UV 100% untouched. Move & scale Disc B to match
          Ring A's exact inner diameter, then re-sync Disc B's UV to exact pixel density.
      - `direction == "RING_TO_DISC"` (圆环 A -> 圆片 B):
          Keep Disc B's geometry untouched. Move Ring A to Disc B's center and adjust Ring A's
          inner radius to Disc B's exact outer radius while preserving Ring A's physical width,
          then re-sync Ring A's 2-way tiling UV and confirm Disc B's pixel-density UV.

    Supports BOTH:
      - Single mesh object containing Ring A + Disc B islands (Edit Mode or Object Mode)
      - Two separate mesh objects (Ring A object + Disc B object, Object Mode or Multi-Edit Mode).
    """
    from .quad_slicer import stage_sync

    dir_mode = str(direction or "DISC_TO_RING").upper()
    if dir_mode not in ("DISC_TO_RING", "RING_TO_DISC"):
        return {"ok": False, "error": f"不支持的匹配方向: {direction}"}

    mesh_objs = [ob for ob in (objs or ()) if ob is not None and ob.type == "MESH"]
    if not mesh_objs:
        return {"ok": False, "error": "请先选中包含圆环与圆形面片的网格物体"}
    if len(mesh_objs) > 2:
        return {"ok": False, "error": "一次仅支持匹配 1 个圆环与 1 个圆形面片（请最多选中 2 个网格物体）"}

    sheets = build_sheet_layout_map()
    matrices = {}
    for ob in mesh_objs:
        mw, mw_inv, mat_err = check_non_singular_metric_matrix(ob, "匹配环圆")
        if mat_err:
            return {"ok": False, "error": mat_err}
        matrices[ob] = (mw, mw_inv)

    # Open drafts for the 1 or 2 participating objects
    drafts = []
    try:
        bm_by_obj = {}
        layers_by_obj = {}
        prev_triple_by_obj = {}
        for ob in mesh_objs:
            ctx_mgr = draft(ob)
            bm = ctx_mgr.__enter__()
            drafts.append((ctx_mgr, ob, bm))
            bm_by_obj[ob] = bm
            layers_by_obj[ob] = ensure_bmesh_layers(bm)
            prev_triple_by_obj[ob] = count_non_manifold_edges(bm)

        # Collect candidate rings and discs across all participating objects
        rings = []
        discs = []
        for ob in mesh_objs:
            bm = bm_by_obj[ob]
            layers = layers_by_obj[ob]
            mw = matrices[ob][0]
            all_islands = split_face_islands(list(bm.faces), by_verts=False)
            if ob.mode == "EDIT":
                selected_islands = [isl for isl in all_islands if any(f.select for f in isl)]
                # If user selected nothing in single-object mode, or selected nothing in one of 2 objects,
                # inspect all islands in that object for frictionless 1-click matching.
                candidate_islands = selected_islands if selected_islands else all_islands
            else:
                candidate_islands = all_islands

            for isl in candidate_islands:
                info = _classify_circular_island(isl, mw, layers[ATTR_FACE_BEVEL])
                if info is None:
                    continue
                info["obj"] = ob
                if info["kind"] == "RING":
                    rings.append(info)
                else:
                    discs.append(info)

        if len(rings) != 1 or len(discs) != 1:
            return {
                "ok": False,
                "error": (
                    f"需要恰好 1 个圆环与 1 个圆形面片（当前识别到圆环 {len(rings)} 个、圆形面片 {len(discs)} 个），"
                    "请同时选中两者后重试"
                ),
            }

        ring = rings[0]
        disc = discs[0]
        ring_obj = ring["obj"]
        disc_obj = disc["obj"]
        ring_mw, ring_inv = matrices[ring_obj]
        disc_mw, disc_inv = matrices[disc_obj]

        warnings = []
        modified_objs = []
        mapped_faces = 0

        if dir_mode == "DISC_TO_RING":
            # Move & scale Disc B to match Ring A's exact inner diameter; Ring A stays 100% untouched!
            target_r = ring["inner_radius_m"]
            scale_factor = target_r / max(disc["radius_m"], 1e-6)
            rot_q = _align_normal_quat(disc["normal"], ring["normal"]) if align_plane else Quaternion((1, 0, 0, 0))
            target_n = ring["normal"] if align_plane else disc["normal"]
            target_c = ring["center"] if align_plane else disc["center"]

            for v in disc["verts"]:
                p_w = disc_mw @ v.co
                rel = rot_q @ (p_w - disc["center"])
                rel_n = target_n * rel.dot(target_n)
                rel_plane = rel - rel_n
                new_p_w = target_c + rel_plane * scale_factor + rel_n
                v.co = disc_inv @ new_p_w

            disc_bm = bm_by_obj[disc_obj]
            disc_layers = layers_by_obj[disc_obj]
            for f in disc["faces"]:
                f[disc_layers[ATTR_FACE_BEVEL]] = BEVEL_KIND_DISC
            disc_bm.normal_update()

            assigned_disc = [f for f in disc["faces"] if f.is_valid and int(f[disc_layers[ATTR_FACE_REGION_ID]]) > 0]
            if layout is not None and assigned_disc:
                lay_err = validate_faces_layouts(assigned_disc, disc_layers, layout, sheets)
                if lay_err:
                    return {"ok": False, "error": lay_err}
                rep = stage_sync(
                    disc_obj,
                    disc_bm,
                    layout,
                    assigned_disc,
                    remainder_mode="STRICT_CROP",
                    repeat_mode=repeat_mode,
                    anchor_mode=anchor_mode,
                    uv_layer_name=uv_layer_name,
                    strip_scale_mode=strip_scale_mode,
                    keep_uv_in_01=keep_uv_in_01,
                    dissolve=False,
                    allow_cuts=False,
                    resize_mode="NONE",
                    sheet_layouts=sheets,
                )
                mapped_faces = int(rep.get("mapped_faces", 0))
                warnings.extend(rep.get("warnings", []))

            verify_post_build_integrity(
                disc_bm, prev_triple_by_obj[disc_obj], assigned_disc, disc_layers, layout, uv_layer_name=uv_layer_name
            )
            modified_objs.append((disc_obj, disc_bm, ()))
            final_radius = target_r
        else:
            # RING_TO_DISC: Dissolve old collinear radial autocuts first so radial resizing moves only
            # true circle vertices cleanly without kinking mid-chord split points.
            ring_bm = bm_by_obj[ring_obj]
            ring_layers = layers_by_obj[ring_obj]
            _rem_r, merged_r = _dissolve_collinear_ring_autocuts(
                ring_bm, set(ring["faces"]), ring_layers[ATTR_EDGE_AUTOCUT], ring_mw
            )
            ring_faces_live = [f for f in ring["faces"] if f.is_valid]
            r_seen = set(ring_faces_live)
            for mf in merged_r:
                if mf not in r_seen:
                    mf[ring_layers[ATTR_FACE_BEVEL]] = BEVEL_KIND_RING
                    ring_faces_live.append(mf)
                    r_seen.add(mf)
            ring_verts_live = list({v for f in ring_faces_live for v in f.verts})

            target_inner_r = disc["radius_m"]
            orig_inner_r = ring["inner_radius_m"]
            rot_q = _align_normal_quat(ring["normal"], disc["normal"]) if align_plane else Quaternion((1, 0, 0, 0))
            target_n = disc["normal"] if align_plane else ring["normal"]
            target_c = disc["center"] if align_plane else ring["center"]

            for v in ring_verts_live:
                p_w = ring_mw @ v.co
                rel = rot_q @ (p_w - ring["center"])
                rel_n = target_n * rel.dot(target_n)
                radial = rel - rel_n
                r_old = radial.length
                if r_old < 1e-7:
                    continue
                r_new = max(1e-4, target_inner_r + (r_old - orig_inner_r))
                new_p_w = target_c + radial.normalized() * r_new + rel_n
                v.co = ring_inv @ new_p_w

            for f in ring_faces_live:
                f[ring_layers[ATTR_FACE_BEVEL]] = BEVEL_KIND_RING
            ring_bm.normal_update()

            assigned_ring = [f for f in ring_faces_live if f.is_valid and int(f[ring_layers[ATTR_FACE_REGION_ID]]) > 0]
            if layout is not None and assigned_ring:
                lay_err = validate_faces_layouts(assigned_ring, ring_layers, layout, sheets)
                if lay_err:
                    return {"ok": False, "error": lay_err}
                rep_r = stage_sync(
                    ring_obj,
                    ring_bm,
                    layout,
                    assigned_ring,
                    remainder_mode="STRICT_CROP",
                    repeat_mode=repeat_mode,
                    anchor_mode=anchor_mode,
                    uv_layer_name=uv_layer_name,
                    strip_scale_mode=strip_scale_mode,
                    keep_uv_in_01=keep_uv_in_01,
                    dissolve=True,
                    allow_cuts=True,
                    resize_mode="NONE",
                    sheet_layouts=sheets,
                )
                mapped_faces += int(rep_r.get("mapped_faces", 0))
                warnings.extend(rep_r.get("warnings", []))

            # Also confirm Disc B's pixel-density UV matches its final radius
            disc_bm = bm_by_obj[disc_obj]
            disc_layers = layers_by_obj[disc_obj]
            for f in disc["faces"]:
                if f.is_valid:
                    f[disc_layers[ATTR_FACE_BEVEL]] = BEVEL_KIND_DISC
            assigned_disc = [f for f in disc["faces"] if f.is_valid and int(f[disc_layers[ATTR_FACE_REGION_ID]]) > 0]
            if layout is not None and assigned_disc:
                lay_err = validate_faces_layouts(assigned_disc, disc_layers, layout, sheets)
                if lay_err:
                    return {"ok": False, "error": lay_err}
                rep_d = stage_sync(
                    disc_obj,
                    disc_bm,
                    layout,
                    assigned_disc,
                    remainder_mode="STRICT_CROP",
                    repeat_mode=repeat_mode,
                    anchor_mode=anchor_mode,
                    uv_layer_name=uv_layer_name,
                    strip_scale_mode=strip_scale_mode,
                    keep_uv_in_01=keep_uv_in_01,
                    dissolve=False,
                    allow_cuts=False,
                    resize_mode="NONE",
                    sheet_layouts=sheets,
                )
                mapped_faces += int(rep_d.get("mapped_faces", 0))
                for w in rep_d.get("warnings", []):
                    if w not in warnings:
                        warnings.append(w)

            verify_post_build_integrity(
                ring_bm, prev_triple_by_obj[ring_obj], [f for f in ring_bm.faces if f.is_valid and int(f[ring_layers[ATTR_FACE_BEVEL]]) == BEVEL_KIND_RING], ring_layers, layout, uv_layer_name=uv_layer_name
            )
            modified_objs.append((ring_obj, ring_bm, ()))
            if disc_obj != ring_obj and assigned_disc:
                verify_post_build_integrity(
                    disc_bm, prev_triple_by_obj[disc_obj], assigned_disc, disc_layers, layout, uv_layer_name=uv_layer_name
                )
                modified_objs.append((disc_obj, disc_bm, ()))
            final_radius = target_inner_r

        commit_group(modified_objs)
        return {
            "ok": True,
            "direction": dir_mode,
            "ring_object": ring_obj.name,
            "disc_object": disc_obj.name,
            "matched_radius_m": round(final_radius, 6),
            "matched_diameter_m": round(2.0 * final_radius, 6),
            "ring_width_m": round(ring["width_m"], 6),
            "mapped_faces": mapped_faces,
            "mapped_uv": bool(layout is not None and mapped_faces > 0),
            "warnings": warnings,
        }
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        for ctx_mgr, _ob, _bm in reversed(drafts):
            ctx_mgr.__exit__(None, None, None)
