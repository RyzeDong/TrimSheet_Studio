# -*- coding: utf-8 -*-
"""
Low-level 0-Ngon Quad Slicing Primitives.

Strictly lower-level than `placement.py` and `assembly.py` (zero circular imports):
- Connected autocut expansion & O(F) attribute-preserving dissolve
- Legacy single-panel fit-zone recovery & physical panel sizing
- Quad-ring splitting with topology/lock/non-quad safety checks
- Staged UV folding & sync execution on a BMesh draft
"""

import bmesh

from ..schema.mesh_attrs import (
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
)
from ..schema.layout_schema import index_regions_by_id
from ..schema.rules import normalize_resize_mode
from ..utils.uv_compat import ensure_bmesh_uv_layer, channel_id, uv_channels, bound_uv
from .layout_service import build_sheet_layout_map, resolve_layout_for_face
from .period_math import compute_target_panel_size
from .ring_topology import (
    trace_quad_ring,
    sampling_spans,
    get_quad_frame,
    phase,
    breakpoints,
)
from .uv_mapper import map_quad_face_uv
from .transaction import metric_matrix, has_active_links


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


def dissolve_autocut_edges_in_bm(bm, layers, target_faces=None):
    """
    Dissolve internal edges tagged `tss_autocut == 1`, preserving all TSS face attributes
    (region_id, orient, fit_mode) across newly merged faces in O(F) time.
    Returns (dissolved_count, surviving_target_faces_set).
    """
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
    dissolve_edge_set = set()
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
            or f0.material_index != f1.material_index
            or any(
                f0[layers[key]] != f1[layers[key]]
                for key in (ATTR_FACE_ZONE, ATTR_FACE_ORIENT, ATTR_FACE_FIT_MODE, ATTR_FACE_UV)
            )
        ):
            continue
        edges_to_dissolve.append(e)
        dissolve_edge_set.add(e)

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
        attrs = {key: comp[0][layers[key]] for key in (*ALL_FACE_INT_ATTRS, *ALL_FACE_FLOAT_ATTRS)}
        comp_records.append((attrs, in_scope))
        for cf in comp:
            for v in cf.verts:
                vert_to_comps.setdefault(v, set()).add(rec_idx)

    pre_existing_untouched = set(bm.faces) - affected_faces
    count = len(edges_to_dissolve)
    bmesh.ops.dissolve_edges(bm, edges=edges_to_dissolve, use_verts=True, use_face_split=False)

    # Restore TSS attributes on newly merged faces using surviving corner vertices in O(F)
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
            attrs, in_scope = comp_records[best_idx]
            for key, value in attrs.items():
                f[layers[key]] = value
            if in_scope:
                surviving.add(f)

    return count, surviving


def split_ring(ring, cuts_t, layers, structural=False):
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

    result = {}
    # Step 1: Split each ordered edge at cuts_t, collecting split vertices in order [v_1, ..., v_{k-1}]
    edge_split_verts = []
    for edge, v_start, v_end in edges:
        cur_edge = edge
        cur_start = v_start
        prev_t = 0.0
        pts = []
        for t in cuts_t:
            rem = max(1e-6, 1.0 - prev_t)
            local_fac = max(1e-8, min(1.0 - 1e-8, (t - prev_t) / rem))
            new_edge, new_vert = bmesh.utils.edge_split(cur_edge, cur_start, local_fac)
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

        pts_a = edge_split_verts[i]
        pts_b = edge_split_verts[(i + 1) % num_edges] if is_closed else edge_split_verts[i + 1]

        cur_face = orig_face
        segment_faces = []
        for j in range(len(cuts_t)):
            va = pts_a[j]
            vb = pts_b[j]
            nf, nl = bmesh.utils.face_split(cur_face, va, vb)
            ne = nl.edge
            ne[autocut_layer] = int(not structural)
            ne[struct_layer] = int(structural)
            ne[lock_layer] = 0
            copy_face_tss_attrs(orig_face, nf, layers)

            if j + 1 < len(cuts_t):
                next_va = pts_a[j + 1]
                if next_va in cur_face.verts:
                    segment_faces.append(nf)
                else:
                    segment_faces.append(cur_face)
                    cur_face = nf
            else:
                v_end_i = edges[i][2]
                if v_end_i in cur_face.verts:
                    segment_faces.append(nf)
                    segment_faces.append(cur_face)
                else:
                    segment_faces.append(cur_face)
                    segment_faces.append(nf)

        result[orig_face] = segment_faces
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


