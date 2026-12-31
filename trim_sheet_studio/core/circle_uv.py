"""UV synchronization for circular islands. No dependency on modeling operators or stage_sync."""

from dataclasses import dataclass
import math

import bmesh
from mathutils import Matrix, Vector

from ..schema.layout_schema import compute_padded_rect_uv, index_regions_by_id
from ..schema.mesh_attrs import (
    ATTR_EDGE_AUTOCUT,
    ATTR_FACE_BEVEL,
    ATTR_FACE_FIT_MODE,
    ATTR_FACE_ORIENT,
    ATTR_FACE_REGION_ID,
    ATTR_FACE_RIM,
    ATTR_FACE_RING_PERIODS,
    ATTR_FACE_SHEET_ID,
    ATTR_FACE_SYNCED_U,
    ATTR_FACE_SYNCED_V,
    ATTR_FACE_UV,
    ATTR_FACE_ZONE,
    BEVEL_KIND_RING,
    FIT_MODE_TO_INT,
    decode_orient,
)
from ..utils.uv_compat import bound_uv, channel_id, ensure_bmesh_uv_layer
from .circle_math import build_ortho_basis, compute_planar_disc_uvs, fit_circle_from_loop_points
from .layout_service import resolve_layout_for_face
from .modeling_preflight import extract_island_boundary_loops, metric_face_normal
from .period_math import cycle, get_face_cut_period
from .ring_topology import _find_opposite_edge_oriented, get_quad_frame


def ring_period(region, width, scale_mode):
    """Use the same physical period when snapping geometry and mapping UVs."""
    if not region:
        return None
    vertical = region["tile_mode"] == "TILE_V"
    return get_face_cut_period(
        region, "V" if vertical else "U", strip_scale_mode=scale_mode,
        face_len_u=width if vertical else None, face_len_v=None if vertical else width,
    )


@dataclass
class CircleSync:
    """One UV destination and report for all circular islands in a sync draft."""

    bm: bmesh.types.BMesh
    layers: dict
    layout: dict
    sheets: dict
    region_maps: dict
    mw: Matrix
    channels: dict
    fallback: object
    uv_name: str
    prefer_bindings: bool
    keep_uv_in_01: bool
    report: dict


def _circle_islands(sync, targets):
    """Resolve the complete bound island, even if only one face was picked."""
    bm, layers = sync.bm, sync.layers
    bm.faces.index_update()
    bm.verts.index_update()
    kind, zone = layers[ATTR_FACE_BEVEL], layers[ATTR_FACE_ZONE]
    sheet, region, uv_key = layers[ATTR_FACE_SHEET_ID], layers[ATTR_FACE_REGION_ID], layers[ATTR_FACE_UV]
    visited = set()
    for seed in targets:
        if not seed.is_valid or seed in visited:
            continue
        sid, rid = seed[sheet], seed[region]
        binding = (sid, rid, seed[uv_key])
        lay = resolve_layout_for_face(sid, sync.layout, sync.sheets)
        if not lay or lay.get("corrupt") or lay.get("ambiguous"):
            raise ValueError("圆形面绑定的图组无效或存在冲突")
        if id(lay) not in sync.region_maps:
            sync.region_maps[id(lay)] = index_regions_by_id(lay)
        reg = sync.region_maps[id(lay)].get(rid)
        if reg is None:
            raise ValueError(f"圆形面引用的区块 #{rid} 不存在")
        island = [seed]
        visited.add(seed)
        for face in island:
            if len(face.verts) != 4:
                raise ValueError("圆形面岛存在非四边面，已取消同步")
            for edge in face.edges:
                for other in edge.link_faces:
                    if other in visited or other[kind] != seed[kind] or other[zone] != seed[zone]:
                        continue
                    if (other[sheet], other[region], other[uv_key]) != binding:
                        raise ValueError("同一圆形面岛混用多个区块或 UV 通道，请先统一绑定")
                    visited.add(other)
                    island.append(other)
        # Preserve the same seed and phase for full and partial selections.
        island.sort(key=lambda face: face.index)
        uv = _target_uv(sync, island[0])
        yield island, compute_padded_rect_uv(reg, lay["resolution"]), reg, uv


def _target_uv(sync, seed):
    if sync.prefer_bindings and seed[sync.layers[ATTR_FACE_UV]]:
        uv = bound_uv(seed, sync.layers, sync.channels, None)
    else:
        if sync.fallback is None:
            sync.fallback = ensure_bmesh_uv_layer(sync.bm, sync.uv_name)
        uv = sync.fallback if sync.uv_name else bound_uv(seed, sync.layers, sync.channels, sync.fallback)
    if uv is None:
        raise ValueError("圆形面绑定的 UV 通道不存在")
    return uv


