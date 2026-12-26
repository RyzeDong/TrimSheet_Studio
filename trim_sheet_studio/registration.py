# -*- coding: utf-8 -*-
"""Centralized registration for Trim Sheet Studio (including docked map keymap)."""

import bpy

from .properties import TSS_Settings
from .core.placement import clear_pending
from .operators import rule_ops, layout_ops, assign_ops, sync_ops, health_ops, uv_canvas_ops, sheet_ops
from .ui import panel_3d, panel_uv
from .viewport.overlay_3d import register_3d_overlay, unregister_3d_overlay
from .viewport.overlay_uv import register_uv_overlay, unregister_uv_overlay
from .viewport.overlay_picker_3d import register_picker_overlay, unregister_picker_overlay

ALL_CLASSES = (
    TSS_Settings,
    *layout_ops.CLASSES,
    *assign_ops.CLASSES,
    *rule_ops.CLASSES,
    *sync_ops.CLASSES,
    *health_ops.CLASSES,
    *uv_canvas_ops.CLASSES,
    *sheet_ops.CLASSES,
    *panel_3d.CLASSES,
    *panel_uv.CLASSES,
)

_ADDON_KEYMAPS = []


def _register_keymaps():
    wm = getattr(bpy.context, "window_manager", None)
    kc = getattr(wm, "keyconfigs", None)
    addon_kc = getattr(kc, "addon", None) if kc else None
    if addon_kc is None:
        return

    km = addon_kc.keymaps.new(name="3D View Generic", space_type="VIEW_3D")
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
        except Exception:
            pass
    _ADDON_KEYMAPS.clear()


def register():
    for cls in ALL_CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Scene.tss_settings = bpy.props.PointerProperty(type=TSS_Settings)
    _register_keymaps()
    bpy.app.handlers.load_pre.append(clear_pending)
    register_3d_overlay()
    register_uv_overlay()
    register_picker_overlay()


def unregister():
    unregister_picker_overlay()
    unregister_uv_overlay()
    unregister_3d_overlay()
    _unregister_keymaps()
    if clear_pending in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.remove(clear_pending)
    clear_pending()
    if hasattr(bpy.types.Scene, "tss_settings"):
        del bpy.types.Scene.tss_settings
    for cls in reversed(ALL_CLASSES):
        bpy.utils.unregister_class(cls)
