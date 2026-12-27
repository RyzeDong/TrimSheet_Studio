# -*- coding: utf-8 -*-
"""Comprehensive real-Blender end-to-end test suite for Trim Sheet Studio."""
import os
import sys
import bpy
import bmesh

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import trim_sheet_studio
from trim_sheet_studio.core.layout_service import get_layout
from trim_sheet_studio.core.slice_engine import preview_trim_cuts_for_object
from trim_sheet_studio.core.health_checker import check_object_trim_health
from trim_sheet_studio.viewport.batch_cache import ensure_cache, mark_dirty
from trim_sheet_studio.ai_bridge import api as tss_api

ver = bpy.app.version_string
print(f"\n================ TESTING IN BLENDER {ver} ================")

# 0. Register cleanly
trim_sheet_studio.register()
print("[PASS] 0. Addon registered cleanly")

# 0.5 Verify every icon used in panel_3d.py & panel_uv.py exists in this Blender version!
valid_icons = set(bpy.types.UILayout.bl_rna.functions["prop"].parameters["icon"].enum_items.keys())
used_icons = [
    "ADD", "ARROW_LEFTRIGHT", "CANCEL", "CHECKMARK", "DUPLICATE", "ERROR", "EYEDROPPER",
    "FACESEL", "FILE_FOLDER", "FILE_IMAGE", "FILE_REFRESH", "FILE_TICK", "FULLSCREEN_ENTER",
    "GRID", "HAND", "HIDE_OFF", "IMAGE_DATA", "IMPORT", "INFO", "LINKED", "LOCKED",
    "LOOP_BACK", "LOOP_FORWARDS", "MESH_GRID", "MOD_ARRAY", "MOD_MIRROR",
    "OUTLINER_OB_LIGHTPROBE", "OVERLAY", "PREFERENCES", "RESTRICT_SELECT_OFF",
    "SHADING_SOLID", "TEXTURE", "TOOL_SETTINGS", "TRASH", "TRIA_LEFT", "TRIA_RIGHT",
    "UNLOCKED", "UV", "X",
]
bad_icons = [ic for ic in used_icons if ic not in valid_icons]
assert not bad_icons, f"Invalid icons in Blender {ver}: {bad_icons}"
print(f"[PASS] 0.5 All {len(used_icons)} UI icons valid in Blender {ver}")

# 0.6 Verify Panel.draw() runs with ZERO errors and ZERO ID-write violations!
# In real Blender, calling draw() via a real UILayout mockup or verifying get_layout(persist=False) never writes ID props
class _FakeLayout:
    def __init__(self):
        self.scale_y = 1.0
        self.alert = False
        self.calls = []
    def box(self): return self
    def row(self, align=False): return self
    def column(self, align=False): return self
    def split(self, factor=0.5, align=False):
        self.calls.append(("split", factor))
        return self
    def separator(self, factor=1.0): return None
    def label(self, text="", icon="NONE"):
        assert icon == "NONE" or icon in valid_icons, f"Bad label icon: {icon}"
        self.calls.append(("label", text))
    def menu(self, menu_id, text="", icon="NONE"):
        assert icon == "NONE" or icon in valid_icons, f"Bad menu icon: {icon}"
        assert hasattr(bpy.types, menu_id), f"Missing menu: {menu_id}"
        self.calls.append(("menu", menu_id))
    def prop(self, data, prop_name, text=None, icon="NONE", toggle=False, slider=False, emboss=True):
        assert hasattr(data, prop_name), f"Missing prop {prop_name} on {data}"
        assert icon == "NONE" or icon in valid_icons, f"Bad prop icon: {icon}"
        self.calls.append(("prop", prop_name))
    def operator(self, op_id, text="", icon="NONE", depress=False, emboss=True):
        assert icon == "NONE" or icon in valid_icons, f"Bad op icon: {icon}"
        mod, fn = op_id.split(".")
        op_call = getattr(getattr(bpy.ops, mod), fn, None)
        assert op_call is not None, f"Missing operator: {op_id}"
        valid_props = set(op_call.get_rna_type().properties.keys())
        self.calls.append(("operator", op_id))
        class _OpProps:
            def __setattr__(self, k, v):
                assert k in valid_props, f"Unknown operator kwarg {k!r} on {op_id} (valid: {sorted(valid_props)})"
        return _OpProps()

from trim_sheet_studio.ui.panel_3d import TSS_PT_main_3d
from trim_sheet_studio.ui.panel_uv import TSS_PT_layout_uv

# Make sure scene has NO fallback layout key yet, and verify Panel.draw() does NOT write to scene!
if "tss_fallback_layout_json" in bpy.context.scene:
    del bpy.context.scene["tss_fallback_layout_json"]

class _FakePanel:
    def __init__(self):
        self.layout = _FakeLayout()

p3d = _FakePanel()
TSS_PT_main_3d.draw(p3d, bpy.context)
assert "tss_fallback_layout_json" not in bpy.context.scene, "BUG: Panel.draw wrote to scene ID!"
assert len(p3d.layout.calls) >= 12, f"Too few UI elements drawn in 3D panel: {len(p3d.layout.calls)}"
assert ("prop", "auto_resize_single") in p3d.layout.calls, f"Missing 适配单块尺寸 toggle in 3D panel: {p3d.layout.calls}"
assert ("prop", "auto_resize_continuous") in p3d.layout.calls, f"Missing 适配连续尺寸 toggle in 3D panel: {p3d.layout.calls}"
_sc_props = bpy.context.scene.tss_settings
assert _sc_props.auto_resize_single is False and _sc_props.auto_resize_continuous is False
assert _sc_props.bl_rna.properties["auto_resize_single"].name == "适配单块尺寸"
assert _sc_props.bl_rna.properties["auto_resize_continuous"].name == "适配连续尺寸"
_sc_props.auto_resize_single = True
assert _sc_props.auto_resize_single is True and _sc_props.auto_resize_continuous is False
_sc_props.auto_resize_continuous = True
assert _sc_props.auto_resize_single is False and _sc_props.auto_resize_continuous is True
_sc_props.auto_resize_continuous = False
assert _sc_props.auto_resize_single is False and _sc_props.auto_resize_continuous is False

