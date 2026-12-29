# -*- coding: utf-8 -*-
"""
Native-Bevel workflow helpers for Trim Sheet Studio:
- Pre-bevel EditMesh snapshot & session restore ('取消倒角')
- Square-corner auto-conversion to 45-degree miter edge before native Ctrl+B
- In-place post-bevel classification (2D corner bevel vs 3D edge bevel vs cap),
  autocut sanitization, orientation alignment, degeneracy checks, and seamless
  straightened UV updates without clobbering Blender's live F9 Bevel panel.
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
    """Record lightweight pre-bevel topology info to identify exact new bevel faces across F9 redos."""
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


def _find_square_corner_spec(face, linear, lock_layer):
    """Return `(face, bar_a, bar_b, e_a, e_b, v_in, v_out)` if `face` is a convertible 90-deg strip corner."""
    if not face.is_valid or face.hide or len(face.verts) != 4:
        return None
    interior = []
    boundary = []
    for e in face.edges:
        if e.is_boundary:
            boundary.append(e)
        elif e.is_contiguous:
            other = next((lf for lf in e.link_faces if lf != face), None)
            if other is not None and len(other.verts) == 4 and not other.hide and other.normal.dot(face.normal) > 0.9995:
                interior.append((e, other))
            else:
                return None
        else:
            return None
    if len(interior) != 2 or len(boundary) != 2:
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
    v_out = next((v for v in boundary[0].verts if v in boundary[1].verts), None)
    if v_out is None or v_out == v_in:
        return None
    # Verify outer shared vertices between square and bars are degree-2 boundary joints
    v_a_out = e_a.other_vert(v_in)
    v_b_out = e_b.other_vert(v_in)
    if v_a_out not in boundary[0].verts and v_a_out not in boundary[1].verts:
        return None
    if v_b_out not in boundary[0].verts and v_b_out not in boundary[1].verts:
        return None
    if len(v_a_out.link_faces) != 2 or len(v_b_out.link_faces) != 2:
        return None
    return (face, bar_a, bar_b, e_a, e_b, v_in, v_out)


def convert_selected_square_corners_to_miter(obj):
    """
    Feature 1: If the user selected one or more orthogonal square-corner quads (or their
    two interior corner edges) in Edit Mode, convert each square corner cleanly into a
    45-degree miter edge and select those diagonal edges ready for native `Ctrl+B` beveling.

    Returns count of converted corners (0 if selection is not square corners).
    """
    if obj is None or obj.type != "MESH" or obj.mode != "EDIT":
        return 0
    bm = bmesh.from_edit_mesh(obj.data)
    layers = ensure_bmesh_layers(bm)
    lock_layer = layers[ATTR_EDGE_LOCK]
    autocut_layer = layers[ATTR_EDGE_AUTOCUT]
    linear = metric_matrix(obj).to_3x3()

    candidate_faces = []
    sel_faces = [f for f in bm.faces if f.select and not f.hide]
    if sel_faces:
        if all(_find_square_corner_spec(f, linear, lock_layer) is not None for f in sel_faces):
            candidate_faces = list(sel_faces)
    elif "EDGE" in bm.select_mode:
        sel_edges = {e for e in bm.edges if e.select and not e.hide}
        if len(sel_edges) >= 2:
            touched = {f for e in sel_edges for f in e.link_faces if not f.hide}
            matched_corners = []
            consumed_edges = set()
            for f in touched:
                spec = _find_square_corner_spec(f, linear, lock_layer)
                if spec is None:
                    continue
                e_a, e_b = spec[3], spec[4]
                if e_a in sel_edges and e_b in sel_edges:
                    matched_corners.append(f)
                    consumed_edges.add(e_a)
                    consumed_edges.add(e_b)
            if matched_corners and consumed_edges == sel_edges:
                candidate_faces = matched_corners

    if not candidate_faces:
        return 0

    diag_vert_pairs = []
    for corner in candidate_faces:
        if not corner.is_valid:
            continue
        spec = _find_square_corner_spec(corner, linear, lock_layer)
        if spec is None:
            continue
        f, bar_a, bar_b, e_a, e_b, v_in, v_out = spec

        # Snapshot original bar attributes & material indices keyed by surviving far vertices
        bar_a_attrs = {k: bar_a[layers[k]] for k in (*ALL_FACE_INT_ATTRS, *ALL_FACE_FLOAT_ATTRS)}
        bar_b_attrs = {k: bar_b[layers[k]] for k in (*ALL_FACE_INT_ATTRS, *ALL_FACE_FLOAT_ATTRS)}
        bar_a_meta = (bar_a.material_index, bool(bar_a.smooth), set(bar_a.verts) - set(e_a.verts))
        bar_b_meta = (bar_b.material_index, bool(bar_b.smooth), set(bar_b.verts) - set(e_b.verts))

        _nf, nl = bmesh.utils.face_split(f, v_in, v_out)
        e_diag = nl.edge
        e_diag[autocut_layer] = 0
        e_diag[lock_layer] = 0

        bmesh.ops.dissolve_edges(bm, edges=[e_a, e_b], use_verts=True, use_face_split=False)
        bm.normal_update()

        diag_edge = bm.edges.get((v_in, v_out))
        if diag_edge is None:
            continue
        diag_edge[autocut_layer] = 0
        diag_vert_pairs.append((v_in, v_out))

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

    if not diag_vert_pairs:
        return 0

    # Select only the newly formed 45-degree diagonal edges in EDGE mode for immediate Ctrl+B
    bm.select_history.clear()
    bm.faces.active = None
    for domain in (bm.faces, bm.edges, bm.verts):
        for elem in domain:
            if elem.select:
                elem.select_set(False)
    bm.select_mode = {"EDGE"}
    selected_diags = []
    for v_in, v_out in diag_vert_pairs:
        if v_in.is_valid and v_out.is_valid:
            e_d = bm.edges.get((v_in, v_out))
            if e_d is not None and not e_d.hide:
                e_d.select_set(True)
                selected_diags.append(e_d)
    bm.select_flush_mode()
    if selected_diags:
        bm.select_history.add(selected_diags[-1])
    bm.normal_update()
    bmesh.update_edit_mesh(obj.data, loop_triangles=True, destructive=True)
    return len(selected_diags)


def _identify_new_bevel_faces(bm, pre_state):
    """Identify faces created by the just-completed native `MESH_OT_bevel` call."""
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


def _orient_3d_bevel_island(island, island_set, mw, layers, layout, sheets):
    """
    Align every quad in a 3D edge-bevel island so its tiling axis runs lengthwise along
    the beveled edge rather than sideways across the fillet profile.
    """
    orient_layer = layers[ATTR_FACE_ORIENT]
    sheet_layer = layers[ATTR_FACE_SHEET_ID]
    region_layer = layers[ATTR_FACE_REGION_ID]
    linear = mw.to_3x3()

    quads = [f for f in island if len(f.verts) == 4]
    if not quads:
        return

    # Find lengthwise rail edges on outer bevel strips (edges shared with external non-bevel faces
    # or shared between curved bevel profile facets with small dihedral angles).
    axis_by_face = {}
    queue = []
    for f in quads:
        rail_edges = []
        for e in f.edges:
            if not e.is_contiguous:
                continue
            other = next((lf for lf in e.link_faces if lf != f), None)
            if other is None:
                continue
            if other not in island_set:
                # An edge shared with an adjacent non-bevel quad/wall along the bevel length
                # is a lengthwise rail if its opposite edge in `f` touches another bevel segment or external wall.
                e_idx = list(f.edges).index(e)
                opp = list(f.edges)[(e_idx + 2) % 4]
                opp_other = next((lf for lf in opp.link_faces if lf != f), None)
                if opp_other is not None and (opp_other in island_set or opp_other not in island_set):
                    if len(other.verts) == 4 or (opp_other in island_set):
                        rail_edges.append(e)
        if rail_edges:
            # Prefer the longest rail when both pairs touch external faces (e.g., short single-segment bevel)
            best_e = max(
                rail_edges,
                key=lambda ed: (
                    1 if any(
                        opp_lf in island_set
                        for opp_lf in list(f.edges)[(list(f.edges).index(ed) + 2) % 4].link_faces
                        if opp_lf != f
                    ) else 0,
                    (linear @ (ed.verts[1].co - ed.verts[0].co)).length,
                ),
            )
            vec = linear @ (best_e.verts[1].co - best_e.verts[0].co)
            if vec.length > 1e-6:
                axis_by_face[f] = vec.normalized()
                queue.append(f)

    # Propagate lengthwise axis across internal multi-segment bevel strips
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
                # Shared lengthwise rail between adjacent bevel profile segments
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
    """
    In-place EditMesh post-processor triggered right after Blender's native `MESH_OT_bevel`
    finishes or updates via F9 Redo. Never pushes an Undo step so Blender's native Bevel
    F9 panel stays alive and interactive while UVs stay straightened and seam-free.
    """
    if obj is None or obj.type != "MESH" or obj.mode != "EDIT":
        return {"ok": False, "count": 0}
    mw = metric_matrix(obj)
    if abs(mw.to_3x3().determinant()) < 1e-12:
        return {"ok": False, "count": 0, "warning": "物体存在零缩放，无法自动对齐倒角 UV"}

    bm = bmesh.from_edit_mesh(obj.data)
    bm.normal_update()
    layers = ensure_bmesh_layers(bm)
    bevel_layer = layers[ATTR_FACE_BEVEL]
    rim_layer = layers[ATTR_FACE_RIM]
    sheet_layer = layers[ATTR_FACE_SHEET_ID]
    region_layer = layers[ATTR_FACE_REGION_ID]
    zone_layer = layers[ATTR_FACE_ZONE]
    autocut_layer = layers[ATTR_EDGE_AUTOCUT]

    new_faces = _identify_new_bevel_faces(bm, pre_state)
    if not new_faces:
        return {"ok": False, "count": 0}

    new_face_set = set(new_faces)
    sheets = build_sheet_layout_map()
    fallback_sid = get_image_sheet_id(image, persist=False) if image is not None else 0
    next_zone = max((int(f[zone_layer]) for f in bm.faces), default=0) + 1

    # Clear inherited autocut flags on every edge of new bevel faces so bevels can never be dissolved!
    for nf in new_faces:
        for e in nf.edges:
            if e[autocut_layer]:
                e[autocut_layer] = 0

    planar_sync_seeds = set()
    touched_neighbors = set()
    islands = split_face_islands(new_faces)
    for island in islands:
        island_set = set(island)
        ext_neighbors = {
            other
            for nf in island
            for e in nf.edges
            for other in e.link_faces
            if other.is_valid and other not in new_face_set
        }
        touched_neighbors.update(ext_neighbors)

        # Classify island: coplanar with ALL external neighbors -> 2D corner bevel (1); else 3D edge bevel (2)
        ref_n = metric_face_normal(island[0], mw)
        is_planar_corner = (
            bool(ext_neighbors)
            and all(metric_face_normal(f, mw).dot(ref_n) > 0.999 for f in island)
            and all(metric_face_normal(other, mw).dot(ref_n) > 0.999 for other in ext_neighbors)
        )

        # Inherit Trim assignment if bevel faces somehow got region 0 while neighbors are assigned
        donor = next((other for other in ext_neighbors if int(other[region_layer]) > 0), None)
        ext_rims = {int(other[rim_layer]) for other in ext_neighbors}
        shared_rim = next(iter(ext_rims)) if len(ext_rims) == 1 else 0

        for nf in island:
            if int(nf[region_layer]) <= 0:
                if donor is not None:
                    nf[sheet_layer] = donor[sheet_layer]
                    nf[region_layer] = donor[region_layer]
                    nf.material_index = donor.material_index
                elif layout is not None and fallback_region_id > 0:
                    nf[sheet_layer] = fallback_sid
                    nf[region_layer] = int(fallback_region_id)
            if len(nf.verts) != 4:
                nf[bevel_layer] = 3
            elif is_planar_corner:
                nf[bevel_layer] = 1
                planar_sync_seeds.add(nf)
            else:
                nf[bevel_layer] = 2
                nf[zone_layer] = next_zone
                if shared_rim == 0:
                    nf[rim_layer] = 0

        if not is_planar_corner:
            next_zone += 1
            _orient_3d_bevel_island(island, island_set, mw, layers, layout, sheets)

    degen_faces, overlap_verts = _detect_bevel_degeneracy(new_faces, mw)
    warnings = []
    if degen_faces or overlap_verts:
        warnings.append("倒角存在重叠点或极窄退化面，建议调小宽度或开启“钳制重叠”")

    # Expand planar corner bevels across coplanar same-region bars so the entire bar -> bevel -> bar
    # strip gets synchronized continuously with zero seam at the 45-degree boundary!
    sync_scope = set(new_faces) | {f for f in touched_neighbors if f.is_valid and int(f[region_layer]) > 0}
    if planar_sync_seeds:
        seen_p = set(planar_sync_seeds)
        stack_p = list(planar_sync_seeds)
        while stack_p:
            cur = stack_p.pop()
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
                        and nb not in seen_p
                        and len(nb.verts) == 4
                        and nb[bevel_layer] != 2
                        and (nb[sheet_layer], nb[region_layer], nb[rim_layer]) == cur_key
                        and metric_face_normal(nb, mw).dot(cur_n) > 0.999
                    ):
                        seen_p.add(nb)
                        stack_p.append(nb)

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

    bmesh.update_edit_mesh(obj.data, loop_triangles=False, destructive=False)
    return {
        "ok": True,
        "count": len(new_faces),
        "mapped_faces": mapped,
        "warnings": warnings,
        "degen_faces": degen_faces,
        "overlap_verts": overlap_verts,
    }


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
