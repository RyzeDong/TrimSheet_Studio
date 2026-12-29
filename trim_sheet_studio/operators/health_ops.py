# -*- coding: utf-8 -*-
"""Health check operators: select stretched/out-of-bounds faces & one-click repair."""

import bpy

from ..core.layout_service import get_layout, build_sheet_layout_map
from ..core.health_checker import check_object_trim_health
from ..core.region_assign import select_faces_by_indices
from ..core.slice_engine import apply_trim_sync_to_object
from ..schema.rules import resize_mode_from_settings
from ..viewport.batch_cache import mark_dirty, get_cached_health_report
from ..utils.uv_compat import tag_redraw_all


class TSS_OT_select_issues(bpy.types.Operator):
    bl_idname = "tss.select_issues"
    bl_label = "选中异常面"
    bl_description = "立即在编辑模式下选中所有出现贴图拉伸、越界或 UV 压扁的面"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        obj = context.active_object
        if obj is None or obj.type != "MESH":
            self.report({"WARNING"}, "请先选中一个网格模型")
            return {"CANCELLED"}

        if obj.mode != "EDIT":
            if not obj.visible_get() or obj.data.library:
                self.report({"WARNING"}, "目标模型不可见或为只读链接对象，无法进入编辑模式")
                return {"CANCELLED"}
            bpy.ops.object.mode_set(mode="EDIT")

        props = context.scene.tss_settings
        try:
            layout = get_layout(scene=context.scene)
        except ValueError as exc:
            self.report({"WARNING"}, str(exc))
            return {"CANCELLED"}
        sheet_layouts = build_sheet_layout_map(scene=context.scene)
        report = check_object_trim_health(
            obj,
            layout,
            tolerance=float(props.drift_tolerance) / 100.0,
            uv_layer_name=props.target_uv_layer,
            keep_uv_in_01=props.effective_uv_limit,
            sheet_layouts=sheet_layouts,
        )
        if not report["ok"]:
            self.report({"WARNING"}, report["error"])
            return {"CANCELLED"}
        issues = report.get("issue_face_indices", [])

        sel_res = select_faces_by_indices(obj, issues)
        if not sel_res.get("ok"):
            self.report({"WARNING"}, sel_res.get("error", "选中异常面失败"))
            return {"CANCELLED"}

        mark_dirty(immediate=True)
        tag_redraw_all(context)

        if not issues:
            self.report({"INFO"}, "太棒了，当前模型没有任何异常面")
        else:
            sel_cnt = int(sel_res.get("selected_faces", 0))
            hid_cnt = int(sel_res.get("hidden_faces", 0))
            if hid_cnt > 0:
                self.report(
                    {"WARNING"},
                    f"检测到 {len(issues)} 个异常面，已选中 {sel_cnt} 个可见面（另有 {hid_cnt} 个已隐藏，请先 Alt+H 显示后再重选）",
                )
            elif sel_res.get("mismatch"):
                self.report(
                    {"WARNING"},
                    f"检测到 {len(issues)} 个异常面，但实际选中 {sel_cnt} 个面，请先核对选区再批量换带",
                )
            else:
                self.report({"WARNING"}, f"已精确选中 {sel_cnt} 个异常面，可直接点击“一键修好”或分配合适区块")
        return {"FINISHED"}


class TSS_OT_fix_issues(bpy.types.Operator):
    bl_idname = "tss.fix_issues"
    bl_label = "一键修好"
    bl_description = "按规则修复当前模型的异常面；勾选“适配单块尺寸”或“适配连续尺寸”时会同步调整矩形面或共面焊接面组尺寸"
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
        report = check_object_trim_health(
            obj,
            layout,
            tolerance=float(props.drift_tolerance) / 100.0,
            uv_layer_name=props.target_uv_layer,
            keep_uv_in_01=props.effective_uv_limit,
            sheet_layouts=sheet_layouts,
        )
        if not report["ok"]:
            self.report({"WARNING"}, report["error"])
            return {"CANCELLED"}
        issues = report.get("issue_face_indices", [])
        if not issues:
            self.report({"INFO"}, "当前没有需要修复的异常面")
            return {"FINISHED"}

        if report.get("rim_hints") and issues == report["rim_width_only"]:
            # Recutting an already correct longitudinal repeat cannot fix a
            # cross-strip density mismatch. Avoid touching the cap topology.
            self.report({"WARNING"}, report["rim_hints"][0] + "。请选中侧壁后更换区块")
            return {"CANCELLED"}
        resize_mode = resize_mode_from_settings(props)
        from .sync_ops import _default_frame_remainder_mode

        eff_rem = (
            _default_frame_remainder_mode(obj, props.remainder_mode)
            if props.remainder_mode == "FIT_NEAREST"
            else props.remainder_mode
        )
        res = apply_trim_sync_to_object(
            obj,
            layout,
            face_indices=issues,
            remainder_mode=eff_rem,
            repeat_mode=props.repeat_mode,
            anchor_mode=props.anchor_mode,
            uv_layer_name=props.target_uv_layer,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.effective_uv_limit,
            sheet_layouts=sheet_layouts,
            resize_mode=resize_mode,
        )
        mark_dirty(immediate=True)
        tag_redraw_all(context)
        if not res.get("ok"):
            self.report({"WARNING"}, res.get("error", "修复失败"))
            return {"CANCELLED"}
        # Reuse the freshly rebuilt health report from mark_dirty(immediate=True) when available
        after = get_cached_health_report(obj) or check_object_trim_health(
            obj,
            layout,
            float(props.drift_tolerance) / 100.0,
            props.target_uv_layer,
            props.effective_uv_limit,
            sheet_layouts,
        )
        if not after.get("healthy"):
            n_rem = len(after.get("issue_face_indices", []))
            if after.get("rim_hints"):
                self.report({"WARNING"}, after["rim_hints"][0] + "。请选中侧壁后更换区块")
            elif res.get("resize_skipped") and res.get("warnings"):
                self.report({"WARNING"}, f"复检仍有 {n_rem} 个异常面（{res['warnings'][0]}）")
            elif resize_mode == "NONE" and after.get("density_errors"):
                self.report(
                    {"WARNING"},
                    f"复检仍有 {n_rem} 个异常面，请手动调整尺寸，或勾选“适配单块尺寸”/“适配连续尺寸”",
                )
            else:
                self.report({"WARNING"}, f"复检仍有 {n_rem} 个异常面，请检查尺寸和密度")
            return {"FINISHED"}
        msg = f"已自动修复 {res['mapped_faces']} 个面（重切 {res['new_cut_edges']} 条线）"
        if res.get("warnings"):
            self.report({"WARNING"}, f"{msg} | 提示：{res['warnings'][0]}")
        else:
            self.report({"INFO"}, msg)
        return {"FINISHED"}


CLASSES = (
    TSS_OT_select_issues,
    TSS_OT_fix_issues,
)
