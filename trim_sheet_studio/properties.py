# -*- coding: utf-8 -*-
"""Scene-level properties for Trim Sheet Studio (including live side-panel region editor)."""

import bpy
from .schema.rules import CROP_ITEMS, REPEAT_ITEMS
from bpy.props import (
    BoolProperty,
    EnumProperty,
    FloatProperty,
    FloatVectorProperty,
    IntProperty,
    PointerProperty,
    StringProperty,
)

from .core.layout_service import get_layout, save_layout, update_region, list_trim_sheet_images
from .schema.layout_schema import get_region_by_id
from .utils.uv_compat import tag_redraw_all

# Re-entrancy guard when syncing active region values into side-panel edit properties
_SYNCING_EDIT_PROPS = False
_SYNCING_SHEET_ENUM = False
# Hold enum items reference in module scope to prevent Blender dynamic EnumProperty GC corruption!
_SHEET_ENUM_ITEMS_CACHE = [("__NONE__", "未创建图组（点右侧 +）", "点击右侧 + 导入贴图或新建测试图")]


def _get_sheet_enum_items(self, context):
    global _SHEET_ENUM_ITEMS_CACHE
    sc = getattr(context, "scene", None) if context else None
    sheets = list_trim_sheet_images(sc)
    if not sheets:
        _SHEET_ENUM_ITEMS_CACHE = [("__NONE__", "未创建图组（点右侧 +）", "点击右侧 + 导入贴图或新建测试图")]
        return _SHEET_ENUM_ITEMS_CACHE
    items = []
    for idx, img in enumerate(sheets):
        w, h = (int(img.size[0]), int(img.size[1])) if (img.size[0] > 0 and img.size[1] > 0) else (2048, 2048)
        items.append((img.name, f"{idx + 1}. {img.name}", f"切换到 {img.name} ({w}×{h})"))
    _SHEET_ENUM_ITEMS_CACHE = items
    return _SHEET_ENUM_ITEMS_CACHE


def _on_sheet_enum_update(self, context):
    global _SYNCING_SHEET_ENUM
    if _SYNCING_SHEET_ENUM or not context or not context.scene:
        return
    val = self.active_sheet_enum
    if not val or val == "__NONE__":
        return
    img = bpy.data.images.get(val)
    if img is not None and self.active_image != img:
        _SYNCING_SHEET_ENUM = True
        try:
            self.active_image = img
        finally:
            _SYNCING_SHEET_ENUM = False
        # Sync open UV Editors cleanly
        wm = getattr(context, "window_manager", None)
        if wm:
            for win in wm.windows:
                for area in win.screen.areas:
                    if area.type == "IMAGE_EDITOR" and area.spaces.active:
                        area.spaces.active.image = img
        sync_edit_props_from_active(context.scene)
        from .viewport.batch_cache import mark_dirty
        mark_dirty(immediate=True)
        tag_redraw_all(context)


def sync_edit_props_from_active(scene):
    """Copy active region's current fields into side-panel live edit properties (safe from operators/updates)."""
    global _SYNCING_EDIT_PROPS
    if scene is None or not hasattr(scene, "tss_settings"):
        return
    props = scene.tss_settings
    layout = get_layout(scene=scene)
    reg = get_region_by_id(layout, int(props.active_region_id))
    if reg is None:
        return

    res_w, res_h = layout["resolution"]
    u0, v0, u1, v1 = reg["rect_uv"]

    _SYNCING_EDIT_PROPS = True
    try:
        props.edit_name = reg["name"]
        props.edit_color = tuple(reg["color"][:3])
        props.edit_tile_mode = reg.get("tile_mode", "TILE_U")
        props.edit_padding_px = int(reg.get("padding_px", 2))
        props.edit_x_px = int(round(u0 * res_w))
        props.edit_y_px = int(round(v0 * res_h))
        props.edit_w_px = max(8, int(round((u1 - u0) * res_w)))
        props.edit_h_px = max(8, int(round((v1 - v0) * res_h)))
    finally:
        _SYNCING_EDIT_PROPS = False


def _field_update(field):
    # A name change must not quantize the UV rectangle to integer pixels.
    def update(self, context):
        _on_edit_prop_update(self, context, field)
    return update


