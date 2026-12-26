# -*- coding: utf-8 -*-
"""
Multi-Trim-Sheet Management & Settings Dialog Operators:
- Cycle prev/next Trim Sheet group
- Import a real Trim texture image from disk as a new group (auto-loads sidecar .trim.json & material)
- Create a brand-new named blockout test sheet group (never overwrites existing groups)
- Eyedropper: switch directly to the Trim Sheet & region assigned to the currently selected 3D face
- Settings popup dialog housing all infrequently changed toggles (keeps main panel ultra-clean!)
"""

import bpy
from bpy.props import EnumProperty, IntProperty, StringProperty
from bpy_extras.io_utils import ImportHelper

from ..core.layout_service import (
    list_trim_sheet_images,
    get_active_trim_image,
    find_image_by_sheet_id,
    create_new_trim_sheet_group,
    import_trim_sheet_image_group,
)
from ..core.region_assign import pick_sheet_and_region_from_selection
from ..properties import sync_edit_props_from_active
from ..viewport.batch_cache import mark_dirty
from ..utils.uv_compat import tag_redraw_all


def _sync_uv_editors_image(context, img):
    if img is None or context is None or not getattr(context, "window_manager", None):
        return
    for win in context.window_manager.windows:
        for area in win.screen.areas:
            if area.type == "IMAGE_EDITOR" and area.spaces.active:
                area.spaces.active.image = img


class TSS_OT_cycle_sheet(bpy.types.Operator):
    bl_idname = "tss.cycle_sheet"
    bl_label = "切换 Trim 图组"
    bl_description = "在多组 Trim 贴图之间快速翻页切换"
    bl_options = {"REGISTER"}

    step: IntProperty(name="步进", default=1)

    @classmethod
    def description(cls, context, properties):
        if properties.step < 0:
            return "切换到上一组 Trim 贴图"
        return "切换到下一组 Trim 贴图"

    def execute(self, context):
        sheets = list_trim_sheet_images(context.scene)
        if len(sheets) <= 1:
            self.report({"INFO"}, "当前只有 1 组 Trim 贴图，可点击「+」导入或新建更多图组")
            return {"FINISHED"}

        cur = get_active_trim_image(context.scene)
        idx = sheets.index(cur) if cur in sheets else 0
        new_idx = (idx + int(self.step)) % len(sheets)
        target = sheets[new_idx]

        props = context.scene.tss_settings
        props.active_image = target
        sync_edit_props_from_active(context.scene)
        _sync_uv_editors_image(context, target)
        mark_dirty(immediate=True)
        tag_redraw_all(context)
        self.report({"INFO"}, f"已切换至 Trim 图组 ({new_idx + 1}/{len(sheets)})：{target.name}")
        return {"FINISHED"}


class TSS_OT_add_sheet_menu(bpy.types.Operator):
    bl_idname = "tss.add_sheet_menu"
    bl_label = "新增 Trim 图组"
    bl_description = "从硬盘导入正式 Trim 贴图，或新建一组独立的规划测试图"
    bl_options = {"REGISTER"}

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=280)

    def draw(self, context):
        ui = self.layout
        ui.label(text="请选择添加方式：", icon="IMAGE_DATA")
        row1 = ui.row()
        row1.scale_y = 1.4
        row1.operator("tss.import_sheet_image", text="从硬盘导入正式 Trim 贴图", icon="FILE_IMAGE")
        row2 = ui.row()
        row2.scale_y = 1.4
        row2.operator("tss.new_test_sheet", text="新建一组规划测试图", icon="TEXTURE")

    def execute(self, context):
        return {"FINISHED"}


