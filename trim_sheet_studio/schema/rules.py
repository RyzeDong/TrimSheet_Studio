"""Mapping behaviours shared by layouts, operators and the offline API."""

import math

# The role field names an operation. Asset type and material belong to ai_meta.
ROLES = {
    "FIT_LOCKED": "单块平铺",
    "TILE_U": "二方横向平铺",
    "TILE_V": "二方纵向平铺",
    "TILE_UV": "四方连续平铺",
}
HINTS = {
    "FIT_LOCKED": "完整图案只用一次；可配合“适配单块尺寸”按区块大小调整矩形面或共面焊接面组",
    "TILE_U": "从左到右重复；可配合“适配单块尺寸”或“适配连续尺寸”调整矩形面或共面焊接面组",
    "TILE_V": "从下到上重复；可配合“适配单块尺寸”或“适配连续尺寸”调整矩形面或共面焊接面组",
    "TILE_UV": "横纵都重复；可配合“适配单块尺寸”或“适配连续尺寸”调整矩形面或共面焊接面组",
}
RESIZE_MODES = ("NONE", "SINGLE", "CONTINUOUS")


def normalize_resize_mode(value):
    if value is None or value is False:
        return "NONE"
    if value is True:
        return "SINGLE"
    mode = str(value).strip().upper()
    if mode not in RESIZE_MODES:
        raise ValueError("无效的尺寸适配模式，仅支持 NONE / SINGLE / CONTINUOUS")
    return mode


def uv_limit_for_mode(mode, fallback):
    """A full-span repeat can wrap in continuous mode. Other axes stay bounded."""
    if mode == "CONTINUOUS":
        return False
    if mode == "SINGLE":
        return True
    return fallback


def resize_mode_from_settings(props):
    """Read active resize mode ('NONE', 'SINGLE', 'CONTINUOUS') from scene TSS_Settings."""
    if props is None:
        return "NONE"
    if getattr(props, "auto_resize_single", False):
        return "SINGLE"
    if getattr(props, "auto_resize_continuous", False):
        return "CONTINUOUS"
    return "NONE"


TILES = {role: role for role in ROLES}
OLD_FIXED = ("FIXED_U", "SKIRT", "PANEL")
ALIASES = {
    **dict.fromkeys(OLD_FIXED, "TILE_U"),
    "WALL": "TILE_UV",
    "JAMB": "TILE_V",
    "LOCKED": "FIT_LOCKED",
}
CROP_ITEMS = [
    ("FIT_NEAREST", "就近取整，缩放铺满", "选最接近的整块数，均匀调整每块图案大小"),
    ("STRICT_CROP", "保持原尺寸，裁掉多余部分", "不缩放图案，按对齐方式裁掉边缘超出的部分"),
    ("FIT_CEIL", "向上取整，压缩铺满", "能放 2.3 块时，把 3 块完整图案压缩到这段长度"),
    ("FIT_FLOOR", "向下取整，拉伸铺满", "能放 2.3 块时，把 2 块完整图案拉伸到这段长度，至少保留一块"),
]
CROPS = {k: v for k, v, _ in CROP_ITEMS}
REPEAT_ITEMS = [
    ("REPEAT", "同向重复", "每块图案朝向相同，例如右、右、右"),
    ("MIRROR", "交替镜像", "沿平铺方向每隔一块翻转，例如右、左、右"),
]
TILE_MODE_ITEMS = [
    ("TILE_U", ROLES["TILE_U"], "沿横向拉长时按区块宽度自动切线重叠"),
    ("TILE_V", ROLES["TILE_V"], "沿纵向拉高时按区块高度自动切线重叠"),
    ("TILE_UV", ROLES["TILE_UV"], "横向纵向都会按周期自动切网格重叠"),
    ("FIT_LOCKED", ROLES["FIT_LOCKED"], "完整图案只出现一次（勾选适配尺寸后在更新时自动缩放独立面）"),
]
ANCHOR_ITEMS = [
    ("START", "从起点对齐", "起点花纹完整，零头留在末端"),
    ("CENTER", "居中对齐", "中间完整周期居中，零头均分在两头"),
    ("END", "从终点对齐", "终点花纹完整，零头留在起点"),
]
FIELDS = {"role", "fixed_height", "height_m", "repeat", "crop", "stretch"}


