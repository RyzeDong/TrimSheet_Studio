"""Plan and stage quad-only edits. Preview and commit follow the same path."""

import bmesh

from ..schema.mesh_attrs import (
    ATTR_FACE_SHEET_ID,
    ATTR_FACE_REGION_ID,
    ATTR_EDGE_AUTOCUT,
    ALL_FACE_INT_ATTRS,
    ALL_FACE_FLOAT_ATTRS,
    ensure_bmesh_layers,
    copy_face_tss_attrs,
)
from ..schema.layout_schema import get_region_by_id
from ..utils.uv_compat import ensure_bmesh_uv_layer, channel_id, uv_channels, bound_uv
from .layout_service import resolve_layout_for_face, build_sheet_layout_map
from .ring_topology import (
    trace_quad_ring,
    sampling_spans,
    get_quad_frame,
    phase,
    breakpoints,
)
from .uv_mapper import map_quad_face_uv
from .transaction import draft, metric_matrix, commit_group


def _expand_via_autocuts(seed_faces, autocut_layer):
    """Expand seed face set across any shared `tss_autocut == 1` edges so old cuts dissolve cleanly."""
    expanded = set(seed_faces)
    queue = list(seed_faces)
    while queue:
        f = queue.pop()
        for e in f.edges:
            if int(e[autocut_layer]) == 1:
                # One cut line may continue across a manually welded course.
                for nf in {x for v in e.verts for x in v.link_faces}:
                    if nf not in expanded:
                        expanded.add(nf)
                        queue.append(nf)
    return expanded


