"""Run in an isolated Blender factory startup."""

from pathlib import Path
import sys
import bpy
import bmesh

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import trim_sheet_studio as tss

tss.register()
from trim_sheet_studio.ai_bridge import api
from trim_sheet_studio.core import layout_service as ls


def wall(name, width=1.0, heights=(1.0,)):
    mesh = bpy.data.meshes.new(name)
    zs = [0.0]
    for h in heights:
        zs.append(zs[-1] + h)
    mesh.from_pydata(
        [(x, 0, z) for z in zs for x in (0.0, width)],
        [],
        [(i, i + 1, i + 3, i + 2) for i in range(0, 2 * len(heights), 2)],
    )
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.collection.objects.link(obj)
    bpy.context.view_layer.objects.active = obj
    return obj


raw = {
    "resolution": [1024, 1024],
    "texel_density_px_per_m": 256,
    "default_padding_px": 0,
    "regions": [
        {"id": 1, "rect_uv": [0, 0, 1, 0.0375]},
        {"id": 2, "rect_uv": [0, 0.25, 0.5, 1], "tile_mode": "TILE_UV"},
        {"id": 3, "rect_uv": [0, 0.05, 1, 0.25]},
    ],
}
user_image = bpy.data.images.new("DoNotTouch", width=16, height=16)
o = wall("UV_guard")
o.data.uv_layers.new(name="Lightmap")
o.data.materials.append(bpy.data.materials.new("Original"))
result = ls.generate_blockout_image(raw, image_name="DoNotTouch", assign_to_objects=[o])
img = result["image"]
print("BASELINE", img.name, o.data.materials[0].name, flush=True)
assert img.name != "DoNotTouch" and user_image.size[0] == 16
assert o.data.materials[0].name == "Original"
assert not api.assign_faces_region(o.name, [0], 1, uv_layer="Missing")["ok"]
assert not api.set_trim_layout({}, "Missing")["ok"]
assert not api.assign_faces_region(o.name, [], 1)["ok"]
assert not o.data.attributes.get("tss_region_id")
assert api.assign_faces_region(o.name, [0], 1)["ok"]
assert not api.check_trim_health(o.name, uv_layer="Missing")["healthy"]
layout = ls.remove_region(ls.get_layout(img), 3, image=img)
layout, new = ls.add_region(layout, image=img)
assert new["id"] > 3
ls.save_layout(raw, image=img)
print("[PASS] resources, identity and empty scope")

from trim_sheet_studio.core import slice_engine as engine
from trim_sheet_studio.core.ring_topology import phase, cycle, breakpoints
from trim_sheet_studio.core import transaction


def assigned(o, i, rid, target=img):
    r = api.assign_faces_region(o.name, [i], rid, image_name=target.name)
    assert r["ok"], r
    return r


periods = {
    "resolution": [1024, 1024],
    "texel_density_px_per_m": 256,
    "default_padding_px": 0,
    "regions": [
        {"id": i + 1, "rect_uv": [0, i * 0.25, p / 4, (i + 1) * 0.25]}
        for i, p in enumerate((3.0, 2.0, 1.5))
    ],
}
pat = ls.generate_blockout_image(periods, "Periods")["image"]
multi = wall("Three_courses", 6, (1, 1, 1))
for i in range(3):
    assigned(multi, i, i + 1, pat)
for faces in ([0, 1, 2], [1], [4]):
    prev = engine.preview_trim_cuts_for_object(multi, ls.get_layout(pat), faces)
    assert prev["ok"] and len(prev["segments"]) == 15, prev
    r = api.apply_trim_sync(multi.name, faces)
    assert r["ok"] and len(multi.data.polygons) == 18, r
    assert all(len(f.vertices) == 4 for f in multi.data.polygons)
before = [v.co[:] for v in multi.data.vertices]
assert api.clear_autocuts(multi.name)["ok"]
assert len(multi.data.polygons) == 3
assert abs(phase(cycle(1.0, 4.0, "STRICT_CROP", "END"), 0, 1)[0] - 0.75) < 1e-6
assert phase(cycle(1.0, 4.0, "STRICT_CROP", "CENTER"), 0, 1)[:2] == (0.375, 0.625)
assert breakpoints(cycle(5.0, 4.0, "STRICT_CROP", "CENTER")) == [0.1, 0.9]
bpy.ops.object.select_all(action="DESELECT")
multi.select_set(True)
bpy.ops.object.mode_set(mode="EDIT")
bpy.ops.mesh.select_all(action="DESELECT")
assert not engine.apply_trim_sync_to_object(multi, ls.get_layout(pat), selected_only=True)["ok"]
write = transaction._write


