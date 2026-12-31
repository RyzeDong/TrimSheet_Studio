"""Scoped quick tools. Never own a modal loop or replace user keymaps."""
import bmesh
import bpy
from bpy.props import BoolProperty, EnumProperty, FloatProperty

from . import evaluated_active_object
from ..viewport.batch_cache import mark_dirty
from ..viewport.bevel_overlay import (
    get_cached_guides,
    get_preview_targets,
    get_selected_guide_ids,
    hit_test_bevel_guide,
    is_preview_active,
    refresh_guides,
    reset_bevel_overlay,
    set_hover_guide_id,
    set_preview_state,
    set_selected_guide_ids,
    toggle_guide_selection,
)
from ..core.bevel_edit import (
    capture_edit_snapshot,
    collect_bevel_face_indices,
    collect_bevel_preview_targets,
    compute_bevel_preview,
    execute_bevel_with_params,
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
    ("trim_bevel", "倒角", "点蓝线或选边", "MOD_BEVEL"),
    ("trim_circle", "圆形", "圆环/圆形/匹配", "MESH_CIRCLE"),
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


def bevel_preview_active(context):
    return bool(active_tool(context) == "trim_bevel" and is_preview_active())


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


_BEVEL_READONLY_OPS = frozenset({
    "TSS_OT_bevel_guide_hover",
    "TSS_OT_bevel_guide_click",
    "TSS_OT_start_bevel",
    "TSS_OT_cancel_bevel_preview",
    "TSS_OT_select_bevel",
    "TSS_OT_quick_mode",
    "TSS_OT_quick_key",
})


def _topo_sig(obj, targets=None):
    if obj is None or obj.type != "MESH" or obj.mode != "EDIT":
        return None
    me = obj.data
    bm = bmesh.from_edit_mesh(me)
    tgt = targets if targets is not None else get_preview_targets()
    anchors = ()
    if tgt:
        v_idxs = set()
        if tgt.get("source") == "GUIDES":
            for g in tgt.get("guides", ()):
                v_idxs.update(g.get("vert_indices", ()))
        elif tgt.get("source") == "VERTS":
            v_idxs.update(tgt.get("vert_indices", ()))
        elif tgt.get("source") == "EDGES":
            bm.edges.ensure_lookup_table()
            n_e = len(bm.edges)
            for ei in tgt.get("edge_indices", ())[:16]:
                if 0 <= ei < n_e:
                    v_idxs.add(bm.edges[ei].verts[0].index)
                    v_idxs.add(bm.edges[ei].verts[1].index)
        if v_idxs:
            bm.verts.ensure_lookup_table()
            n_v = len(bm.verts)
            sampled = []
            for vi in sorted(v_idxs)[:24]:
                if 0 <= vi < n_v:
                    co = bm.verts[vi].co
                    sampled.append((vi, int(round(co.x * 1000.0)), int(round(co.y * 1000.0)), int(round(co.z * 1000.0))))
            anchors = tuple(sampled)
    return (obj.as_pointer(), me.as_pointer(), len(bm.verts), len(bm.edges), len(bm.faces), anchors)


def _bevel_params(context):
    wm = context.window_manager
    offset_type = str(getattr(wm, "tss_bevel_offset_type", "OFFSET") or "OFFSET")
    if offset_type == "PERCENT":
        offset_val = float(getattr(wm, "tss_bevel_offset_pct", 10.0))
    else:
        offset_val = float(getattr(wm, "tss_bevel_offset", 0.05))
    return {
        "offset": offset_val,
        "offset_type": offset_type,
        "segments": int(getattr(wm, "tss_bevel_segments", 3)),
        "profile": float(getattr(wm, "tss_bevel_profile", 0.5)),
        "clamp_overlap": bool(getattr(wm, "tss_bevel_clamp_overlap", True)),
    }


def _resolve_session_context():
    """Return `(win, area, region)` for the active quick-edit session, or `(None, None, None)`."""
    if not _session:
        return None, None, None
    ctx = bpy.context
    win_id, area_id, _, _ = _session["owner"]
    wm = ctx.window_manager
    win = next((w for w in wm.windows if w.as_pointer() == win_id), None)
    area = next((a for a in win.screen.areas if a.as_pointer() == area_id), None) if win else None
    region = next((r for r in area.regions if r.type == "WINDOW"), None) if area else None
    if not region or area.type != "VIEW_3D":
        return None, None, None
    return win, area, region


def _refresh_bevel_preview(context, targets=None):
    """Lightweight 2-ring local preview recompute (ZERO mark_dirty / health-check overhead)."""
    obj = context.edit_object
    tgt = targets if targets is not None else get_preview_targets()
    if obj is None or obj.type != "MESH" or obj.mode != "EDIT" or not tgt:
        return {"ok": False, "warning": "未找到有效预切目标"}
    res = compute_bevel_preview(obj, tgt, _bevel_params(context))
    if not res.get("ok"):
        set_preview_state(True, targets=tgt, wire_segments=(), tri_verts=(), face_count=0, warning=res.get("warning", ""))
        _set_feedback(context, res.get("warning") or "无法生成倒角预览", error=True)
        tag_redraw_all(context)
        return res
    set_preview_state(
        True,
        targets=tgt,
        wire_segments=res["wire_segments"],
        tri_verts=res["tri_verts"],
        face_count=res["face_count"],
        warning=res.get("warning", ""),
    )
    if res.get("warning"):
        _set_feedback(context, res["warning"], error=True)
    else:
        _set_feedback(context, f"预切预览：{res['face_count']} 面，调参后点「执行」", error=False)
    tag_redraw_all(context)
    return res


def on_bevel_param_changed(_wm, context):
    """WindowManager property update hook: refreshes only the cached 2-ring wireframe preview."""
    if not _session or _session.get("tool") != "trim_bevel" or not is_preview_active():
        return
    if active_tool(context) == "trim_bevel":
        _refresh_bevel_preview(context)
        return
    win, area, region = _resolve_session_context()
    if not region:
        return
    with bpy.context.temp_override(window=win, area=area, region=region):
        if bevel_preview_active(bpy.context):
            _refresh_bevel_preview(bpy.context)


def report(operator, context, level, message):
    original = message
    if active_tool(context):
        error = "WARNING" in level and not message.startswith("已")
        if error and context.edit_object:
            mesh = context.edit_object.data
            tool = active_tool(context)
            if tool == "strip_turn" and not mesh.total_edge_sel:
                message = "请选择一条末端边"
            elif tool == "trim_bevel" and not (
                mesh.total_edge_sel or mesh.total_vert_sel or mesh.total_face_sel or get_selected_guide_ids()
            ):
                message = "请点击蓝色转角虚线选圈，或选中要倒角的边/顶点"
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


def _translate_sig(op):
    if not op or op.bl_idname != "TRANSFORM_OT_translate":
        return None
    props = getattr(op, "properties", None)
    val = getattr(props, "value", None)
    if val is None:
        return None
    try:
        return tuple(round(float(c), 6) for c in val)
    except (TypeError, ValueError):
        return None


def _remember_history(*_):
    if not _session:
        return
    last = _last(bpy.context.window_manager)
    tok = _token(last)
    tsig = _translate_sig(last)
    # During Blender F9 Move redo (ED_undo_operator_repeat), undo_post fires
    # while the same translate operator already holds the edited translation vector.
    if not (tok == _session.get("last") and tsig is not None and tsig != _session.get("last_tsig")):
        _session["last"] = tok
        _session["last_tsig"] = tsig
    if _session.get("tool") == "trim_bevel":
        if is_preview_active():
            set_preview_state(False)
            _session["bevel_preview_topo"] = None
        _session["bevel_guides_dirty"] = True


def _remember_undo(*args):
    _remember_history(*args)


def _remember_redo(*args):
    _remember_history(*args)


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
    reset_bevel_overlay()
    _session.clear()
    if bpy.app.timers.is_registered(_check_translation):
        bpy.app.timers.unregister(_check_translation)
    if _remember_undo in bpy.app.handlers.undo_post:
        bpy.app.handlers.undo_post.remove(_remember_undo)
    if _remember_redo in bpy.app.handlers.redo_post:
        bpy.app.handlers.redo_post.remove(_remember_redo)


def _check_translation():
    # Constant O(1) work while idle. Never read a live BMesh while Blender is running a modal op.
    if not _session:
        return None
    ctx = bpy.context
    win, area, region = _resolve_session_context()
    if not region:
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
        if tool == "trim_bevel":
            obj = ctx.edit_object
            last = _last(ctx.window_manager)
            tok = _token(last)
            op_changed = False
            if tok != _session.get("bevel_last_op"):
                _session["bevel_last_op"] = tok
                if last is not None and last.bl_idname not in _BEVEL_READONLY_OPS:
                    op_changed = True
            if is_preview_active():
                if op_changed or _topo_sig(obj) != _session.get("bevel_preview_topo"):
                    set_preview_state(False)
                    _session["bevel_preview_topo"] = None
                    refresh_guides(obj, force=True)
                    _set_feedback(ctx, "模型已手动修改，已退出预切预览", error=False)
                    area.tag_redraw()
            else:
                force = bool(_session.pop("bevel_guides_dirty", False) or op_changed)
                prev_ids = [g["id"] for g in get_cached_guides()]
                guides = refresh_guides(obj, force=force)
                if force or [g["id"] for g in guides] != prev_ids:
                    area.tag_redraw()
            return .12 if _session else None
        last = _last(ctx.window_manager)
        token = _token(last)
        tsig = _translate_sig(last)
        if token != _session.get("last") or (tsig is not None and tsig != _session.get("last_tsig")):
            _session["last"] = token
            _session["last_tsig"] = tsig
            if (token, tsig) != _session.get("suppressed_translate"):
                _session["suppressed_translate"] = None
            if last and last.bl_idname == "TRANSFORM_OT_translate":
                info = inspect_tip(ctx.edit_object)
                if info:
                    ctx.window_manager.tss_end_length = info[0]
                    if (info[1] and _session["auto"]
                            and (token, tsig) != _session.get("suppressed_translate")):
                        if bpy.ops.tss.finish_turn_move("EXEC_DEFAULT", True) == {"FINISHED"}:
                            _session["suppressed_translate"] = (token, tsig)
                            after = _last(ctx.window_manager)
                            _session["last"] = _token(after)
                            _session["last_tsig"] = _translate_sig(after)
    return .10 if _session else None


def record_turn(context, operator, result):
    if active_tool(context) == "strip_turn":
        _session["auto"] = (operator.closure_mode != "OPEN"
                            and operator.turn_style == "SQUARE_CORNER" and operator.corner_placement == "INSET")
        _session["suppressed_translate"] = None
        context.window_manager.tss_end_length = result["outer_length_m"]


class TSS_OT_quick_mode(bpy.types.Operator):
    bl_idname = "tss.quick_mode"
    bl_label = "快速建模模式"
    bl_description = "切换工具后选边或面执行；倒角模式支持蓝色转角虚线选圈、无损蓝线预切预览与取消还原。再点同一工具或 Esc 退出"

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
            sel_meshes = [o for o in context.selected_objects if o.type == "MESH"]
            if self.tool == "trim_circle":
                if not (1 <= len(sel_meshes) <= 2) or len(sel_meshes) != len(context.selected_objects):
                    self.report({"WARNING"}, "请先选择 1 个网格物体（或同时选择圆环与圆片 2 个网格物体）")
                    return {"CANCELLED"}
            elif len(context.selected_objects) != 1:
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
                last_tsig=_translate_sig(last),
                suppressed_translate=None,
                bevel_last_op=_token(last),
                bevel_applied=False,
                bevel_preview_topo=None,
                bevel_guides_dirty=False,
            )
            if self.tool == "trim_circle":
                _session["message"] = ("选条带执行<圆环>、选面执行<圆形>，或同时选中环与圆一键匹配", False)
            if self.tool == "strip_turn" and not bpy.app.background:
                current = context.workspace.tools.from_space_view3d_mode("EDIT_MESH")
                if current and current.idname != "builtin.move":
                    _session["previous"] = current.idname
                    _move_tool("builtin.move")
            if self.tool == "trim_bevel":
                obj = context.edit_object
                guides = refresh_guides(obj, force=True) if obj is not None else []
                if obj is not None:
                    sx, sy, sz = (abs(s) for s in obj.scale)
                    if min(sx, sy, sz) > 1e-6 and max(sx, sy, sz) / min(sx, sy, sz) > 1.02:
                        _session["message"] = ("提示：物体存在非均匀缩放，建议先应用缩放", False)
                    elif guides:
                        _session["message"] = (
                            f"检测到 {len(guides)} 处可倒角转角：点击蓝色虚线选圈（Shift 多选），再点「开始<倒角>」",
                            False,
                        )
                    else:
                        _session["message"] = ("请选中要倒角的边或顶点，再点「开始<倒角>」", False)
            bpy.app.handlers.undo_post.append(_remember_undo)
            bpy.app.handlers.redo_post.append(_remember_redo)
            bpy.app.timers.register(_check_translation, first_interval=.12 if self.tool == "trim_bevel" else .10)
        tag_redraw_all(context)
        return {"FINISHED"}