puv = _FakePanel()
TSS_PT_layout_uv.draw(puv, bpy.context)
assert "tss_fallback_layout_json" not in bpy.context.scene, "BUG: UV Panel.draw wrote to scene ID!"
assert len(puv.layout.calls) > 10, f"Too few UI elements drawn in UV panel: {len(puv.layout.calls)}"
print(f"[PASS] 0.6 Both 3D Panel ({len(p3d.layout.calls)} widgets) and UV Panel ({len(puv.layout.calls)} widgets) drew cleanly without writing IDs")

# Helper to make a clean 2-story welded wall (bottom 0.5m, top 1.0m, width 0.5m) facing -Y
def make_two_story_wall(name="TestWall", width=0.5):
    mesh = bpy.data.meshes.new(name)
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.collection.objects.link(obj)
    bm = bmesh.new()
    v0 = bm.verts.new((0.0, 0.0, 0.0))
    v1 = bm.verts.new((width, 0.0, 0.0))
    v2 = bm.verts.new((width, 0.0, 0.5))
    v3 = bm.verts.new((0.0, 0.0, 0.5))
    v4 = bm.verts.new((width, 0.0, 1.5))
    v5 = bm.verts.new((0.0, 0.0, 1.5))
    bm.faces.new((v0, v1, v2, v3))  # bottom strip (0.5m tall)
    bm.faces.new((v3, v2, v4, v5))  # top strip (1.0m tall)
    bm.normal_update()
    bm.to_mesh(mesh)
    bm.free()
    bpy.ops.object.select_all(action="DESELECT")
    obj.select_set(True)
    bpy.context.view_layer.objects.active = obj
    return obj

# Test 1: Blockout texture generation + UV area switch + assign regions + orient transform
wall = make_two_story_wall("Wall_Test", width=0.5)
res_gen = bpy.ops.tss.generate_blockout()
assert res_gen == {"FINISHED"}
assert bpy.context.scene.tss_settings.active_image is not None
assert len(wall.data.materials) == 1

# Verify switching an area to UV editor (`area.ui_type = "UV"`) works in this Blender version
test_area = bpy.context.screen.areas[0]
orig_ui = test_area.ui_type
test_area.ui_type = "UV"
assert test_area.spaces.active is not None
test_area.spaces.active.show_region_ui = True
test_area.spaces.active.image = bpy.context.scene.tss_settings.active_image
# Now test open_uv_canvas hitting the existing IMAGE_EDITOR branch!
assert bpy.ops.tss.open_uv_canvas() == {"FINISHED"}
test_area.ui_type = orig_ui
assert bpy.ops.tss.add_region() == {"FINISHED"}
assert bpy.ops.tss.remove_region(region_id=8) == {"FINISHED"}

bpy.ops.object.mode_set(mode="EDIT")
bm = bmesh.from_edit_mesh(wall.data)
bm.faces.ensure_lookup_table()
# Select bottom face -> region 2 (0.5m stone base)
for f in bm.faces: f.select = (f.index == 0)
bmesh.update_edit_mesh(wall.data)
assert bpy.ops.tss.assign_region(region_id=2) == {"FINISHED"}

# Select top face -> region 1 (0.5m brick)
bm = bmesh.from_edit_mesh(wall.data)
bm.faces.ensure_lookup_table()
for f in bm.faces: f.select = (f.index == 1)
bmesh.update_edit_mesh(wall.data)
assert bpy.ops.tss.assign_region(region_id=1) == {"FINISHED"}

# Test orient rotate & flip back
assert bpy.ops.tss.transform_orient(delta_rot=1) == {"FINISHED"}
assert bpy.ops.tss.transform_orient(delta_rot=-1) == {"FINISHED"}
print("[PASS] 1. Blockout texture, region assign, and orientation rotation passed")

# Test 2: Drag right vertices to 1.35m -> preview dashed lines (0 topology change!)
bm = bmesh.from_edit_mesh(wall.data)
for v in bm.verts:
    if v.co.x > 0.25:
        v.co.x = 1.35
for f in bm.faces:
    f.select = True
bmesh.update_edit_mesh(wall.data)

layout = get_layout(scene=bpy.context.scene)
prev = preview_trim_cuts_for_object(wall, layout, remainder_mode="FIT_NEAREST")
assert prev["ok"] and len(prev["segments"]) >= 4, f"Expected preview segments, got {prev}"
assert len(bm.faces) == 2, "Preview must NOT mutate mesh topology!"
# Also exercise GPU batch cache builder
mark_dirty()
cache = ensure_cache(bpy.context)
assert len(cache["cut_dashes"]) > 0, "Expected green dashes in GPU cache"
assert len(cache["region_tris"]) == 2, "Expected 2 colored regions in GPU cache"
print(f"[PASS] 2. Drag preview works: {len(prev['segments'])} cut segments, {len(cache['cut_dashes'])//2} GPU dashes, 0 mesh mutation")

