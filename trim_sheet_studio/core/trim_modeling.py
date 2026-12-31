# -*- coding: utf-8 -*-
"""
Blender BMesh modeling engine for Trim Sheet Studio:
- Parametric orthogonal (Butt-Joint) & 45-degree mitered door/window frame generator
- Trim-aware edge bevel (snaps bevel face width to active Trim strip + auto-assigns region & UVs)
- Pivot-safe snap rotation (90/45 deg) and positive-scale safe mirror with normal & UV preservation
"""

import math
import json
import bpy
import bmesh
from mathutils import Matrix, Vector

from ..schema.layout_schema import get_region_by_id, index_regions_by_id
from ..schema.mesh_attrs import (
    ATTR_FACE_BEVEL,
    ATTR_FACE_RIM,
    ATTR_FACE_SHEET_ID,
    ATTR_FACE_REGION_ID,
    ATTR_FACE_ORIENT,
    ATTR_FACE_FIT_MODE,
    ATTR_FACE_SYNCED_U,
    ATTR_FACE_SYNCED_V,
    ATTR_FACE_ZONE,
    ATTR_FACE_UV,
    ATTR_EDGE_AUTOCUT,
    INT_TO_FIT_MODE,
    copy_face_tss_attrs,
    ensure_bmesh_layers,
    decode_orient,
    encode_orient,
)
from ..utils.uv_compat import ensure_bmesh_uv_layer, channel_id, uv_channels, bound_uv
from .layout_service import (
    build_sheet_layout_map,
    ensure_trim_material_for_image,
    get_image_sheet_id,
    resolve_layout_for_face,
)
from .modeling_preflight import (
    analyze_island_planarity,
    analyze_strip_island_for_tube,
    check_non_singular_metric_matrix,
    count_non_manifold_edges,
    extract_island_boundary_loops,
    find_external_shared_boundary_edges,
    find_turn_closure,
    metric_face_area,
    metric_face_normal,
    split_face_islands,
    validate_faces_layouts,
    verify_post_build_integrity,
)
from .quad_slicer import stage_sync, _find_dissolvable_autocut_edges, dissolve_autocut_edges_in_bm
from .ring_topology import get_quad_frame
from .transaction import draft, commit_group, material_slot, metric_matrix, unit_scale
from .trim_modeling_math import (
    build_trim_frame_recipe,
    classify_boundary_loops_2d,
    compute_path_strip_geometry,
    compute_strip_to_tube_geometry,
    compute_strip_turn_geometry,
    resolve_region_strip_width,
    snap_angle_deg,
)
from .uv_mapper import map_non_quad_face_uv


def _resolve_sheet_and_region(layout, region_id, image=None):
    """
    Resolve target Trim image, sheet ID, and region dict strictly:
    - When `region_id > 0` is explicitly requested and missing, returns `reg = None`
      (never silently falls back to region #1).
    - Falls back to the first region only when `region_id` is omitted or `<= 0`.
    """
    img = image
    if img is None and layout and layout.get("image_name"):
        img = bpy.data.images.get(layout["image_name"])
    sid = get_image_sheet_id(img, persist=True) if img is not None else 0
    reg = None
    if layout and layout.get("regions"):
        req_id = int(region_id) if region_id is not None else 0
        if req_id > 0:
            reg = get_region_by_id(layout, req_id)
        else:
            reg = layout["regions"][0]
    return img, sid, reg


def _infer_stored_fit_mode(faces, layers, fallback="FIT_NEAREST"):
    """Preserve a consistent stored fit_mode across target faces when transforming existing Trim meshes."""
    fit_layer = layers.get(ATTR_FACE_FIT_MODE)
    if fit_layer is None or not faces:
        return fallback
    modes = {INT_TO_FIT_MODE.get(int(f[fit_layer])) for f in faces if f.is_valid}
    modes.discard(None)
    modes.discard("NONE")
    if len(modes) == 1:
        return next(iter(modes))
    return fallback


def _sync_or_fallback_uv(
    obj,
    bm,
    layers,
    layout,
    quad_faces,
    non_quad_faces,
    *,
    uv_layer_name="",
    remainder_mode="FIT_NEAREST",
    repeat_mode="REPEAT",
    anchor_mode="START",
    strip_scale_mode="KEEP_ASPECT",
    keep_uv_in_01=True,
    dissolve=True,
    allow_cuts=True,
    sheet_layouts=None,
):
    """
    Map non-quad assigned faces cleanly (honoring per-face `bound_uv` so Lightmap/secondary
    UV layers are never overwritten) and run `stage_sync` on quad + dissolvable autocut faces.
    Never swallows UV/sync errors so callers abort atomically without committing broken geometry.
    """
    mapped = 0
    sheets = sheet_layouts if sheet_layouts is not None else build_sheet_layout_map()
    sheet_layer = layers[ATTR_FACE_SHEET_ID]
    region_layer = layers[ATTR_FACE_REGION_ID]
    orient_layer = layers[ATTR_FACE_ORIENT]
    uv_key_layer = layers[ATTR_FACE_UV]
    autocut_layer = layers[ATTR_EDGE_AUTOCUT]
    channels = uv_channels(bm)
    explicit_uv = ensure_bmesh_uv_layer(bm, uv_layer_name) if uv_layer_name else None
    fallback_uv = explicit_uv if explicit_uv is not None else ensure_bmesh_uv_layer(bm, "")
    mw = metric_matrix(obj)

    # When dissolving, autocut-born 3-vert miter corner caps belong to stage_sync, not non-quad fallback
    sync_candidates = [f for f in quad_faces if f.is_valid and int(f[region_layer]) > 0]
    true_non_quads = []
    if non_quad_faces:
        dissolving_tris = set()
        if dissolve:
            dissolve_edges, _scope = _find_dissolvable_autocut_edges(
                bm, layers, list(sync_candidates) + list(non_quad_faces)
            )
            for e in dissolve_edges:
                for lf in e.link_faces:
                    if len(lf.verts) == 3:
                        dissolving_tris.add(lf)
        for nf in non_quad_faces:
            if not nf.is_valid or int(nf[region_layer]) <= 0:
                continue
            if nf in dissolving_tris:
                sync_candidates.append(nf)
            else:
                true_non_quads.append(nf)

    for nf in true_non_quads:
        if not nf.is_valid:
            continue
        rid = int(nf[region_layer])
        if rid <= 0:
            continue
        f_lay = resolve_layout_for_face(int(nf[sheet_layer]), layout, sheets)
        reg = index_regions_by_id(f_lay).get(rid)
        if reg is None:
            continue
        target_uv = explicit_uv if uv_layer_name else bound_uv(nf, layers, channels, fallback_uv)
        # Preserve autocut-born 3-vert miter corner caps' exact UV density & attributes during rigid transforms
        if len(nf.verts) == 3 and any(int(e[autocut_layer]) == 1 for e in nf.edges):
            for e in nf.edges:
                if int(e[autocut_layer]) == 1 and len(e.link_faces) == 2:
                    sib = e.link_faces[0] if e.link_faces[1] == nf else e.link_faces[1]
                    if sib.is_valid and int(sib[region_layer]) == rid and int(sib[sheet_layer]) == int(nf[sheet_layer]):
                        nf[orient_layer] = int(sib[orient_layer])
                        break
            nf[uv_key_layer] = channel_id(target_uv.name)
            mapped += 1
            continue
        nf[uv_key_layer] = channel_id(target_uv.name)
        if map_non_quad_face_uv(nf, reg, f_lay, mw, target_uv, layers):
            mapped += 1

    if sync_candidates:
        rep = stage_sync(
            obj,
            bm,
            layout,
            sync_candidates,
            remainder_mode=remainder_mode,
            repeat_mode=repeat_mode,
            anchor_mode=anchor_mode,
            uv_layer_name=uv_layer_name,
            strip_scale_mode=strip_scale_mode,
            keep_uv_in_01=keep_uv_in_01,
            sheet_layouts=sheets,
            dissolve=dissolve,
            allow_cuts=allow_cuts,
            resize_mode="NONE",
        )
        mapped += int(rep.get("mapped_faces", 0))
    return mapped


def _capture_quad_orient_anchors(faces, layers, mw, *, use_synced_pair=False):
    """Capture geometric U-edge anchors for assigned quads before rotation or mirror."""
    region_layer = layers[ATTR_FACE_REGION_ID]
    orient_layer = layers[ATTR_FACE_ORIENT]
    sync_u_layer = layers.get(ATTR_FACE_SYNCED_U)
    sync_v_layer = layers.get(ATTR_FACE_SYNCED_V)
    lin = mw.to_3x3()
    anchors = {}
    for f in faces:
        if not f.is_valid or len(f.verts) != 4 or int(f[region_layer]) <= 0:
            continue
        if use_synced_pair:
            f_edges = list(f.edges)
            e_pair_0 = (f_edges[0], f_edges[2])
            e_pair_1 = (f_edges[1], f_edges[3])
            su = float(f[sync_u_layer]) if sync_u_layer is not None else 0.0
            sv = float(f[sync_v_layer]) if sync_v_layer is not None else 0.0
            if su > 1e-4 and sv > 1e-4 and abs(su - sv) > 1e-3 * max(su, sv):
                l0 = 0.5 * sum((lin @ (e.verts[1].co - e.verts[0].co)).length for e in e_pair_0)
                l1 = 0.5 * sum((lin @ (e.verts[1].co - e.verts[0].co)).length for e in e_pair_1)
                anchors[f] = e_pair_0 if (abs(l0 - su) + abs(l1 - sv)) <= (abs(l1 - su) + abs(l0 - sv)) else e_pair_1
                continue
            fr = get_quad_frame(f, mw, int(f[orient_layer]))
            if fr is not None:
                anchors[f] = (fr["edges"][0], fr["edges"][2])
        else:
            fr = get_quad_frame(f, mw, int(f[orient_layer]))
            if fr is not None:
                anchors[f] = fr["edges"][0]
    return anchors


def _restore_quad_orient_anchors(anchors, layers, new_mw, *, reversed_winding=False):
    """Adjust `tss_orient` so each quad keeps its original geometric U-edge after rotation or mirror."""
    orient_layer = layers[ATTR_FACE_ORIENT]
    changed = 0
    for f, anchor in anchors.items():
        if not f.is_valid or len(f.verts) != 4:
            continue
        cur_mask = int(f[orient_layer])
        rot, fu, fv = decode_orient(cur_mask)
        new_fr = get_quad_frame(f, new_mw, cur_mask)
        if new_fr is None:
            continue
        if reversed_winding:
            if new_fr["edges"][0] not in anchor:
                f[orient_layer] = encode_orient((rot + 1) % 4, fu, fv)
                changed += 1
        else:
            edges = new_fr["edges"]
            if anchor in edges:
                shift = edges.index(anchor)
                if shift != 0:
                    f[orient_layer] = encode_orient((rot + shift) % 4, fu, fv)
                    changed += 1
    return changed


def _measure_bevel_strip_widths_metric(new_faces, existing_faces):
    """Measure cross-strip bevel widths in world metres (vertices already in metric world space)."""
    widths = []
    for nf in new_faces:
        if not nf.is_valid or len(nf.verts) != 4:
            continue
        # Cross edges connect the two boundary edges (touching original adjacent faces or bevel strips);
        # for single-segment bevels, edges not shared with existing_faces are cross edges when available.
        non_adj = [
            e for e in nf.edges if not any(lf in existing_faces for lf in e.link_faces)
        ]
        cand = non_adj if non_adj else list(nf.edges)
        lens = [(e.verts[1].co - e.verts[0].co).length for e in cand]
        if lens:
            widths.append(min(lens))
    return widths


