"""Reproduce four 2 m squares on the 4 m trim sheet, including legacy automatic cuts."""

import sys
from pathlib import Path
import bpy

if not bpy.app.background or bpy.data.filepath:
    raise RuntimeError("Run in a clean factory-startup background Blender")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import trim_sheet_studio as tss

tss.register()
from trim_sheet_studio.ai_bridge import api
from trim_sheet_studio.core import layout_service as service
from trim_sheet_studio.schema.presets import get_preset_layout
from trim_sheet_studio.core.transaction import draft, commit_group
from trim_sheet_studio.schema.mesh_attrs import ensure_bmesh_layers

template = get_preset_layout("ULTIMATE_TRIM")
# Reconstruct the 0.6.0 mixed template, even if the new template has changed.
legacy = get_preset_layout("ULTIMATE_TRIM")
legacy["schema_version"] = "1.1"
legacy["regions"][8].update(name="局部砖块 (1.0m)", tile_mode="TILE_UV", rules={})
img = service.generate_blockout_image(legacy, image_name="OriginalTemplate")["image"]


def square(name, rid=8, width=2, old_grid=False):
    mesh = bpy.data.meshes.new(name)
    if old_grid:
        coords = [
            (-1, -1, 0),
            (1, -1, 0),
            (-1, 1, 0),
            (1, 1, 0),
            (0, -1, 0),
            (0, 1, 0),
            (-1, 0, 0),
            (0, 0, 0),
            (1, 0, 0),
        ]
        faces = [(4, 1, 8, 7), (0, 4, 7, 6), (6, 7, 5, 2), (7, 8, 3, 5)]
    else:
        coords = [(0, 0, 0), (width, 0, 0), (width, 2, 0), (0, 2, 0)]
        faces = [(0, 1, 2, 3)]
    mesh.from_pydata(coords, [], faces)
    mesh.uv_layers.new(name="UV贴图")
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.collection.objects.link(obj)
    bpy.context.view_layer.objects.active = obj
    assert api.assign_faces_region(obj.name, list(range(len(faces))), rid, image_name=img.name)["ok"]
    if old_grid:
        with draft(obj) as bm:
            layers = ensure_bmesh_layers(bm)
            for edge in bm.edges:
                edge[layers["tss_autocut"]] = int(len(edge.link_faces) == 2)
            # Recreate a saved grid whose old subfaces carry individual design IDs.
            for i, f in enumerate(bm.faces):
                f[layers["tss_zone"]] = i + 1
            commit_group([(obj, bm, ())])
    return obj


# 0.6.5: Default auto_resize_single/continuous=False preserves 2x2m geometry while still reporting target density errors.
assert bpy.context.scene.tss_settings.auto_resize_single is False
assert bpy.context.scene.tss_settings.auto_resize_continuous is False
preserved = square("PreservedOff")
assert preserved.data.polygons[0].area == 4
h_off = api.check_trim_health(preserved.name)
assert (not h_off["healthy"]) and h_off["density_errors"] == [0] and h_off["density_px_per_m"][0] == (254.0, 254.0), h_off
assert api.preview_trim_cuts(preserved.name)["resized"] == []
bpy.context.view_layer.objects.active = preserved
assert bpy.ops.tss.fix_issues() == {"FINISHED"}
assert preserved.data.polygons[0].area == 4
bpy.data.objects.remove(preserved, do_unlink=True)

# Enable 适配单块尺寸 (auto_resize_single=True): assign preserves geometry (A2); sync resizes to 1x1m!
bpy.context.scene.tss_settings.auto_resize_single = True
green = square("Green")
assert green.data.polygons[0].area == 4, "Assign must NOT resize before apply_trim_sync!"
assert api.apply_trim_sync(green.name)["ok"]
blue = square("Blue", 9, old_grid=True)
h = api.check_trim_health(green.name)
print("GREEN", h, flush=True)
assert h["density_px_per_m"][0] == (508.0, 508.0) and h["healthy"], h
assert tuple(green.data.polygons[0].center) == (0.5, 0.5, 0)
assert min(v.co.x for v in green.data.vertices) == 0 and min(v.co.y for v in green.data.vertices) == 0
assert green.data.polygons[0].area == 1
assert len(blue.data.polygons) == 4 and api.check_trim_health(blue.name)["healthy"]
print("[PASS] default geometry preservation + physical sizing on sync when enabled")

# Reproduce an old 2 m single panel whose synced length also says 2 m.
for v in green.data.vertices:
    v.co.xy = (2 * v.co.x - 1, 2 * v.co.y - 1)
for axis in "uv":
    green.data.attributes["tss_synced_len_" + axis].data[0].value = 2