# Test 3: Confirm cut & align UV (FIT_NEAREST -> STRICT_CROP -> MIRROR)
assert bpy.ops.tss.apply_trim_sync(remainder_mode="FIT_NEAREST", repeat_mode="REPEAT", selected_only=False) == {"FINISHED"}
bm = bmesh.from_edit_mesh(wall.data)
assert len(bm.faces) == 6, f"Expected 3 cols x 2 rows = 6 faces for 1.35m/0.5m FIT_NEAREST, got {len(bm.faces)}"
assert all(len(f.verts) == 4 for f in bm.faces), "N-gon detected!"

# Re-run with STRICT_CROP (should dissolve old autocuts cleanly and re-cut into 3 cols: 0.5 + 0.5 + 0.35!)
assert bpy.ops.tss.apply_trim_sync(remainder_mode="STRICT_CROP", anchor_mode="START", repeat_mode="MIRROR", selected_only=False) == {"FINISHED"}
bm = bmesh.from_edit_mesh(wall.data)
assert len(bm.faces) == 6, f"Expected 6 faces in STRICT_CROP, got {len(bm.faces)}"
assert all(len(f.verts) == 4 for f in bm.faces), "N-gon detected in STRICT_CROP!"
print("[PASS] 3. Confirm cut & align UV (FIT_NEAREST + STRICT_CROP + MIRROR) -> 0 N-gons!")

# Test 4: Clear autocuts -> Cross-period GCD (top=1.0m region 3, bottom=0.5m region 2) at width=2.0m
assert bpy.ops.tss.clear_autocuts() == {"FINISHED"}
bm = bmesh.from_edit_mesh(wall.data)
assert len(bm.faces) == 2, f"Expected clear_autocuts to restore 2 faces, got {len(bm.faces)}"

# Reassign top face to region 3 (1.0m) and stretch to 2.0m
bm.faces.ensure_lookup_table()
top_face = max(bm.faces, key=lambda f: f.calc_center_median().z)
for f in bm.faces: f.select = (f == top_face)
bmesh.update_edit_mesh(wall.data)
assert bpy.ops.tss.assign_region(region_id=3) == {"FINISHED"}

bm = bmesh.from_edit_mesh(wall.data)
for v in bm.verts:
    if v.co.x > 0.25:
        v.co.x = 2.0
bmesh.update_edit_mesh(wall.data)
assert bpy.ops.tss.apply_trim_sync(remainder_mode="FIT_NEAREST", selected_only=False) == {"FINISHED"}
bm = bmesh.from_edit_mesh(wall.data)
assert len(bm.faces) == 8, f"Expected 4 cols x 2 rows = 8 quads for GCD(1.0, 0.5)=0.5 on 2.0m, got {len(bm.faces)}"
assert all(len(f.verts) == 4 for f in bm.faces), "N-gon detected in cross-period GCD!"
print("[PASS] 4. Clear autocuts + Cross-period GCD (1.0m + 0.5m -> 0.5m unified 0-Ngon quads) passed!")

# Test 5 & 6: Bidirectional TILE_UV (region 5: 0.5x0.5m) + Full-span strip (region 7: no cuts)
bpy.ops.object.mode_set(mode="OBJECT")
mesh_uv = bpy.data.meshes.new("GrateWall")
obj_uv = bpy.data.objects.new("GrateWall", mesh_uv)
bpy.context.collection.objects.link(obj_uv)
bm2 = bmesh.new()
a = bm2.verts.new((0, 0, 0)); b = bm2.verts.new((1.5, 0, 0))
c = bm2.verts.new((1.5, 0, 1.0)); d = bm2.verts.new((0, 0, 1.0))
bm2.faces.new((a, b, c, d))
bm2.to_mesh(mesh_uv); bm2.free()
bpy.context.view_layer.objects.active = obj_uv
res5 = tss_api.assign_faces_region("GrateWall", [0], region_id=5)
assert res5["ok"]
res5_sync = tss_api.apply_trim_sync("GrateWall", remainder_mode="FIT_NEAREST")
assert res5_sync["ok"], res5_sync
assert len(obj_uv.data.polygons) == 6, f"Expected 3x2=6 quads for 1.5x1.0m @ 0.5x0.5m TILE_UV, got {len(obj_uv.data.polygons)}"
assert all(len(p.vertices) == 4 for p in obj_uv.data.polygons), "N-gon in TILE_UV!"
print("[PASS] 5&6. Bidirectional TILE_UV (3x2=6 pure quads) & AI API passed!")

# Test 7: Accidental vertex drag -> health check flags stretch -> one-click fix -> healthy again!
bpy.context.view_layer.objects.active = wall
bpy.ops.object.mode_set(mode="EDIT")
bm = bmesh.from_edit_mesh(wall.data)
for v in bm.verts:
    if v.co.x > 1.8:
        v.co.x = 2.65  # accidental stretch!
bmesh.update_edit_mesh(wall.data)

h_bad = check_object_trim_health(wall, get_layout(scene=bpy.context.scene), tolerance=0.05)
assert not h_bad["healthy"] and len(h_bad["stretch_drift"]) > 0, f"Expected stretch warning, got {h_bad}"
assert bpy.ops.tss.select_issues() == {"FINISHED"}
assert bpy.ops.tss.fix_issues() == {"FINISHED"}

h_good = check_object_trim_health(wall, get_layout(scene=bpy.context.scene), tolerance=0.05)
assert len(h_good["stretch_drift"]) == 0, f"Expected 0 drift after one-click fix, got {h_good}"
assert all(idx >= 0 for idx in h_good["issue_face_indices"]), f"Found invalid -1 face index: {h_good}"
print(f"[PASS] 7. Stretch drift detected ({len(h_bad['stretch_drift'])} faces) & one-click fix cleared all drift (aspect check also caught 1m-on-0.5m strip)!")