class TSS_OT_import_sheet_image(bpy.types.Operator, ImportHelper):
    bl_idname = "tss.import_sheet_image"
    bl_label = "导入正式 Trim 贴图"
    bl_description = "从磁盘导入一张 Trim 贴图作为独立图组（自动创建材质球，如存在同名 .trim.json 自动加载）"
    bl_options = {"REGISTER", "UNDO"}

    filter_glob: StringProperty(
        default="*.png;*.tga;*.jpg;*.jpeg;*.exr;*.tif;*.tiff;*.bmp;*.webp",
        options={"HIDDEN"},
    )
    preset_choice: EnumProperty(
        name="初始分区模板",
        description="若同目录没有现成的 .trim.json 配置文件，则以此模板初始化分区",
        items=[
            ("ULTIMATE_TRIM", "经典全能条带模板", "Insomniac 风格条带 + 独立面板"),
            ("MIXED_TEST_BLOCKS", "标准混合区块模板", "0.5m / 1.0m / 0.25m 区块 + 双向格栅"),
            ("SIMPLE_ARCH", "精简建筑 4 分区", "墙体 + 踢脚线 + 腰线 + 屋檐"),
        ],
        default="ULTIMATE_TRIM",
    )

    def execute(self, context):
        res = import_trim_sheet_image_group(self.filepath, preset_key=self.preset_choice, scene=context.scene)
        if not res.get("ok"):
            self.report({"ERROR"}, res.get("error", "导入失败"))
            return {"CANCELLED"}
        img = res["image"]
        sync_edit_props_from_active(context.scene)
        _sync_uv_editors_image(context, img)
        mark_dirty(immediate=True)
        tag_redraw_all(context)
        self.report({"INFO"}, f"已导入 Trim 图组：{img.name}（材质 {res['material'].name}）")
        return {"FINISHED"}


class TSS_OT_new_test_sheet(bpy.types.Operator):
    bl_idname = "tss.new_test_sheet"
    bl_label = "新建测试图组"
    bl_description = "新建一组独立命名的测试 Trim 贴图与材质（不会覆盖你之前的图组）"
    bl_options = {"REGISTER", "UNDO"}

    sheet_name: StringProperty(name="图组名称", default="Trim_石材")
    preset_choice: EnumProperty(
        name="布局模板",
        items=[
            ("ULTIMATE_TRIM", "经典全能条带模板", "底部大中小条带 + 顶部独立面板与砖块"),
            ("MIXED_TEST_BLOCKS", "标准混合测试模板", "含 0.5m / 1.0m / 0.25m 局部区块与双向格栅"),
            ("SIMPLE_ARCH", "精简建筑 4 分区", "墙体 + 踢脚线 + 腰线 + 屋檐"),
        ],
        default="ULTIMATE_TRIM",
    )

    def invoke(self, context, event):
        n = len(list_trim_sheet_images(context.scene)) + 1
        self.sheet_name = f"Trim_图组_{n:02d}"
        return context.window_manager.invoke_props_dialog(self, width=300)

    def execute(self, context):
        props = context.scene.tss_settings
        res = create_new_trim_sheet_group(
            name=self.sheet_name,
            preset_key=self.preset_choice,
            texel_density=float(props.texel_density),
            scene=context.scene,
        )
        if not res.get("ok"):
            self.report({"ERROR"}, "创建测试图组失败")
            return {"CANCELLED"}
        img = res["image"]
        sync_edit_props_from_active(context.scene)
        _sync_uv_editors_image(context, img)
        mark_dirty(immediate=True)
        tag_redraw_all(context)
        self.report({"INFO"}, f"已新建 Trim 图组：{img.name}")
        return {"FINISHED"}


class TSS_OT_pick_sheet_from_face(bpy.types.Operator):
    bl_idname = "tss.pick_sheet_from_face"
    bl_label = "吸取选中面的 Trim 图组"
    bl_description = "吸管：识别当前选中面用的哪组 Trim 贴图并立刻切换过去"
    bl_options = {"REGISTER"}

    def execute(self, context):
        obj = context.active_object
        res = pick_sheet_and_region_from_selection(obj)
        if not res.get("ok"):
            self.report({"WARNING"}, res.get("error", "吸取失败"))
            return {"CANCELLED"}

        sid = int(res["sheet_id"])
        rid = int(res["region_id"])
        props = context.scene.tss_settings
        img = find_image_by_sheet_id(sid, context.scene)
        if img is not None:
            props.active_image = img
            _sync_uv_editors_image(context, img)
        props.active_region_id = rid
        sync_edit_props_from_active(context.scene)
        mark_dirty(immediate=True)
        tag_redraw_all(context)
        sheet_label = img.name if img is not None else "当前图组"
        self.report({"INFO"}, f"已切换到：{sheet_label} -> 分区 #{rid}")
        return {"FINISHED"}


