# -*- coding: utf-8 -*-
"""Layout operators: presets, blockout texture generation, region editing, JSON I/O, and live reflow."""

import bpy
from bpy.props import (
    EnumProperty,
    FloatVectorProperty,
    IntProperty,
    StringProperty,
)
from bpy_extras.io_utils import ExportHelper, ImportHelper

from ..core.layout_service import (
    get_layout,
    apply_preset,
    add_region,
    update_region,
    remove_region,
    export_layout_file,
    import_layout_file,
    generate_blockout_image,
    auto_refresh_blockout_if_needed,
    build_sheet_layout_map,
)
from ..core.slice_engine import apply_trim_sync_to_object
from ..schema.layout_schema import get_region_by_id
from ..properties import sync_edit_props_from_active
from ..viewport.batch_cache import mark_dirty
from ..utils.uv_compat import tag_redraw_all


class TSS_OT_apply_preset(bpy.types.Operator):
    bl_idname = "tss.apply_preset"
    bl_label = "套用布局模板"
    bl_description = "用选中的经典规划方案初始化或重置当前贴图分区"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        props = context.scene.tss_settings
        try:
            layout = apply_preset(props.preset_choice, scene=context.scene)
        except ValueError as exc:
            self.report({"WARNING"}, str(exc))
            return {"CANCELLED"}
        if layout["regions"]:
            props.active_region_id = int(layout["regions"][0]["id"])
            sync_edit_props_from_active(context.scene)
        auto_refresh_blockout_if_needed(scene=context.scene)
        mark_dirty()
        tag_redraw_all(context)
        self.report({"INFO"}, f"已套用模板，共 {len(layout['regions'])} 个分区")
        return {"FINISHED"}


class TSS_OT_generate_blockout(bpy.types.Operator):
    bl_idname = "tss.generate_blockout"
    bl_label = "生成规划测试贴图"
    bl_description = "按当前分区自动生成一张带颜色、标尺方格、边框和方向箭头的测试图，并赋给选中模型"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        layout = get_layout(scene=context.scene)
        objs = [o for o in context.selected_objects if o.type == "MESH"]
        if not objs and context.active_object and context.active_object.type == "MESH":
            objs = [context.active_object]

        active = context.scene.tss_settings.active_image
        name = active.name if active and active.get("tss_is_blockout") else "TSS_Blockout_Trim"
        res = generate_blockout_image(layout, image_name=name, assign_to_objects=objs, scene=context.scene)
        if not res.get("ok"):
            self.report({"ERROR"}, res.get("error", "生成测试图失败"))
            return {"CANCELLED"}

        img = res["image"]
        # Also show this image in any open IMAGE_EDITOR
        for window in context.window_manager.windows:
            for area in window.screen.areas:
                if area.type == "IMAGE_EDITOR" and area.spaces.active:
                    area.spaces.active.image = img

        mark_dirty()
        tag_redraw_all(context)
        self.report({"INFO"}, f"测试图 {img.name} 已加入材质槽，原有材质保留")
        return {"FINISHED"}


class TSS_OT_open_uv_canvas(bpy.types.Operator):
    bl_idname = "tss.open_uv_canvas"
    bl_label = "编辑分区"
    bl_description = "打开 UV 贴图分区画布，用鼠标直接拖拉、划分或增删贴图区块"
    bl_options = {"REGISTER"}

    def execute(self, context):
        props = context.scene.tss_settings
        img = props.active_image

        # Check if an IMAGE_EDITOR is already open on current screen
        existing = None
        for area in context.screen.areas:
            if area.type == "IMAGE_EDITOR":
                existing = area
                break

        if existing is not None:
            existing.ui_type = "UV"
            space = existing.spaces.active
            if space:
                if img is not None:
                    space.image = img
                space.show_region_ui = True
            tag_redraw_all(context)
            self.report({"INFO"}, "已在 UV 编辑器中打开当前贴图分区")
            return {"FINISHED"}

        # Open a clean new window showing UV Editor
        bpy.ops.wm.window_new()
        new_win = context.window_manager.windows[-1]
        area = new_win.screen.areas[0]
        area.ui_type = "UV"
        space = area.spaces.active
        if space:
            space.show_region_ui = True
            if img is not None:
                space.image = img
        tag_redraw_all(context)
        self.report({"INFO"}, "已打开独立贴图分区窗口")
        return {"FINISHED"}


