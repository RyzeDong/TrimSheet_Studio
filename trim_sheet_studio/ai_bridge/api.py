# -*- coding: utf-8 -*-
"""
Headless JSON API for Trim Sheet Studio.

Usage from any Blender MCP `execute_code` or Python bridge:
    import trim_sheet_studio.ai_bridge.api as tss_api
    summary = tss_api.analyze_mesh_groups("Wall_Modular")
    layout  = tss_api.get_trim_layout()
    tss_api.assign_faces_region("Wall_Modular", summary["groups"][0]["face_indices"], region_id=1)
    result  = tss_api.apply_trim_sync("Wall_Modular", remainder_mode="FIT_NEAREST")
    health  = tss_api.check_trim_health("Wall_Modular")

Every function is pure JSON-in / JSON-out and never depends on mouse cursor or UI areas.
"""

import bpy
from functools import wraps
from copy import deepcopy
from inspect import signature

from ..core.layout_service import (
    get_layout,
    apply_preset,
    generate_blockout_image,
    list_trim_sheet_images,
    get_image_sheet_id,
    build_sheet_layout_map,
    create_new_trim_sheet_group as create_new_trim_sheet_group,
    import_trim_sheet_image_group as import_trim_sheet_image_group,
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
from ..viewport.batch_cache import mark_dirty
from ..utils.uv_compat import tag_redraw_all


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
            name = sig.bind(*args, **kwargs).arguments.get("image_name")
            if name is not None and not bpy.data.images.get(name):
                return {"ok": False, "error": f"指定图组不存在 {name}"}
            return fn(*args, **kwargs)
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            return {"ok": False, "error": str(exc)}
    return checked


def list_trim_sheets():
    """List all Trim Sheet groups registered in the current Blender file (for multi-sheet AI workflows)."""
    out = []
    for img in list_trim_sheet_images():
        lay = get_layout(image=img)
        out.append({
            "image_name": img.name,
            "sheet_id": get_image_sheet_id(img, persist=False),
            "resolution": lay["resolution"],
            "texel_density_px_per_m": lay["texel_density_px_per_m"],
            "region_count": len(lay["regions"]),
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
    from ..core.policy import replace_layout
    return replace_layout(img,layout_dict)


@_checked_target
def load_trim_preset(preset_key="MIXED_TEST_BLOCKS", image_name=None):
    """Load a built-in layout preset ('MIXED_TEST_BLOCKS', 'ULTIMATE_TRIM', 'SIMPLE_ARCH')."""
    img = _get_image(image_name)
    saved = apply_preset(preset_key, image=img)
    mark_dirty()
    tag_redraw_all()
    return {"ok": True, "layout": saved}


def create_blockout_texture(image_name="TSS_Blockout_Trim", assign_object_names=None):
    """Generate procedural blockout test texture from active layout and bind material to objects."""
    layout = get_layout()
    objs = []
    if assign_object_names:
        for name in assign_object_names:
            o = _get_mesh_obj(name)
            if o:
                objs.append(o)
    res = generate_blockout_image(layout, image_name=image_name, assign_to_objects=objs)
    mark_dirty()
    tag_redraw_all()
    if not res.get("ok"):
        return res
    return {
        "ok": True,
        "image_name": res["image"].name,
        "material_name": res["material"].name,
        "region_count": len(res["layout"]["regions"]),
    }


def analyze_mesh_groups(obj_name, angle_threshold_deg=35.0):
    """Cluster mesh faces into compact geometric groups (normal, height band, dimensions, indices)."""
    obj = _get_mesh_obj(obj_name)
    if obj is None:
        return {"ok": False, "error": f"找不到网格物体: {obj_name}"}
    return _analyze_mesh_groups(obj, angle_threshold_deg=angle_threshold_deg)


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
        keep_uv_in_01=keep_uv_in_01,
        image=img,
        auto_assign_material=auto_assign_material,
    )
    mark_dirty()
    tag_redraw_all()
    return res


@_checked_target
def rotate_or_flip_faces(obj_name, face_indices, delta_rot=0, flip_u=False, flip_v=False, image_name=None, uv_layer=""):
    """Rotate (90 deg increments) or flip UV orientation memory on specified faces."""
    obj = _get_mesh_obj(obj_name)
    if obj is None:
        return {"ok": False, "error": f"找不到网格物体: {obj_name}"}
    layout = get_layout(image=_get_image(image_name))
    res = _transform_face_orientation(
        obj,
        layout=layout,
        delta_rot=delta_rot,
        toggle_flip_u=flip_u,
        toggle_flip_v=flip_v,
        face_indices=list(face_indices) if face_indices is not None else None,
        uv_layer_name=uv_layer,
    )
    mark_dirty()
    tag_redraw_all()
    return res


@_checked_target
def preview_trim_cuts(obj_name, face_indices=None, remainder_mode="FIT_NEAREST", anchor_mode="START", image_name=None):
    """Dry-run cut planner returning ring summaries & warnings (no mesh mutation)."""
    obj = _get_mesh_obj(obj_name)
    if obj is None:
        return {"ok": False, "error": f"找不到网格物体: {obj_name}"}
    layout = get_layout(image=_get_image(image_name))
    res = preview_trim_cuts_for_object(
        obj,
        layout=layout,
        face_indices=list(face_indices) if face_indices is not None else None,
        remainder_mode=remainder_mode,
        anchor_mode=anchor_mode,
    )
    if not res.get("ok"):
        return res
    # Strip raw Vector objects so output is 100% pure JSON
    return {
        "ok": True,
        "planned_cut_segments": len(res.get("segments", [])),
        "resized":res.get("resized",[]),
        "rings": res.get("rings", []),
        "warnings": res.get("warnings", []),
    }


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
):
    """Execute reversible 0-Ngon quad-ring auto-slicing and folded UV alignment."""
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
    )
    mark_dirty()
    tag_redraw_all()
    return res


