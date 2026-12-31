# -*- coding: utf-8 -*-
"""Blender operators for Trim-aware quick modeling: door/window frame generator, Trim bevel, snap rotate & safe mirror."""

import bmesh
import bpy
from bpy.props import BoolProperty, EnumProperty, FloatProperty, IntProperty

from . import evaluated_active_object, quick_edit
from ..core.layout_service import get_layout
from ..core.modeling_preflight import (
    count_mesh_instances,
    detach_linked_mesh_if_requested,
    side_band_hint,
    resolve_modeling_layout,
    restore_linked_mesh_copy,
)
from ..core.trim_modeling import (
    bevel_trim_edges,
    create_path_strip,
    create_trim_frame_object,
    mirror_trim_object,
    select_modeling_result,
    snap_rotate_trim_object,
    solidify_trim_faces,
    turn_trim_strip,
    wrap_strip_to_tube,
)
from ..core.circle_modeling import (
    build_circular_disc,
    build_circular_ring,
    match_ring_and_disc,
)
from ..core.region_assign import select_faces_by_indices
from ..core.solid_rim import legacy_rim_fronts
from ..core.trim_modeling_math import resolve_region_strip_width
from ..schema.mesh_attrs import ATTR_FACE_RIM, get_bmesh_layers
from ..utils.uv_compat import tag_redraw_all
from ..viewport.batch_cache import get_cached_health_report, mark_dirty

_SOLIDIFY_SIDE_REGION_ITEMS = [("0", "跟随原区块", "侧壁自动继承正面所属 Trim 区块与材质")]


def _get_solidify_side_region_items(_self, context):
    """Build dynamic side-region dropdown items cached at module scope for Blender RNA safety."""
    global _SOLIDIFY_SIDE_REGION_ITEMS
    items = [("0", "跟随原区块", "侧壁自动继承正面所属 Trim 区块与材质")]
    scene = getattr(context, "scene", None) if context is not None else getattr(bpy.context, "scene", None)
    if scene is not None:
        try:
            layout = get_layout(scene=scene)
        except ValueError:
            layout = None
        if layout and layout.get("regions"):
            for reg in layout["regions"]:
                rid = int(reg.get("id", 0))
                if rid <= 0:
                    continue
                name = str(reg.get("name") or f"区块 {rid}")
                w_m = resolve_region_strip_width(reg, fallback=0.25)
                items.append(
                    (
                        str(rid),
                        f"#{rid} {name} ({w_m * 100:g}cm)",
                        f"将加厚侧壁分配到区块 #{rid}（物理带宽 {w_m * 100:g}cm）",
                    )
                )
    _SOLIDIFY_SIDE_REGION_ITEMS = items
    return _SOLIDIFY_SIDE_REGION_ITEMS


def _on_solidify_side_enum_update(self, _context):
    self.side_region_id = int(self.side_region_enum) if str(self.side_region_enum).isdigit() else 0


def _finish_modeling(context, obj):
    if obj.mode == "EDIT":
        modes = bmesh.from_edit_mesh(obj.data).select_mode
        context.tool_settings.mesh_select_mode = tuple(m in modes for m in ("VERT", "EDGE", "FACE"))
    mark_dirty(immediate=True)
    tag_redraw_all(context)


def _highlight_conflict_edges_in_edit_mode(context, obj, edge_indices):
    """Select ONLY conflicting welded edges in Edit Mode so the artist sees exact blockers without mesh changes."""
    if not edge_indices or obj is None or obj.type != "MESH" or obj.mode != "EDIT":
        return
    idx_set = set(edge_indices)
    if getattr(context, "tool_settings", None) is not None:
        context.tool_settings.mesh_select_mode = (False, True, False)
    bm = bmesh.from_edit_mesh(obj.data)
    bm.edges.index_update()
    select_modeling_result(bm, "EDGE", (e for e in bm.edges if e.index in idx_set))
    bmesh.update_edit_mesh(obj.data, loop_triangles=False, destructive=False)
    tag_redraw_all(context)


def _draw_linked_mesh_notice(col, context, op):
    """Show shared-mesh instance count and optional single-user detach checkbox in F9 Redo Panel."""
    obj = getattr(context, "active_object", None)
    cnt, _names = count_mesh_instances(obj)
    if cnt > 1 or getattr(op, "make_single_user", False):
        box = col.box()
        if getattr(op, "make_single_user", False):
            box.label(text="已独立为当前物体单用户网格", icon="UNLINKED")
        else:
            box.label(text=f"共用网格：将同步影响 {cnt} 个实例", icon="LINKED")
        box.prop(op, "make_single_user")


def _format_instance_suffix(detached, affected_instances):
    if detached:
        return "，已独立为当前物体单用户网格"
    if affected_instances > 1:
        return f"，已同步更新 {affected_instances} 个共享实例"
    return ""


def _format_uv_status(mapped_uv, has_trim, label="UV 已同步"):
    if mapped_uv:
        return label
    if not has_trim:
        return "未配置 Trim 图组（未映射 UV）"
    return "未映射 UV"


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
            keep_uv_in_01=props.effective_uv_limit,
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