def recover_fit_zones(obj, bm, layers, targets, sheets):
    """Recover flat auto-cut islands re-tagged per fragment by legacy assignment.

    Only combine an isolated rectangular grid with a single material/UV source.
    Never remove a hand edge, affect a linked design zone or guess across UV sets.
    """
    auto = layers["tss_autocut"]
    zone = layers["tss_zone"]
    pending = set(targets)
    while pending:
        seed = pending.pop()
        if not any(e[auto] for e in seed.edges):
            continue
        sid, rid = seed[layers["tss_sheet_id"]], seed[layers["tss_region_id"]]
        reg = get_region_by_id(sheets.get(sid), rid)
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
        if any(f[layers["tss_sheet_id"]] != sid or f[layers["tss_region_id"]] != rid for f in island):
            continue
        edges = {e for f in island for e in f.edges}
        verts = {v for f in island for v in f.verts}
        if obj.get("tss_member_id") or len(bm.loops.layers.uv.keys()) > 1:
            raise ValueError("旧自动切线跨设计区，存在物体关联或多个 UV 层，请手动核对")
        if any(
            e[layers["tss_lock"]]
            or e[layers["tss_structure"]]
            or e.seam
            or not e.smooth
            or len(e.link_faces) != (2 if e[auto] else 1)
            for e in edges
        ):
            raise ValueError("旧自动切线遇到保护边或手工边，保留原网格")
        if any(any(f not in island for f in v.link_faces) for v in verts):
            raise ValueError("旧自动切线与其他设计区相接，请手动核对")
        bm.normal_update()
        for f in island:
            if (
                len(f.verts) != 4
                or f.normal.dot(seed.normal) < 0.999999
                or f.material_index != seed.material_index
                or f[layers["tss_design_height"]]
                or any(
                    f[layers[k]] != seed[layers[k]] for k in ("tss_orient", "tss_uv_key", "tss_fit_mode")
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
        shared = min(f[zone] for f in island)
        for f in island:
            f[zone] = shared


def dissolve_autocut_edges_in_bm(bm, layers, target_faces=None):
    """
    Dissolve internal edges tagged `tss_autocut == 1`, preserving all TSS face attributes
    (region_id, orient, fit_mode) across newly merged faces!
    Returns (dissolved_count, surviving_target_faces_set).
    """
    autocut_layer = layers[ATTR_EDGE_AUTOCUT]
    sheet_layer = layers[ATTR_FACE_SHEET_ID]
    region_layer = layers[ATTR_FACE_REGION_ID]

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
        # Only dissolve between faces sharing the same sheet ID AND region ID!
        if int(f0[region_layer]) != int(f1[region_layer]) or int(f0[sheet_layer]) != int(
            f1[sheet_layer]
        ):
            continue
        if (
            e[layers["tss_lock"]]
            or e[layers["tss_structure"]]
            or f0.material_index != f1.material_index
            or any(
                f0[layers[key]] != f1[layers[key]]
                for key in ("tss_zone", "tss_orient", "tss_fit_mode", "tss_uv_key")
            )
        ):
            continue
        edges_to_dissolve.append(e)
        dissolve_edge_set.add(e)

    if not edges_to_dissolve:
        return 0, scope_faces

    # Group faces that will be merged together via `dissolve_edge_set`,
    # recording each group's surviving corner BMVerts and TSS attributes before dissolve.
    affected_faces = set()
    for e in edges_to_dissolve:
        affected_faces.add(e.link_faces[0])
        affected_faces.add(e.link_faces[1])

    untouched_scope = scope_faces - affected_faces
    comp_records = []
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
        comp_verts = {v for cf in comp for v in cf.verts}
        in_scope = any(cf in scope_faces for cf in comp)
        attrs = {key: comp[0][layers[key]] for key in ALL_FACE_INT_ATTRS + ALL_FACE_FLOAT_ATTRS}
        comp_records.append((comp_verts, attrs, in_scope))

    pre_existing_untouched = set(bm.faces) - affected_faces
    count = len(edges_to_dissolve)
    bmesh.ops.dissolve_edges(bm, edges=edges_to_dissolve, use_verts=True, use_face_split=False)

    # Restore TSS attributes on newly merged faces by matching surviving BMVerts (exact 100% corner match)
    surviving = {f for f in untouched_scope if f.is_valid}
    for f in bm.faces:
        if not f.is_valid or f in pre_existing_untouched:
            continue
        f_verts = set(f.verts)
        best_rec = None
        best_score = 0
        for rec in comp_records:
            comp_verts = rec[0]
            # Count shared surviving vertices
            shared = sum(1 for v in f_verts if v in comp_verts)
            if shared > best_score:
                best_score = shared
                best_rec = rec
        if best_rec is not None and best_score >= 3:
            _, attrs, in_scope = best_rec
            for key, value in attrs.items():
                f[layers[key]] = value
            if in_scope:
                surviving.add(f)

    return count, surviving


def split_ring(ring, cuts_t, layers, structural=False):
    faces, edges = ring["faces"], ring["edges"]
    is_closed = ring["is_closed"]
    autocut_layer = layers[ATTR_EDGE_AUTOCUT]
    if ring["hit_non_quad"] or any(len(e.link_faces) > 2 for e, _, _ in edges):
        raise ValueError("切线遇到非四边面或非流形边，已保留原网格")
    if any(e[layers["tss_lock"]] for e, _, _ in edges):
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
            # edge_split splits cur_edge at local_fac measured from cur_start
            new_edge, new_vert = bmesh.utils.edge_split(cur_edge, cur_start, local_fac)
            pts.append(new_vert)
            # Determine which piece continues towards v_end
            if v_end in cur_edge.verts:
                # cur_edge is (new_vert -> v_end)
                cur_start = new_vert
            else:
                # new_edge is (new_vert -> v_end)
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

        # Split sequentially from start to end; track each segment face
        cur_face = orig_face
        segment_faces = []
        for j in range(len(cuts_t)):
            va = pts_a[j]
            vb = pts_b[j]
            # face_split returns (new_face, new_loop); get new edge via new_loop.edge
            nf, nl = bmesh.utils.face_split(cur_face, va, vb)
            ne = nl.edge
            ne[autocut_layer] = int(not structural)
            ne[layers["tss_structure"]] = int(structural)
            ne[layers["tss_lock"]] = 0
            copy_face_tss_attrs(orig_face, nf, layers)

            # Determine which face is the completed segment [j] and which holds future cuts [j+1..]
            if j + 1 < len(cuts_t):
                next_va = pts_a[j + 1]
                if next_va in cur_face.verts:
                    segment_faces.append(nf)
                    # cur_face continues to be split
                else:
                    segment_faces.append(cur_face)
                    cur_face = nf
            else:
                # Final split produces segment [j] and final segment [j+1]
                # Check which face touches the original v_end of edge i
                v_end_i = edges[i][2]
                if v_end_i in cur_face.verts:
                    segment_faces.append(nf)
                    segment_faces.append(cur_face)
                else:
                    segment_faces.append(cur_face)
                    segment_faces.append(nf)

        result[orig_face] = segment_faces
    return result


def _resolve_target_faces(bm, region_layer, face_indices=None, selected_only=False):
    """
    Resolve target assigned faces cleanly in Object or Edit Mode:
    1) Explicit `face_indices` if passed
    2) Selected faces (`f.select`)
    3) In Vertex/Edge select mode where no full face is selected, collect assigned faces touching selected verts/edges!
    4) Fallback to all assigned faces on the object
    """
    if face_indices is not None:
        idx_set = set(face_indices)
        return [f for f_idx, f in enumerate(bm.faces) if f_idx in idx_set and int(f[region_layer]) > 0]

    sel_faces = [f for f in bm.faces if f.select and int(f[region_layer]) > 0]
    if sel_faces:
        return sel_faces

    # Check selected edges / vertices so dragging an edge in Edge Mode targets the dragged strip!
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


def _tile(f, layers, mw, layout, sheets, mode, anchor, repeat, keep, scale, offsets):
    sid = f[layers["tss_sheet_id"]]
    rid = f[layers["tss_region_id"]]
    lay = resolve_layout_for_face(sid, layout, sheets)
    reg = get_region_by_id(lay, rid) if rid else None
    if rid and not reg:
        raise ValueError(f"图组或区块引用失效 {sid}/{rid}")
    fr = get_quad_frame(f, mw, f[layers["tss_orient"]])
    if not fr or min(fr["len_u"], fr["len_v"]) < 1e-6:
        raise ValueError("需要有效的四边面")
    rules = reg.get("rules", {}) if reg else {}
    mode = rules.get("crop", mode)
    repeat = rules.get("repeat", repeat)
    spans = sampling_spans(
        reg, fr, mode, anchor, keep or repeat == "MIRROR", scale, offsets.get(f[layers["tss_zone"]])
    )
    return reg, lay, mode, repeat, spans


def _slice_axis(bm, cells, axis, layers, mw, tile_for, report):
    visited = set()
    orient = layers["tss_orient"]
    for f in list(cells):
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
            positions.extend(x if forward else 1 - x for x in breakpoints(span))
        visited.update(ring["faces"])
        cuts = []
        length = get_quad_frame(f, mw)["len_" + axis.lower()]
        epsilon = min(1e-5, 1e-5 / max(length, 1e-6))
        for t in sorted(positions):
            if t < epsilon or 1 - t < epsilon:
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
                "non_quad_boundary": 0,
                "ring_len_m": get_quad_frame(f, mw)["len_" + axis.lower()],
            }
        )
        points = [0.0] + cuts + [1.0]
        for orig, children in split_ring(ring, cuts, layers).items():
            dim, forward, tile = parts[orig]
            start, count = tile[-1][dim]
            for child, a, b in zip(children, points, points[1:]):
                if not forward:
                    a, b = 1 - b, 1 - a
                spans = list(tile[-1])
                spans[dim] = start + count * a, count * (b - a)
                cells[child] = (*tile[:-1], spans)
                visited.add(child)
        report["new_cut_edges"] += len(cuts) * len(parts)


