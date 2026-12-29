"""Scoped quick tools. Never own a modal loop or replace user keymaps."""
import bpy
from bpy.props import EnumProperty, FloatProperty

from . import evaluated_active_object
from ..viewport.batch_cache import mark_dirty
from ..core.modeling_preflight import resolve_modeling_layout
from ..core.turn_edit import edit_turn_tip, inspect_tip
from ..utils.uv_compat import tag_redraw_all

TOOLS = (
    ("strip_turn", "快速转折", "选端边", "CURVE_PATH"),
    ("strip_to_tube", "卷成圆管", "选面", "MESH_CYLINDER"),
    ("trim_solidify", "增加厚度", "选面", "MOD_SOLIDIFY"),
    ("trim_bevel", "Trim 倒角", "选边", "MOD_BEVEL"),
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


def feedback(context):
    return _session.get("message", ("", False)) if active_tool(context) else ("", False)


def report(operator, context, level, message):
    original = message
    if active_tool(context):
        error = "WARNING" in level and not message.startswith("已")
        if error and context.edit_object:
            mesh = context.edit_object.data
            tool = active_tool(context)
            if tool == "strip_turn" and not mesh.total_edge_sel:
                message = "请选择一条末端边"
            elif tool == "trim_bevel" and not mesh.total_edge_sel:
                message = "请选择要倒角的边"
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
        context.area.tag_redraw()
    operator.report(level, original)


def _last(wm):
    ops = wm.operators
    return ops[-1] if ops else None


def _token(op):
    return (op.bl_idname, op.as_pointer()) if op else None


def _remember(*_):
    if _session:
        _session["last"] = _token(_last(bpy.context.window_manager))
        _session["skip_history"] = True


def _move_tool(name):
    if bpy.app.background:
        return
    try:
        bpy.ops.wm.tool_set_by_id(name=name, space_type="VIEW_3D")
    except (RuntimeError, TypeError):
        pass


def reset(*_, restore=False):
    if restore and _session.get("previous") and active_tool(bpy.context):
        current = bpy.context.workspace.tools.from_space_view3d_mode("EDIT_MESH")
        if current and current.idname == "builtin.move":
            _move_tool(_session["previous"])
    _session.clear()
    if bpy.app.timers.is_registered(_check_translation):
        bpy.app.timers.unregister(_check_translation)
    for handlers in (bpy.app.handlers.undo_post, bpy.app.handlers.redo_post):
        if _remember in handlers:
            handlers.remove(_remember)


def _check_translation():
    # Constant work while idle. Never read a live BMesh while
    # Blender is transforming it. Only a new confirmed translation can snap.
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
        if _session["tool"] != "strip_turn":
            return .4
        if any(op.bl_idname.startswith(("TRANSFORM_OT_", "MESH_OT_", "UV_OT_"))
               for op in getattr(win, "modal_operators", ())):
            return .10
        last = _last(wm)
        token = _token(last)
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
    bl_description = "切换工具后选边或面，E 执行，F9 调参。再点同一工具或 Esc 退出"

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
            _session.update(owner=_owner(context), tool=self.tool, auto=True,
                            last=_token(_last(context.window_manager)))
            if self.tool == "strip_turn" and not bpy.app.background:
                current = context.workspace.tools.from_space_view3d_mode("EDIT_MESH")
                if current and current.idname != "builtin.move":
                    _session["previous"] = current.idname
                    _move_tool("builtin.move")
            for handlers in (bpy.app.handlers.undo_post, bpy.app.handlers.redo_post):
                handlers.append(_remember)
            bpy.app.timers.register(_check_translation, first_interval=.10)
        tag_redraw_all(context)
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
        # The explicit undo flag keeps the real modeling operator in F9.
        return getattr(bpy.ops.tss, active_tool(context))("INVOKE_DEFAULT", True)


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


CLASSES = (TSS_OT_quick_mode, TSS_OT_quick_key, TSS_OT_finish_turn_move, TSS_OT_set_turn_length)
