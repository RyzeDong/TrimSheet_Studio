# -*- coding: utf-8 -*-
"""Scene-level properties for Trim Sheet Studio (including live side-panel region editor)."""

import bpy
from bpy.props import (
    BoolProperty,
    EnumProperty,
    FloatProperty,
    FloatVectorProperty,
    IntProperty,
    PointerProperty,
    StringProperty,
)

from .schema.rules import uv_limit_for_mode, resize_mode_from_settings, CROP_ITEMS, REPEAT_ITEMS, TILE_MODE_ITEMS, ANCHOR_ITEMS
from .schema.presets import PRESET_ITEMS
from .schema.layout_schema import get_region_by_id, compute_effective_pixel_size
from .core.layout_service import (
    get_layout,
    save_layout,
    update_region,
    list_trim_sheet_images,
    auto_refresh_blockout_if_needed,
)
from .utils.uv_compat import tag_redraw_all, sync_uv_editors_image

# Re-entrancy guards when syncing active region / sheet / TD / resize toggles
_SYNCING_EDIT_PROPS = False
_SYNCING_SHEET_ENUM = False
_SYNCING_TD = False
_SYNCING_RESIZE_TOGGLES = False
# Hold enum items reference in module scope to prevent Blender dynamic EnumProperty GC corruption
_SHEET_ENUM_ITEMS_CACHE = [("__NONE__", "未创建图组（点右侧 +）", "点击右侧 + 导入贴图或新建测试图")]
_SIDE_REGION_ENUM_ITEMS_CACHE = [("0", "跟随主区块", "进深侧面与正面共用主区块")]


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


def _get_side_region_enum_items(self, context):
    global _SIDE_REGION_ENUM_ITEMS_CACHE
    sc = getattr(context, "scene", None) if context else getattr(bpy.context, "scene", None)
    items = [("0", "跟随主区块", "进深侧面与正面共用当前选中的主区块")]
    try:
        lay = get_layout(scene=sc) if sc is not None else None
    except ValueError:
        lay = None
    if lay and lay.get("regions"):
        res = lay.get("resolution", [2048, 2048])
        for r in lay["regions"]:
            rid = int(r["id"])
            pw, ph = r.get("physical_size_m", [0.0, 0.0])
            raw_w, raw_h, eff_w, eff_h = compute_effective_pixel_size(r, res)
            items.append(
                (
                    str(rid),
                    f"#{rid} {r['name']} ({pw:g}×{ph:g}m)",
                    f"将进深侧面单独分配到 #{rid}（实宽 {pw:g}×{ph:g}m | {raw_w:g}×{raw_h:g}px，有效 {eff_w:g}×{eff_h:g}px）",
                )
            )
    _SIDE_REGION_ENUM_ITEMS_CACHE = items
    return _SIDE_REGION_ENUM_ITEMS_CACHE


def _on_sheet_enum_update(self, context):
    global _SYNCING_SHEET_ENUM
    if _SYNCING_SHEET_ENUM or not context or not getattr(context, "scene", None):
        return
    val = self.active_sheet_enum
    if not val or val == "__NONE__":
        return
    img = bpy.data.images.get(val)
    if img is not None and self.active_image != img:
        _SYNCING_SHEET_ENUM = True
        try:
            # Assigning active_image triggers _on_active_image_update (single sync + rebuild)
            self.active_image = img
        finally:
            _SYNCING_SHEET_ENUM = False


def sync_td_props_from_layout(scene, layout):
    """Sync scene texel_density & td_preset display from the active sheet's layout without triggering writes."""
    global _SYNCING_TD
    if scene is None or not hasattr(scene, "tss_settings") or not layout:
        return
    props = scene.tss_settings
    td = float(layout.get("texel_density_px_per_m", 512.0))
    _SYNCING_TD = True
    try:
        props.texel_density = td
        if abs(td - 256.0) < 1e-3:
            props.td_preset = "256"
        elif abs(td - 512.0) < 1e-3:
            props.td_preset = "512"
        elif abs(td - 1024.0) < 1e-3:
            props.td_preset = "1024"
        else:
            props.td_preset = "CUSTOM"
    finally:
        _SYNCING_TD = False


def sync_edit_props_from_active(scene):
    """Copy active region's current fields into side-panel live edit properties (safe from operators/updates)."""
    global _SYNCING_EDIT_PROPS
    if scene is None or not hasattr(scene, "tss_settings"):
        return
    props = scene.tss_settings
    try:
        layout = get_layout(scene=scene)
    except ValueError:
        return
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