green.data.update()
h = api.check_trim_health(green.name)
assert (
    h["density_errors"] == [0] and h["density_px_per_m"][0] == (254.0, 254.0) and not h["stretch_drift"]
), h
p = api.preview_trim_cuts(green.name)
assert p["ok"] and len(p["resized"]) == 1 and green.data.polygons[0].area == 4, p
bpy.context.view_layer.objects.active = green
assert bpy.ops.tss.fix_issues() == {"FINISHED"}
assert api.check_trim_health(green.name)["healthy"] and green.data.polygons[0].area == 1
print("[PASS] preview is read-only and repair resizes legacy geometry")
assert [reg["tile_mode"] for reg in template["regions"][6:10]] == [
    "FIT_LOCKED",
    "FIT_LOCKED",
    "TILE_UV",
    "FIT_LOCKED",
]
assert api.get_region_rules(8, img.name)["rules"]["role"] == "FIT_LOCKED"
assert api.get_region_rules(9, img.name)["rules"]["role"] == "TILE_UV"
assert service.get_layout(img)["regions"][8]["rules"] == {}
# Equally shrinking UVs inside the block must still warn, even if they stay square.
for p in green.data.uv_layers.active.data:
    p.uv.x = (p.uv.x - 0.375) * 0.5 + 0.375
    p.uv.y = (p.uv.y - 0.875) * 0.5 + 0.875
bad = api.check_trim_health(green.name)
assert not bad["healthy"] and bad["incomplete_fit"] == [0], bad
assert api.apply_trim_sync(green.name)["ok"] and api.check_trim_health(green.name)["healthy"]
stretched = square("Stretched", 8, 1)
assert api.apply_trim_sync(stretched.name)["ok"] and api.check_trim_health(stretched.name)["healthy"]
print("[PASS] real distortion, incomplete images and effective legacy mapping")
preview = api.set_region_rules(9, {"role": "FIT_LOCKED"}, img.name, preview=True)
assert preview["ok"] and len(blue.data.polygons) == 4
assert api.get_region_rules(9, img.name)["rules"]["role"] == "TILE_UV"
update = api.set_region_rules(9, {"role": "FIT_LOCKED"}, img.name)
assert update["ok"] and not update["skipped"], update
assert len(blue.data.polygons) == 1, (len(blue.data.polygons), update)
assert api.check_trim_health(blue.name)["healthy"]
print("[PASS] restore the old four-zone grid on explicit single-image mapping")

# Same artwork can be used once or tiled, without encoding a component identity.
from trim_sheet_studio.schema.rules import normalize_rules, ROLES

assert set(ROLES) == {"TILE_U", "TILE_V", "TILE_UV", "FIT_LOCKED"}
for old, new in [
    ("SKIRT", "TILE_U"),
    ("FIXED_U", "TILE_U"),
    ("PANEL", "TILE_U"),
    ("LOCKED", "FIT_LOCKED"),
    ("WALL", "TILE_UV"),
    ("JAMB", "TILE_V"),
]:
    r = normalize_rules({"role": old})
    assert r["fixed_height"] == (old in ("SKIRT", "PANEL", "FIXED_U"))
    assert r["role"] == new and r["stretch"] == (old == "WALL")
assert not normalize_rules({"role": "TILE_UV"})["stretch"]
assert blue.data.polygons[0].area == 1
for v in blue.data.vertices:
    v.co *= 2
blue.data.update()
assert api.set_region_rules(9, {"role": "TILE_UV"}, img.name, resize_mode="NONE")["ok"]
assert len(blue.data.polygons) == 4 and api.check_trim_health(blue.name)["healthy"]
assert bpy.ops.tss.region_rules(rid=9, image_name=img.name, role="FIT_LOCKED") == {"FINISHED"}
assert len(blue.data.polygons) == 1 and api.get_region_rules(9, img.name)["locks"] == ["role"]
r = api.set_region_rules(9, {"role": "TILE_UV"}, img.name)
assert r["blocked"] == ["role"] and len(blue.data.polygons) == 1
assert api.get_region_rules(9, img.name)["rules"]["role"] == "FIT_LOCKED"
assert bpy.ops.tss.region_rules(rid=9, image_name=img.name, role="FIT_LOCKED", unlock_role=True) == {
    "FINISHED"
}
assert not api.get_region_rules(9, img.name)["locks"]
print("[PASS] generic behaviour names, legacy defaults, manual lock and release")

assert api.set_region_rules(9, {"role": "TILE_UV"}, img.name, resize_mode="NONE")["ok"]
protected = square("Protected", 9, old_grid=True)
with draft(protected) as bm:
    layers = ensure_bmesh_layers(bm)
    next(e for e in bm.edges if e[layers["tss_autocut"]])[layers["tss_lock"]] = 1
    commit_group([(protected, bm, ())])
duplicate = square("SecondaryUV", 9, old_grid=True)
duplicate.data.uv_layers.new(name="Lightmap")
r = api.set_region_rules(9, {"role": "FIT_LOCKED"}, img.name)
assert sorted(o for row in r["skipped"] for o in row["objects"]) == ["Protected", "SecondaryUV"], r
assert all(len(o.data.polygons) == 4 for o in [protected, duplicate])
assert len(blue.data.polygons) == 1
print("[PASS] ambiguous legacy grid protected, independent group still updates")

