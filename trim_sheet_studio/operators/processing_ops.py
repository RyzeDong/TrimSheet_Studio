"""Manual editing uses the same validated patch contract as Studio's agent API."""
import uuid

import bpy
from bpy.props import BoolProperty, IntProperty, StringProperty

from ..core import processing
from ..core.layout_service import get_active_trim_image, get_layout
from ..schema import marks
from ..schema.layout_schema import get_region_by_id
from ..ui.processing_panel import TSS_PG_processing, TSS_PT_processing_uv, edge_range
from ..utils.uv_compat import tag_redraw_all
from ..viewport import processing_overlay
from ..viewport.uv_interact_state import UV_EDIT_STATE
from .uv_canvas_ops import _find_window_region, _mouse_in_region, _mouse_to_uv

_DRAG = None
_INPUT_ERRORS = (ValueError, TypeError, KeyError, IndexError)


def _sheet(context):
    image = get_active_trim_image(context.scene)
    marks.require(image is not None, "请先选择图组")
    return image, get_layout(image, context.scene)


def _active(context, layout):
    region = get_region_by_id(layout, int(context.scene.tss_settings.active_region_id))
    marks.require(region, "请先选择主区块")
    return region["uuid"]


def _open(draft, state, key, index):
    conflict = next((c for c in state["conflicts"] if c["mark"]["id"] == key), None)
    if conflict:
        mark = conflict["mark"] if index < 0 else conflict["candidates"][index]
    else:
        mark = next((m for m in state["paths"] if m["id"] == key), None)
    marks.require(mark and not mark.get("locked"), "加工线不存在或已锁定")
    draft.begin(state, "resolve" if conflict else "update", mark)


class TSS_OT_processing_draft(bpy.types.Operator):
    bl_idname = "tss.processing_draft"
    bl_label = "编辑加工线草稿"
    bl_description = "编辑预览，或在网格编辑模式撤销与重做上一次加工线修改"

    action: StringProperty()
    key: StringProperty()
    index: IntProperty(default=-1)

    def execute(self, context):
        draft = context.window_manager.tss_processing
        try:
            marks.require(_DRAG is None, "请先完成拖动或按 Esc")
            if self.action == "CANCEL":
                draft.operation = ""
                tag_redraw_all(context)
                return {"FINISHED"}
            image, layout = _sheet(context)
            state = processing.state_for(image, layout)
            if self.action in ("UNDO", "REDO"):
                marks.require(context.mode == "EDIT_MESH" and self.action == draft.history_action(image),
                              "图组或加工记录已改变，不能覆盖后续修改")
                image[processing.KEY] = draft.undo_before if self.action == "UNDO" else draft.undo_after
            elif self.action == "ADD":
                draft.begin(state, "add", dict(id=str(uuid.uuid4()), region=_active(context, layout)))
            elif self.action in ("EDIT", "CANDIDATE"):
                _open(draft, state, self.key, self.index)
            elif self.action in ("REBIND", "PAIR"):
                marks.require(draft.current(state), "草稿过期")
                if self.action == "REBIND":
                    draft.region = _active(context, layout)
                    draft.other = ""
                else:
                    draft.other = self.key
                    draft.t0, draft.t1 = edge_range(layout, draft)
            else:
                raise ValueError("未知编辑方式")
        except _INPUT_ERRORS as exc:
            self.report({"WARNING"}, str(exc))
            return {"CANCELLED"}
        tag_redraw_all(context)
        return {"FINISHED"}


class TSS_OT_processing_commit(bpy.types.Operator):
    bl_idname = "tss.processing_commit"
    bl_label = "更新图组加工线"
    bl_options = {"UNDO"}

    action: StringProperty()
    key: StringProperty()

    def invoke(self, context, event):
        if self.action == "RENEW":
            return context.window_manager.invoke_confirm(
                self, event, title="为当前图组分配新身份？", message="保留加工线，移除当前图组的 SD 绑定。",
                confirm_text="分配新身份")
        return self.execute(context)

    def execute(self, context):
        draft = context.window_manager.tss_processing
        try:
            marks.require(_DRAG is None, "请先完成拖动或按 Esc")
            image, layout = _sheet(context)
            if self.action in ("ENABLE", "RENEW"):
                processing.initialize(image, layout, renew=self.action == "RENEW")
            else:
                state = processing.state_for(image, layout)
                if self.action == "APPLY":
                    marks.require(draft.current(state), "图组或修订已改变，请重新编辑")
                    op = dict(op=draft.operation, id=draft.target, replace=True, values=draft.values(layout))
                else:
                    marks.require(self.action in ("LOCK", "UNLOCK", "DELETE", "DISABLE"), "未知加工操作")
                    op = dict(op=self.action.lower(), id=self.key)
                before = image[processing.KEY]
                processing.patch(image, layout, state["edit_revision"], [op], manual=True)
                if context.mode == "EDIT_MESH":
                    draft.undo_image = str(image.as_pointer())
                    draft.undo_before, draft.undo_after = before, image[processing.KEY]
        except _INPUT_ERRORS as exc:
            self.report({"WARNING"}, str(exc))
            return {"CANCELLED"}
        if self.action in ("APPLY", "RENEW"):
            draft.operation = ""
        tag_redraw_all(context)
        return {"FINISHED"}


