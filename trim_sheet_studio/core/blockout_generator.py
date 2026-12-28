# -*- coding: utf-8 -*-
"""Procedural blockout calibration image rendering and Trim material management."""

import bpy
import numpy as np

from ..utils.uv_compat import ensure_material_nodes, find_node_by_type
from .calibration import paint_region


def render_blockout_pixels(layout):
    """Render an RGBA float32 numpy array for the normalized `layout`."""
    w, h = int(layout["resolution"][0]), int(layout["resolution"][1])
    td = float(layout["texel_density_px_per_m"])

    buf = np.zeros((h, w, 4), dtype=np.float32)
    buf[:, :, 0] = 0.14
    buf[:, :, 1] = 0.14
    buf[:, :, 2] = 0.16
    buf[:, :, 3] = 1.0

    step_bg = max(16, int(round(td * 0.25)))
    buf[::step_bg, :, :3] = 0.20
    buf[:, ::step_bg, :3] = 0.20

    for r in layout["regions"]:
        u0, v0, u1, v1 = r["rect_uv"]
        x0 = max(0, min(w - 1, int(round(u0 * w))))
        x1 = max(x0 + 1, min(w, int(round(u1 * w))))
        y0 = max(0, min(h - 1, int(round(v0 * h))))
        y1 = max(y0 + 1, min(h, int(round(v1 * h))))
        paint_region(buf[y0:y1, x0:x1], r, td)

    return buf


def create_or_update_blockout_image(layout, image_name="TSS_Blockout_Trim"):
    """Create or update a packed Blender Image containing the blockout calibration texture."""
    w, h = int(layout["resolution"][0]), int(layout["resolution"][1])
    buf = render_blockout_pixels(layout)

    img = bpy.data.images.get(image_name)
    if img is None or not img.get("tss_is_blockout") or img.library:
        img = bpy.data.images.new(name=image_name, width=w, height=h, alpha=True)
    elif tuple(img.size) != (w, h):
        img.scale(w, h)

    img.pixels.foreach_set(buf.ravel())
    img.pack()
    img.update()
    img["tss_is_blockout"] = True
    img.use_fake_user = True
    return img


def _find_base_color_tex(nt):
    """Locate the TEX_IMAGE node feeding Principled BSDF Base Color, falling back to first TEX_IMAGE."""
    bsdf = find_node_by_type(nt.nodes, "BSDF_PRINCIPLED")
    if bsdf is not None:
        base_in = bsdf.inputs.get("Base Color")
        if base_in is not None and base_in.links:
            src = base_in.links[0].from_node
            if src.type == "TEX_IMAGE":
                return src
    return find_node_by_type(nt.nodes, "TEX_IMAGE")


def ensure_trim_material_for_image(img, uv_name="", *, create=True):
    """
    Find an existing writable material using `img` (or create `MAT_<img.name>` with Principled BSDF -> Base Color).
    With create=False only look up the material, without changing the active node.
    """
    if img is None:
        return None

    preferred_name = f"MAT_{img.name}" + (f" [{uv_name}]" if uv_name else "")

    def matches(tex):
        if not tex or tex.image != img:
            return False
        conn = tex.inputs["Vector"].links
        if not conn:
            return not uv_name
        source = conn[0].from_node
        return source.type == "UVMAP" and source.uv_map == uv_name

    # 1. Prefer exact named writable material if it already uses this image
    existing = bpy.data.materials.get(preferred_name)
    if existing is not None and not existing.library and existing.node_tree:
        tex = _find_base_color_tex(existing.node_tree)
        if matches(tex):
            if create:
                existing.node_tree.nodes.active = tex
            return existing

    # 2. Reuse any existing writable material whose Base Color TEX_IMAGE points to `img`
    for mat in bpy.data.materials:
        if mat.library or not mat.node_tree:
            continue
        tex = _find_base_color_tex(mat.node_tree)
        if matches(tex):
            if create:
                mat.node_tree.nodes.active = tex
            return mat

    if not create:
        return None

    # 3. Create clean Principled BSDF material linked to `img`
    mat = bpy.data.materials.new(name=preferred_name)
    nt = ensure_material_nodes(mat)
    bsdf = find_node_by_type(nt.nodes, "BSDF_PRINCIPLED")
    out_node = find_node_by_type(nt.nodes, "OUTPUT_MATERIAL")
    if bsdf is None:
        bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    if out_node is None:
        out_node = nt.nodes.new("ShaderNodeOutputMaterial")
    if not out_node.inputs["Surface"].links:
        nt.links.new(bsdf.outputs["BSDF"], out_node.inputs["Surface"])

    tex_node = find_node_by_type(nt.nodes, "TEX_IMAGE")
    if tex_node is None:
        tex_node = nt.nodes.new("ShaderNodeTexImage")
        tex_node.location = (-360, 260)
    tex_node.image = img
    if uv_name:
        uv = nt.nodes.new("ShaderNodeUVMap")
        uv.uv_map = uv_name
        uv.location = (-600, 260)
        nt.links.new(uv.outputs["UV"], tex_node.inputs["Vector"])
    nt.links.new(tex_node.outputs["Color"], bsdf.inputs["Base Color"])
    nt.nodes.active = tex_node
    return mat


def ensure_material_slot_on_object(obj, mat):
    """Ensure `mat` is in `obj.data.materials` and return its material slot index (or -1)."""
    if obj is None or obj.type != "MESH" or mat is None or obj.data.library:
        return -1
    for idx, slot_mat in enumerate(obj.data.materials):
        if slot_mat == mat:
            return idx
    obj.data.materials.append(mat)
    return len(obj.data.materials) - 1