def check_quads(bm, previous):
    bm.normal_update()
    if any(len(f.verts) != 4 or f.calc_area() < 1e-12 for f in bm.faces if f not in previous):
        raise ValueError("调整会产生非四边面或退化面，已取消")
    for face, vertices in previous.items():
        if not face.is_valid or set(face.verts) != vertices:
            raise ValueError("相邻的非四边面会被破坏")


def size_single_panel(obj, face, reg, mw, layers):
    """Match the two physical trim dimensions without moving the island centre."""
    frame = get_quad_frame(face, mw, face[layers["tss_orient"]])
    if frame is None:
        raise ValueError("单块平铺需要独立矩形四边面")
    w, h = reg["physical_size_m"]
    u, v = frame["len_u"], frame["len_v"]
    if min(w, h, u, v) < 1e-6:
        raise ValueError("无法缩放零尺寸面或区块")
    if abs(w - u) < 1e-5 and abs(h - v) < 1e-5:
        return None
    if obj.data.users > 1:
        raise ValueError("单块缩放会影响共享网格，请先建立独立副本")
    if any(e[layers["tss_lock"]] or e[layers["tss_structure"]] for e in face.edges):
        raise ValueError("单块缩放涉及锁边或结构边，已保留原网格")
    if any(len(p.link_edges) != 2 or len(p.link_faces) != 1 for p in face.verts):
        raise ValueError("单块缩放会移动相邻结构，请先分离独立面或选用连续平铺")
    if obj.get("tss_member_id"):
        raise ValueError("单块缩放涉及关联物体，请先核对关联")
    a, b, c, d = frame["corners"]
    axis_u = b.co - a.co
    axis_v = d.co - a.co
    linear = mw.to_3x3()
    if (
        abs((linear @ axis_u).normalized().dot((linear @ axis_v).normalized())) > 1e-4
        or (linear @ ((c.co - d.co) - axis_u)).length > 1e-5
    ):
        raise ValueError("单块自动缩放仅适用于矩形，已保留原网格")
    center = face.calc_center_median()
    du = axis_u * (w / (2 * u))
    dv = axis_v * (h / (2 * v))
    for point, offset in zip((a, b, c, d), (-du - dv, du - dv, du + dv, -du + dv)):
        point.co = center + offset
    return {"region_id": reg["id"], "from_m": [u, v], "to_m": [w, h]}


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
):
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
    removed, scope = dissolve_autocut_edges_in_bm(bm, layers, targets) if dissolve else (0, targets)
    check_quads(bm, previous)
    report = dict(
        ok=True,
        rings=[],
        segments=[],
        warnings=[],
        non_quad_edges=[],
        new_cut_edges=0,
        mapped_faces=0,
        dissolved_old_cuts=removed,
        non_quad_skipped=0,
        resized=[],
    )
    for f in scope:
        ref = resolve_layout_for_face(f[layers["tss_sheet_id"]], layout, sheets)
        reg = get_region_by_id(ref, f[layers["tss_region_id"]])
        if reg and reg["tile_mode"] == "FIT_LOCKED":
            change = size_single_panel(obj, f, reg, mw, layers)
            if change:
                report["resized"].append(change)

    def tile_for(f):
        return _tile(
            f,
            layers,
            mw,
            layout,
            sheets,
            remainder_mode,
            anchor_mode,
            repeat_mode,
            keep_uv_in_01,
            strip_scale_mode,
            offsets or {},
        )

    scope = set(scope)
    cells = {f: tile_for(f) for f in bm.faces if f in scope}
    for axis in "UV":
        _slice_axis(bm, cells, axis, layers, mw, tile_for, report)
    check_quads(bm, previous)
    edges = set()
    for f, (reg, lay, mode, repeat, spans) in cells.items():
        edges.update(e for e in f.edges if e[layers["tss_autocut"]])
        if reg is None:
            continue
        u, v = [phase(s, 0.0, 1.0) for s in spans]
        if prefer_bindings and f[layers["tss_uv_key"]]:
            target = bound_uv(f, layers, channels, None)
        else:
            if uv is None:
                uv = ensure_bmesh_uv_layer(bm, uv_layer_name)
            target = uv if uv_layer_name else bound_uv(f, layers, channels, uv)
        f[layers["tss_uv_key"]] = channel_id(target.name)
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
            or f[layers["tss_zone"]] in (offsets or {}),
        )
        report["mapped_faces"] += 1
    report["segments"] = [tuple(obj.matrix_world @ v.co for v in e.verts) for e in edges]
    if not report["mapped_faces"]:
        raise ValueError("没有可更新的区块")
    return report


