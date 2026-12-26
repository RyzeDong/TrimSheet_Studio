# -*- coding: utf-8 -*-
"""Health check operators: select stretched/out-of-bounds faces & one-click repair."""

import bpy

from ..core.layout_service import get_layout, build_sheet_layout_map
from ..core.health_checker import check_object_trim_health
from ..core.region_assign import select_faces_by_indices
from ..core.slice_engine import apply_trim_sync_to_object
from ..core.transaction import bmesh_view
from ..schema.layout_schema import get_region_by_id
from ..schema.mesh_attrs import get_bmesh_layers, ATTR_FACE_REGION_ID, ATTR_FACE_SHEET_ID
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
            keep_uv_in_01=props.keep_uv_in_01,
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
            self.report({"WARNING"}, f"已选中 {len(issues)} 个异常面，可直接点击“一键修好”")
        return {"FINISHED"}


def _has_fit_locked_density_error(obj, layout, sheet_layouts, density_errors):
    if not density_errors:
        return False
    target = set(density_errors)
    with bmesh_view(obj) as (bm, _is_edit):
        layers = get_bmesh_layers(bm)
        reg_layer = layers.get(ATTR_FACE_REGION_ID)
        if reg_layer is None:
            return False
        sheet_layer = layers.get(ATTR_FACE_SHEET_ID)
        bm.faces.ensure_lookup_table()
        for f_idx in target:
            if f_idx < 0 or f_idx >= len(bm.faces):
                continue
            f = bm.faces[f_idx]
            rid = int(f[reg_layer])
            if rid <= 0:
                continue
            sid = int(f[sheet_layer]) if sheet_layer is not None else 0
            f_lay = (sheet_layouts or {}).get(sid, layout) if sid > 0 else layout
            reg = get_region_by_id(f_lay, rid)
            if reg is not None and reg.get("tile_mode") == "FIT_LOCKED":
                return True
    return False


class TSS_OT_fix_issues(bpy.types.Operator):
    bl_idname = "tss.fix_issues"
    bl_label = "一键修好"
    bl_description = "按规则修复当前模型的异常面；勾选“适配尺寸”时单块平铺会按区块尺寸缩放独立矩形面"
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
            keep_uv_in_01=props.keep_uv_in_01,
            sheet_layouts=sheet_layouts,
        )
        if not report["ok"]:
            self.report({"WARNING"}, report["error"])
            return {"CANCELLED"}
        issues = report.get("issue_face_indices", [])
        if not issues:
            self.report({"INFO"}, "当前没有需要修复的异常面")
            return {"FINISHED"}

        res = apply_trim_sync_to_object(
            obj,
            layout,
            face_indices=issues,
            remainder_mode=props.remainder_mode,
            repeat_mode=props.repeat_mode,
            anchor_mode=props.anchor_mode,
            uv_layer_name=props.target_uv_layer,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.keep_uv_in_01,
            sheet_layouts=sheet_layouts,
            auto_resize_fit_locked=props.auto_resize_fit_locked,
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
            props.keep_uv_in_01,
            sheet_layouts,
        )
        if not after.get("healthy"):
            n_rem = len(after.get("issue_face_indices", []))
            if not props.auto_resize_fit_locked and _has_fit_locked_density_error(
                obj, layout, sheet_layouts, after.get("density_errors")
            ):
                self.report({"WARNING"}, f"复检仍有 {n_rem} 个异常面，请手动调整尺寸或勾选“适配尺寸”")
            else:
                self.report({"WARNING"}, f"复检仍有 {n_rem} 个异常面，请检查尺寸和密度")
            return {"FINISHED"}
        self.report({"INFO"}, f"已自动修复 {res['mapped_faces']} 个面（重切 {res['new_cut_edges']} 条线）")
        return {"FINISHED"}


CLASSES = (
    TSS_OT_select_issues,
    TSS_OT_fix_issues,
)
