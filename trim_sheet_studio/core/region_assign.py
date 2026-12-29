# -*- coding: utf-8 -*-
"""Face region assignment, orientation memory rotation/flip, and selection helpers."""

import bpy
import bmesh

from ..schema.mesh_attrs import (
    ATTR_EDGE_AUTOCUT,
    ATTR_FACE_BEVEL,
    ATTR_FACE_PHASE_MODE,
    ATTR_FACE_PHASE_U,
    ATTR_FACE_PHASE_V,
    ATTR_FACE_RIM,
    ATTR_FACE_SHEET_ID,
    ATTR_FACE_REGION_ID,
    ATTR_FACE_ORIENT,
    ATTR_FACE_FIT_MODE,
    ATTR_FACE_SYNCED_U,
    ATTR_FACE_SYNCED_V,
    ATTR_FACE_ZONE,
    ATTR_FACE_WEIGHT,
    ATTR_FACE_UV,
    ensure_bmesh_layers,
    decode_orient,
    encode_orient,
)
from ..schema.layout_schema import get_region_by_id
from ..utils.uv_compat import ensure_bmesh_uv_layer, channel_id, uv_channels, bound_uv
from .layout_service import (
    build_sheet_layout_map,
    ensure_trim_material_for_image,
    get_image_sheet_id,
    resolve_layout_for_face,
)
from .uv_mapper import map_quad_face_uv, map_non_quad_face_uv, map_spatial_polygon_face_uv
from .ring_topology import get_quad_frame, sampling_spans, breakpoints, phase
from .transaction import bmesh_view, snapshot, commit_group, material_slot, metric_matrix
from .quad_slicer import stage_sync
from .placement import propose, cancel
from .solid_rim import adopt_legacy_rims


def _initial_uv(face, reg, mw, orient, keep, scale):
    """Use the correct subrange now whenever the artwork fits without a cut."""
    rules = reg.get("rules")
    if not rules:
        return {}
    frame = get_quad_frame(face, mw, orient)
    kwargs = {"fit_mode": rules["crop"], "repeat_mode": rules["repeat"]}
    if rules["repeat"] == "MIRROR":
        keep = True
    spans = sampling_spans(reg, frame, rules["crop"], "START", keep, scale)
    for axis, span in zip("UV", spans):
        if not breakpoints(span):
            kwargs[axis.lower() + "_phase"] = phase(span, 0.0, 1.0)[:2]
    return kwargs


