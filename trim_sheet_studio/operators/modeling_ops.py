# -*- coding: utf-8 -*-
"""Blender operators for Trim-aware quick modeling: door/window frame generator, Trim bevel, snap rotate & safe mirror."""

import bpy
from bpy.props import BoolProperty, EnumProperty, FloatProperty, IntProperty

from ..core.layout_service import get_layout
from ..core.trim_modeling import (
    bevel_trim_edges,
    create_trim_frame_object,
    mirror_trim_object,
    snap_rotate_trim_object,
)
from ..utils.uv_compat import tag_redraw_all
from ..viewport.batch_cache import mark_dirty


class TSS_OT_create_trim_frame(bpy.types.Operator):
    bl_idname = "tss.create_trim_frame"
    bl_label = "生成门窗框"
    bl_description = "按当前选中的 Trim 区块与尺寸快速生成 3D 门框/窗框（自动赋材质、方向与成品 UV）"
    bl_options = {"REGISTER", "UNDO"}

    frame_type: EnumProperty(
        name="框体类型",
        items=[
            ("DOOR_3", "3 边门框 (U 形)", "左右立柱 + 顶部横梁，底部敞开"),
            ("WINDOW_4", "4 边窗框 (口字)", "上下横梁 + 左右立柱四边闭合"),
        ],
        default="DOOR_3",
    )
    corner_style: EnumProperty(
        name="转角方式",
        items=[
            ("BUTT_JOINT", "正交对接（推荐）", "顽皮狗式四四方方矩形拼接，全纯矩形零斜角拉伸"),
            ("MITER_45", "45° 斜接拼角", "45° 梯形对角拼接（适合细框与画框）"),
        ],
        default="BUTT_JOINT",
    )
    width_m: FloatProperty(
        name="总宽",
        default=1.20,
        min=0.15,
        max=20.0,
        subtype="DISTANCE",
        unit="LENGTH",
    )
    height_m: FloatProperty(
        name="总高",
        default=2.20,
        min=0.15,
        max=20.0,
        subtype="DISTANCE",
        unit="LENGTH",
    )
    depth_m: FloatProperty(
        name="厚度",
        default=0.25,
        min=0.02,
        max=5.0,
        subtype="DISTANCE",
        unit="LENGTH",
    )
    snap_bar_width: BoolProperty(
        name="带宽吸附区块",
        description="自动采用当前选中 Trim 区块的物理带宽作为边框宽度",
        default=True,
    )
    bar_width_m: FloatProperty(
        name="边框宽",
        default=0.25,
        min=0.02,
        max=2.0,
        subtype="DISTANCE",
        unit="LENGTH",
    )
    mullion_v: IntProperty(name="竖梃数", default=0, min=0, max=4)
    mullion_h: IntProperty(name="横梃数", default=0, min=0, max=4)
    pivot: EnumProperty(
        name="原点位置",
        items=[
            ("BOTTOM_LEFT", "左下角", "物体原点落在左下前角（与模块化防漂移对齐一致）"),
            ("BOTTOM_CENTER", "底边居中", "物体原点落在底边前中点"),
        ],
        default="BOTTOM_LEFT",
    )
    region_id: IntProperty(name="主区块 ID", default=0, min=0)
    side_region_id: IntProperty(
        name="进深侧面区块 ID",
        description="为 0 时侧面与主区块一致；指定区块 ID 时将进深侧面单独分配到该窄带（适合浅窗框零拉伸）",
        default=0,
        min=0,
    )

    def execute(self, context):
        props = context.scene.tss_settings
        try:
            layout = get_layout(scene=context.scene)
        except ValueError as exc:
            self.report({"WARNING"}, str(exc))
            return {"CANCELLED"}

        rid = int(self.region_id) if int(self.region_id) > 0 else int(props.active_region_id)
        res = create_trim_frame_object(
            context,
            layout,
            region_id=rid,
            side_region_id=int(self.side_region_id),
            frame_type=self.frame_type,
            corner_style=self.corner_style,
            width_m=self.width_m,
            height_m=self.height_m,
            depth_m=self.depth_m,
            bar_width_m=self.bar_width_m,
            snap_bar_width=self.snap_bar_width,
            mullion_v=self.mullion_v,
            mullion_h=self.mullion_h,
            pivot=self.pivot,
            image=props.active_image,
            uv_layer_name=props.target_uv_layer,
            remainder_mode="STRICT_CROP",
            repeat_mode=props.repeat_mode,
            anchor_mode=props.anchor_mode,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.keep_uv_in_01,
            auto_assign_material=props.auto_assign_material,
        )
        if not res.get("ok"):
            self.report({"WARNING"}, res.get("error", "生成门窗框失败"))
            return {"CANCELLED"}

        mark_dirty(immediate=True)
        tag_redraw_all(context)
        style_txt = "正交对接" if self.corner_style == "BUTT_JOINT" else "45°斜接"
        kind_txt = "窗框" if self.frame_type == "WINDOW_4" else "门框"
        side_part = (
            f"，侧面分区 #{res['side_region_id']}"
            if res.get("side_region_id") and res["side_region_id"] != res["region_id"]
            else ""
        )
        self.report(
            {"INFO"},
            f"已生成{kind_txt} {res['object_name']}（{style_txt}，带宽 {res['bar_width_m']*100:g}cm，分区 #{res['region_id']}{side_part}）",
        )
        return {"FINISHED"}


