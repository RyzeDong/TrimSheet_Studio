# -*- coding: utf-8 -*-
"""
High-level Sync Coordinator for Trim Sheet Studio.

Coordinates pending structural placements, linked multi-object assembly groups,
and low-level 0-Ngon quad slicing (`core/quad_slicer.py`).
"""

from mathutils import Vector

from ..schema.mesh_attrs import (
    ATTR_FACE_SHEET_ID,
    ATTR_FACE_REGION_ID,
    ATTR_FACE_ORIENT,
    ATTR_FACE_SYNCED_U,
    ATTR_FACE_SYNCED_V,
    ensure_bmesh_layers,
)
from .layout_service import build_sheet_layout_map
from .ring_topology import get_quad_frame
from .transaction import draft, metric_matrix, commit_group, has_active_links
from .quad_slicer import (  # re-exported for backward compatibility
    recover_fit_zones,
    dissolve_autocut_edges_in_bm,
    split_ring,
    resolve_target_faces,
    check_quads,
    non_quad_guard_map,
    resize_panel,
    resize_panel_grid,
    size_single_panel,
    stage_sync,
)
from .placement import pending, evaluate
from .assembly import sync_groups


def _run(obj, layout, face_indices, preview, selected_only=False, **options):
    if obj is None or obj.type != "MESH":
        return {"ok": False, "error": "目标不是网格物体"}

    confirm = options.pop("confirm_pending", False)
    if pending(obj) and (face_indices is None or confirm):
        return evaluate(obj, commit=not preview)

    try:
        linked_payload = None
        with draft(obj) as bm:
            layers = ensure_bmesh_layers(bm)
            targets = resolve_target_faces(bm, layers[ATTR_FACE_REGION_ID], face_indices, selected_only)
            if targets and has_active_links(obj):
                sid = targets[0][layers[ATTR_FACE_SHEET_ID]]
                rid = targets[0][layers[ATTR_FACE_REGION_ID]]
                bm.faces.index_update()
                linked_payload = (sid, rid, {f.index for f in targets})
            else:
                result = stage_sync(obj, bm, layout, targets, **options)
                if not preview:
                    commit_group([(obj, bm, ())])
                    result.pop("segments")
                return result

        # Linked object path runs outside the initial draft to avoid double BMesh snapshots
        sid, rid, target_indices = linked_payload
        sheets = options.get("sheet_layouts") or build_sheet_layout_map()
        if sid not in sheets:
            raise ValueError("关联图组不存在")
        sheet_layout = layout if (sid == 0 and layout is not None) else sheets[sid]
        r = sync_groups(
            sid,
            sheet_layout,
            {rid},
            preview,
            {obj},
            local=(obj, target_indices),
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
            result.pop("segments", None)
        return result
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


def preview_trim_cuts_for_object(
    obj,
    layout,
    face_indices=None,
    remainder_mode="FIT_NEAREST",
    repeat_mode="REPEAT",
    anchor_mode="START",
    uv_layer_name="",
    keep_uv_in_01=True,
    strip_scale_mode="KEEP_ASPECT",
    sheet_layouts=None,
    resize_mode="NONE",
    **kwargs,
):
    return _run(
        obj,
        layout,
        face_indices,
        True,
        remainder_mode=remainder_mode,
        repeat_mode=repeat_mode,
        anchor_mode=anchor_mode,
        uv_layer_name=uv_layer_name,
        keep_uv_in_01=keep_uv_in_01,
        strip_scale_mode=strip_scale_mode,
        sheet_layouts=sheet_layouts,
        resize_mode=resize_mode,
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
    resize_mode="NONE",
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
        resize_mode=resize_mode,
        **kwargs,
    )


def clear_autocuts_on_object(obj, face_indices=None):
    if obj is None or obj.type != "MESH":
        return {"ok": False, "error": "目标不是网格物体"}
    try:
        with draft(obj) as bm:
            layers = ensure_bmesh_layers(bm)
            faces = None
            if face_indices is not None:
                indices = set(face_indices)
                faces = [f for i, f in enumerate(bm.faces) if i in indices]
            elif obj.mode == "EDIT":
                faces = [f for f in bm.faces if f.select] or None
            previous = non_quad_guard_map(bm, layers, allow_autocut_tris=True, target_faces=faces)
            mw = metric_matrix(obj)
            count, surviving = dissolve_autocut_edges_in_bm(bm, layers, faces, mw=mw)
            check_quads(bm, previous)
            if count:
                # Recompute physical size snapshots on merged faces so they don't keep stale sub-face lengths
                orient_layer = layers[ATTR_FACE_ORIENT]
                sync_u_layer = layers[ATTR_FACE_SYNCED_U]
                sync_v_layer = layers[ATTR_FACE_SYNCED_V]
                region_layer = layers[ATTR_FACE_REGION_ID]
                for f in surviving:
                    if f.is_valid and f[region_layer] and len(f.verts) == 4:
                        fr = get_quad_frame(f, mw, f[orient_layer])
                        if fr is not None:
                            f[sync_u_layer] = float(fr["len_u"])
                            f[sync_v_layer] = float(fr["len_v"])
                commit_group([(obj, bm, ())])
            return {"ok": True, "dissolved_edges": count}
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}