def fail_once(obj, bm):
    transaction._write = write
    write(obj, bm)
    raise RuntimeError("rollback-test")


transaction._write = fail_once
r = api.apply_trim_sync(multi.name, [0, 1, 2])
assert r.get("error") == "rollback-test", r
assert len(bmesh.from_edit_mesh(multi.data).faces) == 3
bpy.ops.object.mode_set(mode="OBJECT")
print("[PASS] 18 quads, repeated partial sync, anchor, rollback")

from trim_sheet_studio.schema.rules import merge
from trim_sheet_studio.core.placement import cancel

rule_layout = ls.get_layout(img)
for reg, role in zip(rule_layout["regions"], ["SKIRT", "WALL", "PANEL"]):
    merge(reg, {"role": role})
merge(rule_layout["regions"][0], {"repeat": "MIRROR"}, manual=True)
assert merge(rule_layout["regions"][0], {"repeat": "REPEAT", "crop": "STRICT_CROP"}) == ["repeat"]
ls.save_layout(rule_layout, img)
square = wall("Square")
uv = square.data.uv_layers.new(name="UVMap")
for loop, xy in zip(uv.data, [(0, 0), (1, 0), (1, 1), (0, 1)]):
    loop.uv = xy
r = assigned(square, 0, 1)
assert r["pending"] and len(square.data.polygons) == 1 and not square.data.materials
assert cancel(square) and not square.data.attributes.get("tss_zone")
r = assigned(square, 0, 1)
assert api.preview_trim_cuts(square.name)["planned_cut_segments"] == 1
r = api.apply_trim_sync(square.name)
assert r["ok"] and len(square.data.polygons) == 2, r
for p in square.data.polygons:
    coords = [square.data.uv_layers.active.data[i].uv[:] for i in p.loop_indices]
    if p.center.z > 0.15:
        assert abs(min(pt[1] for pt in coords) - 0.15) < 0.0001, coords
    else:
        assert abs(max(pt[0] for pt in coords) - 0.25) < 0.0001, coords
assert api.check_trim_health(square.name)["healthy"]
painted = wall("PreassignedWall")
assert assigned(painted, 0, 2)["ok"]
assert assigned(painted, 0, 1)["pending"]
assert api.apply_trim_sync(painted.name)["ok"]
assert api.check_trim_health(painted.name)["healthy"]
assert set(x.value for x in painted.data.attributes["tss_region_id"].data) == {1, 2}
print("[PASS] manual locks, cancellation, 15cm strip and 85cm wall, real UVs")


def layers(name, heights, ids):
    obj = wall(name, 1, heights)
    for i, rid in enumerate(ids):
        assigned(obj, i, rid)
    return obj


def heights_of(obj):
    zs = sorted(set(round(v.co.z, 5) for v in obj.data.vertices))
    return [round(b - a, 4) for a, b in zip(zs, zs[1:])]


house = layers("Stack", (0.15, 0.8, 2.05), [1, 3, 2])
ratio = layers("Ratio", (0.15, 0.8, 1.2), [1, 2, 2])
preview = api.set_region_rules(3, {"height_m": 0.6}, img.name, preview=True)
assert preview["ok"] and heights_of(house) == [0.15, 0.8, 2.05], preview
r = api.set_region_rules(3, {"height_m": 0.6}, img.name)
assert "Stack" in r["updated"] and heights_of(house) == [0.15, 0.6, 2.25], (r, heights_of(house))
r = api.set_region_rules(1, {"height_m": 0.10, "repeat": "REPEAT"}, img.name)
assert r["blocked"] == ["repeat"] and heights_of(ratio) == [0.1, 0.82, 1.23], (r, heights_of(ratio))
r = api.set_region_rules(1, {"height_m": 0.15}, img.name)
assert heights_of(ratio) == [0.15, 0.8, 1.2], r
r = api.get_trim_layout(img.name)["layout"]
r["regions"][0]["rules"]["repeat"] = "REPEAT"
r["regions"][0]["locks"] = []
z = api.set_trim_layout(r, img.name)
assert z["ok"] and z["blocked"] == {"1": ["repeat"]}, z
assert api.get_region_rules(1, img.name)["rules"]["repeat"] == "MIRROR"
print("[PASS] batch rules, field locks, original proportions and restore")

