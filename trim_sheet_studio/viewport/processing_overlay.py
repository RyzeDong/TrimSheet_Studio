"""Processing path playback and transient control handles in the UV editor."""
import math

import bpy
import gpu
from gpu_extras.batch import batch_for_shader

from ..core import processing
from ..core.layout_service import get_active_trim_image, get_layout
from ..schema import marks
from ..utils.uv_compat import bind_line_shader, get_builtin_gpu_shader, get_line_shader, get_viewport_size
from .dock_layout import get_dpi_scale
from .overlay_uv import _append_pixel_quad, _should_draw_in_image_editor

_HANDLER = None
_CACHE = {}
_INK = (0.02, 0.03, 0.05, 0.84)
_ACTIVE = (0.03, 1., .68, 1.)
_DUST = (1., .72, .23, 1.)
_INVALID = (1., .25, .2, 1.)


def _owner(layout, draft):
    return next((r for r in layout["regions"] if r["uuid"] == draft.region), None)


def controls(layout, draft):
    """Full path handles in atlas UV, including invalid or partially trimmed drafts."""
    owner = _owner(layout, draft)
    if not owner:
        return {}
    rect = owner["rect_uv"]
    mark = draft.values(layout)
    if draft.anchor != "REGION":
        j = marks.SIDES.index(draft.side)
        fixed = marks.effective(owner, layout["resolution"])[j]
        result = {}
        for key in ("t0", "t1"):
            pt = marks.atlas(rect, (mark[key], mark[key]))
            pt[j % 2] = fixed
            result[key] = pt
        return result
    if draft.shape in marks.SHAPES[:3]:
        return {key: marks.atlas(rect, mark[key]) for key in ("start", "end")}

    cx, cy = marks.atlas(rect, mark["center"])
    w, h = marks.dimensions(layout)
    result = {"center": (cx, cy)}
    if draft.shape in ("CIRCLE", "ARC"):
        angles = {"radius": 0}
        if draft.shape == "ARC":
            angles = {"radius": draft.start_deg, "sweep": draft.start_deg + draft.sweep_deg}
        for key, angle in angles.items():
            t = math.radians(angle)
            result[key] = (cx + draft.radius_mm * math.cos(t) / w, cy + draft.radius_mm * math.sin(t) / h)
    else:
        for key, sign in (("min", -1), ("max", 1)):
            result[key] = (cx + sign * draft.width_mm / (2*w), cy + sign * draft.height_mm / (2*h))
    return result


def pick(layout, draft, view, mouse):
    distances = [(math.dist(mouse, view.view_to_region(*uv, clip=False)), key)
                 for key, uv in controls(layout, draft).items()]
    return min(distances)[1] if distances and min(distances)[0] <= 11 * get_dpi_scale() else None


def drag(layout, draft, handle, start_uv, cursor_uv):
    """Apply a single drag sample to the WindowManager draft, never to the Image."""
    owner = _owner(layout, draft)
    if not owner:
        return
    box = owner["rect_uv"]
    start = marks.local(box, start_uv)
    cursor = marks.local(box, cursor_uv)
    if draft.anchor != "REGION":
        axis = 1 - marks.SIDES.index(draft.side) % 2
        if handle == "new":
            draft.t0, draft.t1 = sorted((start[axis], cursor[axis]))
        else:
            setattr(draft, handle, cursor[axis])
        return

    if handle == "center":
        draft.center = cursor
    elif draft.shape in marks.SHAPES[:3]:
        if handle == "new":
            draft.start, draft.end = start, cursor
            draft.t0, draft.t1 = 0, 1
        else:
            setattr(draft, handle, cursor)
        if draft.shape != "LINE":
            fixed = int(draft.shape == "H_LINE")
            draft.end[fixed] = draft.start[fixed]
    else:
        w, h = marks.dimensions(layout)
        if draft.shape in ("CIRCLE", "ARC"):
            if handle == "new":
                draft.center = start
                draft.t0, draft.t1 = 0, 1
            cx, cy = marks.atlas(box, draft.center)
            x, y = (cursor_uv[0] - cx) * w, (cursor_uv[1] - cy) * h
            angle = math.degrees(math.atan2(y, x)) % 360
            if handle == "sweep":
                draft.sweep_deg = (angle - draft.start_deg) % 360 or 360
            else:
                draft.radius_mm = math.hypot(x, y)
                if draft.shape == "ARC":
                    draft.start_deg = angle
        else:
            if handle == "new":
                draft.center = [(x + y)*.5 for x, y in zip(start, cursor)]
                draft.t0, draft.t1 = 0, 1
            cx, cy = marks.atlas(box, draft.center)
            draft.width_mm = 2 * abs(cursor_uv[0] - cx) * w
            draft.height_mm = 2 * abs(cursor_uv[1] - cy) * h


def _outline(box):
    x0, y0, x1, y1 = box
    return ((x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0))