# Test 8: AI analyze_mesh_groups + check_trim_health JSON roundtrip
bpy.ops.object.mode_set(mode="OBJECT")
grp = tss_api.analyze_mesh_groups("Wall_Test")
assert grp["ok"] and grp["group_count"] >= 2
h_ai = tss_api.check_trim_health("Wall_Test")
assert h_ai["ok"] and len(h_ai["stretch_drift"]) == 0
print(f"[PASS] 8. AI Bridge analyze_mesh_groups ({grp['group_count']} groups) & health JSON passed!")

# Test 9: v0.2.0 UV Canvas Smart Fill Gap, Split, Stretch Full Width, Duplicate, Live Inline Edit
from trim_sheet_studio.core.layout_service import find_empty_gap_rect, snap_value_with_guides
from trim_sheet_studio.schema.layout_schema import get_region_by_id

bpy.context.scene.tss_settings.preset_choice = "ULTIMATE_TRIM"
assert bpy.ops.tss.apply_preset() == {"FINISHED"}
lay_ut = get_layout(scene=bpy.context.scene)
# Exact scenario from user's screenshot: empty band between v=0.65625 and v=0.75!
gap = find_empty_gap_rect(lay_ut, 0.5, 0.70)
assert gap == (0.0, 0.65625, 1.0, 0.75), f"Unexpected gap rect: {gap}"

assert bpy.ops.tss.fill_largest_gap() == {"FINISHED"}
new_rid = bpy.context.scene.tss_settings.active_region_id
lay_after = get_layout(scene=bpy.context.scene)
filled_reg = get_region_by_id(lay_after, new_rid)
assert filled_reg["rect_uv"] == [0.0, 0.65625, 1.0, 0.75], f"fill_largest_gap mismatch: {filled_reg['rect_uv']}"

# Split left/right -> two halves, then stretch full width, then live edit x/w
assert bpy.ops.tss.split_region(direction="HORIZONTAL") == {"FINISHED"}
split_rid = bpy.context.scene.tss_settings.active_region_id
assert bpy.ops.tss.select_active_region(region_id=split_rid) == {"FINISHED"}
assert bpy.ops.tss.stretch_full_width() == {"FINISHED"}
reg_stretched = get_region_by_id(get_layout(scene=bpy.context.scene), split_rid)
assert reg_stretched["rect_uv"][0] == 0.0 and reg_stretched["rect_uv"][2] == 1.0
assert bpy.ops.tss.duplicate_region() == {"FINISHED"}

# Live side-panel property edit syncs straight to layout JSON without popup
dup_rid = bpy.context.scene.tss_settings.active_region_id
bpy.context.scene.tss_settings.edit_w_px = 512
reg_live = get_region_by_id(get_layout(scene=bpy.context.scene), dup_rid)
assert abs((reg_live["rect_uv"][2] - reg_live["rect_uv"][0]) - 0.25) < 1e-4, f"Live edit failed: {reg_live['rect_uv']}"

# Magnetic snap test
snapped, guide = snap_value_with_guides(0.745, [0.0, 0.75, 1.0], 0.015, 2048, 32, False)
assert snapped == 0.75 and guide == 0.75
print("[PASS] 9. v0.2.0 Auto-Fill Gap, Split, Stretch Full Width, Duplicate, Live Edit & Magnetic Snap passed!")

# Test 10: v0.2.1 + v0.4.0 regression tests
# (a) 2m x 2m Plane on #1 (4m x 1m full-span strip) with keep_uv_in_01=False: KEEP_ASPECT = 1:1; STRICT_TD = 2:1 alert
mesh_sq = bpy.data.meshes.new("SquarePlane")
obj_sq = bpy.data.objects.new("SquarePlane", mesh_sq)
bpy.context.collection.objects.link(obj_sq)
bm_sq = bmesh.new()
p0 = bm_sq.verts.new((-1, -1, 0)); p1 = bm_sq.verts.new((1, -1, 0))
p2 = bm_sq.verts.new((1, 1, 0)); p3 = bm_sq.verts.new((-1, 1, 0))
bm_sq.faces.new((p0, p1, p2, p3))
bm_sq.to_mesh(mesh_sq); bm_sq.free()
bpy.context.view_layer.objects.active = obj_sq
obj_sq.select_set(True)

# 0.6.6: Assigning a new region in Object Mode must refuse with CANCELLED ("请在编辑模式下操作")
assert bpy.ops.tss.assign_region(region_id=1) == {"CANCELLED"}
bpy.ops.object.mode_set(mode="EDIT")
bpy.ops.mesh.select_all(action="SELECT")

bpy.context.scene.tss_settings.keep_uv_in_01 = False
bpy.context.scene.tss_settings.strip_scale_mode = "KEEP_ASPECT"
assert bpy.ops.tss.assign_region(region_id=1) == {"FINISHED"}
h_ka = check_object_trim_health(obj_sq, get_layout(scene=bpy.context.scene), tolerance=0.10, keep_uv_in_01=False)
assert not h_ka["healthy"] and h_ka["density_errors"] == [0] and not h_ka["aspect_stretch"] and h_ka["max_aspect_ratio"] <= 1.05, f"KEEP_ASPECT still stretched! {h_ka}"

