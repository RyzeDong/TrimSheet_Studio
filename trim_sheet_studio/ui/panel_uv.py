# -*- coding: utf-8 -*-
"""UV Editor N-Panel: interactive canvas dragging, one-click layout helpers, and popup-free live editing."""

import bpy

from ..core.layout_service import get_layout
from ..schema.layout_schema import get_region_by_id, compute_effective_pixel_size
from ..viewport.uv_interact_state import UV_EDIT_STATE


class TSS_PT_layout_uv(bpy.types.Panel):
    bl_label = "贴图分区管理"
    bl_idname = "TSS_PT_layout_uv"
    bl_space_type = "IMAGE_EDITOR"
    bl_region_type = "UI"
    bl_category = "Trim 贴图"

    def draw(self, context):
        ui = self.layout
        props = context.scene.tss_settings
        try:
            layout_data = get_layout(scene=context.scene)
        except ValueError as exc:
            box_bad = ui.box()
            row_bad = box_bad.row()
            row_bad.alert = True
            row_bad.label(text=str(exc), icon="ERROR")
            box_bad.prop(props, "active_sheet_enum", text="切换图组")
            box_bad.operator("tss.add_sheet_menu", text="新增/导入图组", icon="ADD")
            return

        regions = layout_data.get("regions", [])
        res_w, res_h = layout_data["resolution"]
        active_rid = int(props.active_region_id)
        active_reg = get_region_by_id(layout_data, active_rid)

        # --- Primary Interactive Canvas Editing Box ---
        box_drag = ui.box()
        is_editing = bool(UV_EDIT_STATE.get("active", False))
        big = box_drag.row()
        big.scale_y = 1.55
        if is_editing:
            big.alert = True
            big.operator("tss.uv_canvas_edit", text="退出画布拖拉模式（ESC/右键）", icon="CANCEL")
        else:
            big.operator("tss.uv_canvas_edit", text="在画布上拖拉分区（直拖/磁吸）", icon="HAND")

        if is_editing:
            tip = box_drag.column(align=True)
            tip.scale_y = 0.85
            tip.label(text="拖内部=移动 | 拖白点=改大小", icon="INFO")
            tip.label(text="空白拉框=新建 | 双击空白=填满空隙")
            tip.label(text="W撑满 | H/V均分 | Alt关吸附")

        row_snap = box_drag.row(align=True)
        row_snap.prop(props, "grid_snap_px", text="吸附")
        row_snap.prop(props, "show_uv_overlay", text="", toggle=True, icon="OVERLAY")

        # Quick one-click layout helpers
        row_q1 = box_drag.row(align=True)
        row_q1.operator("tss.fill_largest_gap", text="填满最大空白", icon="FACESEL")
        row_q1.operator("tss.stretch_full_width", text="撑满全宽", icon="ARROW_LEFTRIGHT")

        row_q2 = box_drag.row(align=True)
        op_sh = row_q2.operator("tss.split_region", text="左右均分", icon="MOD_MIRROR")
        op_sh.direction = "HORIZONTAL"
        op_sv = row_q2.operator("tss.split_region", text="上下均分", icon="MOD_ARRAY")
        op_sv.direction = "VERTICAL"
        row_q2.operator("tss.duplicate_region", text="复制", icon="DUPLICATE")

        # --- Selected Region Live Inline Editor ---
        if active_reg is not None:
            box_ed = ui.box()
            hdr = box_ed.row(align=True)
            hdr.label(text=f"正在调整：#{active_rid}（实时生效）", icon="PREFERENCES")
            op_rm = hdr.operator("tss.remove_region", text="", icon="TRASH")
            op_rm.region_id = active_rid

            row_nc = box_ed.row(align=True)
            row_nc.prop(props, "edit_name", text="")
            row_nc.prop(props, "edit_color", text="")

            box_ed.prop(props, "edit_tile_mode", text="平铺")

            row_xy = box_ed.row(align=True)
            row_xy.prop(props, "edit_x_px")
            row_xy.prop(props, "edit_y_px")
            row_wh = box_ed.row(align=True)
            row_wh.prop(props, "edit_w_px")
            row_wh.prop(props, "edit_h_px")

            pw, ph = active_reg.get("physical_size_m", [0.0, 0.0])
            raw_w, raw_h, eff_w, eff_h = compute_effective_pixel_size(active_reg, (res_w, res_h))
            row_meta = box_ed.row(align=True)
            row_meta.label(text=f"实际：{pw:g}×{ph:g}m", icon="GRID")
            row_meta.prop(props, "edit_padding_px", text="边距")
            row_px = box_ed.row(align=True)
            row_px.scale_y = 0.85
            row_px.label(text=f"像素 {raw_w:g}×{raw_h:g} | 有效可采样 {eff_w:g}×{eff_h:g} px")

        # --- Region List (Click to Select) ---
        box_list = ui.box()
        row_hdr = box_list.row(align=True)
        row_hdr.label(text=f"全部分区（共 {len(regions)} 块）", icon="MESH_GRID")
        row_hdr.operator("tss.add_region", text="新增", icon="ADD")

        for r in regions:
            rid = int(r["id"])
            pw, ph = r.get("physical_size_m", [0.0, 0.0])
            row = box_list.row(align=True)
            op_sel = row.operator(
                "tss.select_active_region",
                text=f"#{rid} {r['name']} ({pw:g}×{ph:g}m)",
                icon="RESTRICT_SELECT_OFF" if rid == active_rid else "SHADING_SOLID",
                depress=(rid == active_rid),
            )
            op_sel.region_id = rid

            op_rm = row.operator("tss.remove_region", text="", icon="TRASH")
            op_rm.region_id = rid

        # --- Presets, Test Texture, Reflow & JSON I/O ---
        box_top = ui.box()
        row_td = box_top.row(align=True)
        row_td.prop(props, "td_preset", text="标准")
        row_td.label(text=f"{res_w}×{res_h}")
        if props.td_preset == "CUSTOM":
            box_top.prop(props, "texel_density", text="像素/米")

        row_pre = box_top.row(align=True)
        row_pre.prop(props, "preset_choice", text="")
        row_pre.operator("tss.apply_preset", text="套用模板", icon="IMPORT")

        box_top.operator("tss.generate_blockout", text="更新并预览规划测试图", icon="TEXTURE")
        box_top.operator("tss.reflow_scene_uv", text="修改分区后刷新模型 UV", icon="FILE_REFRESH")

        row_io = box_top.row(align=True)
        row_io.operator("tss.import_layout", text="导入 JSON", icon="FILE_FOLDER")
        row_io.operator("tss.export_layout", text="导出 JSON", icon="FILE_TICK")


CLASSES = (
    TSS_PT_layout_uv,
)
