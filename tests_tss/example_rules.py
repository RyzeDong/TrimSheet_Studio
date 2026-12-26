"""Local, read-only by default. Run in Blender with Building_before.blend open."""

from importlib import import_module
import json

import bpy

# Set True only when intentionally updating a working copy of the sample.
APPLY = False
image = bpy.context.scene.tss_settings.active_image
if not image or image.name != "TSS_Metric_Architecture":
    raise RuntimeError("请先打开样本 Building_before.blend")
prefix = bpy.types.TSS_PT_main_3d.__module__.split(".ui.")[0]
api = import_module(prefix + ".ai_bridge.api")
rid = 2
patch = {"height_m": 0.45}
current = api.get_region_rules(rid, image.name)
if not current["ok"] or not current["rules"].get("fixed_height"):
    raise RuntimeError(current)
print("Current", current)
plan = api.set_region_rules(rid, patch, image.name, preview=True)
if not plan["ok"]:
    raise RuntimeError(plan["error"])
print(
    json.dumps(
        {key: plan[key] for key in ("updated", "cuts", "skipped", "blocked")},
        ensure_ascii=False,
        indent=2,
    )
)
if APPLY:
    if plan["skipped"] or plan["blocked"]:
        raise RuntimeError("请先检查未应用的组和锁定参数")
    result = api.set_region_rules(rid, patch, image.name)
    if not result["ok"] or result["skipped"] or result["blocked"]:
        raise RuntimeError(result)
    for obj in result["updated"]:
        report = api.check_trim_health(obj, image_name=image.name)
        if not report.get("healthy"):
            print("Review", obj, report)
    print("Updated objects", len(result["updated"]))
