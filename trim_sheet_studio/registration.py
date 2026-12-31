# -*- coding: utf-8 -*-
"""Centralized registration, lifecycle hooks, and keymaps for Trim Sheet Studio."""

import bpy

from .properties import TSS_Settings, sync_edit_props_from_active
from .core.layout_service import clear_layout_cache
from .core.placement import clear_pending
from .core.policy import register_post_publish_hook, unregister_post_publish_hook
from .operators import (
    rule_ops,
    layout_ops,
    assign_ops,
    sync_ops,
    health_ops,
    uv_canvas_ops,
    sheet_ops,
    modeling_ops,
    quick_edit,
    processing_ops,
    sd_sync,
)
from .ui import panel_3d, panel_uv
from .utils.uv_compat import tag_redraw_all
from .viewport.batch_cache import mark_dirty, reset_cache
from .viewport.bevel_overlay import reset_bevel_overlay
from .viewport.uv_interact_state import reset_uv_edit_state
from .viewport.overlay_3d import register_3d_overlay, unregister_3d_overlay
from .viewport.overlay_uv import register_uv_overlay, unregister_uv_overlay, clear_uv_batch_cache
from .viewport.overlay_picker_3d import register_picker_overlay, unregister_picker_overlay, reset_dock_state

ALL_CLASSES = (
    TSS_Settings,
    *layout_ops.CLASSES,
    *assign_ops.CLASSES,
    *rule_ops.CLASSES,
    *sync_ops.CLASSES,
    *health_ops.CLASSES,
    *uv_canvas_ops.CLASSES,
    *sheet_ops.CLASSES,
    *modeling_ops.CLASSES,
    *quick_edit.CLASSES,
    *processing_ops.CLASSES,
    *sd_sync.CLASSES,
    *panel_3d.CLASSES,
    *panel_uv.CLASSES,
)

_ADDON_KEYMAPS = []
_IS_REGISTERED = False

_WM_BEVEL_PROPS = (
    "tss_bevel_offset",
    "tss_bevel_offset_pct",
    "tss_bevel_segments",
    "tss_bevel_profile",
    "tss_bevel_offset_type",
    "tss_bevel_clamp_overlap",
)


def _on_policy_published(scene, img, _changed, _result):
    """Decoupled UI/viewport sync callback registered into headless core.policy."""
    if scene is not None and hasattr(scene, "tss_settings"):
        if scene.tss_settings.active_image == img:
            sync_edit_props_from_active(scene)
    mark_dirty(immediate=True)
    tag_redraw_all()


@bpy.app.handlers.persistent
def _on_load_pre(_dummy=None):
    """Reset all transient runtime caches and modal states across .blend file loads."""
    quick_edit.reset()
    processing_ops.reset()
    sd_sync.reset()
    reset_bevel_overlay()
    clear_pending()
    clear_layout_cache()
    reset_cache()
    clear_uv_batch_cache()
    reset_dock_state()
    reset_uv_edit_state()


def _register_keymaps():
    wm = getattr(bpy.context, "window_manager", None)
    kc = getattr(wm, "keyconfigs", None)
    addon_kc = getattr(kc, "addon", None) if kc else None
    if addon_kc is None:
        return

    mesh = addon_kc.keymaps.new(name="Mesh", space_type="EMPTY")
    for key in ("E", "ESC"):
        _ADDON_KEYMAPS.append((mesh, mesh.keymap_items.new("tss.quick_key", key, "PRESS", head=True)))
    _ADDON_KEYMAPS.append(
        (mesh, mesh.keymap_items.new("tss.start_bevel", "B", "PRESS", ctrl=True, head=True))
    )

    km = addon_kc.keymaps.new(name="3D View Generic", space_type="VIEW_3D")
    kmi_guide_click = km.keymap_items.new("tss.bevel_guide_click", "LEFTMOUSE", "PRESS", head=True)
    kmi_guide_click.properties.extend = False
    _ADDON_KEYMAPS.append((km, kmi_guide_click))

    kmi_guide_shift = km.keymap_items.new("tss.bevel_guide_click", "LEFTMOUSE", "PRESS", shift=True, head=True)
    kmi_guide_shift.properties.extend = True
    _ADDON_KEYMAPS.append((km, kmi_guide_shift))

    kmi_guide_hover = km.keymap_items.new("tss.bevel_guide_hover", "MOUSEMOVE", "ANY", head=True)
    _ADDON_KEYMAPS.append((km, kmi_guide_hover))

    kmi_click = km.keymap_items.new("tss.dock_map_click", "LEFTMOUSE", "PRESS")
    kmi_click.properties.select_mode = False
    _ADDON_KEYMAPS.append((km, kmi_click))

    kmi_ctrl = km.keymap_items.new("tss.dock_map_click", "LEFTMOUSE", "PRESS", ctrl=True)
    kmi_ctrl.properties.select_mode = True
    _ADDON_KEYMAPS.append((km, kmi_ctrl))

    _ADDON_KEYMAPS.append((km, km.keymap_items.new("tss.region_rules", "RIGHTMOUSE", "RELEASE", head=True)))
    kmi_hover = km.keymap_items.new("tss.dock_map_hover", "MOUSEMOVE", "ANY")
    _ADDON_KEYMAPS.append((km, kmi_hover))


