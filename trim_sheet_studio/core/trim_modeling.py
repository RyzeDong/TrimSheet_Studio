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
