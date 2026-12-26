# -*- coding: utf-8 -*-
"""Blender 4.0 ~ 5.3+ compatibility helpers for Trim Sheet Studio."""

import json
import zlib
import bpy
import gpu

from ..schema.mesh_attrs import ATTR_FACE_UV


def ensure_bmesh_uv_layer(bm, uv_layer_name=""):
    """Return requested BMesh UV layer (or active/new fallback)."""
    if uv_layer_name:
        layer = bm.loops.layers.uv.get(uv_layer_name)
        if layer is None:
            raise ValueError(f"找不到指定的 UV 层 {uv_layer_name}，请先创建或更正名称")
        return layer
    layer = bm.loops.layers.uv.active
    if layer is None:
        layer = bm.loops.layers.uv.new("UVMap")
    return layer


def ensure_material_nodes(mat):
    """Ensure material node tree exists across Blender 4.x and 5.x+ without deprecation noise."""
    if mat.node_tree is None and hasattr(mat, "use_nodes"):
        try:
            mat.use_nodes = True
        except RuntimeError:
            pass
    return mat.node_tree


def find_node_by_type(nodes, node_type):
    """Find shader node by internal type (language-independent)."""
    for node in nodes:
        if node.type == node_type:
            return node
    return None


def get_builtin_gpu_shader(name):
    """Fetch built-in GPU shader safely across Blender 4.x and 5.x+."""
    try:
        return gpu.shader.from_builtin(name)
    except Exception:
        fallback_map = {
            "UNIFORM_COLOR": "3D_UNIFORM_COLOR",
            "SMOOTH_COLOR": "3D_SMOOTH_COLOR",
            "IMAGE": "2D_IMAGE",
        }
        fb = fallback_map.get(name)
        if fb:
            return gpu.shader.from_builtin(fb)
        raise


def get_line_shader(prefer_polyline=True):
    """Return (shader, is_polyline) so Metal/Vulkan/Core Profile get real line widths."""
    if prefer_polyline:
        try:
            return gpu.shader.from_builtin("POLYLINE_UNIFORM_COLOR"), True
        except Exception:
            pass
    return get_builtin_gpu_shader("UNIFORM_COLOR"), False


def bind_line_shader(shader, is_polyline, color, line_width, viewport_size):
    """Bind a line shader safely for both POLYLINE_UNIFORM_COLOR and UNIFORM_COLOR."""
    shader.bind()
    shader.uniform_float("color", color)
    if is_polyline:
        shader.uniform_float("viewportSize", viewport_size)
        shader.uniform_float("lineWidth", float(line_width))
    else:
        gpu.state.line_width_set(float(line_width))


def get_viewport_size(context):
    """Return (width, height) of current region safely."""
    region = getattr(context, "region", None)
    if region and region.width > 0 and region.height > 0:
        return (float(region.width), float(region.height))
    return (1280.0, 720.0)


def tag_redraw_all(context=None):
    """Request redraw for all VIEW_3D and IMAGE_EDITOR areas."""
    wm = getattr(context, "window_manager", None) if context else getattr(bpy.context, "window_manager", None)
    if not wm:
        return
    for window in wm.windows:
        screen = window.screen
        if not screen:
            continue
        for area in screen.areas:
            if area.type in {"VIEW_3D", "IMAGE_EDITOR"}:
                area.tag_redraw()


def sync_uv_editors_image(context, img):
    """Display `img` in all open UV/Image Editor areas cleanly."""
    if img is None:
        return
    wm = getattr(context, "window_manager", None) if context else getattr(bpy.context, "window_manager", None)
    if not wm:
        return
    for win in wm.windows:
        screen = win.screen
        if not screen:
            continue
        for area in screen.areas:
            if area.type == "IMAGE_EDITOR" and area.spaces.active:
                area.spaces.active.image = img


def get_scene_conflicts(scene):
    """Safely parse persisted scene conflict records without throwing on malformed custom props."""
    if scene is None:
        return []
    raw = scene.get("tss_conflicts", "[]")
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return data if isinstance(data, list) else []
    except (ValueError, TypeError):
        return []


def channel_id(name):
    """A persistent mesh integer so later rule changes can't fall back to a different UV."""
    return max(1, zlib.crc32(name.encode("utf-8")) & 0x7FFFFFFF) if name else 0


def uv_channels(bm):
    channels = {}
    for name in bm.loops.layers.uv.keys():
        key = channel_id(name)
        channels[key] = None if key in channels else bm.loops.layers.uv.get(name)
    return channels


def bound_uv(face, layers, channels, fallback):
    layer = layers.get(ATTR_FACE_UV)
    key = face[layer] if layer is not None else 0
    if not key:
        return fallback
    if not channels.get(key):
        raise ValueError("原绑定 UV 层已删除或重命名，请检查目标层并重新分配")
    return channels[key]
