# -*- coding: utf-8 -*-
"""Layout service: multi-slot cached load/save on Image/Scene, region CRUD, and JSON I/O."""

from collections import OrderedDict
from copy import deepcopy
import json
import os
import zlib
import bpy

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
from . import processing
from .gap_solver import (  # re-exported for backward compatibility
    find_empty_gap_rect,
    find_largest_empty_gap,
    snap_value_with_guides,
)
from .blockout_generator import (  # re-exported for backward compatibility
    create_or_update_blockout_image,
    ensure_trim_material_for_image,
    ensure_material_slot_on_object,
)

IMAGE_SHEET_ID_KEY = processing.LEGACY_ID

# Multi-slot bounded in-memory deserialization cache (eliminates multi-sheet thrashing)
_LAYOUT_CACHE_MAX = 32
_LAYOUT_CACHE = OrderedDict()


def clear_layout_cache():
    """Clear all cached deserialized layouts (call on load_pre / unregister)."""
    _LAYOUT_CACHE.clear()


def _cache_get(ckey):
    cached = _LAYOUT_CACHE.get(ckey)
    if cached is not None:
        _LAYOUT_CACHE.move_to_end(ckey)
        return deepcopy(cached)
    return None


def _cache_put(ckey, data):
    _LAYOUT_CACHE[ckey] = deepcopy(data)
    _LAYOUT_CACHE.move_to_end(ckey)
    while len(_LAYOUT_CACHE) > _LAYOUT_CACHE_MAX:
        _LAYOUT_CACHE.popitem(last=False)


def get_active_trim_image(scene=None):
    """Return the active Trim Sheet bpy.types.Image bound to scene settings, or None."""
    sc = scene or getattr(bpy.context, "scene", None)
    if sc is None:
        return None
    props = getattr(sc, "tss_settings", None)
    if props and getattr(props, "active_image", None):
        return props.active_image
    return None


def _parse_and_normalize(raw_json, *, image_name=None, res_sig=None, error_msg="图组布局损坏或版本过新，原数据已保留"):
    try:
        raw_dict = json.loads(raw_json)
    except (ValueError, TypeError):
        raise ValueError(error_msg)
    if not isinstance(raw_dict, dict):
        raise ValueError(error_msg)
    if image_name is not None:
        raw_dict["image_name"] = image_name
    if res_sig is not None:
        raw_dict["resolution"] = [res_sig[0], res_sig[1]]
    try:
        return normalize_layout(raw_dict)
    except (ValueError, TypeError, IndexError):
        raise ValueError(error_msg)