def assign_region_to_faces(
    obj,
    region_id,
    layout=None,
    face_indices=None,
    orient=None,
    map_uv_immediately=True,
    uv_layer_name="",
    strip_scale_mode="KEEP_ASPECT",
    keep_uv_in_01=True,
    image=None,
    auto_assign_material=True,
):
    """
    Assign a trim region ID to selected (or specified) faces:
    - Optionally auto-assigns the matching Trim Sheet material to those faces
    - Maps initial UV cleanly inside [0, 1] when keep_uv_in_01=True
    """
    if obj is None or obj.type != "MESH":
        return {"ok": False, "error": "目标不是网格物体"}

    img = image
    if img is None and layout and layout.get("image_name"):
        img = bpy.data.images.get(layout["image_name"])
    reg = get_region_by_id(layout, region_id) if (layout and region_id > 0) else None
    if region_id and reg is None:
        return {"ok": False, "error": "目标区块不存在"}

    bm, is_edit = snapshot(obj), obj.mode == "EDIT"
    try:
        bm.faces.ensure_lookup_table()
        layers = ensure_bmesh_layers(bm)
        sheet_layer = layers[ATTR_FACE_SHEET_ID]
        region_layer = layers[ATTR_FACE_REGION_ID]
        orient_layer = layers[ATTR_FACE_ORIENT]
        zone_layer = layers[ATTR_FACE_ZONE]
        uv_key_layer = layers[ATTR_FACE_UV]
        weight_layer = layers[ATTR_FACE_WEIGHT]
        fit_layer = layers[ATTR_FACE_FIT_MODE]
        sync_u_layer = layers[ATTR_FACE_SYNCED_U]
        sync_v_layer = layers[ATTR_FACE_SYNCED_V]
        bevel_layer = layers[ATTR_FACE_BEVEL]
        autocut_layer = layers[ATTR_EDGE_AUTOCUT]

        uv_layer = ensure_bmesh_uv_layer(bm, uv_layer_name) if map_uv_immediately else None

        if face_indices is not None:
            idx_set = set(face_indices)
            targets = [f for f_idx, f in enumerate(bm.faces) if f_idx in idx_set]
        elif is_edit:
            targets = [f for f in bm.faces if f.select]
        else:
            targets = list(bm.faces)

        if not targets:
            return {"ok": False, "error": "请先选中至少一个面"}

        cancel(obj)
        mw = metric_matrix(obj)
        rim_layer = layers[ATTR_FACE_RIM]
        sheets = None
        if reg and map_uv_immediately and (
            reg["tile_mode"] == "FIT_LOCKED"
            or any(f[rim_layer] or f[bevel_layer] or f[zone_layer] for f in targets)
        ):
            sheets = build_sheet_layout_map()
            adopt_legacy_rims(obj, bm, layers, mw, layout, sheets)
        # An existing wall or bevel strip already has physical geometry. Fixed-height
        # placement would split the shell instead of replacing its artwork.
        if region_id and map_uv_immediately and not all(f[rim_layer] or f[bevel_layer] for f in targets):
            proposal = propose(
                obj,
                bm,
                targets,
                reg,
                layout,
                img,
                uv_layer_name,
                auto_assign_material,
                orient=orient,
                keep_uv_in_01=keep_uv_in_01,
                strip_scale_mode=strip_scale_mode,
            )
            if proposal is not None:
                return proposal

        # Compute sheet_id without persisting until all staging validations succeed
        sheet_id = get_image_sheet_id(img, persist=False) if img and region_id else 0
        strip_quads = []
        has_bevel_targets = any(f[bevel_layer] for f in targets)
        # Detect partial reassignment of an existing zone so different regions never share one zone ID
        target_set = set(targets)
        zone_counts = {}
        for f in bm.faces:
            z = f[zone_layer]
            if z > 0:
                zone_counts[z] = zone_counts.get(z, 0) + 1
        target_zone_counts = {}
        for f in targets:
            z = f[zone_layer]
            if z > 0:
                target_zone_counts[z] = target_zone_counts.get(z, 0) + 1
        partial_zones = {z for z, c in target_zone_counts.items() if c < zone_counts.get(z, 0)}

        next_zone = max((f[zone_layer] for f in bm.faces), default=0) + 1
        split_zone_map = {}

        phase_mode_layer = layers[ATTR_FACE_PHASE_MODE]
        phase_u_layer = layers[ATTR_FACE_PHASE_U]
        phase_v_layer = layers[ATTR_FACE_PHASE_V]
        for f in targets:
            if int(region_id) <= 0:
                f[zone_layer] = 0
                f[uv_key_layer] = 0
                f[region_layer] = 0
                f[sheet_layer] = 0
                f[fit_layer] = 0
                f[weight_layer] = 0.0
                f[sync_u_layer] = 0.0
                f[sync_v_layer] = 0.0
                f[phase_mode_layer] = 0
                f[phase_u_layer] = 0.0
                f[phase_v_layer] = 0.0
                if orient is not None:
                    f[orient_layer] = int(orient)
                continue

            cur_z = f[zone_layer]
            if cur_z == 0:
                f[zone_layer] = next_zone
                next_zone += 1
            elif cur_z in partial_zones:
                if cur_z not in split_zone_map:
                    split_zone_map[cur_z] = next_zone
                    next_zone += 1
                f[zone_layer] = split_zone_map[cur_z]

            is_rim = (map_uv_immediately and f[rim_layer] and len(f.verts) == 4
                      and reg["tile_mode"] in ("TILE_U", "TILE_V"))
            is_bevel = (map_uv_immediately and f[bevel_layer] in (1, 2, 4) and len(f.verts) == 4
                        and reg["tile_mode"] in ("TILE_U", "TILE_V"))
            is_strip = is_rim or is_bevel
            if is_bevel:
                for edge in f.edges:
                    if edge[autocut_layer]:
                        edge[autocut_layer] = 0
            if is_strip:
                strip_quads.append(f)
                if orient is None and sheets is not None:
                    old = resolve_layout_for_face(f[sheet_layer], layout, sheets)
                    old_reg = get_region_by_id(old, f[region_layer])
                    old_vertical = old_reg is not None and old_reg["tile_mode"] == "TILE_V"
                    new_vertical = reg["tile_mode"] == "TILE_V"
                    rot, fu, fv = decode_orient(f[orient_layer])
                    f[orient_layer] = encode_orient(rot + int(old_vertical) - int(new_vertical), fu, fv)
            if not (is_strip and not uv_layer_name and f[uv_key_layer]):
                f[uv_key_layer] = channel_id(uv_layer.name) if uv_layer else 0
            f[region_layer] = int(region_id)
            f[sheet_layer] = int(sheet_id)
            if orient is not None:
                f[orient_layer] = int(orient)

            if map_uv_immediately and reg["tile_mode"] != "FIT_LOCKED" and not is_strip:
                if len(f.verts) == 4:
                    map_quad_face_uv(
                        f,
                        reg,
                        layout,
                        mw,
                        uv_layer,
                        layers,
                        strip_scale_mode=strip_scale_mode,
                        keep_uv_in_01=keep_uv_in_01,
                        **_initial_uv(f, reg, mw, f[orient_layer], keep_uv_in_01, strip_scale_mode),
                    )
                elif int(f[phase_mode_layer]) == 2:
                    map_spatial_polygon_face_uv(
                        f,
                        reg,
                        layout,
                        mw,
                        uv_layer,
                        layers,
                        keep_uv_in_01=keep_uv_in_01,
                    )
                else:
                    map_non_quad_face_uv(f, reg, layout, mw, uv_layer, layers)

        resized = []
        if map_uv_immediately and reg and (strip_quads or reg["tile_mode"] == "FIT_LOCKED"):
            quad_targets = strip_quads or [f for f in targets if len(f.verts) == 4]
            non_quad_targets = [f for f in targets if len(f.verts) != 4]
            if quad_targets:
                if sheets is None:
                    sheets = build_sheet_layout_map()
                if sheets.get(sheet_id, {}).get("ambiguous"):
                    raise ValueError("图组身份重复，请先核对图组")
                sheets[sheet_id] = layout
                preserve_geom = bool(strip_quads or has_bevel_targets)
                res = stage_sync(
                    obj,
                    bm,
                    layout,
                    quad_targets,
                    uv_layer_name=uv_layer_name,
                    sheet_layouts=sheets,
                    strip_scale_mode=strip_scale_mode,
                    keep_uv_in_01=keep_uv_in_01,
                    resize_mode="NONE",
                    dissolve=not preserve_geom,
                    allow_cuts=not preserve_geom,
                )
                resized = res["resized"]
            for nf in non_quad_targets:
                map_non_quad_face_uv(nf, reg, layout, mw, uv_layer, layers)

        # Defer external Blender ID writes (material creation & sheet_id persist) until staging passes!
        mat_slot_idx, mat_name_assigned, materials = -1, "", ()
        if auto_assign_material and region_id and img:
            mat = ensure_trim_material_for_image(img, uv_layer_name)
            mat_slot_idx, materials = material_slot(obj, mat)
            mat_name_assigned = mat.name if mat else ""
            if mat_slot_idx >= 0:
                for f in bm.faces:
                    if f.is_valid and (f in target_set or (
                        f[region_layer] == int(region_id)
                        and f[sheet_layer] == int(sheet_id)
                        and f[zone_layer] in {tf[zone_layer] for tf in targets if tf.is_valid}
                    )):
                        f.material_index = mat_slot_idx

        if img and region_id:
            get_image_sheet_id(img, persist=True)
        commit_group([(obj, bm, materials)])
        return {
            "ok": True,
            "resized": resized,
            "sheet_id": int(sheet_id),
            "region_id": int(region_id),
            "assigned_faces": len(targets),
            "material_assigned": mat_name_assigned,
        }
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        bm.free()