class TSS_OT_trim_bevel(bpy.types.Operator):
    bl_idname = "tss.trim_bevel"
    bl_label = "Trim 倒角"
    bl_description = "在编辑模式下对选中边执行世界空间精确倒角：宽度可自动吸附当前区块带宽，新倒角面自动赋该区块与 UV，不污染原相邻面"
    bl_options = {"REGISTER", "UNDO"}

    snap_to_region_width: BoolProperty(
        name="宽度吸附区块",
        description="按当前选中 Trim 区块的物理带宽作为倒角面真实世界宽度",
        default=True,
    )
    width_m: FloatProperty(
        name="倒角宽度",
        default=0.05,
        min=0.002,
        max=1.0,
        subtype="DISTANCE",
        unit="LENGTH",
    )
    segments: IntProperty(name="段数", default=1, min=1, max=8)
    clamp_overlap: BoolProperty(name="防重叠夹紧", default=True)
    region_id: IntProperty(name="倒角区块 ID", default=0, min=0)

    def execute(self, context):
        obj = context.active_object
        props = context.scene.tss_settings
        try:
            layout = get_layout(scene=context.scene)
        except ValueError as exc:
            self.report({"WARNING"}, str(exc))
            return {"CANCELLED"}

        rid = int(self.region_id) if int(self.region_id) > 0 else int(props.active_region_id)
        res = bevel_trim_edges(
            obj,
            layout,
            region_id=rid,
            width_m=self.width_m,
            snap_to_region_width=self.snap_to_region_width,
            segments=self.segments,
            clamp_overlap=self.clamp_overlap,
            image=props.active_image,
            uv_layer_name=props.target_uv_layer,
            remainder_mode="STRICT_CROP",
            repeat_mode=props.repeat_mode,
            anchor_mode=props.anchor_mode,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.keep_uv_in_01,
            auto_assign_material=props.auto_assign_material,
        )
        if not res.get("ok"):
            self.report({"WARNING"}, res.get("error", "Trim 倒角失败"))
            return {"CANCELLED"}

        mark_dirty(immediate=True)
        tag_redraw_all(context)
        if res.get("clamped"):
            lo, hi = res.get("actual_width_range_m", [res["width_m"], res["width_m"]])
            self.report(
                {"WARNING"},
                f"已完成 Trim 倒角：新增 {res['bevel_faces']} 面（目标 {res['width_m']*100:g}cm，受相邻几何限制已夹紧至 {lo*100:g}~{hi*100:g}cm，分区 #{res['region_id']}）",
            )
        else:
            self.report(
                {"INFO"},
                f"已完成 Trim 倒角：新增 {res['bevel_faces']} 个面（宽 {res['width_m']*100:g}cm，分区 #{res['region_id']}）",
            )
        return {"FINISHED"}


