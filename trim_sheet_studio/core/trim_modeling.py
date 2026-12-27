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
    ATTR_FACE_ZONE,
    ATTR_FACE_UV,
    INT_TO_FIT_MODE,
    ensure_bmesh_layers,
    encode_orient,
)
from ..utils.uv_compat import ensure_bmesh_uv_layer, channel_id
from .layout_service import (
    build_sheet_layout_map,
    ensure_trim_material_for_image,
    get_image_sheet_id,
    resolve_layout_for_face,
)
from .quad_slicer import stage_sync
from .ring_topology import get_quad_frame
from .transaction import draft, commit_group, material_slot, metric_matrix
from .trim_modeling_math import (
    build_trim_frame_recipe,
    resolve_region_strip_width,
    snap_angle_deg,
)
from .uv_mapper import map_non_quad_face_uv


def _resolve_sheet_and_region(layout, region_id, image=None):
    img = image
    if img is None and layout and layout.get("image_name"):
        img = bpy.data.images.get(layout["image_name"])
    sid = get_image_sheet_id(img, persist=True) if img is not None else 0
    reg = None
    if layout and layout.get("regions"):
        if region_id and int(region_id) > 0:
            reg = get_region_by_id(layout, int(region_id))
        if reg is None:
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
    fallback_quad_faces=None,
):
    """Map non-quad assigned faces cleanly and run stage_sync on assigned quad faces."""
    mapped = 0
    sheets = sheet_layouts if sheet_layouts is not None else build_sheet_layout_map()
    sheet_layer = layers[ATTR_FACE_SHEET_ID]
    region_layer = layers[ATTR_FACE_REGION_ID]
    uv_key_layer = layers[ATTR_FACE_UV]
    uv_layer = ensure_bmesh_uv_layer(bm, uv_layer_name)
    mw = metric_matrix(obj)

    for nf in non_quad_faces:
        if not nf.is_valid:
            continue
        rid = int(nf[region_layer])
        if rid <= 0:
            continue
        f_lay = resolve_layout_for_face(int(nf[sheet_layer]), layout, sheets)
        reg = index_regions_by_id(f_lay).get(rid)
        if reg is not None:
            nf[uv_key_layer] = channel_id(uv_layer.name)
            if map_non_quad_face_uv(nf, reg, f_lay, mw, uv_layer, layers):
                mapped += 1

    valid_quads = [f for f in quad_faces if f.is_valid and len(f.verts) == 4 and int(f[region_layer]) > 0]
    if valid_quads:
        try:
            rep = stage_sync(
                obj,
                bm,
                layout,
                valid_quads,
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
        except (ValueError, RuntimeError):
            if fallback_quad_faces:
                fb = [
                    f for f in fallback_quad_faces if f.is_valid and len(f.verts) == 4 and int(f[region_layer]) > 0
                ]
                if fb:
                    rep = stage_sync(
                        obj,
                        bm,
                        layout,
                        fb,
                        remainder_mode=remainder_mode,
                        repeat_mode=repeat_mode,
                        anchor_mode=anchor_mode,
                        uv_layer_name=uv_layer_name,
                        strip_scale_mode=strip_scale_mode,
                        keep_uv_in_01=keep_uv_in_01,
                        sheet_layouts=sheets,
                        dissolve=False,
                        resize_mode="NONE",
                    )
                    mapped += int(rep.get("mapped_faces", 0))
    return mapped


def create_trim_frame_object(
    context,
    layout,
    region_id=1,
    *,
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
    """Create a parametric 3D door/window frame pre-assigned to the active Trim Sheet & 1:1 UVs."""
    img, sid, reg = _resolve_sheet_and_region(layout, region_id, image=image)
    if reg is None:
        return {"ok": False, "error": "当前图组没有可用区块，请先初始化 Trim 布局"}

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

    if context.active_object is not None and context.active_object.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")

    default_name = "TSS_WindowFrame" if recipe["meta"]["frame_type"] == "WINDOW_4" else "TSS_DoorFrame"
    obj_name = name or default_name
    mesh = bpy.data.meshes.new(obj_name)
    mesh.from_pydata(recipe["verts"], [], recipe["faces"])
    mesh.update()
    obj = bpy.data.objects.new(obj_name, mesh)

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

    mat_idx = None
    mats_to_append = ()
    mat_name = ""
    if auto_assign_material and img is not None:
        mat = ensure_trim_material_for_image(img)
        if mat is not None:
            mat_idx, mats_to_append = material_slot(obj, mat)
            mat_name = mat.name

    rid = int(reg["id"])
    with draft(obj) as bm:
        bm.faces.ensure_lookup_table()
        layers = ensure_bmesh_layers(bm)
        sheet_layer = layers[ATTR_FACE_SHEET_ID]
        region_layer = layers[ATTR_FACE_REGION_ID]
        orient_layer = layers[ATTR_FACE_ORIENT]
        zone_layer = layers[ATTR_FACE_ZONE]
        for face, rot_steps in zip(bm.faces, recipe["face_orients"]):
            face[sheet_layer] = sid
            face[region_layer] = rid
            face[orient_layer] = encode_orient(int(rot_steps), 0, 0)
            face[zone_layer] = 0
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

    obj["tss_frame_recipe"] = json.dumps(
        {**recipe["meta"], "region_id": rid, "sheet_id": sid},
        ensure_ascii=False,
    )
    return {
        "ok": True,
        "object": obj,
        "object_name": obj.name,
        "region_id": rid,
        "bar_width_m": recipe["meta"]["bar_width_m"],
        "face_count": len(obj.data.polygons),
        "mapped_faces": int(rep.get("mapped_faces", 0)),
        "material_assigned": mat_name,
        "meta": recipe["meta"],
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
    Bevel selected Edit-Mode edges with exact Trim strip face width (`offset_type='WIDTH'`),
    assign newly created bevel faces to `region_id` (auto-oriented lengthwise along the bevel
    strip) without altering adjacent faces' region tags, and refresh UVs cleanly.
    """
    if obj is None or obj.type != "MESH":
        return {"ok": False, "error": "请先选中一个网格模型"}
    if obj.mode != "EDIT":
        return {"ok": False, "error": "请在编辑模式下选中要倒角的边"}

    img, sid, reg = _resolve_sheet_and_region(layout, region_id, image=image)
    if reg is None:
        return {"ok": False, "error": "当前图组没有可用区块，请先初始化 Trim 布局"}
    rid = int(reg["id"])
    tile_mode = str(reg.get("tile_mode") or "TILE_U")

    eff_width_m = (
        resolve_region_strip_width(reg, fallback=width_m)
        if snap_to_region_width
        else max(0.002, float(width_m))
    )
    sx, sy, sz = (abs(float(v)) for v in obj.scale)
    avg_scale = max(1e-4, (sx + sy + sz) / 3.0)
    local_width = eff_width_m / avg_scale
    seg_count = max(1, min(8, int(segments)))

    mat_idx = None
    mats_to_append = ()
    mat_name = ""
    if auto_assign_material and img is not None:
        mat = ensure_trim_material_for_image(img)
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

            existing_faces = set(bm.faces)
            ret = bmesh.ops.bevel(
                bm,
                geom=sel_edges,
                offset=local_width,
                offset_type="WIDTH",
                segments=seg_count,
                profile=0.5,
                affect="EDGES",
                clamp_overlap=bool(clamp_overlap),
            )
            new_faces = [f for f in ret.get("faces", ()) if f.is_valid and f not in existing_faces]
            if not new_faces:
                return {"ok": False, "error": "倒角未生成新面，请确认选中的是可倒角网格边"}

            for v in bm.verts:
                v.select = False
            for e in bm.edges:
                e.select = False
            for f in bm.faces:
                f.select = False

            mw = metric_matrix(obj)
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
                nf[zone_layer] = 0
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
    by exact modular steps (e.g. +/-90 deg, +/-45 deg) without drifting Object Origin or scale.
    """
    if obj is None or obj.type != "MESH":
        return {"ok": False, "error": "请先选中一个网格模型"}
    axis_char = str(axis or "Z").upper()
    if axis_char not in ("X", "Y", "Z"):
        return {"ok": False, "error": f"无效旋转轴: {axis}"}

    rad = math.radians(float(angle_deg))
    rot3 = Matrix.Rotation(rad, 3, axis_char)

    if obj.mode != "EDIT":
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
            bmesh.ops.rotate(bm, cent=Vector((0.0, 0.0, 0.0)), matrix=rot3, verts=sel_verts)
            bm.normal_update()
            sel_set = set(sel_verts)
            touched_faces = [
                f for f in bm.faces if f.is_valid and int(f[region_layer]) > 0 and any(v in sel_set for v in f.verts)
            ]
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
    and refreshing Trim UVs cleanly.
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

            orient_layer = layers[ATTR_FACE_ORIENT]
            sync_u_layer = layers.get("tss_synced_len_u")
            sync_v_layer = layers.get("tss_synced_len_v")
            mw = metric_matrix(obj)
            lin = mw.to_3x3()
            old_u_edges = {}
            for f in target_faces:
                if f.is_valid and len(f.verts) == 4 and int(f[region_layer]) > 0:
                    f_edges = list(f.edges)
                    e_pair_0 = (f_edges[0], f_edges[2])
                    e_pair_1 = (f_edges[1], f_edges[3])
                    su = float(f[sync_u_layer]) if sync_u_layer is not None else 0.0
                    sv = float(f[sync_v_layer]) if sync_v_layer is not None else 0.0
                    if su > 1e-4 and sv > 1e-4 and abs(su - sv) > 1e-3 * max(su, sv):
                        l0 = 0.5 * sum((lin @ (e.verts[1].co - e.verts[0].co)).length for e in e_pair_0)
                        l1 = 0.5 * sum((lin @ (e.verts[1].co - e.verts[0].co)).length for e in e_pair_1)
                        old_u_edges[f] = e_pair_0 if (abs(l0 - su) + abs(l1 - sv)) <= (abs(l1 - su) + abs(l0 - sv)) else e_pair_1
                    else:
                        fr = get_quad_frame(f, mw, int(f[orient_layer]))
                        if fr is not None:
                            old_u_edges[f] = (fr["edges"][0], fr["edges"][2])

            for v in target_verts:
                v.co[axis_idx] = -v.co[axis_idx]
            if target_faces:
                bmesh.ops.reverse_faces(bm, faces=target_faces)
            bm.normal_update()

            for f, u_pair in old_u_edges.items():
                if not f.is_valid or len(f.verts) != 4:
                    continue
                cur_mask = int(f[orient_layer])
                new_fr = get_quad_frame(f, mw, cur_mask)
                if new_fr is not None and new_fr["edges"][0] not in u_pair:
                    rot = (cur_mask & 0x3)
                    fu = (cur_mask >> 2) & 0x1
                    fv = (cur_mask >> 3) & 0x1
                    f[orient_layer] = encode_orient((rot + 1) % 4, fu, fv)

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
                    dissolve=not is_edit,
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
