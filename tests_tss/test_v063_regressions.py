# -*- coding: utf-8 -*-
"""
Dedicated Blender background regression suite for v0.6.3 bug fixes, architecture invariants,
and previously uncovered geometry / operator / AI Bridge / lifecycle paths.

Each test runs in an isolated empty Blender scene (`read_factory_settings(use_empty=True)`).
"""

import json
import math
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

import bpy
import bmesh
from mathutils import Vector

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import trim_sheet_studio as tss


def _make_mesh_obj(name, verts, faces):
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(verts, [], faces)
    mesh.update()
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.collection.objects.link(obj)
    bpy.ops.object.select_all(action="DESELECT")
    obj.select_set(True)
    bpy.context.view_layer.objects.active = obj
    return obj


class TestV063Regressions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not bpy.app.background or bpy.data.filepath:
            raise RuntimeError("Run in a clean factory-startup background Blender process")
        tss.register()

    @classmethod
    def tearDownClass(cls):
        tss.unregister()

    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        # Ensure addon remains registered cleanly across factory reset
        if not hasattr(bpy.context.scene, "tss_settings"):
            tss.register()
        self.api = __import__("trim_sheet_studio.ai_bridge.api", fromlist=["*"])
        self.ls = __import__("trim_sheet_studio.core.layout_service", fromlist=["*"])
        self.assembly = __import__("trim_sheet_studio.core.assembly", fromlist=["*"])
        self.placement = __import__("trim_sheet_studio.core.placement", fromlist=["*"])
        self.batch_cache = __import__("trim_sheet_studio.viewport.batch_cache", fromlist=["*"])
        self.picker = __import__("trim_sheet_studio.viewport.overlay_picker_3d", fromlist=["*"])

    def _make_sheet(self, name="SheetA", regions=None, res=(1024, 1024), td=256.0, pad=0):
        raw = {
            "resolution": list(res),
            "texel_density_px_per_m": td,
            "default_padding_px": pad,
            "regions": regions
            or [
                {"id": 1, "name": "WallU", "rect_uv": [0.0, 0.0, 0.25, 0.25], "tile_mode": "TILE_U"},
                {"id": 2, "name": "VertV", "rect_uv": [0.25, 0.0, 0.50, 0.25], "tile_mode": "TILE_V"},
                {"id": 3, "name": "GridUV", "rect_uv": [0.50, 0.0, 0.75, 0.25], "tile_mode": "TILE_UV"},
                {"id": 4, "name": "Single", "rect_uv": [0.75, 0.0, 1.0, 0.25], "tile_mode": "FIT_LOCKED"},
                {"id": 5, "name": "FullU", "rect_uv": [0.0, 0.50, 1.0, 0.75], "tile_mode": "TILE_U"},
                {"id": 6, "name": "FullV", "rect_uv": [0.0, 0.0, 0.25, 1.0], "tile_mode": "TILE_V"},
            ],
        }
        return self.ls.generate_blockout_image(raw, image_name=name)["image"]

    # --- B1: Autocut expansion must not swallow vertex-adjacent triangles/floors ---
    def test_b1_autocut_expansion_ignores_corner_touching_triangle(self):
        img = self._make_sheet("B1Sheet")
        # 3m x 1m quad wall (0,1,2,3) + unrelated triangle sharing vertex 2 (top-right corner)
        obj = _make_mesh_obj(
            "WallWithCornerTri",
            [
                (0, 0, 0), (3, 0, 0), (3, 0, 1), (0, 0, 1),  # wall quad
                (4, 1, 1), (3, 1, 2),                         # corner-touching triangle
            ],
            [(0, 1, 2, 3), (2, 4, 5)],
        )
        self.assertTrue(self.api.assign_faces_region(obj.name, [0], 1, image_name=img.name)["ok"])
        r1 = self.api.apply_trim_sync(obj.name, [0], image_name=img.name)
        self.assertTrue(r1["ok"], r1)
        self.assertEqual(len(obj.data.polygons), 4)  # 3 wall quads + 1 untouched tri
        # Re-syncing one sub-quad on the wall must NOT pull in the corner-touching triangle!
        quad_idx = next(i for i, p in enumerate(obj.data.polygons) if len(p.vertices) == 4)
        r2 = self.api.apply_trim_sync(obj.name, [quad_idx], image_name=img.name)
        self.assertTrue(r2["ok"], r2)
        self.assertEqual(sorted(len(p.vertices) for p in obj.data.polygons), [3, 4, 4, 4])

    # --- B2: Legacy preset FIT_LOCKED/TILE_U protected against structural cut ---
    def test_b2_structural_cut_protects_legacy_preset_non_wall(self):
        img = self.ls.create_new_trim_sheet_group("LegacyProt", preset_key="ULTIMATE_TRIM")["image"]
        # Add a fixed_height skirt rule on region 6 (0.125m tall)
        self.assertTrue(self.api.set_region_rules(6, {"role": "TILE_U", "fixed_height": True}, img.name)["ok"])
        # Two welded horizontal quads: left is unassigned, right is assigned to legacy #7 (FIT_LOCKED, rules={})
        obj = _make_mesh_obj(
            "WeldedPanel",
            [(0, 0, 0), (1, 0, 0), (2, 0, 0), (2, 0, 1), (1, 0, 1), (0, 0, 1)],
            [(0, 1, 4, 5), (1, 2, 3, 4)],
        )
        # Tag face 1 with legacy #7 (FIT_LOCKED, rules == {}) without resizing
        from trim_sheet_studio.core.region_assign import assign_region_to_faces

        self.assertTrue(
            assign_region_to_faces(obj, 7, self.ls.get_layout(img), [1], map_uv_immediately=False, image=img)["ok"]
        )
        res = self.api.assign_faces_region(obj.name, [0], 6, image_name=img.name)
        self.assertFalse(res["ok"], f"Expected structural cut across legacy FIT_LOCKED to be blocked: {res}")
        self.assertIn("固定装饰或图案", res["error"])

    # --- B3: Unlinking or failed link must NOT permanently lock out FIT_LOCKED sizing ---
    def test_b3_member_id_cleanup_after_unlink_and_failed_link(self):
        img = self._make_sheet("B3Sheet")
        a = _make_mesh_obj("PanelA", [(0, 0, 0), (2, 0, 0), (2, 0, 2), (0, 0, 2)], [(0, 1, 2, 3)])
        b = _make_mesh_obj("PanelB", [(0, 0, 2), (2, 0, 2), (2, 0, 4), (0, 0, 4)], [(0, 1, 2, 3)])
        self.assertTrue(self.api.assign_faces_region(a.name, [0], 1, image_name=img.name)["ok"])
        self.assertTrue(self.api.assign_faces_region(b.name, [0], 1, image_name=img.name)["ok"])
        # Failed link (wrong order for HEIGHT) must NOT write tss_member_id
        with self.assertRaises(ValueError):
            self.assembly.link_regions("HEIGHT", [(b, 1), (a, 1)])
        self.assertEqual(self.assembly.identity(a), "")
        self.assertEqual(self.assembly.identity(b), "")
        # Valid link then unlink must clean up tss_member_id and allow FIT_LOCKED auto-sizing!
        self.assembly.link_regions("HEIGHT", [(a, 1), (b, 1)])
        self.assertTrue(self.assembly.has_active_links(a))
        self.assertTrue(self.assembly.unlink_regions("HEIGHT", [(a, 1), (b, 1)]))
        self.assertFalse(self.assembly.has_active_links(a))
        self.assertEqual(self.assembly.identity(a), "")
        r_fit = self.api.assign_faces_region(a.name, [0], 4, image_name=img.name)
        self.assertTrue(r_fit["ok"], r_fit)
        r_sync = self.api.apply_trim_sync(a.name, image_name=img.name, resize_mode="SINGLE")
        self.assertTrue(r_sync["ok"], r_sync)
        self.assertAlmostEqual(a.data.polygons[0].area, 1.0, places=5)

    # --- B4: Closed quad ring (square pillar) works, Mobius / self-intersecting rejected ---
    def test_b4_closed_pillar_ring_slices_cleanly(self):
        img = self._make_sheet("B4Sheet")
        # 4-sided 2m-tall, 1m-wide square pillar (open top & bottom) -> closed vertical ring around V!
        verts = [
            (0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0),
            (0, 0, 2), (1, 0, 2), (1, 1, 2), (0, 1, 2),
        ]
        faces = [(0, 1, 5, 4), (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7)]
        pillar = _make_mesh_obj("Pillar", verts, faces)
        self.assertTrue(self.api.assign_faces_region(pillar.name, [0, 1, 2, 3], 2, image_name=img.name)["ok"])
        res = self.api.apply_trim_sync(pillar.name, image_name=img.name)
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(pillar.data.polygons), 8)  # 4 sides x 2m/1m = 8 pure quads
        self.assertTrue(all(len(p.vertices) == 4 for p in pillar.data.polygons))
        self.assertTrue(self.api.check_trim_health(pillar.name, image_name=img.name)["healthy"])

    def test_b4_mobius_closed_ring_rejected_cleanly(self):
        from trim_sheet_studio.core.ring_topology import trace_quad_ring

        # 3-quad Mobius strip (orientation-reversing loop)
        bm = bmesh.new()
        try:
            v0, v1 = bm.verts.new((0, 0, 0)), bm.verts.new((0, 0, 1))
            v2, v3 = bm.verts.new((1, 0, 0)), bm.verts.new((1, 0, 1))
            v4, v5 = bm.verts.new((2, 0, 0)), bm.verts.new((2, 0, 1))
            f0 = bm.faces.new((v0, v2, v3, v1))
            bm.faces.new((v2, v4, v5, v3))
            # Close with twist: v4->v1, v5->v0
            bm.faces.new((v4, v1, v0, v5))
            bm.normal_update()
            from mathutils import Matrix

            ring = trace_quad_ring(f0, "V", Matrix.Identity(4))
            self.assertTrue(ring["invalid_topology"], f"Expected Mobius rejection, got {ring}")
        finally:
            bm.free()

    # --- B6: Persistent load_pre resets caches & prevents same-name Cube false hit ---
    def test_b6_load_pre_persists_and_resets_caches_across_file_loads(self):
        img = self._make_sheet("B6Sheet")
        cube = _make_mesh_obj("Cube", [(0, 0, 0), (2, 0, 0), (2, 0, 1), (0, 0, 1)], [(0, 1, 2, 3)])
        self.assertTrue(self.api.assign_faces_region(cube.name, [0], 1, image_name=img.name)["ok"])
        self.batch_cache.rebuild_cache_safe(bpy.context)
        self.assertIsNotNone(self.batch_cache.get_cached_health_report(cube))

        # Trigger two consecutive factory resets / file loads and verify load_pre stayed persistent!
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.assertIsNone(self.batch_cache.get_draw_cache()["cache_key"])
        self.assertIsNone(self.batch_cache.get_cached_health_report())
        self.assertEqual(len(self.picker.DOCK_STATE["tab_active"]), 0)
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.assertIn(self.picker._on_load_pre, bpy.app.handlers.load_pre)

    # --- B7: set_trim_layout on brand-new image & unloaded 0x0 image ---
    def test_b7_set_trim_layout_brand_new_image_and_unloaded_image(self):
        new_img = bpy.data.images.new("BrandNewTrim", width=2048, height=1024)
        custom = {
            "schema_version": "1.3",
            "resolution": [2048, 1024],
            "texel_density_px_per_m": 512.0,
            "regions": [
                {"id": 1, "uuid": "custom_r1", "name": "StripA", "rect_uv": [0, 0, 1, 0.5], "tile_mode": "TILE_U"},
                {"id": 2, "uuid": "custom_r2", "name": "PanelB", "rect_uv": [0, 0.5, 0.5, 1], "tile_mode": "FIT_LOCKED"},
            ],
        }
        res = self.api.set_trim_layout(custom, image_name=new_img.name)
        self.assertTrue(res["ok"], res)
        self.assertEqual([r["uuid"] for r in res["layout"]["regions"]], ["custom_r1", "custom_r2"])

        # Unloaded external image (size == (0, 0)) must keep declared resolution instead of clamping to [64, 64]
        unloaded = bpy.data.images.new("UnloadedExt", width=1, height=1)
        unloaded.source = "FILE"
        unloaded.filepath = "/nonexistent/path/missing.png"
        unloaded.reload()
        self.assertEqual(tuple(unloaded.size), (0, 0))
        res2 = self.api.set_trim_layout(custom, image_name=unloaded.name)
        self.assertTrue(res2["ok"], res2)
        self.assertEqual(res2["layout"]["resolution"], [2048, 1024])

    # --- Health checker fixes: rotated UV, narrow padded strip, drifted sibling ---
    def test_health_checker_rotated_uv_and_narrow_padded_strip(self):
        # Narrow 32px-tall strip with 2px padding (4px = 12.5% inset > 10% tolerance!)
        img = self._make_sheet(
            "PadSheet",
            regions=[{"id": 1, "name": "ThinTrim", "rect_uv": [0.0, 0.0, 1.0, 0.03125], "tile_mode": "TILE_U", "padding_px": 2}],
            res=(1024, 1024),
            td=512.0,
            pad=2,
        )
        # 2m x 0.0625m strip -> exact match for 1024x32px @ 512px/m
        strip = _make_mesh_obj("ThinStrip", [(0, 0, 0), (2, 0, 0), (2, 0, 0.0625), (0, 0, 0.0625)], [(0, 1, 2, 3)])
        self.assertTrue(self.api.assign_faces_region(strip.name, [0], 1, image_name=img.name)["ok"])
        h = self.api.check_trim_health(strip.name, image_name=img.name)
        self.assertTrue(h["healthy"], f"Narrow padded strip falsely failed health check: {h}")
        # Effective density reports true post-padding value: (32 - 4) / 0.0625 = 448.0 px/m
        self.assertAlmostEqual(h["density_px_per_m"][0][1], 448.0, places=1)
        # Also verify 1m partial strip under STRICT_CROP stays healthy with padding compensation
        self.assertTrue(self.api.set_region_rules(1, {"role": "TILE_U", "crop": "STRICT_CROP"}, img.name)["ok"])
        short_strip = _make_mesh_obj("ShortThinStrip", [(0, 0, 0), (1, 0, 0), (1, 0, 0.0625), (0, 0, 0.0625)], [(0, 1, 2, 3)])
        self.assertTrue(self.api.assign_faces_region(short_strip.name, [0], 1, image_name=img.name)["ok"])
        h_short = self.api.check_trim_health(short_strip.name, image_name=img.name)
        self.assertTrue(h_short["healthy"], f"Short STRICT_CROP padded strip falsely failed: {h_short}")

        # Manual 90 deg UV rotation on a 1x1 square panel must NOT trigger degenerate_uv!
        sq_img = self._make_sheet("RotUVSheet", res=(1024, 1024), td=256.0, pad=0)
        sq = _make_mesh_obj("RotUVSq", [(0, 0, 0), (1, 0, 0), (1, 0, 1), (0, 0, 1)], [(0, 1, 2, 3)])
        self.assertTrue(self.api.assign_faces_region(sq.name, [0], 4, image_name=sq_img.name)["ok"])
        # Rotate UVs by 90 degrees around region 4 center (0.875, 0.125)
        for lp in sq.data.uv_layers.active.data:
            dx, dy = lp.uv.x - 0.875, lp.uv.y - 0.125
            lp.uv = (0.875 - dy, 0.125 + dx)
        h_rot = self.api.check_trim_health(sq.name, image_name=sq_img.name)
        self.assertEqual(h_rot["degenerate_uv"], [], h_rot)
        self.assertTrue(h_rot["healthy"], h_rot)

    # --- TILE_V, FIT_CEIL, FIT_FLOOR, keep_uv_in_01=False health, negative scale, slope ---
    def test_tile_v_fit_ceil_fit_floor_and_negative_scale(self):
        img = self._make_sheet("ModesSheet")
        # 1) TILE_V vertical tiling (1m x 2.3m -> FIT_CEIL=3 quads, FIT_FLOOR=2 quads)
        col = _make_mesh_obj("VertCol", [(0, 0, 0), (1, 0, 0), (1, 0, 2.3), (0, 0, 2.3)], [(0, 1, 2, 3)])
        self.assertTrue(self.api.assign_faces_region(col.name, [0], 2, image_name=img.name)["ok"])
        r_ceil = self.api.apply_trim_sync(col.name, remainder_mode="FIT_CEIL", image_name=img.name)
        self.assertTrue(r_ceil["ok"] and len(col.data.polygons) == 3, r_ceil)
        r_floor = self.api.apply_trim_sync(col.name, remainder_mode="FIT_FLOOR", image_name=img.name)
        self.assertTrue(r_floor["ok"] and len(col.data.polygons) == 2, r_floor)

        # 2) Unwrapped full-span strip (keep_uv_in_01=False) passes check_trim_health(keep_uv_in_01=False)
        band = _make_mesh_obj("UnwrappedBand", [(0, 0, 0), (8, 0, 0), (8, 0, 1), (0, 0, 1)], [(0, 1, 2, 3)])
        self.assertTrue(self.api.assign_faces_region(band.name, [0], 5, image_name=img.name, keep_uv_in_01=False)["ok"])
        self.assertTrue(self.api.apply_trim_sync(band.name, image_name=img.name, keep_uv_in_01=False)["ok"])
        self.assertEqual(len(band.data.polygons), 1)
        self.assertTrue(self.api.check_trim_health(band.name, image_name=img.name, keep_uv_in_01=False)["healthy"])

        # 3) Negative scale (mirrored) + 3D tilted ramp
        ramp = _make_mesh_obj("MirroredRamp", [(0, 0, 0), (2, 0, 0), (2, 1, 0), (0, 1, 0)], [(0, 1, 2, 3)])
        ramp.scale = (-1.0, 1.0, 1.0)
        ramp.rotation_euler = (math.radians(30), math.radians(15), 0.0)
        bpy.context.view_layer.update()
        self.assertTrue(self.api.assign_faces_region(ramp.name, [0], 1, image_name=img.name)["ok"])
        self.assertTrue(self.api.apply_trim_sync(ramp.name, image_name=img.name)["ok"])
        self.assertEqual(len(ramp.data.polygons), 2)
        self.assertTrue(self.api.check_trim_health(ramp.name, image_name=img.name)["healthy"])

    # --- Edit Mode newly extruded faces (-1 index), Vert/Edge select mode, clear_autocuts snapshot ---
    def test_edit_mode_new_faces_selection_modes_and_clear_autocuts_snapshot(self):
        img = self._make_sheet("EditSheet")
        obj = _make_mesh_obj("EditWall", [(0, 0, 0), (2, 0, 0), (2, 0, 1), (0, 0, 1)], [(0, 1, 2, 3)])
        self.assertTrue(self.api.assign_faces_region(obj.name, [0], 1, image_name=img.name)["ok"])

        bpy.ops.object.mode_set(mode="EDIT")
        bm = bmesh.from_edit_mesh(obj.data)
        # Create a brand-new face directly in EditBMesh (its .index is -1 until index_update!)
        v0 = bm.verts.new((0, 0, 2))
        v1 = bm.verts.new((2, 0, 2))
        v2 = bm.verts.new((2, 0, 3))
        v3 = bm.verts.new((0, 0, 3))
        nf = bm.faces.new((v0, v1, v2, v3))
        self.assertEqual(nf.index, -1)
        bmesh.update_edit_mesh(obj.data)
        # analyze_mesh_groups must return valid non-negative face indices
        grp = self.api.analyze_mesh_groups(obj.name)
        self.assertTrue(grp["ok"])
        all_idx = [i for g in grp["groups"] for i in g["face_indices"]]
        self.assertEqual(sorted(all_idx), [0, 1])

        # Assign new face and run apply_trim_sync(selected_only=False) in Edit Mode
        self.assertTrue(self.api.assign_faces_region(obj.name, [1], 1, image_name=img.name)["ok"])
        self.assertEqual(bpy.ops.tss.apply_trim_sync(selected_only=False), {"FINISHED"})
        bm = bmesh.from_edit_mesh(obj.data)
        self.assertEqual(len(bm.faces), 4)  # 2 walls x 2 quads each

        # Switch to VERTEX select mode and verify select_by_region works!
        bpy.context.tool_settings.mesh_select_mode = (True, False, False)
        bpy.ops.mesh.select_all(action="DESELECT")
        self.assertEqual(bpy.ops.tss.select_by_region(region_id=1), {"FINISHED"})
        bm = bmesh.from_edit_mesh(obj.data)
        self.assertEqual(sum(1 for f in bm.faces if f.select), 4)

        # Clear autocuts -> merged faces must refresh synced_len_u/v so no false stretch_drift
        self.assertEqual(bpy.ops.tss.clear_autocuts(), {"FINISHED"})
        bpy.ops.object.mode_set(mode="OBJECT")
        h_after_clear = self.api.check_trim_health(obj.name, image_name=img.name)
        self.assertEqual(h_after_clear["stretch_drift"], [], h_after_clear)

    # --- Multi-sheet rotate_or_flip_faces, JSON-out APIs, pending orient preservation ---
    def test_ai_bridge_multi_sheet_orient_json_out_and_pending_options(self):
        # create_new_trim_sheet_group & create_blockout_texture return pure JSON
        g1 = self.api.create_new_trim_sheet_group("MS_One", preset_key="MIXED_TEST_BLOCKS")
        self.assertTrue(g1["ok"])
        json.dumps(g1)
        g2 = self.api.create_new_trim_sheet_group("MS_Two", preset_key="ULTIMATE_TRIM")
        self.assertTrue(g2["ok"])
        json.dumps(g2)

        # Missing object in create_blockout_texture returns ok=False
        bad_blk = self.api.create_blockout_texture("BlkTest", assign_object_names=["DoesNotExist"])
        self.assertFalse(bad_blk["ok"])

        # Multi-sheet rotate_or_flip_faces must keep face 0 in MS_One's UV bounds even while MS_Two is active!
        obj = _make_mesh_obj(
            "MultiObj",
            [(0, 0, 0), (1, 0, 0), (1, 0, 1), (0, 0, 1), (0, 0, 2), (1, 0, 2), (1, 0, 3), (0, 0, 3)],
            [(0, 1, 2, 3), (4, 5, 6, 7)],
        )
        self.assertTrue(self.api.assign_faces_region(obj.name, [0], 1, image_name=g1["image_name"])["ok"])
        self.assertTrue(self.api.assign_faces_region(obj.name, [1], 8, image_name=g2["image_name"])["ok"])
        # Active sheet is MS_Two; flip face 0 without passing image_name -> must stay in MS_One #1 rect [0..0.125, 0..0.25]
        r_rot = self.api.rotate_or_flip_faces(obj.name, [0], flip_u=True)
        self.assertTrue(r_rot["ok"], r_rot)
        uv0 = [obj.data.uv_layers.active.data[i].uv[:] for i in obj.data.polygons[0].loop_indices]
        self.assertTrue(all(u <= 0.13 and v <= 0.26 for u, v in uv0), uv0)

        # import_trim_sheet_image_group with sidecar .trim.json returns pure JSON
        with tempfile.TemporaryDirectory() as tmp:
            png_path = str(Path(tmp) / "ext_trim.png")
            sidecar_path = str(Path(tmp) / "ext_trim.trim.json")
            src_img = bpy.data.images[g1["image_name"]]
            src_img.filepath_raw = png_path
            src_img.file_format = "PNG"
            src_img.save()
            Path(sidecar_path).write_text(
                json.dumps(
                    {
                        "schema_version": "1.3",
                        "resolution": [2048, 2048],
                        "texel_density_px_per_m": 512.0,
                        "regions": [{"id": 1, "name": "SidecarStrip", "rect_uv": [0, 0, 1, 0.25]}],
                    }
                ),
                encoding="utf-8",
            )
            imp = self.api.import_trim_sheet_image_group(png_path)
            self.assertTrue(imp["ok"], imp)
            json.dumps(imp)
            self.assertEqual(imp["layout"]["regions"][0]["name"], "SidecarStrip")

        # Pending structural assignment preserves orient and returns actual material_assigned
        skirt_img = self._make_sheet(
            "SkirtOrient",
            regions=[{"id": 1, "rect_uv": [0, 0, 1, 0.0375], "rules": {"role": "TILE_U", "fixed_height": True}}],
            res=(1024, 1024),
            td=256.0,
            pad=0,
        )
        w = _make_mesh_obj("PendingOrientWall", [(0, 0, 0), (1, 0, 0), (1, 0, 1), (0, 0, 1)], [(0, 1, 2, 3)])
        prop = self.api.assign_faces_region(w.name, [0], 1, orient=4, image_name=skirt_img.name)
        self.assertTrue(prop["pending"], prop)
        prev = self.api.preview_trim_cuts(w.name)
        self.assertTrue(prev["ok"] and prev.get("pending") and prev.get("height_m"), prev)
        conf = self.api.apply_trim_sync(w.name)
        self.assertTrue(conf["ok"] and conf["material_assigned"].startswith("MAT_"), conf)
        # Verify orient=4 (flip_u) was preserved on the newly created bottom strip face!
        bottom_idx = min(range(len(w.data.polygons)), key=lambda i: w.data.polygons[i].center.z)
        self.assertEqual(w.data.attributes["tss_orient"].data[bottom_idx].value, 4)

        # cancel_assignment on object with nothing pending returns ok=False with explicit error
        c_res = self.api.cancel_assignment(w.name)
        self.assertFalse(c_res["ok"])
        self.assertIn("error", c_res)

    # --- Corrupt JSON isolation, locked remove_region, shape keys, single-sheet dock hit-test, zero-width edit ---
    def test_resilience_corrupt_json_locks_shapekeys_and_ui_edge_cases(self):
        good_img = self._make_sheet("GoodSheet")
        bad_img = bpy.data.images.new("CorruptSheet", width=512, height=512)
        bad_img["tss_layout_json"] = '{"schema_version": "999.0", "regions": []}'

        # Corrupt sheet must NOT crash build_sheet_layout_map or list_trim_sheets or panels
        smap = self.ls.build_sheet_layout_map(bpy.context.scene)
        self.assertTrue(any(v.get("corrupt") for v in smap.values()))
        listed = self.api.list_trim_sheets()
        self.assertTrue(listed["ok"])
        self.assertTrue(any("error" in s for s in listed["sheets"]))

        # Panels draw cleanly even when active image is corrupt!
        bpy.context.scene.tss_settings.active_image = bad_img
        from trim_sheet_studio.ui.panel_3d import TSS_PT_main_3d
        from trim_sheet_studio.ui.panel_uv import TSS_PT_layout_uv

        class _MockUI:
            def __init__(self):
                self.alert = False
                self.scale_y = 1.0
                self.labels = []
            def box(self): return self
            def row(self, align=False): return self
            def column(self, align=False): return self
            def label(self, text="", icon="NONE"): self.labels.append(text)
            def prop(self, *a, **kw): pass
            def operator(self, *a, **kw): return SimpleNamespace(step=0, region_id=0, delta_rot=0, flip_u=False, flip_v=False, direction="", action="", reverse=False, name="")
            def menu(self, *a, **kw): pass

        p3 = SimpleNamespace(layout=_MockUI())
        TSS_PT_main_3d.draw(p3, bpy.context)
        self.assertTrue(any("损坏" in t or "版本" in t for t in p3.layout.labels), p3.layout.labels)
        puv = SimpleNamespace(layout=_MockUI())
        TSS_PT_layout_uv.draw(puv, bpy.context)
        self.assertTrue(any("损坏" in t or "版本" in t for t in puv.layout.labels), puv.layout.labels)

        # Switch back to good sheet -> locked region cannot be deleted via remove_region
        bpy.context.scene.tss_settings.active_image = good_img
        self.assertEqual(bpy.ops.tss.region_rules(rid=1, image_name=good_img.name, role="TILE_U", repeat="MIRROR"), {"FINISHED"})
        with self.assertRaises(ValueError):
            self.ls.remove_region(self.ls.get_layout(good_img), 1, image=good_img)

        # Live editor zero-width clamp at edit_x_px = 1024 never makes u0 == u1
        props = bpy.context.scene.tss_settings
        props.active_region_id = 1
        props.edit_x_px = 1024
        reg1 = self.ls.get_layout(good_img)["regions"][0]
        self.assertGreater(reg1["rect_uv"][2] - reg1["rect_uv"][0], 0.003)

        # Single-sheet hit_test_dock_map hides invisible PREV_SHEET/NEXT_SHEET buttons
        fake_reg = SimpleNamespace(width=300, height=900, type="UI", as_pointer=lambda: 123456)
        rects = self.picker.get_dock_map_rects(fake_reg)
        lx0, ly0, lx1, ly1 = rects["prev_btn"]
        part_single, _ = self.picker.hit_test_dock_map(
            0.5 * (lx0 + lx1), 0.5 * (ly0 + ly1), fake_reg, self.ls.get_layout(good_img), n_sheets=1
        )
        self.assertNotEqual(part_single, "PREV_SHEET")

        # Shape key mesh rejected cleanly without crashing
        sk = _make_mesh_obj("ShapeKeyWall", [(0, 0, 0), (1, 0, 0), (1, 0, 1), (0, 0, 1)], [(0, 1, 2, 3)])
        sk.shape_key_add(name="Basis")
        self.assertFalse(self.api.assign_faces_region(sk.name, [0], 1, image_name=good_img.name)["ok"])

        # cancel_assignment operator with no active object must not crash
        bpy.context.view_layer.objects.active = None
        self.assertEqual(bpy.ops.tss.cancel_assignment(), {"CANCELLED"})

        # Non-quad FIT_LOCKED does not crash
        tri = _make_mesh_obj("TriPanel", [(0, 0, 0), (1, 0, 0), (0.5, 0, 1)], [(0, 1, 2)])
        self.assertTrue(self.api.assign_faces_region(tri.name, [0], 4, image_name=good_img.name)["ok"])

    # --- 0.6.5: Mutually exclusive 适配单块尺寸 / 适配连续尺寸 across all 4 tile modes + A2 timing + A3 safe skip ---
    def test_v065_dual_resize_modes_across_all_tile_modes(self):
        props = bpy.context.scene.tss_settings
        self.assertFalse(props.auto_resize_single)
        self.assertFalse(props.auto_resize_continuous)
        self.assertEqual(props.bl_rna.properties["auto_resize_single"].name, "适配单块尺寸")
        self.assertEqual(props.bl_rna.properties["auto_resize_continuous"].name, "适配连续尺寸")

        # Mutual exclusion check
        props.auto_resize_single = True
        self.assertTrue(props.auto_resize_single)
        self.assertFalse(props.auto_resize_continuous)
        props.auto_resize_continuous = True
        self.assertFalse(props.auto_resize_single)
        self.assertTrue(props.auto_resize_continuous)
        props.auto_resize_continuous = False

        # Sheet with all 4 tile modes on 1024x1024 @ 256 px/m (4m x 4m total):
        # #1 FIT_LOCKED (2.0 x 1.0m), #2 TILE_U (1.0 x 0.5m), #3 TILE_V (0.5 x 1.0m), #4 TILE_UV (1.0 x 1.0m)
        img = self._make_sheet(
            "V065DualResizeSheet",
            regions=[
                {"id": 1, "name": "SinglePanel", "rect_uv": [0.0, 0.0, 0.5, 0.25], "tile_mode": "FIT_LOCKED"},
                {"id": 2, "name": "HorizStrip", "rect_uv": [0.0, 0.25, 0.25, 0.375], "tile_mode": "TILE_U"},
                {"id": 3, "name": "VertJamb", "rect_uv": [0.25, 0.25, 0.375, 0.5], "tile_mode": "TILE_V"},
                {"id": 4, "name": "BrickTile", "rect_uv": [0.5, 0.5, 0.75, 0.75], "tile_mode": "TILE_UV"},
            ],
            res=(1024, 1024),
            td=256.0,
            pad=0,
        )

        try:
            # 1) A2 timing: assign & rotate NEVER resize geometry even when scene toggles are ON!
            props.auto_resize_single = True
            p_fit = _make_mesh_obj("P_Fit", [(0, 0, 0), (4, 0, 0), (4, 0, 2), (0, 0, 2)], [(0, 1, 2, 3)])
            p_u = _make_mesh_obj("P_TileU", [(0, 0, 0), (2.6, 0, 0), (2.6, 0, 0.8), (0, 0, 0.8)], [(0, 1, 2, 3)])
            p_v = _make_mesh_obj("P_TileV", [(0, 0, 0), (0.9, 0, 0), (0.9, 0, 2.6), (0, 0, 2.6)], [(0, 1, 2, 3)])
            p_uv = _make_mesh_obj("P_TileUV", [(0, 0, 0), (2.6, 0, 0), (2.6, 0, 1.7), (0, 0, 1.7)], [(0, 1, 2, 3)])
            for obj, rid, orig_area in ((p_fit, 1, 8.0), (p_u, 2, 2.08), (p_v, 3, 2.34), (p_uv, 4, 4.42)):
                self.assertTrue(self.api.assign_faces_region(obj.name, [0], rid, image_name=img.name)["ok"])
                self.assertAlmostEqual(obj.data.polygons[0].area, orig_area, places=4)
            # Rotate 90 deg does NOT resize mesh until sync
            self.assertTrue(self.api.rotate_or_flip_faces(p_fit.name, [0], delta_rot=1, image_name=img.name)["ok"])
            self.assertAlmostEqual(p_fit.data.polygons[0].area, 8.0, places=4)
            self.assertTrue(self.api.rotate_or_flip_faces(p_fit.name, [0], delta_rot=-1, image_name=img.name)["ok"])

            # 2) SINGLE mode (适配单块尺寸) works across ALL 4 tile modes: 1x (W, H), 0 cuts, healthy!
            for obj, exp_x, exp_z in (
                (p_fit, 2.0, 1.0),
                (p_u, 1.0, 0.5),
                (p_v, 0.5, 1.0),
                (p_uv, 1.0, 1.0),
            ):
                # Read-only preview first
                prev = self.api.preview_trim_cuts(obj.name, image_name=img.name)
                self.assertTrue(prev["ok"] and len(prev["resized"]) == 1 and prev["planned_cut_segments"] == 0, prev)
                res = self.api.apply_trim_sync(obj.name, image_name=img.name)
                self.assertTrue(res["ok"] and res["new_cut_edges"] == 0 and len(res["resized"]) == 1, res)
                self.assertEqual(len(obj.data.polygons), 1)
                bpy.context.view_layer.update()
                self.assertAlmostEqual(obj.dimensions.x, exp_x, places=4)
                self.assertAlmostEqual(obj.dimensions.z, exp_z, places=4)
                h = self.api.check_trim_health(obj.name, image_name=img.name)
                self.assertTrue(h["healthy"], h)

            # 3) CONTINUOUS mode (适配连续尺寸) across ALL 4 tile modes: snaps to integer periods + slices cleanly!
            props.auto_resize_continuous = True
            self.assertFalse(props.auto_resize_single)
            c_fit = _make_mesh_obj("C_Fit", [(0, 0, 0), (4, 0, 0), (4, 0, 2), (0, 0, 2)], [(0, 1, 2, 3)])
            c_u = _make_mesh_obj("C_TileU", [(0, 0, 0), (2.6, 0, 0), (2.6, 0, 0.8), (0, 0, 0.8)], [(0, 1, 2, 3)])
            c_v = _make_mesh_obj("C_TileV", [(0, 0, 0), (0.9, 0, 0), (0.9, 0, 2.6), (0, 0, 2.6)], [(0, 1, 2, 3)])
            c_uv = _make_mesh_obj("C_TileUV", [(0, 0, 0), (2.6, 0, 0), (2.6, 0, 1.7), (0, 0, 1.7)], [(0, 1, 2, 3)])
            for obj, rid, exp_x, exp_z, exp_faces in (
                (c_fit, 1, 2.0, 1.0, 1),
                (c_u, 2, 3.0, 0.5, 3),
                (c_v, 3, 0.5, 3.0, 3),
                (c_uv, 4, 3.0, 2.0, 6),
            ):
                self.assertTrue(self.api.assign_faces_region(obj.name, [0], rid, image_name=img.name)["ok"])
                res = self.api.apply_trim_sync(obj.name, image_name=img.name, remainder_mode="FIT_NEAREST")
                self.assertTrue(res["ok"] and len(res["resized"]) == 1, res)
                self.assertEqual(len(obj.data.polygons), exp_faces)
                bpy.context.view_layer.update()
                self.assertAlmostEqual(obj.dimensions.x, exp_x, places=4)
                self.assertAlmostEqual(obj.dimensions.z, exp_z, places=4)
                h = self.api.check_trim_health(obj.name, image_name=img.name)
                self.assertTrue(h["healthy"], h)

            # 4) Switching an already-sliced 3x2 (6-face) TILE_UV panel to SINGLE dissolves autocuts -> 1x1m 1-quad!
            props.auto_resize_single = True
            r_back = self.api.apply_trim_sync(c_uv.name, image_name=img.name)
            self.assertTrue(r_back["ok"] and len(c_uv.data.polygons) == 1, r_back)
            bpy.context.view_layer.update()
            self.assertAlmostEqual(c_uv.dimensions.x, 1.0, places=4)
            self.assertAlmostEqual(c_uv.dimensions.z, 1.0, places=4)
            self.assertTrue(self.api.check_trim_health(c_uv.name, image_name=img.name)["healthy"])

            # 5) A3 safe skip + 0.6.7 welded coplanar grid resize:
            #    - Coplanar 1x2 welded panels resize TOGETHER cleanly (2.6+2.0 -> 3.0+2.0 = 5.0m x 0.5m)
            #    - Non-coplanar 3D 90-degree corner safely skips resize while standalone panel in same object resizes!
            props.auto_resize_continuous = True
            welded = _make_mesh_obj(
                "WeldedMixed",
                # Coplanar 1x2 welded wall (2.6m x 0.8m + 2.0m x 0.8m) + disconnected standalone panel (2.6m x 0.8m)
                [
                    (0, 0, 0), (2.6, 0, 0), (2.6, 0, 0.8), (0, 0, 0.8),
                    (4.6, 0, 0), (4.6, 0, 0.8),
                    (10, 0, 0), (12.6, 0, 0), (12.6, 0, 0.8), (10, 0, 0.8),
                ],
                [(0, 1, 2, 3), (1, 4, 5, 2), (6, 7, 8, 9)],
            )
            self.assertTrue(self.api.assign_faces_region(welded.name, [0, 1, 2], 2, image_name=img.name)["ok"])
            r_mix = self.api.apply_trim_sync(welded.name, image_name=img.name)
            self.assertTrue(r_mix["ok"], r_mix)
            self.assertEqual(len(r_mix["resized"]), 3, r_mix)  # 1x2 coplanar welded grid + standalone panel all resized!
            self.assertEqual(len(r_mix["resize_skipped"]), 0, r_mix)
            self.assertGreater(r_mix["new_cut_edges"], 0)
            self.assertTrue(self.api.check_trim_health(welded.name, image_name=img.name)["healthy"])

            corner_mixed = _make_mesh_obj(
                "CornerMixed",
                # 3D 90-degree L-corner (non-coplanar, must skip resize) + standalone panel (must resize!)
                [
                    (0, 0, 0), (2.6, 0, 0), (2.6, 0, 0.8), (0, 0, 0.8),
                    (2.6, 2.0, 0), (2.6, 2.0, 0.8),
                    (10, 0, 0), (12.6, 0, 0), (12.6, 0, 0.8), (10, 0, 0.8),
                ],
                [(0, 1, 2, 3), (1, 4, 5, 2), (6, 7, 8, 9)],
            )
            self.assertTrue(self.api.assign_faces_region(corner_mixed.name, [0, 1, 2], 2, image_name=img.name)["ok"])
            r_cm = self.api.apply_trim_sync(corner_mixed.name, image_name=img.name)
            self.assertTrue(r_cm["ok"], r_cm)
            self.assertEqual(len(r_cm["resized"]), 1, r_cm)  # standalone panel resized!
            self.assertEqual(len(r_cm["resize_skipped"]), 2, r_cm)  # 3D corner faces safely skipped!
            self.assertTrue(len(r_cm["warnings"]) >= 1, r_cm)
            self.assertGreater(r_cm["new_cut_edges"], 0)  # still sliced & updated UV!

            trap = _make_mesh_obj("TrapSkip", [(0, 0, 0), (3, 0, 0), (2.5, 0, 1.5), (0.5, 0, 1.5)], [(0, 1, 2, 3)])
            self.assertTrue(self.api.assign_faces_region(trap.name, [0], 1, image_name=img.name)["ok"])
            r_trap = self.api.apply_trim_sync(trap.name, image_name=img.name)
            self.assertTrue(r_trap["ok"] and len(r_trap["resize_skipped"]) == 1 and r_trap["warnings"], r_trap)

            shared_a = _make_mesh_obj("SharedSkipA", [(0, 0, 0), (2.6, 0, 0), (2.6, 0, 1.7), (0, 0, 1.7)], [(0, 1, 2, 3)])
            shared_b = bpy.data.objects.new("SharedSkipB", shared_a.data)
            bpy.context.collection.objects.link(shared_b)
            try:
                self.assertTrue(self.api.assign_faces_region(shared_a.name, [0], 4, image_name=img.name)["ok"])
                r_sh = self.api.apply_trim_sync(shared_a.name, image_name=img.name)
                self.assertTrue(r_sh["ok"] and len(r_sh["resize_skipped"]) == 1 and r_sh["warnings"], r_sh)
                self.assertGreater(len(shared_a.data.polygons), 1)  # still sliced UV!
            finally:
                bpy.data.objects.remove(shared_b, do_unlink=True)

            # 6) Explicit API override resize_mode="NONE" suppresses resize even when toggle is ON; invalid rejected
            ovr = _make_mesh_obj("OverrideNone", [(0, 0, 0), (4, 0, 0), (4, 0, 2), (0, 0, 2)], [(0, 1, 2, 3)])
            self.assertTrue(self.api.assign_faces_region(ovr.name, [0], 1, image_name=img.name)["ok"])
            r_ovr = self.api.apply_trim_sync(ovr.name, image_name=img.name, resize_mode="NONE")
            self.assertTrue(r_ovr["ok"] and r_ovr["resized"] == [], r_ovr)
            self.assertAlmostEqual(ovr.data.polygons[0].area, 8.0, places=4)
            r_bad = self.api.apply_trim_sync(ovr.name, image_name=img.name, resize_mode="BOGUS")
            self.assertFalse(r_bad["ok"])
        finally:
            props.auto_resize_single = False
            props.auto_resize_continuous = False

    # --- 0.6.6: Remove implicit w>=10h strip heuristic, Edit Mode assign guard, immediate material, visible/unlockable lock & structure edges ---
    def test_v066_no_sneaky_structure_cut_edit_mode_guard_and_overlay_visibility(self):
        from trim_sheet_studio.schema.presets import get_preset_layout
        from trim_sheet_studio.viewport import batch_cache

        props = bpy.context.scene.tss_settings
        ult = get_preset_layout("ULTIMATE_TRIM")
        img = self.ls.generate_blockout_image(ult, image_name="V066Ultimate")["image"]
        props.active_image = img
        props.auto_assign_material = True

        # 1) Brand-new 2x2m Plane on ULTIMATE_TRIM #4 (4.0m x 0.25m, w/h = 16):
        #    Object Mode assign_region must CANCEL ("请在编辑模式下操作") with zero material/region mutations.
        plane = _make_mesh_obj("V066Plane", [(-1, -1, 0), (1, -1, 0), (1, 1, 0), (-1, 1, 0)], [(0, 1, 2, 3)])
        bpy.ops.object.select_all(action="DESELECT")
        plane.select_set(True)
        bpy.context.view_layer.objects.active = plane
        self.assertEqual(plane.mode, "OBJECT")
        self.assertEqual(bpy.ops.tss.assign_region(region_id=4), {"CANCELLED"})
        self.assertEqual(len(plane.data.materials), 0)
        self.assertIsNone(plane.data.attributes.get("tss_region_id"))

        # 2) In Edit Mode: clicking #4 assigns material + UV IMMEDIATELY (no pending, no hidden tss_structure cut!)
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_all(action="SELECT")
        self.assertEqual(bpy.ops.tss.assign_region(region_id=4), {"FINISHED"})
        self.assertEqual(len(plane.data.materials), 1)
        mat = plane.data.materials[0]
        self.assertIsNotNone(mat.node_tree.nodes.active)
        self.assertEqual(mat.node_tree.nodes.active.type, "TEX_IMAGE")
        bm = bmesh.from_edit_mesh(plane.data)
        self.assertEqual(len(bm.faces), 1)
        struct_l = bm.edges.layers.int.get("tss_structure")
        if struct_l is not None:
            self.assertTrue(all(e[struct_l] == 0 for e in bm.edges))

        # 3) Resizing with 适配单块尺寸 succeeds cleanly with 0 structure/lock skips!
        props.auto_resize_single = True
        try:
            self.assertEqual(bpy.ops.tss.apply_trim_sync(selected_only=False), {"FINISHED"})
        finally:
            props.auto_resize_single = False
        bpy.ops.object.mode_set(mode="OBJECT")
        self.assertEqual(len(plane.data.polygons), 1)
        self.assertAlmostEqual(plane.dimensions.x, 4.0, places=4)
        self.assertAlmostEqual(plane.dimensions.y, 0.25, places=4)
        self.assertTrue(self.api.check_trim_health(plane.name, image_name=img.name)["healthy"])

        # 4) Explicit fixed_height=True strip still creates tss_structure edge, which is VISIBLE in 3D cache & UNLOCKABLE!
        self.assertTrue(self.api.set_region_rules(4, {"role": "TILE_U", "fixed_height": True}, img.name)["ok"])
        wall = _make_mesh_obj("V066StructWall", [(0, 0, 0), (2, 0, 0), (2, 0, 2), (0, 0, 2)], [(0, 1, 2, 3)])
        r_prop = self.api.assign_faces_region(wall.name, [0], 4, image_name=img.name)
        self.assertTrue(r_prop.get("pending"), r_prop)
        self.assertTrue(self.api.apply_trim_sync(wall.name, image_name=img.name)["ok"])
        self.assertEqual(len(wall.data.polygons), 2)

        bpy.ops.object.select_all(action="DESELECT")
        wall.select_set(True)
        bpy.context.view_layer.objects.active = wall
        cache = batch_cache.rebuild_cache_safe(bpy.context)
        self.assertGreater(len(cache["structure_lines"]), 0, "Expected visible structure_lines in 3D cache!")
        self.assertEqual(len(cache["lock_lines"]), 0)

        # Lock an edge manually -> visible in lock_lines; UNLOCK clears BOTH tss_lock and tss_structure!
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_all(action="SELECT")
        self.assertEqual(bpy.ops.tss.assembly(action="LOCK"), {"FINISHED"})
        cache_locked = batch_cache.rebuild_cache_safe(bpy.context)
        self.assertGreater(len(cache_locked["lock_lines"]), 0)
        self.assertEqual(bpy.ops.tss.assembly(action="UNLOCK"), {"FINISHED"})
        cache_unlocked = batch_cache.rebuild_cache_safe(bpy.context)
        self.assertEqual(len(cache_unlocked["lock_lines"]), 0)
        self.assertEqual(len(cache_unlocked["structure_lines"]), 0)
        bpy.ops.object.mode_set(mode="OBJECT")

    # --- 0.6.7: Coplanar welded R x C rectangular grid resize (baseboard + wall move together!) ---
    def test_v067_welded_coplanar_grid_resize_baseboard_and_wall(self):
        from trim_sheet_studio.schema.presets import get_preset_layout

        props = bpy.context.scene.tss_settings
        ult = get_preset_layout("ULTIMATE_TRIM")
        img_ult = self.ls.generate_blockout_image(ult, image_name="V067Ultimate")["image"]

        # Mixed widths sheet (2048px @ 512 px/m = 4m x 4m):
        # 1: Baseboard TILE_U 1.0m x 0.25m
        # 2: Brick Wall TILE_UV 2.0m x 2.0m
        # 3: Fixed Window FIT_LOCKED 2.0m x 2.0m
        # 4: Narrow Door FIT_LOCKED 1.5m x 1.0m
        mixed_lay = {
            "version": "1.3",
            "resolution": [2048, 2048],
            "texel_density_px_per_m": 512.0,
            "regions": [
                {"id": 1, "name": "Skirt1m", "rect_uv": [0.0, 0.0, 0.25, 0.0625], "tile_mode": "TILE_U"},
                {"id": 2, "name": "Wall2m", "rect_uv": [0.0, 0.5, 0.5, 1.0], "tile_mode": "TILE_UV"},
                {"id": 3, "name": "Win2m", "rect_uv": [0.5, 0.5, 1.0, 1.0], "tile_mode": "FIT_LOCKED"},
                {"id": 4, "name": "Door15m", "rect_uv": [0.5, 0.0, 0.875, 0.25], "tile_mode": "FIT_LOCKED"},
            ],
        }
        img_mix = self.ls.generate_blockout_image(mixed_lay, image_name="V067Mixed")["image"]

        try:
            # 1) Upright 2x1 welded baseboard (#4: 4x0.25m) + wall (#1: 4x1.0m), both selected:
            #    SINGLE -> extends BOTH to 4.0m wide, floor z=0 anchored, 0.25m + 1.0m = 1.25m tall!
            wall2 = _make_mesh_obj(
                "V067BaseWall",
                [(0, 0, 0), (2, 0, 0), (2, 0, 0.5), (0, 0, 0.5), (2, 0, 2.0), (0, 0, 2.0)],
                [(0, 1, 2, 3), (3, 2, 4, 5)],
            )
            self.assertTrue(self.api.assign_faces_region(wall2.name, [0], 4, image_name=img_ult.name)["ok"])
            self.assertTrue(self.api.assign_faces_region(wall2.name, [1], 1, image_name=img_ult.name)["ok"])
            props.auto_resize_single = True
            r1 = self.api.apply_trim_sync(wall2.name, image_name=img_ult.name)
            self.assertTrue(r1["ok"] and len(r1["resized"]) == 2 and not r1["warnings"], r1)
            self.assertEqual(len(wall2.data.polygons), 2)
            bpy.context.view_layer.update()
            zs = [v.co.z for v in wall2.data.vertices]
            self.assertAlmostEqual(min(zs), 0.0, places=4)  # bottom edge stays planted on floor!
            self.assertAlmostEqual(max(zs), 1.25, places=4)
            self.assertAlmostEqual(wall2.dimensions.x, 4.0, places=4)
            self.assertAlmostEqual(wall2.dimensions.z, 1.25, places=4)
            self.assertTrue(self.api.check_trim_health(wall2.name, image_name=img_ult.name)["healthy"])

            # Scale to 7.5m x (0.6m + 2.3m) -> CONTINUOUS snaps BOTH to 8.0m wide and wraps across two periods.
            # (#1 in ULTIMATE_TRIM is TILE_U 4.0x1.0m -> height snaps to 1.0m, total 0.25 + 1.0 = 1.25m, two original quads)
            for v in wall2.data.vertices:
                v.co.x *= 7.5 / 4.0
                if abs(v.co.z - 0.25) < 1e-4:
                    v.co.z = 0.6
                elif abs(v.co.z - 1.25) < 1e-4:
                    v.co.z = 2.9
            props.auto_resize_continuous = True
            r2 = self.api.apply_trim_sync(wall2.name, image_name=img_ult.name)
            self.assertTrue(r2["ok"] and len(r2["resized"]) == 2 and r2["new_cut_edges"] == 0, r2)
            bpy.context.view_layer.update()
            self.assertAlmostEqual(wall2.dimensions.x, 8.0, places=4)
            self.assertAlmostEqual(wall2.dimensions.z, 1.25, places=4)  # 0.25m + 1.0m (TILE_U)
            self.assertEqual(len(wall2.data.polygons), 2)
            for poly in wall2.data.polygons:
                us = [wall2.data.uv_layers.active.data[i].uv.x for i in poly.loop_indices]
                self.assertAlmostEqual(max(us) - min(us), 2.0, places=5)
            self.assertTrue(self.api.check_trim_health(wall2.name, image_name=img_ult.name, keep_uv_in_01=False)["healthy"])

            # Switching back to SINGLE dissolves autocuts and returns cleanly to 4.0 x 1.25m (2 quads)
            props.auto_resize_single = True
            r3 = self.api.apply_trim_sync(wall2.name, image_name=img_ult.name)
            self.assertTrue(r3["ok"] and len(wall2.data.polygons) == 2, r3)
            bpy.context.view_layer.update()
            self.assertAlmostEqual(wall2.dimensions.x, 4.0, places=4)
            self.assertAlmostEqual(wall2.dimensions.z, 1.25, places=4)

            # 1b) Baseboard #4 (TILE_U 4x0.25m) + TILE_UV #9 (1x1m) at 7.5m x (0.6m + 2.3m):
            #     CONTINUOUS snaps width to LCM(4,1)*2 = 8.0m and wall height to 2x1.0m = 2.0m (total 2.25m)!
            wall_uv = _make_mesh_obj(
                "V067BaseWallUV",
                [(0, 0, 0), (7.5, 0, 0), (7.5, 0, 0.6), (0, 0, 0.6), (7.5, 0, 2.9), (0, 0, 2.9)],
                [(0, 1, 2, 3), (3, 2, 4, 5)],
            )
            self.assertTrue(self.api.assign_faces_region(wall_uv.name, [0], 4, image_name=img_ult.name)["ok"])
            self.assertTrue(self.api.assign_faces_region(wall_uv.name, [1], 9, image_name=img_ult.name)["ok"])
            props.auto_resize_continuous = True
            r_uv = self.api.apply_trim_sync(wall_uv.name, image_name=img_ult.name)
            self.assertTrue(r_uv["ok"] and len(r_uv["resized"]) == 2 and not r_uv["warnings"], r_uv)
            bpy.context.view_layer.update()
            self.assertAlmostEqual(wall_uv.dimensions.x, 8.0, places=4)
            self.assertAlmostEqual(wall_uv.dimensions.z, 2.25, places=4)  # 0.25m + 2x1.0m
            self.assertTrue(self.api.check_trim_health(wall_uv.name, image_name=img_ult.name, keep_uv_in_01=False)["healthy"])

            # 2) Different periods (1.0m baseboard + 2.0m wall, current width 5.3m):
            #    CONTINUOUS uses rational LCM=2.0m -> snaps to 6.0m wide; BOTH 100% healthy!
            diff_w = _make_mesh_obj(
                "V067DiffWidth",
                [(0, 0, 0), (5.3, 0, 0), (5.3, 0, 0.4), (0, 0, 0.4), (5.3, 0, 2.6), (0, 0, 2.6)],
                [(0, 1, 2, 3), (3, 2, 4, 5)],
            )
            self.assertTrue(self.api.assign_faces_region(diff_w.name, [0], 1, image_name=img_mix.name)["ok"])
            self.assertTrue(self.api.assign_faces_region(diff_w.name, [1], 2, image_name=img_mix.name)["ok"])
            props.auto_resize_continuous = True
            rd = self.api.apply_trim_sync(diff_w.name, image_name=img_mix.name)
            self.assertTrue(rd["ok"] and len(rd["resized"]) == 2 and not rd["warnings"], rd)
            bpy.context.view_layer.update()
            self.assertAlmostEqual(diff_w.dimensions.x, 6.0, places=4)
            self.assertAlmostEqual(diff_w.dimensions.z, 2.25, places=4)  # 0.25 + 2.0
            self.assertTrue(self.api.check_trim_health(diff_w.name, image_name=img_mix.name)["healthy"])

            # 3) Rigid governs over tiling (1.0m TILE_U baseboard + 2.0m FIT_LOCKED window -> width 2.0m!)
            rigid_tile = _make_mesh_obj(
                "V067RigidTile",
                [(0, 0, 0), (3.2, 0, 0), (3.2, 0, 0.4), (0, 0, 0.4), (3.2, 0, 2.8), (0, 0, 2.8)],
                [(0, 1, 2, 3), (3, 2, 4, 5)],
            )
            self.assertTrue(self.api.assign_faces_region(rigid_tile.name, [0], 1, image_name=img_mix.name)["ok"])
            self.assertTrue(self.api.assign_faces_region(rigid_tile.name, [1], 3, image_name=img_mix.name)["ok"])
            props.auto_resize_continuous = True
            rrt = self.api.apply_trim_sync(rigid_tile.name, image_name=img_mix.name)
            self.assertTrue(rrt["ok"] and not rrt["warnings"], rrt)
            bpy.context.view_layer.update()
            self.assertAlmostEqual(rigid_tile.dimensions.x, 2.0, places=4)
            self.assertAlmostEqual(rigid_tile.dimensions.z, 2.25, places=4)
            self.assertTrue(self.api.check_trim_health(rigid_tile.name, image_name=img_mix.name)["healthy"])

            # 4) Partial selection: selecting ONLY baseboard on a 2x1 welded wall extends BOTH baseboard & wall width
            #    together, keeps unselected wall's height (1.8m), and automatically re-syncs wall's UVs!
            part_wall = _make_mesh_obj(
                "V067PartialSel",
                [(0, 0, 0), (2.0, 0, 0), (2.0, 0, 0.5), (0, 0, 0.5), (2.0, 0, 2.3), (0, 0, 2.3)],
                [(0, 1, 2, 3), (3, 2, 4, 5)],
            )
            self.assertTrue(self.api.assign_faces_region(part_wall.name, [0], 4, image_name=img_ult.name)["ok"])
            self.assertTrue(self.api.assign_faces_region(part_wall.name, [1], 1, image_name=img_ult.name)["ok"])
            props.auto_resize_single = True
            rp = self.api.apply_trim_sync(part_wall.name, face_indices=[0], image_name=img_ult.name)
            self.assertTrue(rp["ok"] and len(rp["resized"]) == 2 and not rp["warnings"], rp)
            bpy.context.view_layer.update()
            self.assertAlmostEqual(part_wall.dimensions.x, 4.0, places=4)  # both extended to 4.0m!
            self.assertAlmostEqual(part_wall.dimensions.z, 2.05, places=4)  # 0.25m + preserved 1.8m!

            # 5) Conflicting rigid widths (1.5m FIT_LOCKED + 2.0m FIT_LOCKED) keeps width with warning, resizes heights!
            conf = _make_mesh_obj(
                "V067ConflictRigid",
                [(0, 0, 0), (2.5, 0, 0), (2.5, 0, 0.7), (0, 0, 0.7), (2.5, 0, 2.0), (0, 0, 2.0)],
                [(0, 1, 2, 3), (3, 2, 4, 5)],
            )
            self.assertTrue(self.api.assign_faces_region(conf.name, [0], 4, image_name=img_mix.name)["ok"])
            self.assertTrue(self.api.assign_faces_region(conf.name, [1], 3, image_name=img_mix.name)["ok"])
            props.auto_resize_single = True
            rc = self.api.apply_trim_sync(conf.name, image_name=img_mix.name)
            self.assertTrue(rc["ok"] and any("不同固定宽度" in w for w in rc["warnings"]), rc)
            bpy.context.view_layer.update()
            self.assertAlmostEqual(conf.dimensions.x, 2.5, places=4)  # preserved conflicting width
            self.assertAlmostEqual(conf.dimensions.z, 3.0, places=4)  # 1.0m + 2.0m heights resized cleanly!

            # 6) Manual edge lock STILL blocks welded grid resize, whereas internal tss_structure seam allows it!
            bpy.ops.object.select_all(action="DESELECT")
            wall2.select_set(True)
            bpy.context.view_layer.objects.active = wall2
            for v in wall2.data.vertices:
                v.co.x *= 2.0 / 4.0  # shrink to 2.0m so resize is needed
            bpy.ops.object.mode_set(mode="EDIT")
            bpy.ops.mesh.select_all(action="SELECT")
            self.assertEqual(bpy.ops.tss.assembly(action="LOCK"), {"FINISHED"})
            bpy.ops.object.mode_set(mode="OBJECT")
            r_lk = self.api.apply_trim_sync(wall2.name, image_name=img_ult.name)
            self.assertTrue(r_lk["ok"] and any("手动锁边" in w for w in r_lk["warnings"]), r_lk)
            self.assertAlmostEqual(wall2.dimensions.x, 2.0, places=4)

            # 7) Non-rectangular L-shape (3 quads in an L) safely skips resize with warning
            lshape = _make_mesh_obj(
                "V067LShape",
                [(0, 0, 0), (1.3, 0, 0), (2.6, 0, 0), (0, 0, 1.3), (1.3, 0, 1.3), (2.6, 0, 1.3), (0, 0, 2.6), (1.3, 0, 2.6)],
                [(0, 1, 4, 3), (1, 2, 5, 4), (3, 4, 7, 6)],
            )
            self.assertTrue(self.api.assign_faces_region(lshape.name, [0, 1, 2], 2, image_name=img_mix.name)["ok"])
            r_ls = self.api.apply_trim_sync(lshape.name, image_name=img_mix.name)
            self.assertTrue(r_ls["ok"] and len(r_ls["resize_skipped"]) == 3 and r_ls["warnings"], r_ls)
        finally:
            props.auto_resize_single = False
            props.auto_resize_continuous = False

    # --- 0.6.8: Pivot-aware zero-drift resize, Core 1 (45° miter trapezoid UV & slicing), Core 2 (Follow Strip corners/cylinders/L-turns) ---
    def test_v068_pivot_anchor_miter_trapezoid_and_follow_strip(self):
        import math
        from trim_sheet_studio.schema.presets import get_preset_layout

        props = bpy.context.scene.tss_settings
        ult = get_preset_layout("ULTIMATE_TRIM")
        img_ult = self.ls.generate_blockout_image(ult, image_name="V068Ultimate")["image"]

        # 2m x 0.5m strip sheet for multi-cycle cylinder test (2048px @ 512 px/m = 4m x 4m)
        cyl_lay = {
            "version": "1.3",
            "resolution": [2048, 2048],
            "texel_density_px_per_m": 512.0,
            "regions": [
                {"id": 1, "name": "Band2m", "rect_uv": [0.0, 0.0, 0.5, 0.125], "tile_mode": "TILE_U"},
            ],
        }
        img_cyl = self.ls.generate_blockout_image(cyl_lay, image_name="V068CylSheet")["image"]

        try:
            # 1) Pivot-aware zero-drift resize:
            #    Flat XY 2x1 plane with Object Origin (0,0,0) at BOTTOM-LEFT corner (exact user screenshot!)
            xy_bl = _make_mesh_obj(
                "V068PivotBL",
                [(0, 0, 0), (2, 0, 0), (2, 1, 0), (0, 1, 0), (2, 2, 0), (0, 2, 0)],
                [(0, 1, 2, 3), (3, 2, 4, 5)],
            )
            self.assertTrue(self.api.assign_faces_region(xy_bl.name, [0], 4, image_name=img_ult.name)["ok"])
            self.assertTrue(self.api.assign_faces_region(xy_bl.name, [1], 1, image_name=img_ult.name)["ok"])
            props.auto_resize_single = True
            r_bl = self.api.apply_trim_sync(xy_bl.name, image_name=img_ult.name)
            self.assertTrue(r_bl["ok"] and len(r_bl["resized"]) == 2, r_bl)
            xs_bl = [v.co.x for v in xy_bl.data.vertices]
            ys_bl = [v.co.y for v in xy_bl.data.vertices]
            self.assertAlmostEqual(min(xs_bl), 0.0, places=4)
            self.assertAlmostEqual(max(xs_bl), 4.0, places=4)
            self.assertAlmostEqual(min(ys_bl), 0.0, places=4)
            self.assertAlmostEqual(max(ys_bl), 1.25, places=4)

            # Centered default Plane [-1, 1] x [-1, 1] stays centered at (0, 0, 0)!
            xy_ctr = _make_mesh_obj(
                "V068PivotCenter",
                [(-1, -1, 0), (1, -1, 0), (1, 1, 0), (-1, 1, 0)],
                [(0, 1, 2, 3)],
            )
            self.assertTrue(self.api.assign_faces_region(xy_ctr.name, [0], 4, image_name=img_ult.name)["ok"])
            self.assertTrue(self.api.apply_trim_sync(xy_ctr.name, image_name=img_ult.name)["ok"])
            xs_c = [v.co.x for v in xy_ctr.data.vertices]
            ys_c = [v.co.y for v in xy_ctr.data.vertices]
            self.assertAlmostEqual(min(xs_c), -2.0, places=4)
            self.assertAlmostEqual(max(xs_c), 2.0, places=4)
            self.assertAlmostEqual(min(ys_c), -0.125, places=4)
            self.assertAlmostEqual(max(ys_c), 0.125, places=4)

            # Top-right corner origin [-2, 0] x [-2, 0] stays pinned at (0, 0, 0)!
            xy_tr = _make_mesh_obj(
                "V068PivotTR",
                [(-2, -2, 0), (0, -2, 0), (0, 0, 0), (-2, 0, 0)],
                [(0, 1, 2, 3)],
            )
            self.assertTrue(self.api.assign_faces_region(xy_tr.name, [0], 4, image_name=img_ult.name)["ok"])
            self.assertTrue(self.api.apply_trim_sync(xy_tr.name, image_name=img_ult.name)["ok"])
            xs_tr = [v.co.x for v in xy_tr.data.vertices]
            ys_tr = [v.co.y for v in xy_tr.data.vertices]
            self.assertAlmostEqual(max(xs_tr), 0.0, places=4)
            self.assertAlmostEqual(min(xs_tr), -4.0, places=4)
            self.assertAlmostEqual(max(ys_tr), 0.0, places=4)
            self.assertAlmostEqual(min(ys_tr), -0.25, places=4)
            props.auto_resize_single = False

            # 2) Core 1: 45-degree mitered doorframe (left jamb + top lintel + right jamb, strip width 0.25m)
            #    Outer frame: x in [0, 2.0], z in [0, 2.25]; inner opening: x in [0.25, 1.75], z in [0, 2.0]
            door_frame = _make_mesh_obj(
                "V068MiterDoor",
                [
                    (0.0, 0, 0.0), (0.25, 0, 0.0), (0.25, 0, 2.0), (0.0, 0, 2.25),
                    (1.75, 0, 2.0), (2.0, 0, 2.25), (1.75, 0, 0.0), (2.0, 0, 0.0),
                ],
                [
                    (0, 1, 2, 3),  # left jamb (miter at top)
                    (2, 4, 5, 3),  # top lintel (45° miters on both ends: inner 1.5m, outer 2.0m)
                    (6, 7, 5, 4),  # right jamb (miter at top)
                ],
            )
            self.assertTrue(self.api.assign_faces_region(door_frame.name, [1], 4, image_name=img_ult.name)["ok"])
            # Rotate left & right jambs 90° so the horizontal molding runs vertically along the jambs
            self.assertTrue(
                self.api.assign_faces_region(door_frame.name, [0, 2], 4, image_name=img_ult.name, orient=1)["ok"]
            )
            r_df = self.api.apply_trim_sync(door_frame.name, image_name=img_ult.name, remainder_mode="STRICT_CROP")
            self.assertTrue(r_df["ok"] and r_df["new_cut_edges"] == 0, r_df)
            uv_d = door_frame.data.uv_layers.active.data
            # Verify top lintel (poly 1) has TRUE TRAPEZOIDAL UV: inner span = 1.5/4.0 = 0.375, outer span = 2.0/4.0 = 0.50!
            p_top = door_frame.data.polygons[1]
            top_uvs = {
                tuple(round(c, 3) for c in door_frame.data.vertices[door_frame.data.loops[li].vertex_index].co):
                (round(uv_d[li].uv.x, 4), round(uv_d[li].uv.y, 4))
                for li in p_top.loop_indices
            }
            u_tl = top_uvs[(0.0, 0.0, 2.25)][0]
            u_tr = top_uvs[(2.0, 0.0, 2.25)][0]
            u_bl = top_uvs[(0.25, 0.0, 2.0)][0]
            u_br = top_uvs[(1.75, 0.0, 2.0)][0]
            self.assertAlmostEqual(u_tr - u_tl, 0.50, places=3)  # outer 2.0m / 4.0m
            self.assertAlmostEqual(u_br - u_bl, 0.375, places=3)  # inner 1.5m / 4.0m
            self.assertAlmostEqual(u_bl - u_tl, 0.0625, places=3)  # exact 0.25m 45° miter inset!
            self.assertTrue(self.api.check_trim_health(door_frame.name, image_name=img_ult.name)["healthy"])

            # Long 5.0m outer / 4.5m inner 45° mitered lintel (> 4.0m period): vertical cut at exact x = 4.0m!
            long_miter = _make_mesh_obj(
                "V068LongMiter",
                [(0.25, 0, 0.0), (4.75, 0, 0.0), (5.0, 0, 0.25), (0.0, 0, 0.25)],
                [(0, 1, 2, 3)],
            )
            self.assertTrue(self.api.assign_faces_region(long_miter.name, [0], 4, image_name=img_ult.name)["ok"])
            r_lm = self.api.apply_trim_sync(long_miter.name, image_name=img_ult.name, remainder_mode="STRICT_CROP")
            self.assertTrue(r_lm["ok"] and len(long_miter.data.polygons) == 2, r_lm)
            self.assertTrue(all(len(p.vertices) == 4 for p in long_miter.data.polygons))
            cut_xs = [v.co.x for v in long_miter.data.vertices if 1.0 < v.co.x < 4.5]
            self.assertEqual(len(cut_xs), 2, cut_xs)
            for cx in cut_xs:
                self.assertAlmostEqual(cx, 4.0, places=4)
            self.assertTrue(self.api.check_trim_health(long_miter.name, image_name=img_ult.name)["healthy"])

            # 3) Core 2: 90° wall corner continuous UV wrapping (3.2m + 2.8m around a 90° vertical edge on 4.0m period)
            corner_wall = _make_mesh_obj(
                "V068Corner90",
                [(0, 0, 0), (3.2, 0, 0), (3.2, 2.8, 0), (0, 0, 1.0), (3.2, 0, 1.0), (3.2, 2.8, 1.0)],
                [(0, 1, 4, 3), (1, 2, 5, 4)],
            )
            self.assertTrue(self.api.assign_faces_region(corner_wall.name, [0, 1], 1, image_name=img_ult.name)["ok"])
            r_c90 = self.api.apply_trim_sync(corner_wall.name, image_name=img_ult.name, remainder_mode="STRICT_CROP")
            self.assertTrue(r_c90["ok"] and len(corner_wall.data.polygons) == 3, r_c90)  # cut at 0.8m past corner!
            uv_c90 = corner_wall.data.uv_layers.active.data
            # Verify the 3 quads cover [0, 0.8], [0.8, 1.0], and [0, 0.5] seamlessly across the 90° corner!
            u_ranges = sorted(
                (
                    round(min(uv_c90[li].uv.x for li in p.loop_indices), 3),
                    round(max(uv_c90[li].uv.x for li in p.loop_indices), 3),
                )
                for p in corner_wall.data.polygons
            )
            self.assertEqual(u_ranges, [(0.0, 0.5), (0.0, 0.8), (0.8, 1.0)], u_ranges)
            self.assertTrue(self.api.check_trim_health(corner_wall.name, image_name=img_ult.name)["healthy"])

            # 4) Core 2: Closed 16-sided 360° stone cylinder (circumference 4.0m = 16 x 0.25m, height 0.5m)
            #    Wraps 1 seamless 4m cycle with 0 cuts and 100% healthy texel density!
            n_seg = 16
            rad = 0.25 / (2.0 * math.sin(math.pi / n_seg))  # exact 0.25m chord length per facet -> 4.0m total!
            c_verts = []
            for z in (0.0, 0.5):
                for i in range(n_seg):
                    ang = 2.0 * math.pi * i / n_seg
                    c_verts.append((rad * math.cos(ang), rad * math.sin(ang), z))
            c_faces = [(i, (i + 1) % n_seg, n_seg + (i + 1) % n_seg, n_seg + i) for i in range(n_seg)]
            cyl16 = _make_mesh_obj("V068Cyl16", c_verts, c_faces)
            self.assertTrue(self.api.assign_faces_region(cyl16.name, list(range(n_seg)), 2, image_name=img_ult.name)["ok"])
            r_cyl = self.api.apply_trim_sync(cyl16.name, image_name=img_ult.name, remainder_mode="FIT_NEAREST")
            self.assertTrue(r_cyl["ok"] and r_cyl["new_cut_edges"] == 0, r_cyl)
            self.assertEqual(len(cyl16.data.polygons), n_seg)
            uv_cyl = cyl16.data.uv_layers.active.data
            spans_cyl = sorted(
                (
                    round(min(uv_cyl[li].uv.x for li in p.loop_indices), 4),
                    round(max(uv_cyl[li].uv.x for li in p.loop_indices), 4),
                )
                for p in cyl16.data.polygons
            )
            self.assertEqual(len(spans_cyl), n_seg)
            self.assertAlmostEqual(spans_cyl[0][0], 0.0, places=3)
            self.assertAlmostEqual(spans_cyl[-1][1], 1.0, places=3)
            for i, (ua, ub) in enumerate(spans_cyl):
                self.assertAlmostEqual(ub - ua, 1.0 / n_seg, places=3)
            self.assertTrue(self.api.check_trim_health(cyl16.name, image_name=img_ult.name)["healthy"])

            # 10-sided closed cylinder (5.6m perimeter on 2.0m period -> 3 seamless cycles, 7.1% closure, interior cuts!)
            n10 = 10
            rad10 = 0.56 / (2.0 * math.sin(math.pi / n10))
            c10_verts = []
            for z in (0.0, 0.5):
                for i in range(n10):
                    ang = 2.0 * math.pi * i / n10
                    c10_verts.append((rad10 * math.cos(ang), rad10 * math.sin(ang), z))
            c10_faces = [(i, (i + 1) % n10, n10 + (i + 1) % n10, n10 + i) for i in range(n10)]
            cyl10 = _make_mesh_obj("V068Cyl10", c10_verts, c10_faces)
            self.assertTrue(self.api.assign_faces_region(cyl10.name, list(range(n10)), 1, image_name=img_cyl.name)["ok"])
            r_c10 = self.api.apply_trim_sync(cyl10.name, image_name=img_cyl.name, remainder_mode="FIT_NEAREST")
            self.assertTrue(r_c10["ok"] and r_c10["new_cut_edges"] > 0, r_c10)
            self.assertTrue(all(len(p.vertices) == 4 for p in cyl10.data.polygons))
            h_c10 = self.api.check_trim_health(cyl10.name, image_name=img_cyl.name)
            self.assertTrue(h_c10["healthy"], h_c10)

            # 5) Core 2: 3-segment curved arch crossing |n.z| >= 0.85 auto-aligns unrotated top/diagonal faces!
            arch = _make_mesh_obj(
                "V068ArchBend",
                [
                    (0, 0, 0), (0, 0.25, 0),
                    (0, 0, 1.0), (0, 0.25, 1.0),
                    (0.7071, 0, 1.7071), (0.7071, 0.25, 1.7071),
                    (1.7071, 0, 1.7071), (1.7071, 0.25, 1.7071),
                ],
                [
                    (0, 2, 3, 1),  # vertical along +Z
                    (2, 4, 5, 3),  # 45° diagonal
                    (4, 6, 7, 5),  # horizontal along +X (normal = +Z -> default frame would jump!)
                ],
            )
            self.assertTrue(self.api.assign_faces_region(arch.name, [0], 4, image_name=img_ult.name, orient=1)["ok"])
            self.assertTrue(self.api.assign_faces_region(arch.name, [1, 2], 4, image_name=img_ult.name)["ok"])
            r_arch = self.api.apply_trim_sync(arch.name, image_name=img_ult.name, remainder_mode="STRICT_CROP")
            self.assertTrue(r_arch["ok"] and r_arch["new_cut_edges"] == 0, r_arch)
            uv_a = arch.data.uv_layers.active.data
            arch_ranges = sorted(
                (
                    round(min(uv_a[li].uv.x for li in p.loop_indices), 3),
                    round(max(uv_a[li].uv.x for li in p.loop_indices), 3),
                )
                for p in arch.data.polygons
            )
            # Total length 3.0m on 4.0m period -> continuous [0.0, 0.25], [0.25, 0.50], [0.50, 0.75]!
            self.assertEqual(arch_ranges, [(0.0, 0.25), (0.25, 0.5), (0.5, 0.75)], arch_ranges)
            self.assertTrue(self.api.check_trim_health(arch.name, image_name=img_ult.name)["healthy"])
        finally:
            props.auto_resize_single = False
            props.auto_resize_continuous = False

    def test_v069_miter_redline_cut_door_window_bevel_and_transforms(self):
        """0.6.9: Option A inner-corner red-line miter slicing + door/window frame generator + Trim bevel + snap rotate/mirror."""
        import bmesh
        import math
        from trim_sheet_studio.schema.presets import get_preset_layout
        from trim_sheet_studio.core import layout_service as service

        props = bpy.context.scene.tss_settings
        ult_lay = get_preset_layout("ULTIMATE_TRIM")
        img_ult = service.generate_blockout_image(ult_lay, image_name="V069Ultimate")["image"]
        props.active_image = img_ult
        props.active_region_id = 4  # 0.25m TILE_U strip (4.0m period)

        # 1) Image 3 exact reproduction: 45-deg miter L-corner where 4.0m cycle boundary lands inside [3.8, 4.3] diagonal!
        l_corner = _make_mesh_obj(
            "V069MiterRedLine",
            [
                (0.0, 0.0, 0.0),   # 0: top-bar BL
                (3.8, 0.0, 0.0),   # 1: inner corner (Image 3 red line x=3.8!)
                (4.3, 0.5, 0.0),   # 2: outer top-right corner
                (0.0, 0.5, 0.0),   # 3: top-bar TL
                (3.8, -1.5, 0.0),  # 4: right vertical bar inner bottom
                (4.3, -1.5, 0.0),  # 5: right vertical bar outer bottom
            ],
            [
                (0, 1, 2, 3),  # horizontal trapezoid: top 4.3m, bottom 3.8m, 45° diagonal (1, 2)
                (4, 5, 2, 1),  # welded vertical trapezoid sharing exact 45° diagonal edge (1, 2)
            ],
        )
        self.assertTrue(self.api.assign_faces_region(l_corner.name, [0], 3, image_name=img_ult.name)["ok"])
        self.assertTrue(self.api.assign_faces_region(l_corner.name, [1], 3, image_name=img_ult.name, orient=1)["ok"])

        # Sync #1: period 4.0m lands in (3.8, 4.3) -> MUST NOT crash and MUST cut at exact red line x=3.8!
        r_red = self.api.apply_trim_sync(
            l_corner.name, image_name=img_ult.name, remainder_mode="STRICT_CROP", keep_uv_in_01=True
        )
        self.assertTrue(r_red["ok"] and r_red["new_cut_edges"] == 1, r_red)
        # Expect 3 faces: left pure rectangle (4 verts), right 45° corner tri (3 verts), untouched vertical quad (4 verts)
        vert_counts = sorted(len(p.vertices) for p in l_corner.data.polygons)
        self.assertEqual(vert_counts, [3, 4, 4], vert_counts)
        # 45° diagonal edge (3.8, 0) -> (4.3, 0.5) must stay 100% unsplit (no intermediate vertex on diagonal!)
        diag_verts = [
            v for v in l_corner.data.vertices
            if 3.8 + 1e-3 < v.co.x < 4.3 - 1e-3 and abs((v.co.x - 3.8) - v.co.y) < 1e-3
        ]
        self.assertEqual(diag_verts, [], "45° diagonal edge must NOT be split!")
        # Exact cut vertex at (3.8, 0.5, 0.0) on top edge
        self.assertTrue(
            any(abs(v.co.x - 3.8) < 1e-4 and abs(v.co.y - 0.5) < 1e-4 for v in l_corner.data.vertices)
        )
        h_red = self.api.check_trim_health(l_corner.name, image_name=img_ult.name)
        self.assertTrue(h_red["healthy"], h_red)

        # Re-sync #2 after extending outer bar to 5.0m (inner 4.5m): autocut tri dissolves back to quad & cuts at x=4.0!
        for v in l_corner.data.vertices:
            if v.co.x > 1.0:
                v.co.x += 0.7
        l_corner.data.update()
        r_ext = self.api.apply_trim_sync(
            l_corner.name, image_name=img_ult.name, remainder_mode="STRICT_CROP", keep_uv_in_01=True
        )
        self.assertTrue(r_ext["ok"] and r_ext["new_cut_edges"] == 1, r_ext)
        self.assertEqual(sorted(len(p.vertices) for p in l_corner.data.polygons), [4, 4, 4])
        self.assertTrue(self.api.check_trim_health(l_corner.name, image_name=img_ult.name)["healthy"])

        # Re-sync back to 4.3m/3.8m and test clear_autocuts cleanly restores original 2-quad L-corner!
        for v in l_corner.data.vertices:
            if v.co.x > 1.0:
                v.co.x -= 0.7
        l_corner.data.update()
        self.assertTrue(
            self.api.apply_trim_sync(
                l_corner.name, image_name=img_ult.name, remainder_mode="STRICT_CROP", keep_uv_in_01=True
            )["ok"]
        )
        self.assertEqual(sorted(len(p.vertices) for p in l_corner.data.polygons), [3, 4, 4])
        r_clr = self.api.clear_autocuts(l_corner.name)
        self.assertTrue(r_clr["ok"] and r_clr["dissolved_edges"] == 1, r_clr)
        self.assertEqual(sorted(len(p.vertices) for p in l_corner.data.polygons), [4, 4])

        # Left miter with anchor="END": top [0, 4.3], bottom [0.5, 4.3] -> snaps cleanly to x=0.5!
        left_m = _make_mesh_obj(
            "V069LeftMiterRedLine",
            [(0.5, 0.0, 0.0), (4.3, 0.0, 0.0), (4.3, 0.5, 0.0), (0.0, 0.5, 0.0)],
            [(0, 1, 2, 3)],
        )
        self.assertTrue(self.api.assign_faces_region(left_m.name, [0], 3, image_name=img_ult.name)["ok"])
        r_lm = self.api.apply_trim_sync(
            left_m.name, image_name=img_ult.name, remainder_mode="STRICT_CROP", anchor_mode="END", keep_uv_in_01=True
        )
        self.assertTrue(r_lm["ok"] and r_lm["new_cut_edges"] == 1, r_lm)
        self.assertEqual(sorted(len(p.vertices) for p in left_m.data.polygons), [3, 4])
        self.assertTrue(self.api.check_trim_health(left_m.name, image_name=img_ult.name)["healthy"])

        # 2) Orthogonal Door & Window Frame Generator (BUTT_JOINT & MITER_45)
        bpy.context.scene.cursor.location = (2.0, -1.0, 0.0)
        res_door = bpy.ops.tss.create_trim_frame(
            frame_type="DOOR_3",
            corner_style="BUTT_JOINT",
            width_m=1.2,
            height_m=2.2,
            depth_m=0.25,
            snap_bar_width=True,
            pivot="BOTTOM_LEFT",
            region_id=4,
        )
        self.assertEqual(res_door, {"FINISHED"})
        door = bpy.context.active_object
        self.assertTrue(door is not None and door.type == "MESH")
        self.assertEqual(tuple(round(c, 3) for c in door.location), (2.0, -1.0, 0.0))
        self.assertTrue(all(len(p.vertices) == 4 for p in door.data.polygons))
        self.assertAlmostEqual(min(v.co.x for v in door.data.vertices), 0.0, places=5)
        self.assertAlmostEqual(min(v.co.z for v in door.data.vertices), 0.0, places=5)
        self.assertTrue(len(door.data.materials) >= 1)
        h_door = self.api.check_trim_health(door.name, image_name=img_ult.name)
        self.assertTrue(h_door["healthy"], h_door)

        res_win = bpy.ops.tss.create_trim_frame(
            frame_type="WINDOW_4",
            corner_style="BUTT_JOINT",
            width_m=1.6,
            height_m=1.8,
            depth_m=0.25,
            snap_bar_width=True,
            mullion_v=1,
            mullion_h=1,
            pivot="BOTTOM_CENTER",
            region_id=4,
        )
        self.assertEqual(res_win, {"FINISHED"})
        win = bpy.context.active_object
        self.assertTrue(all(len(p.vertices) == 4 for p in win.data.polygons))
        self.assertAlmostEqual(min(v.co.x for v in win.data.vertices), -0.8, places=5)
        self.assertAlmostEqual(max(v.co.x for v in win.data.vertices), 0.8, places=5)
        h_win = self.api.check_trim_health(win.name, image_name=img_ult.name)
        self.assertTrue(h_win["healthy"], h_win)

        res_miter = bpy.ops.tss.create_trim_frame(
            frame_type="WINDOW_4",
            corner_style="MITER_45",
            width_m=1.5,
            height_m=1.5,
            depth_m=0.25,
            snap_bar_width=True,
            region_id=4,
        )
        self.assertEqual(res_miter, {"FINISHED"})
        win_m = bpy.context.active_object
        self.assertGreaterEqual(len(win_m.data.polygons), 16)
        self.assertTrue(all(len(p.vertices) == 4 for p in win_m.data.polygons))
        self.assertTrue(self.api.check_trim_health(win_m.name, image_name=img_ult.name)["healthy"])

        # 3) Trim Bevel in Edit Mode: preserves adjacent wall region #1, assigns new 0.25m bevel strip to region #5
        cube = _make_mesh_obj(
            "V069BevelWall",
            [
                (0, 0, 0), (2, 0, 0), (2, 2, 0), (0, 2, 0),
                (0, 0, 1), (2, 0, 1), (2, 2, 1), (0, 2, 1),
            ],
            [
                (0, 1, 5, 4), (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7),
                (4, 5, 6, 7), (3, 2, 1, 0),
            ],
        )
        self.assertTrue(self.api.assign_faces_region(cube.name, list(range(6)), 1, image_name=img_ult.name)["ok"])
        self.assertTrue(self.api.apply_trim_sync(cube.name, image_name=img_ult.name)["ok"])
        bpy.context.view_layer.objects.active = cube
        # Guard in Object Mode must cancel cleanly
        self.assertEqual(bpy.ops.tss.trim_bevel(snap_to_region_width=True, region_id=5), {"CANCELLED"})

        bpy.ops.object.mode_set(mode="EDIT")
        bm_e = bmesh.from_edit_mesh(cube.data)
        for v in bm_e.verts:
            v.select = False
        for f in bm_e.faces:
            f.select = False
        for e in bm_e.edges:
            e.select = abs(e.verts[0].co.x - e.verts[1].co.x) < 1e-4 and abs(e.verts[0].co.y - e.verts[1].co.y) < 1e-4
        bmesh.update_edit_mesh(cube.data)
        self.assertEqual(
            bpy.ops.tss.trim_bevel(snap_to_region_width=True, segments=1, region_id=5), {"FINISHED"}
        )
        bpy.ops.object.mode_set(mode="OBJECT")
        rids = [d.value for d in cube.data.attributes["tss_region_id"].data]
        self.assertEqual(rids.count(5), 4, rids)  # 4 vertical 45° bevel strips got region #5
        self.assertEqual(rids.count(1), 6, rids)  # all 6 original faces preserved region #1!
        h_bev = self.api.check_trim_health(cube.name, image_name=img_ult.name)
        self.assertTrue(h_bev["healthy"], h_bev)

        # 4) Pivot-Safe Snap Rotate & Positive-Scale Safe Mirror
        bpy.context.view_layer.objects.active = door
        loc_before = tuple(door.location)
        self.assertEqual(bpy.ops.tss.snap_rotate(axis="Z", angle_deg=90.0), {"FINISHED"})
        self.assertEqual(tuple(door.location), loc_before)
        self.assertAlmostEqual(math.degrees(door.rotation_euler.z), 90.0, places=4)
        self.assertEqual(bpy.ops.tss.snap_rotate(axis="Z", angle_deg=-45.0), {"FINISHED"})
        self.assertAlmostEqual(math.degrees(door.rotation_euler.z), 45.0, places=4)

        self.assertEqual(bpy.ops.tss.mirror_trim(axis="X"), {"FINISHED"})
        self.assertEqual(tuple(round(s, 4) for s in door.scale), (1.0, 1.0, 1.0))
        # Mirrored X coords span [-1.2, 0.0], normals remain strictly outward (signed volume > 0), health stays True!
        self.assertAlmostEqual(min(v.co.x for v in door.data.vertices), -1.2, places=5)
        self.assertAlmostEqual(max(v.co.x for v in door.data.vertices), 0.0, places=5)
        bm_chk = bmesh.new()
        bm_chk.from_mesh(door.data)
        self.assertGreater(bm_chk.calc_volume(signed=True), 0.2)
        bm_chk.free()
        self.assertTrue(self.api.check_trim_health(door.name, image_name=img_ult.name)["healthy"])

    # --- 0.6.10 Hardening & P0 Zero-Out Suite (focused per-feature regression tests) ---

    def test_v0610_exact_face_selection_no_14_to_42_explosion(self):
        """0.6.10 P0: tss.select_issues and select_faces_by_region never leak 14 opposite side faces to all 42 bar faces."""
        import bmesh
        from trim_sheet_studio.schema.presets import get_preset_layout
        from trim_sheet_studio.core import layout_service as service
        from trim_sheet_studio.core.region_assign import select_faces_by_region

        props = bpy.context.scene.tss_settings
        img = service.generate_blockout_image(get_preset_layout("ULTIMATE_TRIM"), image_name="V0610Sel")["image"]
        props.active_image = img
        props.active_region_id = 4  # 0.25m strip

        # Shallow 1.6x1.8m window with depth=0.125m -> 42 total faces, exactly 14 narrow depth-side density issues
        self.assertEqual(
            bpy.ops.tss.create_trim_frame(
                frame_type="WINDOW_4",
                corner_style="BUTT_JOINT",
                width_m=1.6,
                height_m=1.8,
                depth_m=0.125,
                snap_bar_width=True,
                mullion_v=1,
                mullion_h=1,
                pivot="BOTTOM_CENTER",
                region_id=4,
            ),
            {"FINISHED"},
        )
        win = bpy.context.active_object
        self.assertEqual(len(win.data.polygons), 42)
        h0 = self.api.check_trim_health(win.name, image_name=img.name)
        expected_issues = sorted(h0["issue_face_indices"])
        self.assertEqual(len(expected_issues), 14, h0)

        # Must select EXACTLY those 14 faces regardless of starting in VERTEX, EDGE, or FACE select mode!
        bpy.ops.object.mode_set(mode="EDIT")
        for start_mode in ((True, False, False), (False, True, False), (False, False, True)):
            bpy.context.tool_settings.mesh_select_mode = start_mode
            bpy.ops.mesh.select_all(action="SELECT")
            self.assertEqual(bpy.ops.tss.select_issues(), {"FINISHED"})
            bm = bmesh.from_edit_mesh(win.data)
            actual = [i for i, f in enumerate(bm.faces) if f.select]
            self.assertEqual(actual, expected_issues, f"Selection leaked from start_mode={start_mode}: {len(actual)}")

        # Reassigning selected 14 faces to #6 (0.125m strip) must ONLY touch those 14 faces and bring issues to 0!
        self.assertEqual(bpy.ops.tss.assign_region(region_id=6), {"FINISHED"})
        self.assertEqual(bpy.ops.tss.apply_trim_sync(selected_only=False), {"FINISHED"})
        bpy.ops.object.mode_set(mode="OBJECT")
        rids = [d.value for d in win.data.attributes["tss_region_id"].data]
        self.assertEqual(rids.count(6), 14, rids)
        self.assertEqual(rids.count(4), 28, rids)
        self.assertTrue(self.api.check_trim_health(win.name, image_name=img.name)["healthy"])

        # select_faces_by_region on #6 must also select EXACTLY 14 faces (not 42!)
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.context.tool_settings.mesh_select_mode = (True, False, False)
        sel_r = select_faces_by_region(win, 6)
        self.assertTrue(sel_r["ok"] and not sel_r["mismatch"], sel_r)
        self.assertEqual(sel_r["selected_faces"], 14, sel_r)
        # Hidden face reporting: hide 1 face of #6 -> selected_faces == 13, hidden_faces == 1, mismatch == True
        bm = bmesh.from_edit_mesh(win.data)
        bm.faces.ensure_lookup_table()
        bm.faces[expected_issues[0]].hide_set(True)
        bmesh.update_edit_mesh(win.data)
        sel_hid = select_faces_by_region(win, 6)
        self.assertEqual(sel_hid["selected_faces"], 13, sel_hid)
        self.assertEqual(sel_hid["hidden_faces"], 1, sel_hid)
        self.assertTrue(sel_hid["mismatch"])
        bpy.ops.object.mode_set(mode="OBJECT")

    def test_v0610_five_scale_metric_bevel_and_cm_scene(self):
        """0.6.10 P0: World-space metric bevel matches exact 250mm across non-uniform scales, cm scene, singular guard, and clamp warning."""
        import bmesh
        from trim_sheet_studio.schema.presets import get_preset_layout
        from trim_sheet_studio.core import layout_service as service
        from trim_sheet_studio.core.trim_modeling import bevel_trim_edges

        scene = bpy.context.scene
        props = scene.tss_settings
        img = service.generate_blockout_image(get_preset_layout("ULTIMATE_TRIM"), image_name="V0610Bevel")["image"]
        props.active_image = img
        layout = service.get_layout(img)

        def _run_box_bevel(scale, units, box_xy=2.0, box_z=1.0, target_rid=5):
            scene.unit_settings.system = "METRIC"
            scene.unit_settings.scale_length = units
            sx, sy, sz = scale
            lx, ly, lz = box_xy / (units * sx), box_xy / (units * sy), box_z / (units * sz)
            obj = _make_mesh_obj(
                f"Box_{sx}_{sy}_{sz}_{units}",
                [
                    (0, 0, 0), (lx, 0, 0), (lx, ly, 0), (0, ly, 0),
                    (0, 0, lz), (lx, 0, lz), (lx, ly, lz), (0, ly, lz),
                ],
                [
                    (0, 1, 5, 4), (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7),
                    (4, 5, 6, 7), (3, 2, 1, 0),
                ],
            )
            obj.scale = scale
            bpy.context.view_layer.update()
            self.assertTrue(self.api.assign_faces_region(obj.name, list(range(6)), 1, image_name=img.name)["ok"])
            bpy.ops.object.mode_set(mode="EDIT")
            try:
                bm = bmesh.from_edit_mesh(obj.data)
                for f in bm.faces:
                    f.select = False
                for v in bm.verts:
                    v.select = False
                for e in bm.edges:
                    e.select = abs(e.verts[0].co.z - e.verts[1].co.z) > 0.5 * lz
                bmesh.update_edit_mesh(obj.data)
                res = bevel_trim_edges(obj, layout, region_id=target_rid, segments=1, image=img)
            finally:
                bpy.ops.object.mode_set(mode="OBJECT")
            widths = []
            rids = [d.value for d in obj.data.attributes["tss_region_id"].data]
            for f, rid in zip(obj.data.polygons, rids):
                if rid != target_rid:
                    continue
                pts = [obj.matrix_world @ obj.data.vertices[i].co for i in f.vertices]
                for a, b in zip(pts, pts[1:] + pts[:1]):
                    if abs(a.z - b.z) < 1e-5:
                        widths.append((a - b).length * units)
            return obj, res, widths

        try:
            # All 5 scale groups from Field Notes 05 + (1,1,4) + cm unit_scale=0.01: error <= 0.1 mm!
            for scale, units in (
                ((1, 1, 1), 1.0),
                ((1, 1, 2), 1.0),
                ((2, 1, 1), 1.0),
                ((1, 1, 3), 1.0),
                ((1, 1, 4), 1.0),
                ((2, 2, 2), 1.0),
                ((1, 1, 1), 0.01),
            ):
                obj, res, widths = _run_box_bevel(scale, units)
                self.assertTrue(res["ok"] and not res["clamped"], (scale, units, res))
                self.assertEqual(len(widths), 8, (scale, units, widths))  # 4 bevel faces * 2 horizontal cross edges
                for w in widths:
                    self.assertLessEqual(abs(w - 0.25), 1e-4, f"scale={scale} units={units} width={w}")
                self.assertTrue(self.api.check_trim_health(obj.name, image_name=img.name)["healthy"])
                # Bevel faces must receive valid non-zero tss_zone
                zones = [
                    z.value
                    for z, r in zip(obj.data.attributes["tss_zone"].data, obj.data.attributes["tss_region_id"].data)
                    if r.value == 5
                ]
                self.assertTrue(all(z > 0 for z in zones), zones)

            # Oversized bevel (0.25m on 0.20m box) would collapse adjacent walls -> cleanly rejected with 0 mesh mutation!
            small_box, res_clamp, _ws = _run_box_bevel((1, 1, 1), 1.0, box_xy=0.20, box_z=1.0, target_rid=5)
            self.assertFalse(res_clamp["ok"], res_clamp)
            self.assertIn("退化为零面积", res_clamp["error"])
            self.assertEqual(len(small_box.data.polygons), 6)

            # Singular zero-scale matrix rejected cleanly with zero mutation
            sing = _make_mesh_obj("SingularBox", [(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)], [(0, 1, 2, 3)])
            sing.scale = (1.0, 0.0, 1.0)
            bpy.context.view_layer.update()
            bpy.ops.object.mode_set(mode="EDIT")
            res_sing = bevel_trim_edges(sing, layout, region_id=5, image=img)
            bpy.ops.object.mode_set(mode="OBJECT")
            self.assertFalse(res_sing["ok"])
            self.assertEqual(len(sing.data.polygons), 1)
        finally:
            scene.unit_settings.scale_length = 1.0

    def test_v0610_shallow_frame_side_region_and_atomicity(self):
        """0.6.10: Optional side_region_id fixes shallow window depth sides (BUTT_JOINT & MITER_45), honors unit_scale, creates named UV, and rejects invalid region_id atomically."""
        from trim_sheet_studio.schema.presets import get_preset_layout
        from trim_sheet_studio.core import layout_service as service
        from trim_sheet_studio.core.trim_modeling import create_trim_frame_object

        scene = bpy.context.scene
        props = scene.tss_settings
        img = service.generate_blockout_image(get_preset_layout("ULTIMATE_TRIM"), image_name="V0610Frame")["image"]
        props.active_image = img
        layout = service.get_layout(img)

        # 1) Shallow 0.125m windows with main=#4 (0.25m) + side=#6 (0.125m): 0 density issues on BOTH BUTT_JOINT & MITER_45!
        # Note: MITER_45 outer (6.8m) & inner (4.8m) welded reveal loops legitimately add 2 Follow Strip 4m cuts -> 16 side faces.
        for cs, exp_faces, exp_side in (("BUTT_JOINT", 42, 14), ("MITER_45", 38, 16)):
            r = create_trim_frame_object(
                bpy.context,
                layout,
                region_id=4,
                side_region_id=6,
                image=img,
                frame_type="WINDOW_4",
                corner_style=cs,
                width_m=1.6,
                height_m=1.8,
                depth_m=0.125,
                snap_bar_width=True,
                mullion_v=1,
                mullion_h=1,
                pivot="BOTTOM_CENTER",
            )
            self.assertTrue(r["ok"], r)
            obj = r["object"]
            self.assertEqual(len(obj.data.polygons), exp_faces, (cs, len(obj.data.polygons)))
            rids = [d.value for d in obj.data.attributes["tss_region_id"].data]
            self.assertEqual(rids.count(6), exp_side, (cs, rids))
            zones = [d.value for d in obj.data.attributes["tss_zone"].data]
            self.assertTrue(all(z > 0 for z in zones), (cs, zones))
            self.assertTrue(self.api.check_trim_health(obj.name, image_name=img.name)["healthy"])

        # 2) Explicit invalid region_id=999 rejected without creating orphan objects or exiting Edit Mode!
        carrier = _make_mesh_obj("EditCarrier", [(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)], [(0, 1, 2, 3)])
        bpy.ops.object.mode_set(mode="EDIT")
        objs_before = set(bpy.data.objects.keys())
        meshes_before = set(bpy.data.meshes.keys())
        bad_r = create_trim_frame_object(bpy.context, layout, region_id=999, image=img)
        self.assertFalse(bad_r["ok"])
        self.assertEqual(set(bpy.data.objects.keys()), objs_before)
        self.assertEqual(set(bpy.data.meshes.keys()), meshes_before)
        self.assertEqual(carrier.mode, "EDIT")
        bpy.ops.object.mode_set(mode="OBJECT")

        # 3) Named uv_layer_name on brand-new frame creates the UV layer & binds material UV node cleanly
        r_uv = create_trim_frame_object(bpy.context, layout, region_id=4, image=img, uv_layer_name="TrimUV")
        self.assertTrue(r_uv["ok"], r_uv)
        self.assertIn("TrimUV", r_uv["object"].data.uv_layers.keys())
        self.assertTrue(self.api.check_trim_health(r_uv["object"].name, image_name=img.name, uv_layer="TrimUV")["healthy"])

        # 4) Centimeter scene (unit_scale=0.01): generated 1.2m x 2.2m frame has exact 1.2m x 2.2m world physical extent!
        try:
            scene.unit_settings.system = "METRIC"
            scene.unit_settings.scale_length = 0.01
            r_cm = create_trim_frame_object(bpy.context, layout, region_id=4, image=img, width_m=1.2, height_m=2.2)
            self.assertTrue(r_cm["ok"], r_cm)
            obj_cm = r_cm["object"]
            xs = [v.co.x * 0.01 for v in obj_cm.data.vertices]
            zs = [v.co.z * 0.01 for v in obj_cm.data.vertices]
            self.assertAlmostEqual(max(xs) - min(xs), 1.2, places=4)
            self.assertAlmostEqual(max(zs) - min(zs), 2.2, places=4)
            self.assertTrue(self.api.check_trim_health(obj_cm.name, image_name=img.name)["healthy"])
        finally:
            scene.unit_settings.scale_length = 1.0

    def test_v0610_miter_window_matrix_and_scope_aware_caps(self):
        """0.6.10: 4-sided MITER_45 windows across boundary widths/heights/anchors, scope-aware corner caps, and triangle density/shear health."""
        from trim_sheet_studio.schema.presets import get_preset_layout
        from trim_sheet_studio.core import layout_service as service
        from trim_sheet_studio.core.trim_modeling import create_trim_frame_object

        props = bpy.context.scene.tss_settings
        img = service.generate_blockout_image(get_preset_layout("ULTIMATE_TRIM"), image_name="V0610Miter")["image"]
        props.active_image = img
        layout = service.get_layout(img)

        # 1) 4-sided MITER_45 window matrix (including 4.10m width, 4.10m height, and START/CENTER/END anchors!)
        for w, h, anc in (
            (3.99, 2.2, "START"),
            (4.00, 2.2, "START"),
            (4.01, 2.2, "START"),
            (4.10, 2.2, "START"),
            (4.10, 2.2, "CENTER"),
            (4.10, 2.2, "END"),
            (4.25, 2.2, "START"),
            (4.60, 2.2, "CENTER"),
            (8.10, 2.2, "START"),
            (2.2, 4.10, "START"),
        ):
            r = create_trim_frame_object(
                bpy.context,
                layout,
                region_id=4,
                image=img,
                frame_type="WINDOW_4",
                corner_style="MITER_45",
                width_m=w,
                height_m=h,
                depth_m=0.25,
                anchor_mode=anc,
            )
            self.assertTrue(r["ok"], (w, h, anc, r))
            hlth = self.api.check_trim_health(r["object"].name, image_name=img.name)
            self.assertTrue(hlth["healthy"], (w, h, anc, hlth))

        # 2) Scope-aware corner caps: partial sync, partial clear_autocuts, batch rule publish, and triangle density detection
        l_obj = _make_mesh_obj(
            "V0610CornerL",
            [(0, 0, 0), (3.8, 0, 0), (4.3, 0.5, 0), (0, 0.5, 0), (3.8, -1.5, 0), (4.3, -1.5, 0)],
            [(0, 1, 2, 3), (4, 5, 2, 1)],
        )
        self.assertTrue(self.api.assign_faces_region(l_obj.name, [0], 3, image_name=img.name)["ok"])
        self.assertTrue(self.api.assign_faces_region(l_obj.name, [1], 3, image_name=img.name, orient=1)["ok"])
        self.assertTrue(self.api.apply_trim_sync(l_obj.name, image_name=img.name, remainder_mode="STRICT_CROP")["ok"])

        vert_idx = [f.index for f in l_obj.data.polygons if f.center.y < 0]
        self.assertTrue(self.api.apply_trim_sync(l_obj.name, vert_idx, image_name=img.name, remainder_mode="STRICT_CROP")["ok"])
        self.assertTrue(self.api.clear_autocuts(l_obj.name, vert_idx)["ok"])
        # Batch set_region_rules preview must include CornerL without skipping it!
        r_pub = self.api.set_region_rules(3, {"crop": "STRICT_CROP", "repeat": "MIRROR"}, img.name, preview=True)
        self.assertTrue(r_pub["ok"] and not r_pub["skipped"] and l_obj.name in r_pub["updated"], r_pub)

        # Shrinking 3-vert corner cap UV to 10% must be caught by health checker!
        tri = next(f for f in l_obj.data.polygons if len(f.vertices) == 3)
        uv_l = l_obj.data.uv_layers.active
        pts = [uv_l.data[i].uv.copy() for i in tri.loop_indices]
        for i, pt in zip(tri.loop_indices, pts):
            uv_l.data[i].uv = pts[0] + 0.1 * (pt - pts[0])
        h_tri = self.api.check_trim_health(l_obj.name, image_name=img.name)
        self.assertFalse(h_tri["healthy"])
        self.assertIn(tri.index, h_tri["issue_face_indices"])
        self.assertIn(tri.index, h_tri["density_errors"])

    def test_v0610_lightmap_rigid_rotate_preview_import_and_perf(self):
        """0.6.10: Lightmap UV protection, atomic mirror failure, rigid 90deg rotate, default frame update, green preview parity, strict JSON/sidecar import, and O(N) Follow Strip."""
        import json
        import tempfile
        import time
        from pathlib import Path
        from trim_sheet_studio.schema.presets import get_preset_layout
        from trim_sheet_studio.core import layout_service as service, policy
        from trim_sheet_studio.viewport import batch_cache

        props = bpy.context.scene.tss_settings
        img = service.generate_blockout_image(get_preset_layout("ULTIMATE_TRIM"), image_name="V0610Safety")["image"]
        props.active_image = img
        props.active_region_id = 4

        # 1) Lightmap UV protection + corner cap U-scale preservation on mirror
        l_obj = _make_mesh_obj(
            "V0610LightmapL",
            [(0, 0, 0), (3.8, 0, 0), (4.3, 0.5, 0), (0, 0.5, 0), (3.8, -1.5, 0), (4.3, -1.5, 0)],
            [(0, 1, 2, 3), (4, 5, 2, 1)],
        )
        self.assertTrue(self.api.assign_faces_region(l_obj.name, [0], 3, image_name=img.name)["ok"])
        self.assertTrue(self.api.assign_faces_region(l_obj.name, [1], 3, image_name=img.name, orient=1)["ok"])
        self.assertTrue(self.api.apply_trim_sync(l_obj.name, image_name=img.name, remainder_mode="STRICT_CROP")["ok"])
        lm = l_obj.data.uv_layers.new(name="Lightmap")
        for i, item in enumerate(lm.data):
            item.uv = (0.02 + i * 0.003, 0.01 + (i % 3) * 0.01)
        l_obj.data.uv_layers.active = lm
        lm_before = sorted(tuple(round(x, 6) for x in p.uv) for p in l_obj.data.uv_layers["Lightmap"].data)
        keys_before = {d.value for d in l_obj.data.attributes["tss_uv_key"].data}
        tri0 = next(f for f in l_obj.data.polygons if len(f.vertices) == 3)
        trim_uv0 = l_obj.data.uv_layers["UVMap"]
        u_before = max(trim_uv0.data[i].uv.x for i in tri0.loop_indices) - min(trim_uv0.data[i].uv.x for i in tri0.loop_indices)

        self.assertEqual(bpy.ops.tss.mirror_trim(axis="X"), {"FINISHED"})
        lm_after = sorted(tuple(round(x, 6) for x in p.uv) for p in l_obj.data.uv_layers["Lightmap"].data)
        keys_after = {d.value for d in l_obj.data.attributes["tss_uv_key"].data}
        self.assertEqual(lm_before, lm_after)
        self.assertEqual(keys_before, keys_after)
        tri1 = next(f for f in l_obj.data.polygons if len(f.vertices) == 3)
        trim_uv1 = l_obj.data.uv_layers["UVMap"]
        u_after = max(trim_uv1.data[i].uv.x for i in tri1.loop_indices) - min(trim_uv1.data[i].uv.x for i in tri1.loop_indices)
        self.assertAlmostEqual(u_before, u_after, places=4)
        self.assertTrue(self.api.apply_trim_sync(l_obj.name, list(range(len(l_obj.data.polygons))), image_name=img.name, remainder_mode="STRICT_CROP")["ok"])

        # 2) Atomic rollback when bound UV layer was renamed
        plane = _make_mesh_obj("V0610Atomic", [(0, 0, 0), (1, 0, 0), (1, 0, 0.5), (0, 0, 0.5)], [(0, 1, 2, 3)])
        plane.data.uv_layers.new(name="Trim")
        self.assertTrue(self.api.assign_faces_region(plane.name, [0], 3, image_name=img.name, uv_layer="Trim")["ok"])
        plane.data.uv_layers["Trim"].name = "Color"
        pts_before = [tuple(v.co) for v in plane.data.vertices]
        self.assertEqual(bpy.ops.tss.mirror_trim(axis="X"), {"CANCELLED"})
        self.assertEqual([tuple(v.co) for v in plane.data.vertices], pts_before)

        # 3) Rigid 90deg Y rotation + default apply_trim_sync on generated frame
        self.assertEqual(bpy.ops.tss.create_trim_frame(region_id=4), {"FINISHED"})
        df = bpy.context.active_object
        self.assertEqual(bpy.ops.tss.apply_trim_sync(), {"FINISHED"})
        self.assertTrue(self.api.check_trim_health(df.name, image_name=img.name)["healthy"])
        self.assertEqual(bpy.ops.tss.snap_rotate(axis="Y", angle_deg=90.0), {"FINISHED"})
        self.assertTrue(self.api.check_trim_health(df.name, image_name=img.name)["healthy"])
        self.assertEqual(bpy.ops.tss.apply_trim_sync(), {"FINISHED"})
        self.assertTrue(self.api.check_trim_health(df.name, image_name=img.name)["healthy"])

        # 4) Green preview parity with repeat_mode="MIRROR" & keep_uv_in_01=False
        long_p = _make_mesh_obj("V0610MirrorPrev", [(0, 0, 0), (10, 0, 0), (10, 0, 0.5), (0, 0, 0.5)], [(0, 1, 2, 3)])
        self.assertTrue(self.api.assign_faces_region(long_p.name, [0], 3, image_name=img.name)["ok"])
        props.keep_uv_in_01 = False
        props.repeat_mode = "MIRROR"
        props.remainder_mode = "STRICT_CROP"
        props.show_cut_preview = True
        batch_cache.rebuild_cache_safe(bpy.context)
        self.assertGreater(len(batch_cache.get_draw_cache()["cut_dashes"]), 0)
        props.keep_uv_in_01 = True
        props.repeat_mode = "REPEAT"

        # 5) Strict JSON import & sidecar manual lock protection
        with tempfile.TemporaryDirectory() as tmpdir:
            bad_f = Path(tmpdir) / "other.json"
            bad_f.write_text('{"project":"demo"}', encoding="utf-8")
            before_lay = service.get_layout(img)
            self.assertFalse(service.import_layout_file(str(bad_f), image=img)["ok"])
            self.assertEqual(service.get_layout(img), before_lay)

            png_f = Path(tmpdir) / "sample.png"
            img.save_render(str(png_f))
            dest = service.import_trim_sheet_image_group(str(png_f))["image"]
            old_lay = service.get_layout(dest)
            policy.apply_rules(dest, 3, {"repeat": "MIRROR"}, manual=True)
            rules_before = self.api.get_region_rules(3, dest.name)
            png_f.with_suffix(".trim.json").write_text(json.dumps(old_lay), encoding="utf-8")
            self.assertTrue(service.import_trim_sheet_image_group(str(png_f))["ok"])
            self.assertEqual(self.api.get_region_rules(3, dest.name), rules_before)

        # 6) O(N) Follow Strip linear-time check on 512-face welded strip
        n_segs = 512
        verts_s = [(i * 0.25, 0.0, 0.0) for i in range(n_segs + 1)] + [(i * 0.25, 0.0, 0.25) for i in range(n_segs + 1)]
        faces_s = [(i, i + 1, n_segs + 1 + i + 1, n_segs + 1 + i) for i in range(n_segs)]
        strip_obj = _make_mesh_obj("V0610Strip512", verts_s, faces_s)
        self.assertTrue(self.api.assign_faces_region(strip_obj.name, list(range(n_segs)), 4, image_name=img.name)["ok"])
        t0 = time.perf_counter()
        r_s = self.api.apply_trim_sync(strip_obj.name, image_name=img.name, remainder_mode="STRICT_CROP")
        elapsed = time.perf_counter() - t0
        self.assertTrue(r_s["ok"], r_s)
        self.assertLess(elapsed, 2.0, f"512-face Follow Strip too slow: {elapsed:.3f}s")

    def test_v070_strip_turn_chaining_styles_and_scales(self):
        """0.7.0: Strip turn (SQUARE_CORNER EXTEND/INSET, MITER_45, FOLD_OUT), chained edge selection, auto-slicing, and non-uniform/cm scales."""
        from trim_sheet_studio.schema.presets import get_preset_layout
        from trim_sheet_studio.core import layout_service as service

        img = bpy.data.images.new("V070Turn", width=2048, height=2048, alpha=True)
        layout = get_preset_layout("ULTIMATE_TRIM", resolution=[2048, 2048], texel_density=512.0)
        layout["image_name"] = img.name
        service.save_layout(layout, image=img)
        props = bpy.context.scene.tss_settings
        props.active_image = img
        props.active_region_id = 4

        # 1) Start with 2.0m x 0.25m flat horizontal strip in XZ plane (front normal -Y)
        def _make_strip(name, length=2.0, width=0.25):
            obj = _make_mesh_obj(
                name,
                [(0.0, 0.0, 0.0), (length, 0.0, 0.0), (length, 0.0, width), (0.0, 0.0, width)],
                [(0, 1, 2, 3)],
            )
            self.assertTrue(self.api.assign_faces_region(obj.name, [0], 4, image_name=img.name)["ok"])
            self.assertTrue(self.api.apply_trim_sync(obj.name, image_name=img.name, remainder_mode="STRICT_CROP")["ok"])
            return obj

        def _select_right_edge(obj):
            bpy.context.view_layer.objects.active = obj
            bpy.ops.object.mode_set(mode="EDIT")
            bm = bmesh.from_edit_mesh(obj.data)
            for v in bm.verts:
                v.select = False
            for e in bm.edges:
                e.select = False
            for f in bm.faces:
                f.select = False
            max_x = max(v.co.x for v in bm.verts)
            right_e = [e for e in bm.edges if abs(e.verts[0].co.x - max_x) < 1e-4 and abs(e.verts[1].co.x - max_x) < 1e-4]
            self.assertEqual(len(right_e), 1)
            right_e[0].select = True
            bm.select_mode = {"EDGE"}
            bm.select_flush_mode()
            bmesh.update_edit_mesh(obj.data)

        # Chained SQUARE_CORNER EXTEND turns (2nd turn 5.0m > 4.0m period -> auto-sliced cleanly)
        obj1 = _make_strip("V070TurnChain", 2.0, 0.25)
        _select_right_edge(obj1)
        self.assertEqual(
            bpy.ops.tss.strip_turn(length_m=1.5, turn_direction="RIGHT", turn_style="SQUARE_CORNER", corner_placement="EXTEND"),
            {"FINISHED"},
        )
        # Do NOT manually re-select: the new far end edge must be auto-selected for instant chaining!
        bm = bmesh.from_edit_mesh(obj1.data)
        sel_edges = [e for e in bm.edges if e.select]
        self.assertEqual(len(sel_edges), 1)
        self.assertAlmostEqual(min(v.co.z for v in sel_edges[0].verts), -1.5, places=4)
        self.assertEqual(
            bpy.ops.tss.strip_turn(length_m=5.0, turn_direction="RIGHT", turn_style="SQUARE_CORNER", corner_placement="EXTEND"),
            {"FINISHED"},
        )
        bpy.ops.object.mode_set(mode="OBJECT")
        self.assertTrue(all(len(p.vertices) == 4 for p in obj1.data.polygons))
        self.assertGreaterEqual(len(obj1.data.polygons), 6)  # orig + corner1 + bar1 + corner2 + 2 sliced segments of 5m bar
        h1 = self.api.check_trim_health(obj1.name, image_name=img.name)
        self.assertTrue(h1["healthy"], h1)

        # 2) SQUARE_CORNER INSET preserves outer X == 2.0m, and rejects too-short strip cleanly
        obj2 = _make_strip("V070TurnInset", 2.0, 0.25)
        _select_right_edge(obj2)
        self.assertEqual(
            bpy.ops.tss.strip_turn(length_m=1.2, turn_direction="RIGHT", turn_style="SQUARE_CORNER", corner_placement="INSET"),
            {"FINISHED"},
        )
        bpy.ops.object.mode_set(mode="OBJECT")
        self.assertAlmostEqual(max(v.co.x for v in obj2.data.vertices), 2.0, places=5)
        self.assertEqual(len(obj2.data.polygons), 3)
        self.assertTrue(self.api.check_trim_health(obj2.name, image_name=img.name)["healthy"])

        short_obj = _make_strip("V070TurnShort", 0.20, 0.25)
        _select_right_edge(short_obj)
        self.assertEqual(
            bpy.ops.tss.strip_turn(length_m=1.0, turn_direction="RIGHT", turn_style="SQUARE_CORNER", corner_placement="INSET"),
            {"CANCELLED"},
        )
        bpy.ops.object.mode_set(mode="OBJECT")
        self.assertEqual(len(short_obj.data.polygons), 1)

        # 3) MITER_45 & FOLD_OUT styles stay 100% healthy
        obj3 = _make_strip("V070TurnMiter", 1.5, 0.25)
        _select_right_edge(obj3)
        self.assertEqual(
            bpy.ops.tss.strip_turn(length_m=1.5, turn_direction="RIGHT", turn_style="MITER_45", corner_placement="EXTEND"),
            {"FINISHED"},
        )
        bpy.ops.object.mode_set(mode="OBJECT")
        self.assertEqual(len(obj3.data.polygons), 2)
        h3 = self.api.check_trim_health(obj3.name, image_name=img.name)
        self.assertTrue(h3["healthy"], h3)

        obj4 = _make_strip("V070TurnFold", 1.5, 0.25)
        _select_right_edge(obj4)
        self.assertEqual(
            bpy.ops.tss.strip_turn(length_m=1.0, turn_direction="RIGHT", turn_style="FOLD_OUT", fold_angle_deg=90.0),
            {"FINISHED"},
        )
        bpy.ops.object.mode_set(mode="OBJECT")
        self.assertEqual(len(obj4.data.polygons), 2)
        self.assertTrue(self.api.check_trim_health(obj4.name, image_name=img.name)["healthy"])

        # 4) Non-uniform scale + cm scene preserves exact metric turned length
        scene = bpy.context.scene
        try:
            scene.unit_settings.scale_length = 0.01
            obj5 = _make_mesh_obj(
                "V070TurnCm",
                [(0.0, 0.0, 0.0), (100.0, 0.0, 0.0), (100.0, 0.0, 50.0), (0.0, 0.0, 50.0)],
                [(0, 1, 2, 3)],
            )
            obj5.scale = (2.0, 1.0, 0.5)  # Metric world size: 2.0m x 0.25m
            bpy.context.view_layer.update()
            self.assertTrue(self.api.assign_faces_region(obj5.name, [0], 4, image_name=img.name)["ok"])
            self.assertTrue(self.api.apply_trim_sync(obj5.name, image_name=img.name, remainder_mode="STRICT_CROP")["ok"])
            _select_right_edge(obj5)
            self.assertEqual(
                bpy.ops.tss.strip_turn(length_m=1.5, turn_direction="RIGHT", turn_style="SQUARE_CORNER", corner_placement="EXTEND"),
                {"FINISHED"},
            )
            bpy.ops.object.mode_set(mode="OBJECT")
            min_z_m = min((obj5.matrix_world @ v.co).z for v in obj5.data.vertices) * 0.01
            self.assertAlmostEqual(min_z_m, -1.5, places=4)
            self.assertTrue(self.api.check_trim_health(obj5.name, image_name=img.name)["healthy"])
        finally:
            scene.unit_settings.scale_length = 1.0

    def test_v070_strip_to_tube_wrap_resync_and_modes(self):
        """0.7.0: Flat strip to exact-TD closed cylinder, seam/smooth preservation, 6m stretch re-sync, 2x repeats, column mode, and Edit Mode partial wrap."""
        from trim_sheet_studio.schema.presets import get_preset_layout
        from trim_sheet_studio.core import layout_service as service

        img = bpy.data.images.new("V070Tube", width=2048, height=2048, alpha=True)
        layout = get_preset_layout("ULTIMATE_TRIM", resolution=[2048, 2048], texel_density=512.0)
        layout["image_name"] = img.name
        service.save_layout(layout, image=img)
        props = bpy.context.scene.tss_settings
        props.active_image = img
        props.active_region_id = 4

        def _make_flat(name, length=2.0, width=0.25, rid=4):
            obj = _make_mesh_obj(
                name,
                [(0.0, 0.0, 0.0), (length, 0.0, 0.0), (length, 0.0, width), (0.0, 0.0, width)],
                [(0, 1, 2, 3)],
            )
            self.assertTrue(self.api.assign_faces_region(obj.name, [0], rid, image_name=img.name)["ok"])
            self.assertTrue(self.api.apply_trim_sync(obj.name, image_name=img.name, remainder_mode="STRICT_CROP")["ok"])
            return obj

        # 1) Standard 12-segment pipe (WIDTH wrap): 0 health errors, exact seam & smooth shading
        pipe = _make_flat("V070Pipe12", 2.0, 0.25, rid=4)
        bpy.context.view_layer.objects.active = pipe
        self.assertEqual(
            bpy.ops.tss.strip_to_tube(segments=12, roll_axis="WIDTH", circumference_repeats=1, smooth_shading=True, cap_ends=False),
            {"FINISHED"},
        )
        self.assertEqual(len(pipe.data.polygons), 12)
        self.assertTrue(all(p.use_smooth for p in pipe.data.polygons))
        seam_edges = [e for e in pipe.data.edges if e.use_seam]
        self.assertEqual(len(seam_edges), 1)
        h_init = self.api.check_trim_health(pipe.name, image_name=img.name)
        self.assertTrue(h_init["healthy"], h_init)

        # 2) Stretch pipe from 2.0m to 6.0m and re-sync -> slices cleanly at 4.0m, preserves seam & smooth, 0 health errors!
        for v in pipe.data.vertices:
            if v.co.x > 1.5:
                v.co.x = 6.0
        pipe.data.update()
        r_sync = self.api.apply_trim_sync(pipe.name, image_name=img.name, remainder_mode="STRICT_CROP")
        self.assertTrue(r_sync["ok"], r_sync)
        self.assertEqual(len(pipe.data.polygons), 24)  # 12 facets x 2 axial segments (4m + 2m)
        self.assertTrue(all(p.use_smooth for p in pipe.data.polygons))
        self.assertEqual(len([e for e in pipe.data.edges if e.use_seam]), 2)
        h_stretch = self.api.check_trim_health(pipe.name, image_name=img.name)
        self.assertTrue(h_stretch["healthy"], h_stretch)

        # 3) Wrap mode (keep_uv_in_01=False) on single-ring 6.0m pipe stays 100% healthy too
        pipe_wrap = _make_flat("V070PipeWrapUV", 6.0, 0.25, rid=4)
        bpy.context.view_layer.objects.active = pipe_wrap
        props.keep_uv_in_01 = False
        try:
            self.assertEqual(bpy.ops.tss.strip_to_tube(segments=12, roll_axis="WIDTH"), {"FINISHED"})
            h_wrap = self.api.check_trim_health(pipe_wrap.name, image_name=img.name, keep_uv_in_01=False)
            self.assertTrue(h_wrap["healthy"], h_wrap)
        finally:
            props.keep_uv_in_01 = True

        # 4) 2x circumference repeat (0.50m perimeter pipe, 12 segments) -> exact 1:1 TD, 0 errors
        pipe2x = _make_flat("V070Pipe2x", 2.0, 0.25, rid=4)
        bpy.context.view_layer.objects.active = pipe2x
        self.assertEqual(
            bpy.ops.tss.strip_to_tube(segments=12, roll_axis="WIDTH", circumference_repeats=2),
            {"FINISHED"},
        )
        self.assertEqual(len(pipe2x.data.polygons), 12)
        h_2x = self.api.check_trim_health(pipe2x.name, image_name=img.name)
        self.assertTrue(h_2x["healthy"], h_2x)

        # 5) Column wrap (LENGTH roll) + end caps + Edit Mode partial wrap preserves untouched sibling face
        col_obj = _make_flat("V070Column", 4.0, 0.25, rid=4)
        bpy.context.view_layer.objects.active = col_obj
        self.assertEqual(
            bpy.ops.tss.strip_to_tube(segments=16, roll_axis="LENGTH", cap_ends=True),
            {"FINISHED"},
        )
        self.assertEqual(len(col_obj.data.polygons), 18)  # 16 barrel quads + 2 end caps

        # Edit mode partial wrap: 2 separate strips on same mesh, wrap only strip 0 -> strip 1 untouched
        pair_obj = _make_mesh_obj(
            "V070PartialPipe",
            [
                (0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (2.0, 0.0, 0.25), (0.0, 0.0, 0.25),
                (0.0, 2.0, 0.0), (2.0, 2.0, 0.0), (2.0, 2.0, 0.25), (0.0, 2.0, 0.25),
            ],
            [(0, 1, 2, 3), (4, 5, 6, 7)],
        )
        self.assertTrue(self.api.assign_faces_region(pair_obj.name, [0, 1], 4, image_name=img.name)["ok"])
        self.assertTrue(self.api.apply_trim_sync(pair_obj.name, image_name=img.name, remainder_mode="STRICT_CROP")["ok"])
        bpy.context.view_layer.objects.active = pair_obj
        bpy.ops.object.mode_set(mode="EDIT")
        bm = bmesh.from_edit_mesh(pair_obj.data)
        bm.faces.ensure_lookup_table()
        for f in bm.faces:
            f.select = (f.index == 0)
        bm.select_mode = {"FACE"}
        bm.select_flush_mode()
        bmesh.update_edit_mesh(pair_obj.data)
        self.assertEqual(bpy.ops.tss.strip_to_tube(segments=8, roll_axis="WIDTH"), {"FINISHED"})
        bpy.ops.object.mode_set(mode="OBJECT")
        self.assertEqual(len(pair_obj.data.polygons), 9)  # 8 tube facets + 1 untouched flat face
        self.assertTrue(self.api.check_trim_health(pair_obj.name, image_name=img.name)["healthy"])

    def test_v070_trim_solidify_uniform_split_open_back_and_uv_match(self):
        """0.7.0: Trim Solidify uniform default, split outer/inner depth, open-back toggle, zero-inner slope, Lightmap protection, and non-uniform/cm scales."""
        from trim_sheet_studio.schema.presets import get_preset_layout
        from trim_sheet_studio.core import layout_service as service

        img = bpy.data.images.new("V070Solidify", width=2048, height=2048, alpha=True)
        layout = get_preset_layout("ULTIMATE_TRIM", resolution=[2048, 2048], texel_density=512.0)
        layout["image_name"] = img.name
        service.save_layout(layout, image=img)
        props = bpy.context.scene.tss_settings
        props.active_image = img
        props.active_region_id = 4

        def _make_flat_frame(name, w=1.5, h=1.5, bw=0.25):
            # Exact Figure 4 topology: 4 WxW corner quads + 4 bar quads = 8 welded quads in XZ plane (front normal -Y)
            xs = [0.0, bw, w - bw, w]
            zs = [0.0, bw, h - bw, h]
            v_map = {}
            verts = []
            for iz, z in enumerate(zs):
                for ix, x in enumerate(xs):
                    if ix in (1, 2) and iz in (1, 2):
                        pass
                    v_map[(ix, iz)] = len(verts)
                    verts.append((x, 0.0, z))
            # 8 perimeter cells skipping center hole (1, 1)
            faces = []
            for iz in range(3):
                for ix in range(3):
                    if ix == 1 and iz == 1:
                        continue
                    # CCW looking from -Y (normal = -Y): (ix, iz) -> (ix+1, iz) -> (ix+1, iz+1) -> (ix, iz+1)
                    faces.append((v_map[(ix, iz)], v_map[(ix + 1, iz)], v_map[(ix + 1, iz + 1)], v_map[(ix, iz + 1)]))
            obj = _make_mesh_obj(name, verts, faces)
            # Assign #4 and orient vertical bars (faces 3, 4) lengthwise along Z
            self.assertTrue(self.api.assign_faces_region(obj.name, list(range(8)), 4, image_name=img.name)["ok"])
            orient_attr = obj.data.attributes["tss_orient"].data
            orient_attr[3].value = 1
            orient_attr[4].value = 1
            self.assertTrue(self.api.apply_trim_sync(obj.name, image_name=img.name, remainder_mode="STRICT_CROP")["ok"])
            # Add Lightmap UV2 on front faces to verify preservation
            lm = obj.data.uv_layers.new(name="Lightmap")
            for idx, loop in enumerate(lm.data):
                loop.uv = (0.1 + 0.01 * (idx % 7), 0.2 + 0.01 * (idx % 5))
            return obj

        # 1) Default uniform thickness (0.25m) on 1.0m x 1.0m frame (perimeter 4.0m == 1 period) + Lightmap UV2 preserved
        f1 = _make_flat_frame("V070SolidDefault", w=1.0, h=1.0, bw=0.25)
        front_lm_before = [(round(l.uv.x, 5), round(l.uv.y, 5)) for l in f1.data.uv_layers["Lightmap"].data[:32]]
        bpy.context.view_layer.objects.active = f1
        self.assertEqual(
            bpy.ops.tss.trim_solidify(thickness_m=0.25, split_outer_inner=False, fill_back=True),
            {"FINISHED"},
        )
        # 8 front + 12 outer rim + 4 inner rim + 8 back = 32 pure quads
        self.assertEqual(len(f1.data.polygons), 32)
        self.assertTrue(all(len(p.vertices) == 4 for p in f1.data.polygons))
        ys = sorted({round(v.co.y, 4) for v in f1.data.vertices})
        self.assertEqual(ys, [0.0, 0.25])
        front_lm_after = [(round(l.uv.x, 5), round(l.uv.y, 5)) for l in f1.data.uv_layers["Lightmap"].data[:32]]
        self.assertEqual(front_lm_after, front_lm_before)
        h1 = self.api.check_trim_health(f1.name, image_name=img.name)
        self.assertTrue(h1["healthy"], h1)

        # 1b) Larger 1.5m x 1.5m frame (outer perimeter 6.0m > 4.0m) -> keep 32 faces until the artist explicitly syncs the 4 bar walls
        f1b = _make_flat_frame("V070SolidFollowCut", w=1.5, h=1.5, bw=0.25)
        bpy.context.view_layer.objects.active = f1b
        self.assertEqual(
            bpy.ops.tss.trim_solidify(thickness_m=0.25, split_outer_inner=False, fill_back=True),
            {"FINISHED"},
        )
        self.assertEqual(len(f1b.data.polygons), 32)
        self.assertTrue(self.api.check_trim_health(f1b.name, image_name=img.name)["healthy"])
        rim = [p.index for p in f1b.data.polygons if abs(p.normal.y) < 1e-5]
        sync = self.api.apply_trim_sync(f1b.name, face_indices=rim, image_name=img.name, remainder_mode="STRICT_CROP")
        self.assertTrue(sync["ok"], sync)
        self.assertEqual(len(f1b.data.polygons), 36)
        self.assertTrue(all(len(p.vertices) == 4 for p in f1b.data.polygons))
        h1b = self.api.check_trim_health(f1b.name, image_name=img.name)
        self.assertTrue(h1b["healthy"], h1b)

        # 2) Split outer/inner thickness on 1.0m frame: outer=0.25m, inner=0.125m, side_region_id=6 (0.125m narrow strip)
        f2 = _make_flat_frame("V070SolidSplit", w=1.0, h=1.0, bw=0.25)
        bpy.context.view_layer.objects.active = f2
        self.assertEqual(
            bpy.ops.tss.trim_solidify(
                thickness_m=0.25,
                split_outer_inner=True,
                inner_thickness_m=0.125,
                fill_back=True,
                side_region_id=6,
            ),
            {"FINISHED"},
        )
        ys2 = sorted({round(v.co.y, 4) for v in f2.data.vertices})
        self.assertEqual(ys2, [0.0, 0.125, 0.25])
        rids2 = [d.value for d in f2.data.attributes["tss_region_id"].data]
        self.assertEqual(rids2.count(6), 16)  # 12 outer rim + 4 inner rim
        self.assertEqual(rids2.count(4), 16)  # 8 front + 8 back

        # 3) Open back (fill_back=False): 8 front + 16 rim = 24 quads, 0 back faces, 100% healthy
        f3 = _make_flat_frame("V070SolidOpenBack", w=1.0, h=1.0, bw=0.25)
        bpy.context.view_layer.objects.active = f3
        self.assertEqual(
            bpy.ops.tss.trim_solidify(thickness_m=0.25, split_outer_inner=False, fill_back=False),
            {"FINISHED"},
        )
        self.assertEqual(len(f3.data.polygons), 24)
        self.assertTrue(self.api.check_trim_health(f3.name, image_name=img.name)["healthy"])

        # 4) Zero inner depth (outer=0.25m, inner=0.0m, fill_back=True): 0 inner rim slivers, sloped watertight back
        f4 = _make_flat_frame("V070SolidZeroInner", w=1.0, h=1.0, bw=0.25)
        bpy.context.view_layer.objects.active = f4
        self.assertEqual(
            bpy.ops.tss.trim_solidify(thickness_m=0.25, split_outer_inner=True, inner_thickness_m=0.0, fill_back=True),
            {"FINISHED"},
        )
        self.assertEqual(len(f4.data.polygons), 28)  # 8 front + 12 outer rim + 0 inner rim + 8 sloped back
        self.assertTrue(all(p.area > 1e-4 for p in f4.data.polygons))

        # 5) Already-closed solid cleanly rejected; non-uniform scale + cm scene produces exact metric depth
        bpy.context.view_layer.objects.active = f1
        self.assertEqual(bpy.ops.tss.trim_solidify(thickness_m=0.10), {"CANCELLED"})

        scene = bpy.context.scene
        try:
            scene.unit_settings.scale_length = 0.01
            f5 = _make_flat_frame("V070SolidCm", w=100.0, h=100.0, bw=25.0)
            f5.scale = (1.0, 2.0, 1.0)
            bpy.context.view_layer.update()
            bpy.context.view_layer.objects.active = f5
            self.assertEqual(
                bpy.ops.tss.trim_solidify(thickness_m=0.25, split_outer_inner=False, fill_back=True),
                {"FINISHED"},
            )
            max_y_m = max((f5.matrix_world @ v.co).y for v in f5.data.vertices) * 0.01
            self.assertAlmostEqual(max_y_m, 0.25, places=4)
        finally:
            scene.unit_settings.scale_length = 1.0


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestV063Regressions)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        sys.exit(1)