def get_layout(image=None, scene=None, auto_init_preset="MIXED_TEST_BLOCKS", persist=False):
    """
    Load normalized layout dict from Image custom prop (preferred) or Scene fallback.
    Returns a defensive copy so caller mutations never poison the in-memory cache.
    IMPORTANT: `persist` defaults to False so calling get_layout() inside Panel.draw() or
    GPU draw handlers NEVER mutates Blender ID data-blocks.
    """
    sc = scene or getattr(bpy.context, "scene", None)
    img = image or get_active_trim_image(sc)

    if img is not None:
        raw = img.get(IMAGE_PROP_KEY)
        if raw:
            res_sig = (int(img.size[0]), int(img.size[1])) if (img.size[0] > 0 and img.size[1] > 0) else None
            ckey = ("IMG", img.as_pointer(), img.name, res_sig, raw)
            cached = _cache_get(ckey)
            if cached is not None:
                return cached
            parsed = _parse_and_normalize(
                raw,
                image_name=img.name,
                res_sig=res_sig,
                error_msg="图组布局损坏或版本过新，原数据已保留",
            )
            _cache_put(ckey, parsed)
            return deepcopy(parsed)

    if sc is not None and img is None:
        raw_sc = sc.get(SCENE_PROP_KEY)
        if raw_sc:
            ckey = ("SCENE", sc.as_pointer(), raw_sc)
            cached = _cache_get(ckey)
            if cached is not None:
                return cached
            parsed = _parse_and_normalize(
                raw_sc,
                error_msg="场景回退布局损坏或版本过新，原数据已保留",
            )
            _cache_put(ckey, parsed)
            return deepcopy(parsed)

    if auto_init_preset:
        res = [int(img.size[0]), int(img.size[1])] if (img and img.size[0] > 0 and img.size[1] > 0) else [2048, 2048]
        td = 512.0
        if sc and hasattr(sc, "tss_settings"):
            td = float(sc.tss_settings.texel_density)
        ckey = ("PRESET", auto_init_preset, img.name if img else "", tuple(res), td)
        if not persist:
            cached = _cache_get(ckey)
            if cached is not None:
                return cached
        layout = get_preset_layout(auto_init_preset, image_name=(img.name if img else ""), resolution=res, texel_density=td)
        if persist:
            return save_layout(layout, image=img, scene=sc)
        _cache_put(ckey, layout)
        return deepcopy(layout)

    return normalize_layout({})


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
        except (TypeError, ValueError, OverflowError):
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
        sid = sid % 0x7FFFFFFF + 1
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
    Corrupt/future-version sheets are isolated so valid sheets continue working.
    """
    sc = scene or getattr(bpy.context, "scene", None)
    try:
        active_layout = get_layout(scene=sc)
    except ValueError:
        active_layout = {"regions": [], "resolution": [2048, 2048], "corrupt": True}
    smap = {0: active_layout}
    for img in list_trim_sheet_images(sc):
        sid = get_image_sheet_id(img, persist=False)
        if sid in smap:
            smap[sid] = {"regions": [], "resolution": [1, 1], "ambiguous": True}
        else:
            try:
                smap[sid] = get_layout(image=img, scene=sc)
            except ValueError:
                smap[sid] = {"regions": [], "resolution": [1, 1], "corrupt": True}
    return smap


def find_image_by_sheet_id(sheet_id, scene=None):
    """Find unique bpy.types.Image matching `sheet_id`, or None if missing/ambiguous."""
    if not sheet_id or int(sheet_id) <= 0:
        return None
    target = int(sheet_id)
    matches = [img for img in list_trim_sheet_images(scene) if get_image_sheet_id(img, persist=False) == target]
    if len(matches) != 1:
        return None
    return matches[0]


def resolve_layout_for_face(sheet_id, default_layout, sheet_layouts=None):
    """Look up the exact Trim Sheet layout for a face's `tss_sheet_id` (graceful fallback to default)."""
    if sheet_layouts and sheet_id and int(sheet_id) in sheet_layouts:
        return sheet_layouts[int(sheet_id)]
    if sheet_id and sheet_layouts is not None:
        return {"regions": [], "resolution": default_layout["resolution"]}
    return default_layout


def save_layout(layout_dict, image=None, scene=None):
    """Normalize once and persist layout dict to Image (if present) and active Scene fallback."""
    sc = scene or getattr(bpy.context, "scene", None)
    active_img = get_active_trim_image(sc)
    img = image or active_img

    prepared = dict(layout_dict) if isinstance(layout_dict, dict) else {}
    if img is not None:
        prepared["image_name"] = img.name
        if img.size[0] > 0 and img.size[1] > 0:
            prepared["resolution"] = [int(img.size[0]), int(img.size[1])]

    clean = normalize_layout(prepared)
    serialized = layout_to_json(clean, normalized=True)

    if img is not None:
        if processing.KEY in img:
            current = processing.identify(img)
            next_marks = processing.encode(processing.reconcile(current, clean))
            if next_marks != img[processing.KEY]:
                img[processing.KEY] = next_marks
        img[IMAGE_PROP_KEY] = serialized
        get_image_sheet_id(img, persist=True)
        res_sig = (int(img.size[0]), int(img.size[1])) if (img.size[0] > 0 and img.size[1] > 0) else None
        _cache_put(("IMG", img.as_pointer(), img.name, res_sig, serialized), clean)
    if sc is not None and (img is None or img == active_img):
        sc[SCENE_PROP_KEY] = serialized
        if img is None:
            _cache_put(("SCENE", sc.as_pointer(), serialized), clean)
    return deepcopy(clean)


