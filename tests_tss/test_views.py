"""Render perspective probes in a private copy of the welded and separate test walls."""

from pathlib import Path
from mathutils import Vector
import json
import os
import sys
import bpy
import numpy as np

root = Path(__file__).resolve().parents[1]
samples = Path(os.environ.get("TSS_SAMPLES_DIR", str(root / "samples")))
sys.path.insert(0, str(root))
import trim_sheet_studio

trim_sheet_studio.register()
from trim_sheet_studio.ai_bridge import api

if not bpy.app.background or bpy.data.filepath:
    raise RuntimeError("Use a clean Blender background process")
out = (
    Path(os.environ["TSS_TEST_OUTPUT"]) / "views"
    if os.environ.get("TSS_TEST_OUTPUT")
    else samples / "views"
)
out.mkdir(parents=True, exist_ok=True)
bpy.ops.wm.open_mainfile(filepath=str(samples / "Kit_08.blend"), load_ui=False)
scene = bpy.context.scene
cam = scene.camera
cam.data.type = "PERSP"
cam.data.lens = 54
scene.render.resolution_x = 640
scene.render.resolution_y = 384
scene.render.film_transparent = True
scene.render.image_settings.color_mode = "RGBA"
scene.cycles.samples = 3
scene.cycles.use_denoising = False
scene.world.node_tree.nodes["Background"].inputs[0].default_value = (1, 1, 1, 1)
res = api.set_region_rules(1, {"height_m": 0.12})
assert not res["skipped"], res
res = api.set_region_rules(2, {"height_m": 0.45})
assert not res["skipped"], res
white = bpy.data.materials.new("Flat")
white.use_nodes = True
white.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value = (0.8, 0.8, 0.8, 1)
probes = []
for kit, kind in [(4, "Welded"), (7, "Overlap")]:
    targets = []
    for o in scene.objects:
        if o.type == "MESH":
            o.hide_render = o.get("kit_id") != kit
            if not o.hide_render:
                targets.append(o)
    vs = [o.matrix_world @ v.co for o in targets for v in o.data.vertices]
    center = Vector(
        (
            (max(p.x for p in vs) + min(p.x for p in vs)) / 2,
            0,
            min(p.z for p in vs) + (0.57 if kit == 4 else 0.12),
        )
    )
    path_samples = [("Near", (0.05, -2, 0.08)), ("Angle", (3, -4, 0.18)), ("Far", (6, -20, 0.55))]
    for step in range(1, 7):
        t = step / 7
        path_samples.append((f"Travel_{step:02d}", (0.05 + 5.95 * t, -2 - 18 * t, 0.08 + 0.47 * t)))
    for label, offset in path_samples:
        cam.location = center + Vector(offset)
        cam.rotation_euler = (-Vector(offset)).to_track_quat("-Z", "Y").to_euler()
        for material in ["Trim"] if label.startswith("Travel") else ["Flat", "Trim"]:
            scene.view_layers[0].material_override = white if material == "Flat" else None
            stem = kind + "_" + label + "_" + material
            path = out / (stem + ".png")
            scene.render.filepath = str(path)
            bpy.ops.render.render(write_still=True)
            # Central pixels span both sides of the seam, staying inside the silhouette.
            im = bpy.data.images.load(str(path), check_existing=False)
            data = np.empty(640 * 384 * 4, dtype=np.float32)
            im.pixels.foreach_get(data)
            alpha = data.reshape(384, 640, 4)[190:194, 303:337, 3]
            probes.append(dict(view=stem, minimum_alpha=float(alpha.min()), pixels=int(alpha.size)))
            bpy.data.images.remove(im)
(out / "seams.json").write_text(json.dumps(probes, indent=2))
assert all(p["minimum_alpha"] >= 0.995 for p in probes), probes
print("[PASS] visibility at seams", len(probes), "views, opaque centres")