def _show_popup_error(context, title, message):
    wm = getattr(context, "window_manager", None) if context else None
    if wm is not None and not bpy.app.background:
        wm.popup_menu(lambda menu, _ctx: menu.layout.label(text=message), title=title, icon="ERROR")


def _on_edit_prop_update(self, context, field):
    """Live-apply side-panel edits straight to the active region and redraw UV canvas immediately."""
    if _SYNCING_EDIT_PROPS or context is None or getattr(context, "scene", None) is None:
        return
    scene = context.scene
    rid = int(self.active_region_id)
    if rid <= 0:
        return
    try:
        layout = get_layout(scene=scene)
    except ValueError as exc:
        _show_popup_error(context, "无法修改布局", str(exc))
        return
    reg = get_region_by_id(layout, rid)
    if reg is None:
        return

    res_w, res_h = layout["resolution"]
    min_u = max(0.004, 8.0 / float(res_w))
    min_v = max(0.004, 8.0 / float(res_h))
    u0 = max(0.0, min(1.0 - min_u, self.edit_x_px / float(res_w)))
    v0 = max(0.0, min(1.0 - min_v, self.edit_y_px / float(res_h)))
    u1 = max(u0 + min_u, min(1.0, (self.edit_x_px + self.edit_w_px) / float(res_w)))
    v1 = max(v0 + min_v, min(1.0, (self.edit_y_px + self.edit_h_px) / float(res_h)))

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
            apply_rules(self.active_image, rid, {"role": self.edit_tile_mode}, manual=True)
            auto_refresh_blockout_if_needed(scene=scene)
        except ValueError as exc:
            sync_edit_props_from_active(scene)
            _show_popup_error(context, "请在区块规则中核对锁定项", str(exc))
        return

    try:
        update_region(layout, rid, {field: fields[field]}, scene=scene)
    except ValueError as exc:
        sync_edit_props_from_active(scene)
        _show_popup_error(context, "请在区块规则中核对锁定项", str(exc))
        return

    if field == "rect_uv":
        # Reflect clamped pixel bounds cleanly if user dragged x/y/w/h past texture edge
        if (
            self.edit_x_px + self.edit_w_px > res_w
            or self.edit_y_px + self.edit_h_px > res_h
            or self.edit_x_px >= res_w
            or self.edit_y_px >= res_h
        ):
            sync_edit_props_from_active(scene)

    if field in {"color", "rect_uv", "tile_mode"}:
        auto_refresh_blockout_if_needed(scene=scene)
    from .viewport.batch_cache import mark_dirty

    mark_dirty()
    tag_redraw_all(context)


def _on_active_region_id_update(self, context):
    if context and getattr(context, "scene", None):
        sync_edit_props_from_active(context.scene)
    from .viewport.batch_cache import mark_dirty

    mark_dirty()
    tag_redraw_all(context)


def _on_td_preset_update(self, context):
    if _SYNCING_TD:
        return
    if self.td_preset != "CUSTOM":
        self.texel_density = float(self.td_preset)


def _on_td_update(self, context):
    if _SYNCING_TD:
        return
    scene = getattr(context, "scene", None) if context else getattr(bpy.context, "scene", None)
    if scene is None:
        return
    try:
        layout = get_layout(scene=scene)
    except ValueError:
        return
    layout["texel_density_px_per_m"] = float(self.texel_density)
    save_layout(layout, scene=scene)
    auto_refresh_blockout_if_needed(scene=scene)
    from .viewport.batch_cache import mark_dirty

    mark_dirty()
    tag_redraw_all(context)


def _on_overlay_update(self, context):
    from .viewport.batch_cache import mark_dirty

    mark_dirty()
    tag_redraw_all(context)


def _on_auto_resize_single_update(self, context):
    global _SYNCING_RESIZE_TOGGLES
    if _SYNCING_RESIZE_TOGGLES:
        return
    if self.auto_resize_single and self.auto_resize_continuous:
        _SYNCING_RESIZE_TOGGLES = True
        try:
            self.auto_resize_continuous = False
        finally:
            _SYNCING_RESIZE_TOGGLES = False
    _on_overlay_update(self, context)


def _on_auto_resize_continuous_update(self, context):
    global _SYNCING_RESIZE_TOGGLES
    if _SYNCING_RESIZE_TOGGLES:
        return
    if self.auto_resize_continuous and self.auto_resize_single:
        _SYNCING_RESIZE_TOGGLES = True
        try:
            self.auto_resize_single = False
        finally:
            _SYNCING_RESIZE_TOGGLES = False
    _on_overlay_update(self, context)