def transform_face_orientation(
    obj,
    layout,
    delta_rot=0,
    toggle_flip_u=False,
    toggle_flip_v=False,
    face_indices=None,
    uv_layer_name="",
    strip_scale_mode="KEEP_ASPECT",
    keep_uv_in_01=True,
    sheet_layouts=None,
):
    """Rotate (by 90 deg steps) or flip stored UV orientation memory on target faces and refresh UV."""
    if obj is None or obj.type != "MESH":
        return {"ok": False, "error": "目标不是网格物体"}

    bm, is_edit = snapshot(obj), obj.mode == "EDIT"
    try:
        bm.faces.ensure_lookup_table()
        layers = ensure_bmesh_layers(bm)
        sheet_layer = layers[ATTR_FACE_SHEET_ID]
        region_layer = layers[ATTR_FACE_REGION_ID]
        orient_layer = layers[ATTR_FACE_ORIENT]
        uv_key_layer = layers[ATTR_FACE_UV]
        uv_layer = ensure_bmesh_uv_layer(bm, uv_layer_name)
        mw = metric_matrix(obj)

        if face_indices is not None:
            idx_set = set(face_indices)
            targets = [f for f_idx, f in enumerate(bm.faces) if f_idx in idx_set]
        elif is_edit:
            targets = [f for f in bm.faces if f.select]
        else:
            targets = [f for f in bm.faces if int(f[region_layer]) > 0]

        if not targets:
            return {"ok": False, "error": "没有选中的面"}

        channels = uv_channels(bm)
        updated = 0
        for f in targets:
            rot, fu, fv = decode_orient(f[orient_layer])
            rot = (rot + int(delta_rot)) % 4
            if toggle_flip_u:
                fu = not fu
            if toggle_flip_v:
                fv = not fv
            f[orient_layer] = encode_orient(rot, fu, fv)

            rid = int(f[region_layer])
            sid = int(f[sheet_layer])
            f_layout = resolve_layout_for_face(sid, layout, sheet_layouts)
            reg = get_region_by_id(f_layout, rid) if rid > 0 else None
            if reg is not None:
                target_uv = uv_layer if uv_layer_name else bound_uv(f, layers, channels, uv_layer)
                if uv_layer_name:
                    f[uv_key_layer] = channel_id(target_uv.name)
                if len(f.verts) == 4:
                    map_quad_face_uv(
                        f,
                        reg,
                        f_layout,
                        mw,
                        target_uv,
                        layers,
                        strip_scale_mode=strip_scale_mode,
                        keep_uv_in_01=keep_uv_in_01,
                        **_initial_uv(f, reg, mw, f[orient_layer], keep_uv_in_01, strip_scale_mode),
                    )
                elif int(f[layers[ATTR_FACE_PHASE_MODE]]) == 2:
                    map_spatial_polygon_face_uv(
                        f,
                        reg,
                        f_layout,
                        mw,
                        target_uv,
                        layers,
                        keep_uv_in_01=keep_uv_in_01,
                    )
                else:
                    map_non_quad_face_uv(f, reg, f_layout, mw, target_uv, layers)
            updated += 1

        commit_group([(obj, bm, ())])
        return {"ok": True, "updated_faces": updated}
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        bm.free()


