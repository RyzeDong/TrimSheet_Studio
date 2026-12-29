# -*- coding: utf-8 -*-
"""Face region assignment, automatic Trim material binding, orientation controls, and fixed bottom map click."""

import bpy
from bpy.props import BoolProperty, FloatProperty, IntProperty

from . import evaluated_active_object
from ..core.layout_service import get_layout, build_sheet_layout_map, get_image_sheet_id
from ..core.region_assign import (
    assign_region_to_faces,
    transform_face_orientation,
    select_faces_by_region,
)
from ..core.spatial_phase import align_spatial_phase, nudge_face_phase
from ..viewport.batch_cache import mark_dirty
from ..viewport.overlay_picker_3d import (
    DOCK_STATE,
    clear_dock_hover,
    get_dock_map_rects,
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
        obj = evaluated_active_object(context)
        if obj is None or obj.type != "MESH":
            self.report({"WARNING"}, "请先选中一个网格模型")
            return {"CANCELLED"}
        if self.region_id > 0 and obj.mode != "EDIT":
            self.report({"WARNING"}, "请在编辑模式下操作")
            return {"CANCELLED"}

        props = context.scene.tss_settings
        try:
            layout = get_layout(scene=context.scene)
        except ValueError as exc:
            self.report({"WARNING"}, str(exc))
            return {"CANCELLED"}
        res = assign_region_to_faces(
            obj,
            region_id=self.region_id,
            layout=layout,
            map_uv_immediately=True,
            uv_layer_name=props.target_uv_layer,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.effective_uv_limit,
            image=props.active_image,
            auto_assign_material=props.auto_assign_material,
        )
        if not res.get("ok"):
            self.report({"WARNING"}, res.get("error", "分配失败"))
            return {"CANCELLED"}

        if self.region_id > 0 and props.active_region_id != int(self.region_id):
            props.active_region_id = int(self.region_id)
        mark_dirty(immediate=True)
        tag_redraw_all(context)
        if res.get("pending"):
            self.report(
                {"INFO"},
                f"已预览 {res['height_m']*100:g} cm 固定高度条带（确认后切分并赋材质），请点击“更新模型与UV”确认",
            )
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
        obj = evaluated_active_object(context)
        if obj is None or obj.type != "MESH":
            self.report({"WARNING"}, "请先选中一个网格模型")
            return {"CANCELLED"}

        props = context.scene.tss_settings
        try:
            layout = get_layout(scene=context.scene)
        except ValueError:
            layout = None
        res = assign_region_to_faces(
            obj,
            region_id=0,
            layout=layout,
            map_uv_immediately=False,
            uv_layer_name=props.target_uv_layer,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.effective_uv_limit,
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
        obj = evaluated_active_object(context)
        props = context.scene.tss_settings
        sid = get_image_sheet_id(props.active_image, persist=False) if props.active_image else 0
        res = select_faces_by_region(obj, self.region_id, sheet_id=sid)
        if not res.get("ok"):
            self.report({"WARNING"}, res.get("error", "选中失败"))
            return {"CANCELLED"}
        tag_redraw_all(context)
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
        obj = evaluated_active_object(context)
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
        res = transform_face_orientation(
            obj,
            layout,
            delta_rot=self.delta_rot,
            toggle_flip_u=self.flip_u,
            toggle_flip_v=self.flip_v,
            uv_layer_name=props.target_uv_layer,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.effective_uv_limit,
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
        try:
            layout = get_layout(scene=context.scene)
        except ValueError:
            return {"PASS_THROUGH"}
        mx = float(event.mouse_region_x)
        my = float(event.mouse_region_y)

        part, rid = hit_test_dock_map(mx, my, region, layout, show_ruler=show_ruler, scene=context.scene)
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
            # Pass undo=True so clicking a docked map block creates a proper Ctrl+Z undo step!
            if self.select_mode or event.ctrl:
                bpy.ops.tss.select_by_region("EXEC_DEFAULT", True, region_id=rid)
            else:
                obj = context.active_object
                if obj is None or obj.type != "MESH":
                    self.report({"WARNING"}, "请先选中一个网格模型")
                    return {"CANCELLED"}
                if obj.mode != "EDIT":
                    self.report({"WARNING"}, "请在编辑模式下操作")
                    return {"CANCELLED"}
                bpy.ops.tss.assign_region("EXEC_DEFAULT", True, region_id=rid)
            tag_redraw_all(context)
            return {"FINISHED"}

        return {"FINISHED"}


class TSS_OT_dock_map_hover(bpy.types.Operator):
    bl_idname = "tss.dock_map_hover"
    bl_label = "底部分区图悬停高亮"
    bl_options = {"INTERNAL"}

    @classmethod
    def poll(cls, context):
        # Strictly pure read-only poll (never mutate state or call tag_redraw inside poll!)
        area = getattr(context, "area", None)
        region = getattr(context, "region", None)
        if area is None or area.type != "VIEW_3D":
            return False
        if region is None or region.type != "UI":
            return DOCK_STATE.get("hover_rid", 0) != 0 or DOCK_STATE.get("hover_part", "NONE") != "NONE"
        return is_dock_visible_in_region(region, getattr(context, "scene", None))

    def invoke(self, context, event):
        region = context.region
        area = context.area
        if region is None or region.type != "UI":
            if clear_dock_hover():
                for r in area.regions:
                    if r.type == "UI":
                        r.tag_redraw()
            return {"PASS_THROUGH"}

        props = getattr(context.scene, "tss_settings", None)
        show_ruler = bool(getattr(props, "show_dock_ruler", True)) if props else True
        mx = float(event.mouse_region_x)
        my = float(event.mouse_region_y)

        # Fast bounds check before fetching/sorting layout
        rects = get_dock_map_rects(region, show_ruler=show_ruler)
        px0, py0, px1, py1 = rects["panel"]
        if not (px0 <= mx <= px1 and py0 <= my <= py1):
            if clear_dock_hover():
                region.tag_redraw()
            return {"PASS_THROUGH"}

        try:
            layout = get_layout(scene=context.scene)
        except ValueError:
            return {"PASS_THROUGH"}

        part, rid = hit_test_dock_map(mx, my, region, layout, show_ruler=show_ruler, scene=context.scene)
        new_rid = rid if part == "MAP" else 0
        new_part = part
        ptr = region.as_pointer()

        if (
            DOCK_STATE.get("hover_region_ptr", 0) != ptr
            or DOCK_STATE.get("hover_rid", 0) != new_rid
            or DOCK_STATE.get("hover_part", "NONE") != new_part
        ):
            DOCK_STATE["hover_region_ptr"] = ptr
            DOCK_STATE["hover_rid"] = new_rid
            DOCK_STATE["hover_part"] = new_part
            region.tag_redraw()
        return {"PASS_THROUGH"}


class TSS_OT_align_spatial_phase(bpy.types.Operator):
    bl_idname = "tss.align_spatial_phase"
    bl_label = "跨缺口续接UV"
    bl_description = (
        "以活动面（或物体模式下的活动物体）为基准，按真实世界空间跨破损缺口延续贴图相位，"
        "保持花纹与铆钉间距连续；支持斜切与折线断口，后续更新模型与UV将自动保留"
    )
    bl_options = {"REGISTER", "UNDO"}

    shift_u: FloatProperty(
        name="图案横移（周期）",
        description="在空间续接基础上额外横向平移图案（正数向右移动）",
        default=0.0,
        min=-2.0,
        max=2.0,
        step=5,
        precision=3,
    )
    shift_v: FloatProperty(
        name="图案竖移（周期）",
        description="在空间续接基础上额外纵向平移图案（正数向上移动）",
        default=0.0,
        min=-2.0,
        max=2.0,
        step=5,
        precision=3,
    )
    allow_cuts: BoolProperty(
        name="自动周期切线",
        description="在 0..1 图块模式下按世界空间周期自动切分破损面与断口，避免 UV 越界",
        default=True,
    )

    def execute(self, context):
        obj = evaluated_active_object(context)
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
        selected_objs = list(getattr(context, "selected_objects", ()))
        res = align_spatial_phase(
            selected_objs,
            obj,
            layout,
            extra_offset_u=-self.shift_u,
            extra_offset_v=-self.shift_v,
            allow_cuts=self.allow_cuts,
            remainder_mode="STRICT_CROP",
            repeat_mode=props.repeat_mode,
            anchor_mode=props.anchor_mode,
            uv_layer_name=props.target_uv_layer,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.effective_uv_limit,
            sheet_layouts=sheet_layouts,
            auto_assign_material=props.auto_assign_material,
        )
        mark_dirty(immediate=True)
        tag_redraw_all(context)
        if not res.get("ok"):
            self.report({"WARNING"}, res.get("error", "跨缺口续接失败"))
            return {"CANCELLED"}

        if obj.mode == "EDIT":
            ref_hint = "以活动面为基准" if res.get("used_active_ref") else "已自动以起点面为基准"
            msg = f"已跨缺口续接 {res.get('mapped_faces', 0)} 个面（{ref_hint}，新切 {res.get('new_cut_edges', 0)} 条线）"
        else:
            msg = f"已跨物体续接 {res.get('aligned_objects', 0)} 个物体共 {res.get('mapped_faces', 0)} 个面"
        if res.get("warnings"):
            self.report({"WARNING"}, f"{msg} | 提示：{res['warnings'][0]}")
        else:
            self.report({"INFO"}, msg)
        return {"FINISHED"}


class TSS_OT_nudge_phase(bpy.types.Operator):
    bl_idname = "tss.nudge_phase"
    bl_label = "微调贴图相位"
    bl_description = "按贴图周期分数微调花纹起始位置（自动记住相位，支持左下角 F9 滑块精细微调）"
    bl_options = {"REGISTER", "UNDO"}

    shift_u: FloatProperty(
        name="图案横移（周期）",
        description="横向平移图案的周期比例（正数向右移动，负数向左移动）",
        default=0.0,
        min=-2.0,
        max=2.0,
        step=5,
        precision=3,
    )
    shift_v: FloatProperty(
        name="图案竖移（周期）",
        description="纵向平移图案的周期比例（正数向上移动，负数向下移动）",
        default=0.0,
        min=-2.0,
        max=2.0,
        step=5,
        precision=3,
    )

    @classmethod
    def description(cls, context, properties):
        if properties.shift_u < -1e-6:
            return "将贴图花纹向左微移 1/4 周期（可在左下角 F9 面板精细拖动）"
        if properties.shift_u > 1e-6:
            return "将贴图花纹向右微移 1/4 周期（可在左下角 F9 面板精细拖动）"
        if properties.shift_v < -1e-6:
            return "将贴图花纹向下微移 1/4 周期（可在左下角 F9 面板精细拖动）"
        if properties.shift_v > 1e-6:
            return "将贴图花纹向上微移 1/4 周期（可在左下角 F9 面板精细拖动）"
        return "按周期微调选中面的贴图相位（后续更新自动保留）"

    def execute(self, context):
        obj = evaluated_active_object(context)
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
        res = nudge_face_phase(
            obj,
            layout,
            delta_u=-self.shift_u,
            delta_v=-self.shift_v,
            reset=False,
            remainder_mode=props.remainder_mode,
            repeat_mode=props.repeat_mode,
            anchor_mode=props.anchor_mode,
            uv_layer_name=props.target_uv_layer,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.effective_uv_limit,
            sheet_layouts=sheet_layouts,
            allow_cuts=True,
        )
        mark_dirty(immediate=True)
        tag_redraw_all(context)
        if not res.get("ok"):
            self.report({"WARNING"}, res.get("error", "微调相位失败"))
            return {"CANCELLED"}
        msg = f"已微调 {res.get('mapped_faces', 0)} 个面的贴图相位"
        if res.get("warnings"):
            self.report({"WARNING"}, f"{msg} | 提示：{res['warnings'][0]}")
        else:
            self.report({"INFO"}, msg)
        return {"FINISHED"}


class TSS_OT_reset_phase(bpy.types.Operator):
    bl_idname = "tss.reset_phase"
    bl_label = "重置贴图相位"
    bl_description = "清除选中面的相位偏移与空间相位锁定，恢复默认对齐"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        obj = evaluated_active_object(context)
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
        res = nudge_face_phase(
            obj,
            layout,
            reset=True,
            remainder_mode=props.remainder_mode,
            repeat_mode=props.repeat_mode,
            anchor_mode=props.anchor_mode,
            uv_layer_name=props.target_uv_layer,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.effective_uv_limit,
            sheet_layouts=sheet_layouts,
            allow_cuts=True,
        )
        mark_dirty(immediate=True)
        tag_redraw_all(context)
        if not res.get("ok"):
            self.report({"WARNING"}, res.get("error", "重置相位失败"))
            return {"CANCELLED"}
        self.report({"INFO"}, f"已重置 {res.get('mapped_faces', 0)} 个面的贴图相位")
        return {"FINISHED"}


CLASSES = (
    TSS_OT_assign_region,
    TSS_OT_clear_region_tag,
    TSS_OT_select_by_region,
    TSS_OT_transform_orient,
    TSS_OT_align_spatial_phase,
    TSS_OT_nudge_phase,
    TSS_OT_reset_phase,
    TSS_OT_dock_map_click,
    TSS_OT_dock_map_hover,
)
