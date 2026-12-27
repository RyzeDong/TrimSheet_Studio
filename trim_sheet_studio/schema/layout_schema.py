# -*- coding: utf-8 -*-
"""Trim Sheet Layout Schema: data classes, validation, and JSON serialization."""

import json
import uuid
from .rules import normalize_rules, TILES

SCHEMA_VERSION = "1.3"
IMAGE_PROP_KEY = "tss_layout_json"
SCENE_PROP_KEY = "tss_fallback_layout_json"

VALID_TILE_MODES = ("TILE_U", "TILE_V", "TILE_UV", "FIT_LOCKED")
VALID_REMAINDER_MODES = ("FIT_NEAREST", "STRICT_CROP", "FIT_CEIL", "FIT_FLOOR")
VALID_REPEAT_MODES = ("REPEAT", "MIRROR")
VALID_ANCHOR_MODES = ("START", "CENTER", "END")

# High-contrast, pleasant palette for regions (RGBA)
DEFAULT_PALETTE = [
    [0.20, 0.56, 0.92, 0.40],  # Blue
    [0.92, 0.48, 0.18, 0.40],  # Orange
    [0.24, 0.78, 0.48, 0.40],  # Green
    [0.72, 0.36, 0.88, 0.40],  # Purple
    [0.92, 0.78, 0.18, 0.40],  # Yellow
    [0.18, 0.78, 0.82, 0.40],  # Cyan
    [0.90, 0.30, 0.46, 0.40],  # Rose
    [0.58, 0.76, 0.24, 0.40],  # Lime
]


def _clamp01(v):
    return max(0.0, min(1.0, float(v)))


def compute_physical_size_m(rect_uv, resolution, texel_density):
    """Compute (width_m, height_m) of a UV rectangle at given resolution and texel density (px/m)."""
    td = max(1.0, float(texel_density))
    res_w = max(1, int(resolution[0]))
    res_h = max(1, int(resolution[1]))
    u0, v0, u1, v1 = rect_uv
    w_px = abs(u1 - u0) * res_w
    h_px = abs(v1 - v0) * res_h
    return [round(w_px / td, 4), round(h_px / td, 4)]


def compute_padded_rect_uv(region, resolution):
    """
    Return inner UV bounds (u0, v0, u1, v1) with pixel padding applied on non-full-span borders.
    Full-span repeating axes (0..1) are NOT inset so seamless tiling stays intact.
    """
    u0, v0, u1, v1 = [float(x) for x in region["rect_uv"]]
    pad_px = max(0.0, float(region.get("padding_px", 0.0)))
    res_w = max(1.0, float(resolution[0]))
    res_h = max(1.0, float(resolution[1]))
    pad_u = pad_px / res_w
    pad_v = pad_px / res_h

    full_u = bool(region.get("full_span_u", False))
    full_v = bool(region.get("full_span_v", False))
    tile_mode = region.get("tile_mode", "TILE_U")

    # Inset U unless it is a seamless full-width repeating strip along U
    if not (full_u and tile_mode in ("TILE_U", "TILE_UV")):
        max_pu = max(0.0, (u1 - u0) * 0.25)
        pu = min(pad_u, max_pu)
        u0 += pu
        u1 -= pu

    # Inset V unless it is a seamless full-height repeating strip along V
    if not (full_v and tile_mode in ("TILE_V", "TILE_UV")):
        max_pv = max(0.0, (v1 - v0) * 0.25)
        pv = min(pad_v, max_pv)
        v0 += pv
        v1 -= pv

    return (u0, v0, u1, v1)


