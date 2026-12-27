# -*- coding: utf-8 -*-
"""Main confirmation operator ('更新模型与UV') with live F9 Redo controls & autocut cleanup."""

import bpy
from bpy.props import BoolProperty, EnumProperty

from ..schema.rules import CROP_ITEMS, REPEAT_ITEMS, ANCHOR_ITEMS, resize_mode_from_settings
from ..core.layout_service import get_layout, build_sheet_layout_map
from ..core.slice_engine import apply_trim_sync_to_object, clear_autocuts_on_object
from ..viewport.batch_cache import mark_dirty
from ..utils.uv_compat import tag_redraw_all


class TSS_OT_apply_trim_sync(bpy.types.Operator):
    bl_idname = "tss.apply_trim_sync"
    bl_label = "更新模型与UV"
    bl_description = "按规则切线并对齐 UV；勾选“适配单块尺寸”或“适配连续尺寸”时会同步调整矩形面或共面焊接面组尺寸"
    bl_options = {"REGISTER", "UNDO"}

    remainder_mode: EnumProperty(
        name="铺不整时",
        description="长度放不下整块图案时，选择裁切或调整图案大小",
        items=CROP_ITEMS,
        default="FIT_NEAREST",
    )

    repeat_mode: EnumProperty(
        name="图案方向",
        description="控制相邻图案的方向，不改变模型尺寸",
        items=REPEAT_ITEMS,
        default="REPEAT",
    )

    anchor_mode: EnumProperty(
        name="裁切对齐基准",
        description="选择保持原尺寸时，花纹从哪一头开始对齐",
        items=ANCHOR_ITEMS,
        default="START",
    )

    selected_only: BoolProperty(
        name="仅处理当前选中面",
        description="关闭时将处理模型上所有已分配分区的面；开启时仅处理当前选中面所属的连通环带",
        default=True,
    )

    def invoke(self, context, event):
        props = context.scene.tss_settings
        self.remainder_mode = props.remainder_mode
        self.repeat_mode = props.repeat_mode
        self.anchor_mode = props.anchor_mode
        return self.execute(context)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "remainder_mode")
        if self.remainder_mode == "STRICT_CROP":
            layout.prop(self, "anchor_mode")
        layout.prop(self, "repeat_mode")
        layout.prop(self, "selected_only")

    def execute(self, context):
        obj = context.active_object
        if obj is None or obj.type != "MESH":
            self.report({"WARNING"}, "请先选中一个网格模型")
            return {"CANCELLED"}

        props = context.scene.tss_settings
        # Persist only explicitly chosen options without clobbering scene defaults on direct script calls
        if self.properties.is_property_set("remainder_mode"):
            props.remainder_mode = self.remainder_mode
        if self.properties.is_property_set("repeat_mode"):
            props.repeat_mode = self.repeat_mode
        if self.properties.is_property_set("anchor_mode") and props.anchor_mode != self.anchor_mode:
            props.anchor_mode = self.anchor_mode

        try:
            layout = get_layout(scene=context.scene)
        except ValueError as exc:
            self.report({"WARNING"}, str(exc))
            return {"CANCELLED"}
        sheet_layouts = build_sheet_layout_map(scene=context.scene)

        face_indices = None
        if not self.selected_only:
            if obj.mode == "EDIT":
                import bmesh

                bm = bmesh.from_edit_mesh(obj.data)
                face_indices = list(range(len(bm.faces)))
            else:
                face_indices = list(range(len(obj.data.polygons)))

        res = apply_trim_sync_to_object(
            obj,
            layout,
            face_indices=face_indices,
            selected_only=self.selected_only and obj.mode == "EDIT",
            confirm_pending=True,
            remainder_mode=self.remainder_mode,
            repeat_mode=self.repeat_mode,
            anchor_mode=self.anchor_mode,
            uv_layer_name=props.target_uv_layer,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.keep_uv_in_01,
            sheet_layouts=sheet_layouts,
            resize_mode=resize_mode_from_settings(props),
        )
        mark_dirty(immediate=True)
        tag_redraw_all(context)

        if not res.get("ok"):
            self.report({"WARNING"}, res.get("error", "切线匹配失败"))
            return {"CANCELLED"}

        n_resized = len(res.get("resized") or [])
        resize_part = f"适配 {n_resized} 个面尺寸，" if n_resized else ""
        msg = f"完成：{resize_part}新切 {res['new_cut_edges']} 条线，已贴齐 {res['mapped_faces']} 个面"
        if res.get("warnings"):
            self.report({"WARNING"}, f"{msg} | 提示：{res['warnings'][0]}")
        else:
            self.report({"INFO"}, msg)
        return {"FINISHED"}


class TSS_OT_clear_autocuts(bpy.types.Operator):
    bl_idname = "tss.clear_autocuts"
    bl_label = "撤回切线"
    bl_description = "一键还原插件自动加的分段切线（绝不删掉你自己手动建的布线）"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        obj = context.active_object
        if obj is None or obj.type != "MESH":
            self.report({"WARNING"}, "请先选中一个网格模型")
            return {"CANCELLED"}

        res = clear_autocuts_on_object(obj)
        mark_dirty(immediate=True)
        tag_redraw_all(context)
        if not res.get("ok"):
            self.report({"WARNING"}, res.get("error", "清除失败"))
            return {"CANCELLED"}
        self.report({"INFO"}, f"已安全还原 {res['dissolved_edges']} 条自动切线")
        return {"FINISHED"}


CLASSES = (
    TSS_OT_apply_trim_sync,
    TSS_OT_clear_autocuts,
)
