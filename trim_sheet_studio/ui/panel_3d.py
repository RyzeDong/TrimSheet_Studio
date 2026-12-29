# -*- coding: utf-8 -*-
"""
3D Viewport N-Panel & Assembly Menu:
- Multi-Trim-Sheet quick switching bar (remains usable even if one sheet has corrupt/newer JSON!)
- Primary CTA button: '更新模型与UV'
- Health alert bar scoped strictly to active object
- Fixed bottom docked visual Trim Map placeholder
"""

import bpy

from ..core.layout_service import get_layout, list_trim_sheet_images
from ..core.placement import pending
from ..utils.uv_compat import get_scene_conflicts
from ..viewport.batch_cache import get_cached_health_report
from ..viewport.overlay_picker_3d import mark_dock_panel_visible, get_dock_map_rects


class TSS_MT_assembly(bpy.types.Menu):
    bl_label = "选择区域后操作"
    bl_idname = "TSS_MT_assembly"

    def draw(self, context):
        ui = self.layout
        for key, label in (
            ("HEIGHT", "关联上下区域"),
            ("UNHEIGHT", "解除几何关联"),
            ("RUN", "连续铺设（按 X、Y 顺序）"),
            ("RUN", "连续铺设（反向）"),
            ("UNRUN", "解除连续铺设"),
            ("LOCK", "锁定选中边"),
            ("UNLOCK", "解除锁边/结构边"),
            ("RATIO", "记住选区设计比例"),
            ("RETRY", "重新同步选区所在组"),
        ):
            op = ui.operator("tss.assembly", text=label)
            op.action = key
            op.reverse = "反向" in label
        for row in get_scene_conflicts(getattr(context, "scene", None)):
            ui.label(text=row.get("reason", "存在冲突"), icon="ERROR")
            for name in row.get("objects", ()):
                ui.operator("tss.locate_conflict", text=name).name = name


class TSS_PT_main_3d(bpy.types.Panel):
    bl_label = "Trim 贴图助手"
    bl_idname = "TSS_PT_main_3d"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Trim 贴图"
    bl_order = 0

    def draw(self, context):
        ui = self.layout
        scene = context.scene
        props = scene.tss_settings
        sheets = list_trim_sheet_images(scene)

        layout_error = ""
        density = props.texel_density
        if props.active_image:
            try:
                density = get_layout(scene=scene)["texel_density_px_per_m"]
            except ValueError as exc:
                layout_error = str(exc)

        # Inform docked bottom map renderer that this N-panel tab is currently visible (0 ID write)
        if props.show_docked_map and not layout_error:
            mark_dock_panel_visible(getattr(context, "region", None))

        # --- Row 1: Compact Header (Current TD indicator + Settings gear button) ---
        hdr = ui.row(align=True)
        hdr.label(text=f"{density:g} px/m · {len(sheets)} 组", icon="IMAGE_DATA")
        hdr.operator("tss.open_settings", text="设置", icon="PREFERENCES")

        # --- Row 2: Multi-Trim-Sheet Quick Switcher (always visible for recovery) ---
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

        if layout_error:
            box_bad = ui.box()
            row_bad = box_bad.row()
            row_bad.alert = True
            row_bad.label(text=layout_error, icon="ERROR")
            box_bad.label(text="请切换到其他图组，或新建/导入新图组", icon="INFO")
            return

        # --- Row 3: Primary Action Hub (Left options slot + Right Hero CTA Button) ---
        box_act = ui.box()
        hero_split = box_act.split(factor=0.46, align=False)
        col_opts = hero_split.column(align=True)
        col_opts.prop(props, "auto_resize_single", text="适配单块尺寸")
        col_opts.prop(props, "auto_resize_continuous", text="适配连续尺寸")
        hero = hero_split.row()
        hero.scale_y = 1.9
        hero.operator("tss.apply_trim_sync", text="更新模型与UV", icon="CHECKMARK")

        active_obj = getattr(context, "active_object", None)
        if pending(active_obj):
            box_act.operator("tss.cancel_assignment", text="取消条带预览", icon="X")
        if hasattr(box_act, "menu"):
            conflicts = bool(get_scene_conflicts(scene))
            box_act.menu(
                "TSS_MT_assembly",
                text="关联与锁边 · 有冲突" if conflicts else "关联与锁边",
                icon="ERROR" if conflicts else "LINKED",
            )

        # High-frequency visual & cleanup helpers
        row_aux = box_act.row(align=True)
        row_aux.operator("tss.clear_autocuts", text="撤回切线")
        row_aux.prop(props, "show_id_overlay", text="彩色", toggle=True)
        row_aux.prop(props, "show_density_checker", text="棋盘", toggle=True, icon="TEXTURE")
        row_aux.prop(props, "show_cut_preview", text="绿线", toggle=True)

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

        # --- Row 4: Health Alert Bar (scoped to active_object) ---
        health = get_cached_health_report(active_obj)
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

                for hint in health.get("rim_hints", [])[:2]:
                    box_err.label(text=hint, icon="INFO")
                act = box_err.row(align=True)
                act.operator("tss.select_issues", text="选中异常面", icon="RESTRICT_SELECT_OFF")
                act.operator("tss.fix_issues", text="一键修好", icon="FILE_REFRESH")

        # --- Exact Embedded Placeholder for the Visual Trim Map ---
        if props.show_docked_map:
            region = getattr(context, "region", None)
            rects = get_dock_map_rects(region, show_ruler=bool(props.show_dock_ruler), active_obj=active_obj)
            unit_px = 20.0 * rects.get("dpi_scale", 1.0)
            spacer_col = ui.column(align=True)
            spacer_col.scale_y = max(2.0, (rects["panel_h"] + 4.0) / max(10.0, unit_px))
            spacer_col.label(text="")


class TSS_PT_modeling_3d(bpy.types.Panel):
    """Ultra-clean 4-button Quick Modeling sub-panel strictly below the docked Trim Map."""

    bl_label = "快速建模"
    bl_idname = "TSS_PT_modeling_3d"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Trim 贴图"
    bl_order = 1
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, _context):
        ui = self.layout
        col = ui.column(align=True)
        row1 = col.row(align=True)
        row1.scale_y = 1.25
        row1.operator("tss.strip_turn", text="快速转折", icon="CURVE_PATH")
        row1.operator("tss.strip_to_tube", text="卷成圆管", icon="MESH_CYLINDER")

        row2 = col.row(align=True)
        row2.scale_y = 1.25
        row2.operator("tss.trim_solidify", text="增加厚度", icon="MOD_SOLIDIFY")
        row2.operator("tss.trim_bevel", text="Trim 倒角", icon="MOD_BEVEL")
        if _context.mode == "EDIT_MESH":
            row = col.row(align=True)
            row.operator("tss.select_rim", text="选中侧壁", icon="FACESEL").part = "ALL"
            row.operator("tss.select_rim", text="外圈").part = "OUTER"
            row.operator("tss.select_rim", text="内圈").part = "INNER"


CLASSES = (
    TSS_MT_assembly,
    TSS_PT_main_3d,
    TSS_PT_modeling_3d,
)
