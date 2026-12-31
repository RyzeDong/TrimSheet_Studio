# -*- coding: utf-8 -*-
"""Trim Sheet Studio: visual region partitioning, 0-Ngon quad-ring auto-slicing, UV folding & AI/MCP API."""

bl_info = {
    "name": "Trim Sheet Studio (Trim 贴图助手)",
    "author": "Trim Sheet Studio",
    "version": (0, 8, 6),
    "blender": (4, 0, 0),
    "location": "3D 视图侧边栏 (N) > Trim 贴图 | UV 编辑器侧边栏 (N) > Trim 贴图",
    "description": "可视化划分贴图区块、3D 彩色分区视图、拖拽绿色虚线预览、0 多边面环带统一切线折叠 UV、拉伸健康提醒与 AI/MCP 自动化接口",
    "category": "UV",
}

_SUBMODULE_ORDER = (
    "schema.rules",
    "schema.layout_schema",
    "schema.marks",
    "core.processing",
    "schema.mesh_attrs",
    "schema.presets",
    "utils.uv_compat",
    "core.edit_mesh",
    "core.transaction",
    "core.calibration",
    "core.gap_solver",
    "core.blockout_generator",
    "core.layout_service",
    "core.period_math",
    "core.ring_topology",
    "core.solid_rim",
    "core.uv_mapper",
    "core.circle_math",
    "core.trim_modeling_math",
    "core.modeling_preflight",
    "core.circle_uv",
    "core.quad_slicer",
    "core.spatial_phase",
    "core.placement",
    "core.assembly",
    "core.slice_engine",
    "core.policy",
    "core.region_assign",
    "core.health_checker",
    "core.mesh_analyzer",
    "core.trim_modeling",
    "core.circle_modeling",
    "core.turn_edit",
    "core.bevel_edit",
    "viewport.uv_interact_state",
    "viewport.density_checker",
    "viewport.batch_cache",
    "viewport.dock_layout",
    "viewport.bevel_overlay",
    "viewport.overlay_3d",
    "viewport.overlay_uv",
    "viewport.overlay_picker_3d",
    "properties",
    "operators.layout_ops",
    "operators.assign_ops",
    "operators.rule_ops",
    "operators.sync_ops",
    "operators.health_ops",
    "operators.uv_canvas_ops",
    "operators.sheet_ops",
    "operators.quick_edit",
    "operators.modeling_ops",
    "viewport.processing_overlay",
    "ui.processing_panel",
    "operators.processing_ops",
    "operators.sd_sync",
    "ui.panel_3d",
    "ui.panel_uv",
    "ai_bridge.api",
    "registration",
)


def _reload_loaded_submodules():
    """Reload cached submodules in dependency order when hot-reinstalling a zip without restarting Blender."""
    import importlib
    import sys

    pkg = __name__
    reg_mod = sys.modules.get(f"{pkg}.registration")
    if reg_mod is None:
        return
    # Unregister active handlers/keymaps BEFORE reloading resets module-level handle globals!
    if getattr(reg_mod, "_IS_REGISTERED", False):
        reg_mod.unregister()
    for sub in _SUBMODULE_ORDER:
        full = f"{pkg}.{sub}"
        mod = sys.modules.get(full)
        if mod is not None:
            importlib.reload(mod)


def register():
    _reload_loaded_submodules()
    from . import registration as _reg
    _reg.register()


def unregister():
    from . import registration as _reg
    _reg.unregister()
