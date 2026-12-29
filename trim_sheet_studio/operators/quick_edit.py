"""Scoped quick tools. Never own a modal loop or replace user keymaps."""
import bmesh
import bpy
from bpy.props import EnumProperty, FloatProperty

from . import evaluated_active_object
from ..viewport.batch_cache import mark_dirty
from ..core.bevel_edit import (
    capture_edit_snapshot,
    capture_pre_bevel_state,
    collect_bevel_face_indices,
    convert_selected_square_corners_to_miter,
    postprocess_native_bevel,
    restore_edit_snapshot,
)
from ..core.layout_service import get_image_sheet_id
from ..core.modeling_preflight import resolve_modeling_layout
from ..core.region_assign import select_faces_by_indices
from ..core.turn_edit import edit_turn_tip, inspect_tip
from ..utils.uv_compat import tag_redraw_all

TOOLS = (
    ("strip_turn", "转折", "选端边", "CURVE_PATH"),
    ("strip_to_tube", "圆管", "选面", "MESH_CYLINDER"),
    ("trim_solidify", "厚度", "选面", "MOD_SOLIDIFY"),
    ("trim_bevel", "倒角", "选边或方角", "MOD_BEVEL"),
)
_session = {}


def _owner(context):
    obj = context.edit_object
    if (not obj or context.mode != "EDIT_MESH" or not context.area
            or context.area.type != "VIEW_3D" or not context.window):
        return None
    return (context.window.as_pointer(), context.area.as_pointer(), obj.as_pointer(), obj.data.as_pointer())


def active_tool(context):
    if _session and _owner(context) == _session["owner"]:
        return _session["tool"]
    return ""


def bevel_has_snapshot(context):
    return (
        active_tool(context) == "trim_bevel"
        and bool(_session.get("bevel_applied"))
        and _session.get("bevel_initial_bm") is not None
    )


def feedback(context):
    return _session.get("message", ("", False)) if active_tool(context) else ("", False)


def _set_feedback(context, message, error=False):
    if active_tool(context):
        _session["message"] = (message, bool(error))
        if context.area:
            context.area.tag_redraw()


def report(operator, context, level, message):
    original = message
    if active_tool(context):
        error = "WARNING" in level and not message.startswith("已")
        if error and context.edit_object:
            mesh = context.edit_object.data
            tool = active_tool(context)
            if tool == "strip_turn" and not mesh.total_edge_sel:
                message = "请选择一条末端边"
            elif tool == "trim_bevel" and not (mesh.total_edge_sel or mesh.total_vert_sel or mesh.total_face_sel):
                message = "请选择要倒角的边、顶点或方角面"
            elif tool in {"trim_solidify", "strip_to_tube"} and not mesh.total_face_sel:
                message = "请选择要加厚的面" if tool == "trim_solidify" else "请选择要卷成管的面"
        elif "INFO" in level:
            if message.startswith("快速转折"):
                message = "转折完成，已闭合" if "已闭合" in message else "转折完成"
            elif message.startswith("已卷成"):
                message = "已卷成圆管"
            elif message.startswith("已完成 Trim"):
                message = "倒角完成"
            elif message.startswith("已增加厚度"):
                message = "加厚完成"
        _session["message"] = (message, error)
        if context.area:
            context.area.tag_redraw()
    operator.report(level, original)


def _last(wm):
    ops = wm.operators
    return ops[-1] if ops else None


def _token(op):
    return (op.bl_idname, op.as_pointer()) if op else None


def _bevel_signature(op):
    if op is None or op.bl_idname != "MESH_OT_bevel":
        return None
    p = op.properties
    return (
        op.as_pointer(),
        round(float(getattr(p, "offset", 0.0)), 6),
        round(float(getattr(p, "offset_pct", 0.0)), 4),
        int(getattr(p, "segments", 1)),
        round(float(getattr(p, "profile", 0.5)), 4),
        str(getattr(p, "affect", "EDGES")),
        str(getattr(p, "offset_type", "OFFSET")),
        bool(getattr(p, "clamp_overlap", False)),
        bool(getattr(p, "loop_slide", True)),
        str(getattr(p, "miter_outer", "")),
        str(getattr(p, "miter_inner", "")),
        str(getattr(p, "profile_type", "")),
        bool(getattr(p, "harden_normals", False)),
        bool(getattr(p, "mark_seam", False)),
        bool(getattr(p, "mark_sharp", False)),
    )