class TSS_OT_trim_bevel(quick_edit.QuickParameters, bpy.types.Operator):
    bl_idname = "tss.trim_bevel"
    bl_label = "Trim 倒角"
    bl_description = "在编辑模式下对选中边执行世界空间精确倒角：宽度可自动吸附当前区块带宽，新倒角面匹配 UV，需按周期切线时使用“更新模型与UV”"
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
        precision=3,
        subtype="DISTANCE",
        unit="LENGTH",
    )
    segments: IntProperty(name="段数", default=1, min=1, max=8)
    clamp_overlap: BoolProperty(name="防重叠夹紧", default=True)
    make_single_user: BoolProperty(
        name="仅作用于当前物体（独立网格）",
        description="当多个物体共用同一网格（Alt+D 关联副本）时，勾选后先复制为独立网格再修改，不影响其他实例",
        default=False,
    )
    region_id: IntProperty(name="倒角区块 ID", default=0, min=0, options={"HIDDEN"})

    def draw(self, context):
        col = self.layout.column(align=True)
        col.prop(self, "snap_to_region_width")
        sub = col.column(align=True)
        sub.enabled = not self.snap_to_region_width
        sub.prop(self, "width_m")
        col.prop(self, "segments")
        col.prop(self, "clamp_overlap")
        _draw_linked_mesh_notice(col, context, self)

    def execute(self, context):
        obj = evaluated_active_object(context)
        props = context.scene.tss_settings
        try:
            layout = get_layout(scene=context.scene)
        except ValueError as exc:
            quick_edit.report(self, context, {"WARNING"}, str(exc))
            return {"CANCELLED"}

        detached, affected, orig_data = detach_linked_mesh_if_requested(obj, self.make_single_user)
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
            keep_uv_in_01=props.effective_uv_limit,
            auto_assign_material=props.auto_assign_material,
        )
        if not res.get("ok"):
            if detached:
                restore_linked_mesh_copy(obj, orig_data)
            quick_edit.report(self, context, {"WARNING"}, res.get("error", "Trim 倒角失败"))
            return {"CANCELLED"}

        _finish_modeling(context, obj)
        inst_txt = _format_instance_suffix(detached, affected)
        if res.get("clamped"):
            lo, hi = res.get("actual_width_range_m", [res["width_m"], res["width_m"]])
            quick_edit.report(self, context,
                {"WARNING"},
                f"已完成 Trim 倒角：新增 {res['bevel_faces']} 面（目标 {res['width_m']*100:g}cm，受相邻几何限制已夹紧至 {lo*100:g}~{hi*100:g}cm，分区 #{res['region_id']}{inst_txt}）",
            )
        else:
            quick_edit.report(self, context,
                {"INFO"},
                f"已完成 Trim 倒角：新增 {res['bevel_faces']} 个面（宽 {res['width_m']*100:g}cm，分区 #{res['region_id']}{inst_txt}）",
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
        obj = evaluated_active_object(context)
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
            keep_uv_in_01=props.effective_uv_limit,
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
        obj = evaluated_active_object(context)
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
            keep_uv_in_01=props.effective_uv_limit,
        )
        if not res.get("ok"):
            self.report({"WARNING"}, res.get("error", "镜像失败"))
            return {"CANCELLED"}

        context.view_layer.update()
        mark_dirty(immediate=True)
        tag_redraw_all(context)
        self.report({"INFO"}, f"已沿 {res['axis']} 轴安全镜像 {res['mirrored_faces']} 个面（法线与 UV 已校正）")
        return {"FINISHED"}