def _run(obj, layout, face_indices, preview, selected_only=False, **options):
    if obj is None or obj.type != "MESH":
        return {"ok": False, "error": "目标不是网格物体"}
    from .placement import pending, evaluate

    confirm = options.pop("confirm_pending", False)
    if pending(obj) and (face_indices is None or confirm):
        return evaluate(obj, commit=not preview)
    try:
        with draft(obj) as bm:
            layers = ensure_bmesh_layers(bm)
            targets = _resolve_target_faces(bm, layers["tss_region_id"], face_indices, selected_only)
            from .assembly import sync_groups, links, identity

            uid = identity(obj)
            if targets and uid and any(k[0] == uid for row in links() for k in row["members"]):
                from mathutils import Vector

                sid = targets[0][layers["tss_sheet_id"]]
                rid = targets[0][layers["tss_region_id"]]
                sheets = options.get("sheet_layouts") or build_sheet_layout_map()
                if not sid or sid not in sheets:
                    raise ValueError("关联图组不存在")
                bm.faces.index_update()
                r = sync_groups(
                    sid,
                    sheets[sid],
                    {rid},
                    preview,
                    {obj},
                    local=(obj, {f.index for f in targets}),
                    settings=options,
                )
                if r["skipped"]:
                    raise ValueError(r["skipped"][0]["reason"])
                if obj.name not in r["plans"]:
                    raise ValueError("无法定位关联对象，请检查当前场景中的引用")
                result = r["plans"][obj.name]
                if preview:
                    result["segments"] = [[Vector(v) for v in pair] for pair in result["segments"]]
                else:
                    result.pop("segments")
                return result
            result = stage_sync(obj, bm, layout, targets, **options)
            if not preview:
                commit_group([(obj, bm, ())])
                result.pop("segments")
            return result
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def preview_trim_cuts_for_object(
    obj,
    layout,
    face_indices=None,
    remainder_mode="FIT_NEAREST",
    anchor_mode="START",
    keep_uv_in_01=True,
    strip_scale_mode="KEEP_ASPECT",
    sheet_layouts=None,
    **kwargs,
):
    return _run(
        obj,
        layout,
        face_indices,
        True,
        remainder_mode=remainder_mode,
        anchor_mode=anchor_mode,
        keep_uv_in_01=keep_uv_in_01,
        strip_scale_mode=strip_scale_mode,
        sheet_layouts=sheet_layouts,
        **kwargs,
    )


