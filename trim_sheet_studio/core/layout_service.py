# -*- coding: utf-8 -*-
"""Layout service: load/save layouts on Image/Scene, edit regions, and generate blockout textures."""

import os
import zlib
import bpy
import numpy as np

from ..schema.layout_schema import (
    IMAGE_PROP_KEY,
    SCENE_PROP_KEY,
    DEFAULT_PALETTE,
    normalize_layout,
    normalize_region,
    layout_to_json,
    layout_from_json,
    get_region_by_id,
)
from ..schema.presets import get_preset_layout
from ..utils.uv_compat import ensure_material_nodes, find_node_by_type


def get_active_trim_image(scene=None):
    """Return the active Trim Sheet bpy.types.Image bound to scene settings, or None."""
    sc = scene or getattr(bpy.context, "scene", None)
    if sc is None:
        return None
    props = getattr(sc, "tss_settings", None)
    if props and getattr(props, "active_image", None):
        return props.active_image
    return None


# Fast in-memory deserialization cache to avoid json.loads() on every UI/GPU redraw
_LAYOUT_CACHE = {"key": None, "data": None}


def _copy_layout_fast(data):
    """Shallow-safe copy or return cached read-only layout dict."""
    return data


def get_layout(image=None, scene=None, auto_init_preset="MIXED_TEST_BLOCKS", persist=False):
    """
    Load normalized layout dict from Image custom prop (preferred) or Scene fallback.
    IMPORTANT: `persist` defaults to False so calling get_layout() inside Panel.draw() or
    GPU draw handlers NEVER mutates Blender ID data-blocks (which raises an error in draw context).
    """
    sc = scene or getattr(bpy.context, "scene", None)
    img = image or get_active_trim_image(sc)

    if img is not None:
        raw = img.get(IMAGE_PROP_KEY)
        if raw:
            res_sig = (int(img.size[0]), int(img.size[1])) if (img.size[0] > 0 and img.size[1] > 0) else None
            ckey = ("IMG", img.name, res_sig, raw)
            if _LAYOUT_CACHE["key"] == ckey and _LAYOUT_CACHE["data"] is not None:
                return _LAYOUT_CACHE["data"]
            try:
                parsed = layout_from_json(raw)
            except (ValueError, TypeError, IndexError):
                parsed = None
            if parsed is None:
                raise ValueError("图组布局损坏或版本过新，原数据已保留")
            if parsed is not None:
                parsed["image_name"] = img.name
                if res_sig is not None:
                    parsed["resolution"] = [res_sig[0], res_sig[1]]
                    parsed = normalize_layout(parsed)
                _LAYOUT_CACHE["key"] = ckey
                _LAYOUT_CACHE["data"] = parsed
                return parsed

    if sc is not None and img is None:
        raw_sc = sc.get(SCENE_PROP_KEY)
        if raw_sc:
            img_name = img.name if img is not None else ""
            ckey = ("SCENE", img_name, raw_sc)
            if _LAYOUT_CACHE["key"] == ckey and _LAYOUT_CACHE["data"] is not None:
                return _LAYOUT_CACHE["data"]
            parsed = layout_from_json(raw_sc)
            if parsed is not None:
                if img is not None:
                    parsed["image_name"] = img.name
                _LAYOUT_CACHE["key"] = ckey
                _LAYOUT_CACHE["data"] = parsed
                return parsed

    if auto_init_preset:
        res = [int(img.size[0]), int(img.size[1])] if (img and img.size[0] > 0 and img.size[1] > 0) else [2048, 2048]
        td = 512.0
        if sc and hasattr(sc, "tss_settings"):
            td = float(sc.tss_settings.texel_density)
        ckey = ("PRESET", auto_init_preset, img.name if img else "", tuple(res), td)
        if not persist and _LAYOUT_CACHE["key"] == ckey and _LAYOUT_CACHE["data"] is not None:
            return _LAYOUT_CACHE["data"]
        layout = get_preset_layout(auto_init_preset, image_name=(img.name if img else ""), resolution=res, texel_density=td)
        if persist:
            return save_layout(layout, image=img, scene=sc)
        _LAYOUT_CACHE["key"] = ckey
        _LAYOUT_CACHE["data"] = layout
        return layout

    return normalize_layout({})


