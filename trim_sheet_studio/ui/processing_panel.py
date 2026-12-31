"""UV-sidebar controls. Only the explicit Apply operator writes to the Image."""
import bpy
from bpy.props import BoolProperty, EnumProperty, FloatProperty, FloatVectorProperty, IntProperty, StringProperty

from ..core import processing
from ..core.layout_service import get_active_trim_image, get_layout
from ..schema import marks
from ..schema.layout_schema import get_region_by_id
from ..utils.uv_compat import tag_redraw_all
from ..viewport.uv_interact_state import UV_EDIT_STATE


SHAPES = dict(zip(marks.SHAPES, ("水平线", "竖直线", "斜线", "圆", "圆弧", "矩形", "圆角矩形")))
SIDES = dict(zip(marks.SIDES, ("左边", "下边", "右边", "上边")))
ANCHORS = {"REGION": "区块内部", "BORDER": "单侧外沿", "SHARED": "共边"}
KINDS = {"GAP": "开缝", "BEVEL": "倒角", "GAP_BEVEL": "开缝 + 倒角", "NONE": "不加工高度"}
DUST = {"AUTO": "自动", "ONLY": "仅积灰", "ADD": "增强", "EXCLUDE": "排除"}
ERRORS = {
    "missing region": "原区块已失效，请重绑",
    "outside effective region": "超出有效采样区，请调整位置或宽度",
    "outside shared interval": "请选择相邻区块及有效共边区间",
    "padding separates shared edges": "内边距隔开共边，可改用单侧外沿",
    "geometry bevel conflict": "与实体倒角冲突",
    "rectangle radius/width": "矩形过窄或圆角超过短边一半",
    "interval": "请检查起止比例，终点应大于起点",
    "arc/radius": "请检查半径、扫角或加工宽度",
    "empty line": "两个端点不能重合",
    "width/depth": "请设置大于零的加工宽度和深度",
    "no effect": "请启用加工或设置积灰",
    "other": "请先选择相邻区块",
    "dust_mm/strength": "积灰范围和权重应大于零",
}


def _redraw(self, context):
    if context:
        tag_redraw_all(context)


def _choice(options, default):
    return EnumProperty(items=[(k, v, "") for k, v in options.items()], default=default, update=_redraw)


def _uv(default):
    return FloatVectorProperty(size=2, default=default, min=0, max=1, precision=6, update=_redraw)


def _mm(default):
    return FloatProperty(default=default, min=0, precision=4, update=_redraw)


class TSS_PG_processing(bpy.types.PropertyGroup):
    # WindowManager only. A draft is always tied to the exact image revision it came from.
    sheet: StringProperty()
    revision: IntProperty()
    source: StringProperty()
    undo_image: StringProperty()
    undo_before: StringProperty()
    undo_after: StringProperty()
    operation: StringProperty()
    target: StringProperty()
    region: StringProperty()
    other: StringProperty()
    visible: BoolProperty(default=True, update=_redraw)
    anchor: _choice(ANCHORS, "REGION")
    side: _choice(SIDES, "TOP")
    shape: _choice(SHAPES, "H_LINE")
    start: _uv((.2, .3))
    end: _uv((.8, .7))
    center: _uv((.5, .5))
    width_mm: _mm(64)
    height_mm: _mm(32)
    radius_mm: _mm(10)
    start_deg: FloatProperty(default=0, precision=3, update=_redraw)
    sweep_deg: FloatProperty(default=90, min=0, max=360, precision=3, update=_redraw)
    t0: FloatProperty(default=0, min=0, max=1, precision=6, update=_redraw)
    t1: FloatProperty(default=1, min=0, max=1, precision=6, update=_redraw)
    kind: _choice(KINDS, "GAP_BEVEL")
    gap_mm: _mm(4)
    bevel_mm: _mm(3)
    depth_mm: _mm(3)
    dust: _choice(DUST, "AUTO")
    dust_mm: _mm(5)
    strength: FloatProperty(default=1, min=0, max=1, update=_redraw)
    dust_side: _choice({"BOTH": "双侧", "LEFT": "左侧", "RIGHT": "右侧"}, "BOTH")

    def begin(self, state, mode, mark):
        self.sheet = state["sheet_uuid"]
        self.revision = state["edit_revision"]
        self.source = processing.digest(processing.encode(state).encode())
        self.target = mark["id"]
        self.operation = mode
        self.visible = True
        for key in marks.FIELDS - {"id", "locked", "source_id", "origin"}:
            if key in mark:
                setattr(self, key, mark[key])
            else:
                self.property_unset(key)

    def current(self, state):
        return (self.operation and state["sheet_uuid"] == self.sheet and state["edit_revision"] == self.revision
                and processing.digest(processing.encode(state).encode()) == self.source)

    def history_action(self, image):
        """Edit-mode undo can track BMesh alone. Keep one exact Image step in this session."""
        if self.operation or image.library or self.undo_image != str(image.as_pointer()):
            return None
        current = image.get(processing.KEY)
        if current and current == self.undo_after:
            return "UNDO"
        if current and current == self.undo_before:
            return "REDO"
        return None

    def values(self, layout):
        data = {key: getattr(self, key) for key in marks.DEFAULT}
        data.update(anchor=self.anchor, region=self.region, t0=self.t0, t1=self.t1)
        if self.anchor != "REGION":
            data.update(side=self.side, shape="V_LINE" if self.side in ("LEFT", "RIGHT") else "H_LINE")
            if self.anchor == "SHARED":
                data["other"] = self.other
            # Blender stores floats at 32 bits. Restore precise overlap endpoints.
            for key, bound in zip(("t0", "t1"), edge_range(layout, self)):
                if abs(data[key] - bound) < 5e-8:
                    data[key] = bound
            return data

        data["shape"] = self.shape
        if self.shape in marks.SHAPES[:3]:
            data.update(start=list(self.start), end=list(self.end))
            if self.shape != "LINE":
                fixed = int(self.shape == "H_LINE")
                data["end"][fixed] = data["start"][fixed]
        else:
            data["center"] = list(self.center)
            if self.shape in ("CIRCLE", "ARC", "ROUND_RECT"):
                data["radius_mm"] = self.radius_mm
            if self.shape == "ARC":
                data.update(start_deg=self.start_deg % 360, sweep_deg=self.sweep_deg)
            if self.shape in ("RECT", "ROUND_RECT"):
                data.update(width_mm=self.width_mm, height_mm=self.height_mm)
        return data