class TSS_OT_add_region(bpy.types.Operator):
    bl_idname = "tss.add_region"
    bl_label = "新增分区"
    bl_description = "在当前贴图布局中新增一个可编辑的贴图区块"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        layout = get_layout(scene=context.scene)
        _saved, new_r = add_region(layout, scene=context.scene)
        if new_r:
            context.scene.tss_settings.active_region_id = int(new_r["id"])
            sync_edit_props_from_active(context.scene)
        auto_refresh_blockout_if_needed(scene=context.scene)
        mark_dirty()
        tag_redraw_all(context)
        self.report({"INFO"}, f"已新增分区 #{new_r['id']} {new_r['name']}")
        return {"FINISHED"}


class TSS_OT_remove_region(bpy.types.Operator):
    bl_idname = "tss.remove_region"
    bl_label = "删除此分区"
    bl_description = "从贴图布局中移除当前选中的分区"
    bl_options = {"REGISTER", "UNDO"}

    region_id: IntProperty(name="分区 ID", default=0)

    def execute(self, context):
        rid = self.region_id or context.scene.tss_settings.active_region_id
        layout = get_layout(scene=context.scene)
        saved = remove_region(layout, rid, scene=context.scene)
        if saved["regions"]:
            context.scene.tss_settings.active_region_id = int(saved["regions"][0]["id"])
            sync_edit_props_from_active(context.scene)
        else:
            context.scene.tss_settings.active_region_id = 0
        auto_refresh_blockout_if_needed(scene=context.scene)
        mark_dirty()
        tag_redraw_all(context)
        self.report({"INFO"}, f"已删除分区 #{rid}")
        return {"FINISHED"}


class TSS_OT_edit_region(bpy.types.Operator):
    bl_idname = "tss.edit_region"
    bl_label = "调整分区范围与属性"
    bl_description = "按像素位置与大小精准调整该区块范围，修改后可一键刷新模型 UV"
    bl_options = {"REGISTER", "UNDO"}

    region_id: IntProperty(name="分区 ID", default=1)
    name: StringProperty(name="分区名称", default="区块")
    color: FloatVectorProperty(name="显示颜色", subtype="COLOR", size=3, min=0.0, max=1.0, default=(0.2, 0.56, 0.92))
    x_px: IntProperty(name="左边界 (px)", min=0, max=8192, default=0)
    y_px: IntProperty(name="下边界 (px)", min=0, max=8192, default=0)
    w_px: IntProperty(name="宽度 (px)", min=16, max=8192, default=256)
    h_px: IntProperty(name="高度 (px)", min=16, max=8192, default=256)
    padding_px: IntProperty(name="防渗色边距 (px)", min=0, max=32, default=2)
    tile_mode: EnumProperty(
        name="平铺方式",
        items=[
            ("TILE_U", "二方横向平铺", "沿横向拉长时按区块宽度自动切线重叠"),
            ("TILE_V", "二方纵向平铺", "沿纵向拉高时按区块高度自动切线重叠"),
            ("TILE_UV", "四方连续平铺", "横向纵向都会按周期自动切网格重叠"),
            ("FIT_LOCKED", "单块平铺", "按区块的物理尺寸缩放独立面，图案只出现一次"),
        ],
        default="TILE_U",
    )

    def invoke(self, context, event):
        layout = get_layout(scene=context.scene)
        rid = self.region_id or context.scene.tss_settings.active_region_id
        reg = get_region_by_id(layout, rid)
        if reg is None:
            self.report({"WARNING"}, "未找到要编辑的分区")
            return {"CANCELLED"}

        res_w, res_h = layout["resolution"]
        u0, v0, u1, v1 = reg["rect_uv"]
        self.region_id = int(reg["id"])
        self.name = reg["name"]
        self.color = tuple(reg["color"][:3])
        self.x_px = int(round(u0 * res_w))
        self.y_px = int(round(v0 * res_h))
        self.w_px = max(16, int(round((u1 - u0) * res_w)))
        self.h_px = max(16, int(round((v1 - v0) * res_h)))
        self.padding_px = int(reg.get("padding_px", 2))
        self.tile_mode = reg.get("tile_mode", "TILE_U")
        return context.window_manager.invoke_props_dialog(self, width=340)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "name")
        layout.prop(self, "color")
        layout.prop(self, "tile_mode")
        box = layout.box()
        box.label(text="贴图像素坐标（左下角为 0,0）", icon="GRID")
        row = box.row(align=True)
        row.prop(self, "x_px")
        row.prop(self, "y_px")
        row2 = box.row(align=True)
        row2.prop(self, "w_px")
        row2.prop(self, "h_px")
        td = max(1.0, float(context.scene.tss_settings.texel_density))
        box.label(text=f"换算物理尺寸：{self.w_px / td:.2f}m × {self.h_px / td:.2f}m", icon="INFO")
        layout.prop(self, "padding_px")

    def execute(self, context):
        layout = get_layout(scene=context.scene)
        res_w, res_h = layout["resolution"]
        u0 = max(0.0, min(1.0, self.x_px / float(res_w)))
        v0 = max(0.0, min(1.0, self.y_px / float(res_h)))
        u1 = max(u0 + 0.004, min(1.0, (self.x_px + self.w_px) / float(res_w)))
        v1 = max(v0 + 0.004, min(1.0, (self.y_px + self.h_px) / float(res_h)))

        try:
            update_region(
                layout,
                self.region_id,
                {
                    "name": self.name,
                    "color": [self.color[0], self.color[1], self.color[2], 0.40],
                    "rect_uv": [u0, v0, u1, v1],
                    "padding_px": self.padding_px,
                    "tile_mode": self.tile_mode,
                },
                scene=context.scene,
            )
        except ValueError as exc:
            self.report({"WARNING"}, str(exc))
            return {"CANCELLED"}
        mark_dirty()
        tag_redraw_all(context)
        self.report({"INFO"}, f"已更新分区 #{self.region_id}（如需同步模型请点“刷新模型 UV”）")
        return {"FINISHED"}