def normalize_region(raw, resolution, texel_density, fallback_id=1, default_padding_px=2):
    """Validate and normalize a single trim region dictionary."""
    rid = int(raw.get("id", fallback_id))
    ruuid = str(raw.get("uuid") or f"rgn_{uuid.uuid4().hex[:8]}")
    name = str(raw.get("name") or f"分区 {rid}")

    color = raw.get("color")
    if not color or len(color) < 3:
        color = list(DEFAULT_PALETTE[(rid - 1) % len(DEFAULT_PALETTE)])
    else:
        c = [float(x) for x in color[:4]]
        if len(c) == 3:
            c.append(0.40)
        color = c

    rect = raw.get("rect_uv") or [0.0, 0.0, 0.5, 0.25]
    if len(rect) < 4:
        rect = [0.0, 0.0, 0.5, 0.25]
    u0, v0, u1, v1 = [_clamp01(x) for x in rect[:4]]
    if u1 < u0:
        u0, u1 = u1, u0
    if v1 < v0:
        v0, v1 = v1, v0
    if abs(u1 - u0) < 1e-4:
        if u0 + 0.0625 <= 1.0:
            u1 = u0 + 0.0625
        else:
            u1 = 1.0
            u0 = max(0.0, 1.0 - 0.0625)
    if abs(v1 - v0) < 1e-4:
        if v0 + 0.0625 <= 1.0:
            v1 = v0 + 0.0625
        else:
            v1 = 1.0
            v0 = max(0.0, 1.0 - 0.0625)
    rect_uv = [round(u0, 6), round(v0, 6), round(u1, 6), round(v1, 6)]

    full_span_u = u0 <= 1e-4 and u1 >= 1.0 - 1e-4
    full_span_v = v0 <= 1e-4 and v1 >= 1.0 - 1e-4

    tile_mode = raw.get("tile_mode") or "TILE_U"
    if tile_mode not in VALID_TILE_MODES:
        tile_mode = "TILE_U"

    def_rem = raw.get("default_remainder") or "FIT_NEAREST"
    if def_rem not in VALID_REMAINDER_MODES:
        def_rem = "FIT_NEAREST"

    def_rep = raw.get("default_repeat") or "REPEAT"
    if def_rep not in VALID_REPEAT_MODES:
        def_rep = "REPEAT"

    raw_pad = raw.get("padding_px")
    pad_px = max(0, int(default_padding_px if raw_pad is None else raw_pad))
    phys = compute_physical_size_m(rect_uv, resolution, texel_density)

    ai_meta_in = raw.get("ai_meta") or {}
    valid_bevel_edges = ("TOP", "BOTTOM", "LEFT", "RIGHT")
    raw_bevels = ai_meta_in.get("bevel_edges") or ()
    bevel_edges = []
    if isinstance(raw_bevels, (list, tuple)):
        for edge_name in raw_bevels:
            key = str(edge_name).strip().upper()
            if key in valid_bevel_edges and key not in bevel_edges:
                bevel_edges.append(key)
    raw_angle = ai_meta_in.get("bevel_angle_deg")
    if raw_angle is None:
        bevel_angle_deg = 45.0 if bevel_edges else 0.0
    else:
        bevel_angle_deg = max(0.0, min(89.0, float(raw_angle)))
    raw_bwidth = ai_meta_in.get("bevel_width_px")
    bevel_width_px = max(0, int(raw_bwidth)) if raw_bwidth is not None else 0
    ai_meta = {
        "semantic_role": str(ai_meta_in.get("semantic_role", "generic_trim")),
        "material_tag": str(ai_meta_in.get("material_tag", "generic")),
        "preferred_normal": str(ai_meta_in.get("preferred_normal", "ANY")),
        "height_range_m": list(ai_meta_in.get("height_range_m") or [0.05, 4.0]),
        "notes": str(ai_meta_in.get("notes", "")),
        "bevel_edges": bevel_edges,
        "bevel_angle_deg": bevel_angle_deg,
        "bevel_width_px": bevel_width_px,
    }

    raw_rules = raw.get("rules")
    rules = normalize_rules({} if raw_rules is None else raw_rules)
    raw_locks = raw.get("locks")
    locks = set(() if raw_locks is None else raw_locks)
    if (raw_rules or {}).get("role") in ("SKIRT", "PANEL", "FIXED_U") and "role" in locks:
        locks.add("fixed_height")
    tile_mode = TILES.get(rules.get("role"), tile_mode)
    return {
        "rules": rules,
        "locks": sorted(locks & rules.keys()),
        "id": rid,
        "uuid": ruuid,
        "name": name,
        "color": color,
        "rect_uv": rect_uv,
        "padding_px": pad_px,
        "tile_mode": tile_mode,
        "full_span_u": full_span_u,
        "full_span_v": full_span_v,
        "default_remainder": def_rem,
        "default_repeat": def_rep,
        "physical_size_m": phys,
        "ai_meta": ai_meta,
    }


def normalize_layout(raw):
    """Validate and normalize a full Trim Sheet Layout dictionary."""
    if not isinstance(raw, dict):
        raw = {}

    if str(raw.get("schema_version") or "1.0") not in ("1.0", "1.1", "1.2", SCHEMA_VERSION):
        raise ValueError("布局版本不受支持，已保留原数据")
    res = raw.get("resolution") or [2048, 2048]
    res_w = max(64, int(res[0])) if len(res) >= 1 else 2048
    res_h = max(64, int(res[1])) if len(res) >= 2 else 2048
    resolution = [res_w, res_h]

    raw_td = raw.get("texel_density_px_per_m")
    td = max(16.0, float(512.0 if raw_td is None else raw_td))
    raw_pad = raw.get("default_padding_px")
    def_pad = max(0, int(2 if raw_pad is None else raw_pad))
    raw_snap = raw.get("grid_snap_px")
    grid_snap = max(1, int(32 if raw_snap is None else raw_snap))

    regions_in = raw.get("regions") or []
    regions = []
    used_ids = set()
    next_id = 1
    for item in regions_in:
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id")
        req_id = int(next_id if raw_id is None else raw_id)
        while req_id <= 0 or req_id in used_ids:
            req_id = next_id
            next_id += 1
        used_ids.add(req_id)
        next_id = max(next_id, req_id + 1)
        item_copy = dict(item)
        item_copy["id"] = req_id
        regions.append(
            normalize_region(item_copy, resolution, td, fallback_id=req_id, default_padding_px=def_pad)
        )

    raw_next = raw.get("next_region_id")
    return {
        "schema_version": SCHEMA_VERSION,
        "image_name": str(raw.get("image_name") or ""),
        "resolution": resolution,
        "texel_density_px_per_m": td,
        "default_padding_px": def_pad,
        "grid_snap_px": grid_snap,
        "next_region_id": max(next_id, int(1 if raw_next is None else raw_next)),
        "regions": regions,
    }


def layout_to_json(layout_dict, *, normalized=False):
    """Serialize normalized layout dictionary to compact readable JSON."""
    clean = layout_dict if normalized else normalize_layout(layout_dict)
    return json.dumps(clean, ensure_ascii=False, indent=2)


def layout_from_json(json_str):
    """Parse JSON string into normalized layout dictionary."""
    if not json_str:
        return None
    try:
        data = json.loads(json_str)
    except (ValueError, TypeError):
        return None
    return normalize_layout(data)


def index_regions_by_id(layout_dict):
    """Build an O(1) dict[int, region_dict] lookup table for inner loops."""
    if not layout_dict:
        return {}
    return {int(r["id"]): r for r in layout_dict.get("regions", [])}


def get_region_by_id(layout_dict, region_id):
    """Find region dict by integer ID, or None."""
    if not layout_dict or region_id is None:
        return None
    rid = int(region_id)
    if rid <= 0:
        return None
    for r in layout_dict.get("regions", []):
        if int(r["id"]) == rid:
            return r
    return None