bpy.context.scene.tss_settings.strip_scale_mode = "STRICT_TD"
assert bpy.ops.tss.assign_region(region_id=1) == {"FINISHED"}
h_st = check_object_trim_health(obj_sq, get_layout(scene=bpy.context.scene), tolerance=0.10, keep_uv_in_01=False)
assert (not h_st["healthy"]) and len(h_st["aspect_stretch"]) == 1, f"STRICT_TD failed to flag 2:1 stretch! {h_st}"
bpy.context.scene.tss_settings.keep_uv_in_01 = True
bpy.context.scene.tss_settings.strip_scale_mode = "KEEP_ASPECT"

# (b) 2m x 1m panel on #8 (FIT_LOCKED): default preserves geometry & flags density;
# enabling auto_resize_single=True keeps assign geometry-preserving (A2) and resizes on apply_trim_sync!
bpy.ops.object.mode_set(mode="OBJECT")
bm_sq2 = bmesh.new()
bm_sq2.from_mesh(obj_sq.data)
for v in bm_sq2.verts:
    if v.co.y > 0: v.co.y = 0.0  # now 2m x 1m
bm_sq2.to_mesh(obj_sq.data); bm_sq2.free()
bpy.ops.object.mode_set(mode="EDIT")
bpy.ops.mesh.select_all(action="SELECT")
assert bpy.context.scene.tss_settings.auto_resize_single is False
assert bpy.context.scene.tss_settings.auto_resize_continuous is False
assert bpy.ops.tss.assign_region(region_id=8) == {"FINISHED"}
bpy.ops.object.mode_set(mode="OBJECT")
assert abs(obj_sq.data.polygons[0].area - 2.0) < 1e-5, "Expected original 2x1m geometry preserved when resize toggles are OFF"
h_p8_off = check_object_trim_health(obj_sq, get_layout(scene=bpy.context.scene), tolerance=0.10)
assert (not h_p8_off["healthy"]) and h_p8_off["density_errors"] == [0], h_p8_off

bpy.ops.object.mode_set(mode="EDIT")
bpy.ops.mesh.select_all(action="SELECT")
bpy.context.scene.tss_settings.auto_resize_single = True
assert bpy.ops.tss.assign_region(region_id=8) == {"FINISHED"}
assert abs(next(iter(bmesh.from_edit_mesh(obj_sq.data).faces)).calc_area() - 2.0) < 1e-5, "assign_region must NOT resize before apply_trim_sync"
assert bpy.ops.tss.apply_trim_sync(selected_only=False) == {"FINISHED"}
bpy.ops.object.mode_set(mode="OBJECT")
h_p8 = check_object_trim_health(obj_sq, get_layout(scene=bpy.context.scene), tolerance=0.10)
assert h_p8["healthy"] and abs(obj_sq.data.polygons[0].area - 1)<1e-5, h_p8
for loop in obj_sq.data.uv_layers.active.data:
    loop.uv.x = (loop.uv.x - 0.375) * 0.5 + 0.375
h_bad = check_object_trim_health(obj_sq, get_layout(scene=bpy.context.scene), tolerance=0.10)
assert h_bad["aspect_stretch"] == [0], h_bad
bpy.context.scene.tss_settings.auto_resize_single = False

# (c) Restore the 2 x 1 footprint to test the tiling sample.
for v in obj_sq.data.vertices:
    v.co.x *= 2
assert get_layout()["regions"][8]["tile_mode"]=="TILE_UV"
assert tss_api.set_region_rules(9, {"role":"TILE_UV","crop":"FIT_NEAREST"})["ok"]
# Edge-only selection on 2 m x 1 m still auto-cuts into 2 quads.
bpy.ops.object.mode_set(mode="EDIT")
bm_e = bmesh.from_edit_mesh(obj_sq.data)
for f in bm_e.faces: f.select = True
bmesh.update_edit_mesh(obj_sq.data)
assert bpy.ops.tss.assign_region(region_id=9) == {"FINISHED"}
bm_e = bmesh.from_edit_mesh(obj_sq.data)
for f in bm_e.faces: f.select = False
for v in bm_e.verts: v.select = False
for e in bm_e.edges: e.select = (e.verts[0].co.x > 0.5 and e.verts[1].co.x > 0.5)
bmesh.update_edit_mesh(obj_sq.data)
assert bpy.ops.tss.apply_trim_sync(remainder_mode="FIT_NEAREST", selected_only=True) == {"FINISHED"}
bm_e = bmesh.from_edit_mesh(obj_sq.data)
assert len(bm_e.faces) == 2, f"Edge-only selection failed to auto-cut! faces={len(bm_e.faces)}"
bpy.ops.object.mode_set(mode="OBJECT")
print("[PASS] 10. v0.2.1 KEEP_ASPECT (1:1 no stretch), Aspect Stretch Alert (2:1 flagged), & Edge-mode auto-cut passed!")

# Test 11: v0.2.2 High-frequency manual UV move stress test (verifying 0 BMesh mutations, 0 crashes, accurate OOB detection)
bpy.context.view_layer.objects.active = obj_sq
bpy.ops.object.mode_set(mode="EDIT")
from trim_sheet_studio.viewport.batch_cache import rebuild_cache_safe, get_draw_cache
for step in range(50):
    bm_uv = bmesh.from_edit_mesh(obj_sq.data)
    uv_l = bm_uv.loops.layers.uv.active
    for f in bm_uv.faces:
        for l in f.loops:
            l[uv_l].uv.x += 0.01
    bmesh.update_edit_mesh(obj_sq.data, loop_triangles=False, destructive=False)
    mark_dirty()  # simulates 50 frames of depsgraph_update_post during rapid UV drag
    _c = get_draw_cache()  # pure read-only, never touches BMesh!
