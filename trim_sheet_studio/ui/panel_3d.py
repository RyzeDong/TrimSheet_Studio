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
from ..core.trim_modeling_math import resolve_region_strip_width
from ..schema.layout_schema import get_region_by_id, compute_effective_pixel_size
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
    """Independent default-closed Quick Modeling sub-panel strictly below the docked Trim Map."""

    bl_label = "快速建模 · 门窗框 / 倒角 / 旋转"
    bl_idname = "TSS_PT_modeling_3d"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Trim 贴图"
    bl_order = 1
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        ui = self.layout
        scene = context.scene
        props = scene.tss_settings

        try:
            layout_data = get_layout(scene=scene)
        except ValueError as exc:
            row_err = ui.row()
            row_err.alert = True
            row_err.label(text=str(exc), icon="ERROR")
            return

        active_rid = int(props.active_region_id)
        active_reg = get_region_by_id(layout_data, active_rid)
        if active_reg is None and layout_data.get("regions"):
            active_reg = layout_data["regions"][0]
            active_rid = int(active_reg["id"])

        # Live active region metric & effective pixel dimensions (never fooled by 2K vs 4K preset names)
        if active_reg is not None:
            pw, ph = active_reg.get("physical_size_m", [0.0, 0.0])
            raw_w, raw_h, eff_w, eff_h = compute_effective_pixel_size(active_reg, layout_data["resolution"])
            strip_w = resolve_region_strip_width(active_reg, fallback=props.frame_bar_width)
            box_info = ui.box()
            col_i = box_info.column(align=True)
            col_i.scale_y = 0.85
            col_i.label(text=f"主带 #{active_rid}：{pw:g}×{ph:g}m（带宽 {strip_w*100:g}cm）", icon="GRID")
            col_i.label(text=f"像素 {raw_w:g}×{raw_h:g} | 有效可采样 {eff_w:g}×{eff_h:g} px")

        # 1) Door / Window Frame Generator
        box_f = ui.box()
        col_f = box_f.column(align=True)
        row_ft = col_f.row(align=True)
        row_ft.prop(props, "frame_type", text="")
        row_ft.prop(props, "frame_corner_style", text="")

        row_dim = col_f.row(align=True)
        row_dim.prop(props, "frame_width", text="宽")
        row_dim.prop(props, "frame_height", text="高")
        row_dim.prop(props, "frame_depth", text="厚")

        row_bw = col_f.row(align=True)
        row_bw.prop(props, "frame_snap_bar_width", text="带宽吸附区块")
        sub_bw = row_bw.row(align=True)
        sub_bw.enabled = not props.frame_snap_bar_width
        sub_bw.prop(props, "frame_bar_width", text="框宽")

        row_mul = col_f.row(align=True)
        row_mul.prop(props, "frame_mullion_v", text="竖梃")
        row_mul.prop(props, "frame_mullion_h", text="横梃")
        row_mul.prop(props, "frame_pivot", text="")

        row_side = col_f.row(align=True)
        row_side.prop(props, "frame_side_region_enum", text="侧面带")
        raw_side = getattr(props, "frame_side_region_enum", "0")
        side_rid = int(raw_side) if str(raw_side).isdigit() else 0

        # Helpful non-intrusive depth mismatch hint when depth differs from chosen side strip width
        side_reg = get_region_by_id(layout_data, side_rid) if side_rid > 0 else active_reg
        if side_reg is not None:
            side_strip_w = resolve_region_strip_width(side_reg, fallback=props.frame_depth)
            if side_strip_w > 1e-4 and abs(float(props.frame_depth) - side_strip_w) / side_strip_w > 0.15:
                hint = col_f.row()
                hint.scale_y = 0.82
                hint.label(
                    text=f"厚 {props.frame_depth*100:g}cm ≠ 侧带 {side_strip_w*100:g}cm，可选窄带",
                    icon="INFO",
                )

        side_txt = f" + 侧 #{side_rid}" if (side_rid > 0 and side_rid != active_rid) else ""
        op_frame = col_f.operator(
            "tss.create_trim_frame",
            text=f"生成{'窗框' if props.frame_type == 'WINDOW_4' else '门框'}（主 #{active_rid}{side_txt}）",
            icon="MOD_BUILD",
        )
        op_frame.frame_type = props.frame_type
        op_frame.corner_style = props.frame_corner_style
        op_frame.width_m = props.frame_width
        op_frame.height_m = props.frame_height
        op_frame.depth_m = props.frame_depth
        op_frame.snap_bar_width = props.frame_snap_bar_width
        op_frame.bar_width_m = props.frame_bar_width
        op_frame.mullion_v = props.frame_mullion_v
        op_frame.mullion_h = props.frame_mullion_h
        op_frame.pivot = props.frame_pivot
        op_frame.region_id = active_rid
        op_frame.side_region_id = side_rid

        # 2) Trim Bevel (Edit Mode selected edges, metric world space)
        box_b = ui.box()
        col_b = box_b.column(align=True)
        row_bopt = col_b.row(align=True)
        row_bopt.prop(props, "bevel_snap_width", text="吸带宽")
        sub_b = row_bopt.row(align=True)
        sub_b.enabled = not props.bevel_snap_width
        sub_b.prop(props, "bevel_width_m", text="宽")
        row_bopt.prop(props, "bevel_segments", text="段")
        op_bev = col_b.operator(
            "tss.trim_bevel",
            text=f"Trim 倒角（新面赋分区 #{active_rid}）",
            icon="MOD_BEVEL",
        )
        op_bev.snap_to_region_width = props.bevel_snap_width
        op_bev.width_m = props.bevel_width_m
        op_bev.segments = props.bevel_segments
        op_bev.region_id = active_rid

        # 3) Pivot-Safe Snap Rotate & Positive-Scale Mirror
        box_t = ui.box()
        col_t = box_t.column(align=True)
        row_rot = col_t.row(align=True)
        row_rot.prop(props, "rotate_axis", text="")
        for ang, lbl in ((-90.0, "-90°"), (90.0, "+90°"), (-45.0, "-45°"), (45.0, "+45°")):
            op_r = row_rot.operator("tss.snap_rotate", text=lbl)
            op_r.axis = props.rotate_axis
            op_r.angle_deg = ang

        row_mir = col_t.row(align=True)
        for ax, lbl in (("X", "镜像 X"), ("Y", "镜像 Y"), ("Z", "镜像 Z")):
            op_m = row_mir.operator("tss.mirror_trim", text=lbl, icon="MOD_MIRROR")
            op_m.axis = ax


CLASSES = (
    TSS_MT_assembly,
    TSS_PT_main_3d,
    TSS_PT_modeling_3d,
)