def clear_autocuts(obj_name, face_indices=None):
    """Safely dissolve all plugin-generated auto-cut edges (`tss_autocut == 1`)."""
    obj = _get_mesh_obj(obj_name)
    if obj is None:
        return {"ok": False, "error": f"找不到网格物体: {obj_name}"}
    res = clear_autocuts_on_object(obj, face_indices=face_indices)
    mark_dirty()
    tag_redraw_all()
    return res


@_checked_target
def check_trim_health(obj_name, tolerance=0.05, image_name=None, uv_layer=""):
    """Inspect mesh for out-of-bounds UVs, degenerate UVs, and post-sync stretch drift."""
    obj = _get_mesh_obj(obj_name)
    if obj is None:
        return {"ok": False, "error": f"找不到网格物体: {obj_name}"}
    layout = get_layout(image=_get_image(image_name))
    sheet_layouts = build_sheet_layout_map()
    return check_object_trim_health(obj, layout=layout, tolerance=tolerance, uv_layer_name=uv_layer, sheet_layouts=sheet_layouts)


@_checked_target
def get_region_rules(region_id, image_name=None):
    from ..schema.layout_schema import get_region_by_id
    region = get_region_by_id(get_layout(_get_image(image_name)),region_id)
    if not region:
        raise ValueError("区块不存在")
    from ..schema.rules import effective_rules
    return {"ok":True, "rules":effective_rules(region,bpy.context.scene.tss_settings),
            "tile_mode":region["tile_mode"], "uses_defaults":not bool(region["rules"]),
            "physical_size_m":list(region["physical_size_m"]), "locks":list(region["locks"])}


@_checked_target
def set_region_rules(region_id, changes, image_name=None, preview=False):
    """Patch unlocked fields. Manual overrides are available only in the UI."""
    from ..core.policy import apply_rules
    return apply_rules(_get_image(image_name),region_id,changes,preview=preview)


def cancel_assignment(obj_name):
    from ..core.placement import cancel
    obj = _get_mesh_obj(obj_name)
    return {"ok":bool(obj and cancel(obj))}
