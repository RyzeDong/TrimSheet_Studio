# -*- coding: utf-8 -*-
"""
Headless JSON API for Trim Sheet Studio.

Usage from any Blender MCP `execute_code` or Python bridge (works for both legacy add-ons
and Blender 4.2+ extensions):
    from importlib import import_module
    import bpy
    pkg = bpy.types.TSS_PT_main_3d.__module__.split(".ui.")[0]
    tss_api = import_module(pkg + ".ai_bridge.api")

    summary = tss_api.analyze_mesh_groups("Wall_Modular")
    layout  = tss_api.get_trim_layout()
    tss_api.assign_faces_region("Wall_Modular", summary["groups"][0]["face_indices"], region_id=1)
    result  = tss_api.apply_trim_sync("Wall_Modular", remainder_mode="FIT_NEAREST")
    health  = tss_api.check_trim_health("Wall_Modular")

Every public function is strictly JSON-in / JSON-out and never depends on mouse cursor or UI areas.
"""

from copy import deepcopy
from functools import wraps
from inspect import signature
import bpy
from ..core import processing as _processing
from ..schema import marks as _marks

from ..schema.layout_schema import get_region_by_id
from ..schema.rules import effective_rules
from ..core.layout_service import (
    get_layout,
    apply_preset,
    generate_blockout_image,
    auto_refresh_blockout_if_needed,
    list_trim_sheet_images,
    get_image_sheet_id,
    build_sheet_layout_map,
    create_new_trim_sheet_group as _create_new_trim_sheet_group,
    import_trim_sheet_image_group as _import_trim_sheet_image_group,
)
from ..core.mesh_analyzer import analyze_mesh_groups as _analyze_mesh_groups
from ..core.region_assign import (
    assign_region_to_faces as _assign_region_to_faces,
    transform_face_orientation as _transform_face_orientation,
)
from ..core.slice_engine import (
    preview_trim_cuts_for_object,
    apply_trim_sync_to_object,
    clear_autocuts_on_object,
)
from ..core.health_checker import check_object_trim_health
from ..core.placement import cancel as _cancel_pending
from ..core.policy import apply_rules as _apply_rules, replace_layout as _replace_layout
from ..properties import sync_edit_props_from_active
from ..viewport.batch_cache import mark_dirty
from ..utils.uv_compat import tag_redraw_all


def _processing_image(sheet_uuid):
    images = list(_processing.images_for(sheet_uuid))
    if len(images) != 1:
        raise ValueError("图组不存在或身份重复")
    return images[0]


def _get_mesh_obj(obj_name):
    obj = bpy.data.objects.get(obj_name)
    if obj is None or obj.type != "MESH":
        return None
    return obj


def _get_image(image_name=None):
    if image_name:
        return bpy.data.images.get(image_name)
    return None


def _checked_target(fn):
    sig = signature(fn)

    @wraps(fn)
    def checked(*args, **kwargs):
        try:
            bound = sig.bind(*args, **kwargs)
            if "image_name" in bound.arguments and fn.__name__ != "create_blockout_texture":
                name = bound.arguments.get("image_name")
                if name and not bpy.data.images.get(name):
                    return {"ok": False, "error": f"指定图组不存在 {name}"}
            return fn(*args, **kwargs)
        except (KeyError, TypeError, ValueError, IndexError, RuntimeError, OverflowError) as exc:
            return {"ok": False, "error": str(exc)}

    return checked


@_checked_target
def enable_processing(image_name):
    images = [i for i in bpy.data.images if i.name == image_name]
    if len(images) != 1:
        raise ValueError("需要明确指定唯一 Image")
    image = images[0]
    layout = get_layout(image=image)
    if _processing.KEY in image:
        st = _processing.state_for(image, layout)
    else:
        st = _processing.initialize(image, layout)
        if bpy.ops.ed.undo_push.poll():
            bpy.ops.ed.undo_push(message="启用加工标记")
    return dict(ok=True, sheet_uuid=st["sheet_uuid"], edit_revision=st["edit_revision"])


