# -*- coding: utf-8 -*-
"""Face region assignment, automatic Trim material binding, orientation controls, and fixed bottom map click."""

import time
import bpy
from bpy.props import BoolProperty, IntProperty

from ..core.layout_service import get_layout, build_sheet_layout_map, get_image_sheet_id
from ..core.region_assign import (
    assign_region_to_faces,
    transform_face_orientation,
    select_faces_by_region,
)
from ..viewport.batch_cache import mark_dirty
from ..viewport.overlay_picker_3d import (
    DOCK_STATE,
    is_dock_visible_in_region,
    hit_test_dock_map,
)
from ..utils.uv_compat import tag_redraw_all


class TSS_OT_assign_region(bpy.types.Operator):
    bl_idname = "tss.assign_region"
    bl_label = "归入此贴图块"
    bl_description = "将选中的面归入此贴图块，并自动贴上对应材质与 UV"
    bl_options = {"REGISTER", "UNDO"}

    region_id: IntProperty(name="分区 ID", default=1)

    @classmethod
    def description(cls, context, properties):
        if properties.region_id == 0:
            return "清除选中面的贴图分块标记（恢复为未分块状态）"
        return f"将选中的面归入分区 #{properties.region_id}，并自动贴上材质与 UV"

    def execute(self, context):
        obj = context.active_object
        if obj is None or obj.type != "MESH":
            self.report({"WARNING"}, "请先选中一个网格模型")
            return {"CANCELLED"}

        props = context.scene.tss_settings
        layout = get_layout(scene=context.scene)
        res = assign_region_to_faces(
            obj,
            region_id=self.region_id,
            layout=layout,
            map_uv_immediately=True,
            uv_layer_name=props.target_uv_layer,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.keep_uv_in_01,
            image=props.active_image,
            auto_assign_material=props.auto_assign_material,
        )
        if not res.get("ok"):
            self.report({"WARNING"}, res.get("error", "分配失败"))
            return {"CANCELLED"}

        if self.region_id > 0:
            props.active_region_id = int(self.region_id)
        mark_dirty(immediate=True)
        tag_redraw_all(context)
        if res.get("pending"):
            self.report({"INFO"}, f"已预览 {res['height_m']*100:g} cm 装饰条，请点击更新模型与UV确认")
            return {"FINISHED"}
        if self.region_id == 0:
            self.report({"INFO"}, f"已清除 {res['assigned_faces']} 个面的区块标记")
        else:
            mat_msg = f"（已自动赋材质 {res['material_assigned']}）" if res.get("material_assigned") else ""
            self.report({"INFO"}, f"已将 {res['assigned_faces']} 个面归入分区 #{self.region_id}{mat_msg}")
        return {"FINISHED"}


class TSS_OT_clear_region_tag(bpy.types.Operator):
    bl_idname = "tss.clear_region_tag"
    bl_label = "清除分块标记"
    bl_description = "清除选中面的贴图分块标记（恢复为未分块状态）"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        obj = context.active_object
        if obj is None or obj.type != "MESH":
            self.report({"WARNING"}, "请先选中一个网格模型")
            return {"CANCELLED"}

        props = context.scene.tss_settings
        layout = get_layout(scene=context.scene)
        res = assign_region_to_faces(
            obj,
            region_id=0,
            layout=layout,
            map_uv_immediately=False,
            uv_layer_name=props.target_uv_layer,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.keep_uv_in_01,
            image=props.active_image,
            auto_assign_material=False,
        )
        if not res.get("ok"):
            self.report({"WARNING"}, res.get("error", "清除失败"))
            return {"CANCELLED"}
        mark_dirty(immediate=True)
        tag_redraw_all(context)
        self.report({"INFO"}, f"已清除 {res['assigned_faces']} 个面的区块标记")
        return {"FINISHED"}


class TSS_OT_select_by_region(bpy.types.Operator):
    bl_idname = "tss.select_by_region"
    bl_label = "选中此区块的所有面"
    bl_description = "在编辑模式下高亮选中所有归属于该区块的面，方便核对有没有放错"
    bl_options = {"REGISTER", "UNDO"}

    region_id: IntProperty(name="分区 ID", default=1)

    def execute(self, context):
        obj = context.active_object
        props = context.scene.tss_settings
        sid = get_image_sheet_id(props.active_image, persist=False) if props.active_image else 0
        res = select_faces_by_region(obj, self.region_id, sheet_id=sid)
        if not res.get("ok"):
            self.report({"WARNING"}, res.get("error", "选中失败"))
            return {"CANCELLED"}
        self.report({"INFO"}, f"已选中分区 #{self.region_id} 的 {res['selected_faces']} 个面")
        return {"FINISHED"}