class TSS_OT_bevel_guide_hover(bpy.types.Operator):
    bl_idname = "tss.bevel_guide_hover"
    bl_label = "倒角转角虚线悬停"
    bl_options = {"INTERNAL"}

    @classmethod
    def poll(cls, context):
        return bool(
            active_tool(context) == "trim_bevel"
            and not is_preview_active()
            and context.region
            and context.region.type == "WINDOW"
            and get_cached_guides()
        )

    def invoke(self, context, event):
        hit = hit_test_bevel_guide(context, event.mouse_region_x, event.mouse_region_y)
        if set_hover_guide_id(hit) and context.area:
            context.area.tag_redraw()
        return {"PASS_THROUGH"}


class TSS_OT_bevel_guide_click(bpy.types.Operator):
    bl_idname = "tss.bevel_guide_click"
    bl_label = "点选倒角转角虚线"
    bl_description = "点击蓝色转角虚线一键选中整圈（不破坏方角，Shift 多选）"
    bl_options = {"INTERNAL"}

    extend: BoolProperty(default=False, options={"SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        return bool(
            active_tool(context) == "trim_bevel"
            and not is_preview_active()
            and context.region
            and context.region.type == "WINDOW"
            and get_cached_guides()
        )

    def invoke(self, context, event):
        hit = hit_test_bevel_guide(context, event.mouse_region_x, event.mouse_region_y)
        ext = bool(self.extend or event.shift)
        if hit:
            toggle_guide_selection(hit, extend=ext)
            cnt = len(get_selected_guide_ids())
            if cnt:
                _set_feedback(context, f"已选中 {cnt} 处转角（Shift 可多选），点击「开始<倒角>」预览", error=False)
            else:
                _set_feedback(context, "已取消转角选择", error=False)
            if context.area:
                context.area.tag_redraw()
            return {"FINISHED"}
        if (not ext) and get_selected_guide_ids():
            set_selected_guide_ids(set())
            if context.area:
                context.area.tag_redraw()
        return {"PASS_THROUGH"}


class TSS_OT_start_bevel(bpy.types.Operator):
    bl_idname = "tss.start_bevel"
    bl_label = "开始倒角"
    bl_description = "进入无损蓝线预切角预览（支持方角、45° 斜接立体转角与普通边），调整下方参数后点击「执行」"
    bl_options = {"INTERNAL"}

    @classmethod
    def poll(cls, context):
        return bool(active_tool(context) == "trim_bevel" and context.edit_object is not None)

    def execute(self, context):
        obj = evaluated_active_object(context)
        if obj is None or obj.type != "MESH" or obj.mode != "EDIT":
            _set_feedback(context, "请在编辑模式下使用倒角", error=True)
            return {"CANCELLED"}
        if is_preview_active():
            _refresh_bevel_preview(context)
            return {"FINISHED"}
        # Always re-scan live EditMesh before starting bevel so stale face indices can never deadlock.
        # Stable 3D guide IDs automatically preserve valid clicked corners across face index shifts.
        prev_sel_ids = get_selected_guide_ids()
        _session["bevel_guides_dirty"] = False
        _session["bevel_last_op"] = _token(_last(context.window_manager))
        guides = refresh_guides(obj, force=True)
        live_sel_ids = get_selected_guide_ids()
        if prev_sel_ids and not live_sel_ids:
            msg = "所选转角几何已变化，蓝色虚线已自动刷新，请重新点选"
            _set_feedback(context, msg, error=True)
            self.report({"WARNING"}, msg)
            tag_redraw_all(context)
            return {"CANCELLED"}
        targets, err = collect_bevel_preview_targets(
            obj,
            guides=guides,
            selected_guide_ids=live_sel_ids,
        )
        if err or not targets:
            msg = err or "请先点击蓝色转角虚线选圈，或选中要倒角的边/顶点"
            _set_feedback(context, msg, error=True)
            self.report({"WARNING"}, msg)
            tag_redraw_all(context)
            return {"CANCELLED"}
        _session["bevel_preview_topo"] = _topo_sig(obj, targets=targets)
        res = _refresh_bevel_preview(context, targets=targets)
        if not res.get("ok"):
            set_preview_state(False)
            _session["bevel_preview_topo"] = None
            refresh_guides(obj, force=True)
            msg = res.get("warning") or "无法生成倒角预览"
            _set_feedback(context, msg, error=True)
            self.report({"WARNING"}, msg)
            tag_redraw_all(context)
            return {"CANCELLED"}
        return {"FINISHED"}


class TSS_OT_confirm_bevel(bpy.types.Operator):
    bl_idname = "tss.confirm_bevel"
    bl_label = "执行倒角"
    bl_description = "按当前蓝色预切预览参数正式修改模型，并自动打直平铺倒角与相邻侧壁 UV"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return bool(bevel_preview_active(context) and context.edit_object is not None)

    def execute(self, context):
        obj = evaluated_active_object(context)
        targets = get_preview_targets()
        if obj is None or obj.type != "MESH" or obj.mode != "EDIT" or not targets:
            set_preview_state(False)
            _session["bevel_preview_topo"] = None
            self.report({"WARNING"}, "没有待执行的倒角预览")
            return {"CANCELLED"}
        if _session.get("bevel_preview_topo") is not None and _topo_sig(obj, targets=targets) != _session.get("bevel_preview_topo"):
            set_preview_state(False)
            _session["bevel_preview_topo"] = None
            refresh_guides(obj, force=True)
            msg = "模型在预览期间被修改，请重新点击「开始<倒角>」"
            _set_feedback(context, msg, error=True)
            self.report({"WARNING"}, msg)
            tag_redraw_all(context)
            return {"CANCELLED"}

        captured_now = False
        if not _session.get("bevel_applied"):
            _free_bevel_snapshot()
            _session["bevel_initial_bm"] = capture_edit_snapshot(obj)
            captured_now = True

        props = context.scene.tss_settings
        lay_res = resolve_modeling_layout(context.scene, obj)
        layout = lay_res["layout"] if lay_res.get("ok") else None
        res = execute_bevel_with_params(
            obj,
            targets,
            _bevel_params(context),
            layout,
            fallback_region_id=int(props.active_region_id),
            image=props.active_image,
            uv_layer_name=props.target_uv_layer,
            repeat_mode=props.repeat_mode,
            anchor_mode=props.anchor_mode,
            strip_scale_mode=props.strip_scale_mode,
            keep_uv_in_01=props.effective_uv_limit,
        )
        if not res.get("ok"):
            if captured_now and not _session.get("bevel_applied"):
                _free_bevel_snapshot()
            set_preview_state(False)
            _session["bevel_preview_topo"] = None
            refresh_guides(obj, force=True)
            msg = res.get("error") or "执行倒角失败"
            _set_feedback(context, msg, error=True)
            self.report({"WARNING"}, msg)
            tag_redraw_all(context)
            return {"CANCELLED"}

        _session["bevel_applied"] = True
        _session["bevel_preview_topo"] = None
        _session["bevel_last_op"] = _token(_last(context.window_manager))
        context.tool_settings.mesh_select_mode = (False, False, True)
        set_preview_state(False)
        set_selected_guide_ids(set())
        refresh_guides(obj, force=True)

        warns = res.get("warnings") or []
        if warns:
            _set_feedback(context, warns[0], error=True)
            self.report({"WARNING"}, warns[0])
        elif not lay_res.get("ok"):
            _set_feedback(context, lay_res.get("error", "布局不可读"), error=True)
            self.report({"WARNING"}, lay_res.get("error", "布局不可读"))
        elif layout is None:
            msg = f"倒角完成（{res['count']} 面，未配置 Trim 图组）"
            _set_feedback(context, msg, error=False)
            self.report({"INFO"}, msg)
        else:
            msg = f"倒角完成（{res['count']} 面，UV 已打直）"
            _set_feedback(context, msg, error=False)
            self.report({"INFO"}, msg)
        mark_dirty(immediate=True)
        tag_redraw_all(context)
        return {"FINISHED"}


class TSS_OT_cancel_bevel_preview(bpy.types.Operator):
    bl_idname = "tss.cancel_bevel_preview"
    bl_label = "取消预览"
    bl_description = "退出当前蓝色预切角预览，不改动模型"
    bl_options = {"INTERNAL"}

    @classmethod
    def poll(cls, context):
        return bevel_preview_active(context)

    def execute(self, context):
        set_preview_state(False)
        _session["bevel_preview_topo"] = None
        if context.edit_object is not None:
            refresh_guides(context.edit_object, force=False)
        _set_feedback(context, "已取消倒角预切预览", error=False)
        tag_redraw_all(context)
        return {"FINISHED"}


class TSS_OT_quick_bevel(bpy.types.Operator):
    bl_idname = "tss.quick_bevel"
    bl_label = "开始倒角"
    bl_description = "兼容入口：启动无损蓝线预切角预览"
    bl_options = {"INTERNAL"}

    @classmethod
    def poll(cls, context):
        return TSS_OT_start_bevel.poll(context)

    def invoke(self, context, event):
        return bpy.ops.tss.start_bevel("EXEC_DEFAULT")

    def execute(self, context):
        return bpy.ops.tss.start_bevel("EXEC_DEFAULT")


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
        _session["bevel_preview_topo"] = None
        _session["bevel_last_op"] = _token(_last(context.window_manager))
        set_preview_state(False)
        set_selected_guide_ids(set())
        refresh_guides(obj, force=True)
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
        tool = active_tool(context)
        if event.type == "ESC":
            if tool == "trim_bevel" and is_preview_active():
                set_preview_state(False)
                _session["bevel_preview_topo"] = None
                _set_feedback(context, "已取消倒角预切预览", error=False)
                tag_redraw_all(context)
                return {"FINISHED"}
            reset(restore=True)
            tag_redraw_all(context)
            return {"FINISHED"}
        if tool in {"trim_bevel", "trim_circle"}:
            # Bevel and Circle modes keep Blender's native E untouched so users click the explicit action button.
            return {"PASS_THROUGH"}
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
    if tool == "trim_circle":
        if last and last.bl_idname in {"TSS_OT_circular_ring", "TSS_OT_circular_disc", "TSS_OT_match_ring_disc"}:
            return "screen.redo_last"
        return "tss.circular_ring"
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
    TSS_OT_bevel_guide_hover,
    TSS_OT_bevel_guide_click,
    TSS_OT_start_bevel,
    TSS_OT_confirm_bevel,
    TSS_OT_cancel_bevel_preview,
    TSS_OT_quick_bevel,
    TSS_OT_cancel_bevel,
    TSS_OT_select_bevel,
    TSS_OT_quick_key,
    TSS_OT_finish_turn_move,
    TSS_OT_set_turn_length,
)