class TSS_OT_strip_turn(quick_edit.QuickParameters, bpy.types.Operator):
    bl_idname = "tss.strip_turn"
    bl_label = "快速转折"
    bl_description = "选中条带端边转折。默认按外沿总长内切方角，回到矩形起边时自动闭合。F9 可调整尺寸、方向和收口方式"
    bl_options = {"REGISTER", "UNDO"}

    length_m: FloatProperty(
        name="转折长度",
        description="勾选“长度包含拐角”时，从转角最外沿量到新端边。否则只量新增直段",
        default=1.0,
        min=0.02,
        max=50.0,
        precision=3,
        subtype="DISTANCE",
        unit="LENGTH",
    )
    include_corner: BoolProperty(
        name="长度包含拐角",
        description="外沿总长包含一个带宽的方角。例如带宽 0.125 m，输入 4 m 会新增 3.875 m 直段",
        default=True,
    )
    closure_mode: EnumProperty(
        name="收口",
        items=[
            ("AUTO", "到达起边时闭合", "新直段到达或越过同一矩形的起边时，自动截停并连接"),
            ("CLOSE", "直接闭合到起边", "根据已对齐的起边补齐最后一段，无需输入长度"),
            ("OPEN", "自由延伸", "只按输入长度延伸，不与起边连接"),
        ],
        default="AUTO",
        options={"SKIP_SAVE"},
    )
    closed_length_m: FloatProperty(options={"HIDDEN", "SKIP_SAVE"})
    turn_direction: EnumProperty(
        name="转折方向",
        items=[
            ("RIGHT", "向右 / 向下", "顺时针转折（横条向右延伸时向下转）"),
            ("LEFT", "向左 / 向上", "逆时针转折（横条向右延伸时向上转）"),
        ],
        default="RIGHT",
    )
    turn_style: EnumProperty(
        name="转折样式",
        items=[
            ("SQUARE_CORNER", "正交方角", "生成等宽方角四边面 + 转折条带（全四边面无斜角拉伸）"),
            ("MITER_45", "45° 斜接", "生成 45° 斜接拼角梯形条带并自动对齐斜角 UV"),
            ("FOLD_OUT", "出面折弯", "沿法线方向折弯出等宽条带（适合包角与折边）"),
        ],
        default="SQUARE_CORNER",
    )
    corner_placement: EnumProperty(
        name="拐角定位",
        items=[
            ("INSET", "末端内切", "默认：在原条带末端向内切出等宽拐角，保持整体外轮廓总宽不变"),
            ("EXTEND", "外延拐角", "在条带末端向外延出等宽拐角，保留原条带完整长度"),
        ],
        default="INSET",
    )
    fold_angle_deg: FloatProperty(
        name="折弯角度",
        default=90.0,
        min=-150.0,
        max=150.0,
        precision=1,
    )
    make_single_user: BoolProperty(
        name="仅作用于当前物体（独立网格）",
        description="当多个物体共用同一网格（Alt+D 关联副本）时，勾选后先复制为独立网格再转折，不影响其他实例",
        default=False,
    )
    region_id: IntProperty(name="区块 ID", default=0, min=0, options={"HIDDEN"})

    def draw(self, context):
        col = self.layout.column(align=True)
        inset = self.turn_style == "SQUARE_CORNER" and self.corner_placement == "INSET"
        length = col.row()
        length.enabled = not (inset and self.closure_mode == "CLOSE")
        length.prop(self, "length_m", text="转折长度（含拐角）" if inset and self.include_corner else "直段长度")
        row_dir = col.row(align=True)
        row_dir.prop(self, "turn_direction", expand=True)
        col.prop(self, "turn_style")
        if self.turn_style == "FOLD_OUT":
            col.prop(self, "fold_angle_deg")
        else:
            row_cp = col.row(align=True)
            row_cp.prop(self, "corner_placement", expand=True)
        if inset:
            sizing = col.row()
            sizing.enabled = self.closure_mode != "CLOSE"
            sizing.prop(self, "include_corner")
            col.prop(self, "closure_mode")
            if self.closed_length_m:
                col.label(text=f"已闭合 · 含两端拐角 {self.closed_length_m:g} m", icon="CHECKMARK")
        _draw_linked_mesh_notice(col, context, self)

    def execute(self, context):
        obj = evaluated_active_object(context)
        props = context.scene.tss_settings
        lay_res = resolve_modeling_layout(context.scene, obj)
        if not lay_res.get("ok"):
            quick_edit.report(self, context, {"WARNING"}, lay_res.get("error", "贴图布局不可读"))
            return {"CANCELLED"}
        layout = lay_res["layout"]
        has_trim = lay_res["has_trim"]

        detached, affected, orig_data = detach_linked_mesh_if_requested(obj, self.make_single_user)
        rid = int(self.region_id) if int(self.region_id) > 0 else int(props.active_region_id)
        res = turn_trim_strip(
            obj,
            layout,
            length_m=self.length_m if self.properties.is_property_set("length_m") else None,
            include_corner=self.include_corner,
            closure_mode=self.closure_mode,
            interactive=quick_edit.active_tool(context) == "strip_turn",
            turn_direction=self.turn_direction,
            turn_style=self.turn_style,
            corner_placement=self.corner_placement,
            fold_angle_deg=self.fold_angle_deg,
            region_id=rid,
            image=props.active_image,
            uv_layer_name=props.target_uv_layer,
            repeat_mode=props.repeat_mode,
            anchor_mode=props.anchor_mode,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.effective_uv_limit,
            auto_assign_material=props.auto_assign_material,
        )
        if not res.get("ok"):
            if detached:
                restore_linked_mesh_copy(obj, orig_data)
            if res.get("conflict_edge_indices"):
                _highlight_conflict_edges_in_edit_mode(context, obj, res["conflict_edge_indices"])
            quick_edit.report(self, context, {"WARNING"}, res.get("error", "快速转折失败"))
            return {"CANCELLED"}

        _finish_modeling(context, obj)
        quick_edit.record_turn(context, self, res)
        self.closed_length_m = res["outer_length_m"] if res["closed"] else 0
        if not self.properties.is_property_set("length_m") or self.closure_mode == "CLOSE":
            self.length_m = res["length_m"]
        uv_txt = _format_uv_status(res.get("mapped_uv"), has_trim, label="UV 已同步")
        inst_txt = _format_instance_suffix(detached, affected)
        place_txt = "末端内切" if res.get("corner_placement") == "INSET" else "外延拐角"
        if res["closed"]:
            details = f"已闭合，外沿 {res['outer_length_m']:g} m，已选中接缝"
        else:
            details = f"新增直段 {res['straight_m']:g} m，已选中新端边可继续转折"
        quick_edit.report(self, context, {"INFO"}, f"快速转折（{place_txt}，带宽 {res['width_m']:g} m，{details}，{uv_txt}{inst_txt}）")
        return {"FINISHED"}


class TSS_OT_strip_to_tube(quick_edit.QuickParameters, bpy.types.Operator):
    bl_idname = "tss.strip_to_tube"
    bl_label = "卷成圆管"
    bl_description = "把平面矩形贴图条带就地卷成 1:1 等像素密度的闭合圆管/圆柱（多根独立条带分别成管不合并，左下角浮窗可调分段、整圈数与封口）"
    bl_options = {"REGISTER", "UNDO"}

    segments: IntProperty(
        name="圆周分段",
        description="圆管横截面的多边形分段数（默认 12，所有分段均保持精确 1:1 像素密度）",
        default=12,
        min=6,
        max=64,
    )
    roll_axis: EnumProperty(
        name="卷绕方向",
        items=[
            ("WIDTH", "沿宽卷成管", "把条带宽度卷成圆周，保留条带长度作为管长"),
            ("LENGTH", "沿长卷成柱", "把条带长度卷成圆周，适合制作粗柱或圆环"),
        ],
        default="WIDTH",
    )
    circumference_repeats: IntProperty(
        name="周向圈数",
        description="圆管周长相对原条带宽度的整数圈数（1~8 圈，保证接缝严密与 1:1 像素密度）",
        default=1,
        min=1,
        max=8,
    )
    smooth_shading: BoolProperty(name="平滑着色", default=True)
    cap_ends: BoolProperty(name="两端封口", default=False)
    invert_normals: BoolProperty(name="反转内外法线", default=False)
    make_single_user: BoolProperty(
        name="仅作用于当前物体（独立网格）",
        description="当多个物体共用同一网格（Alt+D 关联副本）时，勾选后先复制为独立网格再卷管，不影响其他实例",
        default=False,
    )
    region_id: IntProperty(name="区块 ID", default=0, min=0, options={"HIDDEN"})

    def draw(self, context):
        col = self.layout.column(align=True)
        col.prop(self, "segments")
        row_r = col.row(align=True)
        row_r.prop(self, "roll_axis", expand=True)
        col.prop(self, "circumference_repeats")
        row_opt = col.row(align=True)
        row_opt.prop(self, "smooth_shading")
        row_opt.prop(self, "cap_ends")
        col.prop(self, "invert_normals")
        _draw_linked_mesh_notice(col, context, self)

    def execute(self, context):
        obj = evaluated_active_object(context)
        props = context.scene.tss_settings
        lay_res = resolve_modeling_layout(context.scene, obj)
        if not lay_res.get("ok"):
            quick_edit.report(self, context, {"WARNING"}, lay_res.get("error", "贴图布局不可读"))
            return {"CANCELLED"}
        layout = lay_res["layout"]
        has_trim = lay_res["has_trim"]

        detached, affected, orig_data = detach_linked_mesh_if_requested(obj, self.make_single_user)
        rid = int(self.region_id) if int(self.region_id) > 0 else int(props.active_region_id)
        res = wrap_strip_to_tube(
            obj,
            layout,
            segments=self.segments,
            roll_axis=self.roll_axis,
            circumference_repeats=self.circumference_repeats,
            invert_normals=self.invert_normals,
            smooth_shading=self.smooth_shading,
            cap_ends=self.cap_ends,
            region_id=rid,
            image=props.active_image,
            uv_layer_name=props.target_uv_layer,
            repeat_mode=props.repeat_mode,
            anchor_mode=props.anchor_mode,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.effective_uv_limit,
            auto_assign_material=props.auto_assign_material,
        )
        if not res.get("ok"):
            if detached:
                restore_linked_mesh_copy(obj, orig_data)
            quick_edit.report(self, context, {"WARNING"}, res.get("error", "卷成圆管失败"))
            return {"CANCELLED"}

        _finish_modeling(context, obj)
        uv_txt = _format_uv_status(res.get("mapped_uv"), has_trim, label="UV 已同步")
        inst_txt = _format_instance_suffix(detached, affected)
        tube_cnt = int(res.get("tube_count", 1))
        if tube_cnt > 1:
            msg = f"已独立卷成 {tube_cnt} 根 {res['segments']} 段圆管（首根直径 {res['diameter_m']*100:.1f}cm，长 {res['axial_length_m']:g}m，{uv_txt}{inst_txt}）"
        else:
            msg = f"已卷成 {res['segments']} 段圆管（直径 {res['diameter_m']*100:.1f}cm，长 {res['axial_length_m']:g}m，{uv_txt}{inst_txt}）"
        quick_edit.report(self, context, {"INFO"}, msg)
        return {"FINISHED"}