# A manually authored 2x2 grid must not be merged simply because it is flat.
manual = square("Manual", 8, old_grid=True)
for d in manual.data.attributes["tss_autocut"].data:
    d.value = 0
assert api.apply_trim_sync(manual.name)["ok"]
assert len(manual.data.polygons) == 4
assert api.check_trim_health(manual.name)["healthy"]
print("[PASS] user grid preserved")

# Non-uniform scale, rotation and translation must remain object properties.
panel = square("Transformed")
assert api.apply_trim_sync(panel.name)["ok"]
panel.scale = (2.5, 0.5, 1)
panel.rotation_euler.z = 0.33
panel.location = (10, -20, 0)
bpy.context.view_layer.update()
mw = panel.matrix_world.copy()
origin_corner = mw @ panel.data.vertices[0].co
assert api.apply_trim_sync(panel.name)["ok"]
assert panel.matrix_world == mw and (mw @ panel.data.vertices[0].co - origin_corner).length < 1e-5
for edge in panel.data.edges:
    a, b = (mw @ panel.data.vertices[i].co for i in edge.vertices)
    assert abs((a - b).length - 1) < 1e-5
assert api.check_trim_health(panel.name)["healthy"]
# Locked edge: 0.6.5 safely skips resizing (preserving vertices) and warns instead of aborting UV update.
for v in panel.data.vertices:
    v.co *= 2
panel.data.attributes["tss_lock"].data[0].value = 1
before = [tuple(v.co) for v in panel.data.vertices]
r_locked = api.apply_trim_sync(panel.name)
assert r_locked["ok"] and len(r_locked["resize_skipped"]) == 1 and r_locked["warnings"], r_locked
assert before == [tuple(v.co) for v in panel.data.vertices]
print("[PASS] pivot origin and object transform preserved, locked panel safely skipped resize")

from trim_sheet_studio.schema.layout_schema import normalize_layout

older = get_preset_layout("ULTIMATE_TRIM")
older["schema_version"] = "1.2"
older["regions"][5].update(rules={"role": "FIXED_U", "height_m": 0.1}, locks=["role"])
migrated = normalize_layout(older)["regions"][5]
assert migrated["rules"]["role"] == "TILE_U" and migrated["rules"]["fixed_height"]
assert set(migrated["locks"]) == {"role", "fixed_height"}
for fixed in [True, False]:
    assert bpy.ops.tss.region_rules(rid=6, image_name=img.name, role="TILE_U", fixed_height=fixed) == {
        "FINISHED"
    }
    r = api.get_region_rules(6, img.name)
    assert r["rules"]["fixed_height"] == fixed and r["locks"] == ["fixed_height"], r
assert api.set_region_rules(6, {"fixed_height": True}, img.name)["blocked"] == ["fixed_height"]
print("[PASS] old fixed strips and locks migrated, height toggled independently")

# Full-width artwork must actually alternate, including when texture wrap is allowed.
band = square("Band", 1, 8)
for v in band.data.vertices:
    v.co.y *= 0.5
band.data.update()
for direction in ("MIRROR", "REPEAT"):
    assert api.set_region_rules(
        1, {"role": "TILE_U", "repeat": direction, "crop": "STRICT_CROP"}, img.name, resize_mode="NONE"
    )["ok"]
    for keep in (True, False):
        r = api.apply_trim_sync(band.name, image_name=img.name, keep_uv_in_01=keep, resize_mode="NONE")
        assert r["ok"], r
        mesh = band.data
        slopes = []
        for face in sorted(mesh.polygons, key=lambda f: f.center.x):
            coords = sorted(
                (mesh.vertices[mesh.loops[i].vertex_index].co.x, mesh.uv_layers.active.data[i].uv.x)
                for i in face.loop_indices
            )
            slopes.append(coords[-1][1] > coords[0][1])
        assert slopes == (
            [True, False] if direction == "MIRROR" else ([True, True] if keep else [True])
        ), slopes
print("[PASS] alternating mirror and normal repeat with wrap on and off")

# A thin rectangular motif can lose a large percentage of texels to padding.
assert api.set_region_rules(5, {"role": "FIT_LOCKED"}, img.name)["ok"]
thin = square("Thin", 5)
assert api.assign_faces_region(thin.name, [0], 5, orient=1, image_name=img.name)["ok"]
assert api.apply_trim_sync(thin.name, image_name=img.name)["ok"]
bpy.context.view_layer.update()
assert abs(thin.dimensions.x - 0.25) < 1e-5 and abs(thin.dimensions.y - 4) < 1e-5, thin.dimensions
h = api.check_trim_health(thin.name)
assert h["healthy"] and h["density_px_per_m"][0] == (511.0, 496.0), h
print("[PASS] rotated rectangular single motif, axis-specific padding")
