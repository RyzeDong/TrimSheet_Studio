# -*- coding: utf-8 -*-
"""v0.8.4 regressions: circular Trim rings, pure-quad discs, non-straightening sync, and bidirectional matching."""

import math
from pathlib import Path
import sys
import unittest

import bmesh
import bpy
from mathutils import Vector

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import trim_sheet_studio as plugin
from trim_sheet_studio.ai_bridge import api
from trim_sheet_studio.core import layout_service
from trim_sheet_studio.core.circle_math import fit_circle_from_loop_points
from trim_sheet_studio.core.health_checker import check_object_trim_health
from trim_sheet_studio.core.modeling_preflight import extract_island_boundary_loops, split_face_islands
from trim_sheet_studio.operators import modeling_ops, quick_edit
from trim_sheet_studio.schema.mesh_attrs import ATTR_FACE_BEVEL, BEVEL_KIND_DISC, BEVEL_KIND_RING
from trim_sheet_studio.schema.presets import get_preset_layout


def _reset_scene():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    img = bpy.data.images.new("TSS_CircleTest_4x4", width=2048, height=2048)
    layout = get_preset_layout("ULTIMATE_TRIM", image_name=img.name)
    layout_service.save_layout(layout, image=img)
    props = bpy.context.scene.tss_settings
    props.active_image = img
    props.active_region_id = 3  # #3 横铺·门窗框带 (0.5m, 4.0x0.5m TILE_U)
    props.keep_uv_in_01 = True
    props.auto_resize_single = False
    props.auto_resize_continuous = False
    return img, layout_service.get_layout(scene=bpy.context.scene)


def _add_plane(name, w, h, loc=(0.0, 0.0, 0.0)):
    mesh = bpy.data.meshes.new(name)
    hw, hh = 0.5 * w, 0.5 * h
    mesh.from_pydata([(-hw, -hh, 0.0), (hw, -hh, 0.0), (hw, hh, 0.0), (-hw, hh, 0.0)], [], [(0, 1, 2, 3)])
    obj = bpy.data.objects.new(name, mesh)
    obj.location = loc
    bpy.context.scene.collection.objects.link(obj)
    bpy.context.view_layer.objects.active = obj
    obj.select_set(True)
    bpy.context.view_layer.update()
    return obj


def _measure_ring(obj, bm, faces):
    loops = extract_island_boundary_loops(set(faces))
    assert len(loops) == 2, f"Expected 2 boundary loops for ring, got {len(loops)}"
    mw = obj.matrix_world
    fits = sorted(
        (fit_circle_from_loop_points([tuple(mw @ v.co) for v in lv]) for lv, _le in loops),
        key=lambda d: d["radius_m"],
    )
    return fits[0], fits[1]


def _measure_disc(obj, bm, faces):
    loops = extract_island_boundary_loops(set(faces))
    assert len(loops) == 1, f"Expected 1 boundary loop for disc, got {len(loops)}"
    mw = obj.matrix_world
    return fit_circle_from_loop_points([tuple(mw @ v.co) for v in loops[0][0]])


def _uv_bounds(bm, faces):
    uv_layer = bm.loops.layers.uv.active
    us = [lp[uv_layer].uv.x for f in faces for lp in f.loops]
    vs = [lp[uv_layer].uv.y for f in faces for lp in f.loops]
    return min(us), min(vs), max(us), max(vs)