@_checked_target
def list_processing_targets(sheet_uuid):
    image = _processing_image(sheet_uuid)
    layout = get_layout(image=image)
    state = _processing.state_for(image, layout)
    targets = []
    for r in layout["regions"]:
        uid = r["uuid"]
        targets.append(dict(region=uid, name=r["name"], rect=r["rect_uv"],
                            effective_rect_uv=_marks.effective(r, layout["resolution"]),
                            physical_size_m=r["physical_size_m"], tile_mode=r["tile_mode"],
                            ai_meta=r["ai_meta"], neighbours=list(_marks.neighbours(layout, uid))))
    paths = state["paths"] + [c["mark"] for c in state["conflicts"]]
    return dict(ok=True, edit_revision=state["edit_revision"], shapes=list(_marks.SHAPES),
                targets=targets, resolution=layout["resolution"], atlas_size_mm=list(_marks.dimensions(layout)),
                locked=[m["id"] for m in paths if m.get("locked")],
                manual=[m["id"] for m in paths if m.get("origin") == "MANUAL"],
                unresolved=[c["mark"]["id"] for c in state["conflicts"]])


@_checked_target
def get_processing_marks(sheet_uuid, region_uuid=None):
    image = _processing_image(sheet_uuid)
    state = _processing.state_for(image, get_layout(image=image))

    def matches(p):
        return region_uuid is None or region_uuid in (p["region"], p.get("other"))

    return dict(ok=True, edit_revision=state["edit_revision"],
                conflicts=[c for c in state["conflicts"] if matches(c["mark"])],
                paths=[p for p in state["paths"] if matches(p)])


@_checked_target
def preview_processing_patch(sheet_uuid, expected_revision, operations):
    image = _processing_image(sheet_uuid)
    return _processing.patch(image, get_layout(image=image), expected_revision, operations)


@_checked_target
def apply_processing_patch(sheet_uuid, expected_revision, operations, preview_hash, operation_id):
    image = _processing_image(sheet_uuid)
    if not preview_hash or not operation_id:
        raise ValueError("提交需要预检摘要和操作 ID")
    result = _processing.patch(image, get_layout(image=image), expected_revision, operations,
                               preview=preview_hash, operation_id=operation_id)
    if not result.get("replayed") and result["changed"]:
        if bpy.ops.ed.undo_push.poll():
            bpy.ops.ed.undo_push(message="AI 批量修改加工标记")
        tag_redraw_all()
    return result


def _serialize_sheet_result(res):
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error", "操作失败")}
    img = res.get("image")
    mat = res.get("material")
    layout = res.get("layout")
    return {
        "ok": True,
        "image_name": img.name if img is not None else "",
        "material_name": mat.name if mat is not None else "",
        "region_count": len(layout.get("regions", [])) if isinstance(layout, dict) else 0,
        "layout": deepcopy(layout) if isinstance(layout, dict) else {},
    }


@_checked_target
def list_trim_sheets():
    """List all Trim Sheet groups registered in the current Blender file (for multi-sheet AI workflows)."""
    out = []
    for img in list_trim_sheet_images():
        sid = get_image_sheet_id(img, persist=False)
        try:
            lay = get_layout(image=img)
            out.append({
                "image_name": img.name,
                "sheet_id": sid,
                "resolution": lay["resolution"],
                "texel_density_px_per_m": lay["texel_density_px_per_m"],
                "region_count": len(lay["regions"]),
            })
        except ValueError as exc:
            out.append({
                "image_name": img.name,
                "sheet_id": sid,
                "error": str(exc),
            })
    return {"ok": True, "sheets": out}