def _tile(f, layers, mw, layout, sheets, region_maps, mode, anchor, repeat, keep, scale, offsets):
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
    fr = get_quad_frame(f, mw, f[layers[ATTR_FACE_ORIENT]])
    if not fr or min(fr["len_u"], fr["len_v"]) < 1e-6:
        raise ValueError("需要有效的四边面")
    rules = reg.get("rules", {}) if reg else {}
    mode = rules.get("crop", mode)
    repeat = rules.get("repeat", repeat)
    spans = sampling_spans(
        reg, fr, mode, anchor, keep or repeat == "MIRROR", scale, offsets.get(f[layers[ATTR_FACE_ZONE]])
    )
    return reg, lay, mode, repeat, spans


def _slice_axis(bm, cells, slice_seeds, axis, layers, mw, tile_for, report):
    visited = set()
    orient = layers[ATTR_FACE_ORIENT]
    for f in list(slice_seeds):
        if f in visited or not f.is_valid:
            continue
        ring = trace_quad_ring(f, axis, mw)
        if not ring:
            raise ValueError("无法识别四边面环带")
        parts = {}
        positions = []
        for i, face in enumerate(ring["faces"]):
            frame = get_quad_frame(face, mw, face[orient])
            edge, start, _ = ring["edges"][i]
            dim, forward = _aligned(frame, edge, start)
            tile = cells.get(face) or tile_for(face)
            span = tile[-1][dim]
            parts[face] = (dim, forward, tile)
            positions.extend(x if forward else 1.0 - x for x in breakpoints(span))
        visited.update(ring["faces"])
        cuts = []
        length = get_quad_frame(f, mw)["len_" + axis.lower()]
        epsilon = min(1e-5, 1e-5 / max(length, 1e-6))
        for t in sorted(positions):
            if t < epsilon or 1.0 - t < epsilon:
                continue
            if not cuts or t - cuts[-1] > epsilon:
                cuts.append(t)
        if not cuts:
            continue
        if len(cuts) > 8192 or len(bm.faces) + len(cuts) * len(parts) > 1000000:
            raise ValueError("切线数量过大，请检查单位")
        report["rings"].append(
            {
                "axis": axis,
                "cut_count": len(cuts),
                "face_count": len(parts),
                "cuts_t": cuts,
                "ring_len_m": length,
            }
        )
        points = [0.0] + cuts + [1.0]
        for orig, children in split_ring(ring, cuts, layers).items():
            dim, forward, tile = parts[orig]
            start, count = tile[-1][dim]
            was_seed = orig in slice_seeds
            for child, a, b in zip(children, points, points[1:]):
                if not forward:
                    a, b = 1.0 - b, 1.0 - a
                spans = list(tile[-1])
                spans[dim] = start + count * a, count * (b - a)
                cells[child] = (*tile[:-1], spans)
                if was_seed:
                    slice_seeds.add(child)
                visited.add(child)
        report["new_cut_edges"] += len(cuts) * len(parts)


def check_quads(bm, previous):
    bm.normal_update()
    if any(len(f.verts) != 4 or f.calc_area() < 1e-12 for f in bm.faces if f not in previous):
        raise ValueError("调整会产生非四边面或退化面，已取消")
    for face, vertices in previous.items():
        if not face.is_valid or set(face.verts) != vertices:
            raise ValueError("相邻的非四边面会被破坏")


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
    Resize an independent rectangular quad around its center to match trim region dimensions.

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
    if (
        abs((linear @ axis_u).normalized().dot((linear @ axis_v).normalized())) > 1e-4
        or (linear @ ((c.co - d.co) - axis_u)).length > 1e-5
    ):
        return _fail("非矩形面片，已跳过自动调尺寸")

    center = face.calc_center_median()
    du = axis_u * (target_u / (2.0 * u))
    dv = axis_v * (target_v / (2.0 * v))
    for point, offset in zip((a, b, c, d), (-du - dv, du - dv, du + dv, -du + dv)):
        point.co = center + offset
    return {
        "region_id": reg["id"],
        "mode": mode,
        "from_m": [round(u, 6), round(v, 6)],
        "to_m": [round(target_u, 6), round(target_v, 6)],
    }, None