class TestV084CircularModeling(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        plugin.register()

    @classmethod
    def tearDownClass(cls):
        plugin.unregister()

    def test_1_strip_to_ring_and_update_preserves_ring_shape(self):
        img, layout = _reset_scene()
        obj = _add_plane("StripToRing", 4.0, 0.5)
        self.assertTrue(api.assign_faces_region(obj.name, [0], 3, image_name=img.name)["ok"])

        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_all(action="SELECT")
        self.assertEqual(
            bpy.ops.tss.circular_ring(segments=32, angle_deg=360.0, snap_to_period=True),
            {"FINISHED"},
        )

        bm = bmesh.from_edit_mesh(obj.data)
        self.assertEqual(len(bm.faces), 32)
        self.assertTrue(all(len(f.verts) == 4 for f in bm.faces))
        bevel_layer = bm.faces.layers.int[ATTR_FACE_BEVEL]
        self.assertTrue(all(f[bevel_layer] == BEVEL_KIND_RING for f in bm.faces))

        inner_fit, outer_fit = _measure_ring(obj, bm, list(bm.faces))
        self.assertAlmostEqual(outer_fit["radius_m"] - inner_fit["radius_m"], 0.5, places=4)
        self.assertAlmostEqual(0.5 * (inner_fit["radius_m"] + outer_fit["radius_m"]) * 2.0 * math.pi, 4.0, places=3)

        health = check_object_trim_health(obj, layout, keep_uv_in_01=True)
        self.assertTrue(health["healthy"], health)

        # Expand ring radially by +0.4m (keeping 0.5m strip width, circumference crosses 4.0m period -> ~6.5m)
        # First with keep_uv_in_01=True (default): must NEVER straighten, must fold cleanly inside [0, 1] at 512 px/m!
        for v in bm.verts:
            r = v.co.xy.length
            if r > 1e-6:
                scale = (r + 0.4) / r
                v.co.x *= scale
                v.co.y *= scale
        bmesh.update_edit_mesh(obj.data)
        expanded_in, expanded_out = _measure_ring(obj, bm, list(bm.faces))

        bpy.ops.mesh.select_all(action="SELECT")
        self.assertEqual(bpy.ops.tss.apply_trim_sync(), {"FINISHED"})
        bm = bmesh.from_edit_mesh(obj.data)
        after_in, after_out = _measure_ring(obj, bm, list(bm.faces))
        self.assertAlmostEqual(after_in["radius_m"], expanded_in["radius_m"], places=4)
        self.assertAlmostEqual(after_out["radius_m"], expanded_out["radius_m"], places=4)
        self.assertLess(after_in["max_rel_dev"], 1e-3)
        self.assertLess(after_out["max_rel_dev"], 1e-3)

        u0, v0, u1, v1 = _uv_bounds(bm, list(bm.faces))
        self.assertGreaterEqual(u0, -1e-4)
        self.assertLessEqual(u1, 1.0 + 1e-4)
        health_after = check_object_trim_health(obj, layout, keep_uv_in_01=True)
        self.assertTrue(health_after["healthy"], health_after)

        # Repeated updates must remain 100% idempotent (collinear radial autocut dissolves and re-cuts identically)
        n_faces_1 = len(bm.faces)
        self.assertGreater(n_faces_1, 32)
        for _ in range(2):
            bpy.ops.mesh.select_all(action="SELECT")
            self.assertEqual(bpy.ops.tss.apply_trim_sync(), {"FINISHED"})
        bm = bmesh.from_edit_mesh(obj.data)
        self.assertEqual(len(bm.faces), n_faces_1)

        # Even with auto_resize_continuous=True + uniform 1.35x scale: never straightens ring, zero stretch drift
        bpy.context.scene.tss_settings.auto_resize_continuous = True
        for v in bm.verts:
            v.co *= 1.35
        bmesh.update_edit_mesh(obj.data)
        scaled_in, scaled_out = _measure_ring(obj, bm, list(bm.faces))
        bpy.ops.mesh.select_all(action="SELECT")
        self.assertEqual(bpy.ops.tss.apply_trim_sync(), {"FINISHED"})
        bm = bmesh.from_edit_mesh(obj.data)
        u_in, u_out = _measure_ring(obj, bm, list(bm.faces))
        self.assertAlmostEqual(u_in["radius_m"], scaled_in["radius_m"], places=4)
        self.assertAlmostEqual(u_out["radius_m"], scaled_out["radius_m"], places=4)
        h_scaled = check_object_trim_health(obj, layout, keep_uv_in_01=False)
        self.assertEqual(h_scaled["stretch_drift"], [])
        self.assertEqual(h_scaled["out_of_bounds"], [])
        self.assertLess(h_scaled["max_aspect_ratio"], 1.06)

    def test_2_standalone_face_to_quad_disc_and_update_pixel_density(self):
        img, layout = _reset_scene()
        # Region #9 = 四方·连续纹样 (1m x 1m in 4m x 4m sheet, UV 0.5..0.75 x 0.75..1.0)
        obj = _add_plane("FaceToDisc", 0.8, 0.8)
        self.assertTrue(api.assign_faces_region(obj.name, [0], 9, image_name=img.name)["ok"])

        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_all(action="SELECT")
        self.assertEqual(bpy.ops.tss.circular_disc(segments=32), {"FINISHED"})

        bm = bmesh.from_edit_mesh(obj.data)
        self.assertEqual(len(bm.faces), 64)
        self.assertTrue(all(len(f.verts) == 4 for f in bm.faces))
        bevel_layer = bm.faces.layers.int[ATTR_FACE_BEVEL]
        self.assertTrue(all(f[bevel_layer] == BEVEL_KIND_DISC for f in bm.faces))

        fit = _measure_disc(obj, bm, list(bm.faces))
        self.assertAlmostEqual(fit["diameter_m"], 0.8, places=4)
        u0, v0, u1, v1 = _uv_bounds(bm, list(bm.faces))
        # Exact pixel density on 4m x 4m sheet: 0.8m -> 0.20 UV span (accounting for padding <= 2px)
        self.assertAlmostEqual(u1 - u0, 0.20, delta=0.004)
        self.assertAlmostEqual(v1 - v0, 0.20, delta=0.004)
        self.assertTrue(check_object_trim_health(obj, layout, keep_uv_in_01=True)["healthy"])

        # Scale disc down to diameter 0.6m and run '更新模型与UV': UV diameter must shrink to 0.15
        for v in bm.verts:
            v.co *= 0.75
        bmesh.update_edit_mesh(obj.data)
        self.assertFalse(check_object_trim_health(obj, layout, keep_uv_in_01=True)["healthy"])
        bpy.ops.mesh.select_all(action="SELECT")
        self.assertEqual(bpy.ops.tss.apply_trim_sync(), {"FINISHED"})
        bm = bmesh.from_edit_mesh(obj.data)
        fit2 = _measure_disc(obj, bm, list(bm.faces))
        self.assertAlmostEqual(fit2["diameter_m"], 0.6, places=4)
        u0, v0, u1, v1 = _uv_bounds(bm, list(bm.faces))
        self.assertAlmostEqual(u1 - u0, 0.15, delta=0.004)
        self.assertAlmostEqual(v1 - v0, 0.15, delta=0.004)
        self.assertTrue(check_object_trim_health(obj, layout, keep_uv_in_01=True)["healthy"])

        # Scale disc larger than 1m block (diameter 1.6m) with keep_uv_in_01=True: must clamp 1:1 inside region #9
        for v in bm.verts:
            v.co *= (1.6 / 0.6)
        bmesh.update_edit_mesh(obj.data)
        bpy.ops.mesh.select_all(action="SELECT")
        self.assertEqual(bpy.ops.tss.apply_trim_sync(), {"FINISHED"})
        bm = bmesh.from_edit_mesh(obj.data)
        u0, v0, u1, v1 = _uv_bounds(bm, list(bm.faces))
        self.assertGreaterEqual(u0, 0.5 - 1e-4)
        self.assertLessEqual(u1, 0.75 + 1e-4)
        self.assertGreaterEqual(v0, 0.75 - 1e-4)
        self.assertLessEqual(v1, 1.0 + 1e-4)
        self.assertAlmostEqual(u1 - u0, v1 - v0, places=4)

    def test_3_bidirectional_match_single_object_and_two_objects(self):
        img, layout = _reset_scene()
        props = bpy.context.scene.tss_settings

        # --- Part A: Single-object Edit Mode -> DISC_TO_RING (Ring A and its 2-way UV must remain 100% untouched!) ---
        props.active_region_id = 3  # #3 TILE_U 0.5m
        self.assertEqual(
            bpy.ops.tss.circular_ring(segments=32, override_radius=True, radius_m=0.65, override_width=True, width_m=0.5),
            {"FINISHED"},
        )
        combo = bpy.context.active_object
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_all(action="DESELECT")

        # Add Disc B inside the same mesh at offset cursor (3, 2, 0) with region #9 (TILE_UV 1x1m)
        bpy.context.scene.cursor.location = (3.0, 2.0, 0.0)
        props.active_region_id = 9
        self.assertEqual(bpy.ops.tss.circular_disc(segments=24, override_radius=True, radius_m=0.25), {"FINISHED"})

        bm = bmesh.from_edit_mesh(combo.data)
        bevel_layer = bm.faces.layers.int[ATTR_FACE_BEVEL]
        uv_layer = bm.loops.layers.uv.active
        ring_faces_before = [f for f in bm.faces if f[bevel_layer] == BEVEL_KIND_RING]
        ring_snap_before = [
            (tuple(round(c, 6) for v in f.verts for c in v.co), tuple(round(c, 6) for lp in f.loops for c in lp[uv_layer].uv))
            for f in ring_faces_before
        ]
        ring_in_before, _ring_out_before = _measure_ring(combo, bm, ring_faces_before)
        self.assertAlmostEqual(ring_in_before["radius_m"], 0.40, places=4)

        bpy.ops.mesh.select_all(action="SELECT")
        self.assertEqual(bpy.ops.tss.match_ring_disc(direction="DISC_TO_RING"), {"FINISHED"})

        bm = bmesh.from_edit_mesh(combo.data)
        bevel_layer = bm.faces.layers.int[ATTR_FACE_BEVEL]
        uv_layer = bm.loops.layers.uv.active
        ring_faces_after = [f for f in bm.faces if f[bevel_layer] == BEVEL_KIND_RING]
        disc_faces_after = [f for f in bm.faces if f[bevel_layer] == BEVEL_KIND_DISC]
        ring_snap_after = [
            (tuple(round(c, 6) for v in f.verts for c in v.co), tuple(round(c, 6) for lp in f.loops for c in lp[uv_layer].uv))
            for f in ring_faces_after
        ]
        # Ring A geometry & 2-way tiling UV must be bit-for-bit identical!
        self.assertEqual(ring_snap_after, ring_snap_before)
        disc_fit = _measure_disc(combo, bm, disc_faces_after)
        self.assertAlmostEqual(disc_fit["radius_m"], 0.40, places=4)
        self.assertLess((Vector(disc_fit["center"]) - Vector(ring_in_before["center"])).length, 1e-4)
        # Disc B UV scaled to exact pixel density for diameter 0.80m -> 0.20 UV span
        du0, dv0, du1, dv1 = _uv_bounds(bm, disc_faces_after)
        self.assertAlmostEqual(du1 - du0, 0.20, delta=0.004)
        self.assertAlmostEqual(dv1 - dv0, 0.20, delta=0.004)
        self.assertTrue(check_object_trim_health(combo, layout, keep_uv_in_01=True)["healthy"])

        # --- Part B: Two separate objects -> RING_TO_DISC ---
        bpy.ops.object.mode_set(mode="OBJECT")
        bpy.ops.object.select_all(action="SELECT")
        bpy.ops.object.delete()

        bpy.context.scene.cursor.location = (4.0, 1.0, 0.5)
        props.active_region_id = 3
        self.assertEqual(
            bpy.ops.tss.circular_ring(segments=32, override_radius=True, radius_m=1.05, override_width=True, width_m=0.5),
            {"FINISHED"},
        )
        ring_obj = bpy.context.active_object

        bpy.context.scene.cursor.location = (0.0, 0.0, 0.0)
        props.active_region_id = 7  # #7 单块 (1m x 1m SINGLE)
        self.assertEqual(bpy.ops.tss.circular_disc(segments=32, override_radius=True, radius_m=0.45), {"FINISHED"})
        disc_obj = bpy.context.active_object

        ring_obj.select_set(True)
        disc_obj.select_set(True)
        bpy.context.view_layer.objects.active = disc_obj
        self.assertEqual(bpy.ops.tss.match_ring_disc(direction="RING_TO_DISC"), {"FINISHED"})

        # Check Ring A moved to (0,0,0), inner_r == 0.45m, width preserved == 0.50m (outer_r == 0.95m)
        bm_r = bmesh.new()
        bm_r.from_mesh(ring_obj.data)
        r_in, r_out = _measure_ring(ring_obj, bm_r, list(bm_r.faces))
        bm_r.free()
        self.assertLess(Vector(r_in["center"]).length, 1e-4)
        self.assertAlmostEqual(r_in["radius_m"], 0.45, places=4)
        self.assertAlmostEqual(r_out["radius_m"] - r_in["radius_m"], 0.50, places=4)

        # Check Disc B remained untouched at radius 0.45m and both objects are healthy
        bm_d = bmesh.new()
        bm_d.from_mesh(disc_obj.data)
        d_fit = _measure_disc(disc_obj, bm_d, list(bm_d.faces))
        du0, dv0, du1, dv1 = _uv_bounds(bm_d, list(bm_d.faces))
        bm_d.free()
        self.assertAlmostEqual(d_fit["radius_m"], 0.45, places=4)
        self.assertAlmostEqual(du1 - du0, 0.90 / 4.0, delta=0.005)
        self.assertTrue(check_object_trim_health(ring_obj, layout, keep_uv_in_01=True)["healthy"])
        self.assertTrue(check_object_trim_health(disc_obj, layout, keep_uv_in_01=True)["healthy"])

    def test_4_concentric_ring_extend_open_arc_and_ui_contracts(self):
        img, layout = _reset_scene()
        props = bpy.context.scene.tss_settings

        # Create outer ring (#3, 0.5m width, mid_r = 1.0m -> inner_r = 0.75m, outer_r = 1.25m)
        props.active_region_id = 3
        self.assertEqual(
            bpy.ops.tss.circular_ring(segments=32, override_radius=True, radius_m=1.0, override_width=True, width_m=0.5),
            {"FINISHED"},
        )
        obj = bpy.context.active_object
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_mode(type="EDGE")
        bpy.ops.mesh.select_all(action="DESELECT")

        # Select inner boundary loop and extend an inward concentric ring with region #4 (0.25m)
        bm = bmesh.from_edit_mesh(obj.data)
        for e in bm.edges:
            if e.is_boundary and all(v.co.length < 0.85 for v in e.verts):
                e.select_set(True)
        bmesh.update_edit_mesh(obj.data)

        props.active_region_id = 4  # #4 横铺·腰线装饰 (0.25m)
        self.assertEqual(bpy.ops.tss.circular_ring(extend_side="AUTO"), {"FINISHED"})
        bm = bmesh.from_edit_mesh(obj.data)
        islands = split_face_islands(list(bm.faces), by_verts=False)
        self.assertEqual(len(islands), 2)
        inner_rings = sorted(
            (_measure_ring(obj, bm, isl) for isl in islands),
            key=lambda pair: pair[0]["radius_m"],
        )
        # New inner concentric ring: outer_r == 0.75m, inner_r == 0.50m (width == 0.25m)
        self.assertAlmostEqual(inner_rings[0][1]["radius_m"], 0.75, places=4)
        self.assertAlmostEqual(inner_rings[0][0]["radius_m"], 0.50, places=4)
        self.assertTrue(check_object_trim_health(obj, layout, keep_uv_in_01=True)["healthy"])

        # Test open 180-degree circular arc
        bpy.ops.object.mode_set(mode="OBJECT")
        self.assertEqual(
            bpy.ops.tss.circular_ring(segments=16, angle_deg=180.0, override_radius=True, radius_m=1.0),
            {"FINISHED"},
        )
        arc_obj = bpy.context.active_object
        self.assertEqual(len(arc_obj.data.polygons), 16)
        self.assertTrue(check_object_trim_health(arc_obj, layout, keep_uv_in_01=True)["healthy"])

        # Verify UI naming & TOOLS contract
        self.assertEqual(modeling_ops.TSS_OT_path_strip.bl_label, "曲线")
        self.assertIn("trim_circle", [k for k, *_ in quick_edit.TOOLS])


if __name__ == "__main__":
    unittest.main(argv=[__file__], verbosity=2)