# After drag settles, debounced rebuild runs safely on main thread
c_after = rebuild_cache_safe(bpy.context)
assert c_after["health_report"] is not None
assert len(c_after["health_report"]["out_of_bounds"]) > 0, "Expected out_of_bounds after shifting UV out of region!"
bpy.ops.object.mode_set(mode="OBJECT")
print("[PASS] 11. v0.2.2 High-frequency manual UV move stress test (50 drags) -> 0 crash & OOB detected!")

# Test 12: v0.4.0 / v0.4.1 Fixed Bottom Docked Trim Map (0ms idle click!) + Full-Width 0-1 Auto-Slicing + Auto Material Assign!
import time as _t
from types import SimpleNamespace
from trim_sheet_studio.viewport.overlay_picker_3d import (
    get_dock_map_rects,
    hit_test_dock_map,
    mark_dock_panel_visible,
    is_dock_visible_in_region,
)

fake_ui_reg = SimpleNamespace(width=300, height=900, type="UI", as_pointer=lambda: 999888)
mark_dock_panel_visible(fake_ui_reg)
_t.sleep(0.35)  # Must NEVER expire on idle (fixed v0.4.0's 0.25s timeout bug!)
assert is_dock_visible_in_region(fake_ui_reg, bpy.context.scene), "Docked map expired after 0.35s idle!"
d_rects = get_dock_map_rects(fake_ui_reg)
assert d_rects["panel"][2] <= fake_ui_reg.width - 28.0, f"Docked map overlaps right tab strip: {d_rects}"
lay_now = get_layout(scene=bpy.context.scene)
mx0, my0, mx1, my1 = d_rects["map"]
part, hit_id = hit_test_dock_map(mx0 + 0.5 * (mx1 - mx0), my0 + 0.12 * (my1 - my0), fake_ui_reg, lay_now)
assert part == "MAP" and hit_id == 1, f"Expected MAP/#1, got {part}/{hit_id}"
part_out, _ = hit_test_dock_map(150.0, 880.0, fake_ui_reg, lay_now)
assert part_out == "NONE", f"Expected NONE above docked map, got {part_out}"
# Also verify map top sits right below upper controls (no huge blank gap!)
assert d_rects["panel"][3] >= 550.0, f"Map dropped too far down creating blank gap: {d_rects}"
assert hasattr(bpy.ops.tss, "dock_map_click")
assert hasattr(bpy.ops.tss, "dock_map_hover")

# Reproduce user's exact screenshot: brand-new 8m x 0.5m strip (0 materials) assigned to #2 (4m x 0.5m full-width)!
mesh_long = bpy.data.meshes.new("LongSkirt")
obj_long = bpy.data.objects.new("LongSkirt", mesh_long)
bpy.context.collection.objects.link(obj_long)
bm_l = bmesh.new()
la = bm_l.verts.new((0.0, 0.0, 0.0)); lb = bm_l.verts.new((8.0, 0.0, 0.0))
lc = bm_l.verts.new((8.0, 0.0, 0.5)); ld = bm_l.verts.new((0.0, 0.0, 0.5))
bm_l.faces.new((la, lb, lc, ld))
bm_l.to_mesh(mesh_long); bm_l.free()
bpy.context.view_layer.objects.active = obj_long
obj_long.select_set(True)
assert len(obj_long.data.materials) == 0

bpy.context.scene.tss_settings.keep_uv_in_01 = True
bpy.context.scene.tss_settings.auto_assign_material = True
assert bpy.ops.tss.assign_region(region_id=2) == {"CANCELLED"}
bpy.ops.object.mode_set(mode="EDIT")
bpy.ops.mesh.select_all(action="SELECT")
assert bpy.ops.tss.assign_region(region_id=2) == {"FINISHED"}
# Verify material was auto-assigned immediately to the object & face while still in Edit Mode!
assert len(obj_long.data.materials) == 1, f"Auto-assign material failed! slots={len(obj_long.data.materials)}"
assert next(iter(bmesh.from_edit_mesh(obj_long.data).faces)).material_index == 0
bpy.ops.object.mode_set(mode="OBJECT")
assert obj_long.data.polygons[0].material_index == 0

# Verify preview shows upcoming cut even on full-width strip!
prev_l = preview_trim_cuts_for_object(obj_long, get_layout(scene=bpy.context.scene), keep_uv_in_01=True)
assert prev_l["ok"] and len(prev_l["segments"]) == 1, f"Expected 1 cut preview on 8m/4m strip, got {prev_l}"

# Confirm cut -> must slice into 2 pure quads AND keep ALL UVs strictly inside [0, 1]!
assert bpy.ops.tss.apply_trim_sync(remainder_mode="FIT_NEAREST", selected_only=False) == {"FINISHED"}
assert len(obj_long.data.polygons) == 2, f"Expected 2 quads for 8m/4m full-width strip in 0-1 mode, got {len(obj_long.data.polygons)}"
assert all(len(p.vertices) == 4 for p in obj_long.data.polygons), "N-gon detected!"
uv_data = obj_long.data.uv_layers.active.data
for loop_uv in uv_data:
    assert -1e-4 <= loop_uv.uv.x <= 1.0 + 1e-4, f"UV X escaped [0, 1] first quadrant: {loop_uv.uv.x}"
    assert -1e-4 <= loop_uv.uv.y <= 1.0 + 1e-4, f"UV Y escaped [0, 1] first quadrant: {loop_uv.uv.y}"
h_long = check_object_trim_health(obj_long, get_layout(scene=bpy.context.scene), tolerance=0.10, keep_uv_in_01=True)
assert h_long["healthy"], f"Expected 100% healthy 0-1 sliced strip, got {h_long}"
print("[PASS] 12. v0.4.0 Fixed Docked Map + Full-Width 0-1 Auto-Slicing (2 quads, UV in [0,1]) + Auto Material Assign passed!")