def dissolve_ring_autocuts(bm, island_set, autocut_layer, mw):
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

    # Dissolving auto-cuts can recreate every face. Original corner vertices survive,
    # so their order is a stable phase anchor even when no original face survives.
    def corner_key(edge):
        return min(v.index for v in edge.verts)

    internal = {face: _internal_edges(face) for face in island_faces}
    ends = [face for face, edges in internal.items() if len(edges) == 1]
    if len(ends) == 2:
        closed = False
        seed = min(ends, key=lambda face: min(v.index for v in face.verts))
        next_edge = internal[seed][0]
        va, vb = next_edge.verts
        start_edge, sa, sb = _find_opposite_edge_oriented(seed, next_edge, va, vb)
    elif not ends and len(island_faces) > 1:
        if any(len(edges) != 2 for edges in internal.values()):
            return None, False
        closed = True
        start_edge = min((e for edges in internal.values() for e in edges), key=corner_key)
        seed = min(start_edge.link_faces, key=lambda face: min(
            corner_key(e) for e in internal[face] if e != start_edge
        ))
        sa, sb = start_edge.verts
        opposite, _, _ = _find_opposite_edge_oriented(seed, start_edge, sa, sb)
        if opposite not in internal[seed]:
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


def sync_circular_ring_islands(sync, ring_faces, *, repeat_mode, strip_scale_mode, dissolve, allow_cuts):
    """Fold radial cuts on chords without changing the original ring profile."""
    bm = sync.bm
    layers, mw, report = sync.layers, sync.mw, sync.report
    keep_uv_in_01 = sync.keep_uv_in_01
    orient_layer = layers[ATTR_FACE_ORIENT]
    uv_key_layer = layers[ATTR_FACE_UV]
    mapped_count = 0
    autocut_layer = layers[ATTR_EDGE_AUTOCUT]
    bevel_layer = layers[ATTR_FACE_BEVEL]
    autocut_edges = set()

    for sub_faces, padded_rect, reg, target_uv in _circle_islands(sync, ring_faces):
        sub_set = set(sub_faces)
        if dissolve:
            removed, merged = dissolve_ring_autocuts(bm, sub_set, autocut_layer, mw)
            report["dissolved_old_cuts"] += removed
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

        chain, closed = _trace_ring_quad_chain(sub_faces, mw)
        if not chain:
            raise ValueError("无法识别完整的圆环条带，已取消同步")

        # Resolve UV target layer
        seed_face = chain[0][0]
        uv_cid = channel_id(target_uv.name)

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
            period_m = ring_period(reg, mean_width, strip_scale_mode) or total_arc
            # Geometry snaps the *circumference*, while UV lengths are measured on chords.
            # Correct only rings still at their snapped size, never resize edited geometry.
            repeats = int(seed_face[layers[ATTR_FACE_RING_PERIODS]])
            if closed and repeats > 0:
                half_step = math.pi / len(chain)
                snapped_length = repeats * period_m * math.sin(half_step) / half_step
                if math.isclose(total_arc, snapped_length, rel_tol=1e-5):
                    period_m = total_arc / repeats
            full_span_flag = bool(reg.get("full_span_v" if along_axis == "V" else "full_span_u", False))
            allow_wrap = (not keep_uv_in_01) and (eff_repeat != "MIRROR") and full_span_flag

        # Reuse the shared finite-value and cut-count guard before editing any edges.
        if not allow_wrap and allow_cuts:
            cycle(total_arc, period_m, "STRICT_CROP", "START")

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
                    raise ValueError("圆环边界丢失，无法切分")
                # Split inner and outer chord edges at exact proportional fraction without invalidating ring verts
                _e_in_new, vm_in = bmesh.utils.edge_split(e_in, c_vi0, frac)
                _e_out_new, vm_out = bmesh.utils.edge_split(e_out, c_vo0, frac)
                f_new, split_loop = bmesh.utils.face_split(cur_f, vm_in, vm_out)
                split_e = split_loop.edge if split_loop is not None else bm.edges.get((vm_in, vm_out))
                if split_e is None or f_new is None:
                    raise ValueError("圆环切分失败")
                split_e[autocut_layer] = 1
                autocut_edges.add(split_e)
                report["new_cut_edges"] += 1
                f_left = next((lf for lf in split_e.link_faces if c_vi0 in lf.verts), None)
                f_right = next((lf for lf in split_e.link_faces if c_vi1 in lf.verts and lf != f_left), None)
                if f_left is None or f_right is None:
                    raise ValueError("无法识别切分后的圆环面")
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


def sync_circular_disc_islands(sync, disc_faces):
    """Update planar UVs at the live physical diameter without changing geometry."""
    layers, mw, report = sync.layers, sync.mw, sync.report
    keep_uv_in_01 = sync.keep_uv_in_01
    orient_layer = layers[ATTR_FACE_ORIENT]
    uv_key_layer = layers[ATTR_FACE_UV]
    mapped_count = 0

    for sub_faces, padded_rect, reg, target_uv in _circle_islands(sync, disc_faces):
        sub_set = set(sub_faces)
        loops = extract_island_boundary_loops(sub_set)
        if len(loops) != 1:
            raise ValueError("圆片边界不完整，已取消同步")
        fit = fit_circle_from_loop_points([tuple(mw @ v.co) for v in loops[0][0]])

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
        uv_cid = channel_id(target_uv.name)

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

        if uv_res["clamped"]:
            msg = (
                f"圆形面片直径 {uv_res['diameter_m']:.3g} m 超出区块物理尺寸 "
                f"{uv_res['max_fit_diam_m']:.3g} m，UV 已等比贴合区块防越界"
            )
            if msg not in report["warnings"]:
                report["warnings"].append(msg)

    return mapped_count