def create_trim_frame_object(
    context,
    layout,
    region_id=1,
    *,
    side_region_id=0,
    frame_type="DOOR_3",
    corner_style="BUTT_JOINT",
    width_m=1.2,
    height_m=2.2,
    depth_m=0.25,
    bar_width_m=0.25,
    snap_bar_width=True,
    mullion_v=0,
    mullion_h=0,
    pivot="BOTTOM_LEFT",
    image=None,
    uv_layer_name="",
    remainder_mode="STRICT_CROP",
    repeat_mode="REPEAT",
    anchor_mode="START",
    strip_scale_mode="KEEP_ASPECT",
    keep_uv_in_01=True,
    auto_assign_material=True,
    location=None,
    name=None,
):
    """
    Create a parametric 3D door/window frame pre-assigned to the active Trim Sheet & 1:1 UVs.
    Builds, stages, and validates completely off-scene before linking or changing Edit Mode,
    respects scene `unit_scale`, assigns valid `tss_zone` IDs, and supports optional `side_region_id`
    for narrow depth reveal faces (`DEPTH_SIDE`).
    """
    img, sid, reg = _resolve_sheet_and_region(layout, region_id, image=image)
    if reg is None:
        if region_id and int(region_id) > 0:
            return {"ok": False, "error": f"指定的区块 #{int(region_id)} 不存在，请检查当前图组分区"}
        return {"ok": False, "error": "当前图组没有可用区块，请先初始化 Trim 布局"}

    side_reg = reg
    req_side = int(side_region_id) if side_region_id is not None else 0
    if req_side > 0:
        side_reg = get_region_by_id(layout, req_side)
        if side_reg is None:
            return {"ok": False, "error": f"指定的侧面区块 #{req_side} 不存在，请检查当前图组分区"}

    eff_bw = float(bar_width_m)
    if snap_bar_width:
        max_bw = min(float(width_m) * 0.45, float(height_m) * (0.45 if frame_type == "WINDOW_4" else 0.80))
        eff_bw = resolve_region_strip_width(reg, fallback=bar_width_m, max_width=max_bw)

    recipe = build_trim_frame_recipe(
        width_m=width_m,
        height_m=height_m,
        depth_m=depth_m,
        bar_width_m=eff_bw,
        frame_type=frame_type,
        corner_style=corner_style,
        mullion_v=mullion_v,
        mullion_h=mullion_h,
        pivot=pivot,
        tile_mode=reg.get("tile_mode", "TILE_U"),
    )

    scene = getattr(context, "scene", None)
    inv_u = 1.0 / max(1e-6, float(unit_scale(scene)))
    scaled_verts = [(vx * inv_u, vy * inv_u, vz * inv_u) for vx, vy, vz in recipe["verts"]]

    default_name = "TSS_WindowFrame" if recipe["meta"]["frame_type"] == "WINDOW_4" else "TSS_DoorFrame"
    obj_name = name or default_name

    # Stage completely off-scene so any error leaves zero orphan objects/meshes and preserves Edit Mode
    mesh = bpy.data.meshes.new(obj_name)
    obj = bpy.data.objects.new(obj_name, mesh)
    try:
        mesh.from_pydata(scaled_verts, [], recipe["faces"])
        mesh.update()

        mat_idx = None
        mats_to_append = ()
        mat_name = ""
        if auto_assign_material and img is not None:
            mat = ensure_trim_material_for_image(img, uv_name=uv_layer_name)
            if mat is not None:
                mat_idx, mats_to_append = material_slot(obj, mat)
                mat_name = mat.name

        main_rid = int(reg["id"])
        side_rid = int(side_reg["id"])
        side_tile_mode = str(side_reg.get("tile_mode") or "TILE_U")
        main_tile_mode = str(reg.get("tile_mode") or "TILE_U")

        with draft(obj) as bm:
            bm.faces.ensure_lookup_table()
            if uv_layer_name and bm.loops.layers.uv.get(uv_layer_name) is None:
                bm.loops.layers.uv.new(uv_layer_name)
            layers = ensure_bmesh_layers(bm)
            sheet_layer = layers[ATTR_FACE_SHEET_ID]
            region_layer = layers[ATTR_FACE_REGION_ID]
            orient_layer = layers[ATTR_FACE_ORIENT]
            zone_layer = layers[ATTR_FACE_ZONE]

            for face, rot_steps, surf in zip(bm.faces, recipe["face_orients"], recipe["face_surfaces"]):
                use_side = (surf == "DEPTH_SIDE" and side_rid != main_rid)
                f_rid = side_rid if use_side else main_rid
                f_rot = int(rot_steps)
                if use_side and (side_tile_mode == "TILE_V") != (main_tile_mode == "TILE_V"):
                    f_rot = (f_rot + 1) % 4
                face[sheet_layer] = sid
                face[region_layer] = f_rid
                face[orient_layer] = encode_orient(f_rot, 0, 0)
                face[zone_layer] = 2 if use_side else 1
                if mat_idx is not None:
                    face.material_index = mat_idx

            rep = stage_sync(
                obj,
                bm,
                layout,
                list(bm.faces),
                remainder_mode=remainder_mode,
                repeat_mode=repeat_mode,
                anchor_mode=anchor_mode,
                uv_layer_name=uv_layer_name,
                strip_scale_mode=strip_scale_mode,
                keep_uv_in_01=keep_uv_in_01,
                dissolve=False,
                resize_mode="NONE",
            )
            commit_group([(obj, bm, mats_to_append)])
    except (ValueError, RuntimeError) as exc:
        bpy.data.objects.remove(obj, do_unlink=True)
        bpy.data.meshes.remove(mesh)
        return {"ok": False, "error": str(exc)}

    # All staging & UV sync succeeded: now link to scene cleanly
    if context.active_object is not None and context.active_object.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")

    col = getattr(context, "collection", None) or context.scene.collection
    col.objects.link(obj)
    if location is not None:
        obj.location = Vector(location)
    elif hasattr(context, "scene") and getattr(context.scene, "cursor", None) is not None:
        obj.location = context.scene.cursor.location.copy()

    for other in list(context.selected_objects):
        try:
            other.select_set(False)
        except RuntimeError:
            pass
    obj.select_set(True)
    context.view_layer.objects.active = obj
    context.view_layer.update()

    meta_out = {
        **recipe["meta"],
        "region_id": main_rid,
        "side_region_id": side_rid,
        "sheet_id": sid,
    }
    obj["tss_frame_recipe"] = json.dumps(meta_out, ensure_ascii=False)
    return {
        "ok": True,
        "object": obj,
        "object_name": obj.name,
        "region_id": main_rid,
        "side_region_id": side_rid,
        "bar_width_m": recipe["meta"]["bar_width_m"],
        "face_count": len(obj.data.polygons),
        "mapped_faces": int(rep.get("mapped_faces", 0)),
        "material_assigned": mat_name,
        "meta": meta_out,
    }


def _planned_material_slot(obj, image, uv_name, enabled):
    """Reserve the index for staged faces without creating an ID on cancel."""
    if not enabled or image is None:
        return None
    if obj.data.materials:
        existing = ensure_trim_material_for_image(image, uv_name=uv_name, create=False)
        if existing is not None:
            return material_slot(obj, existing)[0]
    return len(obj.data.materials)


def _commit_modeling(obj, bm, image, uv_name, slot):
    """Resolve the actual material only after geometry and UV validation."""
    if slot is None:
        commit_group([(obj, bm, ())])
        return ""
    mat = ensure_trim_material_for_image(image, uv_name=uv_name)
    index, materials = material_slot(obj, mat)
    if index != slot:
        raise ValueError("建模期间材质槽发生变化，已取消本次操作")
    commit_group([(obj, bm, materials)])
    return mat.name


def select_modeling_result(bm, mode, elements):
    """Replace the selection, including Blender's active element and history."""
    bm.select_history.clear()
    bm.faces.active = None
    for domain in (bm.faces, bm.edges, bm.verts):
        for elem in domain:
            if elem.select:
                elem.select_set(False)
    bm.select_mode = {mode}
    active = None
    for elem in elements:
        if elem.is_valid and not elem.hide:
            elem.select_set(True)
            active = elem
    bm.select_flush_mode()
    if active is not None:
        bm.select_history.add(active)
        if mode == "FACE":
            bm.faces.active = active


def bevel_trim_edges(
    obj,
    layout,
    region_id=0,
    *,
    width_m=0.05,
    snap_to_region_width=True,
    segments=1,
    clamp_overlap=True,
    image=None,
    uv_layer_name="",
    remainder_mode="STRICT_CROP",
    repeat_mode="REPEAT",
    anchor_mode="START",
    strip_scale_mode="KEEP_ASPECT",
    keep_uv_in_01=True,
    auto_assign_material=True,
):
    """
    Bevel selected Edit-Mode edges in exact metric world space (`offset_type='WIDTH'`),
    making bevel face width invariant to non-uniform object scale, parent transforms,
    and scene `unit_scale` (e.g. cm=0.01). Assigns newly created bevel faces to `region_id`
    without altering adjacent faces' region tags, and refreshes UVs cleanly.
    """
    if obj is None or obj.type != "MESH":
        return {"ok": False, "error": "请先选中一个网格模型"}
    if obj.mode != "EDIT":
        return {"ok": False, "error": "请在编辑模式下选中要倒角的边"}

    img, sid, reg = _resolve_sheet_and_region(layout, region_id, image=image)
    if reg is None:
        if region_id and int(region_id) > 0:
            return {"ok": False, "error": f"指定的区块 #{int(region_id)} 不存在，请检查当前图组分区"}
        return {"ok": False, "error": "当前图组没有可用区块，请先初始化 Trim 布局"}
    rid = int(reg["id"])
    tile_mode = str(reg.get("tile_mode") or "TILE_U")

    eff_width_m = (
        resolve_region_strip_width(reg, fallback=width_m)
        if snap_to_region_width
        else max(0.002, float(width_m))
    )
    seg_count = max(1, min(8, int(segments)))

    mw = metric_matrix(obj)
    if abs(mw.to_3x3().determinant()) < 1e-12:
        return {"ok": False, "error": "物体世界变换矩阵奇异（存在零缩放），无法计算真实世界倒角宽度"}
    mw_inv = mw.inverted()

    mat_idx = _planned_material_slot(obj, img, uv_layer_name, auto_assign_material)

    try:
        with draft(obj) as bm:
            layers = ensure_bmesh_layers(bm)
            sheet_layer = layers[ATTR_FACE_SHEET_ID]
            region_layer = layers[ATTR_FACE_REGION_ID]
            orient_layer = layers[ATTR_FACE_ORIENT]
            zone_layer = layers[ATTR_FACE_ZONE]

            sel_edges = [e for e in bm.edges if e.select]
            if not sel_edges:
                return {"ok": False, "error": "请在编辑模式下先选中需要倒角的边"}

            next_zone = max((int(f[zone_layer]) for f in bm.faces), default=0) + 1
            existing_faces = set(bm.faces)

            # Perform bevel in 1:1 metric world space so non-uniform scale & scene unit_scale are exact
            for v in bm.verts:
                v.co = mw @ v.co
            bm.normal_update()

            ret = bmesh.ops.bevel(
                bm,
                geom=sel_edges,
                offset=eff_width_m,
                offset_type="WIDTH",
                segments=seg_count,
                profile=0.5,
                affect="EDGES",
                clamp_overlap=bool(clamp_overlap),
            )
            new_faces = [f for f in ret.get("faces", ()) if f.is_valid and f not in existing_faces]
            if not new_faces:
                return {"ok": False, "error": "倒角未生成新面，请确认选中的是可倒角网格边"}

            affected_faces = {
                f
                for nf in new_faces
                for f in (nf, *(adj for e in nf.edges for adj in e.link_faces))
                if f.is_valid
            }
            if any(
                f.calc_area() < 1e-9 or any(e.calc_length() < 1e-6 for e in f.edges)
                for f in affected_faces
            ):
                return {
                    "ok": False,
                    "error": f"倒角宽度（{eff_width_m*100:g}cm）过大导致相邻面退化为零面积，请缩小倒角宽度或换用更窄的 Trim 区块",
                }

            measured_widths = _measure_bevel_strip_widths_metric(new_faces, existing_faces)
            actual_min_w = min(measured_widths) if measured_widths else eff_width_m
            actual_max_w = max(measured_widths) if measured_widths else eff_width_m
            expected_seg_w = eff_width_m / float(seg_count)
            clamped = bool(measured_widths) and (actual_min_w < expected_seg_w - 5e-4)

            # Transform back cleanly to local object coordinates (without touching obj.scale!)
            for v in bm.verts:
                v.co = mw_inv @ v.co
            bm.normal_update()

            bevel_layer = layers[ATTR_FACE_BEVEL]
            autocut_layer = layers[ATTR_EDGE_AUTOCUT]
            new_face_set = set(new_faces)
            for nf in new_faces:
                for e in nf.edges:
                    if e[autocut_layer]:
                        e[autocut_layer] = 0
                nf[sheet_layer] = sid
                nf[region_layer] = rid
                ext_adj = [
                    adj for e in nf.edges for adj in e.link_faces
                    if adj.is_valid and adj not in new_face_set
                ]
                is_planar = (
                    len(nf.verts) == 4
                    and bool(ext_adj)
                    and all(adj.normal.dot(nf.normal) > 0.999 for adj in ext_adj)
                )
                if len(nf.verts) != 4:
                    nf[bevel_layer] = 3
                elif is_planar:
                    nf[bevel_layer] = 1
                else:
                    nf[bevel_layer] = 2
                rot_steps = 0
                if len(nf.verts) == 4:
                    fr = get_quad_frame(
                        nf,
                        mw,
                        0,
                        rim_layer=layers[ATTR_FACE_RIM],
                        bevel_layer=bevel_layer,
                        sheet_layer=sheet_layer,
                        region_layer=region_layer,
                    )
                    if fr is not None:
                        if tile_mode == "TILE_U" and fr["len_v"] > fr["len_u"] + 1e-4:
                            rot_steps = 1
                        elif tile_mode == "TILE_V" and fr["len_u"] > fr["len_v"] + 1e-4:
                            rot_steps = 1
                nf[orient_layer] = encode_orient(rot_steps, 0, 0)
                nf[zone_layer] = next_zone
                if mat_idx is not None:
                    nf.material_index = mat_idx

            touched_rebuilt = {
                adj
                for nf in new_faces
                for e in nf.edges
                for adj in e.link_faces
                if adj.is_valid and adj not in new_face_set and int(adj[region_layer]) > 0
            }

            # Never propagate bevel cuts through adjacent panels. Refresh the
            # neighboring UVs with their original crop policy, without slicing.
            mapped = 0
            for faces, crop in ((new_faces, remainder_mode), (touched_rebuilt, "STRICT_CROP")):
                if faces:
                    mapped += _sync_or_fallback_uv(
                        obj, bm, layers, layout,
                        [f for f in faces if len(f.verts) == 4],
                        [f for f in faces if len(f.verts) != 4],
                        uv_layer_name=uv_layer_name,
                        remainder_mode=crop,
                        repeat_mode=repeat_mode,
                        anchor_mode=anchor_mode,
                        strip_scale_mode=strip_scale_mode,
                        keep_uv_in_01=keep_uv_in_01,
                        dissolve=False,
                        allow_cuts=False,
                    )
            select_modeling_result(bm, "FACE", new_faces)
            quad_count = sum(len(f.verts) == 4 for f in new_faces)
            mat_name = _commit_modeling(obj, bm, img, uv_layer_name, mat_idx)
            return {
                "ok": True,
                "bevel_faces": len(new_faces),
                "quad_faces": quad_count,
                "cap_faces": len(new_faces) - quad_count,
                "mapped_faces": mapped,
                "width_m": eff_width_m,
                "actual_width_range_m": [round(actual_min_w, 6), round(actual_max_w, 6)],
                "clamped": clamped,
                "region_id": rid,
                "material_assigned": mat_name,
            }
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