class TSS_OT_cycle_ruler_unit(bpy.types.Operator):
    bl_idname = "tss.cycle_ruler_unit"
    bl_label = "切换标尺单位"
    bl_description = "在 米(m) / 厘米(cm) / 像素(px) 之间切换分块图长度标尺的显示单位"
    bl_options = {"INTERNAL"}

    def execute(self, context):
        props = context.scene.tss_settings
        order = ("M", "CM", "PX")
        cur = props.ruler_unit if props.ruler_unit in order else "M"
        nxt = order[(order.index(cur) + 1) % len(order)]
        props.ruler_unit = nxt
        tag_redraw_all(context)
        return {"FINISHED"}


class TSS_OT_open_settings(bpy.types.Operator):
    bl_idname = "tss.open_settings"
    bl_label = "Trim 贴图设置"
    bl_description = "打开设置：调整贴图标准(px/m)、自动赋材质、象限切线、比例模式与容差等"
    bl_options = {"REGISTER"}

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=340)

    def draw(self, context):
        ui = self.layout
        props = context.scene.tss_settings

        # 1. Texel Density & UV Target
        box_std = ui.box()
        box_std.label(text="贴图标准与通道", icon="IMAGE_DATA")
        box_std.prop(props, "td_preset", text="像素标准")
        if props.td_preset == "CUSTOM":
            box_std.prop(props, "texel_density", text="像素/米")
        box_std.prop(props, "target_uv_layer", text="目标 UV 层")

        # 2. Automation & Slicing Defaults (normally kept ON!)
        box_auto = ui.box()
        box_auto.label(text="默认自动规则（建议保持开启）", icon="PREFERENCES")
        box_auto.prop(props, "auto_assign_material", text="分块时自动赋对应材质球")
        box_auto.prop(props, "keep_uv_in_01", text="限制 UV 在 0–1 第一象限（全宽也切线）")
        box_auto.prop(props, "strip_scale_mode", text="比例模式")
        box_auto.prop(props, "remainder_mode", text="铺不整时")
        box_auto.prop(props, "repeat_mode", text="图案方向")

        # 3. Viewport Visuals & Health Diagnostics
        box_vis = ui.box()
        box_vis.label(text="视图显示与健康提醒", icon="HIDE_OFF")
        box_vis.prop(props, "show_docked_map", text="在插件最下方固定显示分区图")
        if props.show_docked_map:
            row_r = box_vis.row(align=True)
            row_r.prop(props, "show_dock_ruler", text="显示长度标尺")
            if props.show_dock_ruler:
                row_r.prop(props, "ruler_unit", text="")
        box_vis.prop(props, "id_opacity", text="彩色分区透明度", slider=True)
        row_h = box_vis.row(align=True)
        row_h.prop(props, "show_health_overlay", text="异常面标红提醒")
        row_h.prop(props, "drift_tolerance", text="容差")

        # 4. Utility actions
        box_util = ui.box()
        box_util.label(text="快捷工具", icon="TOOL_SETTINGS")
        row_u = box_util.row(align=True)
        row_u.operator("tss.generate_blockout", text="更新当前测试图", icon="TEXTURE")
        row_u.operator("tss.reflow_scene_uv", text="按当前分区刷新模型", icon="FILE_REFRESH")

    def execute(self, context):
        mark_dirty(immediate=True)
        tag_redraw_all(context)
        return {"FINISHED"}


CLASSES = (
    TSS_OT_cycle_sheet,
    TSS_OT_add_sheet_menu,
    TSS_OT_import_sheet_image,
    TSS_OT_new_test_sheet,
    TSS_OT_pick_sheet_from_face,
    TSS_OT_cycle_ruler_unit,
    TSS_OT_open_settings,
)
