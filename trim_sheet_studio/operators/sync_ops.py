# -*- coding: utf-8 -*-
"""Main confirmation operator ('确认切线并贴齐 UV') with live F9 Redo controls & autocut cleanup."""

import bpy
from ..schema.rules import CROP_ITEMS, REPEAT_ITEMS
from bpy.props import BoolProperty, EnumProperty

from ..core.layout_service import get_layout, build_sheet_layout_map
from ..core.slice_engine import apply_trim_sync_to_object, clear_autocuts_on_object
from ..viewport.batch_cache import mark_dirty
from ..utils.uv_compat import tag_redraw_all


class TSS_OT_apply_trim_sync(bpy.types.Operator):
    bl_idname = "tss.apply_trim_sync"
    bl_label = "更新模型与UV"
    bl_description = "单块平铺会按区块尺寸缩放独立矩形面，连续平铺会按需切线并更新 UV"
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
        items=[
            ("START", "从起点对齐", "起点花纹完整，零头留在末端"),
            ("CENTER", "居中对齐", "中间完整周期居中，零头均分在两头"),
            ("END", "从终点对齐", "终点花纹完整，零头留在起点"),
        ],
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
        # Persist user's latest choice back to scene defaults for consistent preview
        props.remainder_mode = self.remainder_mode
        props.repeat_mode = self.repeat_mode
        props.anchor_mode = self.anchor_mode

        layout = get_layout(scene=context.scene)
        sheet_layouts = build_sheet_layout_map(scene=context.scene)
        face_indices = None
        if not self.selected_only:
            face_indices = list(range(len(obj.data.polygons))) if obj.mode != "EDIT" else None
            if obj.mode == "EDIT":
                import bmesh
                bm = bmesh.from_edit_mesh(obj.data)
                bm.faces.ensure_lookup_table()
                face_indices = [f.index for f in bm.faces]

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
        )
        mark_dirty(immediate=True)
        tag_redraw_all(context)

        if not res.get("ok"):
            self.report({"WARNING"}, res.get("error", "切线匹配失败"))
            return {"CANCELLED"}

        msg = f"完成：新切 {res['new_cut_edges']} 条线，已贴齐 {res['mapped_faces']} 个面"
        if res.get("non_quad_skipped", 0) > 0:
            msg += f"（跳过 {res['non_quad_skipped']} 个非四边面切线）"
        if res.get("no_cut_hint"):
            self.report({"INFO"}, f"{msg} | {res['no_cut_hint']}")
        elif res.get("warnings"):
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
