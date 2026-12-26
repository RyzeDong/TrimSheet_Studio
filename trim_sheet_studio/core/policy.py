"""Shared UI and headless policy writes."""

from copy import deepcopy
import json
import bpy
from ..schema.layout_schema import get_region_by_id, normalize_layout
from ..schema.rules import merge
from .assembly import sync_groups
from .layout_service import get_active_trim_image, get_image_sheet_id, get_layout, save_layout


def apply_rules(img, rid, changes, *, manual=False, unlock=(), preview=False):
    img = img or get_active_trim_image()
    if not img or img.library:
        raise ValueError("请先选择可写图组")
    layout = deepcopy(get_layout(img))
    region = get_region_by_id(layout, rid)
    if not region:
        raise ValueError("区块已删除")
    blocked = merge(
        region, changes, manual=manual, unlock=unlock, settings=bpy.context.scene.tss_settings
    )
    report = publish(img, layout, {rid}, preview)
    return dict(ok=True, region=region, blocked=blocked, **report)


def publish(img, layout, changed, preview=False, restrict=None):
    sid = get_image_sheet_id(img, persist=not preview)
    result = sync_groups(sid, layout, changed, preview, restrict)
    if not preview:
        save_layout(layout, image=img)
        scene = bpy.context.scene
        if scene.tss_settings.active_image == img and scene.tss_settings.active_region_id in changed:
            from ..properties import sync_edit_props_from_active

            sync_edit_props_from_active(scene)
        existing = json.loads(scene.get("tss_conflicts", "[]"))
        touched = set(result["updated"]) | {n for row in result["skipped"] for n in row["objects"]}
        saved = [row for row in existing if not touched.intersection(row["objects"])]
        scene["tss_conflicts"] = json.dumps(saved + result["skipped"], ensure_ascii=False)
        from ..viewport.batch_cache import mark_dirty
        from ..utils.uv_compat import tag_redraw_all

        mark_dirty()
        tag_redraw_all()
    return result


def replace_layout(img, data):
    img = img or get_active_trim_image()
    if not img or img.library:
        raise ValueError("没有可写图组")
    if not isinstance(data, dict) or not isinstance(data.get("regions"), list):
        raise ValueError("需要完整图组布局")
    old = get_layout(img)
    if any(not isinstance(r, dict) for r in data["regions"]):
        raise ValueError("区块列表格式错误")
    new = normalize_layout({**data, "resolution": list(img.size)})
    new["next_region_id"] = max(new["next_region_id"], old["next_region_id"])
    blocked, changed = {}, set()
    previous = {r["id"]: r for r in old["regions"]}
    ids = set()
    for raw, r in zip(data["regions"], new["regions"]):
        rid = r["id"]
        if r["uuid"] in ids or int(raw.get("id", rid)) != rid:
            raise ValueError("区块标识重复")
        ids.add(r["uuid"])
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
        denied = merge(r, raw.get("rules", {}))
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