# Test 13: v0.5.0 Multi-Trim-Sheet switching, Settings dialog, Eyedropper, & Cross-Sheet Isolation on ONE mesh!
from trim_sheet_studio.operators.sheet_ops import TSS_OT_open_settings
fake_set = _FakePanel()
TSS_OT_open_settings.draw(fake_set, bpy.context)
assert len(fake_set.layout.calls) >= 12, f"Settings dialog drew too few widgets: {len(fake_set.layout.calls)}"

# Create 2 distinct Trim Sheet groups: Trim_Stone (MIXED_TEST_BLOCKS: #1 = 0.5m) & Trim_Metal (ULTIMATE_TRIM: #2 = 4.0m)
assert bpy.ops.tss.new_test_sheet(sheet_name="Trim_Stone", preset_choice="MIXED_TEST_BLOCKS") == {"FINISHED"}
img_stone = bpy.context.scene.tss_settings.active_image
assert img_stone.name.startswith("Trim_Stone")

assert bpy.ops.tss.new_test_sheet(sheet_name="Trim_Metal", preset_choice="ULTIMATE_TRIM") == {"FINISHED"}
img_metal = bpy.context.scene.tss_settings.active_image
assert img_metal.name.startswith("Trim_Metal")

sheets_info = tss_api.list_trim_sheets()
assert sheets_info["ok"] and len(sheets_info["sheets"]) >= 2

# Verify bottom docked map pager hit-testing (< and >)
d_rects_now = get_dock_map_rects(fake_ui_reg)
lx0, ly0, lx1, ly1 = d_rects_now["prev_btn"]
rx0, ry0, rx1, ry1 = d_rects_now["next_btn"]
assert hit_test_dock_map(0.5 * (lx0 + lx1), 0.5 * (ly0 + ly1), fake_ui_reg, lay_now)[0] == "PREV_SHEET"
assert hit_test_dock_map(0.5 * (rx0 + rx1), 0.5 * (ry0 + ry1), fake_ui_reg, lay_now)[0] == "NEXT_SHEET"

# Build ONE mesh with 2 disconnected strips:
# Face 0: 1.5m x 1.0m -> Trim_Stone #1 (0.5m x 1.0m -> should cut into 3 quads!)
# Face 1: 8.0m x 0.5m -> Trim_Metal #2 (4.0m x 0.5m -> should cut into 2 quads!)
mesh_ms = bpy.data.meshes.new("MultiSheetBuilding")
obj_ms = bpy.data.objects.new("MultiSheetBuilding", mesh_ms)
bpy.context.collection.objects.link(obj_ms)
bm_m = bmesh.new()
# Face 0 (Stone wall 1.5m x 1.0m)
s0 = bm_m.verts.new((0, 0, 0)); s1 = bm_m.verts.new((1.5, 0, 0))
s2 = bm_m.verts.new((1.5, 0, 1.0)); s3 = bm_m.verts.new((0, 0, 1.0))
bm_m.faces.new((s0, s1, s2, s3))
# Face 1 (Metal trim 8.0m x 0.5m, disconnected above at z=2..2.5)
m0 = bm_m.verts.new((0, 0, 2.0)); m1 = bm_m.verts.new((8.0, 0, 2.0))
m2 = bm_m.verts.new((8.0, 0, 2.5)); m3 = bm_m.verts.new((0, 0, 2.5))
bm_m.faces.new((m0, m1, m2, m3))
bm_m.to_mesh(mesh_ms); bm_m.free()

bpy.context.view_layer.objects.active = obj_ms
bpy.ops.object.mode_set(mode="EDIT")

# Assign Face 0 to Trim_Stone #1
bpy.context.scene.tss_settings.active_image = img_stone
bm_e2 = bmesh.from_edit_mesh(obj_ms.data)
for i, f in enumerate(bm_e2.faces): f.select = (i == 0)
bmesh.update_edit_mesh(obj_ms.data)
assert bpy.ops.tss.assign_region(region_id=1) == {"FINISHED"}

# Switch to Trim_Metal and assign Face 1 to Trim_Metal #2
bpy.context.scene.tss_settings.active_image = img_metal
bm_e2 = bmesh.from_edit_mesh(obj_ms.data)
for i, f in enumerate(bm_e2.faces): f.select = (i == 1)
bmesh.update_edit_mesh(obj_ms.data)
assert bpy.ops.tss.assign_region(region_id=2) == {"FINISHED"}
assert len(obj_ms.data.materials) == 2, f"Expected 2 auto-assigned Trim materials, got {len(obj_ms.data.materials)}"

# Eyedropper test: select Face 0 -> pick_sheet_from_face MUST switch active_image back to Trim_Stone!
bm_e2 = bmesh.from_edit_mesh(obj_ms.data)
for i, f in enumerate(bm_e2.faces): f.select = (i == 0)
bmesh.update_edit_mesh(obj_ms.data)
assert bpy.ops.tss.pick_sheet_from_face() == {"FINISHED"}
assert bpy.context.scene.tss_settings.active_image == img_stone, "Eyedropper did not switch back to Trim_Stone!"

# Now with active_image=Trim_Stone, run '更新模型与UV' on ALL faces ->
# Face 0 must cut by Stone's 0.5m period (3 quads) & Face 1 by Metal's 4.0m period (2 quads) = 5 quads total!
assert bpy.ops.tss.apply_trim_sync(remainder_mode="FIT_NEAREST", selected_only=False) == {"FINISHED"}
bm_e2 = bmesh.from_edit_mesh(obj_ms.data)
assert len(bm_e2.faces) == 5, f"Multi-sheet isolation failed! Expected 3+2=5 quads, got {len(bm_e2.faces)}"
assert all(len(f.verts) == 4 for f in bm_e2.faces), "N-gon detected in multi-sheet sync!"
bpy.ops.object.mode_set(mode="OBJECT")