@_checked_target
def get_trim_layout(image_name=None):
    """Return current normalized Trim Sheet layout JSON dict (with semantic AI tags)."""
    img = _get_image(image_name)
    layout = get_layout(image=img)
    return {"ok": True, "layout": deepcopy(layout)}


@_checked_target
def set_trim_layout(layout_dict, image_name=None):
    """Write/overwrite Trim Sheet layout from AI-generated JSON dict."""
    img = _get_image(image_name)
    return _replace_layout(img, layout_dict)


@_checked_target
def load_trim_preset(preset_key="MIXED_TEST_BLOCKS", image_name=None):
    """Load a built-in layout preset ('MIXED_TEST_BLOCKS', 'ULTIMATE_TRIM', 'SIMPLE_ARCH')."""
    img = _get_image(image_name)
    saved = apply_preset(preset_key, image=img)
    scene = getattr(bpy.context, "scene", None)
    if scene is not None:
        sync_edit_props_from_active(scene)
        auto_refresh_blockout_if_needed(scene=scene)
    mark_dirty(immediate=True)
    tag_redraw_all()
    return {"ok": True, "layout": saved}


@_checked_target
def create_blockout_texture(image_name="TSS_Blockout_Trim", assign_object_names=None):
    """Generate procedural blockout test texture from active layout and bind material to objects."""
    layout = get_layout()
    objs = []
    if assign_object_names:
        missing = []
        for name in assign_object_names:
            o = _get_mesh_obj(name)
            if o is None:
                missing.append(str(name))
            else:
                objs.append(o)
        if missing:
            return {"ok": False, "error": f"找不到网格物体: {', '.join(missing)}"}
    res = generate_blockout_image(layout, image_name=image_name, assign_to_objects=objs)
    mark_dirty(immediate=True)
    tag_redraw_all()
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error", "生成测试图失败")}
    return {
        "ok": True,
        "image_name": res["image"].name,
        "material_name": res["material"].name,
        "region_count": len(res["layout"]["regions"]),
    }


@_checked_target
def create_new_trim_sheet_group(name, preset_key="ULTIMATE_TRIM", resolution=None, texel_density=512.0):
    """Create a brand new independent procedural Trim Sheet group and return pure JSON metadata."""
    res_pair = tuple(resolution) if resolution else (2048, 2048)
    res = _create_new_trim_sheet_group(
        name=name,
        preset_key=preset_key,
        resolution=res_pair,
        texel_density=float(texel_density),
    )
    mark_dirty(immediate=True)
    tag_redraw_all()
    return _serialize_sheet_result(res)


@_checked_target
def import_trim_sheet_image_group(filepath, preset_key="ULTIMATE_TRIM"):
    """Import an external Trim Sheet image (and sidecar .trim.json if present) and return pure JSON metadata."""
    res = _import_trim_sheet_image_group(filepath=filepath, preset_key=preset_key)
    mark_dirty(immediate=True)
    tag_redraw_all()
    return _serialize_sheet_result(res)


@_checked_target
def analyze_mesh_groups(obj_name, angle_threshold_deg=35.0):
    """Cluster mesh faces into compact geometric groups (normal, height band, dimensions, indices)."""
    obj = _get_mesh_obj(obj_name)
    if obj is None:
        return {"ok": False, "error": f"找不到网格物体: {obj_name}"}
    return _analyze_mesh_groups(obj, angle_threshold_deg=float(angle_threshold_deg))


def _resolve_resize_mode(resize_mode):
    from ..schema.rules import normalize_resize_mode, resize_mode_from_settings

    if resize_mode is not None:
        return normalize_resize_mode(resize_mode)
    scene = getattr(bpy.context, "scene", None)
    props = getattr(scene, "tss_settings", None) if scene else None
    return resize_mode_from_settings(props)