class TSS_OT_reflow_scene_uv(bpy.types.Operator):
    bl_idname = "tss.reflow_scene_uv"
    bl_label = "分区改动后刷新模型 UV"
    bl_description = "调整了贴图分区边界后，一键把当前物体上所有已分块的面按最新分区重新对齐"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        obj = context.active_object
        if obj is None or obj.type != "MESH":
            self.report({"WARNING"}, "请先选中一个网格模型")
            return {"CANCELLED"}
        props = context.scene.tss_settings
        layout = get_layout(scene=context.scene)
        sheet_layouts = build_sheet_layout_map(scene=context.scene)
        res = apply_trim_sync_to_object(
            obj,
            layout,
            face_indices=None,
            remainder_mode=props.remainder_mode,
            repeat_mode=props.repeat_mode,
            anchor_mode=props.anchor_mode,
            uv_layer_name=props.target_uv_layer,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.keep_uv_in_01,
            sheet_layouts=sheet_layouts,
        )
        mark_dirty()
        tag_redraw_all(context)
        if not res.get("ok"):
            self.report({"WARNING"}, res.get("error", "刷新失败"))
            return {"CANCELLED"}
        self.report({"INFO"}, f"已按最新分区刷新 {res['mapped_faces']} 个面的 UV")
        return {"FINISHED"}


class TSS_OT_export_layout(bpy.types.Operator, ExportHelper):
    bl_idname = "tss.export_layout"
    bl_label = "导出分区配置 (.trim.json)"
    bl_description = "将当前贴图分区导出为标准 JSON（可供团队共享或喂给 AI / MCP）"
    filename_ext = ".trim.json"
    filter_glob: StringProperty(default="*.trim.json;*.json", options={"HIDDEN"})

    def execute(self, context):
        layout = get_layout(scene=context.scene)
        res = export_layout_file(self.filepath, layout)
        if res.get("ok"):
            self.report({"INFO"}, f"已导出分区配置到 {self.filepath}")
            return {"FINISHED"}
        self.report({"ERROR"}, "导出失败")
        return {"CANCELLED"}


class TSS_OT_import_layout(bpy.types.Operator, ImportHelper):
    bl_idname = "tss.import_layout"
    bl_label = "导入分区配置 (.trim.json)"
    bl_description = "从 JSON 文件加载贴图分区配置"
    filename_ext = ".json"
    filter_glob: StringProperty(default="*.trim.json;*.json", options={"HIDDEN"})

    def execute(self, context):
        res = import_layout_file(self.filepath, scene=context.scene)
        if not res.get("ok"):
            self.report({"ERROR"}, res.get("error", "导入失败"))
            return {"CANCELLED"}
        mark_dirty()
        tag_redraw_all(context)
        self.report({"INFO"}, f"已导入 {len(res['layout']['regions'])} 个分区")
        return {"FINISHED"}


CLASSES = (
    TSS_OT_apply_preset,
    TSS_OT_generate_blockout,
    TSS_OT_open_uv_canvas,
    TSS_OT_add_region,
    TSS_OT_remove_region,
    TSS_OT_edit_region,
    TSS_OT_reflow_scene_uv,
    TSS_OT_export_layout,
    TSS_OT_import_layout,
)