def _atlas_points(job):
    w, h = job["scale"]
    return [(x/w, y/h) for x, y in job["points"]]


def _preview_widths(job, draft):
    """Preview profile limits independently in physical units on each image axis."""
    w, h = job["scale"]
    opt = job["options"]
    widths = [(job["gap"] + opt["bevel_mm"], (.02, .95, .9, .7), "BOTH")]
    if opt["dust_mm"]:
        widths.append((opt["dust_mm"], _DUST, opt["dust_side"]))
    for distance, color, side in widths:
        if not distance:
            continue
        for sign, name in ((1, "LEFT"), (-1, "RIGHT")):
            if side not in (name, "BOTH"):
                continue
            if draft.anchor == "BORDER" and (draft.side in ("LEFT", "TOP")) == (sign > 0):
                continue
            points = []
            for a, b in zip(job["points"], job["points"][1:]):
                length = math.dist(a, b)
                if not length:
                    continue
                d = sign * distance / length
                dx, dy = (a[1] - b[1]) * d, (b[0] - a[0]) * d
                points.extend(((x+dx)/w, (y+dy)/h) for x, y in (a, b))
            yield color, points


def _saved(image, layout):
    key = image.as_pointer(), image[processing.KEY], layout
    if _CACHE.get("key") != key:
        state = processing.state_for(image, layout)
        paths = [(mark, _atlas_points(job)) for mark, job in marks.prepare(layout, state["paths"], check_pixels=False)]
        _CACHE.update(key=key, state=state, paths=paths)
    return _CACHE["state"], _CACHE["paths"]


def _draw():
    context = bpy.context
    draft = getattr(context.window_manager, "tss_processing", None)
    props = getattr(context.scene, "tss_settings", None)
    if not draft or not draft.visible or not props or not _should_draw_in_image_editor(context, props):
        return
    image = get_active_trim_image(context.scene)
    if not image or not image.get(processing.KEY):
        return
    try:
        layout = get_layout(image, context.scene)
        state, paths = _saved(image, layout)
    except (ValueError, KeyError, TypeError):
        return
    editing = draft.current(state)
    if not editing and not paths:
        return
    view = context.region.view2d
    groups = {}

    def stroke(points, color, width, *, pairs=False):
        pixels = [view.view_to_region(*uv, clip=False) for uv in points]
        lines = groups.setdefault((color, width), [])
        if pairs:
            lines.extend(pixels)
        else:
            for a, b in zip(pixels, pixels[1:]):
                lines.extend((a, b))

    for mark, points in paths:
        if editing and draft.target == mark["id"]:
            continue
        color = _DUST if mark.get("dust") != "AUTO" and mark.get("dust") else (.25, .84, 1., .95)
        stroke(points, _INK, 4)
        stroke(points, color, 2)

    tris, edges = [], []
    scale = get_dpi_scale()
    if editing and (owner := _owner(layout, draft)):
        handles = controls(layout, draft)
        raw = owner["rect_uv"]
        sampled = marks.effective(owner, layout["resolution"])
        stroke(_outline(raw), (.95, .95, .95, .7), 1)
        if sampled != raw:
            stroke(_outline(sampled), _DUST, 1)
        try:
            job = marks.describe(layout, dict(draft.values(layout), id=draft.target))
        except ValueError:
            stroke(handles.values(), _INVALID, 2)
        else:
            for color, points in _preview_widths(job, draft):
                stroke(points, color, 1, pairs=True)
            points = _atlas_points(job)
            stroke(points, _INK, 5)
            stroke(points, _ACTIVE, 3)
        for uv in handles.values():
            _append_pixel_quad(tris, edges, *view.view_to_region(*uv, clip=False), 4 * scale)

    line, poly = get_line_shader(prefer_polyline=True)
    size = get_viewport_size(context)
    previous = gpu.state.blend_get()
    gpu.state.blend_set("ALPHA")
    try:
        if tris:
            fill = get_builtin_gpu_shader("UNIFORM_COLOR")
            batch = batch_for_shader(fill, "TRIS", {"pos": tris})
            fill.bind()
            fill.uniform_float("color", (1., 1., 1., 1.))
            batch.draw(fill)
            groups[(_INK, 1.5)] = edges
        for (color, width), vertices in groups.items():
            if vertices:
                batch = batch_for_shader(line, "LINES", {"pos": vertices})
                bind_line_shader(line, poly, color, width * scale, size)
                batch.draw(line)
    finally:
        gpu.state.blend_set(previous)


def register():
    global _HANDLER
    if _HANDLER is None and not bpy.app.background:
        _HANDLER = bpy.types.SpaceImageEditor.draw_handler_add(_draw, (), "WINDOW", "POST_PIXEL")


def reset():
    _CACHE.clear()


def unregister():
    global _HANDLER
    if _HANDLER is not None:
        bpy.types.SpaceImageEditor.draw_handler_remove(_HANDLER, "WINDOW")
        _HANDLER = None
    reset()