def _on_active_image_update(self, context):
    global _SYNCING_SHEET_ENUM
    scene = getattr(context, "scene", None) if context else getattr(bpy.context, "scene", None)
    layout = None
    try:
        layout = get_layout(image=self.active_image, scene=scene)
    except ValueError:
        layout = None

    if not _SYNCING_SHEET_ENUM:
        _SYNCING_SHEET_ENUM = True
        try:
            _get_sheet_enum_items(self, context)
            valid_ids = {it[0] for it in _SHEET_ENUM_ITEMS_CACHE}
            if self.active_image is not None and self.active_image.name in valid_ids:
                self.active_sheet_enum = self.active_image.name
            elif self.active_image is None and "__NONE__" in valid_ids:
                self.active_sheet_enum = "__NONE__"
        except (TypeError, ValueError, AttributeError):
            pass
        finally:
            _SYNCING_SHEET_ENUM = False

    if scene is not None:
        if layout is not None:
            sync_td_props_from_layout(scene, layout)
        sync_edit_props_from_active(scene)
    if self.active_image is not None:
        sync_uv_editors_image(context, self.active_image)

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
        items=PRESET_ITEMS,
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

    show_density_checker: BoolProperty(
        name="密度棋盘",
        description="在贴图上叠加半透明棋盘，用等像素方格对比各面的密度和拉伸，不修改材质或 UV",
        default=False,
        update=_on_overlay_update,
    )

    checker_size_px: IntProperty(
        name="每格像素",
        description="每个方格在贴图中占用的像素数。32 px 在 512 px/m 下对应 6.25 cm",
        default=32,
        min=4,
        max=256,
        update=lambda self, context: tag_redraw_all(context),
    )

    checker_opacity: FloatProperty(
        name="棋盘不透明度",
        default=0.32,
        min=0.05,
        max=0.9,
        subtype="FACTOR",
        update=lambda self, context: tag_redraw_all(context),
    )

    show_cut_preview: BoolProperty(
        name="绿线预览",
        description="开启/关闭绿色虚线预览：拖长模型时提前预告即将切分的位置",
        default=True,
        update=_on_overlay_update,
    )

    show_health_overlay: BoolProperty(
        name="异常面高亮提醒",
        description="当某个面被拖歪产生拉伸或越界时，在面内用红色虚线描边，区别于缝合边",
        default=True,
        update=_on_overlay_update,
    )

    show_uv_overlay: BoolProperty(
        name="显示贴图分区框",
        description="在 UV 编辑器中叠加显示每个分区的颜色框、安全边距和尺寸名称",
        default=True,
        update=_on_overlay_update,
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
        update=_on_overlay_update,
    )

    repeat_mode: EnumProperty(
        name="图案方向",
        description="控制相邻图案的方向，不改变模型尺寸",
        items=REPEAT_ITEMS,
        default="REPEAT",
        update=_on_overlay_update,
    )

    anchor_mode: EnumProperty(
        name="裁切对齐基准",
        description="选择保持原尺寸时，花纹从哪一头开始对齐",
        items=ANCHOR_ITEMS,
        default="START",
        update=_on_overlay_update,
    )

    @property
    def effective_uv_limit(self):
        return uv_limit_for_mode(resize_mode_from_settings(self), self.keep_uv_in_01)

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

    auto_resize_single: BoolProperty(
        name="适配单块尺寸",
        description="UV 限制在 0–1 内，按需切线。自动根据贴图规定尺寸将模型调整为 1 块标准大小（支持共面焊接的相邻矩形面联动调整，如踢脚线与墙面同步伸缩；与“适配连续尺寸”互斥）",
        default=False,
        update=_on_auto_resize_single_update,
    )

    auto_resize_continuous: BoolProperty(
        name="适配连续尺寸",
        description="按整周期适配尺寸。通栏重复沿平铺方向连续展开，允许 UV 超出 0–1。局部图块和镜像重复按需切线",
        default=False,
        update=_on_auto_resize_continuous_update,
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
        description="留空时优先使用面绑定的 UV 层，否则使用活动层。可填 UVMap 防止误改 UV2 光照图",
        update=_on_overlay_update,
        default="",
    )

    # Active region & live side-panel editing properties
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
        items=TILE_MODE_ITEMS,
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

    # --- Quick Modeling Panel (0.6.9: Door/Window Frame, Trim Bevel, Snap Rotate & Safe Mirror) ---
    show_modeling_tools: BoolProperty(
        name="展开快速建模工具",
        description="展开/收起正交门窗框生成、Trim 倒角与对齐旋转镜像工具区",
        default=False,
    )

    frame_type: EnumProperty(
        name="框体",
        description="选择 3 边 U 形门框或 4 边口字形窗框",
        items=[
            ("DOOR_3", "3 边门框", "左右立柱 + 顶部横梁（底部敞开）"),
            ("WINDOW_4", "4 边窗框", "四边闭合口字形窗框/装饰框"),
        ],
        default="DOOR_3",
    )

    frame_corner_style: EnumProperty(
        name="转角",
        description="选择顽皮狗式正交矩形对接（推荐）或 45° 斜接拼角",
        items=[
            ("BUTT_JOINT", "正交对接", "四四方方纯矩形拼接，彻底规避 45° 斜角拉伸与切线问题（推荐）"),
            ("MITER_45", "45° 斜接", "45° 梯形斜角焊接（适合细框、画框）"),
        ],
        default="BUTT_JOINT",
    )

    frame_width: FloatProperty(
        name="宽",
        description="门窗框整体外宽",
        default=1.20,
        min=0.15,
        max=20.0,
        subtype="DISTANCE",
        unit="LENGTH",
    )

    frame_height: FloatProperty(
        name="高",
        description="门窗框整体外高",
        default=2.20,
        min=0.15,
        max=20.0,
        subtype="DISTANCE",
        unit="LENGTH",
    )

    frame_depth: FloatProperty(
        name="厚",
        description="门窗框沿墙体方向的进深厚度",
        default=0.25,
        min=0.02,
        max=5.0,
        precision=3,
        subtype="DISTANCE",
        unit="LENGTH",
    )

    frame_snap_bar_width: BoolProperty(
        name="带宽吸附区块",
        description="开启后自动读取当前选中 Trim 区块的物理带宽作为边框宽（零拉伸）",
        default=True,
    )

    frame_bar_width: FloatProperty(
        name="框宽",
        description="手动指定的门窗框边框宽度（关闭“带宽吸附区块”时生效）",
        default=0.25,
        min=0.02,
        max=2.0,
        precision=3,
        subtype="DISTANCE",
        unit="LENGTH",
    )

    frame_mullion_v: IntProperty(
        name="竖梃",
        description="窗框/门框内部均匀分布的竖向中梃数量",
        default=0,
        min=0,
        max=4,
    )

    frame_mullion_h: IntProperty(
        name="横梃",
        description="窗框/门框内部均匀分布的横向中梃数量",
        default=0,
        min=0,
        max=4,
    )

    frame_pivot: EnumProperty(
        name="原点",
        description="生成模型的物体原点位置（左下角原点与模块化尺寸适配完美配合）",
        items=[
            ("BOTTOM_LEFT", "左下角原点", "原点位于左下前角"),
            ("BOTTOM_CENTER", "底边居中", "原点位于底边前中点"),
        ],
        default="BOTTOM_LEFT",
    )

    frame_side_region_enum: EnumProperty(
        name="进深侧面区块",
        description="选择门窗框进深侧面（DEPTH_SIDE）使用的区块；选“跟随主区块”时全框共用主区块，浅窗框可选窄带实现全零拉伸",
        items=_get_side_region_enum_items,
    )

    bevel_snap_width: BoolProperty(
        name="宽度吸附区块",
        description="开启后按当前选中 Trim 区块的物理带宽作为倒角面真实世界宽度",
        default=True,
    )

    bevel_width_m: FloatProperty(
        name="倒角宽",
        description="手动指定的倒角面真实世界宽度（关闭“宽度吸附区块”时生效）",
        default=0.05,
        min=0.002,
        max=1.0,
        precision=3,
        subtype="DISTANCE",
        unit="LENGTH",
    )

    bevel_segments: IntProperty(
        name="段数",
        description="倒角分段数（1 段为标准 45° 斜面倒角条）",
        default=1,
        min=1,
        max=8,
    )

    rotate_axis: EnumProperty(
        name="轴",
        description="步进对齐旋转使用的世界/局部轴向",
        items=[
            ("Z", "Z 轴", "绕竖直 Z 轴水平旋转（最常用）"),
            ("X", "X 轴", "绕 X 轴翻转"),
            ("Y", "Y 轴", "绕 Y 轴翻转"),
        ],
        default="Z",
    )