class TSS_OT_snap_rotate(bpy.types.Operator):
    bl_idname = "tss.snap_rotate"
    bl_label = "步进对齐旋转"
    bl_description = "围绕物体原点按精确步进角度旋转模型或选中几何体，消除浮点角度漂移并保持原点对齐"
    bl_options = {"REGISTER", "UNDO"}

    axis: EnumProperty(
        name="旋转轴",
        items=[("Z", "Z 轴", ""), ("X", "X 轴", ""), ("Y", "Y 轴", "")],
        default="Z",
    )
    angle_deg: FloatProperty(name="角度", default=90.0, min=-360.0, max=360.0)

    @classmethod
    def description(cls, context, properties):
        sign = "+" if properties.angle_deg >= 0 else ""
        return f"围绕物体原点沿 {properties.axis} 轴旋转 {sign}{properties.angle_deg:g}°（保持原点不漂移、无浮点误差）"

    def execute(self, context):
        obj = context.active_object
        props = context.scene.tss_settings
        try:
            layout = get_layout(scene=context.scene)
        except ValueError:
            layout = None

        res = snap_rotate_trim_object(
            obj,
            axis=self.axis,
            angle_deg=self.angle_deg,
            layout=layout,
            uv_layer_name=props.target_uv_layer,
            remainder_mode=props.remainder_mode,
            repeat_mode=props.repeat_mode,
            anchor_mode=props.anchor_mode,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.keep_uv_in_01,
        )
        if not res.get("ok"):
            self.report({"WARNING"}, res.get("error", "旋转失败"))
            return {"CANCELLED"}

        context.view_layer.update()
        mark_dirty(immediate=True)
        tag_redraw_all(context)
        sign = "+" if self.angle_deg >= 0 else ""
        self.report({"INFO"}, f"已沿 {res['axis']} 轴旋转 {sign}{self.angle_deg:g}°")
        return {"FINISHED"}


class TSS_OT_mirror_trim(bpy.types.Operator):
    bl_idname = "tss.mirror_trim"
    bl_label = "安全镜像"
    bl_description = "围绕物体原点沿指定轴安全镜像网格（保持正缩放、自动修正外法线并同步刷新 Trim UV）"
    bl_options = {"REGISTER", "UNDO"}

    axis: EnumProperty(
        name="镜像轴",
        items=[("X", "X 轴", ""), ("Y", "Y 轴", ""), ("Z", "Z 轴", "")],
        default="X",
    )

    @classmethod
    def description(cls, context, properties):
        return f"围绕物体原点沿 {properties.axis} 轴安全镜像（保持正缩放、自动翻转法线朝外并刷新 Trim UV）"

    def execute(self, context):
        obj = context.active_object
        props = context.scene.tss_settings
        try:
            layout = get_layout(scene=context.scene)
        except ValueError:
            layout = None

        res = mirror_trim_object(
            obj,
            axis=self.axis,
            layout=layout,
            uv_layer_name=props.target_uv_layer,
            remainder_mode=props.remainder_mode,
            repeat_mode=props.repeat_mode,
            anchor_mode=props.anchor_mode,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.keep_uv_in_01,
        )
        if not res.get("ok"):
            self.report({"WARNING"}, res.get("error", "镜像失败"))
            return {"CANCELLED"}

        context.view_layer.update()
        mark_dirty(immediate=True)
        tag_redraw_all(context)
        self.report({"INFO"}, f"已沿 {res['axis']} 轴安全镜像 {res['mirrored_faces']} 个面（法线与 UV 已校正）")
        return {"FINISHED"}


CLASSES = (
    TSS_OT_create_trim_frame,
    TSS_OT_trim_bevel,
    TSS_OT_snap_rotate,
    TSS_OT_mirror_trim,
)