def preset(role):
    if role == "LEGACY":
        return {}
    key = ALIASES.get(role, role)
    if key not in ROLES:
        raise ValueError("未知的铺设方式")
    return dict(
        role=key,
        fixed_height=role in OLD_FIXED,
        height_m=0.0,
        repeat="REPEAT",
        crop="STRICT_CROP",
        stretch=role == "WALL",
    )


def effective_rules(region, settings=None):
    """Expose the actual mapping of an unmodified legacy region without writing it."""
    if region.get("rules"):
        return region["rules"].copy()
    data = preset(region.get("tile_mode", "TILE_U"))
    data["crop"] = getattr(settings, "remainder_mode", region.get("default_remainder", "FIT_NEAREST"))
    data["repeat"] = getattr(settings, "repeat_mode", region.get("default_repeat", "REPEAT"))
    return data


def normalize_rules(values):
    if not isinstance(values, dict) or set(values) - FIELDS:
        raise ValueError("区块规则包含未知参数")
    if not values:
        return {}
    role = values.get("role", "LEGACY")
    if role == "LEGACY":
        if set(values) - {"role"}:
            raise ValueError("请选择铺设方式后再设置规则")
        return {}
    data = {**preset(role), **values}
    role = data["role"] = ALIASES.get(role, role)
    if data["crop"] not in CROPS or data["repeat"] not in ("REPEAT", "MIRROR"):
        raise ValueError("无效的裁切或重复方式")
    h = data["height_m"]
    if not isinstance(h, (float, int)) or isinstance(h, bool) or not math.isfinite(h) or h < 0:
        raise ValueError("高度必须为非负有限数值")
    if not isinstance(data["stretch"], bool):
        raise ValueError("伸缩参数必须为布尔值")
    if data["stretch"] and role != "TILE_UV":
        raise ValueError("仅四方连续平铺可开启纵向伸缩，请先解除冲突的参数锁")
    if not isinstance(data["fixed_height"], bool) or (data["fixed_height"] and role != "TILE_U"):
        raise ValueError("只有二方横向平铺支持固定高度，请核对固定高度锁")
    if h and not data["fixed_height"]:
        raise ValueError("请先开启固定高度，或解除高度锁")
    return data


def merge(region, changes, *, manual=False, unlock=(), settings=None):
    if not isinstance(changes, dict) or set(changes) - FIELDS:
        raise ValueError("区块规则包含未知参数")
    if unlock and not manual:
        raise ValueError("仅允许人工解除参数锁")
    old = effective_rules(region, settings)
    unlock_set = set(unlock)
    locks = set(region.get("locks", ())) - unlock_set
    requested = changes.copy()
    source = requested.get("role")
    if source in ALIASES:
        requested["role"] = ALIASES[source]
        if source in OLD_FIXED:
            requested.setdefault("fixed_height", True)
        elif source == "WALL":
            requested.setdefault("stretch", True)
    blocked = {k for k in requested if not manual and k in locks and requested[k] != old[k]}
    patch = {k: v for k, v in requested.items() if k not in blocked}
    if not region.get("rules") and not patch:
        return sorted(blocked)
    role = patch.get("role", old["role"])
    if role == old["role"] and (region.get("rules") or "role" not in patch):
        base = old.copy()
    else:
        base = preset(role)
    for k in locks:
        if k not in base and k not in patch:
            raise ValueError("请先解除与铺设方式冲突的参数锁")
        base[k] = old[k]
    if patch.get("fixed_height") is False and "height_m" not in locks:
        base["height_m"] = 0.0
    base.update(patch)
    data = normalize_rules(base)
    if manual:
        locks.update(k for k in patch if k not in unlock_set and old.get(k) != data.get(k))
    region["rules"] = data
    region["locks"] = sorted(locks & data.keys())
    if role in TILES:
        region["tile_mode"] = TILES[role]
    return sorted(blocked)


def height(region):
    rule = region.get("rules", {})
    if rule.get("fixed_height"):
        return rule.get("height_m") or region["physical_size_m"][1]
    return None
