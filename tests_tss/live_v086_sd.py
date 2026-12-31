"""Opt-in Blender + Designer integration test. Use a disposable allowed folder."""
import json
import os
from pathlib import Path
import sys
import time

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import trim_sheet_studio as addon
from trim_sheet_studio.core import processing, layout_service
from trim_sheet_studio.operators import sd_sync


def wait_for(action):
    assert bpy.ops.tss.sd_task(action=action) == {"FINISHED"}
    deadline = time.monotonic() + 180
    while sd_sync._job:
        assert time.monotonic() < deadline
        sd_sync._poll()
        time.sleep(.15)
    sd_sync.reset()
    result = json.loads(image[sd_sync._STATUS])
    print(action, result)
    assert result["status"] == ("READY" if action == "probe" else "VERIFIED"), result
    return result


def mark(key, shape, **fields):
    return dict(op="add", id=key, values=dict(shape=shape, region="rgn_0", **fields))


folder = Path(os.environ["TSS_LIVE_FIXTURE"]).resolve()
project = folder / "检修板 A.sbs"
blend = folder / "sheet.blend"
addon.register()
if not blend.exists():
    existing = os.environ.get("TSS_LIVE_EXISTING") == "1"
    assert project.exists() == existing
    image = bpy.data.images.new("Door_A", width=1024, height=1024)
    image.use_fake_user = True
    bpy.context.scene.tss_settings.active_image = image
    layout = layout_service.save_layout(dict(
        texel_density_px_per_m=1000, default_padding_px=0,
        regions=[dict(uuid="rgn_0", rect_uv=[0, 0, 1, 1], tile_mode="FIT_LOCKED")],
    ), image=image)
    processing.initialize(image, layout)
    ops = [mark("hatch", "ROUND_RECT", center=[.5, .5], width_mm=800, height_mm=640, radius_mm=60,
                gap_mm=4, bevel_mm=8, dust="ADD", dust_mm=14, strength=.45),
           mark("bar", "H_LINE", start=[.27, .5], end=[.73, .5], dust="EXCLUDE", dust_mm=20)]
    for i, x in enumerate((.21, .79)):
        for j, y in enumerate((.29, .71)):
            ops.append(mark(f"bolt{i}{j}", "CIRCLE", center=[x, y], radius_mm=26))
    processing.patch(image, layout, 1, ops, manual=True)
    assert bpy.ops.tss.sd_binding(project=str(project), create=not existing, key="Door_A") == {"FINISHED"}
    wait_for("probe")
    result = wait_for("sync")
    assert result["verified_revision"] == 1
else:
    bpy.ops.wm.open_mainfile(filepath=str(blend))
    image = bpy.context.scene.tss_settings.active_image
    layout_service.save_layout(layout_service.get_layout(image), image=image)
    for width in map(int, os.environ.get("TSS_LIVE_WIDTHS", "8,8,4").split(",")):
        layout = layout_service.get_layout(image)
        state = processing.state_for(image, layout)
        if width != next(m.get("gap_mm", 4) for m in state["paths"] if m["id"] == "hatch"):
            processing.patch(image, layout, state["edit_revision"],
                             [dict(op="update", id="hatch", values={"gap_mm": width})], manual=True)
        result = wait_for("sync")
        assert result["verified_revision"] == (2 if width == 8 else 3)
        assert not result["needs_save"]
    wait_for("check")
bpy.ops.wm.save_as_mainfile(filepath=str(blend))
addon.unregister()
print("LIVE_TRIM_SHEET_OK")