def select_faces_in_edit_mode(obj, predicate):
    """
    Select exact visible faces matching `predicate(face_idx, face, bm)` without upward
    vertex/edge selection leakage (e.g. opposite faces of a rectangular bar sharing all 8 verts).
    Switches Edit Mode explicitly to Face selection mode and verifies the final selected face set.
    """
    if obj is None or obj.type != "MESH" or obj.mode != "EDIT":
        return {"ok": False, "error": "请在编辑模式下选择面"}

    bm = bmesh.from_edit_mesh(obj.data)
    ts = getattr(bpy.context, "tool_settings", None)
    if ts is not None and hasattr(ts, "mesh_select_mode"):
        try:
            ts.mesh_select_mode = (False, False, True)
        except (AttributeError, RuntimeError):
            pass
    bm.select_mode = {"FACE"}

    for v in bm.verts:
        v.select_set(False)
    for e in bm.edges:
        e.select_set(False)
    for f in bm.faces:
        f.select_set(False)
    bm.select_history.clear()

    matched_indices = []
    hidden_indices = []
    for f_idx, f in enumerate(bm.faces):
        if predicate(f_idx, f, bm):
            matched_indices.append(f_idx)
            if f.hide:
                hidden_indices.append(f_idx)
            else:
                f.select = True

    # Flush strictly downward from FACE mode (never upward via select_flush(True))
    bm.select_flush_mode()
    bmesh.update_edit_mesh(obj.data, loop_triangles=False, destructive=False)

    actual_indices = [f_idx for f_idx, f in enumerate(bm.faces) if f.select]
    return {
        "ok": True,
        "selected_faces": len(actual_indices),
        "matched_faces": len(matched_indices),
        "hidden_faces": len(hidden_indices),
        "selected_indices": actual_indices,
        "matched_indices": matched_indices,
        "mismatch": actual_indices != matched_indices,
    }