from trim_sheet_studio.core.assembly import link_regions, unlink_regions
from trim_sheet_studio.core.transaction import draft, commit_group
from trim_sheet_studio.schema.mesh_attrs import ensure_bmesh_layers

plank = layers("Wood", (0.60,), [3])
upper = layers("Plaster", (2.405,), [2])
upper.location.z = 0.595
bpy.context.view_layer.update()
link_regions("HEIGHT", [(plank, 1), (upper, 1)])
for h in (0.7, 0.75, 0.6):
    r = api.set_region_rules(3, {"height_m": h}, img.name)
    assert plank.name in r["updated"], r
    a = max((plank.matrix_world @ v.co).z for v in plank.data.vertices)
    b = min((upper.matrix_world @ v.co).z for v in upper.data.vertices)
    assert abs(a - b - 0.005) < 1e-5 and abs(a - h) < 1e-5, (a, b, h)
print("[PASS] manual 5mm overlap preserved")
sill = layers("Protected", (0.15, 0.6, 0.15, 1.1), [1, 3, 2, 2])
with draft(sill) as bm:
    la = ensure_bmesh_layers(bm)
    for edge in bm.edges:
        if all(abs(v.co.z - 0.9) < 0.0001 for v in edge.verts):
            edge[la["tss_lock"]] = 1
    commit_group([(sill, bm, ())])
r = api.set_region_rules(3, {"height_m": 0.8}, img.name)
assert any("Protected" in skip["objects"] and "5 cm" in skip["reason"] for skip in r["skipped"]), r
assert heights_of(sill) == [0.15, 0.6, 0.15, 1.1] and heights_of(house) == [0.15, 0.8, 2.05], r
print("[PASS] conflicted group skipped, unrelated group committed")

runs = [layers(f"Run{i}", (0.15,), [1]) for i in range(4)]
pairs = [(o, 1) for o in runs]
link_regions("RUN", pairs)
r = api.set_region_rules(1, {}, img.name)
for i, o in enumerate(runs):
    us = [l.uv.x for l in o.data.uv_layers.active.data]
    assert abs(min(us) - i * 0.25) < 1e-5 and abs(max(us) - (i + 1) * 0.25) < 1e-5, (us, r)
unlink_regions("RUN", pairs)
r = api.set_region_rules(1, {}, img.name)
assert all(abs(min(l.uv.x for l in o.data.uv_layers.active.data)) < 1e-6 for o in runs)
print("[PASS] ABCD / AAAA")


def x_range(obj):
    xs = [loop.uv.x for loop in obj.data.uv_layers.active.data]
    return round(min(xs), 5), round(max(xs), 5)


two = [wall(f"Two_{i}", 2.0, (0.15,)) for i in range(2)]
for part in two:
    assigned(part, 0, 1)
pair = [(obj, 1) for obj in two]
before = [[v.co[:] for v in obj.data.vertices] for obj in two]
link_regions("RUN", pair, reverse=True)
assert api.apply_trim_sync(two[0].name)["ok"]
assert [x_range(obj) for obj in two] == [(0.5, 1.0), (0.0, 0.5)]
assert before == [[v.co[:] for v in obj.data.vertices] for obj in two]
two[1].scale.x = 0.5
bpy.context.view_layer.update()
assert api.apply_trim_sync(two[0].name)["ok"]
assert [x_range(obj) for obj in two] == [(0.25, 0.75), (0.0, 0.25)]
bpy.data.objects.remove(two[1], do_unlink=True)
result = api.apply_trim_sync(two[0].name)
assert not result["ok"] and x_range(two[0]) == (0.25, 0.75), result
assert unlink_regions("RUN", pair[:1])
assert api.apply_trim_sync(two[0].name)["ok"]
assert x_range(two[0]) == (0.0, 0.5)
print("[PASS] reversed 2m+2m run, member scale and missing member recovery")