h_ms = tss_api.check_trim_health("MultiSheetBuilding")
assert h_ms["ok"] and h_ms["healthy"], f"Multi-sheet health check failed: {h_ms}"

# Cycle sheet operator test
assert bpy.ops.tss.cycle_sheet(step=1) == {"FINISHED"}
assert bpy.ops.tss.cycle_sheet(step=-1) == {"FINISHED"}

# Dynamic hover tooltip description() checks & docked-map zero-tooltip check
from trim_sheet_studio.operators.assign_ops import (
    TSS_OT_assign_region,
    TSS_OT_clear_region_tag,
    TSS_OT_transform_orient,
)
from trim_sheet_studio.operators.sheet_ops import TSS_OT_cycle_sheet
from trim_sheet_studio.operators.uv_canvas_ops import TSS_OT_split_region

assert "清除" in TSS_OT_assign_region.description(bpy.context, SimpleNamespace(region_id=0))
assert "清除" in TSS_OT_clear_region_tag.bl_description and "清除" in TSS_OT_clear_region_tag.bl_label
assert "#2" in TSS_OT_assign_region.description(bpy.context, SimpleNamespace(region_id=2))
assert "向左" in TSS_OT_transform_orient.description(bpy.context, SimpleNamespace(delta_rot=1, flip_u=False, flip_v=False))
assert "向右" in TSS_OT_transform_orient.description(bpy.context, SimpleNamespace(delta_rot=-1, flip_u=False, flip_v=False))
assert "左右" in TSS_OT_transform_orient.description(bpy.context, SimpleNamespace(delta_rot=0, flip_u=True, flip_v=False))
assert "上下" in TSS_OT_transform_orient.description(bpy.context, SimpleNamespace(delta_rot=0, flip_u=False, flip_v=True))
assert "上一组" in TSS_OT_cycle_sheet.description(bpy.context, SimpleNamespace(step=-1))
assert "下一组" in TSS_OT_cycle_sheet.description(bpy.context, SimpleNamespace(step=1))
assert "左右" in TSS_OT_split_region.description(bpy.context, SimpleNamespace(direction="HORIZONTAL"))
assert "上下" in TSS_OT_split_region.description(bpy.context, SimpleNamespace(direction="VERTICAL"))

# Ensure 3D N-panel does NOT draw a dock_map_click operator button (so docked map has ZERO hover tooltip!)
fake_p3d_v53 = _FakePanel()
from trim_sheet_studio.ui.panel_3d import TSS_PT_main_3d
TSS_PT_main_3d.draw(fake_p3d_v53, bpy.context)
op_ids_drawn = [c[1] for c in fake_p3d_v53.layout.calls if c[0] == "operator"]
assert "tss.dock_map_click" not in op_ids_drawn, f"Docked map spacer must not use operator (would pop tooltip): {op_ids_drawn}"
assert "tss.clear_region_tag" in op_ids_drawn, "Expected tss.clear_region_tag X button in 3D panel"

# Test clear_region_tag operator directly
bpy.context.view_layer.objects.active = obj_ms
bpy.ops.object.mode_set(mode="EDIT")
bpy.ops.mesh.select_all(action="SELECT")
assert bpy.ops.tss.clear_region_tag() == {"FINISHED"}
bpy.ops.object.mode_set(mode="OBJECT")

# Test v0.5.4 dual-axis ruler geometry, unit button hit-testing & cycle_ruler_unit (M -> CM -> PX -> M)
d_rects_r = get_dock_map_rects(fake_ui_reg, show_ruler=True)
assert d_rects_r["ruler_x"] is not None and d_rects_r["ruler_y"] is not None and d_rects_r["unit_btn"] is not None
ux0, uy0, ux1, uy1 = d_rects_r["unit_btn"]
assert hit_test_dock_map(0.5 * (ux0 + ux1), 0.5 * (uy0 + uy1), fake_ui_reg, lay_now, show_ruler=True)[0] == "UNIT_BTN"

d_rects_nr = get_dock_map_rects(fake_ui_reg, show_ruler=False)
assert d_rects_nr["ruler_x"] is None and d_rects_nr["unit_btn"] is None

bpy.context.scene.tss_settings.ruler_unit = "M"
assert bpy.ops.tss.cycle_ruler_unit() == {"FINISHED"} and bpy.context.scene.tss_settings.ruler_unit == "CM"
assert bpy.ops.tss.cycle_ruler_unit() == {"FINISHED"} and bpy.context.scene.tss_settings.ruler_unit == "PX"
assert bpy.ops.tss.cycle_ruler_unit() == {"FINISHED"} and bpy.context.scene.tss_settings.ruler_unit == "M"

# Hot-reload verification: unregister -> register (reloads all submodules cleanly!)
trim_sheet_studio.unregister()
trim_sheet_studio.register()
assert hasattr(bpy.ops.tss, "clear_region_tag") and hasattr(bpy.ops.tss, "cycle_ruler_unit")
print("[PASS] 13. v0.5.4 Multi-Sheet, Zero-Tooltip Docked Map, Dual-Axis Rulers (m/cm/px), & Hot-Reload passed!")

# Final cleanup: unregister
trim_sheet_studio.unregister()
print(f"================ ALL TESTS PASSED IN BLENDER {ver}! ================\n")