def _remember_undo(*_):
    if _session:
        last = _last(bpy.context.window_manager)
        _session["last"] = _token(last)
        _session["skip_history"] = True
        if _session.get("tool") == "trim_bevel":
            _session["bevel_sig"] = _bevel_signature(last)


def _remember_redo(*_):
    if _session:
        last = _last(bpy.context.window_manager)
        _session["last"] = _token(last)
        _session["skip_history"] = True
        if _session.get("tool") == "trim_bevel" and last and last.bl_idname == "MESH_OT_bevel":
            # Re-straighten UVs cleanly when the user redoes a native bevel step.
            _session["bevel_sig"] = None


def _move_tool(name):
    if bpy.app.background:
        return
    try:
        bpy.ops.wm.tool_set_by_id(name=name, space_type="VIEW_3D")
    except (RuntimeError, TypeError):
        pass


def _free_bevel_snapshot():
    snap = _session.pop("bevel_initial_bm", None)
    if snap is not None:
        try:
            snap.free()
        except ReferenceError:
            pass


def reset(*_, restore=False):
    if restore and _session.get("previous") and active_tool(bpy.context):
        current = bpy.context.workspace.tools.from_space_view3d_mode("EDIT_MESH")
        if current and current.idname == "builtin.move":
            _move_tool(_session["previous"])
    _free_bevel_snapshot()
    _session.clear()
    if bpy.app.timers.is_registered(_check_translation):
        bpy.app.timers.unregister(_check_translation)
    if _remember_undo in bpy.app.handlers.undo_post:
        bpy.app.handlers.undo_post.remove(_remember_undo)
    if _remember_redo in bpy.app.handlers.redo_post:
        bpy.app.handlers.redo_post.remove(_remember_redo)


def _process_confirmed_native_bevel(ctx, last):
    """In-place post-process after native MESH_OT_bevel without pushing any Undo operator."""
    sig = _bevel_signature(last)
    if sig is None or sig == _session.get("bevel_sig"):
        return
    obj = ctx.edit_object
    if obj is None or obj.type != "MESH" or obj.mode != "EDIT":
        return
    props = ctx.scene.tss_settings
    lay_res = resolve_modeling_layout(ctx.scene, obj)
    layout = lay_res["layout"] if lay_res.get("ok") else None
    res = postprocess_native_bevel(
        obj,
        layout,
        pre_state=_session.get("bevel_pre_state"),
        fallback_region_id=int(props.active_region_id),
        image=props.active_image,
        uv_layer_name=props.target_uv_layer,
        repeat_mode=props.repeat_mode,
        anchor_mode=props.anchor_mode,
        strip_scale_mode=props.strip_scale_mode,
        keep_uv_in_01=props.effective_uv_limit,
    )
    _session["bevel_sig"] = sig
    if res.get("ok"):
        _session["bevel_applied"] = True
        warns = res.get("warnings") or []
        if warns:
            _set_feedback(ctx, warns[0], error=True)
        elif not lay_res.get("ok"):
            _set_feedback(ctx, lay_res.get("error", "布局不可读"), error=True)
        elif layout is None:
            _set_feedback(ctx, f"倒角完成（{res['count']} 面，未配置 Trim 图组）", error=False)
        else:
            _set_feedback(ctx, f"倒角完成（{res['count']} 面，UV 已打直）", error=False)
        mark_dirty(immediate=True)
        tag_redraw_all(ctx)


def _check_translation():
    # Constant work while idle. Never read a live BMesh while Blender is
    # transforming or beveling it. Only a confirmed op triggers post-processing.
    if not _session:
        return None
    ctx = bpy.context
    win_id, area_id, _, _ = _session["owner"]
    wm = ctx.window_manager
    win = next((w for w in wm.windows if w.as_pointer() == win_id), None)
    area = next((a for a in win.screen.areas if a.as_pointer() == area_id), None) if win else None
    region = next((r for r in area.regions if r.type == "WINDOW"), None) if area else None
    if not region or area.type != "VIEW_3D":
        reset()
        return None
    with ctx.temp_override(window=win, area=area, region=region):
        if not active_tool(ctx):
            reset()
            area.tag_redraw()
            return None
        tool = _session["tool"]
        if tool not in {"strip_turn", "trim_bevel"}:
            return .4
        if any(op.bl_idname.startswith(("TRANSFORM_OT_", "MESH_OT_", "UV_OT_"))
               for op in getattr(win, "modal_operators", ())):
            return .08
        last = _last(wm)
        token = _token(last)
        if tool == "trim_bevel":
            if last and last.bl_idname == "MESH_OT_bevel":
                _process_confirmed_native_bevel(ctx, last)
            return .08 if _session else None
        if _session.pop("skip_history", False):
            _session["last"] = token
        if token != _session["last"]:
            _session["last"] = token
            if last and last.bl_idname == "TRANSFORM_OT_translate":
                info = inspect_tip(ctx.edit_object)
                if info:
                    wm.tss_end_length = info[0]
                    if info[1] and _session["auto"]:
                        bpy.ops.tss.finish_turn_move("EXEC_DEFAULT", True)
    return .10 if _session else None