# Two non-welded islands in a single object keep the explicit overlap.
loose_mesh = bpy.data.meshes.new("LooseIslands")
loose_mesh.from_pydata(
    [(x, 0, z) for z in (0, 0.6, 0.595, 3.0) for x in (0, 1)], [], [(0, 1, 3, 2), (4, 5, 7, 6)]
)
loose = bpy.data.objects.new("LooseIslands", loose_mesh)
bpy.context.collection.objects.link(loose)
assert api.set_region_rules(3, {"height_m": 0.6}, img.name)["ok"]
assigned(loose, 0, 3)
assigned(loose, 1, 2)
link_regions("HEIGHT", [(loose, 1), (loose, 2)])
for h in (0.5, 0.6):
    r = api.set_region_rules(3, {"height_m": h}, img.name)
    assert loose.name in r["updated"], r
    heights = sorted(set(round(v.co.z, 4) for v in loose.data.vertices))
    assert heights == [0.0, round(h - 0.005, 4), h, 3.0], heights
print("[PASS] two separate islands in one mesh preserve 5 mm overlap")

# Full art on a neighboring wall must survive cuts as one image.
from trim_sheet_studio.core import assembly
from trim_sheet_studio.viewport import overlay_3d
from pathlib import Path
import tempfile
import json

extra = ls.generate_blockout_image(
    {
        "resolution": [1024, 1024],
        "texel_density_px_per_m": 256,
        "default_padding_px": 0,
        "regions": [
            {"id": 1, "rect_uv": [0, 0, 0.25, 0.25]},
            {"id": 2, "rect_uv": [0, 0.25, 0.75, 1], "tile_mode": "FIT_LOCKED"},
        ],
    },
    "ProtectedArt",
)["image"]
art = wall("Art", 3, (1.0, 3.0))
assigned(art, 0, 1, extra)
assigned(art, 1, 2, extra)
old_uv = art.data.uv_layers.new(name="Lightmap", do_init=False)
for i, loop in enumerate(art.data.loops):
    v = art.data.vertices[loop.vertex_index].co
    old_uv.data[i].uv = (v.x / 3.0, v.z / 4.0)
art.data.uv_layers.active_index = 0
for ids in ([0, 1], [0]):
    r = api.apply_trim_sync(art.name, ids, image_name=extra.name)
    assert r["ok"] and len(art.data.polygons) == 6, r
    for p in art.data.polygons:
        for i in p.loop_indices:
            v = art.data.vertices[art.data.loops[i].vertex_index].co
            p2 = art.data.uv_layers["Lightmap"].data[i].uv
            assert abs(v.x / 3.0 - p2.x) < 1e-5 and abs(v.z / 4.0 - p2.y) < 1e-5, (i, p2[:], v[:])
            if p.center.z > 1:
                uv = art.data.uv_layers.active.data[i].uv
                assert abs(uv.x - v.x / 4.0) < 1e-5, (uv[:], v[:])
print("[PASS] FIT_LOCKED remains one image, interpolated Lightmap intact")

tri = bpy.data.meshes.new("Boundary")
tri.from_pydata([(0, 0, 0), (3, 0, 0), (3, 0, 1), (0, 0, 1), (0, 0, 2)], [], [(0, 1, 2, 3), (3, 2, 4)])
t = bpy.data.objects.new("Boundary", tri)
bpy.context.collection.objects.link(t)
assigned(t, 0, 1, extra)
r = api.apply_trim_sync(t.name, [0], image_name=extra.name)
assert not r["ok"] and [len(p.vertices) for p in t.data.polygons] == [4, 3], r
print("[PASS] refuse to split into adjacent triangle")

link_regions("RUN", pairs)
r = api.apply_trim_sync(runs[-1].name)
assert r["ok"] and abs(min(d.uv.x for d in runs[-1].data.uv_layers.active.data) - 0.75) < 1e-5, r
unlink_regions("RUN", pairs)
left = wall("Left", 3, (0.15,))
right = wall("Right", 2, (0.15,))
assigned(left, 0, 1)
assigned(right, 0, 1)
link_regions("RUN", [(left, 1), (right, 1)])
assert api.preview_trim_cuts(right.name)["planned_cut_segments"] == 1
r = api.apply_trim_sync(right.name)
assert r["ok"] and len(right.data.polygons) == 2, r
# Mirrored second cycle, because the user's lock remains enabled.
us = [round(d.uv.x, 4) for d in right.data.uv_layers.active.data]
assert set(us) == {0.75, 1.0}, us
assert api.apply_trim_sync(left.name)["ok"] and len(right.data.polygons) == 2
print("[PASS] 3 + 2 m crosses one mirrored period, manual re-sync retains run")

