"""Shared UI and headless policy writes (100% headless via post-publish hooks)."""

from copy import deepcopy
import json
import bpy

from ..schema.layout_schema import IMAGE_PROP_KEY, get_region_by_id, normalize_layout
from ..schema.rules import merge
from ..utils.uv_compat import get_scene_conflicts
from .assembly import sync_groups
from .layout_service import get_active_trim_image, get_image_sheet_id, get_layout, save_layout

_POST_PUBLISH_HOOKS = []


def register_post_publish_hook(fn):
    """Register a callback `fn(scene, img, changed, result)` invoked after non-preview publish."""
    if fn not in _POST_PUBLISH_HOOKS:
        _POST_PUBLISH_HOOKS.append(fn)


def unregister_post_publish_hook(fn):
    """Unregister a previously registered post-publish callback."""
    if fn in _POST_PUBLISH_HOOKS:
        _POST_PUBLISH_HOOKS.remove(fn)


def clear_post_publish_hooks():
    """Remove all registered post-publish hooks."""
    _POST_PUBLISH_HOOKS.clear()


def apply_rules(img, rid, changes, *, manual=False, unlock=(), preview=False, auto_resize_fit_locked=None):
    img = img or get_active_trim_image()
    if not img or img.library:
        raise ValueError("请先选择可写图组")
    layout = deepcopy(get_layout(img))
    region = get_region_by_id(layout, rid)
    if not region:
        raise ValueError("区块已删除")
    scene = getattr(bpy.context, "scene", None)
    settings = getattr(scene, "tss_settings", None) if scene else None
    blocked = merge(
        region, changes, manual=manual, unlock=unlock, settings=settings
    )
    report = publish(img, layout, {rid}, preview, auto_resize_fit_locked=auto_resize_fit_locked)
    return dict(ok=True, region=region, blocked=blocked, **report)


def publish(img, layout, changed, preview=False, restrict=None, auto_resize_fit_locked=None):
    sid = get_image_sheet_id(img, persist=not preview)
    sync_settings = (
        {"auto_resize_fit_locked": bool(auto_resize_fit_locked)}
        if auto_resize_fit_locked is not None
        else None
    )
    result = sync_groups(sid, layout, changed, preview, restrict, settings=sync_settings)
    if not preview:
        save_layout(layout, image=img)
        scene = getattr(bpy.context, "scene", None)
        if scene is not None:
            existing = get_scene_conflicts(scene)
            touched = set(result["updated"]) | {n for row in result["skipped"] for n in row["objects"]}
            saved = [row for row in existing if not touched.intersection(row["objects"])]
            scene["tss_conflicts"] = json.dumps(saved + result["skipped"], ensure_ascii=False)
        for hook in list(_POST_PUBLISH_HOOKS):
            hook(scene, img, changed, result)
    return result


def replace_layout(img, data):
    img = img or get_active_trim_image()
    if not img or img.library:
        raise ValueError("没有可写图组")
    if not isinstance(data, dict) or not isinstance(data.get("regions"), list):
        raise ValueError("需要完整图组布局")
    if any(not isinstance(r, dict) for r in data["regions"]):
        raise ValueError("区块列表格式错误")

    has_existing = bool(img.get(IMAGE_PROP_KEY))
    old = get_layout(img) if has_existing else {"regions": [], "next_region_id": 1}
    previous = {r["id"]: r for r in old["regions"]}

    scene = getattr(bpy.context, "scene", None)
    settings = getattr(scene, "tss_settings", None) if scene else None

    # Defer validating partial rule patches on existing regions until merged against locked rules
    staged_regions = []
    for raw in data["regions"]:
        raw_id = raw.get("id")
        if raw_id is not None and int(raw_id) in previous and "rules" in raw:
            copy_r = dict(raw)
            copy_r["rules"] = {}
            staged_regions.append(copy_r)
        else:
            staged_regions.append(raw)

    staged = dict(data)
    staged["regions"] = staged_regions
    if img.size[0] > 0 and img.size[1] > 0:
        staged["resolution"] = [int(img.size[0]), int(img.size[1])]
    new = normalize_layout(staged)
    new["next_region_id"] = max(new["next_region_id"], old["next_region_id"])

    blocked, changed = {}, set()
    uuids = set()
    for raw, r in zip(data["regions"], new["regions"]):
        rid = r["id"]
        if r["uuid"] in uuids or int(raw.get("id", rid)) != rid:
            raise ValueError("区块标识重复")
        uuids.add(r["uuid"])
        before = previous.pop(rid, None)
        if not before:
            if rid < old["next_region_id"]:
                raise ValueError("已删除的编号不可复用")
            r["locks"] = []
            continue
        if "uuid" in raw and r["uuid"] != before["uuid"]:
            raise ValueError("区块身份不匹配")
        r["uuid"] = before["uuid"]
        r["rules"] = deepcopy(before["rules"])
        r["locks"] = list(before["locks"])
        raw_rules = raw.get("rules")
        if raw_rules:
            rule_patch = raw_rules
        elif before["rules"] and "tile_mode" in raw and raw["tile_mode"] != before["tile_mode"]:
            rule_patch = {"role": raw["tile_mode"]}
        else:
            rule_patch = {}
        denied = merge(r, rule_patch, settings=settings)
        if denied:
            blocked[str(rid)] = denied
        if any(
            r[k] != before[k] for k in ("rules", "rect_uv", "tile_mode", "physical_size_m", "padding_px")
        ):
            changed.add(rid)
    if any(r["locks"] for r in previous.values()):
        raise ValueError("整图写入不能删除含人工锁的区块")
    report = publish(img, new, changed | set(previous))
    return dict(ok=True, layout=deepcopy(get_layout(img)), blocked=blocked, **report)