def _on_solidify_thickness_update(self, _context):
    if not self.split_outer_inner:
        self.inner_thickness_m = self.thickness_m


class TSS_OT_select_rim(bpy.types.Operator):
    bl_idname = "tss.select_rim"
    bl_label = "选中侧壁"
    bl_description = "在所选连通结构中单独选中加厚侧壁，再点击贴图区块替换。未选择时检查整个物体"
    bl_options = {"REGISTER", "UNDO"}

    part: EnumProperty(
        name="范围",
        items=[("ALL", "全部侧壁", ""), ("OUTER", "外圈", ""), ("INNER", "内圈", "")],
        default="ALL",
    )

    @classmethod
    def poll(cls, context):
        return context.mode == "EDIT_MESH" and context.active_object is not None

    def execute(self, context):
        obj = context.active_object
        bm = bmesh.from_edit_mesh(obj.data)
        layers = get_bmesh_layers(bm)
        rim = layers[ATTR_FACE_RIM]
        legacy = legacy_rim_fronts(bm, layers) if rim is None else {}
        scope = {f for f in bm.faces if f.select}
        stack = list(scope)
        while stack:
            for edge in stack.pop().edges:
                for other in edge.link_faces:
                    if other not in scope:
                        scope.add(other)
                        stack.append(other)
        roles = {"ALL": (1, 2, 3), "OUTER": (1,), "INNER": (2,)}[self.part]
        indices = [i for i, f in enumerate(bm.faces) if not f.hide and (not scope or f in scope)
                   and (f[rim] in roles if rim else f in legacy and self.part == "ALL")]
        if not indices:
            quick_edit.report(self, context, {"WARNING"}, "未找到对应侧壁。旧版闭合框请使用“选中侧壁”选择整圈")
            return {"CANCELLED"}
        select_faces_by_indices(obj, indices)
        mark_dirty(immediate=True)
        tag_redraw_all(context)
        quick_edit.report(self, context, {"INFO"}, f"已选中 {len(indices)} 个侧壁面，请点击贴图区块替换")
        return {"FINISHED"}