other = wall("Linked", 1, (0.15,))
assigned(other, 0, 1)
instance = bpy.data.objects.new("ScaledInstance", other.data)
bpy.context.collection.objects.link(instance)
instance.scale.x = 2
bpy.context.view_layer.update()
r = api.set_region_rules(1, {}, img.name)
assert any(other.name in row["objects"] for row in r["skipped"]), r
assert other.data == instance.data
bpy.data.objects.remove(instance, do_unlink=True)
print("[PASS] linked mesh with incompatible transforms remains untouched")

# Metric units, nonuniform scale and missing preview freshness.
scale = bpy.context.scene.unit_settings
scale.system = "METRIC"
scale.scale_length = 0.01
cm = wall("Centimetres", 50, (100,))
cm.scale.x = 2
bpy.context.view_layer.update()
r = assigned(cm, 0, 1)
assert r.get("pending")
cm.data.vertices[1].co.x += 1
assert not api.apply_trim_sync(cm.name)["ok"]
cm.data.vertices[1].co.x -= 1
r = assigned(cm, 0, 1)
r = api.apply_trim_sync(cm.name)
assert r["ok"] and api.check_trim_health(cm.name)["healthy"], r
assert sorted(set(round(v.co.z, 2) for v in cm.data.vertices)) == [0.0, 15.0, 100.0]
scale.scale_length = 1.0
bpy.data.objects.remove(cm, do_unlink=True)
print("[PASS] centimetres, scaled object and expired preview")

# Confirm a new artistic proportion, then perform a second adjustment.
bpy.ops.object.select_all(action="DESELECT")
bpy.context.view_layer.objects.active = ratio
ratio.select_set(True)
for v in ratio.data.vertices:
    if abs(v.co.z - 0.95) < 1e-5:
        v.co.z = 0.75
bpy.ops.object.mode_set(mode="EDIT")
bpy.ops.mesh.select_all(action="SELECT")
assert bpy.ops.tss.assembly(action="RATIO") == {"FINISHED"}
bpy.ops.object.mode_set(mode="OBJECT")
for h in (0.10, 0.15):
    r = api.set_region_rules(1, {"height_m": h}, img.name)
    values = heights_of(ratio)
    assert abs(values[1] / values[2] - 3 / 7) < 1e-4, (r, values)
print("[PASS] artist changes the design proportions to 7:3")

# Reproduce the old equally scaled but far too low density.
from trim_sheet_studio.core.region_assign import assign_region_to_faces

bad = wall("LowDensity")
bad_layout = ls.generate_blockout_image(
    {
        "resolution": [2048, 256],
        "texel_density_px_per_m": 512,
        "default_padding_px": 0,
        "regions": [{"id": 1, "rect_uv": [0, 0, 1, 0.3]}],
    },
    "Legacy",
)["image"]
q = api.assign_faces_region(bad.name, [0], 1, image_name=bad_layout.name)
assert q["pending"]
api.cancel_assignment(bad.name)
assert assign_region_to_faces(
    bad, 1, ls.get_layout(bad_layout), [0], map_uv_immediately=False, image=bad_layout
)["ok"]
h = api.apply_trim_sync(bad.name, [0], image_name=bad_layout.name, remainder_mode="STRICT_CROP")
assert h["ok"], h
report = api.check_trim_health(bad.name, image_name=bad_layout.name)
assert report["density_errors"] == [0] and not report["aspect_stretch"], report
assert all(abs(td - 76.8) < 0.01 for td in report["density_px_per_m"][0]), report
print("[PASS] 76.8 px/m reported even with perfect aspect ratio")