def edge_range(layout, draft):
    """Use the owner edge as denominator even where a neighbour covers only part."""
    regions = {r["uuid"]: r for r in layout["regions"]}
    owner = regions.get(draft.region)
    if not owner:
        return (0., 1.)
    i = 1 - marks.SIDES.index(draft.side) % 2
    rect = owner["rect_uv"]
    boxes = [marks.effective(owner, layout["resolution"])]
    if draft.anchor == "SHARED" and draft.other in regions:
        boxes.append(marks.effective(regions[draft.other], layout["resolution"]))
    length = rect[i+2] - rect[i]
    return ((max(b[i] for b in boxes) - rect[i]) / length,
            (min(b[i+2] for b in boxes) - rect[i]) / length)


def _button(row, action, text, key="", *, commit=False, icon="NONE"):
    op = row.operator("tss.processing_commit" if commit else "tss.processing_draft", text=text, icon=icon)
    op.action, op.key = action, key
    return op


def _position(box, draft, prop, name):
    row = box.row(align=True)
    fixed = int(draft.shape == "H_LINE") if draft.shape in ("V_LINE", "H_LINE") else None
    if prop == "end" and fixed is not None:
        row.prop(draft, prop, index=1-fixed, text=f"{name} {'UV'[1-fixed]}")
        return
    row.label(text=name)
    row.prop(draft, prop, index=0, text="U")
    row.prop(draft, prop, index=1, text="V")


def _editor(ui, layout, draft, active, regions):
    box = ui.box()
    owner = regions.get(draft.region)
    box.label(text=f"主区块 #{owner['id']}  {owner['name']}" if owner else "原区块已失效", icon="GREASEPENCIL")
    if active and active["uuid"] != draft.region:
        _button(box, "REBIND", f"重绑至选中区块 #{active['id']}")
    box.prop(draft, "anchor", text="归属")
    if draft.anchor == "REGION":
        box.prop(draft, "shape", text="轮廓")
        if draft.shape in marks.SHAPES[:3]:
            _position(box, draft, "start", "起")
            _position(box, draft, "end", "终")
        else:
            _position(box, draft, "center", "中心")
            if draft.shape in ("RECT", "ROUND_RECT"):
                row = box.row(align=True)
                row.prop(draft, "width_mm", text="宽 mm")
                row.prop(draft, "height_mm", text="高 mm")
            if draft.shape != "RECT":
                box.prop(draft, "radius_mm", text="半径 mm")
            if draft.shape == "ARC":
                row = box.row(align=True)
                row.prop(draft, "start_deg", text="起角 °")
                row.prop(draft, "sweep_deg", text="扫角 °")
    else:
        box.prop(draft, "side", text="主边")
        if draft.anchor == "SHARED" and owner:
            candidates = [p for p in marks.neighbours(layout, draft.region) if p["side"] == draft.side]
            if not candidates:
                box.label(text="该边没有相邻区块", icon="ERROR")
            for pair in candidates:
                uid = pair["other"]
                text = f"相邻 #{regions[uid]['id']}   {pair['t0']:.3f} – {pair['t1']:.3f}"
                _button(box, "PAIR", text, uid, icon="CHECKMARK" if uid == draft.other else "LINKED")
        if draft.anchor == "BORDER" and owner:
            _button(box, "PAIR", "填满有效外沿")
    row = box.row(align=True)
    row.prop(draft, "t0", text="起")
    row.prop(draft, "t1", text="止")
    row = box.row(align=True)
    row.enabled = bool(owner) and not UV_EDIT_STATE["active"]
    row.operator("tss.processing_drag", text="划新段", icon="GREASEPENCIL").fresh = True
    row.operator("tss.processing_drag", text="拖控制点", icon="HAND").fresh = False

    params = ui.box()
    if draft.dust != "ONLY":
        params.prop(draft, "kind", text="加工")
        if "GAP" in draft.kind:
            params.prop(draft, "gap_mm", text="缝宽 mm")
        if "BEVEL" in draft.kind:
            params.prop(draft, "bevel_mm", text="单侧坡宽 mm")
        if draft.kind != "NONE":
            params.prop(draft, "depth_mm", text="深度 mm")
    params.prop(draft, "dust", text="积灰")
    if draft.dust != "AUTO":
        params.prop(draft, "dust_side", text="作用侧")
        params.prop(draft, "dust_mm", text="范围 mm")
        params.prop(draft, "strength", text="权重", slider=True)
    error = ""
    try:
        marks.describe(layout, dict(draft.values(layout), id=draft.target))
    except ValueError as exc:
        error = ERRORS.get(str(exc).split(":")[0], str(exc))
        ui.label(text=error, icon="ERROR")
    row = ui.row(align=True)
    apply = row.row(align=True)
    apply.enabled = not error
    _button(apply, "APPLY", "应用加工线", commit=True, icon="CHECKMARK")
    _button(row, "CANCEL", "取消", icon="CANCEL")