class TSS_OT_processing_drag(bpy.types.Operator):
    """One drag per invocation. No keymap, no interception outside the image canvas."""
    bl_idname = "tss.processing_drag"
    bl_label = "拖动加工线"
    bl_description = "左键拖动创建轮廓或调整白色控制点，松开后可继续输入数值，Esc 撤销本次拖动"

    fresh: BoolProperty(default=True)

    def invoke(self, context, event):
        global _DRAG
        if _DRAG is not None or UV_EDIT_STATE["active"]:
            self.report({"WARNING"}, "请先退出当前拖拉模式")
            return {"CANCELLED"}
        area = context.area
        if not area or area.type != "IMAGE_EDITOR" or not _find_window_region(area):
            return {"CANCELLED"}
        draft = context.window_manager.tss_processing
        try:
            image, self._layout = _sheet(context)
            marks.require(draft.current(processing.state_for(image, self._layout)), "草稿过期")
            marks.require(processing_overlay.controls(self._layout, draft), "请先重绑主区块")
        except _INPUT_ERRORS as exc:
            self.report({"WARNING"}, str(exc))
            return {"CANCELLED"}

        self._image = image
        self._raw = image[processing.KEY]
        self._area = area
        self._handle = None
        self._before = {key: getattr(draft, key) for key in (
            "t0", "t1", "width_mm", "height_mm", "radius_mm", "start_deg", "sweep_deg")}
        self._before.update({key: tuple(getattr(draft, key)) for key in ("center", "start", "end")})
        self._mode = draft.target, draft.anchor, draft.side, draft.shape
        draft.visible = True
        tip = "拖动白色控制点"
        if self.fresh:
            tip = "拖出加工段"
            if draft.anchor == "REGION" and draft.shape in ("ARC", "CIRCLE"):
                tip = "从圆心拖至圆周"
        area.header_text_set(f"{tip}  |  松开预览，面板应用  |  Esc / 右键取消本次拖动")
        context.window_manager.modal_handler_add(self)
        _DRAG = self
        return {"RUNNING_MODAL"}

    def _finish(self, context, cancel):
        global _DRAG
        if self is _DRAG:
            _DRAG = None
            try:
                self._area.header_text_set(None)
            except (ReferenceError, RuntimeError):
                pass
            draft = getattr(context.window_manager, "tss_processing", None)
            if cancel and draft and draft.target == self._mode[0]:
                for key, value in self._before.items():
                    setattr(draft, key, value)
            tag_redraw_all(context)
        return {"CANCELLED"} if cancel else {"FINISHED"}

    def cancel(self, context):
        self._finish(context, True)

    def modal(self, context, event):
        if self is not _DRAG:
            return {"CANCELLED"}
        if event.type in ("ESC", "RIGHTMOUSE", "WINDOW_DEACTIVATE") or UV_EDIT_STATE["active"]:
            return self._finish(context, True)
        draft = context.window_manager.tss_processing
        image = get_active_trim_image(context.scene)
        region = _find_window_region(self._area)
        if (not region or self._area.type != "IMAGE_EDITOR" or image != self._image
                or not image or image.get(processing.KEY) != self._raw
                or self._mode != (draft.target, draft.anchor, draft.side, draft.shape)):
            return self._finish(context, True)
        if event.type not in {"LEFTMOUSE", "MOUSEMOVE", "INBETWEEN_MOUSEMOVE"}:
            return {"PASS_THROUGH"}
        uv, mouse = _mouse_to_uv(event, region)
        if self._handle is None:
            if event.type != "LEFTMOUSE" or event.value != "PRESS" or not _mouse_in_region(event, region):
                return {"PASS_THROUGH"}
            if any(r.type in ("UI", "TOOLS") and r.width > 1 and _mouse_in_region(event, r)
                   for r in self._area.regions):
                return {"PASS_THROUGH"}
            self._handle = "new" if self.fresh else processing_overlay.pick(
                self._layout, draft, region.view2d, mouse)
            if not self._handle:
                self.report({"INFO"}, "请拖动白色控制点")
                return {"RUNNING_MODAL"}
            self._start = uv
            return {"RUNNING_MODAL"}
        processing_overlay.drag(self._layout, draft, self._handle, self._start, uv)
        if event.type == "LEFTMOUSE" and event.value == "RELEASE":
            return self._finish(context, False)
        return {"RUNNING_MODAL"}


CLASSES = (TSS_PG_processing, TSS_OT_processing_draft, TSS_OT_processing_commit,
           TSS_OT_processing_drag, TSS_PT_processing_uv)


def register():
    bpy.types.WindowManager.tss_processing = bpy.props.PointerProperty(
        type=TSS_PG_processing, options={"SKIP_SAVE"})
    processing_overlay.register()


def reset():
    if _DRAG is not None:
        _DRAG.cancel(bpy.context)
    wm = getattr(bpy.context, "window_manager", None)
    if wm and hasattr(wm, "tss_processing"):
        wm.property_unset("tss_processing")
    processing_overlay.reset()


def unregister():
    reset()
    processing_overlay.unregister()
    if hasattr(bpy.types.WindowManager, "tss_processing"):
        del bpy.types.WindowManager.tss_processing