# A height override below the physical artwork height must crop on the first click,
# not only on the next batch sync. Exercise non-square images and two padding values.
for padding in (0, 2):
    proof = ls.generate_blockout_image(
        {
            "resolution": [2048, 1024],
            "texel_density_px_per_m": 512,
            "default_padding_px": padding,
            "regions": [
                {
                    "id": 1,
                    "rect_uv": [0, 0, 1, 0.30],
                    "padding_px": padding,
                    "rules": {"role": "PANEL", "height_m": 0.45},
                }
            ],
        },
        image_name=f"Short{padding}",
    )["image"]
    plank_test = wall(f"Short{padding}", 1, (0.45,))
    assert assigned(plank_test, 0, 1, proof)["ok"]
    for flip in (False, True):
        if flip:
            assert api.rotate_or_flip_faces(plank_test.name, [0], flip_u=True, image_name=proof.name)[
                "ok"
            ]
        health = api.check_trim_health(plank_test.name, image_name=proof.name)
        u, v = health["density_px_per_m"][0]
        assert abs(u - 512) < 0.01 and abs(v - (0.30 * 1024 - 2 * padding) / 0.6) < 0.01, (u, v)
    assert api.apply_trim_sync(plank_test.name, image_name=proof.name)["ok"]
    assert api.check_trim_health(plank_test.name, image_name=proof.name)["healthy"]
print("[PASS] non-square image, physical height override, inset density and flip")

target = wall("Two UV layers", 1, (0.15,))
target.data.uv_layers.new(name="Lightmap")
target.data.uv_layers.new(name="Trim")
target.data.uv_layers.active_index = 0
assert api.assign_faces_region(target.name, [0], 1, image_name=img.name, uv_layer="Trim")["ok"]
assert any(n.type == "UVMAP" and n.uv_map == "Trim" for n in target.data.materials[0].node_tree.nodes)
assert max(l.uv.x for l in target.data.uv_layers["Trim"].data) == 0.25
assert max(l.uv.x for l in target.data.uv_layers["Lightmap"].data) == 1.0
assert api.set_region_rules(1, {}, img.name)["ok"]
assert max(l.uv.x for l in target.data.uv_layers["Lightmap"].data) == 1.0
# Changing the current scene default for *other* assets must not rebind this one.
bpy.context.scene.tss_settings.target_uv_layer = "Lightmap"
r = api.set_region_rules(1, {}, img.name)
assert target.name in r["updated"], r
assert max(l.uv.x for l in target.data.uv_layers["Lightmap"].data) == 1.0
bpy.context.scene.tss_settings.target_uv_layer = "OtherAssetChannel"
r = api.set_region_rules(1, {}, img.name)
assert target.name in r["updated"], r
bpy.context.scene.tss_settings.target_uv_layer = "Lightmap"
target.data.uv_layers.remove(target.data.uv_layers["Trim"])
r = api.set_region_rules(1, {}, img.name)
assert any(target.name in skip["objects"] for skip in r["skipped"]), r
assert max(l.uv.x for l in target.data.uv_layers["Lightmap"].data) == 1.0
assert not api.check_trim_health(target.name)["ok"]
bpy.context.scene.tss_settings.target_uv_layer = ""
print("[PASS] target UV channel and shader binding, independent of scene defaults")
with tempfile.TemporaryDirectory() as d:
    file = str(Path(d) / "demo.trim.json")
    ls.export_layout_file(file, ls.get_layout(img))
    data = json.loads(Path(file).read_text("utf8"))
    data["regions"][0]["locks"] = []
    data["regions"][0]["rules"]["repeat"] = "REPEAT"
    Path(file).write_text(json.dumps(data), encoding="utf8")
    assert ls.import_layout_file(file, image=img)["ok"]
    assert api.get_region_rules(1, img.name)["rules"]["repeat"] == "MIRROR"
    assert not api.load_trim_preset(image_name=img.name)["ok"]
    assert not api.set_trim_layout({"schema_version": "100.0", "regions": []}, img.name)["ok"]
    key = img.name
    bpy.context.scene.tss_settings.active_image = img
    bpy.context.preferences.filepaths.save_version = 0
    path = str(Path(d) / "test.blend")
    bpy.ops.wm.save_as_mainfile(filepath=path)
    bpy.ops.wm.open_mainfile(filepath=path)
    assert api.get_region_rules(1, key)["locks"] == ["repeat"]
    assert overlay_3d._on_depsgraph_update in bpy.app.handlers.depsgraph_update_post
    assert len(assembly.links()) >= 2
    assert api.apply_trim_sync("Right")["ok"]
    assert len(bpy.data.objects["Right"].data.polygons) == 2
print("[PASS] JSON and .blend roundtrip with links, locks and handlers")