def _on_edit_prop_update(self, context, field):
    """Live-apply side-panel edits straight to the active region and redraw UV canvas immediately."""
    if _SYNCING_EDIT_PROPS or context is None or context.scene is None:
        return
    scene = context.scene
    rid = int(self.active_region_id)
    if rid <= 0:
        return
    layout = get_layout(scene=scene)
    reg = get_region_by_id(layout, rid)
    if reg is None:
        return

    res_w, res_h = layout["resolution"]
    u0 = max(0.0, min(1.0, self.edit_x_px / float(res_w)))
    v0 = max(0.0, min(1.0, self.edit_y_px / float(res_h)))
    u1 = max(u0 + 0.004, min(1.0, (self.edit_x_px + self.edit_w_px) / float(res_w)))
    v1 = max(v0 + 0.004, min(1.0, (self.edit_y_px + self.edit_h_px) / float(res_h)))

    fields = {
        "name": self.edit_name,
        "color": [*self.edit_color[:3], reg["color"][3]],
        "rect_uv": [u0, v0, u1, v1],
        "padding_px": int(self.edit_padding_px),
        "tile_mode": self.edit_tile_mode,
    }
    if field == "tile_mode" and self.active_image:
        from .core.policy import apply_rules
        try:
            apply_rules(self.active_image, rid, {"role":self.edit_tile_mode}, manual=True)
        except ValueError as exc:
            sync_edit_props_from_active(scene)
            message = str(exc)
            context.window_manager.popup_menu(lambda menu, ctx: menu.layout.label(text=message),
                                              title="请在区块规则中核对锁定项",icon="ERROR")
        return
    update_region(layout,rid,{field:fields[field]},scene=scene)
    if field in {"color","rect_uv"}:
        from .core.layout_service import auto_refresh_blockout_if_needed
        auto_refresh_blockout_if_needed(scene=scene)
    from .viewport.batch_cache import mark_dirty
    mark_dirty()
    tag_redraw_all(context)


def _on_active_region_id_update(self, context):
    if context and context.scene:
        sync_edit_props_from_active(context.scene)
    from .viewport.batch_cache import mark_dirty
    mark_dirty()
    tag_redraw_all(context)


def _on_td_preset_update(self, context):
    if self.td_preset != "CUSTOM":
        self.texel_density = float(self.td_preset)


def _on_td_update(self, context):
    layout = get_layout(scene=context.scene)
    layout["texel_density_px_per_m"] = float(self.texel_density)
    save_layout(layout, scene=context.scene)
    from .viewport.batch_cache import mark_dirty
    mark_dirty()
    tag_redraw_all(context)


def _on_overlay_update(self, context):
    from .viewport.batch_cache import mark_dirty
    mark_dirty()
    tag_redraw_all(context)


def _on_active_image_update(self, context):
    global _SYNCING_SHEET_ENUM
    get_layout(image=self.active_image, scene=context.scene)
    if self.active_image is not None and not _SYNCING_SHEET_ENUM:
        _SYNCING_SHEET_ENUM = True
        try:
            # Refresh enum cache before assigning
            _get_sheet_enum_items(self, context)
            if self.active_image.name in {it[0] for it in _SHEET_ENUM_ITEMS_CACHE}:
                self.active_sheet_enum = self.active_image.name
        except Exception:
            pass
        finally:
            _SYNCING_SHEET_ENUM = False
    if context and context.scene:
        sync_edit_props_from_active(context.scene)
    from .viewport.batch_cache import mark_dirty
    mark_dirty(immediate=True)
    tag_redraw_all(context)