def apply_preset(preset_key, image=None, scene=None):
    """Overwrite current layout with a built-in preset (blocked if any region holds manual locks)."""
    sc = scene or getattr(bpy.context, "scene", None)
    img = image or get_active_trim_image(sc)
    res = [int(img.size[0]), int(img.size[1])] if (img and img.size[0] > 0 and img.size[1] > 0) else [2048, 2048]
    td = float(sc.tss_settings.texel_density) if (sc and hasattr(sc, "tss_settings")) else 512.0
    layout = get_preset_layout(preset_key, image_name=(img.name if img else ""), resolution=res, texel_density=td)
    if img and img.get(IMAGE_PROP_KEY):
        old = get_layout(image=img, scene=sc)
        if any(r["locks"] for r in old["regions"]):
            raise ValueError("图组含人工锁，不能整组重置。请新建图组或先手动解锁")
        layout["next_region_id"] = max(old["next_region_id"], layout["next_region_id"])
    return save_layout(layout, image=img, scene=sc)


def _build_new_region(layout, *, name=None, rect_uv=None, tile_mode="TILE_U", color=None, padding_px=None, inherit=None):
    used_ids = {int(r["id"]) for r in layout["regions"]}
    next_id = layout["next_region_id"]
    while next_id in used_ids:
        next_id += 1

    if rect_uv is None:
        slot = (next_id - 1) % 4
        row = ((next_id - 1) // 4) % 4
        rect_uv = [slot * 0.25, row * 0.25, (slot + 1) * 0.25, (row + 1) * 0.25]

    if color is None:
        color = list(DEFAULT_PALETTE[(next_id - 1) % len(DEFAULT_PALETTE)])

    inherited = {}
    if inherit:
        for k in ("ai_meta", "default_remainder", "default_repeat"):
            if k in inherit:
                inherited[k] = deepcopy(inherit[k])
        if tile_mode == inherit.get("tile_mode", tile_mode):
            for k in ("rules", "locks"):
                if k in inherit:
                    inherited[k] = deepcopy(inherit[k])

    new_r = normalize_region(
        {
            "id": next_id,
            **inherited,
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
    return next_id, new_r


def add_region(layout_dict, name=None, rect_uv=None, tile_mode="TILE_U", color=None, padding_px=None, image=None, scene=None, inherit=None):
    """Add a new region to layout and persist."""
    layout = normalize_layout(layout_dict)
    next_id, new_r = _build_new_region(
        layout,
        name=name,
        rect_uv=rect_uv,
        tile_mode=tile_mode,
        color=color,
        padding_px=padding_px,
        inherit=inherit,
    )
    layout["regions"].append(new_r)
    layout["next_region_id"] = max(layout["next_region_id"], next_id + 1)
    saved = save_layout(layout, image=image, scene=scene)
    return saved, get_region_by_id(saved, next_id)


def update_region(layout_dict, region_id, updates, image=None, scene=None):
    """Update fields on an existing region and persist."""
    layout = normalize_layout(layout_dict)
    sc = scene or getattr(bpy.context, "scene", None)
    settings = getattr(sc, "tss_settings", None) if sc else None
    target = None
    for i, r in enumerate(layout["regions"]):
        if int(r["id"]) == int(region_id):
            merged = deepcopy(r)
            safe_updates = dict(updates)
            tile_changed = "tile_mode" in safe_updates and safe_updates["tile_mode"] != r["tile_mode"]
            if tile_changed:
                from ..schema.rules import merge

                new_tile = safe_updates.pop("tile_mode")
                safe_updates.pop("rules", None)
                merge(merged, {"role": new_tile}, manual=True, settings=settings)
            merged.update(safe_updates)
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


def remove_region(layout_dict, region_id, image=None, scene=None, *, force=False):
    """Remove a region by ID and persist (refuses locked regions unless force=True)."""
    layout = normalize_layout(layout_dict)
    target = get_region_by_id(layout, region_id)
    if target is not None and target.get("locks") and not force:
        raise ValueError("不能删除含人工锁的区块，请先在区块规则中解锁")
    layout["regions"] = [r for r in layout["regions"] if int(r["id"]) != int(region_id)]
    return save_layout(layout, image=image, scene=scene)


def split_region(layout_dict, region_id, direction="HORIZONTAL", image=None, scene=None):
    """
    Atomically split an existing region cleanly into two halves:
    - HORIZONTAL: left half + right half
    - VERTICAL: bottom half + top half
    Returns (saved_layout, new_region_dict) or (layout, None).
    """
    layout = normalize_layout(layout_dict)
    idx = next((i for i, r in enumerate(layout["regions"]) if int(r["id"]) == int(region_id)), None)
    if idx is None:
        return layout, None

    reg = layout["regions"][idx]
    u0, v0, u1, v1 = reg["rect_uv"]
    if direction == "HORIZONTAL":
        mid = round(0.5 * (u0 + u1), 6)
        rect_a = [u0, v0, mid, v1]
        rect_b = [mid, v0, u1, v1]
    else:
        mid = round(0.5 * (v0 + v1), 6)
        rect_a = [u0, v0, u1, mid]
        rect_b = [u0, mid, u1, v1]

    inherit = deepcopy(reg)
    if direction == "VERTICAL" and inherit.get("rules"):
        inherit["rules"]["height_m"] = 0.0
        inherit["locks"] = [k for k in inherit.get("locks", []) if k != "height_m"]

    # Newly introduced cut sides have no inherited contour treatment.
    updated_a = deepcopy(reg)
    updated_a["rect_uv"] = rect_a
    cut_sides = ("RIGHT", "LEFT") if direction == "HORIZONTAL" else ("TOP", "BOTTOM")
    for part, side in zip((updated_a, inherit), cut_sides):
        meta = part["ai_meta"]
        meta["bevel_edges"] = [edge for edge in meta["bevel_edges"] if edge != side]
    layout["regions"][idx] = normalize_region(
        updated_a,
        layout["resolution"],
        layout["texel_density_px_per_m"],
        fallback_id=int(region_id),
        default_padding_px=layout["default_padding_px"],
    )
    next_id, new_r = _build_new_region(
        layout,
        name=f"{reg['name']} B",
        rect_uv=rect_b,
        tile_mode=reg.get("tile_mode", "TILE_U"),
        padding_px=reg.get("padding_px", 2),
        inherit=inherit,
    )
    layout["regions"].append(new_r)
    layout["next_region_id"] = max(layout["next_region_id"], next_id + 1)
    saved = save_layout(layout, image=image, scene=scene)
    return saved, get_region_by_id(saved, next_id)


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


def export_layout_file(filepath, layout_dict):
    """Write normalized layout JSON to disk."""
    try:
        os.makedirs(os.path.dirname(os.path.abspath(filepath)), exist_ok=True)
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(layout_to_json(layout_dict))
        return {"ok": True, "filepath": filepath}
    except OSError as exc:
        return {"ok": False, "error": f"导出布局文件失败: {exc}"}


def _merge_imported_layout_locks(current, parsed, settings=None):
    """Preserve manual locks & UUID identity when importing a layout over an existing Trim Sheet."""
    from ..schema.rules import merge

    for old in current.get("regions", ()):
        if not old.get("locks"):
            continue
        incoming = get_region_by_id(parsed, old["id"])
        if not incoming or incoming["uuid"] != old["uuid"]:
            raise ValueError("导入会覆盖已锁定区块，请新建独立图组")
        changes = incoming["rules"]
        locks = incoming["locks"]
        incoming["rules"], incoming["locks"] = deepcopy(old["rules"]), list(old["locks"])
        merge(incoming, changes, settings=settings)
        incoming["locks"] = sorted(set(locks + old["locks"]) & incoming["rules"].keys())
    parsed["next_region_id"] = max(current["next_region_id"], parsed["next_region_id"])
    return parsed


def import_layout_file(filepath, image=None, scene=None):
    """Load layout JSON from disk with strict schema checks, protect manual locks, and persist to Image/Scene."""
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            text = f.read()
    except OSError as exc:
        return {"ok": False, "error": f"读取布局文件失败: {exc}"}
    try:
        parsed = layout_from_json(text, strict=True)
    except (TypeError, ValueError, IndexError) as exc:
        return {"ok": False, "error": str(exc)}
    if parsed is None:
        return {"ok": False, "error": "无法解析 JSON 布局文件"}
    sc = scene or getattr(bpy.context, "scene", None)
    settings = getattr(sc, "tss_settings", None) if sc else None
    img = image or get_active_trim_image(sc)
    if img and img.get(IMAGE_PROP_KEY):
        current = get_layout(img, sc)
        try:
            _merge_imported_layout_locks(current, parsed, settings=settings)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
    try:
        saved = save_layout(parsed, image=image, scene=sc)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "layout": saved}


def generate_blockout_image(layout_dict, image_name="TSS_Blockout_Trim", assign_to_objects=None, scene=None):
    """
    Generate a high-clarity procedural Trim Sheet blockout test image:
    - Each region colored cleanly with 5 cm calibration grid
    - Subtle material cues, metre markers and directional arrows
    """
    layout = normalize_layout(layout_dict)
    img = create_or_update_blockout_image(layout, image_name=image_name)

    layout["image_name"] = img.name
    saved = save_layout(layout, image=img, scene=scene)
    sc = scene or getattr(bpy.context, "scene", None)
    if sc and hasattr(sc, "tss_settings"):
        sc.tss_settings.active_image = img

    mat = ensure_trim_material_for_image(img)
    for obj in assign_to_objects or ():
        if obj and obj.type == "MESH" and not obj.data.library:
            ensure_material_slot_on_object(obj, mat)

    return {"ok": True, "image": img, "material": mat, "layout": saved}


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
    - Automatically loads sidecar `<stem>.trim.json` if present next to the image
      (protecting existing manual locks & UUID identity when reusing an existing sheet),
      otherwise initializes with `preset_key`
    - Creates/binds its corresponding material and sets it as the active Trim Sheet!
    """
    sc = scene or getattr(bpy.context, "scene", None)
    settings = getattr(sc, "tss_settings", None) if sc else None
    try:
        img = bpy.data.images.load(filepath, check_existing=True)
    except RuntimeError as exc:
        return {"ok": False, "error": f"加载贴图失败: {exc}"}
    res = [int(img.size[0]), int(img.size[1])] if (img.size[0] > 0 and img.size[1] > 0) else [2048, 2048]
    td = float(settings.texel_density) if settings is not None else 512.0

    current_layout = None
    if img.get(IMAGE_PROP_KEY):
        try:
            current_layout = layout_from_json(img.get(IMAGE_PROP_KEY))
        except (ValueError, TypeError, IndexError):
            return {"ok": False, "error": "该图片内嵌的布局数据损坏或版本过新，已保留原数据"}

    stem, _ext = os.path.splitext(filepath)
    sidecar_candidates = (f"{stem}.trim.json", f"{filepath}.trim.json")
    loaded_layout = None
    for cand in sidecar_candidates:
        if os.path.isfile(cand):
            try:
                with open(cand, "r", encoding="utf-8") as f:
                    loaded_layout = layout_from_json(f.read(), strict=True)
            except (OSError, ValueError, TypeError, IndexError) as exc:
                return {"ok": False, "error": f"配套布局文件无效: {exc}"}
            break

    if loaded_layout is not None:
        if current_layout is not None:
            try:
                _merge_imported_layout_locks(current_layout, loaded_layout, settings=settings)
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
    elif current_layout is not None:
        loaded_layout = current_layout
    else:
        loaded_layout = get_preset_layout(preset_key, image_name=img.name, resolution=res, texel_density=td)

    loaded_layout["image_name"] = img.name
    loaded_layout["resolution"] = res
    try:
        saved = save_layout(loaded_layout, image=img, scene=sc)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    mat = ensure_trim_material_for_image(img)
    if settings is not None:
        settings.active_image = img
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