class TSS_OT_trim_solidify(quick_edit.QuickParameters, bpy.types.Operator):
    bl_idname = "tss.trim_solidify"
    bl_label = "增加厚度"
    bl_description = "给平面条带、折弯面片或框结构一键增加等厚实体（默认外/内圈厚度一致、背面封口开启，左下角浮窗可分开调厚、选侧面带并自动匹配 UV）。需按周期切线时使用“更新模型与UV”"
    bl_options = {"REGISTER", "UNDO"}

    thickness_m: FloatProperty(
        name="厚度",
        default=0.10,
        min=0.0,
        max=5.0,
        precision=3,
        subtype="DISTANCE",
        unit="LENGTH",
        update=_on_solidify_thickness_update,
    )
    split_outer_inner: BoolProperty(
        name="分开调节外/内圈",
        description="关闭时外圈与内圈厚度一致；开启后可分别调节外圈厚度与内圈厚度（仅平面框体生效）",
        default=False,
    )
    inner_thickness_m: FloatProperty(
        name="内圈厚度",
        default=0.10,
        min=0.0,
        max=5.0,
        precision=3,
        subtype="DISTANCE",
        unit="LENGTH",
    )
    fill_back: BoolProperty(
        name="背面封口",
        description="默认开启封闭背面；关闭后仅保留正面与侧壁且不产生孤立顶点",
        default=True,
    )
    flip_direction: BoolProperty(
        name="正向挤出",
        description="默认沿面法线向后增加厚度；开启后改为沿面法线向前增加厚度",
        default=False,
    )
    detach_selection: BoolProperty(
        name="复制为独立饰条",
        description="编辑模式下当选区边界与未选中面焊接共用时，先复制为独立饰条再加厚，避免三面共边且保留原网格完整",
        default=False,
    )
    side_region_enum: EnumProperty(
        name="侧面区块",
        description="选择加厚侧壁使用的 Trim 区块（默认跟随正面区块；浅厚度建议选带宽匹配的窄带）",
        items=_get_solidify_side_region_items,
        update=_on_solidify_side_enum_update,
    )
    side_region_id: IntProperty(
        name="侧面区块 ID",
        description="为 0 时侧壁跟随下拉选项或正面区块；供脚本直接传入区块 ID",
        default=0,
        min=0,
        options={"HIDDEN"},
    )
    make_single_user: BoolProperty(
        name="仅作用于当前物体（独立网格）",
        description="当多个物体共用同一网格（Alt+D 关联副本）时，勾选后先复制为独立网格再加厚，不影响其他实例",
        default=False,
    )
    region_id: IntProperty(name="区块 ID", default=0, min=0, options={"HIDDEN"})

    def draw(self, context):
        col = self.layout.column(align=True)
        if self.split_outer_inner:
            col.prop(self, "thickness_m", text="外圈厚度")
            col.prop(self, "inner_thickness_m", text="内圈厚度")
        else:
            col.prop(self, "thickness_m", text="厚度")
        col.prop(self, "split_outer_inner")
        row_b = col.row(align=True)
        row_b.prop(self, "fill_back")
        row_b.prop(self, "flip_direction")
        obj = getattr(context, "active_object", None)
        if (obj is not None and obj.mode == "EDIT") or self.detach_selection:
            col.prop(self, "detach_selection")
        col.prop(self, "side_region_enum", text="侧面带")
        try:
            layout = get_layout(scene=context.scene)
        except ValueError:
            layout = None
        if layout and layout.get("regions"):
            tolerance = context.scene.tss_settings.drift_tolerance * 0.01
            depths = [("外圈" if self.split_outer_inner else "侧壁", self.thickness_m)]
            if self.split_outer_inner:
                depths.append(("内圈", self.inner_thickness_m))
            for label, depth in depths:
                if depth > 1e-4:
                    col.label(text=f"{label} · {side_band_hint(layout, depth, tolerance)}", icon="INFO")
        _draw_linked_mesh_notice(col, context, self)

    def execute(self, context):
        obj = evaluated_active_object(context)
        props = context.scene.tss_settings
        lay_res = resolve_modeling_layout(context.scene, obj)
        if not lay_res.get("ok"):
            quick_edit.report(self, context, {"WARNING"}, lay_res.get("error", "贴图布局不可读"))
            return {"CANCELLED"}
        layout = lay_res["layout"]
        has_trim = lay_res["has_trim"]

        detached, affected, orig_data = detach_linked_mesh_if_requested(obj, self.make_single_user)
        rid = int(self.region_id) if int(self.region_id) > 0 else int(props.active_region_id)
        enum_rid = int(self.side_region_enum) if str(self.side_region_enum).isdigit() else 0
        eff_side_rid = int(self.side_region_id) if int(self.side_region_id) > 0 else enum_rid
        res = solidify_trim_faces(
            obj,
            layout,
            thickness_m=self.thickness_m,
            split_outer_inner=self.split_outer_inner,
            inner_thickness_m=self.inner_thickness_m,
            fill_back=self.fill_back,
            flip_direction=self.flip_direction,
            detach_selection=self.detach_selection,
            side_region_id=eff_side_rid,
            region_id=rid,
            image=props.active_image,
            uv_layer_name=props.target_uv_layer,
            repeat_mode=props.repeat_mode,
            anchor_mode=props.anchor_mode,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.effective_uv_limit,
            auto_assign_material=props.auto_assign_material,
        )
        if not res.get("ok"):
            if detached:
                restore_linked_mesh_copy(obj, orig_data)
            if res.get("conflict_edge_indices"):
                _highlight_conflict_edges_in_edit_mode(context, obj, res["conflict_edge_indices"])
            quick_edit.report(self, context, {"WARNING"}, res.get("error", "增加厚度失败"))
            return {"CANCELLED"}

        _finish_modeling(context, obj)
        if self.split_outer_inner and abs(res["outer_thickness_m"] - res["inner_thickness_m"]) > 1e-5:
            thick_txt = f"外圈 {res['outer_thickness_m']*100:g}cm / 内圈 {res['inner_thickness_m']*100:g}cm"
        else:
            thick_txt = f"厚 {res['outer_thickness_m']*100:g}cm"
        back_txt = "背面封口" if res["fill_back"] else "背面敞开"
        extra_parts = []
        if res.get("detached_copy"):
            extra_parts.append("已复制为独立饰条")
        skipped_closed = int(res.get("skipped_closed_islands", 0))
        if skipped_closed > 0:
            extra_parts.append(f"已跳过 {skipped_closed} 个封闭立体")
        hints = (get_cached_health_report(obj) or {}).get("rim_hints")
        extra_parts.append(hints[0] if hints else _format_uv_status(res.get("mapped_uv"), has_trim, label="UV 已映射"))
        extra_txt = "，".join(extra_parts)
        inst_txt = _format_instance_suffix(detached, affected)
        quick_edit.report(self, context,
            {"WARNING"} if hints else {"INFO"},
            f"已增加厚度（{thick_txt}，{back_txt}，新增 {res['rim_faces']} 侧壁面 + {res['back_faces']} 背面，{extra_txt}{inst_txt}）",
        )
        return {"FINISHED"}