class TSS_Settings(bpy.types.PropertyGroup):
    active_sheet_enum: EnumProperty(
        name="当前 Trim 图组",
        description="快速切换当前正在使用的 Trim 贴图组（多图互不串图，切换后底部分区图自动同步）",
        items=_get_sheet_enum_items,
        update=_on_sheet_enum_update,
    )

    active_image: PointerProperty(
        name="当前 Trim 贴图",
        description="绑定分区配置的贴图；分区数据会自动跟着这张图保存",
        type=bpy.types.Image,
        update=_on_active_image_update,
    )

    td_preset: EnumProperty(
        name="贴图标准",
        description="选择项目统一的纹素密度标准（像素/米）",
        items=[
            ("256", "256 px/m（1米=256像素）", "低精度/远景标准"),
            ("512", "512 px/m（1米=512像素）", "最常用标准：512px=1m，256px=0.5m，128px=0.25m"),
            ("1024", "1024 px/m（1米=1024像素）", "高精度近景标准"),
            ("CUSTOM", "自定义像素/米", "手动输入任意标准"),
        ],
        default="512",
        update=_on_td_preset_update,
    )

    texel_density: FloatProperty(
        name="像素密度 (px/m)",
        description="每 1 米模型对应的贴图像素数",
        default=512.0,
        min=32.0,
        max=8192.0,
        step=100,
        precision=0,
        update=_on_td_update,
    )

    preset_choice: EnumProperty(
        name="布局模板",
        description="快速套用一套成熟的贴图分区方案",
        items=[
            ("MIXED_TEST_BLOCKS", "标准混合测试模板（含0.5m/1m/0.25m区块）", "含局部切线块、双向格栅、独立门板与通栏石檐"),
            ("ULTIMATE_TRIM", "经典全能条带模板（Insomniac 风格）", "底部通栏条带 + 顶部第 9 格四方连续，其余单块"),
            ("SIMPLE_ARCH", "精简建筑 4 分区", "墙体主块 + 踢脚线 + 腰线 + 通栏屋檐"),
        ],
        default="MIXED_TEST_BLOCKS",
    )

    # Visualization toggles
    show_id_overlay: BoolProperty(
        name="彩色视图",
        description="开启/关闭 3D 视口半透明彩色分区显示，方便核对每个面所属区块",
        default=True,
        update=_on_overlay_update,
    )

    id_opacity: FloatProperty(
        name="颜色透明度",
        description="调节 3D 彩色分区的透明度，方便同时看清底下的贴图",
        default=0.35,
        min=0.05,
        max=0.85,
        subtype="FACTOR",
        update=_on_overlay_update,
    )

    show_cut_preview: BoolProperty(
        name="绿线预览",
        description="开启/关闭绿色虚线预览：拖长模型时提前预告即将切分的位置",
        default=True,
        update=_on_overlay_update,
    )

    show_health_overlay: BoolProperty(
        name="异常面高亮提醒",
        description="当某个面被拖歪产生拉伸或越界时，在 3D 视口用醒目橙红框标出",
        default=True,
        update=_on_overlay_update,
    )

    show_uv_overlay: BoolProperty(
        name="显示贴图分区框",
        description="在 UV 编辑器中叠加显示每个分区的颜色框、安全边距和尺寸名称",
        default=True,
        update=_on_overlay_update,
    )

    show_text_region_list: BoolProperty(
        name="展开文字列表",
        description="默认收起长文字列表，优先使用最下方固定的可视化分区图点选",
        default=False,
    )

    show_docked_map: BoolProperty(
        name="固定显示底部分区图",
        description="在插件最下方固定显示真实 Trim 贴图分区窗口，选好面直接点块即可分块并自动赋材质球",
        default=True,
        update=_on_overlay_update,
    )

    show_dock_ruler: BoolProperty(
        name="分块图长度标尺",
        description="在底部分块图的左侧和底部显示长度坐标轴标尺，直观对照每块贴图的实际尺寸",
        default=True,
        update=_on_overlay_update,
    )

    ruler_unit: EnumProperty(
        name="标尺尺度单位",
        description="切换分块图长度标尺的单位（米 m / 厘米 cm / 像素 px），也可直接点击标尺左下角单位钮快速切换",
        items=[
            ("M", "米 (m)", "以米为单位显示标尺刻度（如 0 / 1 / 2 / 3 / 4 m）"),
            ("CM", "厘米 (cm)", "以厘米为单位显示标尺刻度（如 0 / 100 / 200 / 300 / 400 cm）"),
            ("PX", "像素 (px)", "以贴图像素为单位显示标尺刻度（如 0 / 512 / 1024 / 1536 / 2048 px）"),
        ],
        default="M",
        update=_on_overlay_update,
    )

    grid_snap_px: EnumProperty(
        name="像素网格吸附",
        description="拖拉分区时自动吸附的像素步进（按住 Alt 可临时自由微调）",
        items=[
            ("0", "关闭网格吸附（仅吸邻居边）", "不强制吸附像素格，仅磁吸其他分区和贴图边缘"),
            ("16", "16 px 格", "精细吸附"),
            ("32", "32 px 格（推荐）", "标准 2 的幂次网格吸附"),
            ("64", "64 px 格（0.125m）", "中格吸附"),
            ("128", "128 px 格（0.25m）", "大格快速排布"),
        ],
        default="32",
    )

    # Default sync preferences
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
        update=_on_overlay_update,
    )

    keep_uv_in_01: BoolProperty(
        name="限制在第一象限（全宽也切线）",
        description="开启后，哪怕是占满全宽的条带，只要模型拉长超过贴图周期也会自动加线，把所有 UV 严格叠在 0–1 第一象限内（绝不越界）",
        default=True,
        update=_on_overlay_update,
    )

    auto_assign_material: BoolProperty(
        name="分块时自动赋材质球",
        description="给面标记区块时，自动把当前 Trim 贴图对应的材质球赋给这些面（无需手动建材质或点 Assign）",
        default=True,
    )

    strip_scale_mode: EnumProperty(
        name="通栏比例模式",
        description="当模型高度和条带高度不一致时，横向周期按等比防变形还是严格像素密度计算",
        items=[
            ("KEEP_ASPECT", "等比防拉伸（推荐）", "横向周期自动跟随面高比例，保证花纹/方格永远不变形"),
            ("STRICT_TD", "严格按像素密度", "横向严格按设定 px/m 切线（若面高度与条带高度不符会产生拉伸并报警）"),
        ],
        default="KEEP_ASPECT",
        update=_on_overlay_update,
    )

    drift_tolerance: FloatProperty(
        name="拉伸提醒容差",
        description="面被拖变形或纵横比失真超过该百分比时亮起标红提醒（默认 10%）",
        default=10.0,
        min=1.0,
        max=50.0,
        step=100,
        precision=0,
        subtype="PERCENTAGE",
        update=_on_overlay_update,
    )

    target_uv_layer: StringProperty(
        name="目标 UV 通道",
        description="留空表示自动使用当前激活 UV 层；可填 UVMap 防止误改 UV2 光照图",
        default="",
    )

    # Active region & live side-panel editing properties (no blocking popups!)
    active_region_id: IntProperty(
        name="当前编辑分区 ID",
        default=1,
        min=0,
        update=_on_active_region_id_update,
    )

    edit_name: StringProperty(
        name="名称",
        description="当前分区的名称（实时生效）",
        default="区块",
        update=_field_update("name"),
    )

    edit_color: FloatVectorProperty(
        name="颜色",
        description="当前分区在 3D 和 UV 视口中的标识颜色（实时生效）",
        subtype="COLOR",
        size=3,
        min=0.0,
        max=1.0,
        default=(0.2, 0.56, 0.92),
        update=_field_update("color"),
    )

    edit_tile_mode: EnumProperty(
        name="平铺方式",
        items=[
            ("TILE_U", "二方横向平铺", "沿横向拉长时按区块宽度自动切线重叠"),
            ("TILE_V", "二方纵向平铺", "沿纵向拉高时按区块高度自动切线重叠"),
            ("TILE_UV", "四方连续平铺", "横向纵向都会按周期自动切网格重叠"),
            ("FIT_LOCKED", "单块平铺", "按区块的物理尺寸缩放独立面，图案只出现一次"),
        ],
        default="TILE_U",
        update=_field_update("tile_mode"),
    )

    edit_padding_px: IntProperty(
        name="防渗色边距 (px)",
        min=0,
        max=32,
        default=2,
        update=_field_update("padding_px"),
    )

    edit_x_px: IntProperty(
        name="左 (px)",
        min=0,
        max=8192,
        step=32,
        default=0,
        update=_field_update("rect_uv"),
    )

    edit_y_px: IntProperty(
        name="下 (px)",
        min=0,
        max=8192,
        step=32,
        default=0,
        update=_field_update("rect_uv"),
    )

    edit_w_px: IntProperty(
        name="宽 (px)",
        min=8,
        max=8192,
        step=32,
        default=256,
        update=_field_update("rect_uv"),
    )

    edit_h_px: IntProperty(
        name="高 (px)",
        min=8,
        max=8192,
        step=32,
        default=256,
        update=_field_update("rect_uv"),
    )
