# -*- coding: utf-8 -*-
"""Blender 4.0 ~ 5.3+ compatibility helpers for Trim Sheet Studio."""

import bpy
import gpu

BLENDER_VERSION = bpy.app.version
IS_BLENDER_5_PLUS = BLENDER_VERSION >= (5, 0, 0)


def get_active_uv_layer_name(mesh_data):
    """Return active UV layer name, creating 'UVMap' if missing."""
    if not mesh_data.uv_layers:
        layer = mesh_data.uv_layers.new(name="UVMap")
        return layer.name
    active = mesh_data.uv_layers.active
    return active.name if active else mesh_data.uv_layers[0].name


def ensure_bmesh_uv_layer(bm, uv_layer_name=""):
    """Return requested BMesh UV layer (or active/new fallback)."""
    if uv_layer_name:
        layer = bm.loops.layers.uv.get(uv_layer_name)
        if layer is None:
            raise ValueError(f"找不到指定的 UV 层 {uv_layer_name}，请先创建或更正名称")
        return layer
    layer = bm.loops.layers.uv.active
    if layer is None:
        layer = bm.loops.layers.uv.new(uv_layer_name or "UVMap")
    return layer


def ensure_material_nodes(mat):
    """Ensure material node tree exists across Blender 4.x and 5.x+."""
    if hasattr(mat, "use_nodes") and not mat.use_nodes:
        try:
            mat.use_nodes = True
        except Exception:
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
    # Blender 4.0+ dropped '3D_UNIFORM_COLOR' / '2D_UNIFORM_COLOR' in favor of 'UNIFORM_COLOR'
    try:
        return gpu.shader.from_builtin(name)
    except Exception:
        fallback_map = {
            "UNIFORM_COLOR": "3D_UNIFORM_COLOR",
            "SMOOTH_COLOR": "3D_SMOOTH_COLOR",
            "POLYLINE_UNIFORM_COLOR": "UNIFORM_COLOR",
            "IMAGE": "2D_IMAGE",
        }
        fb = fallback_map.get(name)
        if fb:
            return gpu.shader.from_builtin(fb)
        raise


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


def channel_id(name):
    """A persistent mesh integer so later rule changes can't fall back to a different UV."""
    import zlib
    return max(1, zlib.crc32(name.encode("utf-8")) & 0x7fffffff) if name else 0


def uv_channels(bm):
    channels = {}
    for name in bm.loops.layers.uv.keys():
        key = channel_id(name)
        channels[key] = None if key in channels else bm.loops.layers.uv.get(name)
    return channels


def bound_uv(face, layers, channels, fallback):
    layer = layers.get("tss_uv_key")
    key = face[layer] if layer is not None else 0
    if not key:
        return fallback
    if not channels.get(key):
        raise ValueError("原绑定 UV 层已删除或重命名，请检查目标层并重新分配")
    return channels[key]
