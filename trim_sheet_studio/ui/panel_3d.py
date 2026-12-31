# -*- coding: utf-8 -*-
"""
3D Viewport N-Panel & Assembly Menu:
- Multi-Trim-Sheet quick switching bar (remains usable even if one sheet has corrupt/newer JSON!)
- Primary CTA button: '更新模型与UV'
- Health alert bar scoped strictly to active object
- Fixed bottom docked visual Trim Map placeholder
"""

import bpy
import unicodedata

from ..core.layout_service import get_layout, list_trim_sheet_images
from ..core.placement import pending
from ..operators.quick_edit import TOOLS, active_tool, bevel_preview_active, feedback, settings_operator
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

        # Compact Spatial Phase Continuation (gap-bridging) & U/V Phase Nudge row
        row_phase = box_act.row(align=True)
        row_phase.operator("tss.align_spatial_phase", text="续接UV", icon="SNAP_GRID")
        op_pl = row_phase.operator("tss.nudge_phase", text="", icon="TRIA_LEFT")
        op_pl.shift_u = -0.25
        op_pl.shift_v = 0.0
        op_pr = row_phase.operator("tss.nudge_phase", text="", icon="TRIA_RIGHT")
        op_pr.shift_u = 0.25
        op_pr.shift_v = 0.0
        op_pd = row_phase.operator("tss.nudge_phase", text="", icon="TRIA_DOWN")
        op_pd.shift_u = 0.0
        op_pd.shift_v = -0.25
        op_pu = row_phase.operator("tss.nudge_phase", text="", icon="TRIA_UP")
        op_pu.shift_u = 0.0
        op_pu.shift_v = 0.25
        row_phase.operator("tss.reset_phase", text="", icon="LOOP_BACK")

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


def draw_quick_mode(self, context):
    tool = active_tool(context)
    if tool:
        label = next(t[1] for t in TOOLS if t[0] == tool)
        self.layout.operator("tss.quick_mode", text=label, icon="X").tool = "EXIT"


class TSS_PT_modeling_3d(bpy.types.Panel):
    """Clean 4-button Quick Modeling sub-panel + Path Strip strictly below the docked Trim Map."""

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
        tool = active_tool(_context)
        grid = col.grid_flow(row_major=True, columns=2, even_columns=True, align=True)
        grid.scale_y = 1.25
        for key, label, hint, icon in TOOLS:
            if key == "trim_circle":
                continue
            grid.operator("tss.quick_mode", text=label, icon=icon, depress=key == tool).tool = key
        grid.operator("tss.path_strip", text="曲线", icon="OUTLINER_OB_CURVE")
        grid.operator(
            "tss.quick_mode", text="圆形", icon="MESH_CIRCLE", depress=(tool == "trim_circle")
        ).tool = "trim_circle"


def _message_lines(message, width):
    line, used = "", 0
    for ch in message:
        size = 2 if unicodedata.east_asian_width(ch) in "WFA" else 1
        if used + size > width or ch == "\n":
            yield line
            line, used = "", 0
        if ch != "\n":
            line += ch
            used += size
    if line:
        yield line


class TSS_PT_quick_action(bpy.types.Panel):
    bl_label = "操作"
    bl_idname = "TSS_PT_quick_action"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Trim 贴图"
    bl_order = 2

    @classmethod
    def poll(cls, context):
        return bool(active_tool(context))

    def draw_header(self, context):
        self.layout.label(text=next(t[1] for t in TOOLS if t[0] == active_tool(context)))

    def draw(self, context):
        tool = active_tool(context)
        label = {"strip_turn": "转折", "strip_to_tube": "圆管",
                 "trim_solidify": "厚度", "trim_bevel": "倒角", "trim_circle": "圆形"}[tool]
        col = self.layout.column(align=True)
        col.scale_y = 1.0
        if tool == "trim_bevel":
            if bevel_preview_active(context):
                exec_row = col.row(align=True)
                exec_row.scale_y = 1.25
                exec_row.operator("tss.confirm_bevel", text="执行", icon="CHECKMARK")
                wm = context.window_manager
                pbox = self.layout.box()
                pcol = pbox.column(align=True)
                pcol.label(text="倒角预切参数", icon="MOD_BEVEL")
                pcol.prop(wm, "tss_bevel_offset_type", text="类型")
                if wm.tss_bevel_offset_type == "PERCENT":
                    pcol.prop(wm, "tss_bevel_offset_pct", text="百分比")
                else:
                    pcol.prop(wm, "tss_bevel_offset", text="宽度")
                pcol.prop(wm, "tss_bevel_segments", text="段数")
                pcol.prop(wm, "tss_bevel_profile", text="轮廓形状")
                pcol.prop(wm, "tss_bevel_clamp_overlap", text="钳制重叠")
                tail = self.layout.column(align=True)
                tail.operator("tss.cancel_bevel_preview", text="取消预览", icon="LOOP_BACK")
                tail.operator("tss.quick_mode", text="退出操作", icon="X").tool = "EXIT"
            else:
                col.operator("tss.start_bevel", text="开始<倒角>", icon="PLAY")
                row = col.row(align=True)
                row.operator("tss.select_bevel", text="选中倒角面").scope = "BEVEL"
                row.operator("tss.select_bevel", text="同区块面").scope = "SAME_REGION"
                col.operator("tss.cancel_bevel", text="取消倒角", icon="LOOP_BACK")
                col.operator("tss.quick_mode", text="退出操作", icon="X").tool = "EXIT"
        elif tool == "trim_circle":
            row_exec = col.row(align=True)
            row_exec.operator("tss.circular_ring", text="执行<圆环>", icon="MESH_TORUS")
            row_exec.operator("tss.circular_disc", text="执行<圆形>", icon="MESH_CIRCLE")
            row_match = col.row(align=True)
            row_match.operator("tss.match_ring_disc", text="圆片→圆环", icon="SNAP_ON").direction = "DISC_TO_RING"
            row_match.operator("tss.match_ring_disc", text="圆环→圆片", icon="SNAP_ON").direction = "RING_TO_DISC"
            settings = settings_operator(context)
            button = col.operator(settings, text="参数设置", icon="PREFERENCES")
            if settings in {"tss.circular_ring", "tss.circular_disc", "tss.match_ring_disc"}:
                button.show_settings = True
            col.operator("tss.quick_mode", text="退出操作", icon="X").tool = "EXIT"
        else:
            col.operator("tss." + tool, text=f"执行<{label}>", icon="PLAY")
            settings = settings_operator(context)
            button = col.operator(settings, text="参数设置", icon="PREFERENCES")
            if settings == "tss." + tool:
                button.show_settings = True
            if tool == "trim_solidify":
                row = col.row(align=True)
                row.operator("tss.select_rim", text="选中侧壁").part = "ALL"
                row.operator("tss.select_rim", text="外圈").part = "OUTER"
                row.operator("tss.select_rim", text="内圈").part = "INNER"
            col.operator("tss.quick_mode", text="退出操作", icon="X").tool = "EXIT"
        message, error = feedback(context)
        box = self.layout.box().column(align=True)
        box.alert = error
        box.scale_y = .92
        width = max(12, int(context.region.width / context.preferences.system.ui_scale / 7) - 10)
        for i, line in enumerate(_message_lines(message or "等待执行", width)):
            icon = ("ERROR" if error else "CHECKMARK" if message else "INFO") if not i else "BLANK1"
            box.label(text=line, icon=icon)


CLASSES = (
    TSS_MT_assembly,
    TSS_PT_main_3d,
    TSS_PT_modeling_3d,
    TSS_PT_quick_action,
)