class TSS_OT_transform_orient(bpy.types.Operator):
    bl_idname = "tss.transform_orient"
    bl_label = "调整贴图方向"
    bl_description = "旋转或翻转选中面的贴图方向（会自动记住，后续更新不被重置）"
    bl_options = {"REGISTER", "UNDO"}

    delta_rot: IntProperty(name="旋转90度步数", default=0)
    flip_u: BoolProperty(name="左右翻转", default=False)
    flip_v: BoolProperty(name="上下倒置", default=False)

    @classmethod
    def description(cls, context, properties):
        if properties.delta_rot > 0:
            return "将选中面的贴图向左旋转 90°（自动记住方向）"
        if properties.delta_rot < 0:
            return "将选中面的贴图向右旋转 90°（自动记住方向）"
        if properties.flip_u:
            return "将选中面的贴图左右镜像翻转"
        if properties.flip_v:
            return "将选中面的贴图上下倒置翻转"
        return "调整选中面的贴图方向"

    def execute(self, context):
        obj = context.active_object
        if obj is None or obj.type != "MESH":
            self.report({"WARNING"}, "请先选中一个网格模型")
            return {"CANCELLED"}

        props = context.scene.tss_settings
        layout = get_layout(scene=context.scene)
        sheet_layouts = build_sheet_layout_map(scene=context.scene)
        res = transform_face_orientation(
            obj,
            layout,
            delta_rot=self.delta_rot,
            toggle_flip_u=self.flip_u,
            toggle_flip_v=self.flip_v,
            uv_layer_name=props.target_uv_layer,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.keep_uv_in_01,
            sheet_layouts=sheet_layouts,
        )
        if not res.get("ok"):
            self.report({"WARNING"}, res.get("error", "调整方向失败"))
            return {"CANCELLED"}
        mark_dirty(immediate=True)
        tag_redraw_all(context)
        return {"FINISHED"}


class TSS_OT_dock_map_click(bpy.types.Operator):
    bl_idname = "tss.dock_map_click"
    bl_label = "点击底部分区图"
    bl_options = {"INTERNAL"}

    select_mode: BoolProperty(name="反选模式", default=False)

    @classmethod
    def poll(cls, context):
        area = getattr(context, "area", None)
        region = getattr(context, "region", None)
        scene = getattr(context, "scene", None)
        return (
            area is not None
            and area.type == "VIEW_3D"
            and is_dock_visible_in_region(region, scene)
        )

    def invoke(self, context, event):
        region = context.region
        props = getattr(context.scene, "tss_settings", None)
        show_ruler = bool(getattr(props, "show_dock_ruler", True)) if props else True
        layout = get_layout(scene=context.scene)
        mx = float(event.mouse_region_x)
        my = float(event.mouse_region_y)

        part, rid = hit_test_dock_map(mx, my, region, layout, show_ruler=show_ruler)
        if part == "NONE":
            return {"PASS_THROUGH"}

        if part == "UNIT_BTN":
            bpy.ops.tss.cycle_ruler_unit()
            return {"FINISHED"}

        if part == "PREV_SHEET":
            bpy.ops.tss.cycle_sheet(step=-1)
            return {"FINISHED"}

        if part == "NEXT_SHEET":
            bpy.ops.tss.cycle_sheet(step=1)
            return {"FINISHED"}

        if part == "MAP" and rid > 0:
            DOCK_STATE["last_clicked_rid"] = rid
            DOCK_STATE["last_click_time"] = time.monotonic()
            if self.select_mode or event.ctrl:
                bpy.ops.tss.select_by_region(region_id=rid)
            else:
                bpy.ops.tss.assign_region(region_id=rid)
            tag_redraw_all(context)
            return {"FINISHED"}

        # Clicked inside card margin/header/ruler -> consume cleanly
        return {"FINISHED"}


class TSS_OT_dock_map_hover(bpy.types.Operator):
    bl_idname = "tss.dock_map_hover"
    bl_label = "底部分区图悬停高亮"
    bl_options = {"INTERNAL"}

    @classmethod
    def poll(cls, context):
        area = getattr(context, "area", None)
        region = getattr(context, "region", None)
        if area is None or area.type != "VIEW_3D":
            return False
        if region is None or region.type != "UI":
            # Mouse left N-panel back to 3D viewport -> clear any leftover highlight once
            if DOCK_STATE.get("hover_rid", 0) != 0 or DOCK_STATE.get("hover_part", "NONE") != "NONE":
                DOCK_STATE["hover_rid"] = 0
                DOCK_STATE["hover_part"] = "NONE"
                for r in area.regions:
                    if r.type == "UI":
                        r.tag_redraw()
            return False
        return is_dock_visible_in_region(region, getattr(context, "scene", None))

    def invoke(self, context, event):
        region = context.region
        props = getattr(context.scene, "tss_settings", None)
        show_ruler = bool(getattr(props, "show_dock_ruler", True)) if props else True
        layout = get_layout(scene=context.scene)
        part, rid = hit_test_dock_map(
            float(event.mouse_region_x),
            float(event.mouse_region_y),
            region,
            layout,
            show_ruler=show_ruler,
        )
        new_hover = rid if part == "MAP" else 0
        if new_hover != DOCK_STATE.get("hover_rid", 0) or part != DOCK_STATE.get("hover_part", "NONE"):
            DOCK_STATE["hover_rid"] = new_hover
            DOCK_STATE["hover_part"] = part
            region.tag_redraw()
        return {"PASS_THROUGH"}


CLASSES = (
    TSS_OT_assign_region,
    TSS_OT_clear_region_tag,
    TSS_OT_select_by_region,
    TSS_OT_transform_orient,
    TSS_OT_dock_map_click,
    TSS_OT_dock_map_hover,
)