def size_single_panel(obj, face, reg, mw, layers):
    """Backward-compatible strict 1x single-panel sizer around the island centre."""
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
):
    eff_resize_mode = normalize_resize_mode(resize_mode)
    previous = {f: set(f.verts) for f in bm.faces if len(f.verts) != 4}
    if not targets or any(f in previous for f in targets):
        raise ValueError("请先选中已分配的四边面")
    mw = metric_matrix(obj)
    layers = ensure_bmesh_layers(bm)
    channels = uv_channels(bm)
    # Batch saves can touch unrelated meshes with different UV channel names.
    # Resolve the scene default lazily, only for faces with no existing binding.
    uv = None if prefer_bindings else ensure_bmesh_uv_layer(bm, uv_layer_name)
    sheets = sheet_layouts if sheet_layouts is not None else build_sheet_layout_map()
    if dissolve:
        recover_fit_zones(obj, bm, layers, targets, sheets)
    removed, raw_scope = dissolve_autocut_edges_in_bm(bm, layers, targets) if dissolve else (0, targets)
    check_quads(bm, previous)
    region_maps = {}
    sheet_layer = layers[ATTR_FACE_SHEET_ID]
    region_layer = layers[ATTR_FACE_REGION_ID]
    uv_key_layer = layers[ATTR_FACE_UV]
    zone_layer = layers[ATTR_FACE_ZONE]
    autocut_layer = layers[ATTR_EDGE_AUTOCUT]

    # Restrict staged scope strictly to valid quad faces
    scope = {f for f in raw_scope if f.is_valid and len(f.verts) == 4 and int(f[region_layer]) > 0}
    if not scope:
        raise ValueError("请先选中已分配的四边面")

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
    if eff_resize_mode != "NONE":
        bm.faces.index_update()
        for f in bm.faces:
            if f not in scope:
                continue
            ref = resolve_layout_for_face(f[sheet_layer], layout, sheets)
            rmap = region_maps.get(id(ref))
            if rmap is None:
                rmap = index_regions_by_id(ref)
                region_maps[id(ref)] = rmap
            reg = rmap.get(f[region_layer])
            if reg is None:
                continue
            change, skip_reason = resize_panel(
                obj,
                f,
                reg,
                mw,
                layers,
                resize_mode=eff_resize_mode,
                remainder_mode=remainder_mode,
                strip_scale_mode=strip_scale_mode,
                strict=strict_resize,
            )
            if change:
                report["resized"].append(change)
            elif skip_reason:
                report["resize_skipped"].append(
                    {"face_index": int(f.index), "region_id": int(reg["id"]), "reason": skip_reason}
                )
                if skip_reason not in report["warnings"]:
                    report["warnings"].append(skip_reason)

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
        )

    cells = {f: tile_for(f) for f in bm.faces if f in scope}
    slice_seeds = set(scope)
    for axis in "UV":
        _slice_axis(bm, cells, slice_seeds, axis, layers, mw, tile_for, report)
    check_quads(bm, previous)

    edges = set()
    for f, (reg, lay, mode, repeat, spans) in cells.items():
        edges.update(e for e in f.edges if e[autocut_layer])
        if reg is None:
            continue
        u, v = [phase(s, 0.0, 1.0) for s in spans]
        if prefer_bindings and f[uv_key_layer]:
            target = bound_uv(f, layers, channels, None)
        else:
            if uv is None:
                uv = ensure_bmesh_uv_layer(bm, uv_layer_name)
            target = uv if uv_layer_name else bound_uv(f, layers, channels, uv)
        f[uv_key_layer] = channel_id(target.name)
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
            strip_scale_mode=strip_scale_mode,
            keep_uv_in_01=keep_uv_in_01
            or repeat == "MIRROR"
            or f[zone_layer] in (offsets or {}),
        )
        report["mapped_faces"] += 1
    report["segments"] = [tuple(obj.matrix_world @ v.co for v in e.verts) for e in edges]
    if not report["mapped_faces"]:
        raise ValueError("没有可更新的区块")
    return report
