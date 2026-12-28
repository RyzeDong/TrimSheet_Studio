# -*- coding: utf-8 -*-
"""Trim Sheet Layout Schema: data classes, validation, and JSON serialization."""

import copy
import json
import math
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


def _is_finite_number(val):
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _clamp01(v):
    if not _is_finite_number(v):
        raise ValueError(f"无效的 UV 坐标值: {v!r}")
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


def compute_effective_pixel_size(region, resolution):
    """
    Return (raw_w_px, raw_h_px, eff_w_px, eff_h_px) for a region:
    total pixel dimensions vs actually sampleable inner pixels after padding inset.
    """
    res_w = max(1.0, float(resolution[0]))
    res_h = max(1.0, float(resolution[1]))
    u0, v0, u1, v1 = [float(x) for x in region["rect_uv"]]
    pu0, pv0, pu1, pv1 = compute_padded_rect_uv(region, resolution)
    raw_w = round(abs(u1 - u0) * res_w, 2)
    raw_h = round(abs(v1 - v0) * res_h, 2)
    eff_w = round(abs(pu1 - pu0) * res_w, 2)
    eff_h = round(abs(pv1 - pv0) * res_h, 2)
    return raw_w, raw_h, eff_w, eff_h


def normalize_region(raw, resolution, texel_density, fallback_id=1, default_padding_px=2, *, strict=False):
    """Validate and normalize a single trim region dictionary."""
    if not isinstance(raw, dict):
        raise ValueError("区块条目必须为字典对象")

    rid = int(raw.get("id", fallback_id))
    ruuid = str(raw.get("uuid") or f"rgn_{uuid.uuid4().hex[:8]}")
    name = str(raw.get("name") or f"分区 {rid}")

    color = raw.get("color")
    if not color or not isinstance(color, (list, tuple)) or len(color) < 3:
        color = list(DEFAULT_PALETTE[(rid - 1) % len(DEFAULT_PALETTE)])
    else:
        c = [float(x) for x in color[:4]]
        if len(c) == 3:
            c.append(0.40)
        color = c

    raw_rect = raw.get("rect_uv")
    if strict:
        if (
            not isinstance(raw_rect, (list, tuple))
            or len(raw_rect) != 4
            or not all(_is_finite_number(x) for x in raw_rect)
        ):
            raise ValueError(f"区块 #{rid} 缺少有效的 4 元数值 rect_uv")
        rect = raw_rect
    else:
        rect = raw_rect if isinstance(raw_rect, (list, tuple)) and len(raw_rect) >= 4 else [0.0, 0.0, 0.5, 0.25]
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

    raw_ai_meta = raw.get("ai_meta")
    if raw_ai_meta is None:
        ai_meta_in = {}
    elif isinstance(raw_ai_meta, dict):
        ai_meta_in = raw_ai_meta
    else:
        raise ValueError(f"区块 #{rid} 的 ai_meta 必须为字典对象")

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
        if not _is_finite_number(raw_angle):
            raise ValueError(f"区块 #{rid} 的 bevel_angle_deg 必须为数值")
        bevel_angle_deg = max(0.0, min(89.0, float(raw_angle)))
    raw_bwidth = ai_meta_in.get("bevel_width_px")
    if raw_bwidth is None:
        bevel_width_px = 0
    else:
        if not _is_finite_number(raw_bwidth):
            raise ValueError(f"区块 #{rid} 的 bevel_width_px 必须为数值")
        bevel_width_px = max(0, int(raw_bwidth))

    raw_hr = ai_meta_in.get("height_range_m")
    if raw_hr is None:
        height_range_m = [0.05, 4.0]
    elif isinstance(raw_hr, (list, tuple)) and len(raw_hr) >= 2 and all(_is_finite_number(x) for x in raw_hr[:2]):
        height_range_m = [float(raw_hr[0]), float(raw_hr[1])]
    else:
        height_range_m = [0.05, 4.0]

    # Preserve unknown extension keys in ai_meta for forward-compatible schema evolution
    ai_meta = copy.deepcopy(ai_meta_in)
    ai_meta.update(
        {
            "semantic_role": str(ai_meta_in.get("semantic_role", "generic_trim")),
            "material_tag": str(ai_meta_in.get("material_tag", "generic")),
            "preferred_normal": str(ai_meta_in.get("preferred_normal", "ANY")),
            "height_range_m": height_range_m,
            "notes": str(ai_meta_in.get("notes", "")),
            "bevel_edges": bevel_edges,
            "bevel_angle_deg": bevel_angle_deg,
            "bevel_width_px": bevel_width_px,
        }
    )

    raw_rules = raw.get("rules")
    if raw_rules is not None and not isinstance(raw_rules, dict):
        raise ValueError(f"区块 #{rid} 的 rules 必须为字典对象")
    rules = normalize_rules({} if raw_rules is None else raw_rules)
    raw_locks = raw.get("locks")
    if raw_locks is not None and not isinstance(raw_locks, (list, tuple, set)):
        raise ValueError(f"区块 #{rid} 的 locks 必须为列表")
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