IMAGE_SHEET_ID_KEY = "tss_sheet_id"


def compute_sheet_id_for_name(name):
    """Deterministic signed-32bit-safe positive integer ID (1 .. 2_000_000_000) from image/sheet name."""
    val = zlib.crc32(str(name or "default").encode("utf-8")) & 0x7FFFFFFF
    return max(1, val)


def get_image_sheet_id(img, persist=False):
    """Return stable positive integer sheet_id for a bpy.types.Image (read-only safe by default)."""
    if img is None:
        return 0
    existing = img.get(IMAGE_SHEET_ID_KEY)
    if existing is not None:
        try:
            v = int(existing)
            if v > 0:
                return v
        except Exception:
            pass
    sid = compute_sheet_id_for_name(img.name)
    taken = set()
    for other in bpy.data.images:
        if other != img:
            try:
                taken.add(int(other.get(IMAGE_SHEET_ID_KEY, 0)))
            except (TypeError, ValueError, OverflowError):
                continue
    while sid in taken:
        sid = sid % 0x7fffffff + 1
    if persist:
        img[IMAGE_SHEET_ID_KEY] = sid
    return sid


def list_trim_sheet_images(scene=None):
    """
    Discover all Trim Sheet Images registered in this .blend file:
    any bpy.data.images carrying `tss_layout_json` or currently bound as `active_image`.
    """
    sc = scene or getattr(bpy.context, "scene", None)
    active_img = get_active_trim_image(sc)
    sheets = []
    seen = set()
    for img in bpy.data.images:
        if img.get(IMAGE_PROP_KEY) or img.get("tss_is_blockout") or img == active_img:
            if img.name not in seen:
                sheets.append(img)
                seen.add(img.name)
    return sheets


def build_sheet_layout_map(scene=None):
    """
    Return dict[int sheet_id -> layout_dict] for all Trim Sheet images in the scene,
    plus fallback key `0 -> active_layout`.
    Enables multi-sheet meshes (e.g. Stone Trim + Metal Trim on the same building) to slice,
    preview, and health-check each face against ITS OWN Trim Sheet without cross-contamination!
    """
    sc = scene or getattr(bpy.context, "scene", None)
    active_layout = get_layout(scene=sc)
    smap = {0: active_layout}
    for img in list_trim_sheet_images(sc):
        sid = get_image_sheet_id(img, persist=False)
        if sid in smap:
            smap[sid] = {"regions": [], "resolution": [1, 1], "ambiguous": True}
        else:
            smap[sid] = get_layout(image=img, scene=sc)
    return smap


def find_image_by_sheet_id(sheet_id, scene=None):
    """Find bpy.types.Image matching `sheet_id`, or None."""
    if not sheet_id or int(sheet_id) <= 0:
        return None
    target = int(sheet_id)
    for img in list_trim_sheet_images(scene):
        if get_image_sheet_id(img, persist=False) == target:
            return img
    return None


def resolve_layout_for_face(sheet_id, default_layout, sheet_layouts=None):
    """Look up the exact Trim Sheet layout for a face's `tss_sheet_id` (graceful fallback to default)."""
    if sheet_layouts and sheet_id and int(sheet_id) in sheet_layouts:
        return sheet_layouts[int(sheet_id)]
    if sheet_id and sheet_layouts is not None:
        return {"regions": [], "resolution": default_layout["resolution"]}
    return default_layout


def save_layout(layout_dict, image=None, scene=None):
    """Normalize and persist layout dict to Image (if present) and Scene fallback."""
    _LAYOUT_CACHE["key"] = None
    _LAYOUT_CACHE["data"] = None
    sc = scene or getattr(bpy.context, "scene", None)
    img = image or get_active_trim_image(sc)

    clean = normalize_layout(layout_dict)
    if img is not None:
        clean["image_name"] = img.name
        if img.size[0] > 0 and img.size[1] > 0:
            clean["resolution"] = [int(img.size[0]), int(img.size[1])]
            clean = normalize_layout(clean)

    serialized = layout_to_json(clean)
    if img is not None:
        img[IMAGE_PROP_KEY] = serialized
        get_image_sheet_id(img, persist=True)
    if sc is not None:
        sc[SCENE_PROP_KEY] = serialized
    return clean