@_checked_target
def assign_faces_region(
    obj_name,
    face_indices,
    region_id,
    orient=None,
    image_name=None,
    uv_layer="",
    auto_assign_material=True,
    keep_uv_in_01=True,
    strip_scale_mode="KEEP_ASPECT",
):
    """Assign a Trim Region ID (and optional orientation mask & material) to specified face indices."""
    obj = _get_mesh_obj(obj_name)
    if obj is None:
        return {"ok": False, "error": f"找不到网格物体: {obj_name}"}
    img = _get_image(image_name)
    layout = get_layout(image=img)
    res = _assign_region_to_faces(
        obj,
        region_id=int(region_id),
        layout=layout,
        face_indices=list(face_indices) if face_indices is not None else None,
        orient=orient,
        map_uv_immediately=True,
        uv_layer_name=uv_layer,
        strip_scale_mode=strip_scale_mode,
        keep_uv_in_01=keep_uv_in_01,
        image=img,
        auto_assign_material=auto_assign_material,
    )
    mark_dirty(immediate=True)
    tag_redraw_all()
    return res


@_checked_target
def rotate_or_flip_faces(
    obj_name,
    face_indices,
    delta_rot=0,
    flip_u=False,
    flip_v=False,
    image_name=None,
    uv_layer="",
    keep_uv_in_01=True,
    strip_scale_mode="KEEP_ASPECT",
):
    """Rotate (90 deg increments) or flip UV orientation memory on specified faces (multi-sheet aware)."""
    obj = _get_mesh_obj(obj_name)
    if obj is None:
        return {"ok": False, "error": f"找不到网格物体: {obj_name}"}
    layout = get_layout(image=_get_image(image_name))
    sheet_layouts = build_sheet_layout_map()
    res = _transform_face_orientation(
        obj,
        layout=layout,
        delta_rot=delta_rot,
        toggle_flip_u=flip_u,
        toggle_flip_v=flip_v,
        face_indices=list(face_indices) if face_indices is not None else None,
        uv_layer_name=uv_layer,
        strip_scale_mode=strip_scale_mode,
        keep_uv_in_01=keep_uv_in_01,
        sheet_layouts=sheet_layouts,
    )
    mark_dirty(immediate=True)
    tag_redraw_all()
    return res


@_checked_target
def preview_trim_cuts(
    obj_name,
    face_indices=None,
    remainder_mode="FIT_NEAREST",
    anchor_mode="START",
    image_name=None,
    keep_uv_in_01=True,
    strip_scale_mode="KEEP_ASPECT",
    resize_mode=None,
):
    """Dry-run cut planner returning ring summaries, resized panel dimensions, skipped resizes, and pending info (no mesh mutation)."""
    obj = _get_mesh_obj(obj_name)
    if obj is None:
        return {"ok": False, "error": f"找不到网格物体: {obj_name}"}
    layout = get_layout(image=_get_image(image_name))
    sheet_layouts = build_sheet_layout_map()
    res = preview_trim_cuts_for_object(
        obj,
        layout=layout,
        face_indices=list(face_indices) if face_indices is not None else None,
        remainder_mode=remainder_mode,
        anchor_mode=anchor_mode,
        keep_uv_in_01=keep_uv_in_01,
        strip_scale_mode=strip_scale_mode,
        sheet_layouts=sheet_layouts,
        resize_mode=_resolve_resize_mode(resize_mode),
    )
    if not res.get("ok"):
        return res
    out = {
        "ok": True,
        "planned_cut_segments": len(res.get("segments", [])),
        "resized": res.get("resized", []),
        "resize_skipped": res.get("resize_skipped", []),
        "rings": res.get("rings", []),
        "warnings": res.get("warnings", []),
    }
    if res.get("pending"):
        out["pending"] = True
        out["height_m"] = res.get("height_m")
        out["assigned_faces"] = res.get("assigned_faces")
    return out


