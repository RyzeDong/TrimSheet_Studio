# -*- coding: utf-8 -*-
"""0.8.1 Blender regression tests for Mixed-Region & Unequal-Width Bevel Resilience:
1. Corner outer wall vs straight outer wall region/seam/material mismatch dissolves cleanly (0 NGons, all neighbor corners intact).
2. Adjacent side walls using different Trim regions (e.g. X wall #4, Y wall #5) stay classified as WALL_ARC (tss_bevel=1) with 0 stretch.
3. Adjacent top bars using different regions (#3/#2, both SQUARE_3D and MITER_3D, both separate side #5 and inherit side) bevel & sync cleanly (healthy=True).
4. Multi-sheet / multi-material frames (Sheet 1 top + Sheet 2 sides) bevel & sync cleanly with 0 NGons.
5. Unequal-width rectangular corners (e.g. 0.5m #3 bar meeting 0.25m #5 bar) emit clickable guides and bevel cleanly with 90-deg bar ends.
6. Coordinate-anchored guide resolution survives stale face/edge indices without false '所选转角已发生变化' errors.
"""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import bmesh
import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import trim_sheet_studio as plugin
from trim_sheet_studio.core import bevel_edit, layout_service
from trim_sheet_studio.core.bevel_edit import (
    collect_bevel_preview_targets,
    compute_bevel_preview,
    detect_bevel_corner_guides,
    execute_bevel_with_params,
)
from trim_sheet_studio.core.health_checker import check_object_trim_health
from trim_sheet_studio.core.region_assign import assign_region_to_faces
from trim_sheet_studio.core.trim_modeling import solidify_trim_faces, turn_trim_strip
from trim_sheet_studio.schema.mesh_attrs import (
    ATTR_FACE_BEVEL,
    ATTR_FACE_REGION_ID,
    ATTR_FACE_RIM,
    get_bmesh_layers,
)
from trim_sheet_studio.schema.presets import get_preset_layout


def _reset_scene():
    if bpy.context.active_object and bpy.context.active_object.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    bpy.ops.object.select_all(action="SELECT")
    bpy.ops.object.delete()
    for mesh in list(bpy.data.meshes):
        if mesh.users == 0:
            bpy.data.meshes.remove(mesh)
    for img in list(bpy.data.images):
        if img.name.startswith("V081_"):
            bpy.data.images.remove(img)


def _setup_sheet(name="V081_Trim"):
    img = bpy.data.images.new(name, width=2048, height=2048)
    layout = get_preset_layout("ULTIMATE_TRIM", image_name=img.name)
    layout_service.save_layout(layout, image=img)
    props = bpy.context.scene.tss_settings
    props.active_image = img
    props.active_region_id = 3
    props.auto_resize_single = False
    props.auto_resize_continuous = False
    return img, layout


def _make_closed_frame(img, layout, *, w=0.5, length=2.5, rid=3, style="SQUARE_CORNER"):
    me = bpy.data.meshes.new("V081_Frame")
    bm = bmesh.new()
    v0 = bm.verts.new((0.0, 0.0, 0.0))
    v1 = bm.verts.new((length, 0.0, 0.0))
    v2 = bm.verts.new((length, w, 0.0))
    v3 = bm.verts.new((0.0, w, 0.0))
    bm.faces.new((v0, v1, v2, v3))
    bm.to_mesh(me)
    bm.free()

    obj = bpy.data.objects.new("V081_Frame", me)
    bpy.context.collection.objects.link(obj)
    bpy.context.view_layer.objects.active = obj
    obj.select_set(True)
    bpy.ops.object.mode_set(mode="EDIT")

    bm = bmesh.from_edit_mesh(obj.data)
    for f in bm.faces:
        f.select = True
    bmesh.update_edit_mesh(obj.data)
    assign_region_to_faces(obj, rid, layout, image=img)

    for step in range(4):
        bm = bmesh.from_edit_mesh(obj.data)
        if step == 0:
            for e in bm.edges:
                e.select = abs(e.verts[0].co.x - length) < 1e-4 and abs(e.verts[1].co.x - length) < 1e-4
            bmesh.update_edit_mesh(obj.data)
        res = turn_trim_strip(
            obj,
            layout,
            length_m=length,
            turn_direction="LEFT",
            turn_style=style,
            corner_placement="INSET",
            closure_mode="AUTO",
            region_id=rid,
            image=img,
        )
        if res.get("closed"):
            break
    return obj