def select_faces_by_indices(obj, face_indices):
    """Select exact face indices in Edit Mode without upward selection propagation."""
    idx_set = set(face_indices)
    return select_faces_in_edit_mode(obj, lambda f_idx, _f, _bm: f_idx in idx_set)


def select_faces_by_region(obj, region_id, sheet_id=0):
    """Select all faces assigned to `region_id` (and matching `sheet_id` when specified) in Edit Mode."""
    if obj is None or obj.type != "MESH" or obj.mode != "EDIT":
        return {"ok": False, "error": "请在编辑模式下使用按分区选择"}

    bm = bmesh.from_edit_mesh(obj.data)
    region_layer = bm.faces.layers.int.get(ATTR_FACE_REGION_ID)
    sheet_layer = bm.faces.layers.int.get(ATTR_FACE_SHEET_ID)

    def _match(_f_idx, f, _bm):
        rid_ok = region_layer is not None and int(f[region_layer]) == int(region_id)
        sid = int(f[sheet_layer]) if sheet_layer is not None else 0
        sid_ok = sheet_id <= 0 or sid == 0 or sid == int(sheet_id)
        return rid_ok and sid_ok

    return select_faces_in_edit_mode(obj, _match)


def pick_sheet_and_region_from_selection(obj):
    """Eyedropper: read (sheet_id, region_id) from active or first selected assigned face."""
    if obj is None or obj.type != "MESH":
        return {"ok": False, "error": "请先选中一个网格模型"}

    with bmesh_view(obj) as (bm, is_edit):
        region_layer = bm.faces.layers.int.get(ATTR_FACE_REGION_ID)
        sheet_layer = bm.faces.layers.int.get(ATTR_FACE_SHEET_ID)
        if region_layer is None:
            return {"ok": False, "error": "当前模型尚未分配过 Trim 分区"}

        target = None
        if is_edit:
            act = bm.faces.active
            if act is not None and act.select and int(act[region_layer]) > 0:
                target = act
            else:
                for f in bm.faces:
                    if f.select and int(f[region_layer]) > 0:
                        target = f
                        break
        else:
            for f in bm.faces:
                if int(f[region_layer]) > 0:
                    target = f
                    break

        if target is None:
            return {"ok": False, "error": "选中的面还没有分配 Trim 分区"}

        rid = int(target[region_layer])
        sid = int(target[sheet_layer]) if sheet_layer is not None else 0
        return {"ok": True, "sheet_id": sid, "region_id": rid}
