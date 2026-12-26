# -*- coding: utf-8 -*-
"""Layout operators: presets, blockout texture generation, region add/remove, JSON I/O, and live reflow."""

import bpy
from bpy.props import IntProperty, StringProperty
from bpy_extras.io_utils import ExportHelper, ImportHelper

from ..core.layout_service import (
    get_layout,
    apply_preset,
    add_region,
    remove_region,
    export_layout_file,
    import_layout_file,
    generate_blockout_image,
    auto_refresh_blockout_if_needed,
    build_sheet_layout_map,
)
from ..core.slice_engine import apply_trim_sync_to_object
from ..schema.layout_schema import get_region_by_id
from ..properties import sync_edit_props_from_active, sync_td_props_from_layout
from ..viewport.batch_cache import mark_dirty
from ..utils.uv_compat import tag_redraw_all, sync_uv_editors_image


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
        mark_dirty(immediate=True)
        tag_redraw_all(context)
        self.report({"INFO"}, f"已套用模板，共 {len(layout['regions'])} 个分区")
        return {"FINISHED"}


class TSS_OT_generate_blockout(bpy.types.Operator):
    bl_idname = "tss.generate_blockout"
    bl_label = "生成规划测试贴图"
    bl_description = "按当前分区自动生成一张带颜色、标尺方格、边框和方向箭头的测试图，并赋给选中模型"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        try:
            layout = get_layout(scene=context.scene)
        except ValueError as exc:
            self.report({"WARNING"}, str(exc))
            return {"CANCELLED"}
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
        sync_uv_editors_image(context, img)
        mark_dirty(immediate=True)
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

        bpy.ops.wm.window_new()
        new_win = context.window_manager.windows[-1]
        # Convert the largest area in the newly opened window (not arbitrary areas[0])
        area = max(new_win.screen.areas, key=lambda a: a.width * a.height)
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
        try:
            layout = get_layout(scene=context.scene)
        except ValueError as exc:
            self.report({"WARNING"}, str(exc))
            return {"CANCELLED"}
        _saved, new_r = add_region(layout, scene=context.scene)
        if new_r is None:
            self.report({"WARNING"}, "新增分区失败")
            return {"CANCELLED"}
        context.scene.tss_settings.active_region_id = int(new_r["id"])
        sync_edit_props_from_active(context.scene)
        auto_refresh_blockout_if_needed(scene=context.scene)
        mark_dirty(immediate=True)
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
        try:
            layout = get_layout(scene=context.scene)
            saved = remove_region(layout, rid, scene=context.scene)
        except ValueError as exc:
            self.report({"WARNING"}, str(exc))
            return {"CANCELLED"}
        if saved["regions"]:
            context.scene.tss_settings.active_region_id = int(saved["regions"][0]["id"])
            sync_edit_props_from_active(context.scene)
        else:
            context.scene.tss_settings.active_region_id = 0
        auto_refresh_blockout_if_needed(scene=context.scene)
        mark_dirty(immediate=True)
        tag_redraw_all(context)
        self.report({"INFO"}, f"已删除分区 #{rid}")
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
        try:
            layout = get_layout(scene=context.scene)
        except ValueError as exc:
            self.report({"WARNING"}, str(exc))
            return {"CANCELLED"}
        sheet_layouts = build_sheet_layout_map(scene=context.scene)
        if obj.mode == "EDIT":
            import bmesh

            face_indices = list(range(len(bmesh.from_edit_mesh(obj.data).faces)))
        else:
            face_indices = list(range(len(obj.data.polygons)))
        from ..schema.rules import resize_mode_from_settings

        res = apply_trim_sync_to_object(
            obj,
            layout,
            face_indices=face_indices,
            remainder_mode=props.remainder_mode,
            repeat_mode=props.repeat_mode,
            anchor_mode=props.anchor_mode,
            uv_layer_name=props.target_uv_layer,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.keep_uv_in_01,
            sheet_layouts=sheet_layouts,
            resize_mode=resize_mode_from_settings(props),
        )
        mark_dirty(immediate=True)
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
        try:
            layout = get_layout(scene=context.scene)
        except ValueError as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        res = export_layout_file(self.filepath, layout)
        if res.get("ok"):
            self.report({"INFO"}, f"已导出分区配置到 {self.filepath}")
            return {"FINISHED"}
        self.report({"ERROR"}, res.get("error", "导出失败"))
        return {"CANCELLED"}


class TSS_OT_import_layout(bpy.types.Operator, ImportHelper):
    bl_idname = "tss.import_layout"
    bl_label = "导入分区配置 (.trim.json)"
    bl_description = "从 JSON 文件加载贴图分区配置"
    bl_options = {"REGISTER", "UNDO"}
    filename_ext = ".json"
    filter_glob: StringProperty(default="*.trim.json;*.json", options={"HIDDEN"})

    def execute(self, context):
        res = import_layout_file(self.filepath, scene=context.scene)
        if not res.get("ok"):
            self.report({"ERROR"}, res.get("error", "导入失败"))
            return {"CANCELLED"}
        layout = res["layout"]
        props = context.scene.tss_settings
        if get_region_by_id(layout, props.active_region_id) is None:
            props.active_region_id = int(layout["regions"][0]["id"]) if layout["regions"] else 0
        sync_td_props_from_layout(context.scene, layout)
        sync_edit_props_from_active(context.scene)
        auto_refresh_blockout_if_needed(scene=context.scene)
        mark_dirty(immediate=True)
        tag_redraw_all(context)
        self.report({"INFO"}, f"已导入 {len(layout['regions'])} 个分区")
        return {"FINISHED"}


CLASSES = (
    TSS_OT_apply_preset,
    TSS_OT_generate_blockout,
    TSS_OT_open_uv_canvas,
    TSS_OT_add_region,
    TSS_OT_remove_region,
    TSS_OT_reflow_scene_uv,
    TSS_OT_export_layout,
    TSS_OT_import_layout,
)