def _solidify_all(obj, img, layout, *, side_region_id=5, thickness_m=0.25, fill_back=True):
    bm = bmesh.from_edit_mesh(obj.data)
    for f in bm.faces:
        f.select = True
    bmesh.update_edit_mesh(obj.data)
    res = solidify_trim_faces(
        obj,
        layout,
        thickness_m=thickness_m,
        fill_back=fill_back,
        side_region_id=side_region_id,
        image=img,
    )
    assert res.get("ok"), f"Solidify failed: {res}"
    return res


def _sync_all(obj):
    bm = bmesh.from_edit_mesh(obj.data)
    for f in bm.faces:
        f.select = True
    bmesh.update_edit_mesh(obj.data)
    return bpy.ops.tss.apply_trim_sync()


class TestV081MixedRegionBevel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        plugin.register()

    def setUp(self):
        _reset_scene()
        self.img, self.layout = _setup_sheet("V081_Trim")

    def tearDown(self):
        _reset_scene()

    def test_1_corner_vs_straight_wall_mismatch_and_seams_zero_ngons(self):
        """Corner wall (#3) vs straight wall (#5) + vertical UV seams must bevel all 4 corners with 0 NGons."""
        obj = _make_closed_frame(self.img, self.layout, rid=3)
        _solidify_all(obj, self.img, self.layout, side_region_id=0)

        # Assign #5 ONLY to straight side walls (leaving corner outer walls at #3) + add vertical UV seams
        bm = bmesh.from_edit_mesh(obj.data)
        rim_l = get_bmesh_layers(bm)[ATTR_FACE_RIM]
        for f in bm.faces:
            f.select = f[rim_l] > 0 and f.calc_area() > 0.2
        for e in bm.edges:
            if abs(e.verts[0].co.z - e.verts[1].co.z) > 0.1:
                e.seam = True
        bmesh.update_edit_mesh(obj.data)
        assign_region_to_faces(obj, 5, self.layout, image=self.img)

        params = {"offset": 0.1, "offset_type": "OFFSET", "segments": 3, "profile": 0.5, "clamp_overlap": True}
        guides = detect_bevel_corner_guides(obj)
        self.assertEqual(len(guides), 4)

        # Bevel 2 corners at once: BOTH must succeed (24 new faces), 0 NGons, 2 guides remaining!
        targets, err = collect_bevel_preview_targets(
            obj, guides=guides, selected_guide_ids={guides[0]["id"], guides[1]["id"]}
        )
        self.assertEqual(err, "")
        prev = compute_bevel_preview(obj, targets, params)
        self.assertTrue(prev["ok"], prev.get("warning"))
        self.assertEqual(prev["face_count"], 24)

        res = execute_bevel_with_params(obj, targets, params, self.layout, image=self.img)
        self.assertTrue(res["ok"], res.get("error"))
        self.assertEqual(res["count"], 24)
        bm = bmesh.from_edit_mesh(obj.data)
        self.assertEqual([len(f.verts) for f in bm.faces if len(f.verts) != 4], [])
        rem_guides = detect_bevel_corner_guides(obj)
        self.assertEqual(len(rem_guides), 2)

        # Sequentially bevel remaining 2 corners
        targets2, err2 = collect_bevel_preview_targets(
            obj, guides=rem_guides, selected_guide_ids={g["id"] for g in rem_guides}
        )
        self.assertEqual(err2, "")
        res2 = execute_bevel_with_params(obj, targets2, params, self.layout, image=self.img)
        self.assertTrue(res2["ok"], res2.get("error"))
        self.assertEqual(res2["count"], 24)
        bm = bmesh.from_edit_mesh(obj.data)
        self.assertEqual([len(f.verts) for f in bm.faces if len(f.verts) != 4], [])

    def test_2_mixed_adjacent_walls_stay_wall_arc_and_healthy(self):
        """X-facing walls (#4) meeting Y-facing walls (#5) must classify curved walls as WALL_ARC (tss_bevel=1), healthy after sync."""
        obj = _make_closed_frame(self.img, self.layout, rid=3)
        _solidify_all(obj, self.img, self.layout, side_region_id=5)

        bm = bmesh.from_edit_mesh(obj.data)
        rim_l = get_bmesh_layers(bm)[ATTR_FACE_RIM]
        for f in bm.faces:
            f.select = f[rim_l] > 0 and abs(f.normal.x) > 0.9
        bmesh.update_edit_mesh(obj.data)
        assign_region_to_faces(obj, 4, self.layout, image=self.img)

        params = {"offset": 0.1, "offset_type": "OFFSET", "segments": 3, "profile": 0.5, "clamp_overlap": True}
        guides = detect_bevel_corner_guides(obj)
        self.assertEqual(len(guides), 4)
        targets, err = collect_bevel_preview_targets(
            obj, guides=guides, selected_guide_ids={guides[0]["id"], guides[1]["id"]}
        )
        self.assertEqual(err, "")
        res = execute_bevel_with_params(obj, targets, params, self.layout, image=self.img)
        self.assertTrue(res["ok"], res.get("error"))
        self.assertEqual(res["count"], 24)

        bm = bmesh.from_edit_mesh(obj.data)
        layers = get_bmesh_layers(bm)
        # No curved wall should ever be misclassified as EDGE_FILLET (tss_bevel == 2)
        fillet_cnt = sum(1 for f in bm.faces if f[layers[ATTR_FACE_BEVEL]] == 2)
        self.assertEqual(fillet_cnt, 0)
        self.assertEqual([len(f.verts) for f in bm.faces if len(f.verts) != 4], [])

        self.assertEqual(_sync_all(obj), {"FINISHED"})
        health = check_object_trim_health(obj, self.layout)
        self.assertTrue(health["healthy"], f"Unhealthy after sync: {health}")

    def test_3_mixed_top_bars_square_and_miter_healthy_after_sync(self):
        """Mixed top bars (#3 and #2) on both SQUARE_3D and MITER_3D (with side #5 or inherit) stay 100% healthy after sync."""
        params = {"offset": 0.1, "offset_type": "OFFSET", "segments": 3, "profile": 0.5, "clamp_overlap": True}
        for style, side_rid in (("SQUARE_CORNER", 5), ("SQUARE_CORNER", 0), ("MITER_45", 5)):
            _reset_scene()
            self.img, self.layout = _setup_sheet("V081_Trim")
            obj = _make_closed_frame(self.img, self.layout, rid=3, style=style)
            bm = bmesh.from_edit_mesh(obj.data)
            for f in bm.faces:
                f.select = f.calc_center_median().y > 0.6 and (style == "MITER_45" or f.calc_area() > 0.3)
            bmesh.update_edit_mesh(obj.data)
            assign_region_to_faces(obj, 2, self.layout, image=self.img)
            _solidify_all(obj, self.img, self.layout, side_region_id=side_rid, thickness_m=0.5 if side_rid == 0 else 0.25)

            guides = detect_bevel_corner_guides(obj)
            self.assertEqual(len(guides), 4, f"Expected 4 guides for {style}/side={side_rid}")
            targets, err = collect_bevel_preview_targets(
                obj, guides=guides, selected_guide_ids={guides[0]["id"], guides[1]["id"]}
            )
            self.assertEqual(err, "")
            res = execute_bevel_with_params(obj, targets, params, self.layout, image=self.img)
            self.assertTrue(res["ok"], f"{style}/side={side_rid} exec failed: {res}")
            self.assertEqual(res["count"], 24)

            bm = bmesh.from_edit_mesh(obj.data)
            self.assertEqual([len(f.verts) for f in bm.faces if len(f.verts) != 4], [])
            self.assertEqual(_sync_all(obj), {"FINISHED"})
            health = check_object_trim_health(obj, self.layout)
            self.assertTrue(health["healthy"], f"{style}/side={side_rid} unhealthy: {health}")

    def test_4_multi_sheet_materials_bevel_and_sync(self):
        """Top faces on Sheet 1 (#3) and side walls on Sheet 2 (#5) with distinct material slots bevel cleanly."""
        img2 = bpy.data.images.new("V081_Trim2", width=2048, height=2048)
        layout2 = get_preset_layout("ULTIMATE_TRIM", image_name=img2.name)
        layout_service.save_layout(layout2, image=img2)

        obj = _make_closed_frame(self.img, self.layout, rid=3)
        _solidify_all(obj, self.img, self.layout, side_region_id=5)
        bm = bmesh.from_edit_mesh(obj.data)
        rim_l = get_bmesh_layers(bm)[ATTR_FACE_RIM]
        for f in bm.faces:
            f.select = f[rim_l] > 0
        bmesh.update_edit_mesh(obj.data)
        assign_region_to_faces(obj, 5, layout2, image=img2)

        guides = detect_bevel_corner_guides(obj)
        self.assertEqual(len(guides), 4)
        targets, err = collect_bevel_preview_targets(
            obj, guides=guides, selected_guide_ids={guides[0]["id"], guides[1]["id"]}
        )
        self.assertEqual(err, "")
        params = {"offset": 0.1, "offset_type": "OFFSET", "segments": 3, "profile": 0.5, "clamp_overlap": True}
        res = execute_bevel_with_params(obj, targets, params, self.layout, image=self.img)
        self.assertTrue(res["ok"], res.get("error"))
        self.assertEqual(res["count"], 24)
        bm = bmesh.from_edit_mesh(obj.data)
        self.assertEqual([len(f.verts) for f in bm.faces if len(f.verts) != 4], [])
        self.assertEqual(_sync_all(obj), {"FINISHED"})
        health = check_object_trim_health(obj, self.layout)
        self.assertTrue(health["healthy"], f"Multi-sheet unhealthy: {health}")

    def test_5_unequal_width_rectangular_corner_2d_and_3d(self):
        """A 0.5m (#3) bar meeting a 0.25m (#5) bar forms a 0.5x0.25m corner that detects and bevels cleanly."""
        me = bpy.data.meshes.new("V081_UnequalL")
        bm = bmesh.new()
        v0 = bm.verts.new((0.0, 0.0, 0.0))
        v1 = bm.verts.new((0.25, 0.0, 0.0))
        v2 = bm.verts.new((0.25, 0.5, 0.0))
        v3 = bm.verts.new((0.0, 0.5, 0.0))
        v4 = bm.verts.new((2.0, 0.0, 0.0))
        v5 = bm.verts.new((2.0, 0.5, 0.0))
        v6 = bm.verts.new((0.0, 2.0, 0.0))
        v7 = bm.verts.new((0.25, 2.0, 0.0))
        bm.faces.new((v0, v1, v2, v3))  # 0.25 x 0.5 corner
        bm.faces.new((v1, v4, v5, v2))  # 0.5m wide X bar
        bm.faces.new((v3, v2, v7, v6))  # 0.25m wide Y bar
        bm.to_mesh(me)
        bm.free()

        obj = bpy.data.objects.new("V081_UnequalL", me)
        bpy.context.collection.objects.link(obj)
        bpy.context.view_layer.objects.active = obj
        obj.select_set(True)
        bpy.ops.object.mode_set(mode="EDIT")

        bm = bmesh.from_edit_mesh(obj.data)
        for f in bm.faces:
            f.select = f.calc_center_median().x > 0.5 or f.calc_center_median().y <= 0.5
        bmesh.update_edit_mesh(obj.data)
        assign_region_to_faces(obj, 3, self.layout, image=self.img)

        bm = bmesh.from_edit_mesh(obj.data)
        for f in bm.faces:
            f.select = f.calc_center_median().y > 0.6
        bmesh.update_edit_mesh(obj.data)
        assign_region_to_faces(obj, 5, self.layout, image=self.img)

        # 2D check
        guides_2d = detect_bevel_corner_guides(obj)
        self.assertEqual(len(guides_2d), 1)
        self.assertEqual(guides_2d[0]["kind"], "SQUARE_2D")

        # Solidify to 3D with side #5 and bevel!
        _solidify_all(obj, self.img, self.layout, side_region_id=5, thickness_m=0.25)
        guides_3d = detect_bevel_corner_guides(obj)
        self.assertEqual(len(guides_3d), 1)
        self.assertEqual(guides_3d[0]["kind"], "SQUARE_3D")

        params = {"offset": 0.12, "offset_type": "OFFSET", "segments": 4, "profile": 0.5, "clamp_overlap": True}
        targets, err = collect_bevel_preview_targets(obj, guides=guides_3d, selected_guide_ids={guides_3d[0]["id"]})
        self.assertEqual(err, "")
        prev = compute_bevel_preview(obj, targets, params)
        self.assertTrue(prev["ok"], prev.get("warning"))
        self.assertEqual(prev["face_count"], 16)
        res = execute_bevel_with_params(obj, targets, params, self.layout, image=self.img)
        self.assertTrue(res["ok"], res.get("error"))
        self.assertEqual(res["count"], 16)
        bm = bmesh.from_edit_mesh(obj.data)
        self.assertEqual([len(f.verts) for f in bm.faces if len(f.verts) != 4], [])

    def test_6_coordinate_anchor_fallback_survives_corrupted_indices(self):
        """Even if face_indices in a guide target are stale/shifted, coordinate fallback resolves and bevels cleanly."""
        obj = _make_closed_frame(self.img, self.layout, rid=3)
        _solidify_all(obj, self.img, self.layout, side_region_id=5)
        guides = detect_bevel_corner_guides(obj)
        targets, err = collect_bevel_preview_targets(obj, guides=guides, selected_guide_ids={guides[0]["id"]})
        self.assertEqual(err, "")
        # Deliberately corrupt face_indices to simulate shifted indices
        targets["guides"][0]["face_indices"] = [9999]
        params = {"offset": 0.1, "offset_type": "OFFSET", "segments": 3, "profile": 0.5, "clamp_overlap": True}
        prev = compute_bevel_preview(obj, targets, params)
        self.assertTrue(prev["ok"], f"Coordinate fallback failed: {prev}")
        self.assertEqual(prev["face_count"], 12)
        res = execute_bevel_with_params(obj, targets, params, self.layout, image=self.img)
        self.assertTrue(res["ok"], res.get("error"))
        self.assertEqual(res["count"], 12)

    def test_valid_but_shifted_face_indices_do_not_bevel_another_corner(self):
        for solid in (False, True):
            with self.subTest(solid=solid):
                obj = _make_closed_frame(self.img, self.layout)
                if solid:
                    _solidify_all(obj, self.img, self.layout)
                guides = detect_bevel_corner_guides(obj)
                self.assertEqual(len(guides), 4)
                chosen, other = guides[:2]
                targets, err = collect_bevel_preview_targets(obj, guides, {chosen["id"]})
                self.assertEqual(err, "")
                targets["guides"][0]["face_indices"] = other["face_indices"]
                params = {"offset": 0.1, "segments": 3, "profile": 0.5}
                preview = compute_bevel_preview(obj, targets, params)
                self.assertTrue(preview["ok"], preview.get("warning"))
                self.assertEqual(preview["face_count"], 12 if solid else 3)
                center = chosen["center_world"]
                self.assertLess(max((p - center).length for p in preview["tri_verts"]), 1.0)
                result = execute_bevel_with_params(obj, targets, params, self.layout, image=self.img)
                self.assertTrue(result["ok"], result.get("error"))
                remaining = {g["id"] for g in detect_bevel_corner_guides(obj)}
                self.assertEqual(remaining, {g["id"] for g in guides} - {chosen["id"]})
                bpy.ops.object.mode_set(mode="OBJECT")
                bpy.ops.object.select_all(action="DESELECT")

    def test_dense_preview_recovers_reordered_vertices_before_local_copy(self):
        obj = _make_closed_frame(self.img, self.layout)
        _solidify_all(obj, self.img, self.layout)
        guides = detect_bevel_corner_guides(obj)
        targets, err = collect_bevel_preview_targets(obj, guides, {guides[0]["id"]})
        self.assertEqual(err, "")
        bm = bmesh.from_edit_mesh(obj.data)
        grid = bmesh.ops.create_grid(bm, x_segments=42, y_segments=42, size=1.0)
        for vert in grid["verts"]:
            vert.co.x += 12.0
        for elements in (bm.verts, bm.edges, bm.faces):
            elements.index_update()
            elements.sort(key=lambda elem: -elem.index)
            elements.index_update()
        bmesh.update_edit_mesh(obj.data)
        params = {"offset": 0.1, "segments": 3, "profile": 0.5}
        preview = compute_bevel_preview(obj, targets, params)
        self.assertTrue(preview["ok"], preview.get("warning"))
        self.assertEqual(preview["face_count"], 12)
        result = execute_bevel_with_params(obj, targets, params, self.layout, image=self.img)
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual({g["id"] for g in detect_bevel_corner_guides(obj)}, {g["id"] for g in guides[1:]})

    def test_multi_corner_commit_only_checks_local_faces(self):
        obj = _make_closed_frame(self.img, self.layout)
        _solidify_all(obj, self.img, self.layout)
        guides = detect_bevel_corner_guides(obj)
        targets, err = collect_bevel_preview_targets(obj, guides, {g["id"] for g in guides})
        self.assertEqual(err, "")
        params = {"offset": 0.1, "segments": 3, "profile": 0.5}
        with patch.object(bevel_edit, "_find_square_face_spec", wraps=bevel_edit._find_square_face_spec) as find:
            result = execute_bevel_with_params(obj, targets, params, self.layout, image=self.img)
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(result["count"], 48)
        self.assertLessEqual(find.call_count, 4 * len(guides))


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestV081MixedRegionBevel)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
