"""Reopen the four delivered samples and repeat the batch test in a new process."""

from pathlib import Path
from time import perf_counter
import os
import sys
import bpy

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = Path(os.environ.get("TSS_SAMPLES_DIR", str(ROOT / "samples")))
sys.path.insert(0, str(ROOT))
import trim_sheet_studio as tss

tss.register()
from trim_sheet_studio.ai_bridge import api
from trim_sheet_studio.core import assembly, layout_service
from trim_sheet_studio.viewport import overlay_3d


def coords(objects):
    return {o.name: sorted(tuple(round(x, 4) for x in v.co) for v in o.data.vertices) for o in objects}


for name, n, h in [
    ("Kit_08", 8, 0.6),
    ("Kit_24", 24, 0.6),
    ("Building_before", 24, 0.6),
    ("Building_after", 24, 0.45),
]:
    bpy.ops.wm.open_mainfile(filepath=str(SAMPLES / (name + ".blend")), load_ui=False)
    sc = bpy.context.scene
    image = sc.tss_settings.active_image
    assert image and image.packed_file
    assert overlay_3d._on_depsgraph_update in bpy.app.handlers.depsgraph_update_post
    assert len(assembly.links()) >= 1
    meshes = [o for o in sc.objects if o.type == "MESH" and "kit_id" in o]
    assert len({o["kit_id"] for o in meshes}) == n
    for o in meshes:
        assert all(len(p.vertices) == 4 and p.area > 1e-8 for p in o.data.polygons)
        if o.data.attributes.get("tss_sheet_id"):
            r = api.check_trim_health(o.name)
            assert r["healthy"], (o.name, r)
    before = coords(meshes)
    if name == "Building_before":
        import runpy

        example = runpy.run_path(str(ROOT / "tests_tss" / "example_rules.py"))
        assert len(example["plan"]["updated"]) == 27 and coords(meshes) == before
    heights = [0.42, 0.54, 0.52, h]
    t = perf_counter()
    for height in heights:
        r = api.set_region_rules(2, {"height_m": height}, image.name)
        assert r["ok"] and not r["skipped"], r
    after = coords(meshes)
    assert before == after, [k for k in before if before[k] != after[k]]
    timing = round(1000 * (perf_counter() - t) / len(heights), 2)
    print("[ASSET]", name, n, len(r["updated"]), timing, flush=True)


# The text-only rename path should not repaint/repack 2048x2048 images.
from trim_sheet_studio.properties import sync_edit_props_from_active

sc.tss_settings.active_region_id = 2
sync_edit_props_from_active(sc)
generate = layout_service.generate_blockout_image
paints = []


def track(*args, **kwargs):
    paints.append(1)
    return generate(*args, **kwargs)


layout_service.generate_blockout_image = track
t = perf_counter()
for i in range(8):
    sc.tss_settings.edit_name = "Rename " + str(i)
print("[METRIC] mean rename ms", round(1000 * (perf_counter() - t) / 8, 2), "repaints", len(paints))
layout_service.generate_blockout_image = generate
assert not paints, paints
print("[PASS] saved samples, geometry roundtrip and rename performance")

# Standalone wall. Emulate artist size changes and request the same preview that
# drives the green lines, checking that only the input positions vary.
bpy.ops.wm.open_mainfile(filepath=str(SAMPLES / "Calibration.blend"), load_ui=False)
reference = bpy.data.objects["02  Reference - 15 cm"]
assert api.check_trim_health(reference.name)["healthy"]
assert len(reference.data.polygons) == 2
flat = bpy.data.objects["01  Try here - 1 m"]


def face_state(o):
    return (
        tuple(tuple(p.vertices) for p in o.data.polygons),
        tuple(tuple(v.uv) for uv in o.data.uv_layers for v in uv.data),
        tuple(m.name for m in o.data.materials),
    )


base = face_state(flat)
start = perf_counter()
for i in range(12):
    for v in flat.data.vertices:
        if v.co.x > 0.5:
            v.co.x = 4.05 + 0.02 * i
    flat.data.update()
    r = api.preview_trim_cuts(flat.name, remainder_mode="STRICT_CROP")
    assert r["ok"] and r["planned_cut_segments"] == 1, r
    assert face_state(flat) == base
print("[METRIC] drag preview ms", round(1000 * (perf_counter() - start) / 12, 2), "mesh writes 0")
for v in flat.data.vertices:
    if v.co.x > 0.5:
        v.co.x = 1
flat.data.update()
r = api.assign_faces_region(flat.name, [0], 1)
assert r["pending"] and face_state(flat) == base
assert api.apply_trim_sync(flat.name)["ok"]
assert api.check_trim_health(flat.name)["healthy"]
assert len(flat.data.polygons) == 2
start = perf_counter()
for _ in range(12):
    assert api.apply_trim_sync(flat.name)["ok"]
print("[METRIC] single wall sync ms", round(1000 * (perf_counter() - start) / 12, 2))
print("[PASS] calibration, drag and single-object sync")
