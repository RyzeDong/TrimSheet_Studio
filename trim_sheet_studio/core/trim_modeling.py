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
from .quad_slicer import stage_sync, _find_dissolvable_autocut_edges
from .ring_topology import get_quad_frame
from .transaction import draft, commit_group, material_slot, metric_matrix, unit_scale
from .trim_modeling_math import (
    build_trim_frame_recipe,
    classify_boundary_loops_2d,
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

    mat_idx = None
    mats_to_append = ()
    mat_name = ""
    if auto_assign_material and img is not None:
        mat = ensure_trim_material_for_image(img, uv_name=uv_layer_name)
        if mat is not None:
            mat_idx, mats_to_append = material_slot(obj, mat)
            mat_name = mat.name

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

            for v in bm.verts:
                v.select = False
            for e in bm.edges:
                e.select = False
            for f in bm.faces:
                f.select = False

            for nf in new_faces:
                nf[sheet_layer] = sid
                nf[region_layer] = rid
                rot_steps = 0
                if len(nf.verts) == 4:
                    fr = get_quad_frame(nf, mw, 0)
                    if fr is not None:
                        if tile_mode == "TILE_U" and fr["len_v"] > fr["len_u"] + 1e-4:
                            rot_steps = 1
                        elif tile_mode == "TILE_V" and fr["len_u"] > fr["len_v"] + 1e-4:
                            rot_steps = 1
                nf[orient_layer] = encode_orient(rot_steps, 0, 0)
                nf[zone_layer] = next_zone
                if mat_idx is not None:
                    nf.material_index = mat_idx
                nf.select = True
            bm.select_flush_mode()

            new_face_set = set(new_faces)
            touched_rebuilt = {
                adj
                for nf in new_faces
                for e in nf.edges
                for adj in e.link_faces
                if adj.is_valid and adj not in new_face_set and int(adj[region_layer]) > 0
            }

            new_quads = [f for f in new_faces if len(f.verts) == 4]
            new_non_quads = [f for f in new_faces if len(f.verts) != 4]
            adj_quads = [f for f in touched_rebuilt if f.is_valid and len(f.verts) == 4]
            adj_non_quads = [f for f in touched_rebuilt if f.is_valid and len(f.verts) != 4]

            mapped = _sync_or_fallback_uv(
                obj,
                bm,
                layers,
                layout,
                new_quads,
                new_non_quads,
                uv_layer_name=uv_layer_name,
                remainder_mode=remainder_mode,
                repeat_mode=repeat_mode,
                anchor_mode=anchor_mode,
                strip_scale_mode=strip_scale_mode,
                keep_uv_in_01=keep_uv_in_01,
                dissolve=False,
            )
            if adj_quads or adj_non_quads:
                mapped += _sync_or_fallback_uv(
                    obj,
                    bm,
                    layers,
                    layout,
                    adj_quads,
                    adj_non_quads,
                    uv_layer_name=uv_layer_name,
                    remainder_mode="STRICT_CROP",
                    repeat_mode=repeat_mode,
                    anchor_mode=anchor_mode,
                    strip_scale_mode=strip_scale_mode,
                    keep_uv_in_01=keep_uv_in_01,
                    dissolve=False,
                )
            commit_group([(obj, bm, mats_to_append)])
            return {
                "ok": True,
                "bevel_faces": len(new_faces),
                "quad_faces": len(new_quads),
                "cap_faces": len(new_non_quads),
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


def _metric_face_world_normal(face, mw):
    """Compute outward metric world unit normal for any face (quad or polygon)."""
    verts = list(face.verts)
    if len(verts) < 3:
        return Vector((0.0, 0.0, 1.0))
    pts = [mw @ v.co for v in verts]
    n = Vector((0.0, 0.0, 0.0))
    cnt = len(pts)
    for i in range(cnt):
        a = pts[i]
        b = pts[(i + 1) % cnt]
        n.x += (a.y - b.y) * (a.z + b.z)
        n.y += (a.z - b.z) * (a.x + b.x)
        n.z += (a.x - b.x) * (a.y + b.y)
    if n.length < 1e-12:
        return Vector((0.0, 0.0, 1.0))
    n.normalize()
    return n


def turn_trim_strip(
    obj,
    layout=None,
    *,
    length_m=1.0,
    turn_direction="RIGHT",
    turn_style="SQUARE_CORNER",
    corner_placement="EXTEND",
    fold_angle_deg=90.0,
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
    - Default `SQUARE_CORNER`: creates an equal-width W x W corner quad + turned bar (zero T-junctions)
    - Optional `MITER_45`: 45-degree mitered trapezoid turn (native to 0.6.8/0.6.9 miter UV & slicing)
    - Optional `FOLD_OUT`: out-of-plane fold by `fold_angle_deg` along the strip normal
    Automatically inherits region/material, rotates UV orientation along the new bar, syncs 1:1 Trim UVs,
    and selects the new far end edge for rapid sequential chaining.
    """
    if obj is None or obj.type != "MESH":
        return {"ok": False, "error": "请先选中一个网格模型"}
    if obj.mode != "EDIT":
        return {"ok": False, "error": "请在编辑模式下选中条带末端的一条端边后再执行转折"}

    mw = metric_matrix(obj)
    if abs(mw.to_3x3().determinant()) < 1e-12:
        return {"ok": False, "error": "物体世界变换矩阵奇异（存在零缩放），无法计算真实世界尺寸"}
    mw_inv = mw.inverted()

    sheets = build_sheet_layout_map()
    fallback_img, fallback_sid, fallback_reg = (
        _resolve_sheet_and_region(layout, region_id, image=image) if layout else (image, 0, None)
    )
    fallback_mat_idx = None
    mats_to_append = ()
    if auto_assign_material and fallback_img is not None:
        mat = ensure_trim_material_for_image(fallback_img, uv_name=uv_layer_name)
        if mat is not None:
            fallback_mat_idx, mats_to_append = material_slot(obj, mat)

    try:
        with draft(obj) as bm:
            layers = ensure_bmesh_layers(bm)
            sheet_layer = layers[ATTR_FACE_SHEET_ID]
            region_layer = layers[ATTR_FACE_REGION_ID]
            orient_layer = layers[ATTR_FACE_ORIENT]
            zone_layer = layers[ATTR_FACE_ZONE]
            uv_key_layer = layers[ATTR_FACE_UV]

            sel_edges = [e for e in bm.edges if e.select]
            if not sel_edges:
                return {"ok": False, "error": "请在编辑模式下选中条带末端的一条端边"}
            boundary_sel = [e for e in sel_edges if len(e.link_faces) == 1]
            if len(sel_edges) == 1:
                if not boundary_sel:
                    return {"ok": False, "error": "选中的边不是条带末端开口边，请选中条带一端的边界边"}
                e_end = sel_edges[0]
            elif len(boundary_sel) == 1:
                e_end = boundary_sel[0]
            else:
                return {"ok": False, "error": "请每次只选中条带末端的一条端边进行转折"}

            src_face = e_end.link_faces[0]
            if len(src_face.verts) != 4:
                return {"ok": False, "error": "仅支持从四边面条带端边执行转折"}

            # Determine source strip outward forward direction and width in 1:1 metric world space
            v0, v1 = e_end.verts[0], e_end.verts[1]
            opp_verts = [v for v in src_face.verts if v not in (v0, v1)]
            if len(opp_verts) != 2:
                return {"ok": False, "error": "无法识别源四边面条带的对边"}
            p0_w = mw @ v0.co
            p1_w = mw @ v1.co
            mid_end = 0.5 * (p0_w + p1_w)
            mid_opp = 0.5 * ((mw @ opp_verts[0].co) + (mw @ opp_verts[1].co))
            fwd_w = mid_end - mid_opp
            if fwd_w.length < 1e-6:
                return {"ok": False, "error": "源条带长度过短，无法确定延伸方向"}
            norm_w = _metric_face_world_normal(src_face, mw)

            # Side edges of src_face perpendicular to e_end
            side_e0 = next((e for e in src_face.edges if e != e_end and v0 in e.verts), None)
            side_e1 = next((e for e in src_face.edges if e != e_end and v1 in e.verts), None)
            if side_e0 is None or side_e1 is None:
                return {"ok": False, "error": "无法识别源条带侧边"}
            src_len_0 = ((mw @ side_e0.verts[0].co) - (mw @ side_e0.verts[1].co)).length
            src_len_1 = ((mw @ side_e1.verts[0].co) - (mw @ side_e1.verts[1].co)).length
            min_src_len = min(src_len_0, src_len_1)

            plan = compute_strip_turn_geometry(
                tuple(p0_w),
                tuple(p1_w),
                tuple(fwd_w),
                tuple(norm_w),
                length_m=length_m,
                turn_direction=turn_direction,
                turn_style=turn_style,
                corner_placement=corner_placement,
                fold_angle_deg=fold_angle_deg,
            )
            width_m = float(plan["width_m"])

            # Canonical endpoint order (v_p0_c, v_p1_c) matching plan indices (0, 1)
            if plan["swapped"]:
                v_p0_c, v_p1_c = v1, v0
                e_side_p0, e_side_p1 = side_e1, side_e0
                len_p0, len_p1 = src_len_1, src_len_0
            else:
                v_p0_c, v_p1_c = v0, v1
                e_side_p0, e_side_p1 = side_e0, side_e1
                len_p0, len_p1 = src_len_0, src_len_1

            # Resolve Trim region & material inheritance
            src_sid = int(src_face[sheet_layer])
            src_rid = int(src_face[region_layer])
            src_mat_idx = src_face.material_index
            src_uv_key = int(src_face[uv_key_layer])
            src_smooth = bool(src_face.smooth)
            next_zone = max((int(f[zone_layer]) for f in bm.faces), default=0) + 1

            eff_sid = src_sid
            eff_rid = src_rid
            eff_mat_idx = src_mat_idx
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

            created_faces = []
            created_kinds = []
            modified_src_faces = []

            if plan["turn_style"] == "SQUARE_CORNER" and plan["requires_inset_cut"]:
                if min_src_len <= width_m + 1e-3:
                    return {
                        "ok": False,
                        "error": f"原条带长度（{min_src_len*100:.1f}cm）不足以向内切出 {width_m*100:.1f}cm 拐角，请改用“外延拐角”或先加长原条带",
                    }
                fac0 = max(1e-5, min(1.0 - 1e-5, width_m / max(len_p0, 1e-6)))
                fac1 = max(1e-5, min(1.0 - 1e-5, width_m / max(len_p1, 1e-6)))
                _ne0, v_cut0 = bmesh.utils.edge_split(e_side_p0, v_p0_c, fac0)
                _ne1, v_cut1 = bmesh.utils.edge_split(e_side_p1, v_p1_c, fac1)
                split_f, _nl = bmesh.utils.face_split(src_face, v_cut0, v_cut1)
                copy_face_tss_attrs(src_face, split_f, layers)
                split_f.material_index = src_mat_idx
                split_f.smooth = src_smooth
                if v_p0_c in src_face.verts and v_p1_c in src_face.verts:
                    corner_f, body_f = src_face, split_f
                else:
                    corner_f, body_f = split_f, src_face
                modified_src_faces.extend([body_f, corner_f])

                base_pair = [v_cut0, v_p0_c] if plan["turn_direction"] == "RIGHT" else [v_cut1, v_p1_c]
                bm_verts = list(base_pair)
                for pt in plan["new_verts"]:
                    bm_verts.append(bm.verts.new(mw_inv @ Vector(pt)))
                for f_ids, kind in zip(plan["faces"], plan["face_kinds"]):
                    nf = bm.faces.new([bm_verts[idx] for idx in f_ids])
                    created_faces.append(nf)
                    created_kinds.append(kind)
                end_v0 = bm_verts[plan["end_edge"][0]]
                end_v1 = bm_verts[plan["end_edge"][1]]
            else:
                if plan["turn_style"] == "MITER_45" and plan["corner_placement"] == "INSET":
                    if min_src_len <= width_m + 1e-3:
                        return {
                            "ok": False,
                            "error": f"原条带长度（{min_src_len*100:.1f}cm）不足以向内斜切 {width_m*100:.1f}cm，请改用“外延拐角”或先加长原条带",
                        }
                bm_verts = [v_p0_c, v_p1_c]
                for v_idx, new_pos in plan["move_verts"].items():
                    bm_verts[v_idx].co = mw_inv @ Vector(new_pos)
                if plan["move_verts"]:
                    modified_src_faces.append(src_face)
                for pt in plan["new_verts"]:
                    bm_verts.append(bm.verts.new(mw_inv @ Vector(pt)))
                for f_ids, kind in zip(plan["faces"], plan["face_kinds"]):
                    nf = bm.faces.new([bm_verts[idx] for idx in f_ids])
                    created_faces.append(nf)
                    created_kinds.append(kind)
                end_v0 = bm_verts[plan["end_edge"][0]]
                end_v1 = bm_verts[plan["end_edge"][1]]

            bm.normal_update()

            bar_dir = Vector(plan["bar_axis_long"])
            corner_dir = Vector(plan["corner_axis_long"])
            for nf, kind in zip(created_faces, created_kinds):
                nf[sheet_layer] = eff_sid
                nf[region_layer] = eff_rid
                nf[zone_layer] = next_zone
                if src_uv_key and not uv_layer_name:
                    nf[uv_key_layer] = src_uv_key
                nf.material_index = eff_mat_idx
                nf.smooth = src_smooth
                axis_target = corner_dir if kind == "CORNER" else bar_dir
                nf[orient_layer] = _pick_orient_for_world_axis(nf, mw, axis_target, tile_mode=tile_mode)

            # Sync newly created faces (and any reshaped source face) while leaving other faces untouched
            sync_targets = []
            seen_sync = set()
            for f in list(modified_src_faces) + list(created_faces):
                if f.is_valid and int(f[region_layer]) > 0 and f not in seen_sync:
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
                    dissolve=False,
                    sheet_layouts=sheets,
                )

            # Select ONLY the new far end edge so artist can immediately chain the next turn!
            for v in bm.verts:
                v.select = False
            for e in bm.edges:
                e.select = False
            for f in bm.faces:
                f.select = False
            far_edge = bm.edges.get((end_v0, end_v1)) if (end_v0.is_valid and end_v1.is_valid) else None
            if far_edge is not None:
                bm.select_mode = {"EDGE"}
                far_edge.select = True
                bm.select_flush_mode()

            commit_group([(obj, bm, mats_to_append if used_fallback_mat else ())])
            return {
                "ok": True,
                "created_faces": len(created_faces),
                "mapped_faces": mapped,
                "width_m": round(width_m, 6),
                "length_m": round(max(0.01, float(length_m)), 6),
                "turn_style": plan["turn_style"],
                "turn_direction": plan["turn_direction"],
                "corner_placement": plan["corner_placement"],
                "region_id": eff_rid,
            }
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


def wrap_strip_to_tube(
    obj,
    layout=None,
    *,
    segments=12,
    roll_axis="WIDTH",
    circumference_repeats=1.0,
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
    Roll a flat quad Trim strip (single or multi-segment planar strip) into a closed, welded,
    exact-texel-density cylinder/tube centered on the strip's centerline.
    Marks the longitudinal UV seam, aligns consistent per-face `tss_orient` around 360 degrees,
    and runs `stage_sync` (with `_build_tube_cross_rings`) so both initial wrap and future length
    extensions preserve exact 1:1 texel density with zero health errors.
    """
    if obj is None or obj.type != "MESH":
        return {"ok": False, "error": "请先选中一个网格模型"}

    mw = metric_matrix(obj)
    if abs(mw.to_3x3().determinant()) < 1e-12:
        return {"ok": False, "error": "物体世界变换矩阵奇异（存在零缩放），无法卷成圆管"}
    mw_inv = mw.inverted()

    roll_mode = str(roll_axis or "WIDTH").upper()
    if roll_mode not in ("WIDTH", "LENGTH"):
        return {"ok": False, "error": f"不支持的卷绕方向: {roll_axis}"}

    sheets = build_sheet_layout_map()
    fallback_img, fallback_sid, fallback_reg = (
        _resolve_sheet_and_region(layout, region_id, image=image) if layout else (image, 0, None)
    )
    fallback_mat_idx = None
    mats_to_append = ()
    if auto_assign_material and fallback_img is not None:
        mat = ensure_trim_material_for_image(fallback_img, uv_name=uv_layer_name)
        if mat is not None:
            fallback_mat_idx, mats_to_append = material_slot(obj, mat)

    try:
        with draft(obj) as bm:
            layers = ensure_bmesh_layers(bm)
            sheet_layer = layers[ATTR_FACE_SHEET_ID]
            region_layer = layers[ATTR_FACE_REGION_ID]
            orient_layer = layers[ATTR_FACE_ORIENT]
            zone_layer = layers[ATTR_FACE_ZONE]
            uv_key_layer = layers[ATTR_FACE_UV]

            is_edit = obj.mode == "EDIT"
            if is_edit:
                target_faces = [f for f in bm.faces if f.select]
                if not target_faces:
                    return {"ok": False, "error": "请在编辑模式下先选中要卷成圆管的平面条带面"}
            else:
                target_faces = list(bm.faces)
                if not target_faces:
                    return {"ok": False, "error": "当前网格没有任何面"}

            if any(len(f.verts) != 4 for f in target_faces):
                return {"ok": False, "error": "仅支持将四边面平面条带卷成圆管"}

            # Verify coplanarity of selected faces
            n0 = _metric_face_world_normal(target_faces[0], mw)
            for f in target_faces[1:]:
                nf = _metric_face_world_normal(f, mw)
                if abs(n0.dot(nf)) < 0.98:
                    return {"ok": False, "error": "仅支持将共面平面条带卷成圆管，请勿同时选中弯折或立体面"}

            # Pick reference assigned face (or first face) for region/material/orientation
            src_face = next((f for f in target_faces if int(f[region_layer]) > 0), target_faces[0])
            src_sid = int(src_face[sheet_layer])
            src_rid = int(src_face[region_layer])
            src_mat_idx = src_face.material_index
            src_uv_key = int(src_face[uv_key_layer])
            next_zone = max((int(f[zone_layer]) for f in bm.faces), default=0) + 1

            eff_sid = src_sid
            eff_rid = src_rid
            eff_mat_idx = src_mat_idx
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

            fr0 = get_quad_frame(src_face, mw, int(src_face[orient_layer]))
            if fr0 is None:
                return {"ok": False, "error": "无法识别平面条带的方向坐标系"}
            c0 = fr0["corners"]
            axis_u_w = ((mw @ c0[1].co) - (mw @ c0[0].co)).normalized()
            axis_v_w = ((mw @ c0[3].co) - (mw @ c0[0].co)).normalized()

            all_verts = {v for f in target_faces for v in f.verts}
            pts_w = [mw @ v.co for v in all_verts]
            u_vals = [p.dot(axis_u_w) for p in pts_w]
            v_vals = [p.dot(axis_v_w) for p in pts_w]
            span_u = max(u_vals) - min(u_vals)
            span_v = max(v_vals) - min(v_vals)
            if span_u <= 1e-5 or span_v <= 1e-5:
                return {"ok": False, "error": "选中面片尺寸退化，无法卷成圆管"}

            # Decide which strip axis runs along the tube length vs wraps around the circle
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

            # Centerline origin of the flat strip in metric world space
            mid_u = 0.5 * (min(u_vals) + max(u_vals))
            mid_v = 0.5 * (min(v_vals) + max(v_vals))
            mid_n = sum(p.dot(n0) for p in pts_w) / float(len(pts_w))
            origin_w = axis_u_w * mid_u + axis_v_w * mid_v + n0 * mid_n

            # Collect unique sorted axial stations (preserves multi-segment strip cuts along length)
            raw_stations = sorted((p - origin_w).dot(axis_len_w) for p in pts_w)
            axial_positions = [raw_stations[0]]
            for s in raw_stations[1:]:
                if s - axial_positions[-1] > 1e-3:
                    axial_positions.append(s)
            if len(axial_positions) < 2:
                axial_positions = [-0.5 * (span_u if len_is_u else span_v), 0.5 * (span_u if len_is_u else span_v)]

            recipe = compute_strip_to_tube_geometry(
                tuple(origin_w),
                tuple(axis_len_w),
                tuple(axis_wrap_w),
                axial_positions,
                wrap_width_m,
                segments=segments,
                circumference_repeats=circumference_repeats,
                invert_normals=invert_normals,
                cap_ends=cap_ends,
            )

            # Remove only the target strip faces and their own orphaned edges/verts
            old_edges = {e for f in target_faces for e in f.edges}
            bmesh.ops.delete(bm, geom=target_faces, context="FACES_ONLY")
            orphan_edges = [e for e in old_edges if e.is_valid and not e.link_faces]
            if orphan_edges:
                bmesh.ops.delete(bm, geom=orphan_edges, context="EDGES")
            orphan_verts = [v for v in all_verts if v.is_valid and not v.link_edges and not v.link_faces]
            if orphan_verts:
                bmesh.ops.delete(bm, geom=orphan_verts, context="VERTS")

            bm_verts = [bm.verts.new(mw_inv @ Vector(pt)) for pt in recipe["verts"]]
            barrel_faces = []
            for f_ids in recipe["barrel_faces"]:
                bf = bm.faces.new([bm_verts[idx] for idx in f_ids])
                bf.smooth = bool(smooth_shading)
                bf[sheet_layer] = eff_sid
                bf[region_layer] = eff_rid
                bf[zone_layer] = next_zone
                if src_uv_key and not uv_layer_name:
                    bf[uv_key_layer] = src_uv_key
                bf.material_index = eff_mat_idx
                barrel_faces.append(bf)

            cap_faces = []
            for c_ids in recipe["cap_faces"]:
                cf = bm.faces.new([bm_verts[idx] for idx in c_ids])
                cf.smooth = False
                cf[sheet_layer] = eff_sid
                cf[region_layer] = eff_rid
                cf[zone_layer] = next_zone + 1
                if src_uv_key and not uv_layer_name:
                    cf[uv_key_layer] = src_uv_key
                cf.material_index = eff_mat_idx
                cap_faces.append(cf)

            bm.normal_update()

            # Mark longitudinal UV seam cleanly along ring index 0
            for va_i, vb_i in recipe["seam_edge_vert_pairs"]:
                se = bm.edges.get((bm_verts[va_i], bm_verts[vb_i]))
                if se is not None:
                    se.seam = True

            # Lock consistent 360-degree orientation around the cylinder so zero gimbal flips occur
            for bf in barrel_faces:
                bf[orient_layer] = _pick_orient_for_world_axis(
                    bf, mw, axis_len_w, tile_mode=tile_mode, match_axis=match_axis, exact_sign=True
                )

            mapped = 0
            if layout is not None and eff_rid > 0:
                mapped = _sync_or_fallback_uv(
                    obj,
                    bm,
                    layers,
                    layout,
                    barrel_faces,
                    cap_faces,
                    uv_layer_name=uv_layer_name,
                    remainder_mode="STRICT_CROP",
                    repeat_mode=repeat_mode,
                    anchor_mode=anchor_mode,
                    strip_scale_mode=strip_scale_mode,
                    keep_uv_in_01=keep_uv_in_01,
                    dissolve=False,
                    sheet_layouts=sheets,
                )

            # Select new tube cleanly in Edit Mode
            if is_edit:
                for v in bm.verts:
                    v.select = False
                for e in bm.edges:
                    e.select = False
                for f in bm.faces:
                    f.select = False
                bm.select_mode = {"FACE"}
                for f in barrel_faces + cap_faces:
                    if f.is_valid:
                        f.select = True
                bm.select_flush_mode()

            commit_group([(obj, bm, mats_to_append if used_fallback_mat else ())])
            return {
                "ok": True,
                "barrel_faces": len(barrel_faces),
                "cap_faces": len(cap_faces),
                "mapped_faces": mapped,
                "segments": int(recipe["segments"]),
                "radius_m": round(float(recipe["radius_m"]), 6),
                "diameter_m": round(2.0 * float(recipe["radius_m"]), 6),
                "circumference_m": round(float(recipe["circumference_m"]), 6),
                "axial_length_m": round(float(recipe["axial_length_m"]), 6),
                "region_id": eff_rid,
            }
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


def _extract_island_boundary_loops(island_set):
    """
    Chain boundary edges of a single edge-connected face island into ordered vertex loops.
    Returns list of `(vert_list, edge_list)` tuples.
    """
    # Map directed front-face perimeter edges: v0 -> (v1, edge, face)
    outgoing = {}
    boundary_edges = []
    for f in island_set:
        for lp in f.loops:
            e = lp.edge
            in_cnt = sum(1 for lf in e.link_faces if lf in island_set)
            if in_cnt == 1:
                v0 = lp.vert
                v1 = lp.link_loop_next.vert
                outgoing.setdefault(v0, []).append((v1, e, f))
                boundary_edges.append(e)

    visited_edges = set()
    loops = []
    for e_seed in boundary_edges:
        if e_seed in visited_edges:
            continue
        # Find starting directed step for e_seed
        start_v = None
        for v_a, items in outgoing.items():
            for v_b, e_i, _f_i in items:
                if e_i == e_seed:
                    start_v = v_a
                    break
            if start_v is not None:
                break
        if start_v is None:
            continue

        verts_loop = []
        edges_loop = []
        cur_v = start_v
        while True:
            nxt = None
            for cand in outgoing.get(cur_v, ()):
                if cand[1] not in visited_edges:
                    nxt = cand
                    break
            if nxt is None:
                break
            v_next, e_cur, _f_cur = nxt
            visited_edges.add(e_cur)
            verts_loop.append(cur_v)
            edges_loop.append(e_cur)
            cur_v = v_next
            if cur_v == start_v:
                break
        if verts_loop:
            loops.append((verts_loop, edges_loop))
    return loops


def solidify_trim_faces(
    obj,
    layout=None,
    *,
    thickness_m=0.10,
    split_outer_inner=False,
    inner_thickness_m=0.10,
    fill_back=True,
    flip_direction=False,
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
    Trim-aware Solidify (Figure 4):
    - Uniform thickness by default (`outer == inner == thickness_m`), with optional `split_outer_inner`
      to control outer perimeter rim depth and inner opening rim depth independently.
    - Back cap enabled by default (`fill_back=True`), toggleable off for open-back wall moldings.
    - Runs in exact 1:1 metric world space across non-uniform scales and cm scenes.
    - Automatically orients rim walls lengthwise along perimeter edges, preserves front faces & Lightmap UV2,
      and syncs clean 1:1 Trim UVs (`STRICT_CROP`) on all newly generated rim & back faces.
    """
    if obj is None or obj.type != "MESH":
        return {"ok": False, "error": "请先选中一个网格模型"}

    d_out = max(0.0, float(thickness_m))
    d_in = max(0.0, float(inner_thickness_m)) if split_outer_inner else d_out
    if d_out <= 1e-5 and d_in <= 1e-5:
        return {"ok": False, "error": "厚度不能同时为 0，请设置大于 0 的厚度"}

    mw = metric_matrix(obj)
    if abs(mw.to_3x3().determinant()) < 1e-12:
        return {"ok": False, "error": "物体世界变换矩阵奇异（存在零缩放），无法计算真实世界厚度"}
    mw_inv = mw.inverted()

    sheets = build_sheet_layout_map()
    fallback_img, fallback_sid, fallback_reg = (
        _resolve_sheet_and_region(layout, region_id, image=image) if layout else (image, 0, None)
    )
    req_side_rid = int(side_region_id) if side_region_id else 0
    side_reg = None
    side_sid = fallback_sid
    if layout is not None and req_side_rid > 0:
        _s_img, side_sid, side_reg = _resolve_sheet_and_region(layout, req_side_rid, image=image)
        if side_reg is None:
            return {"ok": False, "error": f"找不到指定的侧面区块 #{req_side_rid}"}

    mats_to_append_list = []
    fallback_mat_idx = None
    if auto_assign_material and fallback_img is not None:
        mat = ensure_trim_material_for_image(fallback_img, uv_name=uv_layer_name)
        if mat is not None:
            fallback_mat_idx, extra_m = material_slot(obj, mat)
            mats_to_append_list.extend(extra_m)
    side_mat_idx = fallback_mat_idx

    try:
        with draft(obj) as bm:
            layers = ensure_bmesh_layers(bm)
            sheet_layer = layers[ATTR_FACE_SHEET_ID]
            region_layer = layers[ATTR_FACE_REGION_ID]
            orient_layer = layers[ATTR_FACE_ORIENT]
            zone_layer = layers[ATTR_FACE_ZONE]
            uv_key_layer = layers[ATTR_FACE_UV]

            is_edit = obj.mode == "EDIT"
            if is_edit:
                target_faces = [f for f in bm.faces if f.select]
                if not target_faces:
                    return {"ok": False, "error": "请在编辑模式下先选中要增加厚度的面"}
            else:
                target_faces = list(bm.faces)
                if not target_faces:
                    return {"ok": False, "error": "当前网格没有任何面"}

            target_set = set(target_faces)
            # Group target faces into edge-connected islands
            visited_f = set()
            islands = []
            for f in target_faces:
                if f in visited_f:
                    continue
                comp = []
                stack = [f]
                visited_f.add(f)
                while stack:
                    cur = stack.pop()
                    comp.append(cur)
                    for e in cur.edges:
                        for nf in e.link_faces:
                            if nf in target_set and nf not in visited_f:
                                visited_f.add(nf)
                                stack.append(nf)
                islands.append(comp)

            # Verify at least one island has boundary edges (cannot solidify an already closed watertight shell)
            any_boundary = any(
                sum(1 for lf in e.link_faces if lf in target_set) == 1
                for f in target_faces
                for e in f.edges
            )
            if not any_boundary:
                return {"ok": False, "error": "选中的网格已是封闭立体，无需再增加厚度"}

            next_zone = max((int(f[zone_layer]) for f in bm.faces), default=0) + 1
            new_rim_faces = []
            new_back_faces = []
            newly_assigned_front = []
            outer_rim_count = 0
            inner_rim_count = 0
            has_inner_loops = False
            used_fallback_mat = False

            for island in islands:
                island_set = set(island)
                # Area-weighted average metric normal for clean extrusion direction
                n_sum = Vector((0.0, 0.0, 0.0))
                for f in island:
                    n_f = _metric_face_world_normal(f, mw)
                    c_pts = [mw @ v.co for v in f.verts]
                    area = 0.0
                    for i in range(1, len(c_pts) - 1):
                        area += 0.5 * (c_pts[i] - c_pts[0]).cross(c_pts[i + 1] - c_pts[0]).length
                    n_sum += n_f * max(area, 1e-8)
                n_avg = n_sum.normalized() if n_sum.length > 1e-12 else Vector((0.0, 0.0, 1.0))
                dir_vec = n_avg if flip_direction else -n_avg

                # Orthonormal 2D projection basis on island plane
                ref = Vector((0.0, 0.0, 1.0)) if abs(n_avg.z) < 0.9 else Vector((1.0, 0.0, 0.0))
                bx = n_avg.cross(ref).normalized()
                by = n_avg.cross(bx).normalized()

                loops = _extract_island_boundary_loops(island_set)
                loops_2d = [
                    [((mw @ v.co).dot(bx), (mw @ v.co).dot(by)) for v in vlist]
                    for vlist, _elist in loops
                ]
                loop_classes = classify_boundary_loops_2d(loops_2d)

                outer_verts = set()
                inner_verts = set()
                edge_roles = {}
                for (vlist, elist), info in zip(loops, loop_classes):
                    role = info["role"]
                    if role == "OUTER":
                        outer_verts.update(vlist)
                    else:
                        has_inner_loops = True
                        inner_verts.update(vlist)
                    for e_b in elist:
                        edge_roles[e_b] = role

                # Assign exact metric extrusion depth per vertex (outer vs inner vs interior)
                island_verts = list({v for f in island for v in f.verts})
                outer_pts = [mw @ v.co for v in outer_verts]
                inner_pts = [mw @ v.co for v in inner_verts]
                vert_depth = {}
                for v in island_verts:
                    if v in outer_verts and v in inner_verts:
                        vert_depth[v] = 0.5 * (d_out + d_in)
                    elif v in outer_verts:
                        vert_depth[v] = d_out
                    elif v in inner_verts:
                        vert_depth[v] = d_in
                    else:
                        if (not split_outer_inner) or (not inner_pts) or abs(d_out - d_in) <= 1e-6:
                            vert_depth[v] = d_out
                        else:
                            pw = mw @ v.co
                            dist_o = min((pw - op).length for op in outer_pts) if outer_pts else 1.0
                            dist_i = min((pw - ip).length for ip in inner_pts) if inner_pts else 1.0
                            tot = dist_o + dist_i
                            w_in = dist_o / tot if tot > 1e-8 else 0.5
                            vert_depth[v] = d_out * (1.0 - w_in) + d_in * w_in

                # Capture front face world U-axis before any flipping so back faces match Trim grain direction
                front_u_dirs = {}
                for f in island:
                    if len(f.verts) == 4:
                        fr = get_quad_frame(f, mw, int(f[orient_layer]))
                        if fr is not None:
                            front_u_dirs[f] = ((mw @ fr["corners"][1].co) - (mw @ fr["corners"][0].co)).normalized()
                    # Assign fallback region to untextured front faces if active Trim layout exists
                    if int(f[region_layer]) <= 0 and fallback_reg is not None:
                        f[sheet_layer] = fallback_sid
                        f[region_layer] = int(fallback_reg["id"])
                        f[zone_layer] = next_zone
                        if fallback_mat_idx is not None:
                            f.material_index = fallback_mat_idx
                            used_fallback_mat = True
                        newly_assigned_front.append(f)

                # Create back vertices in 1:1 metric world space, mapped cleanly back via mw_inv
                back_map = {}
                for v in island_verts:
                    dv = vert_depth[v]
                    if dv > 1e-5:
                        back_map[v] = bm.verts.new(mw_inv @ ((mw @ v.co) + dir_vec * dv))
                    else:
                        back_map[v] = v

                # Build manifold rim walls along every boundary edge of the island
                rim_zone = next_zone + 1
                back_zone = next_zone + 2
                next_zone += 3

                for f in island:
                    f_sid = int(f[sheet_layer])
                    f_rid = int(f[region_layer])
                    f_uv_key = int(f[uv_key_layer])
                    f_mat = f.material_index
                    f_smooth = bool(f.smooth)

                    for lp in f.loops:
                        e = lp.edge
                        if e not in edge_roles:
                            continue
                        v0 = lp.vert
                        v1 = lp.link_loop_next.vert
                        b0 = back_map[v0]
                        b1 = back_map[v1]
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
                        if f_uv_key and not uv_layer_name:
                            rf[uv_key_layer] = f_uv_key
                        rf.smooth = f_smooth
                        edge_dir_w = (mw @ v1.co) - (mw @ v0.co)
                        if len(rf.verts) == 4:
                            rf[orient_layer] = _pick_orient_for_world_axis(rf, mw, edge_dir_w, tile_mode=rim_tile_mode)
                        new_rim_faces.append(rf)
                        if edge_roles[e] == "OUTER":
                            outer_rim_count += 1
                        else:
                            inner_rim_count += 1

                # Build optional back cap faces (default ON) with outward normals
                if fill_back:
                    for f in island:
                        raw_bv = [back_map[v] for v in f.verts]
                        # Deduplicate consecutive identical vertices if any ring had zero depth
                        bverts = []
                        for bv in raw_bv:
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
                        copy_face_tss_attrs(f, bf, layers)
                        bf[zone_layer] = back_zone
                        bf.material_index = f.material_index
                        bf.smooth = bool(f.smooth)
                        if len(bf.verts) == 4 and f in front_u_dirs:
                            bf[orient_layer] = _pick_orient_for_world_axis(
                                bf, mw, front_u_dirs[f], match_axis="U", exact_sign=False
                            )
                        new_back_faces.append(bf)

                # If extruding forward (+normal), flip original front faces so solid normals point outward
                if flip_direction:
                    bmesh.ops.reverse_faces(bm, faces=island)

            bm.normal_update()

            sync_targets = []
            seen_s = set()
            for f in newly_assigned_front + new_rim_faces + new_back_faces:
                if f.is_valid and int(f[region_layer]) > 0 and f not in seen_s:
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
                    sheet_layouts=sheets,
                )

            if is_edit:
                bm.select_mode = {"FACE"}
                for f in new_rim_faces + new_back_faces:
                    if f.is_valid:
                        f.select = True
                bm.select_flush_mode()

            commit_group([(obj, bm, tuple(mats_to_append_list) if used_fallback_mat else ())])
            return {
                "ok": True,
                "rim_faces": len(new_rim_faces),
                "outer_rim_faces": outer_rim_count,
                "inner_rim_faces": inner_rim_count,
                "back_faces": len(new_back_faces),
                "mapped_faces": mapped,
                "outer_thickness_m": round(d_out, 6),
                "inner_thickness_m": round(d_in, 6),
                "fill_back": bool(fill_back),
                "has_inner_loops": bool(has_inner_loops),
            }
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}