def normalize_layout(raw, *, strict=False):
    """Validate and normalize a full Trim Sheet Layout dictionary."""
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("布局 JSON 根节点必须为对象")
        raw = {}

    if str(raw.get("schema_version") or "1.0") not in ("1.0", "1.1", "1.2", SCHEMA_VERSION):
        raise ValueError("布局版本不受支持，已保留原数据")

    if strict:
        if "regions" not in raw or not isinstance(raw.get("regions"), list):
            raise ValueError("无效的 Trim 布局文件：缺少 regions 列表")
        if "resolution" in raw:
            r_in = raw["resolution"]
            if (
                not isinstance(r_in, (list, tuple))
                or len(r_in) != 2
                or not all(_is_finite_number(v) and float(v) > 0 for v in r_in)
            ):
                raise ValueError("无效的 Trim 布局文件：resolution 必须为两个正数")
        if "texel_density_px_per_m" in raw:
            td_in = raw["texel_density_px_per_m"]
            if not _is_finite_number(td_in) or float(td_in) <= 0:
                raise ValueError("无效的 Trim 布局文件：texel_density_px_per_m 必须为正数")

    res = raw.get("resolution") or [2048, 2048]
    if not isinstance(res, (list, tuple)):
        raise ValueError("resolution 必须为二元列表")
    res_w = max(64, int(res[0])) if len(res) >= 1 else 2048
    res_h = max(64, int(res[1])) if len(res) >= 2 else 2048
    resolution = [res_w, res_h]

    raw_td = raw.get("texel_density_px_per_m")
    td = max(16.0, float(512.0 if raw_td is None else raw_td))
    raw_pad = raw.get("default_padding_px")
    def_pad = max(0, int(2 if raw_pad is None else raw_pad))
    raw_snap = raw.get("grid_snap_px")
    grid_snap = max(1, int(32 if raw_snap is None else raw_snap))

    regions_in = raw.get("regions")
    if regions_in is None:
        regions_in = []
    elif not isinstance(regions_in, list):
        raise ValueError("regions 必须为列表")

    regions = []
    used_ids = set()
    next_id = 1
    for item in regions_in:
        if not isinstance(item, dict):
            if strict:
                raise ValueError("无效的 Trim 布局文件：regions 中存在非对象条目")
            continue
        raw_id = item.get("id")
        if raw_id is not None and (isinstance(raw_id, bool) or not isinstance(raw_id, int)):
            if strict:
                raise ValueError(f"无效的区块 ID: {raw_id!r}")
        req_id = int(next_id if raw_id is None else raw_id)
        while req_id <= 0 or req_id in used_ids:
            req_id = next_id
            next_id += 1
        used_ids.add(req_id)
        next_id = max(next_id, req_id + 1)
        item_copy = dict(item)
        item_copy["id"] = req_id
        regions.append(
            normalize_region(
                item_copy,
                resolution,
                td,
                fallback_id=req_id,
                default_padding_px=def_pad,
                strict=strict,
            )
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


def layout_from_json(json_str, *, strict=False):
    """Parse JSON string into normalized layout dictionary."""
    if not json_str:
        if strict:
            raise ValueError("布局 JSON 内容为空")
        return None
    try:
        data = json.loads(json_str)
    except (ValueError, TypeError) as exc:
        if strict:
            raise ValueError(f"JSON 格式错误: {exc}") from exc
        return None
    if not isinstance(data, dict):
        if strict:
            raise ValueError("布局 JSON 根节点必须为对象")
        return None
    return normalize_layout(data, strict=strict)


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