def _item(ui, mark, regions, conflict=None):
    locked = mark.get("locked", False)
    key = mark["id"]
    if conflict:
        ui = ui.box()
        ui.label(text=ERRORS.get(conflict["reason"], conflict["reason"]), icon="ERROR")
    rid = regions.get(mark["region"], {}).get("id", "–")
    row = ui.row(align=True)
    title = f"#{rid}  {SHAPES[mark['shape']]} · {ANCHORS[mark.get('anchor', 'REGION')]}"
    edit = row.row(align=True)
    edit.enabled = not locked
    _button(edit, "EDIT", title, key)
    _button(row, "UNLOCK" if locked else "LOCK", "", key, commit=True, icon="LOCKED" if locked else "UNLOCKED")
    if not locked:
        _button(row, "DISABLE" if conflict else "DELETE", "停用" if conflict else "", key,
                commit=True, icon="TRASH")
        if conflict:
            for i, candidate in enumerate(conflict.get("candidates", [])):
                rid = regions.get(candidate["region"], {}).get("id", "–")
                _button(ui, "CANDIDATE", f"预览候选 #{rid}", key).index = i


class TSS_PT_processing_uv(bpy.types.Panel):
    bl_label = "加工线"
    bl_space_type = "IMAGE_EDITOR"
    bl_region_type = "UI"
    bl_category = "Trim 贴图"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        ui = self.layout
        draft = context.window_manager.tss_processing
        props = context.scene.tss_settings
        image = get_active_trim_image(context.scene)
        if not image:
            ui.label(text="请先选择图组", icon="INFO")
            return
        ui.prop(props, "active_sheet_enum", text="图组")
        if not image.get(processing.KEY):
            _button(ui, "ENABLE", "启用图组加工", commit=True, icon="ADD")
            return
        row = ui.row(align=True)
        row.prop(draft, "visible", text="显示轮廓", icon="OVERLAY", toggle=True)
        _button(row, "RENEW", "分配新身份", commit=True)
        try:
            layout = get_layout(image, context.scene)
            state = processing.state_for(image, layout)
        except (ValueError, TypeError, KeyError) as exc:
            ui.label(text=str(exc), icon="ERROR")
            return
        active = get_region_by_id(layout, int(props.active_region_id))
        regions = {r["uuid"]: r for r in layout["regions"]}
        if draft.operation:
            if draft.current(state):
                _editor(ui, layout, draft, active, regions)
            else:
                ui.label(text="图组或版本已改变，草稿暂停", icon="INFO")
                _button(ui, "CANCEL", "放弃原草稿")
            return

        history = draft.history_action(image) if context.mode == "EDIT_MESH" else None
        if history:
            title = "撤销上次加工" if history == "UNDO" else "重做上次加工"
            _button(ui, history, title, icon="TRIA_LEFT" if history == "UNDO" else "TRIA_RIGHT")
        if active:
            _button(ui, "ADD", f"在 #{active['id']} 中新增加工线", icon="ADD")
        else:
            ui.label(text="请先在分区管理中选择区块", icon="INFO")
        if state["conflicts"]:
            ui.label(text=f"待复核  {len(state['conflicts'])}", icon="ERROR")
            for conflict in state["conflicts"]:
                _item(ui, conflict["mark"], regions, conflict)
        if state["paths"]:
            ui.label(text=f"已应用  {len(state['paths'])} · 点击编辑")
            for mark in state["paths"]:
                _item(ui, mark, regions)