class TSS_OT_path_strip(bpy.types.Operator):
    bl_idname = "tss.path_strip"
    bl_label = "曲线"
    bl_description = "沿选中的曲线物体或编辑模式连续边链一键生成等宽纯四边 Trim 条带（支持拱门/S 形曲线/闭合环，UV 自动打直无接缝）"
    bl_options = {"REGISTER", "UNDO"}

    snap_to_region_width: BoolProperty(
        name="宽度吸附区块",
        description="自动采用当前选中 Trim 区块的物理带宽作为条带宽度",
        default=True,
    )
    width_m: FloatProperty(
        name="条带宽度",
        default=0.25,
        min=0.005,
        max=5.0,
        precision=3,
        subtype="DISTANCE",
        unit="LENGTH",
    )
    align: EnumProperty(
        name="路径对齐",
        items=[
            ("CENTER", "居中", "路径位于条带中心线"),
            ("LEFT", "偏左", "条带铺在路径左侧"),
            ("RIGHT", "偏右", "条带铺在路径右侧"),
        ],
        default="CENTER",
    )
    flip_normal: BoolProperty(name="翻转法线", default=False)
    curve_resolution: IntProperty(
        name="曲线分段",
        description="为 0 时沿用曲线自身分辨率；大于 0 时按指定段数重采样曲线",
        default=0,
        min=0,
        max=64,
    )
    make_single_user: BoolProperty(
        name="仅作用于当前物体（独立网格）",
        description="编辑模式下共用网格时，勾选后先复制为独立网格再生成",
        default=False,
    )
    region_id: IntProperty(name="区块 ID", default=0, min=0, options={"HIDDEN"})

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return bool(obj is not None and obj.type in ("CURVE", "MESH"))

    def draw(self, context):
        col = self.layout.column(align=True)
        col.prop(self, "snap_to_region_width")
        sub = col.column(align=True)
        sub.enabled = not self.snap_to_region_width
        sub.prop(self, "width_m")
        row_al = col.row(align=True)
        row_al.prop(self, "align", expand=True)
        col.prop(self, "flip_normal")
        obj = getattr(context, "active_object", None)
        if obj is not None and obj.type == "CURVE":
            col.prop(self, "curve_resolution")
        elif obj is not None and obj.mode == "EDIT":
            _draw_linked_mesh_notice(col, context, self)

    def execute(self, context):
        obj = evaluated_active_object(context)
        props = context.scene.tss_settings
        lay_res = resolve_modeling_layout(context.scene, obj if (obj and obj.type == "MESH") else None)
        if not lay_res.get("ok"):
            self.report({"WARNING"}, lay_res.get("error", "贴图布局不可读"))
            return {"CANCELLED"}
        layout = lay_res["layout"]
        has_trim = lay_res["has_trim"]

        detached, affected, orig_data = (
            detach_linked_mesh_if_requested(obj, self.make_single_user)
            if (obj and obj.type == "MESH" and obj.mode == "EDIT")
            else (False, 1, None)
        )
        rid = int(self.region_id) if int(self.region_id) > 0 else int(props.active_region_id)
        res = create_path_strip(
            context,
            obj,
            layout,
            width_m=self.width_m,
            snap_to_region_width=self.snap_to_region_width,
            align=self.align,
            flip_normal=self.flip_normal,
            curve_resolution=self.curve_resolution,
            region_id=rid,
            image=props.active_image,
            uv_layer_name=props.target_uv_layer,
            repeat_mode=props.repeat_mode,
            anchor_mode=props.anchor_mode,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.effective_uv_limit,
            auto_assign_material=props.auto_assign_material,
        )
        if not res.get("ok"):
            if detached:
                restore_linked_mesh_copy(obj, orig_data)
            self.report({"WARNING"}, res.get("error", "曲线条带生成失败"))
            return {"CANCELLED"}

        if context.active_object is not None and context.active_object.type == "MESH":
            _finish_modeling(context, context.active_object)
        else:
            mark_dirty(immediate=True)
            tag_redraw_all(context)
        uv_txt = _format_uv_status(res.get("mapped_uv"), has_trim, label="UV 已打直")
        inst_txt = _format_instance_suffix(detached, affected)
        self.report(
            {"INFO"},
            f"已沿曲线生成 {res['face_count']} 面条带（宽 {res['width_m']*100:g}cm，总长 {res['total_length_m']:g}m，{uv_txt}{inst_txt}）",
        )
        return {"FINISHED"}