def apply_preset(preset_key, image=None, scene=None):
    """Overwrite current layout with a built-in preset."""
    sc = scene or getattr(bpy.context, "scene", None)
    img = image or get_active_trim_image(sc)
    res = [int(img.size[0]), int(img.size[1])] if (img and img.size[0] > 0 and img.size[1] > 0) else [2048, 2048]
    td = float(sc.tss_settings.texel_density) if (sc and hasattr(sc, "tss_settings")) else 512.0
    layout = get_preset_layout(preset_key, image_name=(img.name if img else ""), resolution=res, texel_density=td)
    if img and img.get(IMAGE_PROP_KEY):
        old = get_layout(image=img, scene=sc)
        if any(r["locks"] for r in old["regions"]):
            raise ValueError("图组含人工锁，不能整组重置。请新建图组或先手动解锁")
        layout["next_region_id"] = max(old["next_region_id"],layout["next_region_id"])
    return save_layout(layout, image=img, scene=sc)


def add_region(layout_dict, name=None, rect_uv=None, tile_mode="TILE_U", color=None, padding_px=None, image=None, scene=None, inherit=None):
    """Add a new region to layout and persist."""
    layout = normalize_layout(layout_dict)
    used_ids = {int(r["id"]) for r in layout["regions"]}
    next_id = layout["next_region_id"]
    while next_id in used_ids:
        next_id += 1

    if rect_uv is None:
        # Place in a sensible non-overlapping default slot
        slot = (next_id - 1) % 4
        row = ((next_id - 1) // 4) % 4
        rect_uv = [slot * 0.25, row * 0.25, (slot + 1) * 0.25, (row + 1) * 0.25]

    if color is None:
        color = list(DEFAULT_PALETTE[(next_id - 1) % len(DEFAULT_PALETTE)])

    new_r = normalize_region(
        {
            "id": next_id,
            **{k: inherit[k] for k in ("rules","locks","ai_meta","default_remainder","default_repeat")
               if inherit and k in inherit},
            "name": name or f"新区块 {next_id}",
            "rect_uv": rect_uv,
            "tile_mode": tile_mode,
            "color": color,
            "padding_px": layout["default_padding_px"] if padding_px is None else padding_px,
        },
        layout["resolution"],
        layout["texel_density_px_per_m"],
        fallback_id=next_id,
        default_padding_px=layout["default_padding_px"],
    )
    layout["regions"].append(new_r)
    saved = save_layout(layout, image=image, scene=scene)
    return saved, get_region_by_id(saved, next_id)


def update_region(layout_dict, region_id, updates, image=None, scene=None):
    """Update fields on an existing region and persist."""
    layout = normalize_layout(layout_dict)
    target = None
    for i, r in enumerate(layout["regions"]):
        if int(r["id"]) == int(region_id):
            merged = dict(r)
            if "tile_mode" in updates and updates["tile_mode"] != r["tile_mode"]:
                from ..schema.rules import merge
                merge(merged, {"role":updates["tile_mode"]}, manual=True)
            merged.update(updates)
            merged["id"] = int(region_id)
            layout["regions"][i] = normalize_region(
                merged,
                layout["resolution"],
                layout["texel_density_px_per_m"],
                fallback_id=int(region_id),
                default_padding_px=layout["default_padding_px"],
            )
            target = layout["regions"][i]
            break
    if target is None:
        return layout, None
    saved = save_layout(layout, image=image, scene=scene)
    return saved, get_region_by_id(saved, region_id)


def remove_region(layout_dict, region_id, image=None, scene=None):
    """Remove a region by ID and persist."""
    layout = normalize_layout(layout_dict)
    layout["regions"] = [r for r in layout["regions"] if int(r["id"]) != int(region_id)]
    return save_layout(layout, image=image, scene=scene)


def find_empty_gap_rect(layout_dict, click_u, click_v, eps=1e-4):
    """
    Given a point (click_u, click_v) in empty UV space [0, 1]^2, compute the largest
    non-overlapping empty rectangle containing that point by comparing horizontal-first
    and vertical-first ray expansions against neighbor regions and [0, 1] borders.
    Returns (u0, v0, u1, v1) or None if point lies inside an existing region.
    """
    cu = max(0.0, min(1.0, float(click_u)))
    cv = max(0.0, min(1.0, float(click_v)))
    regions = layout_dict.get("regions", [])

    # Check if point is already inside an existing region
    for r in regions:
        u0, v0, u1, v1 = r["rect_uv"]
        if (u0 + eps) < cu < (u1 - eps) and (v0 + eps) < cv < (v1 - eps):
            return None

    # Candidate A: vertical bounds at cu -> expand horizontally
    v_bot_a, v_top_a = 0.0, 1.0
    for r in regions:
        u0, v0, u1, v1 = r["rect_uv"]
        if (u0 + eps) < cu < (u1 - eps):
            if v1 <= cv + eps:
                v_bot_a = max(v_bot_a, v1)
            if v0 >= cv - eps:
                v_top_a = min(v_top_a, v0)
    u_left_a, u_right_a = 0.0, 1.0
    for r in regions:
        u0, v0, u1, v1 = r["rect_uv"]
        if v1 > v_bot_a + eps and v0 < v_top_a - eps:
            if u1 <= cu + eps:
                u_left_a = max(u_left_a, u1)
            if u0 >= cu - eps:
                u_right_a = min(u_right_a, u0)
    area_a = max(0.0, u_right_a - u_left_a) * max(0.0, v_top_a - v_bot_a)

    # Candidate B: horizontal bounds at cv -> expand vertically
    u_left_b, u_right_b = 0.0, 1.0
    for r in regions:
        u0, v0, u1, v1 = r["rect_uv"]
        if (v0 + eps) < cv < (v1 - eps):
            if u1 <= cu + eps:
                u_left_b = max(u_left_b, u1)
            if u0 >= cu - eps:
                u_right_b = min(u_right_b, u0)
    v_bot_b, v_top_b = 0.0, 1.0
    for r in regions:
        u0, v0, u1, v1 = r["rect_uv"]
        if u1 > u_left_b + eps and u0 < u_right_b - eps:
            if v1 <= cv + eps:
                v_bot_b = max(v_bot_b, v1)
            if v0 >= cv - eps:
                v_top_b = min(v_top_b, v0)
    area_b = max(0.0, u_right_b - u_left_b) * max(0.0, v_top_b - v_bot_b)

    if max(area_a, area_b) < 1e-4:
        return None
    if area_a >= area_b:
        return (round(u_left_a, 6), round(v_bot_a, 6), round(u_right_a, 6), round(v_top_a, 6))
    return (round(u_left_b, 6), round(v_bot_b, 6), round(u_right_b, 6), round(v_top_b, 6))


def find_largest_empty_gap(layout_dict):
    """Automatically probe candidate centers across the layout to find the biggest empty gap."""
    regions = layout_dict.get("regions", [])
    xs = sorted(set([0.0, 1.0] + [r["rect_uv"][0] for r in regions] + [r["rect_uv"][2] for r in regions]))
    ys = sorted(set([0.0, 1.0] + [r["rect_uv"][1] for r in regions] + [r["rect_uv"][3] for r in regions]))

    best_rect = None
    best_area = 0.0
    for i in range(len(xs) - 1):
        cx = 0.5 * (xs[i] + xs[i + 1])
        for j in range(len(ys) - 1):
            cy = 0.5 * (ys[j] + ys[j + 1])
            rect = find_empty_gap_rect(layout_dict, cx, cy)
            if rect is not None:
                area = (rect[2] - rect[0]) * (rect[3] - rect[1])
                if area > best_area:
                    best_area = area
                    best_rect = rect
    return best_rect


def split_region(layout_dict, region_id, direction="HORIZONTAL", image=None, scene=None):
    """
    Split an existing region cleanly into two halves:
    - HORIZONTAL: left half + right half
    - VERTICAL: bottom half + top half
    Returns (saved_layout, new_region_dict) or (layout, None).
    """
    layout = normalize_layout(layout_dict)
    reg = get_region_by_id(layout, region_id)
    if reg is None:
        return layout, None

    u0, v0, u1, v1 = reg["rect_uv"]
    if direction == "HORIZONTAL":
        mid = round(0.5 * (u0 + u1), 6)
        rect_a = [u0, v0, mid, v1]
        rect_b = [mid, v0, u1, v1]
    else:
        mid = round(0.5 * (v0 + v1), 6)
        rect_a = [u0, v0, u1, mid]
        rect_b = [u0, mid, u1, v1]

    saved, _ = update_region(layout, region_id, {"rect_uv": rect_a}, image=image, scene=scene)
    saved, new_r = add_region(
        saved,
        name=f"{reg['name']} B",
        rect_uv=rect_b,
        tile_mode=reg.get("tile_mode", "TILE_U"),
        padding_px=reg.get("padding_px", 2),
        inherit=reg,
        image=image,
        scene=scene,
    )
    return saved, new_r


def duplicate_region(layout_dict, region_id, image=None, scene=None):
    """Duplicate a region with a small visible offset (or next to it if room allows)."""
    layout = normalize_layout(layout_dict)
    reg = get_region_by_id(layout, region_id)
    if reg is None:
        return layout, None
    u0, v0, u1, v1 = reg["rect_uv"]
    w = u1 - u0
    h = v1 - v0
    if u1 + w <= 1.0 + 1e-4:
        nu0, nv0, nu1, nv1 = u1, v0, min(1.0, u1 + w), v1
    elif v1 + h <= 1.0 + 1e-4:
        nu0, nv0, nu1, nv1 = u0, v1, u1, min(1.0, v1 + h)
    else:
        nu0 = min(1.0 - w, u0 + 0.03125)
        nv0 = max(0.0, v0 - 0.03125)
        nu1 = nu0 + w
        nv1 = nv0 + h
    return add_region(
        layout,
        name=f"{reg['name']} 副本",
        rect_uv=[nu0, nv0, nu1, nv1],
        tile_mode=reg.get("tile_mode", "TILE_U"),
        padding_px=reg.get("padding_px", 2),
        inherit=reg,
        image=image,
        scene=scene,
    )


def snap_value_with_guides(val, neighbor_coords, snap_uv_tol, res_px, grid_snap_px=32, disable_snap=False):
    """
    Snap a 0..1 UV coordinate:
    1) Magnetic snap to neighbor region edges or [0.0, 1.0] if within `snap_uv_tol`
    2) Otherwise snap to pixel grid (`grid_snap_px`)
    Returns (snapped_val, hit_guide_or_None).
    """
    v = max(0.0, min(1.0, float(val)))
    if disable_snap:
        return round(v, 6), None

    best_cand = None
    best_dist = snap_uv_tol
    for c in neighbor_coords:
        d = abs(v - c)
        if d <= best_dist:
            best_dist = d
            best_cand = c
    if best_cand is not None:
        return round(best_cand, 6), best_cand

    if grid_snap_px and grid_snap_px > 0 and res_px > 0:
        px = round((v * res_px) / float(grid_snap_px)) * float(grid_snap_px)
        snapped = max(0.0, min(1.0, px / float(res_px)))
        return round(snapped, 6), None

    return round(v, 6), None


def export_layout_file(filepath, layout_dict):
    """Write normalized layout JSON to disk."""
    os.makedirs(os.path.dirname(os.path.abspath(filepath)), exist_ok=True)
    with open(filepath, "w", encoding="utf-8") as f:
        f.write(layout_to_json(layout_dict))
    return {"ok": True, "filepath": filepath}


def import_layout_file(filepath, image=None, scene=None):
    """Load layout JSON from disk and persist to Image/Scene."""
    with open(filepath, "r", encoding="utf-8") as f:
        text = f.read()
    try:
        parsed = layout_from_json(text)
    except (TypeError,ValueError,IndexError) as exc:
        return {"ok":False, "error":str(exc)}
    if parsed is None:
        return {"ok": False, "error": "无法解析 JSON 布局文件"}
    img = image or get_active_trim_image(scene)
    if img and img.get(IMAGE_PROP_KEY):
        current = get_layout(img,scene)
        for old in current["regions"]:
            if not old["locks"]:
                continue
            incoming = get_region_by_id(parsed,old["id"])
            if not incoming or incoming["uuid"] != old["uuid"]:
                return {"ok":False,"error":"导入会覆盖已锁定区块，请新建独立图组"}
            from ..schema.rules import merge
            changes = incoming["rules"]
            locks = incoming["locks"]
            incoming["rules"],incoming["locks"] = old["rules"],old["locks"]
            try:
                merge(incoming,changes)
            except ValueError as exc:
                return {"ok":False,"error":str(exc)}
            incoming["locks"] = sorted(set(locks + old["locks"]) & incoming["rules"].keys())
        parsed["next_region_id"] = max(current["next_region_id"],parsed["next_region_id"])
    saved = save_layout(parsed, image=image, scene=scene)
    return {"ok": True, "layout": saved}


# ---------------------------------------------------------------------------
# Procedural Blockout Test Texture Generator (pure numpy, zero external deps)
# ---------------------------------------------------------------------------

def generate_blockout_image(layout_dict, image_name="TSS_Blockout_Trim", assign_to_objects=None, scene=None):
    """
    Generate a high-clarity procedural Trim Sheet blockout test image:
    - Each region colored cleanly with 5 cm calibration grid
    - Subtle material cues, metre markers and directional arrows
    """
    layout = normalize_layout(layout_dict)
    w, h = int(layout["resolution"][0]), int(layout["resolution"][1])
    td = float(layout["texel_density_px_per_m"])

    # Create dark neutral grid background
    buf = np.zeros((h, w, 4), dtype=np.float32)
    buf[:, :, 0] = 0.14
    buf[:, :, 1] = 0.14
    buf[:, :, 2] = 0.16
    buf[:, :, 3] = 1.0

    # Background metric grid
    step_bg = max(16, int(round(td * 0.25)))
    buf[::step_bg, :, :3] = 0.20
    buf[:, ::step_bg, :3] = 0.20

    from .calibration import paint_region

    for r in layout["regions"]:
        u0, v0, u1, v1 = r["rect_uv"]
        x0 = max(0, min(w - 1, int(round(u0 * w))))
        x1 = max(x0 + 1, min(w, int(round(u1 * w))))
        y0 = max(0, min(h - 1, int(round(v0 * h))))
        y1 = max(y0 + 1, min(h, int(round(v1 * h))))

        paint_region(buf[y0:y1, x0:x1], r, td)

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

    # Persist layout onto this image and bind as active image
    layout["image_name"] = img.name
    saved = save_layout(layout, image=img, scene=scene)
    sc = scene or getattr(bpy.context, "scene", None)
    if sc and hasattr(sc, "tss_settings"):
        sc.tss_settings.active_image = img

    # Create or update preview material and assign to requested mesh objects
    mat = ensure_trim_material_for_image(img)
    for obj in assign_to_objects or ():
        if obj and obj.type == "MESH" and not obj.data.library:
            ensure_material_slot_on_object(obj, mat)

    return {"ok": True, "image": img, "material": mat, "layout": saved}


def ensure_trim_material_for_image(img, uv_name=""):
    """
    Find an existing material using `img` (or create `MAT_<img.name>` with Principled BSDF -> Base Color).
    Returns bpy.types.Material or None if `img` is None.
    """
    if img is None:
        return None

    # 1. Prefer exact named material if it already uses this image
    preferred_name = f"MAT_{img.name}" + (f" [{uv_name}]" if uv_name else "")

    def matches(tex):
        if not tex or tex.image != img:
            return False
        conn = tex.inputs["Vector"].links
        if not conn:
            return not uv_name
        source = conn[0].from_node
        return source.type == 'UVMAP' and source.uv_map == uv_name

    existing = bpy.data.materials.get(preferred_name)
    if existing is not None and existing.node_tree:
        nt = existing.node_tree
        tex = find_node_by_type(nt.nodes, "TEX_IMAGE")
        if matches(tex):
            return existing

    # 2. Reuse any existing material whose primary TEX_IMAGE points to `img`
    for mat in bpy.data.materials:
        if not mat.node_tree:
            continue
        tex = find_node_by_type(mat.node_tree.nodes, "TEX_IMAGE")
        if matches(tex):
            return mat

    # 3. Create clean Principled BSDF material linked to `img`
    mat = bpy.data.materials.new(name=preferred_name)
    nt = ensure_material_nodes(mat)
    bsdf = find_node_by_type(nt.nodes, "BSDF_PRINCIPLED")
    out_node = find_node_by_type(nt.nodes, "OUTPUT_MATERIAL")
    if bsdf is None:
        bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    if out_node is None:
        out_node = nt.nodes.new("ShaderNodeOutputMaterial")
        nt.links.new(bsdf.outputs["BSDF"], out_node.inputs["Surface"])

    tex_node = find_node_by_type(nt.nodes, "TEX_IMAGE")
    if tex_node is None:
        tex_node = nt.nodes.new("ShaderNodeTexImage")
        tex_node.location = (-360, 260)
    tex_node.image = img
    if uv_name:
        uv = nt.nodes.new("ShaderNodeUVMap")
        uv.uv_map = uv_name
        uv.location = (-600,260)
        nt.links.new(uv.outputs["UV"],tex_node.inputs["Vector"])
    nt.links.new(tex_node.outputs["Color"], bsdf.inputs["Base Color"])
    return mat


def ensure_material_slot_on_object(obj, mat):
    """Ensure `mat` is in `obj.data.materials` and return its material slot index (or -1)."""
    if obj is None or obj.type != "MESH" or mat is None:
        return -1
    for idx, slot_mat in enumerate(obj.data.materials):
        if slot_mat == mat:
            return idx
    obj.data.materials.append(mat)
    return len(obj.data.materials) - 1


def create_new_trim_sheet_group(name, preset_key="ULTIMATE_TRIM", resolution=(2048, 2048), texel_density=512.0, scene=None):
    """Create a brand new independent procedural Trim Sheet group (does NOT overwrite existing sheets!)."""
    sc = scene or getattr(bpy.context, "scene", None)
    base_name = (name or "Trim_Group").strip()
    img_name = base_name
    suffix = 1
    while bpy.data.images.get(img_name) is not None:
        img_name = f"{base_name}_{suffix:02d}"
        suffix += 1
    layout = get_preset_layout(preset_key, image_name=img_name, resolution=resolution, texel_density=texel_density)
    return generate_blockout_image(layout, image_name=img_name, assign_to_objects=None, scene=sc)


def import_trim_sheet_image_group(filepath, preset_key="ULTIMATE_TRIM", scene=None):
    """
    Import a production Trim Sheet image from disk as a new Trim Sheet group:
    - Loads the image into Blender (reusing if already loaded)
    - Automatically loads sidecar `<stem>.trim.json` if present next to the image,
      otherwise initializes with `preset_key`
    - Creates/binds its corresponding material and sets it as the active Trim Sheet!
    """
    sc = scene or getattr(bpy.context, "scene", None)
    img = bpy.data.images.load(filepath, check_existing=True)
    res = [int(img.size[0]), int(img.size[1])] if (img.size[0] > 0 and img.size[1] > 0) else [2048, 2048]
    td = float(sc.tss_settings.texel_density) if (sc and hasattr(sc, "tss_settings")) else 512.0

    # Auto-detect sidecar .trim.json next to image file
    stem, _ext = os.path.splitext(filepath)
    sidecar_candidates = (f"{stem}.trim.json", f"{filepath}.trim.json")
    loaded_layout = None
    for cand in sidecar_candidates:
        if os.path.isfile(cand):
            try:
                with open(cand, "r", encoding="utf-8") as f:
                    loaded_layout = layout_from_json(f.read())
                if loaded_layout is not None:
                    break
            except Exception:
                pass

    if loaded_layout is None:
        if img.get(IMAGE_PROP_KEY):
            loaded_layout = layout_from_json(img.get(IMAGE_PROP_KEY))
        if loaded_layout is None:
            loaded_layout = get_preset_layout(preset_key, image_name=img.name, resolution=res, texel_density=td)

    loaded_layout["image_name"] = img.name
    loaded_layout["resolution"] = res
    saved = save_layout(loaded_layout, image=img, scene=sc)
    mat = ensure_trim_material_for_image(img)
    if sc and hasattr(sc, "tss_settings"):
        sc.tss_settings.active_image = img
    return {"ok": True, "image": img, "material": mat, "layout": saved}


def auto_refresh_blockout_if_needed(scene=None):
    """
    If the currently bound active image is a plugin-generated blockout test texture
    (`tss_is_blockout == True`), automatically repaint its pixels to stay 100% in sync
    with layout edits. Never touches user-imported production textures!
    """
    sc = scene or getattr(bpy.context, "scene", None)
    img = get_active_trim_image(sc)
    if img is None or not img.get("tss_is_blockout"):
        return False
    layout = get_layout(image=img, scene=sc)
    generate_blockout_image(layout, image_name=img.name, assign_to_objects=None, scene=sc)
    return True