@_checked_target
def apply_trim_sync(
    obj_name,
    face_indices=None,
    remainder_mode="FIT_NEAREST",
    repeat_mode="REPEAT",
    anchor_mode="START",
    image_name=None,
    uv_layer="",
    keep_uv_in_01=True,
    strip_scale_mode="KEEP_ASPECT",
    confirm_pending=False,
    resize_mode=None,
):
    """Execute reversible 0-Ngon quad-ring auto-slicing, optional panel resizing, and folded UV alignment."""
    obj = _get_mesh_obj(obj_name)
    if obj is None:
        return {"ok": False, "error": f"找不到网格物体: {obj_name}"}
    layout = get_layout(image=_get_image(image_name))
    sheet_layouts = build_sheet_layout_map()
    res = apply_trim_sync_to_object(
        obj,
        layout=layout,
        face_indices=list(face_indices) if face_indices is not None else None,
        remainder_mode=remainder_mode,
        repeat_mode=repeat_mode,
        anchor_mode=anchor_mode,
        uv_layer_name=uv_layer,
        strip_scale_mode=strip_scale_mode,
        keep_uv_in_01=keep_uv_in_01,
        sheet_layouts=sheet_layouts,
        confirm_pending=bool(confirm_pending),
        resize_mode=_resolve_resize_mode(resize_mode),
    )
    mark_dirty(immediate=True)
    tag_redraw_all()
    return res


@_checked_target
def clear_autocuts(obj_name, face_indices=None):
    """Safely dissolve all plugin-generated auto-cut edges (`tss_autocut == 1`)."""
    obj = _get_mesh_obj(obj_name)
    if obj is None:
        return {"ok": False, "error": f"找不到网格物体: {obj_name}"}
    res = clear_autocuts_on_object(
        obj, face_indices=list(face_indices) if face_indices is not None else None
    )
    mark_dirty(immediate=True)
    tag_redraw_all()
    return res


@_checked_target
def check_trim_health(obj_name, tolerance=0.10, image_name=None, uv_layer="", keep_uv_in_01=True):
    """Inspect mesh for out-of-bounds UVs, degenerate UVs, density errors, incomplete fits, and stretch drift."""
    obj = _get_mesh_obj(obj_name)
    if obj is None:
        return {"ok": False, "healthy": False, "error": f"找不到网格物体: {obj_name}"}
    layout = get_layout(image=_get_image(image_name))
    sheet_layouts = build_sheet_layout_map()
    return check_object_trim_health(
        obj,
        layout=layout,
        tolerance=tolerance,
        uv_layer_name=uv_layer,
        keep_uv_in_01=keep_uv_in_01,
        sheet_layouts=sheet_layouts,
    )


@_checked_target
def get_region_rules(region_id, image_name=None):
    region = get_region_by_id(get_layout(_get_image(image_name)), region_id)
    if not region:
        raise ValueError("区块不存在")
    scene = getattr(bpy.context, "scene", None)
    settings = getattr(scene, "tss_settings", None) if scene else None
    return {
        "ok": True,
        "rules": effective_rules(region, settings),
        "tile_mode": region["tile_mode"],
        "uses_defaults": not bool(region["rules"]),
        "physical_size_m": list(region["physical_size_m"]),
        "locks": list(region["locks"]),
    }


@_checked_target
def set_region_rules(region_id, changes, image_name=None, preview=False, resize_mode=None):
    """Patch unlocked fields. Manual overrides are available only in the UI."""
    return _apply_rules(
        _get_image(image_name),
        region_id,
        changes,
        preview=preview,
        resize_mode=resize_mode,
    )


@_checked_target
def cancel_assignment(obj_name):
    """Discard the pending structural assignment for one object and refresh overlays."""
    obj = _get_mesh_obj(obj_name)
    if obj is None:
        return {"ok": False, "error": f"找不到网格物体: {obj_name}"}
    if not _cancel_pending(obj):
        return {"ok": False, "error": f"物体 {obj_name} 当前没有待确认的条带预览"}
    mark_dirty(immediate=True)
    tag_redraw_all()
    return {"ok": True}