class TSS_OT_circular_ring(quick_edit.QuickParameters, bpy.types.Operator):
    bl_idname = "tss.circular_ring"
    bl_label = "圆环"
    bl_description = "将选中的平面条带原地弯成纯四边圆环条带（或沿选中圆边生成独立同心环，不焊接 / 空选新建），保持圆环形态并匹配二方平铺像素密度"
    bl_options = {"REGISTER", "UNDO"}

    segments: IntProperty(
        name="圆周分段",
        description="圆环圆周方向的四边面段数",
        default=32,
        min=6,
        max=256,
    )
    angle_deg: FloatProperty(
        name="圆心角",
        description="360° 时自动首尾焊接闭合，小于 360° 时生成圆弧条带（如 180° 圆拱正立面）",
        default=360.0,
        min=5.0,
        max=360.0,
        precision=1,
    )
    snap_to_period: BoolProperty(
        name="周长吸附贴图周期",
        description="360° 闭合时自动将中径周长微调为贴图周期整数倍，确保首尾接缝花纹零错位",
        default=True,
    )
    override_radius: BoolProperty(
        name="自定义中径半径",
        description="开启后手动指定圆环中径半径，而非沿用原条带长度",
        default=False,
    )
    radius_m: FloatProperty(
        name="中径半径",
        default=0.75,
        min=0.02,
        max=50.0,
        precision=3,
        subtype="DISTANCE",
        unit="LENGTH",
    )
    override_width: BoolProperty(
        name="自定义环宽",
        description="开启后手动指定圆环宽度，而非沿用原条带或区块物理宽度",
        default=False,
    )
    width_m: FloatProperty(
        name="环宽",
        default=0.25,
        min=0.005,
        max=10.0,
        precision=3,
        subtype="DISTANCE",
        unit="LENGTH",
    )
    extend_side: EnumProperty(
        name="续接方向",
        description="选中已有圆边续接同心圆环时的延伸方向",
        items=[
            ("AUTO", "自动", "内圈向内、外圈向外自动判断"),
            ("OUTWARD", "向外", "沿所选圆边向外扩一圈"),
            ("INWARD", "向内", "沿所选圆边向内缩一圈"),
        ],
        default="AUTO",
    )
    flip_normal: BoolProperty(name="翻转法线", default=False)
    make_single_user: BoolProperty(
        name="仅作用于当前物体（独立网格）",
        description="编辑模式下共用网格时，勾选后先复制为独立网格再修改",
        default=False,
    )
    region_id: IntProperty(name="区块 ID", default=0, min=0, options={"HIDDEN"})

    @classmethod
    def poll(cls, context):
        return bool(context.scene is not None)

    def draw(self, context):
        col = self.layout.column(align=True)
        col.prop(self, "segments")
        col.prop(self, "angle_deg", text="角度 (°)")
        if abs(self.angle_deg - 360.0) < 1e-3:
            col.prop(self, "snap_to_period")
        col.prop(self, "override_radius")
        if self.override_radius:
            col.prop(self, "radius_m")
        col.prop(self, "override_width")
        if self.override_width:
            col.prop(self, "width_m")
        row_side = col.row(align=True)
        row_side.prop(self, "extend_side", expand=True)
        col.prop(self, "flip_normal")
        obj = getattr(context, "active_object", None)
        if obj is not None and obj.type == "MESH" and obj.mode == "EDIT":
            _draw_linked_mesh_notice(col, context, self)

    def execute(self, context):
        obj = evaluated_active_object(context)
        props = context.scene.tss_settings
        lay_res = resolve_modeling_layout(context.scene, obj if (obj and obj.type == "MESH") else None)
        if not lay_res.get("ok"):
            quick_edit.report(self, context, {"WARNING"}, lay_res.get("error", "贴图布局不可读"))
            return {"CANCELLED"}
        layout = lay_res["layout"]
        has_trim = lay_res["has_trim"]

        detached, affected, orig_data = (
            detach_linked_mesh_if_requested(obj, self.make_single_user)
            if (obj and obj.type == "MESH" and obj.mode == "EDIT")
            else (False, 1, None)
        )
        rid = int(self.region_id) if int(self.region_id) > 0 else int(props.active_region_id)
        res = build_circular_ring(
            context,
            obj,
            layout,
            segments=self.segments,
            angle_deg=self.angle_deg,
            snap_to_period=self.snap_to_period,
            radius_m=self.radius_m if self.override_radius else None,
            width_m=self.width_m if self.override_width else None,
            extend_side=self.extend_side,
            flip_normal=self.flip_normal,
            region_id=rid,
            image=props.active_image,
            uv_layer_name=props.target_uv_layer,
            repeat_mode=props.repeat_mode,
            anchor_mode=props.anchor_mode,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.effective_uv_limit,
            auto_assign_material=props.auto_assign_material,
        )
        if not res.get("ok"):
            if detached:
                restore_linked_mesh_copy(obj, orig_data)
            quick_edit.report(self, context, {"WARNING"}, res.get("error", "圆环生成失败"))
            return {"CANCELLED"}

        active_ob = context.active_object
        if active_ob is not None and active_ob.type == "MESH":
            _finish_modeling(context, active_ob)
        else:
            mark_dirty(immediate=True)
            tag_redraw_all(context)
        uv_txt = _format_uv_status(res.get("mapped_uv"), has_trim, label="UV 已同步")
        inst_txt = _format_instance_suffix(detached, affected)
        quick_edit.report(
            self,
            context,
            {"INFO"},
            f"已生成圆环（内径 {res['inner_radius_m']*2:g}m / 外径 {res['outer_radius_m']*2:g}m，{res['segments']} 段，{uv_txt}{inst_txt}）",
        )
        return {"FINISHED"}


class TSS_OT_circular_disc(quick_edit.QuickParameters, bpy.types.Operator):
    bl_idname = "tss.circular_disc"
    bl_label = "圆形"
    bl_description = "将独立面片转为纯四边网格填充圆形面片（或沿闭合圆边生成独立圆片，不焊接 / 空选新建），按半径/直径匹配像素密度 UV"
    bl_options = {"REGISTER", "UNDO"}

    segments: IntProperty(
        name="圆周分段",
        description="外圈顶点数（自动取偶数以生成 0 三角极点纯四边网格）",
        default=32,
        min=8,
        max=256,
        step=2,
    )
    override_radius: BoolProperty(
        name="自定义半径",
        description="开启后手动指定圆形半径，而非自动内切于原面片或区块尺寸",
        default=False,
    )
    radius_m: FloatProperty(
        name="半径",
        default=0.5,
        min=0.01,
        max=50.0,
        precision=3,
        subtype="DISTANCE",
        unit="LENGTH",
    )
    flip_normal: BoolProperty(name="翻转法线", default=False)
    make_single_user: BoolProperty(
        name="仅作用于当前物体（独立网格）",
        description="编辑模式下共用网格时，勾选后先复制为独立网格再修改",
        default=False,
    )
    region_id: IntProperty(name="区块 ID", default=0, min=0, options={"HIDDEN"})

    @classmethod
    def poll(cls, context):
        return bool(context.scene is not None)

    def draw(self, context):
        col = self.layout.column(align=True)
        col.prop(self, "segments")
        col.prop(self, "override_radius")
        if self.override_radius:
            col.prop(self, "radius_m")
        col.prop(self, "flip_normal")
        obj = getattr(context, "active_object", None)
        if obj is not None and obj.type == "MESH" and obj.mode == "EDIT":
            _draw_linked_mesh_notice(col, context, self)

    def execute(self, context):
        obj = evaluated_active_object(context)
        props = context.scene.tss_settings
        lay_res = resolve_modeling_layout(context.scene, obj if (obj and obj.type == "MESH") else None)
        if not lay_res.get("ok"):
            quick_edit.report(self, context, {"WARNING"}, lay_res.get("error", "贴图布局不可读"))
            return {"CANCELLED"}
        layout = lay_res["layout"]
        has_trim = lay_res["has_trim"]

        detached, affected, orig_data = (
            detach_linked_mesh_if_requested(obj, self.make_single_user)
            if (obj and obj.type == "MESH" and obj.mode == "EDIT")
            else (False, 1, None)
        )
        rid = int(self.region_id) if int(self.region_id) > 0 else int(props.active_region_id)
        res = build_circular_disc(
            context,
            obj,
            layout,
            segments=self.segments,
            radius_m=self.radius_m if self.override_radius else None,
            flip_normal=self.flip_normal,
            region_id=rid,
            image=props.active_image,
            uv_layer_name=props.target_uv_layer,
            repeat_mode=props.repeat_mode,
            anchor_mode=props.anchor_mode,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.effective_uv_limit,
            auto_assign_material=props.auto_assign_material,
        )
        if not res.get("ok"):
            if detached:
                restore_linked_mesh_copy(obj, orig_data)
            quick_edit.report(self, context, {"WARNING"}, res.get("error", "圆形面片生成失败"))
            return {"CANCELLED"}

        active_ob = context.active_object
        if active_ob is not None and active_ob.type == "MESH":
            _finish_modeling(context, active_ob)
        else:
            mark_dirty(immediate=True)
            tag_redraw_all(context)
        uv_txt = _format_uv_status(res.get("mapped_uv"), has_trim, label="UV 已按像素密度同步")
        inst_txt = _format_instance_suffix(detached, affected)
        warn_txt = f" | {res['warnings'][0]}" if res.get("warnings") else ""
        quick_edit.report(
            self,
            context,
            {"INFO"},
            f"已生成圆形面片（直径 {res['diameter_m']:g}m，{res['face_count']} 纯四边面，{uv_txt}{inst_txt}）{warn_txt}",
        )
        return {"FINISHED"}