def snap_rotate_trim_object(
    obj,
    *,
    axis="Z",
    angle_deg=90.0,
    layout=None,
    uv_layer_name="",
    remainder_mode="FIT_NEAREST",
    repeat_mode="REPEAT",
    anchor_mode="START",
    strip_scale_mode="KEEP_ASPECT",
    keep_uv_in_01=True,
):
    """
    Incrementally rotate a Trim object (or selected Edit-Mode geometry) around Object Origin
    by exact modular steps (e.g. +/-90 deg, +/-45 deg) without drifting Object Origin, scale,
    or local U-edge texture orientation (`tss_orient`).
    """
    if obj is None or obj.type != "MESH":
        return {"ok": False, "error": "请先选中一个网格模型"}
    axis_char = str(axis or "Z").upper()
    if axis_char not in ("X", "Y", "Z"):
        return {"ok": False, "error": f"无效旋转轴: {axis}"}

    rad = math.radians(float(angle_deg))
    rot3 = Matrix.Rotation(rad, 3, axis_char)

    if obj.mode != "EDIT":
        can_adjust_orient = (
            obj.data.users == 1
            and not obj.library
            and not obj.data.library
            and not obj.data.shape_keys
            and obj.data.attributes.get(ATTR_FACE_REGION_ID) is not None
        )
        old_edge_vert_keys = {}
        if can_adjust_orient:
            old_mw = metric_matrix(obj)
            with draft(obj) as bm_pre:
                layers_pre = ensure_bmesh_layers(bm_pre)
                region_layer = layers_pre[ATTR_FACE_REGION_ID]
                orient_layer = layers_pre[ATTR_FACE_ORIENT]
                bm_pre.verts.index_update()
                for f_idx, f in enumerate(bm_pre.faces):
                    if len(f.verts) == 4 and int(f[region_layer]) > 0:
                        fr = get_quad_frame(f, old_mw, int(f[orient_layer]))
                        if fr is not None:
                            e0 = fr["edges"][0]
                            old_edge_vert_keys[f_idx] = frozenset((e0.verts[0].index, e0.verts[1].index))

        if obj.rotation_mode == "QUATERNION":
            q = (rot3 @ obj.rotation_quaternion.to_matrix()).to_quaternion()
            obj.rotation_quaternion = q
        elif obj.rotation_mode == "AXIS_ANGLE":
            aa_mat = rot3 @ obj.matrix_local.to_3x3().normalized()
            ax, ang = aa_mat.to_quaternion().to_axis_angle()
            obj.rotation_axis_angle = (ang, ax.x, ax.y, ax.z)
        else:
            eul = (rot3 @ obj.rotation_euler.to_matrix()).to_euler(obj.rotation_mode)
            eul.x = math.radians(snap_angle_deg(math.degrees(eul.x), 0.0))
            eul.y = math.radians(snap_angle_deg(math.degrees(eul.y), 0.0))
            eul.z = math.radians(snap_angle_deg(math.degrees(eul.z), 0.0))
            obj.rotation_euler = eul

        if getattr(bpy.context, "view_layer", None) is not None:
            bpy.context.view_layer.update()

        if old_edge_vert_keys:
            new_mw = metric_matrix(obj)
            with draft(obj) as bm_post:
                layers_post = ensure_bmesh_layers(bm_post)
                orient_layer = layers_post[ATTR_FACE_ORIENT]
                bm_post.verts.index_update()
                changed = 0
                for f_idx, f in enumerate(bm_post.faces):
                    ek = old_edge_vert_keys.get(f_idx)
                    if ek is None or len(f.verts) != 4:
                        continue
                    cur_mask = int(f[orient_layer])
                    rot, fu, fv = decode_orient(cur_mask)
                    new_fr = get_quad_frame(f, new_mw, cur_mask)
                    if new_fr is None:
                        continue
                    edge_keys = [frozenset((e.verts[0].index, e.verts[1].index)) for e in new_fr["edges"]]
                    if ek in edge_keys:
                        shift = edge_keys.index(ek)
                        if shift != 0:
                            f[orient_layer] = encode_orient((rot + shift) % 4, fu, fv)
                            changed += 1
                if changed:
                    commit_group([(obj, bm_post, ())])

        return {
            "ok": True,
            "mode": "OBJECT",
            "axis": axis_char,
            "angle_deg": float(angle_deg),
        }

    try:
        with draft(obj) as bm:
            layers = ensure_bmesh_layers(bm)
            region_layer = layers[ATTR_FACE_REGION_ID]
            sel_verts = [v for v in bm.verts if v.select]
            if not sel_verts:
                return {"ok": False, "error": "请在编辑模式下先选中要旋转的面或顶点"}
            sel_set = set(sel_verts)
            touched_faces = [
                f for f in bm.faces if f.is_valid and int(f[region_layer]) > 0 and any(v in sel_set for v in f.verts)
            ]
            mw = metric_matrix(obj)
            orient_anchors = _capture_quad_orient_anchors(touched_faces, layers, mw, use_synced_pair=False)

            bmesh.ops.rotate(bm, cent=Vector((0.0, 0.0, 0.0)), matrix=rot3, verts=sel_verts)
            bm.normal_update()
            _restore_quad_orient_anchors(orient_anchors, layers, mw, reversed_winding=False)

            mapped = 0
            if layout is not None and touched_faces:
                quads = [f for f in touched_faces if len(f.verts) == 4]
                non_quads = [f for f in touched_faces if len(f.verts) != 4]
                eff_mode = _infer_stored_fit_mode(quads, layers, fallback=remainder_mode)
                mapped = _sync_or_fallback_uv(
                    obj,
                    bm,
                    layers,
                    layout,
                    quads,
                    non_quads,
                    uv_layer_name=uv_layer_name,
                    remainder_mode=eff_mode,
                    repeat_mode=repeat_mode,
                    anchor_mode=anchor_mode,
                    strip_scale_mode=strip_scale_mode,
                    keep_uv_in_01=keep_uv_in_01,
                    dissolve=False,
                )
            commit_group([(obj, bm, ())])
            return {
                "ok": True,
                "mode": "EDIT",
                "axis": axis_char,
                "angle_deg": float(angle_deg),
                "rotated_verts": len(sel_verts),
                "mapped_faces": mapped,
            }
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


def mirror_trim_object(
    obj,
    *,
    axis="X",
    layout=None,
    uv_layer_name="",
    remainder_mode="FIT_NEAREST",
    repeat_mode="REPEAT",
    anchor_mode="START",
    strip_scale_mode="KEEP_ASPECT",
    keep_uv_in_01=True,
):
    """
    Mirror local mesh geometry around Object Origin along X/Y/Z while keeping object scale
    strictly positive, automatically reversing mirrored face winding to keep normals outward,
    preserving UV bindings & autocut miter corner caps, and refreshing Trim UVs atomically.
    """
    if obj is None or obj.type != "MESH":
        return {"ok": False, "error": "请先选中一个网格模型"}
    axis_char = str(axis or "X").upper()
    axis_map = {"X": 0, "Y": 1, "Z": 2}
    if axis_char not in axis_map:
        return {"ok": False, "error": f"无效镜像轴: {axis}"}
    axis_idx = axis_map[axis_char]

    try:
        with draft(obj) as bm:
            layers = ensure_bmesh_layers(bm)
            region_layer = layers[ATTR_FACE_REGION_ID]
            is_edit = obj.mode == "EDIT"
            if is_edit:
                target_verts = [v for v in bm.verts if v.select]
                if not target_verts:
                    return {"ok": False, "error": "请在编辑模式下先选中要镜像的面或顶点"}
                vset = set(target_verts)
                target_faces = [f for f in bm.faces if all(v in vset for v in f.verts)]
            else:
                target_verts = list(bm.verts)
                target_faces = list(bm.faces)
                if not target_verts:
                    return {"ok": False, "error": "当前网格没有任何顶点"}

            mw = metric_matrix(obj)
            old_u_edges = _capture_quad_orient_anchors(target_faces, layers, mw, use_synced_pair=True)

            for v in target_verts:
                v.co[axis_idx] = -v.co[axis_idx]
            if target_faces:
                bmesh.ops.reverse_faces(bm, faces=target_faces)
            bm.normal_update()

            _restore_quad_orient_anchors(old_u_edges, layers, mw, reversed_winding=True)

            assigned_faces = [f for f in target_faces if f.is_valid and int(f[region_layer]) > 0]
            mapped = 0
            if layout is not None and assigned_faces:
                quads = [f for f in assigned_faces if len(f.verts) == 4]
                non_quads = [f for f in assigned_faces if len(f.verts) != 4]
                eff_mode = _infer_stored_fit_mode(quads, layers, fallback=remainder_mode)
                mapped = _sync_or_fallback_uv(
                    obj,
                    bm,
                    layers,
                    layout,
                    quads,
                    non_quads,
                    uv_layer_name=uv_layer_name,
                    remainder_mode=eff_mode,
                    repeat_mode=repeat_mode,
                    anchor_mode=anchor_mode,
                    strip_scale_mode=strip_scale_mode,
                    keep_uv_in_01=keep_uv_in_01,
                    dissolve=False,
                )
            commit_group([(obj, bm, ())])
            return {
                "ok": True,
                "mode": "EDIT" if is_edit else "OBJECT",
                "axis": axis_char,
                "mirrored_faces": len(target_faces),
                "mapped_faces": mapped,
            }
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


def _pick_orient_for_world_axis(face, mw, desired_dir, tile_mode="TILE_U", match_axis=None, exact_sign=False):
    """
    Pick an `encode_orient(rot, 0, 0)` mask for a 4-vert face so its lengthwise Trim axis
    aligns with `desired_dir` (in 1:1 metric world space).
    - `match_axis`: explicitly 'U' or 'V' (if None, derived from `tile_mode`: 'V' for TILE_V else 'U').
    - `exact_sign=True`: maximize signed dot product (strictly preserves consistent sign around 360° tubes).
    """
    if face is None or not face.is_valid or len(face.verts) != 4:
        return 0
    tgt = Vector(desired_dir)
    if tgt.length < 1e-8:
        return 0
    tgt.normalize()
    axis_key = match_axis if match_axis in ("U", "V") else ("V" if str(tile_mode or "TILE_U") == "TILE_V" else "U")
    best_rot = 0
    best_score = -2.0
    for rot in (0, 1, 2, 3):
        fr = get_quad_frame(face, mw, encode_orient(rot, 0, 0))
        if fr is None:
            continue
        c = fr["corners"]
        if axis_key == "U":
            vec = (mw @ c[1].co) - (mw @ c[0].co)
        else:
            vec = (mw @ c[3].co) - (mw @ c[0].co)
        if vec.length < 1e-8:
            continue
        vec.normalize()
        score = vec.dot(tgt) if exact_sign else abs(vec.dot(tgt))
        if score > best_score:
            best_score = score
            best_rot = rot
    return encode_orient(best_rot, 0, 0)