def _unregister_keymaps():
    for km, kmi in _ADDON_KEYMAPS:
        try:
            km.keymap_items.remove(kmi)
        except (RuntimeError, ValueError, ReferenceError):
            pass
    _ADDON_KEYMAPS.clear()


def register():
    global _IS_REGISTERED
    if _IS_REGISTERED:
        unregister()

    for cls in ALL_CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Scene.tss_settings = bpy.props.PointerProperty(type=TSS_Settings)
    processing_ops.register()
    bpy.types.WindowManager.tss_end_length = bpy.props.FloatProperty(
        name="外沿总长", subtype="DISTANCE", default=1.0, min=.0001, precision=3, options={"SKIP_SAVE"})
    bpy.types.WindowManager.tss_bevel_offset = bpy.props.FloatProperty(
        name="宽度",
        description="倒角预切宽度/偏移距离",
        subtype="DISTANCE",
        default=0.05,
        min=0.0001,
        soft_min=0.002,
        soft_max=1.0,
        precision=4,
        step=0.5,
        options={"SKIP_SAVE"},
        update=quick_edit.on_bevel_param_changed,
    )
    bpy.types.WindowManager.tss_bevel_offset_pct = bpy.props.FloatProperty(
        name="百分比",
        description="按相邻边长度百分比切角",
        subtype="PERCENTAGE",
        default=15.0,
        min=0.1,
        max=100.0,
        soft_max=50.0,
        precision=2,
        options={"SKIP_SAVE"},
        update=quick_edit.on_bevel_param_changed,
    )
    bpy.types.WindowManager.tss_bevel_segments = bpy.props.IntProperty(
        name="段数",
        description="倒角弧面细分段数",
        default=3,
        min=1,
        max=32,
        soft_max=12,
        options={"SKIP_SAVE"},
        update=quick_edit.on_bevel_param_changed,
    )
    bpy.types.WindowManager.tss_bevel_profile = bpy.props.FloatProperty(
        name="轮廓形状",
        description="倒角弧线曲率（0.5 为标准圆弧，0.25 偏凹，0.75 偏方）",
        subtype="FACTOR",
        default=0.5,
        min=0.0,
        max=1.0,
        precision=3,
        options={"SKIP_SAVE"},
        update=quick_edit.on_bevel_param_changed,
    )
    bpy.types.WindowManager.tss_bevel_offset_type = bpy.props.EnumProperty(
        name="类型",
        description="倒角宽度的度量方式",
        items=[
            ("OFFSET", "偏移", "沿相邻面的偏移距离"),
            ("WIDTH", "宽度", "倒角面总宽度"),
            ("DEPTH", "深度", "原棱边垂直到倒角面的深度"),
            ("PERCENT", "百分比", "按邻边长度百分比"),
        ],
        default="OFFSET",
        options={"SKIP_SAVE"},
        update=quick_edit.on_bevel_param_changed,
    )
    bpy.types.WindowManager.tss_bevel_clamp_overlap = bpy.props.BoolProperty(
        name="钳制重叠",
        description="自动限制最大倒角宽度以防止相邻几何相交重叠",
        default=True,
        options={"SKIP_SAVE"},
        update=quick_edit.on_bevel_param_changed,
    )
    bpy.types.VIEW3D_HT_header.prepend(panel_3d.draw_quick_mode)
    _register_keymaps()
    register_post_publish_hook(_on_policy_published)

    if _on_load_pre not in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.append(_on_load_pre)
    if clear_pending not in bpy.app.handlers.undo_post:
        bpy.app.handlers.undo_post.append(clear_pending)
    if clear_pending not in bpy.app.handlers.redo_post:
        bpy.app.handlers.redo_post.append(clear_pending)

    register_3d_overlay()
    register_uv_overlay()
    register_picker_overlay()
    _IS_REGISTERED = True


def unregister():
    global _IS_REGISTERED
    bpy.types.VIEW3D_HT_header.remove(panel_3d.draw_quick_mode)
    quick_edit.reset(restore=True)
    processing_ops.unregister()
    if hasattr(bpy.types.WindowManager, "tss_end_length"):
        del bpy.types.WindowManager.tss_end_length
    for prop_name in _WM_BEVEL_PROPS:
        if hasattr(bpy.types.WindowManager, prop_name):
            delattr(bpy.types.WindowManager, prop_name)
    unregister_picker_overlay()
    unregister_uv_overlay()
    unregister_3d_overlay()
    _unregister_keymaps()
    unregister_post_publish_hook(_on_policy_published)

    if _on_load_pre in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.remove(_on_load_pre)
    if clear_pending in bpy.app.handlers.undo_post:
        bpy.app.handlers.undo_post.remove(clear_pending)
    if clear_pending in bpy.app.handlers.redo_post:
        bpy.app.handlers.redo_post.remove(clear_pending)

    _on_load_pre()
    if hasattr(bpy.types.Scene, "tss_settings"):
        del bpy.types.Scene.tss_settings
    for cls in reversed(ALL_CLASSES):
        try:
            bpy.utils.unregister_class(cls)
        except (RuntimeError, ValueError):
            pass
    _IS_REGISTERED = False