class TSS_OT_match_ring_disc(quick_edit.QuickParameters, bpy.types.Operator):
    bl_idname = "tss.match_ring_disc"
    bl_label = "匹配环圆"
    bl_description = "一键将圆片匹配到圆环内径（圆环及二方UV不动）或将圆环内径匹配到圆片外径（保持环宽并重算像素密度UV），支持同物体两岛或双物体"
    bl_options = {"REGISTER", "UNDO"}

    direction: EnumProperty(
        name="匹配方向",
        items=[
            ("DISC_TO_RING", "圆片 → 圆环", "移动并缩放圆片贴合圆环内径，圆环与二方UV保持不变"),
            ("RING_TO_DISC", "圆环 → 圆片", "移动并调整圆环内径贴合圆片外径（保持环宽），重算圆环与圆片像素密度UV"),
        ],
        default="DISC_TO_RING",
    )
    align_plane: BoolProperty(
        name="对齐中心与平面",
        description="同时对齐圆心坐标与法线平面；关闭时仅原地缩放尺寸",
        default=True,
    )

    make_single_user: BoolProperty(
        name="仅修改匹配对象（独立网格）",
        description="复制要修改的共享网格，保留其他关联实例",
        default=False,
    )

    @staticmethod
    def _meshes(context):
        source = context.objects_in_mode if context.mode == "EDIT_MESH" else context.selected_objects
        objs = [ob for ob in source if ob.type == "MESH"]
        if not objs and context.active_object and context.active_object.type == "MESH":
            objs = [context.active_object]
        return objs

    @classmethod
    def poll(cls, context):
        return bool(cls._meshes(context))

    def invoke(self, context, event):
        if any(obj.data.users > 1 for obj in self._meshes(context)):
            return context.window_manager.invoke_props_dialog(self, width=390)
        return self.execute(context)

    def draw(self, context):
        col = self.layout.column(align=True)
        row = col.row(align=True)
        row.prop(self, "direction", expand=True)
        col.prop(self, "align_plane")
        shared = [ob for ob in self._meshes(context) if ob.data.users > 1]
        if shared or self.make_single_user:
            for ob in shared:
                col.label(text=f"{ob.name} 共用网格，修改会影响 {ob.data.users} 个实例", icon="LINKED")
            col.prop(self, "make_single_user")

    def execute(self, context):
        objs = self._meshes(context)
        props = context.scene.tss_settings
        ref_obj = objs[0] if objs else None
        lay_res = resolve_modeling_layout(context.scene, ref_obj)
        if not lay_res.get("ok"):
            quick_edit.report(self, context, {"WARNING"}, lay_res.get("error", "贴图布局不可读"))
            return {"CANCELLED"}
        layout = lay_res["layout"]

        res = match_ring_and_disc(
            context,
            objs,
            layout,
            direction=self.direction,
            align_plane=self.align_plane,
            make_single_user=self.make_single_user,
            uv_layer_name=props.target_uv_layer,
            repeat_mode=props.repeat_mode,
            anchor_mode=props.anchor_mode,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.effective_uv_limit,
        )
        if not res.get("ok"):
            quick_edit.report(self, context, {"WARNING"}, res.get("error", "环圆匹配失败"))
            return {"CANCELLED"}

        for ob in objs:
            _finish_modeling(context, ob)
        dir_txt = "圆片已匹配到圆环内径" if self.direction == "DISC_TO_RING" else "圆环内径已匹配到圆片"
        warn_txt = "".join(f" | {msg}" for msg in res["warnings"])
        uv_txt = "UV 已按像素密度同步" if res["mapped_uv"] else "未绑定区块，未更新 UV"
        quick_edit.report(
            self,
            context,
            {"INFO"},
            f"{dir_txt}（匹配直径 {res['matched_diameter_m']:g}m，{uv_txt}）{warn_txt}",
        )
        return {"FINISHED"}


CLASSES = (
    TSS_OT_strip_turn,
    TSS_OT_strip_to_tube,
    TSS_OT_select_rim,
    TSS_OT_trim_solidify,
    TSS_OT_trim_bevel,
    TSS_OT_path_strip,
    TSS_OT_circular_ring,
    TSS_OT_circular_disc,
    TSS_OT_match_ring_disc,
    TSS_OT_create_trim_frame,
    TSS_OT_snap_rotate,
    TSS_OT_mirror_trim,
)