def _select_turn_boundary_edge(bm):
    """Resolve the single boundary end edge of a quad strip in Edit Mode."""
    sel_edges = [e for e in bm.edges if e.select]
    if not sel_edges:
        return None, None, "请在编辑模式下选中条带末端的一条端边"
    boundary_sel = [e for e in sel_edges if len(e.link_faces) == 1]
    if len(sel_edges) == 1:
        if not boundary_sel:
            return None, None, "选中的边不是条带末端开口边，请选中条带一端的边界边"
        e_end = sel_edges[0]
    elif len(boundary_sel) == 1:
        e_end = boundary_sel[0]
    else:
        return None, None, "请每次只选中条带末端的一条端边进行转折"
    src_face = e_end.link_faces[0]
    if len(src_face.verts) != 4:
        return None, None, "仅支持从四边面条带端边执行转折"
    return e_end, src_face, ""


def _resolve_turn_inheritance(src_face, layers, layout, sheets, fallback_sid, fallback_reg, fallback_mat_idx):
    """Resolve inherited Trim region, sheet, material, and tile_mode for turned strip faces."""
    src_sid = int(src_face[layers[ATTR_FACE_SHEET_ID]])
    src_rid = int(src_face[layers[ATTR_FACE_REGION_ID]])
    eff_sid, eff_rid, eff_mat_idx = src_sid, src_rid, src_face.material_index
    used_fallback_mat = False
    if eff_rid <= 0 and fallback_reg is not None:
        eff_sid = fallback_sid
        eff_rid = int(fallback_reg["id"])
        if fallback_mat_idx is not None:
            eff_mat_idx = fallback_mat_idx
            used_fallback_mat = True
    eff_reg = None
    if layout is not None and eff_rid > 0:
        f_lay = resolve_layout_for_face(eff_sid, layout, sheets)
        eff_reg = index_regions_by_id(f_lay).get(eff_rid)
    tile_mode = str(eff_reg.get("tile_mode") or "TILE_U") if eff_reg is not None else "TILE_U"
    return eff_sid, eff_rid, eff_mat_idx, used_fallback_mat, tile_mode


def _cut_inset_corner(face, near, far, sides, lengths, width, layers):
    """Expose a W-wide attachment edge, preserving the two face bindings and winding."""
    if all(abs(length - width) <= max(1e-5, width * 1e-5) for length in lengths):
        return (sides[0].other_vert(near), near), []
    cuts = [
        bmesh.utils.edge_split(edge, vert, width / length)[1]
        for edge, vert, length in zip(sides, (near, far), lengths)
    ]
    other, _ = bmesh.utils.face_split(face, *cuts)
    copy_face_tss_attrs(face, other, layers)
    other.material_index = face.material_index
    other.smooth = face.smooth
    return (cuts[0], near), [face, other]


def _build_turn_inset_square(
    bm,
    src_face,
    v_p0_c,
    v_p1_c,
    e_side_p0,
    e_side_p1,
    len_p0,
    len_p1,
    plan,
    layers,
    closure,
):
    """
    Execute SQUARE_CORNER + INSET safely:
    - Rejects welded side edges (prevents 5-gons & 3-face non-manifold edges).
    - If `src_face` is already a W x W square, attaches directly off its free side edge without re-cutting.
    - Otherwise splits `src_face` at distance W from the end edge so total outer width stays exact!
    """
    width_m = float(plan["width_m"])
    min_src_len = min(len_p0, len_p1)
    tol = max(1e-5, width_m * 1e-5)
    already_square = all(abs(length - width_m) <= tol for length in (len_p0, len_p1))
    if not already_square and min_src_len <= width_m + tol:
        return {
            "ok": False,
            "error": f"原条带长度（{min_src_len*100:.1f}cm）小于带宽（{width_m*100:.1f}cm），无法内切等宽拐角；请先加长条带或在浮窗切换“外延拐角”",
        }

    if plan["turn_direction"] == "LEFT":
        v_p0_c, v_p1_c = v_p1_c, v_p0_c
        e_side_p0, e_side_p1 = e_side_p1, e_side_p0
        len_p0, len_p1 = len_p1, len_p0
    sides = (e_side_p0, e_side_p1)
    welded = [e.index for e in (sides[:1] if already_square else sides) if not e.is_boundary]
    if welded:
        return {
            "ok": False,
            "conflict_edge_indices": welded,
            "error": "末端侧边已与其他面焊接，内切会切坏邻面或产生三面共边；请改用“外延拐角”或先分离该条带",
        }
    base_pair, modified = _cut_inset_corner(
        src_face, v_p0_c, v_p1_c, sides, (len_p0, len_p1), width_m, layers
    )
    if closure:
        near, far, depth = closure["near"], closure["far"], closure["depth"]
        target_sides = [next(e for e in v.link_edges if other not in e.verts)
                        for v, other in ((near, far), (far, near))]
        end_pair, split = _cut_inset_corner(
            closure["face"], near, far, target_sides, (depth, depth), width_m, layers
        )
        modified.extend(split)
    else:
        # Scale the original edge vector by the metric ratio. Transforming
        # each distant endpoint back from world space introduces skew at F9.
        offset = (v_p0_c.co - v_p1_c.co) * (plan["straight_m"] / width_m)
        end_pair = [bm.verts.new(v.co + offset) for v in base_pair]
    bm_verts = [*base_pair, *end_pair]
    created = [bm.faces.new([bm_verts[idx] for idx in f_ids]) for f_ids in plan["faces"]]
    end_v0 = bm_verts[plan["end_edge"][0]]
    end_v1 = bm_verts[plan["end_edge"][1]]
    return {
        "ok": True,
        "created_faces": created,
        "created_kinds": list(plan["face_kinds"]),
        "modified_faces": modified,
        "end_verts": (end_v0, end_v1),
    }


def _build_turn_direct(bm, src_face, v_p0_c, v_p1_c, e_side_p0, e_side_p1, min_src_len, plan, mw_inv):
    """Execute EXTEND / MITER_45 / FOLD_OUT turns while guarding welded neighbor vertices."""
    width_m = float(plan["width_m"])
    if plan["turn_style"] == "MITER_45" and plan["corner_placement"] == "INSET":
        if min_src_len <= width_m + 1e-3:
            return {
                "ok": False,
                "error": f"原条带长度（{min_src_len*100:.1f}cm）不足以向内斜切 {width_m*100:.1f}cm，请改用“外延拐角”或先加长原条带",
            }

    bm_verts = [v_p0_c, v_p1_c]
    if plan["move_verts"]:
        conflict_edges = []
        for v_idx in plan["move_verts"]:
            v_mv = bm_verts[v_idx]
            if len(v_mv.link_faces) > 1:
                side_e = e_side_p0 if v_idx == 0 else e_side_p1
                if len(side_e.link_faces) > 1:
                    conflict_edges.append(side_e.index)
        if conflict_edges:
            return {
                "ok": False,
                "conflict_edge_indices": conflict_edges,
                "error": "斜接端点与相邻面焊接共用，直接移动会拉坏邻面几何；请改用正交外延或先分离该条带",
            }
        for v_idx, new_pos in plan["move_verts"].items():
            bm_verts[v_idx].co = mw_inv @ Vector(new_pos)

    bm_verts.extend(bm.verts.new(mw_inv @ Vector(pt)) for pt in plan["new_verts"])
    created = [bm.faces.new([bm_verts[idx] for idx in f_ids]) for f_ids in plan["faces"]]
    end_v0 = bm_verts[plan["end_edge"][0]]
    end_v1 = bm_verts[plan["end_edge"][1]]
    return {
        "ok": True,
        "created_faces": created,
        "created_kinds": list(plan["face_kinds"]),
        "modified_faces": [src_face] if plan["move_verts"] else [],
        "end_verts": (end_v0, end_v1),
    }


def prepare_turn_end(bm, edge, layers):
    # Only the terminal run may have been dragged back across a periodic cut.
    # Do not dissolve cuts continuing through a neighbouring strip or shell.
    face = edge.link_faces[0]
    cut = layers[ATTR_EDGE_AUTOCUT]
    if not any(e[cut] for e in face.edges):
        return face
    edges, scope = _find_dissolvable_autocut_edges(bm, layers, [face])
    if not edges or any(f.hide or len(f.verts) != 4 or f[layers[ATTR_FACE_RIM]] for f in scope):
        return face
    # Require a single straight chain, including in the folded-back case.
    eligible = set(edges)
    current, entry = face, edge
    while eligible:
        cross = next(e for e in current.edges if not any(v in entry.verts for v in e.verts))
        if cross not in eligible or any(not e.is_boundary for e in current.edges if e not in (entry, cross)):
            return face
        if any(len(v.link_edges) != 3 or not v.is_boundary for v in cross.verts):
            return face
        eligible.remove(cross)
        current = next(f for f in cross.link_faces if f != current)
        entry = cross
    if any(not e.is_boundary and any(v in entry.verts for v in e.verts) for e in current.edges if e != entry):
        return face
    dissolve_autocut_edges_in_bm(bm, layers, [face])
    bm.normal_update()
    if not edge.is_valid or not edge.is_boundary or len(edge.link_faces[0].verts) != 4:
        raise ValueError("无法安全整理末端切线，已保留原网格")
    return edge.link_faces[0]


