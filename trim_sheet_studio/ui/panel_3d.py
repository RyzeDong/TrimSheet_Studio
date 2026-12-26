# -*- coding: utf-8 -*-
"""
3D Viewport N-Panel (v0.5.0 Ultra-Clean Edition):
- Multi-Trim-Sheet quick switching bar (prev / dropdown / next / + add / eyedropper / UV canvas / settings)
- Prominent primary CTA button: '更新模型与UV' (impossible to miss!)
- Zero text region list clutter (kept purely in data/API for AI/MCP agents; humans use the visual docked map)
- Infrequently changed toggles cleanly housed inside the '⚙ 设置' popup dialog
- Health alert bar only surfaces when stretched/out-of-bounds faces exist
- Fixed bottom docked visual Trim Map with hover highlight & pager arrows
"""

import bpy

from ..core.layout_service import get_layout, list_trim_sheet_images
from ..viewport.batch_cache import get_cached_health_report
from ..viewport.overlay_picker_3d import mark_dock_panel_visible, get_dock_map_rects


class TSS_PT_main_3d(bpy.types.Panel):
    bl_label = "Trim 贴图助手"
    bl_idname = "TSS_PT_main_3d"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Trim 贴图"

    def draw(self, context):
        ui = self.layout
        scene = context.scene
        props = scene.tss_settings
        sheets = list_trim_sheet_images(scene)

        # Inform docked bottom map renderer that this N-panel tab is currently visible (0 ID write)
        if props.show_docked_map:
            mark_dock_panel_visible(getattr(context, "region", None))

        # --- Row 1: Compact Header (Current TD indicator + Settings gear button) ---
        hdr = ui.row(align=True)
        density = get_layout(scene=scene)["texel_density_px_per_m"] if props.active_image else props.texel_density
        hdr.label(text=f"{density:g} px/m · {len(sheets)} 组",icon="IMAGE_DATA")
        hdr.operator("tss.open_settings", text="设置", icon="PREFERENCES")

        # --- Row 2: Multi-Trim-Sheet Quick Switcher ---
        box_sheet = ui.box()
        row_sw = box_sheet.row(align=True)
        op_prev = row_sw.operator("tss.cycle_sheet", text="", icon="TRIA_LEFT")
        op_prev.step = -1
        row_sw.prop(props, "active_sheet_enum", text="")
        op_next = row_sw.operator("tss.cycle_sheet", text="", icon="TRIA_RIGHT")
        op_next.step = 1

        row_tools = box_sheet.row(align=True)
        row_tools.operator("tss.add_sheet_menu", text="新增/导入图组", icon="ADD")
        row_tools.operator("tss.pick_sheet_from_face", text="吸管", icon="EYEDROPPER")
        row_tools.operator("tss.open_uv_canvas", text="编辑分区", icon="UV")

        # --- Row 3: Primary Action Hub (Hero CTA Button: '更新模型与UV') ---
        box_act = ui.box()
        hero = box_act.row()
        hero.scale_y = 1.9
        hero.operator("tss.apply_trim_sync", text="更新模型与UV", icon="CHECKMARK")

        from ..core.placement import pending
        if pending(context.active_object):
            box_act.operator("tss.cancel_assignment",text="取消条带预览",icon="X")
        if hasattr(box_act, "menu"):
            conflicts = scene.get("tss_conflicts","[]") != "[]"
            box_act.menu("TSS_MT_assembly",text="关联与锁边 · 有冲突" if conflicts else "关联与锁边",
                         icon="ERROR" if conflicts else "LINKED")

        # High-frequency visual & cleanup helpers (1 compact row)
        row_aux = box_act.row(align=True)
        row_aux.operator("tss.clear_autocuts", text="撤回切线", icon="LOOP_BACK")
        row_aux.prop(props, "show_id_overlay", text="彩色视图", toggle=True, icon="HIDE_OFF")
        row_aux.prop(props, "show_cut_preview", text="绿线预览", toggle=True, icon="OUTLINER_OB_LIGHTPROBE")

        # Compact UV Orientation & Clear Tag row
        row_ori = box_act.row(align=True)
        op_rl = row_ori.operator("tss.transform_orient", text="左转", icon="LOOP_BACK")
        op_rl.delta_rot = 1
        op_rr = row_ori.operator("tss.transform_orient", text="右转", icon="LOOP_FORWARDS")
        op_rr.delta_rot = -1
        op_fu = row_ori.operator("tss.transform_orient", text="横翻")
        op_fu.flip_u = True
        op_fv = row_ori.operator("tss.transform_orient", text="竖翻")
        op_fv.flip_v = True
        row_ori.operator("tss.clear_region_tag", text="", icon="X")

        # --- Row 4: Health Alert Bar (ONLY takes space when issues actually exist!) ---
        health = get_cached_health_report()
        if health and not health.get("ok"):
            ui.label(text=health.get("error", "无法检查 UV"), icon="ERROR")
        if health and health.get("ok"):
            issues = health.get("issue_face_indices", [])
            if issues:
                box_err = ui.box()
                alert = box_err.row()
                alert.alert = True
                n_aspect = len(health.get("aspect_stretch", []))
                n_drift = len(health.get("stretch_drift", []))
                n_oob = len(health.get("out_of_bounds", []))
                n_deg = len(health.get("degenerate_uv", []))
                parts = []
                if health.get("density_errors"):
                    parts.append(f"密度 {len(health['density_errors'])}")
                if health.get("incomplete_fit"):
                    parts.append(f"图案不全 {len(health['incomplete_fit'])}")
                if n_aspect:
                    parts.append(f"拉伸 {n_aspect}")
                if n_drift:
                    parts.append(f"拖歪 {n_drift}")
                if n_oob:
                    parts.append(f"越界 {n_oob}")
                if n_deg:
                    parts.append(f"压扁 {n_deg}")
                alert.label(text=f"发现 {len(issues)} 个异常面（{'/'.join(parts)}）", icon="ERROR")

                act = box_err.row(align=True)
                act.operator("tss.select_issues", text="选中异常面", icon="RESTRICT_SELECT_OFF")
                act.operator("tss.fix_issues", text="一键修好", icon="FILE_REFRESH")

        # --- Exact Embedded Placeholder for the Visual Trim Map (zero wasted gap, zero hover tooltip!) ---
        if props.show_docked_map:
            region = getattr(context, "region", None)
            rects = get_dock_map_rects(region, show_ruler=bool(props.show_dock_ruler))
            unit_px = 20.0 * rects.get("dpi_scale", 1.0)
            spacer_col = ui.column(align=True)
            spacer_col.scale_y = max(2.0, (rects["panel_h"] + 4.0) / max(10.0, unit_px))
            spacer_col.label(text="")


CLASSES = (
    TSS_PT_main_3d,
)