def apply_trim_sync_to_object(
    obj,
    layout,
    face_indices=None,
    remainder_mode="FIT_NEAREST",
    repeat_mode="REPEAT",
    anchor_mode="START",
    uv_layer_name="",
    strip_scale_mode="KEEP_ASPECT",
    keep_uv_in_01=True,
    sheet_layouts=None,
    **kwargs,
):
    return _run(
        obj,
        layout,
        face_indices,
        False,
        remainder_mode=remainder_mode,
        repeat_mode=repeat_mode,
        anchor_mode=anchor_mode,
        uv_layer_name=uv_layer_name,
        strip_scale_mode=strip_scale_mode,
        keep_uv_in_01=keep_uv_in_01,
        sheet_layouts=sheet_layouts,
        **kwargs,
    )


def clear_autocuts_on_object(obj, face_indices=None):
    try:
        with draft(obj) as bm:
            layers = ensure_bmesh_layers(bm)
            previous = {f: set(f.verts) for f in bm.faces if len(f.verts) != 4}
            faces = None
            if face_indices is not None:
                indices = set(face_indices)
                faces = [f for i, f in enumerate(bm.faces) if i in indices]
            elif obj.mode == "EDIT":
                faces = [f for f in bm.faces if f.select] or None
            count, _ = dissolve_autocut_edges_in_bm(bm, layers, faces)
            check_quads(bm, previous)
            if count:
                commit_group([(obj, bm, ())])
            return {"ok": True, "dissolved_edges": count}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