def turn_trim_strip(
    obj,
    layout=None,
    *,
    length_m=None,
    turn_direction="RIGHT",
    turn_style="SQUARE_CORNER",
    corner_placement="INSET",
    fold_angle_deg=90.0,
    include_corner=True,
    closure_mode="AUTO",
    interactive=False,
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
    Turn an existing Trim strip cleanly from its selected boundary end edge in Edit Mode:
    - Default `SQUARE_CORNER` + `INSET`: measure from the outer corner, reusing one strip width.
      On reaching the starting tip of a rectangle, join it and select the shared seam.
    - Optional `EXTEND`, `MITER_45`, and `FOLD_OUT` styles.
    - Guards welded neighbor edges against 5-gons & 3-face non-manifold edges, validates layouts/UVs
      before commit, assigns independent zones per new face, and selects the new far end edge.
    """
    if obj is None or obj.type != "MESH":
        return {"ok": False, "error": "请先选中一个网格模型"}
    if obj.mode != "EDIT":
        return {"ok": False, "error": "请在编辑模式下选中条带末端的一条端边后再执行转折"}

    mw, mw_inv, mat_err = check_non_singular_metric_matrix(obj, "快速转折")
    if mat_err:
        return {"ok": False, "error": mat_err}

    sheets = build_sheet_layout_map()
    fallback_img, fallback_sid, fallback_reg = (
        _resolve_sheet_and_region(layout, region_id, image=image) if layout else (image, 0, None)
    )
    fallback_mat_idx = _planned_material_slot(obj, fallback_img, uv_layer_name, auto_assign_material)

    try:
        with draft(obj) as bm:
            layers = ensure_bmesh_layers(bm)
            bm.edges.index_update()
            prev_triple = count_non_manifold_edges(bm)

            e_end, src_face, sel_err = _select_turn_boundary_edge(bm)
            if sel_err:
                return {"ok": False, "error": sel_err}
            if interactive and turn_style == "SQUARE_CORNER" and corner_placement == "INSET":
                src_face = prepare_turn_end(bm, e_end, layers)
            lay_err = validate_faces_layouts([src_face], layers, layout, sheets)
            if lay_err:
                return {"ok": False, "error": lay_err}

            v0, v1 = e_end.verts[0], e_end.verts[1]
            side_e0 = next((e for e in src_face.edges if e != e_end and v0 in e.verts), None)
            side_e1 = next((e for e in src_face.edges if e != e_end and v1 in e.verts), None)
            if side_e0 is None or side_e1 is None:
                return {"ok": False, "error": "无法识别源条带侧边"}

            # Inset geometry is relative to the selected tip. Subtract before
            # transforming so translations cannot change a thin strip's width.
            linear = mw.to_3x3()
            side0 = linear @ (v0.co - side_e0.other_vert(v0).co)
            side1 = linear @ (v1.co - side_e1.other_vert(v1).co)
            src_len_0, src_len_1 = side0.length, side1.length
            fwd_w = (side0 + side1) * 0.5
            if fwd_w.length < 1e-6:
                return {"ok": False, "error": "源条带长度过短，无法确定延伸方向"}
            inset = (
                (turn_style or "SQUARE_CORNER").upper() == "SQUARE_CORNER"
                and (corner_placement or "INSET").upper() == "INSET"
            )
            if inset:
                p0_w, p1_w = Vector(), linear @ (v1.co - v0.co)
                norm_w = fwd_w.cross(p1_w)
                if e_end.link_loops[0].vert != v0:
                    norm_w.negate()
            else:
                p0_w, p1_w = mw @ v0.co, mw @ v1.co
                norm_w = metric_face_normal(src_face, mw)

            plan = compute_strip_turn_geometry(
                tuple(p0_w),
                tuple(p1_w),
                tuple(fwd_w),
                tuple(norm_w),
                length_m=None if inset and closure_mode == "CLOSE" else length_m,
                turn_direction=turn_direction,
                turn_style=turn_style,
                corner_placement=corner_placement,
                fold_angle_deg=fold_angle_deg,
                include_corner=include_corner,
            )
            if plan["swapped"]:
                v_p0_c, v_p1_c = v1, v0
                e_side_p0, e_side_p1 = side_e1, side_e0
                len_p0, len_p1 = src_len_1, src_len_0
            else:
                v_p0_c, v_p1_c = v0, v1
                e_side_p0, e_side_p1 = side_e0, side_e1
                len_p0, len_p1 = src_len_0, src_len_1

            eff_sid, eff_rid, eff_mat_idx, used_fallback_mat, tile_mode = _resolve_turn_inheritance(
                src_face, layers, layout, sheets, fallback_sid, fallback_reg, fallback_mat_idx
            )
            src_uv_key = int(src_face[layers[ATTR_FACE_UV]])
            src_smooth = bool(src_face.smooth)

            closure = None
            if plan["requires_inset_cut"]:
                if closure_mode != "OPEN":
                    snap = min(.001, .01 * plan["width_m"]) if interactive else 0.0
                    closure = find_turn_closure(src_face, e_end, plan, mw, layers, snap=snap)
                    if not closure and closure_mode == "CLOSE":
                        return {"ok": False, "error": "找不到对齐的矩形起边，请检查转折方向、带宽及两条对边的外沿总长"}
                    if closure and closure["offset"].length > 1e-5:
                        shift = linear.inverted() @ closure["offset"]
                        if min(len_p0, len_p1) + closure["offset"].dot(side0.normalized()) <= plan["width_m"]:
                            return {"ok": False, "error": "末段过短，请先对齐端边"}
                        for v in e_end.verts:
                            v.co += shift
                        len_p0 = (linear @ (v_p0_c.co - e_side_p0.other_vert(v_p0_c).co)).length
                        len_p1 = (linear @ (v_p1_c.co - e_side_p1.other_vert(v_p1_c).co)).length
                    if closure and closure_mode == "AUTO" and plan["straight_m"] + max(1e-5, snap) < closure["gap"]:
                        closure = None
                # A rotated object's default world-aligned frame can run across
                # the strip. The selected tip defines its width unambiguously.
                orient = layers[ATTR_FACE_ORIENT]
                if src_face[orient] == 0 and tile_mode in {"TILE_U", "TILE_V"}:
                    frame = get_quad_frame(src_face, mw, 0)
                    along_u = e_end in frame["edges"][::2]
                    if along_u == (tile_mode == "TILE_U"):
                        src_face[orient] = encode_orient(1)
                built = _build_turn_inset_square(
                    bm, src_face, v_p0_c, v_p1_c, e_side_p0, e_side_p1, len_p0, len_p1, plan, layers, closure
                )
            else:
                built = _build_turn_direct(
                    bm, src_face, v_p0_c, v_p1_c, e_side_p0, e_side_p1, min(len_p0, len_p1), plan, mw_inv
                )
            if not built.get("ok"):
                return built

            bm.normal_update()
            created_faces = built["created_faces"]
            created_kinds = built["created_kinds"]
            modified_faces = built["modified_faces"]
            end_v0, end_v1 = built["end_verts"]

            zone_layer = layers[ATTR_FACE_ZONE]
            next_zone = max((int(f[zone_layer]) for f in bm.faces), default=0) + 1
            bar_dir = Vector(plan["bar_axis_long"])
            corner_dir = Vector(plan["corner_axis_long"])

            for nf, kind in zip(created_faces, created_kinds):
                nf[layers[ATTR_FACE_SHEET_ID]] = eff_sid
                nf[layers[ATTR_FACE_REGION_ID]] = eff_rid
                nf[zone_layer] = next_zone
                next_zone += 1  # Independent zone per face avoids false FIT_LOCKED grouping
                if src_uv_key and not uv_layer_name:
                    nf[layers[ATTR_FACE_UV]] = src_uv_key
                nf.material_index = eff_mat_idx
                nf.smooth = src_smooth
                axis_target = corner_dir if kind == "CORNER" else bar_dir
                nf[layers[ATTR_FACE_ORIENT]] = _pick_orient_for_world_axis(nf, mw, axis_target, tile_mode=tile_mode)

            sync_targets = []
            seen_sync = set()
            # Include the entire verified rectangle so the period starts at the
            # same corner as a later whole-frame update, including both caps.
            path = closure["path"] if closure else ()
            for f in list(modified_faces) + list(created_faces) + list(path):
                if f.is_valid and int(f[layers[ATTR_FACE_REGION_ID]]) > 0 and f not in seen_sync:
                    seen_sync.add(f)
                    sync_targets.append(f)

            mapped = 0
            if layout is not None and sync_targets:
                quads = [f for f in sync_targets if len(f.verts) == 4]
                non_quads = [f for f in sync_targets if len(f.verts) != 4]
                mapped = _sync_or_fallback_uv(
                    obj,
                    bm,
                    layers,
                    layout,
                    quads,
                    non_quads,
                    uv_layer_name=uv_layer_name,
                    remainder_mode="STRICT_CROP",
                    repeat_mode=repeat_mode,
                    anchor_mode=anchor_mode,
                    strip_scale_mode=strip_scale_mode,
                    keep_uv_in_01=keep_uv_in_01,
                    dissolve=bool(closure),
                    sheet_layouts=sheets,
                )

            verify_post_build_integrity(bm, prev_triple, sync_targets, layers, layout, uv_layer_name=uv_layer_name)

            far_edge = bm.edges.get((end_v0, end_v1)) if end_v0.is_valid and end_v1.is_valid else None
            if closure:
                if far_edge is None or not far_edge.is_contiguous:
                    return {"ok": False, "error": "未能生成连续的闭合接缝，已取消本次操作"}
            elif far_edge is None or not far_edge.is_boundary:
                return {"ok": False, "error": "无法保留转折末端边，已取消本次操作"}
            select_modeling_result(bm, "EDGE", [far_edge])

            straight = plan.get("straight_m", 1.0 if length_m is None else float(length_m))
            if closure:
                straight = closure["gap"]
            corners = (2 if closure else 1) if inset else 0
            outer_length = straight + corners * plan["width_m"]
            _commit_modeling(obj, bm, fallback_img, uv_layer_name, fallback_mat_idx if used_fallback_mat else None)
            return {
                "ok": True,
                "created_faces": len(created_faces),
                "mapped_faces": mapped,
                "mapped_uv": bool(layout is not None and mapped > 0),
                "width_m": round(float(plan["width_m"]), 6),
                "length_m": round(outer_length if include_corner else straight, 6),
                "straight_m": round(straight, 6),
                "outer_length_m": round(outer_length, 6),
                "closed": bool(closure),
                "turn_style": plan["turn_style"],
                "turn_direction": plan["turn_direction"],
                "corner_placement": plan["corner_placement"],
                "region_id": eff_rid,
            }
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


def remove_replaced_island(bm, island):
    """Remove only geometry orphaned by this replacement, preserving loose guide wires."""
    old_verts = {v for f in island for v in f.verts}
    old_edges = {e for f in island for e in f.edges}
    bmesh.ops.delete(bm, geom=list(island), context="FACES_ONLY")
    orphan_edges = [e for e in old_edges if e.is_valid and not e.link_faces]
    if orphan_edges:
        bmesh.ops.delete(bm, geom=orphan_edges, context="EDGES")
    orphan_verts = [v for v in old_verts if v.is_valid and not v.link_edges and not v.link_faces]
    if orphan_verts:
        bmesh.ops.delete(bm, geom=orphan_verts, context="VERTS")


def _build_tube_for_island(
    bm,
    island,
    info,
    layers,
    layout,
    sheets,
    mw,
    mw_inv,
    *,
    segments,
    roll_mode,
    int_repeats,
    invert_normals,
    smooth_shading,
    cap_ends,
    fallback_sid,
    fallback_reg,
    fallback_mat_idx,
    uv_layer_name,
    next_zone,
):
    """Replace one validated planar rectangular strip island in-place with an exact-TD tube."""
    src_face = info["src_face"]
    eff_sid, eff_rid, eff_mat_idx, used_fallback_mat, tile_mode = _resolve_turn_inheritance(
        src_face, layers, layout, sheets, fallback_sid, fallback_reg, fallback_mat_idx
    )
    src_uv_key = int(src_face[layers[ATTR_FACE_UV]])

    axis_u_w, axis_v_w = info["axis_u_w"], info["axis_v_w"]
    span_u, span_v = info["span_u"], info["span_v"]
    if tile_mode == "TILE_U":
        len_is_u = (roll_mode == "WIDTH")
    elif tile_mode == "TILE_V":
        len_is_u = (roll_mode == "LENGTH")
    else:
        long_is_u = span_u >= span_v
        len_is_u = long_is_u if roll_mode == "WIDTH" else (not long_is_u)

    axis_len_w = axis_u_w if len_is_u else axis_v_w
    axis_wrap_w = axis_v_w if len_is_u else axis_u_w
    wrap_width_m = span_v if len_is_u else span_u
    match_axis = "U" if len_is_u else "V"

    pts_w = info["pts_w"]
    n0 = info["normal"]
    mid_u = 0.5 * (info["u_min"] + info["u_max"])
    mid_v = 0.5 * (info["v_min"] + info["v_max"])
    mid_n = sum(p.dot(n0) for p in pts_w) / float(len(pts_w))
    origin_w = axis_u_w * mid_u + axis_v_w * mid_v + n0 * mid_n

    raw_stations = sorted((p - origin_w).dot(axis_len_w) for p in pts_w)
    axial_positions = [raw_stations[0]]
    for s in raw_stations[1:]:
        if s - axial_positions[-1] > 1e-3:
            axial_positions.append(s)
    if len(axial_positions) < 2:
        half_l = 0.5 * (span_u if len_is_u else span_v)
        axial_positions = [-half_l, half_l]

    recipe = compute_strip_to_tube_geometry(
        tuple(origin_w),
        tuple(axis_len_w),
        tuple(axis_wrap_w),
        axial_positions,
        wrap_width_m,
        segments=segments,
        circumference_repeats=float(int_repeats),
        invert_normals=invert_normals,
        cap_ends=cap_ends,
    )

    remove_replaced_island(bm, island)

    bm_verts = [bm.verts.new(mw_inv @ Vector(pt)) for pt in recipe["verts"]]
    barrel_faces = []
    for f_ids in recipe["barrel_faces"]:
        bf = bm.faces.new([bm_verts[idx] for idx in f_ids])
        bf.smooth = bool(smooth_shading)
        bf[layers[ATTR_FACE_SHEET_ID]] = eff_sid
        bf[layers[ATTR_FACE_REGION_ID]] = eff_rid
        bf[layers[ATTR_FACE_ZONE]] = next_zone
        if src_uv_key and not uv_layer_name:
            bf[layers[ATTR_FACE_UV]] = src_uv_key
        bf.material_index = eff_mat_idx
        barrel_faces.append(bf)

    cap_faces = []
    for c_ids in recipe["cap_faces"]:
        cf = bm.faces.new([bm_verts[idx] for idx in c_ids])
        cf.smooth = False
        cf[layers[ATTR_FACE_SHEET_ID]] = eff_sid
        cf[layers[ATTR_FACE_REGION_ID]] = eff_rid
        cf[layers[ATTR_FACE_ZONE]] = next_zone + 1
        if src_uv_key and not uv_layer_name:
            cf[layers[ATTR_FACE_UV]] = src_uv_key
        cf.material_index = eff_mat_idx
        cap_faces.append(cf)

    bm.normal_update()
    for va_i, vb_i in recipe["seam_edge_vert_pairs"]:
        se = bm.edges.get((bm_verts[va_i], bm_verts[vb_i]))
        if se is not None:
            se.seam = True
    for bf in barrel_faces:
        bf[layers[ATTR_FACE_ORIENT]] = _pick_orient_for_world_axis(
            bf, mw, axis_len_w, tile_mode=tile_mode, match_axis=match_axis, exact_sign=True
        )

    return {
        "barrel_faces": barrel_faces,
        "cap_faces": cap_faces,
        "recipe": recipe,
        "region_id": eff_rid,
        "used_fallback_mat": used_fallback_mat,
    }


def wrap_strip_to_tube(
    obj,
    layout=None,
    *,
    segments=12,
    roll_axis="WIDTH",
    circumference_repeats=1,
    invert_normals=False,
    smooth_shading=True,
    cap_ends=False,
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
    Roll one or more independent flat rectangular quad Trim strips into separate closed, welded,
    exact-texel-density tubes centered on each strip's own centerline (NEVER merges gaps across
    disjoint or parallel strips). Enforces integer circumference repeats (1..8) for exact 1:1 TD.
    """
    if obj is None or obj.type != "MESH":
        return {"ok": False, "error": "请先选中一个网格模型"}

    mw, mw_inv, mat_err = check_non_singular_metric_matrix(obj, "卷成圆管")
    if mat_err:
        return {"ok": False, "error": mat_err}

    roll_mode = str(roll_axis or "WIDTH").upper()
    if roll_mode not in ("WIDTH", "LENGTH"):
        return {"ok": False, "error": f"不支持的卷绕方向: {roll_axis}"}

    raw_rep = float(circumference_repeats)
    int_repeats = int(round(raw_rep))
    if abs(raw_rep - int_repeats) > 1e-4 or int_repeats < 1 or int_repeats > 8:
        return {
            "ok": False,
            "error": "整圈接花仅支持整数周向圈数（1~8 圈），以保证接缝严密与 1:1 像素密度",
        }

    sheets = build_sheet_layout_map()
    fallback_img, fallback_sid, fallback_reg = (
        _resolve_sheet_and_region(layout, region_id, image=image) if layout else (image, 0, None)
    )
    fallback_mat_idx = _planned_material_slot(obj, fallback_img, uv_layer_name, auto_assign_material)

    try:
        with draft(obj) as bm:
            layers = ensure_bmesh_layers(bm)
            prev_triple = count_non_manifold_edges(bm)

            is_edit = obj.mode == "EDIT"
            target_faces = [f for f in bm.faces if f.select] if is_edit else list(bm.faces)
            if not target_faces:
                return {
                    "ok": False,
                    "error": "请在编辑模式下先选中要卷成圆管的平面条带面" if is_edit else "当前网格没有任何面",
                }

            lay_err = validate_faces_layouts(target_faces, layers, layout, sheets)
            if lay_err:
                return {"ok": False, "error": lay_err}

            # Validate EVERY connected island up front before mutating anything in bm
            islands = split_face_islands(target_faces, by_verts=True)
            validated = []
            for island in islands:
                info = analyze_strip_island_for_tube(island, layers, mw)
                if not info.get("ok"):
                    return {"ok": False, "error": info["error"]}
                validated.append((island, info))

            next_zone = max((int(f[layers[ATTR_FACE_ZONE]]) for f in bm.faces), default=0) + 1
            first_tube_zone = next_zone
            all_barrel = []
            all_caps = []
            recipes = []
            used_fallback_mat = False
            last_rid = 0

            for island, info in validated:
                built = _build_tube_for_island(
                    bm,
                    island,
                    info,
                    layers,
                    layout,
                    sheets,
                    mw,
                    mw_inv,
                    segments=segments,
                    roll_mode=roll_mode,
                    int_repeats=int_repeats,
                    invert_normals=invert_normals,
                    smooth_shading=smooth_shading,
                    cap_ends=cap_ends,
                    fallback_sid=fallback_sid,
                    fallback_reg=fallback_reg,
                    fallback_mat_idx=fallback_mat_idx,
                    uv_layer_name=uv_layer_name,
                    next_zone=next_zone,
                )
                next_zone += 2
                all_barrel.extend(built["barrel_faces"])
                all_caps.extend(built["cap_faces"])
                recipes.append(built["recipe"])
                used_fallback_mat = used_fallback_mat or built["used_fallback_mat"]
                last_rid = built["region_id"]

            mapped = 0
            assigned_barrel = [f for f in all_barrel if f.is_valid and int(f[layers[ATTR_FACE_REGION_ID]]) > 0]
            assigned_caps = [f for f in all_caps if f.is_valid and int(f[layers[ATTR_FACE_REGION_ID]]) > 0]
            if layout is not None and (assigned_barrel or assigned_caps):
                mapped = _sync_or_fallback_uv(
                    obj,
                    bm,
                    layers,
                    layout,
                    assigned_barrel,
                    assigned_caps,
                    uv_layer_name=uv_layer_name,
                    remainder_mode="STRICT_CROP",
                    repeat_mode=repeat_mode,
                    anchor_mode=anchor_mode,
                    strip_scale_mode=strip_scale_mode,
                    keep_uv_in_01=keep_uv_in_01,
                    dissolve=False,
                    sheet_layouts=sheets,
                )

            verify_post_build_integrity(
                bm, prev_triple, assigned_barrel + assigned_caps, layers, layout, uv_layer_name=uv_layer_name
            )

            if is_edit:
                # Axial UV cuts may have replaced the original barrel faces.
                zone = layers[ATTR_FACE_ZONE]
                result_faces = (f for f in bm.faces if first_tube_zone <= f[zone] < next_zone)
                select_modeling_result(bm, "FACE", result_faces)

            _commit_modeling(obj, bm, fallback_img, uv_layer_name, fallback_mat_idx if used_fallback_mat else None)
            first_r = recipes[0]
            return {
                "ok": True,
                "tube_count": len(recipes),
                "barrel_faces": len(all_barrel),
                "cap_faces": len(all_caps),
                "mapped_faces": mapped,
                "mapped_uv": bool(layout is not None and mapped > 0),
                "segments": int(first_r["segments"]),
                "radius_m": round(float(first_r["radius_m"]), 6),
                "diameter_m": round(2.0 * float(first_r["radius_m"]), 6),
                "circumference_m": round(float(first_r["circumference_m"]), 6),
                "axial_length_m": round(float(first_r["axial_length_m"]), 6),
                "region_id": last_rid,
            }
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


def _compute_even_thickness_offset_vec(vert, island_set, mw, thickness_m, flip_direction):
    """
    Compute exact Even-Thickness metric world offset vector for a vertex on a non-planar folded shell
    so every incident face receives true perpendicular thickness `thickness_m`.
    """
    sign = 1.0 if flip_direction else -1.0
    unique_normals = []
    for lf in vert.link_faces:
        if lf not in island_set:
            continue
        nf = metric_face_normal(lf, mw)
        if all(nf.dot(ex) < 0.999 for ex in unique_normals):
            unique_normals.append(nf)
    if not unique_normals:
        return Vector((0.0, 0.0, sign * thickness_m)), ""
    if len(unique_normals) == 1:
        return unique_normals[0] * (sign * thickness_m), ""

    if len(unique_normals) == 2:
        n0, n1 = unique_normals[0], unique_normals[1]
        bis = n0 + n1
        if bis.length < 0.35:
            return None, "折弯夹角过锐，等厚实体化会产生尖角过度伸长或自交，请先放缓折角或拆分处理"
        bis.normalize()
        cos_half = max(0.35, bis.dot(n0))
        return bis * (sign * thickness_m / cos_half), ""

    # 3+ planes meeting at a corner: solve exact 3x3 linear system n_i . x = sign * d, clamped safely
    n0, n1, n2 = unique_normals[0], unique_normals[1], unique_normals[2]
    mat_n = Matrix((n0, n1, n2))
    if abs(mat_n.determinant()) > 1e-4:
        rhs = Vector((sign * thickness_m, sign * thickness_m, sign * thickness_m))
        sol = mat_n.inverted() @ rhs
        if sol.length <= 2.8 * thickness_m:
            return sol, ""
    bis = Vector((0.0, 0.0, 0.0))
    for nf in unique_normals:
        bis += nf
    if bis.length < 0.35:
        return None, "折弯角点夹角过锐，无法安全计算等厚实体化偏移"
    bis.normalize()
    cos_min = max(0.4, min(bis.dot(nf) for nf in unique_normals))
    return bis * (sign * thickness_m / cos_min), ""


def _compute_island_solidify_offsets(
    island,
    loops,
    planarity,
    mw,
    *,
    d_out,
    d_in,
    split_outer_inner,
    fill_back,
    flip_direction,
):
    """
    Classify boundary loops (`OUTER` vs `INNER`) and compute exact 1:1 metric offset vectors
    for only the vertices required (omits interior verts when `fill_back=False` -> 0 isolated verts).
    """
    island_set = set(island)
    n_avg = planarity["normal"]
    ref = Vector((0.0, 0.0, 1.0)) if abs(n_avg.z) < 0.9 else Vector((1.0, 0.0, 0.0))
    bx = n_avg.cross(ref).normalized()
    by = n_avg.cross(bx).normalized()
    loops_2d = [[((mw @ v.co).dot(bx), (mw @ v.co).dot(by)) for v in vlist] for vlist, _ in loops]
    loop_classes = classify_boundary_loops_2d(loops_2d)

    outer_verts, inner_verts, edge_roles = set(), set(), {}
    has_inner = False
    for (vlist, elist), info in zip(loops, loop_classes):
        role = info["role"]
        if role == "OUTER":
            outer_verts.update(vlist)
        else:
            has_inner = True
            inner_verts.update(vlist)
        for e_b in elist:
            edge_roles[e_b] = role

    if fill_back:
        needed_verts = list({v for f in island for v in f.verts})
    else:
        needed_verts = list(outer_verts | inner_verts)

    vert_offsets = {}
    if planarity["is_planar"]:
        dir_vec = n_avg if flip_direction else -n_avg
        outer_pts = [mw @ v.co for v in outer_verts]
        inner_pts = [mw @ v.co for v in inner_verts]
        for v in needed_verts:
            if v in outer_verts and v in inner_verts:
                dv = 0.5 * (d_out + d_in)
            elif v in outer_verts:
                dv = d_out
            elif v in inner_verts:
                dv = d_in
            elif (not split_outer_inner) or (not inner_pts) or abs(d_out - d_in) <= 1e-6:
                dv = d_out
            else:
                pw = mw @ v.co
                dist_o = min((pw - op).length for op in outer_pts) if outer_pts else 1.0
                dist_i = min((pw - ip).length for ip in inner_pts) if inner_pts else 1.0
                tot = dist_o + dist_i
                w_in = dist_o / tot if tot > 1e-8 else 0.5
                dv = d_out * (1.0 - w_in) + d_in * w_in
            vert_offsets[v] = dir_vec * dv if dv > 1e-5 else None
    else:
        if split_outer_inner and abs(d_out - d_in) > 1e-5:
            return {
                "ok": False,
                "error": "检测到非共面折弯网格，内外圈分开调厚仅支持平面框体；请关闭“分开调节外/内圈”使用等厚实体化",
            }
        for v in needed_verts:
            vec, err = _compute_even_thickness_offset_vec(v, island_set, mw, d_out, flip_direction)
            if err:
                return {"ok": False, "error": err}
            vert_offsets[v] = vec if (vec is not None and vec.length > 1e-5) else None

    return {
        "ok": True,
        "edge_roles": edge_roles,
        "vert_offsets": vert_offsets,
        "has_inner": has_inner,
    }


def _build_island_solidify_geometry(
    bm,
    island,
    offset_info,
    planarity,
    layers,
    layout,
    sheets,
    mw,
    mw_inv,
    *,
    fill_back,
    flip_direction,
    side_reg,
    side_sid,
    side_mat_idx,
    fallback_reg,
    fallback_sid,
    fallback_mat_idx,
    uv_layer_name,
    next_zone,
):
    """Create back vertices (only for needed_verts), manifold rim quads, and optional back caps for one island."""
    sheet_layer = layers[ATTR_FACE_SHEET_ID]
    region_layer = layers[ATTR_FACE_REGION_ID]
    orient_layer = layers[ATTR_FACE_ORIENT]
    zone_layer = layers[ATTR_FACE_ZONE]
    uv_key_layer = layers[ATTR_FACE_UV]

    front_u_dirs = {}
    front_normals = {}
    newly_assigned_front = []
    used_fallback_mat = False
    for f in island:
        front_normals[f] = metric_face_normal(f, mw)
        if len(f.verts) == 4:
            fr = get_quad_frame(f, mw, int(f[orient_layer]))
            if fr is not None:
                front_u_dirs[f] = ((mw @ fr["corners"][1].co) - (mw @ fr["corners"][0].co)).normalized()
        if int(f[region_layer]) <= 0 and fallback_reg is not None:
            f[sheet_layer] = fallback_sid
            f[region_layer] = int(fallback_reg["id"])
            f[zone_layer] = next_zone
            if fallback_mat_idx is not None:
                f.material_index = fallback_mat_idx
                used_fallback_mat = True
            newly_assigned_front.append(f)

    back_map = {}
    for v, off_vec in offset_info["vert_offsets"].items():
        if off_vec is not None:
            back_map[v] = bm.verts.new(mw_inv @ ((mw @ v.co) + off_vec))
        else:
            back_map[v] = v

    rim_zone = next_zone + 1
    back_zone = next_zone + 2
    edge_roles = offset_info["edge_roles"]
    rim_faces, back_faces = [], []
    outer_cnt, inner_cnt = 0, 0

    for f in island:
        f_sid, f_rid = int(f[sheet_layer]), int(f[region_layer])
        f_uv_key, f_mat, f_smooth = int(f[uv_key_layer]), f.material_index, bool(f.smooth)
        for lp in f.loops:
            e = lp.edge
            if e not in edge_roles:
                continue
            v0, v1 = lp.vert, lp.link_loop_next.vert
            b0, b1 = back_map.get(v0, v0), back_map.get(v1, v1)
            if b0 == v0 and b1 == v1:
                continue
            if b0 != v0 and b1 != v1:
                rverts = (v0, v1, b1, b0) if flip_direction else (v1, v0, b0, b1)
            elif b0 != v0:
                rverts = (v0, v1, b0) if flip_direction else (v1, v0, b0)
            else:
                rverts = (v0, v1, b1) if flip_direction else (v1, v0, b1)
            try:
                rf = bm.faces.new(rverts)
            except ValueError:
                continue

            if side_reg is not None:
                rf[sheet_layer] = side_sid
                rf[region_layer] = int(side_reg["id"])
                if side_mat_idx is not None:
                    rf.material_index = side_mat_idx
                    used_fallback_mat = True
                else:
                    rf.material_index = f_mat
                rim_tile_mode = str(side_reg.get("tile_mode") or "TILE_U")
            else:
                rf[sheet_layer] = f_sid
                rf[region_layer] = f_rid
                rf.material_index = f_mat
                rim_reg = None
                if layout is not None and f_rid > 0:
                    r_lay = resolve_layout_for_face(f_sid, layout, sheets)
                    rim_reg = index_regions_by_id(r_lay).get(f_rid)
                rim_tile_mode = str(rim_reg.get("tile_mode") or "TILE_U") if rim_reg else "TILE_U"

            rf[zone_layer] = rim_zone
            rf[layers[ATTR_FACE_RIM]] = 1 if edge_roles[e] == 'OUTER' else 2
            if f_uv_key and not uv_layer_name:
                rf[uv_key_layer] = f_uv_key
            rf.smooth = f_smooth
            if len(rf.verts) == 4:
                rf[orient_layer] = _pick_orient_for_world_axis(
                    rf, mw, mw.to_3x3() @ (v1.co - v0.co), tile_mode=rim_tile_mode, exact_sign=True
                )
            rim_faces.append(rf)
            if edge_roles[e] == "OUTER":
                outer_cnt += 1
            else:
                inner_cnt += 1

    if fill_back:
        for f in island:
            bverts = []
            for v in f.verts:
                bv = back_map.get(v, v)
                if not bverts or bverts[-1] != bv:
                    bverts.append(bv)
            if len(bverts) > 1 and bverts[0] == bverts[-1]:
                bverts.pop()
            if len(bverts) < 3:
                continue
            ordered_bv = bverts if flip_direction else list(reversed(bverts))
            try:
                bf = bm.faces.new(ordered_bv)
            except ValueError:
                continue
            # Self-intersection / fold inversion guard on non-planar shells
            if not planarity["is_planar"]:
                expected_n = front_normals[f] if flip_direction else -front_normals[f]
                if metric_face_area(bf, mw) < 1e-8 or metric_face_normal(bf, mw).dot(expected_n) < 0.2:
                    return {"ok": False, "error": "厚度过大导致折弯内角自交反转，请适当减小厚度"}
            copy_face_tss_attrs(f, bf, layers)
            bf[zone_layer] = back_zone
            bf.material_index = f.material_index
            bf.smooth = bool(f.smooth)
            if len(bf.verts) == 4 and f in front_u_dirs:
                bf[orient_layer] = _pick_orient_for_world_axis(
                    bf, mw, front_u_dirs[f], match_axis="U", exact_sign=False
                )
            back_faces.append(bf)

    # A period cut that used to end at a free boundary now runs around
    # the extrusion. Mark its new continuations, never the original outline.
    auto = layers[ATTR_EDGE_AUTOCUT]
    for edge in {e for f in island for e in f.edges if e[auto] and e not in edge_roles}:
        a, b = edge.verts
        if fill_back:
            back = bm.edges.get((back_map[a], back_map[b]))
            if back is not None:
                back[auto] = 1
        for v in edge.verts:
            if v in back_map and back_map[v] != v:
                side = bm.edges.get((v, back_map[v]))
                if side is not None and all(f[layers[ATTR_FACE_RIM]] for f in side.link_faces):
                    side[auto] = 1

    if flip_direction:
        bmesh.ops.reverse_faces(bm, faces=list(island))

    return {
        "ok": True,
        "rim_faces": rim_faces,
        "back_faces": back_faces,
        "newly_assigned_front": newly_assigned_front,
        "outer_cnt": outer_cnt,
        "inner_cnt": inner_cnt,
        "used_fallback_mat": used_fallback_mat,
    }


def solidify_trim_faces(
    obj,
    layout=None,
    *,
    thickness_m=0.10,
    split_outer_inner=False,
    inner_thickness_m=0.10,
    fill_back=True,
    flip_direction=False,
    detach_selection=False,
    side_region_id=0,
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
    Trim-aware Solidify (Figure 4, hardened in 0.7.1):
    - Uniform thickness by default (`outer == inner`), with optional `split_outer_inner` on planar frames.
    - Back cap enabled by default (`fill_back=True`); when OFF, creates zero isolated interior vertices.
    - Skips already-closed 3D solids per-island inside mixed meshes instead of doubling their faces.
    - Computes exact Even-Thickness bisector offsets on folded 90-degree bends (with self-intersection guard).
    - Protects welded Edit Mode boundaries against 3-face non-manifold edges (or duplicates cleanly when `detach_selection=True`).
    """
    if obj is None or obj.type != "MESH":
        return {"ok": False, "error": "请先选中一个网格模型"}

    d_out = max(0.0, float(thickness_m))
    d_in = max(0.0, float(inner_thickness_m)) if split_outer_inner else d_out
    if d_out <= 1e-5 and d_in <= 1e-5:
        return {"ok": False, "error": "厚度不能同时为 0，请设置大于 0 的厚度"}

    mw, mw_inv, mat_err = check_non_singular_metric_matrix(obj, "增加厚度")
    if mat_err:
        return {"ok": False, "error": mat_err}

    sheets = build_sheet_layout_map()
    fallback_img, fallback_sid, fallback_reg = (
        _resolve_sheet_and_region(layout, region_id, image=image) if layout else (image, 0, None)
    )
    req_side_rid = int(side_region_id) if side_region_id else 0
    side_reg, side_sid = None, fallback_sid
    if layout is not None and req_side_rid > 0:
        _s_img, side_sid, side_reg = _resolve_sheet_and_region(layout, req_side_rid, image=image)
        if side_reg is None:
            return {"ok": False, "error": f"找不到指定的侧面区块 #{req_side_rid}"}

    fallback_mat_idx = _planned_material_slot(obj, fallback_img, uv_layer_name, auto_assign_material)

    try:
        with draft(obj) as bm:
            layers = ensure_bmesh_layers(bm)
            bm.edges.index_update()
            prev_triple = count_non_manifold_edges(bm)

            is_edit = obj.mode == "EDIT"
            target_faces = [f for f in bm.faces if f.select] if is_edit else list(bm.faces)
            if not target_faces:
                return {
                    "ok": False,
                    "error": "请在编辑模式下先选中要增加厚度的面" if is_edit else "当前网格没有任何面",
                }

            lay_err = validate_faces_layouts(target_faces, layers, layout, sheets)
            if lay_err:
                return {"ok": False, "error": lay_err}

            # P0-03: guard welded partial selection against 3-face non-manifold edges
            conflict_edges = find_external_shared_boundary_edges(target_faces)
            detached_copy = False
            if conflict_edges:
                if not detach_selection:
                    return {
                        "ok": False,
                        "conflict_edge_indices": [e.index for e in conflict_edges],
                        "error": f"选区边界有 {len(conflict_edges)} 条边与未选中面焊接共用，直接加厚会产生三面共边；请选中完整连通面，或在浮窗勾选“复制为独立饰条”",
                    }
                dup = bmesh.ops.duplicate(bm, geom=list(target_faces))
                target_faces = [g for g in dup["geom"] if isinstance(g, bmesh.types.BMFace)]
                detached_copy = True

            # P1-06: filter out already-closed islands per component
            open_islands = []
            skipped_closed = 0
            for island in split_face_islands(target_faces):
                loops = extract_island_boundary_loops(set(island))
                if not loops:
                    skipped_closed += 1
                    continue
                open_islands.append((island, loops))
            if not open_islands:
                return {"ok": False, "error": "选中的网格已是封闭立体，无需再增加厚度"}

            # Compute all island offsets first so any error aborts cleanly before geometry creation
            prepared = []
            for island, loops in open_islands:
                planarity = analyze_island_planarity(island, mw, normal_dot_tol=0.99, plane_dist_tol_m=1e-3)
                off_info = _compute_island_solidify_offsets(
                    island,
                    loops,
                    planarity,
                    mw,
                    d_out=d_out,
                    d_in=d_in,
                    split_outer_inner=split_outer_inner,
                    fill_back=fill_back,
                    flip_direction=flip_direction,
                )
                if not off_info.get("ok"):
                    return off_info
                prepared.append((island, planarity, off_info))

            next_zone = max((int(f[layers[ATTR_FACE_ZONE]]) for f in bm.faces), default=0) + 1
            new_rim_faces, new_back_faces, newly_assigned_front = [], [], []
            outer_rim_count, inner_rim_count = 0, 0
            has_inner_loops, used_fallback_mat = False, False

            for island, planarity, off_info in prepared:
                has_inner_loops = has_inner_loops or off_info["has_inner"]
                built = _build_island_solidify_geometry(
                    bm,
                    island,
                    off_info,
                    planarity,
                    layers,
                    layout,
                    sheets,
                    mw,
                    mw_inv,
                    fill_back=fill_back,
                    flip_direction=flip_direction,
                    side_reg=side_reg,
                    side_sid=side_sid,
                    side_mat_idx=fallback_mat_idx,
                    fallback_reg=fallback_reg,
                    fallback_sid=fallback_sid,
                    fallback_mat_idx=fallback_mat_idx,
                    uv_layer_name=uv_layer_name,
                    next_zone=next_zone,
                )
                if not built.get("ok"):
                    return built
                next_zone += 3
                new_rim_faces.extend(built["rim_faces"])
                new_back_faces.extend(built["back_faces"])
                newly_assigned_front.extend(built["newly_assigned_front"])
                outer_rim_count += built["outer_cnt"]
                inner_rim_count += built["inner_cnt"]
                used_fallback_mat = used_fallback_mat or built["used_fallback_mat"]

            bm.normal_update()
            sync_targets = []
            seen_s = set()
            for f in newly_assigned_front + new_rim_faces + new_back_faces:
                if f.is_valid and int(f[layers[ATTR_FACE_REGION_ID]]) > 0 and f not in seen_s:
                    seen_s.add(f)
                    sync_targets.append(f)

            mapped = 0
            if layout is not None and sync_targets:
                quads = [f for f in sync_targets if len(f.verts) == 4]
                non_quads = [f for f in sync_targets if len(f.verts) != 4]
                mapped = _sync_or_fallback_uv(
                    obj,
                    bm,
                    layers,
                    layout,
                    quads,
                    non_quads,
                    uv_layer_name=uv_layer_name,
                    remainder_mode="STRICT_CROP",
                    repeat_mode=repeat_mode,
                    anchor_mode=anchor_mode,
                    strip_scale_mode=strip_scale_mode,
                    keep_uv_in_01=keep_uv_in_01,
                    dissolve=False,
                    allow_cuts=False,
                    sheet_layouts=sheets,
                )

            verify_post_build_integrity(bm, prev_triple, sync_targets, layers, layout, uv_layer_name=uv_layer_name)

            if is_edit:
                fronts = [f for island, _loops in open_islands for f in island]
                select_modeling_result(bm, "FACE", fronts + new_rim_faces + new_back_faces)

            _commit_modeling(obj, bm, fallback_img, uv_layer_name, fallback_mat_idx if used_fallback_mat else None)
            return {
                "ok": True,
                "rim_faces": len(new_rim_faces),
                "outer_rim_faces": outer_rim_count,
                "inner_rim_faces": inner_rim_count,
                "back_faces": len(new_back_faces),
                "mapped_faces": mapped,
                "mapped_uv": bool(layout is not None and mapped > 0),
                "outer_thickness_m": round(d_out, 6),
                "inner_thickness_m": round(d_in, 6),
                "fill_back": bool(fill_back),
                "has_inner_loops": bool(has_inner_loops),
                "skipped_closed_islands": skipped_closed,
                "detached_copy": detached_copy,
            }
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


def _extract_ordered_edge_chains(edges):
    """
    Order a collection of BMEdges into open or closed vertex chains.
    Returns `(chains, error)` where each chain is `(verts_list, is_closed)`.
    Rejects branching vertices (degree > 2) cleanly.
    """
    edge_set = {e for e in edges if e.is_valid}
    if not edge_set:
        return [], "请先选中连续的边链或曲线"
    adj = {}
    for e in edge_set:
        v0, v1 = e.verts
        adj.setdefault(v0, []).append((v1, e))
        adj.setdefault(v1, []).append((v0, e))
    if any(len(items) > 2 for items in adj.values()):
        return [], "选中边链存在分叉（T 字口），请选择单条连续边链"

    visited_edges = set()
    chains = []

    def _walk(start_v, first_edge):
        verts = [start_v]
        cur_v = start_v
        cur_e = first_edge
        while cur_e is not None and cur_e not in visited_edges:
            visited_edges.add(cur_e)
            nxt_v = cur_e.other_vert(cur_v)
            if nxt_v == start_v:
                return verts, True
            verts.append(nxt_v)
            cur_v = nxt_v
            nxt_edges = [e for _v, e in adj.get(cur_v, ()) if e not in visited_edges]
            cur_e = nxt_edges[0] if nxt_edges else None
        return verts, False

    # Open chains first (start from degree-1 endpoints)
    for v, items in adj.items():
        if len(items) == 1 and items[0][1] not in visited_edges:
            chains.append(_walk(v, items[0][1]))
    # Closed loops next
    for e in edge_set:
        if e not in visited_edges:
            chains.append(_walk(e.verts[0], e))
    return chains, ""


def _sample_curve_polylines(context, curve_obj, curve_resolution=0):
    """Evaluate a Blender Curve object into 1:1 metric world-space polylines `[(pts, is_closed), ...]`."""
    mw = metric_matrix(curve_obj)
    if abs(mw.to_3x3().determinant()) < 1e-12:
        return [], "曲线物体存在零缩放，无法生成路径条带"

    temp_obj = None
    temp_curve = None
    eval_mesh = None
    bm = None
    try:
        depsgraph = context.evaluated_depsgraph_get()
        src_obj = curve_obj
        if int(curve_resolution) > 0:
            temp_curve = curve_obj.data.copy()
            temp_curve.resolution_u = max(1, min(64, int(curve_resolution)))
            temp_curve.bevel_depth = 0.0
            temp_curve.extrude = 0.0
            temp_obj = bpy.data.objects.new("_TSS_TempCurve", temp_curve)
            temp_obj.matrix_world = curve_obj.matrix_world.copy()
            context.scene.collection.objects.link(temp_obj)
            depsgraph.update()
            src_obj = temp_obj
        eval_obj = src_obj.evaluated_get(depsgraph)
        eval_mesh = bpy.data.meshes.new_from_object(eval_obj)
        bm = bmesh.new()
        bm.from_mesh(eval_mesh)
        bm.edges.ensure_lookup_table()
        raw_chains, err = _extract_ordered_edge_chains(bm.edges)
        if err:
            return [], err
        polylines = []
        for verts, is_closed in raw_chains:
            pts = [tuple(mw @ v.co) for v in verts]
            if len(pts) >= (3 if is_closed else 2):
                polylines.append((pts, is_closed))
        if not polylines:
            return [], "曲线没有可采样的有效路径段"
        return polylines, ""
    finally:
        if bm is not None:
            bm.free()
        if eval_mesh is not None:
            bpy.data.meshes.remove(eval_mesh)
        if temp_obj is not None:
            bpy.data.objects.remove(temp_obj, do_unlink=True)
        if temp_curve is not None:
            bpy.data.curves.remove(temp_curve)


def create_path_strip(
    context,
    obj,
    layout=None,
    *,
    width_m=0.25,
    snap_to_region_width=True,
    align="CENTER",
    flip_normal=False,
    curve_resolution=0,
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
    Feature 3: Sweep a pure-quad, equal-width, seam-free Trim strip along:
    - A Blender `CURVE` object (Object Mode) -> creates a staged `TSS_PathStrip` mesh object.
    - Selected Edit-Mode edge chain(s) on a `MESH` (or wireframe mesh in Object Mode).
    Tags all strip faces with `tss_bevel = 4` so arched/curved segments unwrap continuously
    with zero seams and remain compatible with Thickness, Bevel, and `更新模型与UV`.
    """
    if obj is None or obj.type not in ("CURVE", "MESH"):
        return {"ok": False, "error": "请先选中一条曲线物体，或在网格编辑模式下选中连续边链"}

    img, sid, reg = _resolve_sheet_and_region(layout, region_id, image=image) if layout else (image, 0, None)
    if layout is not None and region_id and int(region_id) > 0 and reg is None:
        return {"ok": False, "error": f"指定的区块 #{int(region_id)} 不存在，请检查当前图组分区"}
    rid = int(reg["id"]) if reg is not None else 0
    tile_mode = str(reg.get("tile_mode") or "TILE_U") if reg is not None else "TILE_U"
    eff_width = (
        resolve_region_strip_width(reg, fallback=width_m)
        if (snap_to_region_width and reg is not None)
        else max(0.005, float(width_m))
    )

    # --- Path A: CURVE object or Object-Mode Mesh -> creates a brand-new staged Mesh object ---
    if obj.type == "CURVE" or obj.mode != "EDIT":
        if obj.type == "CURVE":
            polylines, err = _sample_curve_polylines(context, obj, curve_resolution=curve_resolution)
            if err:
                return {"ok": False, "error": err}
            ref_normal = None
        else:
            mw_src, _mw_inv, mat_err = check_non_singular_metric_matrix(obj, "路径条带")
            if mat_err:
                return {"ok": False, "error": mat_err}
            with draft(obj) as bm_src:
                wire_or_bound = [e for e in bm_src.edges if e.is_wire or e.is_boundary]
                raw_chains, err = _extract_ordered_edge_chains(wire_or_bound)
                if err:
                    return {"ok": False, "error": err}
                polylines = [([tuple(mw_src @ v.co) for v in verts], is_closed) for verts, is_closed in raw_chains]
            ref_normal = None

        recipes = []
        total_len = 0.0
        for pts, is_closed in polylines:
            try:
                rec = compute_path_strip_geometry(
                    pts,
                    eff_width,
                    closed=is_closed,
                    ref_normal=ref_normal,
                    align=align,
                    flip_normal=flip_normal,
                )
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            recipes.append(rec)
            total_len += rec["total_length_m"]

        scene = getattr(context, "scene", None)
        inv_u = 1.0 / max(1e-6, float(unit_scale(scene)))
        all_verts = []
        all_faces = []
        face_dirs = []
        for rec in recipes:
            base = len(all_verts)
            for vx, vy, vz in rec["verts"]:
                all_verts.append((vx * inv_u, vy * inv_u, vz * inv_u))
            for f_idx, f_ids in enumerate(rec["faces"]):
                all_faces.append(tuple(base + idx for idx in f_ids))
                p0 = Vector(rec["verts"][f_ids[0]])
                p1 = Vector(rec["verts"][f_ids[1 if not flip_normal else 3]])
                face_dirs.append(p1 - p0)

        new_name = f"{obj.name}_TrimStrip"
        mesh = bpy.data.meshes.new(new_name)
        new_obj = bpy.data.objects.new(new_name, mesh)
        try:
            mesh.from_pydata(all_verts, [], all_faces)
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
                sheet_layer = layers[ATTR_FACE_SHEET_ID]
                region_layer = layers[ATTR_FACE_REGION_ID]
                orient_layer = layers[ATTR_FACE_ORIENT]
                zone_layer = layers[ATTR_FACE_ZONE]
                bevel_layer = layers[ATTR_FACE_BEVEL]
                mw_new = metric_matrix(new_obj)

                for face, dvec in zip(bm_new.faces, face_dirs):
                    face[bevel_layer] = 4
                    if rid > 0:
                        face[sheet_layer] = sid
                        face[region_layer] = rid
                        face[zone_layer] = 1
                        face[orient_layer] = _pick_orient_for_world_axis(
                            face, mw_new, dvec, tile_mode=tile_mode, exact_sign=True
                        )
                        if mat_idx is not None:
                            face.material_index = mat_idx

                mapped = 0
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
                commit_group([(new_obj, bm_new, mats_to_append)])
        except (ValueError, RuntimeError) as exc:
            bpy.data.objects.remove(new_obj, do_unlink=True)
            bpy.data.meshes.remove(mesh)
            return {"ok": False, "error": str(exc)}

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
        return {
            "ok": True,
            "object_name": new_obj.name,
            "strip_count": len(recipes),
            "face_count": len(all_faces),
            "width_m": eff_width,
            "total_length_m": round(total_len, 4),
            "mapped_faces": mapped,
            "mapped_uv": bool(layout is not None and mapped > 0),
            "created_object": True,
        }

    # --- Path B: Edit Mode on MESH -> sweep strip(s) along selected edge chain(s) ---
    mw, mw_inv, mat_err = check_non_singular_metric_matrix(obj, "路径条带")
    if mat_err:
        return {"ok": False, "error": mat_err}
    mat_idx = _planned_material_slot(obj, img, uv_layer_name, auto_assign_material and rid > 0)

    try:
        with draft(obj) as bm:
            layers = ensure_bmesh_layers(bm)
            sheet_layer = layers[ATTR_FACE_SHEET_ID]
            region_layer = layers[ATTR_FACE_REGION_ID]
            orient_layer = layers[ATTR_FACE_ORIENT]
            zone_layer = layers[ATTR_FACE_ZONE]
            bevel_layer = layers[ATTR_FACE_BEVEL]

            sel_edges = [e for e in bm.edges if e.select and not e.hide]
            raw_chains, err = _extract_ordered_edge_chains(sel_edges)
            if err:
                return {"ok": False, "error": err}

            start_zone = max((int(f[zone_layer]) for f in bm.faces), default=0) + 1
            next_zone = start_zone
            new_faces = []
            total_len = 0.0
            for verts, is_closed in raw_chains:
                # If the selected edge chain lies on existing faces, align the strip plane to their average normal
                chain_vset = set(verts)
                adj_faces = {
                    f for e in sel_edges
                    if e.verts[0] in chain_vset and e.verts[1] in chain_vset
                    for f in e.link_faces if f.is_valid
                }
                ref_n = None
                if adj_faces:
                    nsum = Vector((0.0, 0.0, 0.0))
                    for af in adj_faces:
                        nsum += metric_face_normal(af, mw)
                    if nsum.length > 1e-6:
                        ref_n = tuple(nsum.normalized())

                pts = [tuple(mw @ v.co) for v in verts]
                rec = compute_path_strip_geometry(
                    pts,
                    eff_width,
                    closed=is_closed,
                    ref_normal=ref_n,
                    align=align,
                    flip_normal=flip_normal,
                )
                total_len += rec["total_length_m"]

                bm_verts = [bm.verts.new(mw_inv @ Vector(co)) for co in rec["verts"]]
                for f_ids in rec["faces"]:
                    nf = bm.faces.new([bm_verts[idx] for idx in f_ids])
                    nf[bevel_layer] = 4
                    nf[zone_layer] = next_zone
                    if rid > 0:
                        nf[sheet_layer] = sid
                        nf[region_layer] = rid
                        p0 = Vector(rec["verts"][f_ids[0]])
                        p1 = Vector(rec["verts"][f_ids[1 if not flip_normal else 3]])
                        nf[orient_layer] = _pick_orient_for_world_axis(
                            nf, mw, p1 - p0, tile_mode=tile_mode, exact_sign=True
                        )
                        if mat_idx is not None:
                            nf.material_index = mat_idx
                    new_faces.append(nf)
                next_zone += 1

            bm.normal_update()
            mapped = 0
            if layout is not None and rid > 0 and new_faces:
                rep = stage_sync(
                    obj,
                    bm,
                    layout,
                    new_faces,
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

            final_faces = [f for f in bm.faces if f.is_valid and start_zone <= int(f[zone_layer]) < next_zone]
            select_modeling_result(bm, "FACE", final_faces or new_faces)
            _commit_modeling(obj, bm, img, uv_layer_name, mat_idx if (rid > 0 and mat_idx is not None) else None)
            return {
                "ok": True,
                "object_name": obj.name,
                "strip_count": len(raw_chains),
                "face_count": len(final_faces or new_faces),
                "width_m": eff_width,
                "total_length_m": round(total_len, 4),
                "mapped_faces": mapped,
                "mapped_uv": bool(layout is not None and mapped > 0),
                "created_object": False,
            }
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}