def record_turn(context, operator, result):
    if active_tool(context) == "strip_turn":
        _session["auto"] = (not result["closed"] and operator.closure_mode != "OPEN"
                            and operator.turn_style == "SQUARE_CORNER" and operator.corner_placement == "INSET")
        context.window_manager.tss_end_length = result["outer_length_m"]


class TSS_OT_quick_mode(bpy.types.Operator):
    bl_idname = "tss.quick_mode"
    bl_label = "快速建模模式"
    bl_description = "切换工具后选边或面执行；倒角模式支持 Ctrl+B 原生倒角与取消还原。再点同一工具或 Esc 退出"

    tool: EnumProperty(items=[("EXIT", "退出", "")] + [(k, label, hint) for k, label, hint, _ in TOOLS],
                       options={"SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        if _owner(context) is not None:
            return True
        obj = context.active_object
        return bool(context.area and context.area.type == "VIEW_3D" and context.mode == "OBJECT"
                    and obj and obj.type == "MESH" and obj.select_get() and bpy.ops.object.mode_set.poll())

    def execute(self, context):
        if context.mode == "OBJECT":
            if self.tool == "EXIT":
                return {"CANCELLED"}
            if len(context.selected_objects) != 1:
                self.report({"WARNING"}, "请先选择一个网格物体")
                return {"CANCELLED"}
            if bpy.ops.object.mode_set(mode="EDIT") != {"FINISHED"}:
                return {"CANCELLED"}
        old = active_tool(context)
        reset(restore=True)
        if self.tool != "EXIT" and self.tool != old:
            mode = "EDGE" if self.tool in {"strip_turn", "trim_bevel"} else "FACE"
            bpy.ops.mesh.select_mode(type=mode)
            last = _last(context.window_manager)
            _session.update(
                owner=_owner(context),
                tool=self.tool,
                auto=True,
                last=_token(last),
                bevel_sig=_bevel_signature(last) if self.tool == "trim_bevel" else None,
                bevel_applied=False,
            )
            if self.tool == "strip_turn" and not bpy.app.background:
                current = context.workspace.tools.from_space_view3d_mode("EDIT_MESH")
                if current and current.idname != "builtin.move":
                    _session["previous"] = current.idname
                    _move_tool("builtin.move")
            if self.tool == "trim_bevel":
                obj = context.edit_object
                if obj is not None:
                    sx, sy, sz = (abs(s) for s in obj.scale)
                    if min(sx, sy, sz) > 1e-6 and max(sx, sy, sz) / min(sx, sy, sz) > 1.02:
                        _session["message"] = ("提示：物体存在非均匀缩放，建议先应用缩放", False)
            bpy.app.handlers.undo_post.append(_remember_undo)
            bpy.app.handlers.redo_post.append(_remember_redo)
            bpy.app.timers.register(_check_translation, first_interval=.08 if self.tool == "trim_bevel" else .10)
        tag_redraw_all(context)
        return {"FINISHED"}


class TSS_OT_quick_bevel(bpy.types.Operator):
    bl_idname = "tss.quick_bevel"
    bl_label = "执行倒角"
    bl_description = "直接调用 Blender 原生交互式倒角（Ctrl+B），确认后自动打直平铺 UV 并保持 F9 面板可调；选中方角面时自动转斜边倒角"
    bl_options = {"INTERNAL"}

    @classmethod
    def poll(cls, context):
        return bool(active_tool(context) == "trim_bevel" and context.edit_object is not None)

    def _prepare(self, context):
        obj = evaluated_active_object(context)
        if obj is None or obj.type != "MESH" or obj.mode != "EDIT":
            return None, "请在编辑模式下使用倒角"
        mesh = obj.data
        if not (mesh.total_edge_sel or mesh.total_vert_sel or mesh.total_face_sel):
            return None, "请选择要倒角的边、顶点或方角面"
        # Capture the pre-first-bevel snapshot right before the first bevel that modifies geometry.
        if not _session.get("bevel_applied"):
            _free_bevel_snapshot()
            _session["bevel_initial_bm"] = capture_edit_snapshot(obj)
        converted = convert_selected_square_corners_to_miter(obj)
        if converted:
            _session["bevel_applied"] = True
            context.tool_settings.mesh_select_mode = (False, True, False)
            bpy.ops.ed.undo_push(message="方角转斜角")
        _session["bevel_pre_state"] = capture_pre_bevel_state(obj)
        _session["bevel_sig"] = None
        return obj, ""

    def invoke(self, context, event):
        obj, err = self._prepare(context)
        if err:
            _set_feedback(context, err, error=True)
            self.report({"WARNING"}, err)
            return {"CANCELLED"}
        # Must invoke inside VIEW_3D WINDOW region when triggered from the N-panel button.
        win = context.window
        area = context.area
        win_region = next((r for r in area.regions if r.type == "WINDOW"), None) if area else None
        if bpy.app.background or not win_region:
            ret = bpy.ops.mesh.bevel("EXEC_DEFAULT", True, offset=0.05, segments=1)
            if "FINISHED" in ret:
                _process_confirmed_native_bevel(context, _last(context.window_manager))
            return ret
        with context.temp_override(window=win, area=area, region=win_region):
            return bpy.ops.mesh.bevel("INVOKE_DEFAULT", True)

    def execute(self, context):
        obj, err = self._prepare(context)
        if err:
            _set_feedback(context, err, error=True)
            self.report({"WARNING"}, err)
            return {"CANCELLED"}
        ret = bpy.ops.mesh.bevel("EXEC_DEFAULT", True, offset=0.05, segments=1)
        if "FINISHED" in ret:
            _process_confirmed_native_bevel(context, _last(context.window_manager))
        return ret


class TSS_OT_cancel_bevel(bpy.types.Operator):
    bl_idname = "tss.cancel_bevel"
    bl_label = "取消倒角"
    bl_description = "还原到进入倒角模式后第一次生成倒角前的最初形态（可按 Ctrl+Z 撤销本次还原）"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return bevel_has_snapshot(context)

    def execute(self, context):
        obj = evaluated_active_object(context)
        snap = _session.get("bevel_initial_bm")
        if obj is None or obj.type != "MESH" or obj.mode != "EDIT" or snap is None:
            self.report({"WARNING"}, "没有可还原的倒角前快照")
            return {"CANCELLED"}
        if not restore_edit_snapshot(obj, snap):
            self.report({"WARNING"}, "还原倒角前状态失败")
            return {"CANCELLED"}
        modes = bmesh.from_edit_mesh(obj.data).select_mode
        context.tool_settings.mesh_select_mode = tuple(m in modes for m in ("VERT", "EDGE", "FACE"))
        _free_bevel_snapshot()
        _session["bevel_applied"] = False
        _session["bevel_pre_state"] = None
        _session["bevel_sig"] = _bevel_signature(_last(context.window_manager))
        _set_feedback(context, "已还原到倒角前的最初形态", error=False)
        self.report({"INFO"}, "已还原到倒角前的最初形态")
        mark_dirty(immediate=True)
        tag_redraw_all(context)
        return {"FINISHED"}


class TSS_OT_select_bevel(bpy.types.Operator):
    bl_idname = "tss.select_bevel"
    bl_label = "选中倒角/同区块面"
    bl_description = "一键选中倒角生成的面，或按当前选中面/当前区块选中所有同类区块面，便于替换贴图区块"
    bl_options = {"REGISTER", "UNDO"}

    scope: EnumProperty(
        name="范围",
        items=[
            ("BEVEL", "倒角面", "选中当前连通结构中所有倒角生成的面"),
            ("SAME_REGION", "同区块面", "选中与当前面同属一个 Trim 区块的所有面"),
        ],
        default="BEVEL",
    )

    @classmethod
    def poll(cls, context):
        return context.mode == "EDIT_MESH" and context.active_object is not None

    def execute(self, context):
        obj = context.active_object
        props = context.scene.tss_settings
        sid = get_image_sheet_id(props.active_image, persist=False) if props.active_image else 0
        indices, err = collect_bevel_face_indices(
            obj,
            scope_mode=self.scope,
            fallback_region_id=int(props.active_region_id),
            fallback_sheet_id=sid,
        )
        if err:
            report(self, context, {"WARNING"}, err)
            return {"CANCELLED"}
        select_faces_by_indices(obj, indices)
        mark_dirty(immediate=True)
        tag_redraw_all(context)
        kind = "倒角面" if self.scope == "BEVEL" else "同区块面"
        report(self, context, {"INFO"}, f"已选中 {len(indices)} 个{kind}，可点击贴图区块替换")
        return {"FINISHED"}


class TSS_OT_quick_key(bpy.types.Operator):
    bl_idname = "tss.quick_key"
    bl_label = "执行快速建模"
    bl_options = {"INTERNAL"}

    @classmethod
    def poll(cls, context):
        return bool(active_tool(context) and context.region and context.region.type == "WINDOW")

    def invoke(self, context, event):
        if event.type == "ESC":
            reset(restore=True)
            tag_redraw_all(context)
            return {"FINISHED"}
        tool = active_tool(context)
        if tool == "trim_bevel":
            return bpy.ops.tss.quick_bevel("INVOKE_DEFAULT")
        # The explicit undo flag keeps the real modeling operator in F9.
        return getattr(bpy.ops.tss, tool)("INVOKE_DEFAULT", True)


class _Tip:
    @classmethod
    def poll(cls, context):
        return active_tool(context) == "strip_turn"

    def apply(self, context, length):
        obj = evaluated_active_object(context)
        props = context.scene.tss_settings
        data = resolve_modeling_layout(context.scene, obj)
        try:
            if not data["ok"]:
                raise ValueError(data["error"])
            changed = edit_turn_tip(
                obj, data["layout"], length=length, close=_session["auto"],
                uv_layer_name=props.target_uv_layer, repeat_mode=props.repeat_mode,
                anchor_mode=props.anchor_mode, strip_scale_mode=props.strip_scale_mode,
                keep_uv_in_01=props.effective_uv_limit,
            )
        except (ValueError, RuntimeError) as exc:
            if length is not None:
                report(self, context, {"WARNING"}, str(exc))
            return {"CANCELLED"}
        if not changed:
            return {"CANCELLED"}
        report(self, context, {"INFO"}, "已闭合矩形并焊接接缝" if length is None else f"已调整转折长度至 {changed:g} m")
        context.window_manager.tss_end_length = changed
        mark_dirty(immediate=True)
        tag_redraw_all(context)
        return {"FINISHED"}


class TSS_OT_finish_turn_move(_Tip, bpy.types.Operator):
    bl_idname = "tss.finish_turn_move"
    bl_label = "转折自动收口"
    bl_options = {"INTERNAL", "UNDO"}

    def execute(self, context):
        return self.apply(context, None)


class TSS_OT_set_turn_length(_Tip, bpy.types.Operator):
    bl_idname = "tss.set_turn_length"
    bl_label = "调整转折外沿总长"
    bl_description = "按当前开口端边和上一方角调整长度，包含一个带宽"
    bl_options = {"REGISTER", "UNDO"}

    length: FloatProperty(name="转折长度（含拐角）", subtype="DISTANCE", min=.0001, default=1.0, precision=3)

    def invoke(self, context, event):
        self.length = context.window_manager.tss_end_length
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        return self.apply(context, self.length)


def settings_operator(context):
    tool = active_tool(context)
    last = _last(context.window_manager)
    if last and (last.bl_idname == "TSS_OT_" + tool or
                 (tool == "strip_turn" and last.bl_idname == "TSS_OT_set_turn_length")):
        return "screen.redo_last"
    if tool == "strip_turn" and last and last.bl_idname == "TRANSFORM_OT_translate":
        return "tss.set_turn_length"
    return "tss." + tool


class QuickParameters:
    """Use the modeling operator's own dialog before the first execution."""
    show_settings: bpy.props.BoolProperty(options={"HIDDEN", "SKIP_SAVE"})

    def invoke(self, context, event):
        if self.show_settings:
            self.show_settings = False
            return context.window_manager.invoke_props_dialog(
                self, width=340, title="参数设置", confirm_text="执行")
        return self.execute(context)


CLASSES = (
    TSS_OT_quick_mode,
    TSS_OT_quick_bevel,
    TSS_OT_cancel_bevel,
    TSS_OT_select_bevel,
    TSS_OT_quick_key,
    TSS_OT_finish_turn_move,
    TSS_OT_set_turn_length,
)
