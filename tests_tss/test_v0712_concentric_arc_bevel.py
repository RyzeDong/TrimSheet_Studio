# -*- coding: utf-8 -*-
"""0.7.12 Blender regression tests for Concentric Equal-Width Arc Bevel (Plan A):
1. Exact user screenshot repro: solidified U-frame with 1 un-beveled 45-deg miter corner + 1 concentric beveled corner:
   - 90-degree perpendicular bevel boundaries (zero trapezoid shear / zero chevron on both straight bars!)
   - Exact constant strip width W across every bevel arc segment (zero sqrt(2) widening!)
   - Seamless UVs (< 1e-4) and healthy=True before & after repeated '更新模型与UV' in both 0..1 and wrap modes.
2. 2D planar SQUARE_2D & MITER_2D concentric bevel + manual miter-edge selection promotion.
3. All 4 offset types (OFFSET/WIDTH/DEPTH/PERCENT), profiles (0.25/0.5/0.75), segments=1 chamfer, and short-bar clamp.
4. Closed 4-corner solidified window frame beveling all 4 corners simultaneously (multi-select shared-bar budgets).
"""

import math
from pathlib import Path
import sys
import unittest

import bmesh
import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import trim_sheet_studio as plugin
from trim_sheet_studio.core import layout_service
from trim_sheet_studio.core.bevel_edit import (
    collect_bevel_preview_targets,
    compute_bevel_preview,
    detect_bevel_corner_guides,
    execute_bevel_with_params,
)
from trim_sheet_studio.core.health_checker import check_object_trim_health
from trim_sheet_studio.core.region_assign import assign_region_to_faces
from trim_sheet_studio.core.trim_modeling import solidify_trim_faces, turn_trim_strip
from trim_sheet_studio.operators import quick_edit
from trim_sheet_studio.schema.mesh_attrs import ATTR_FACE_BEVEL, ATTR_FACE_RIM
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
        if img.name.startswith("V0712_"):
            bpy.data.images.remove(img)


def _setup_sheet(name="V0712_Trim"):
    img = bpy.data.images.new(name, width=2048, height=2048)
    layout = get_preset_layout("ULTIMATE_TRIM", image_name=img.name)
    layout_service.save_layout(layout, image=img)
    props = bpy.context.scene.tss_settings
    props.active_image = img
    props.active_region_id = 4
    props.auto_resize_single = False
    props.auto_resize_continuous = False
    props.keep_uv_in_01 = True
    return img, layout_service.get_layout(scene=bpy.context.scene), props


def _edge_uv_seam_gap(uv_layer, edge):
    f0, f1 = edge.link_faces[0], edge.link_faces[1]
    max_gap = 0.0
    for v in edge.verts:
        uv0 = next(lp[uv_layer].uv for lp in f0.loops if lp.vert == v)
        uv1 = next(lp[uv_layer].uv for lp in f1.loops if lp.vert == v)
        du = abs(uv0.x - uv1.x)
        du_mod = min(du, abs(du - round(du)))
        dv = abs(uv0.y - uv1.y)
        max_gap = max(max_gap, du_mod, dv)
    return max_gap


class TestV0712ConcentricArcBevel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        plugin.register()

    @classmethod
    def tearDownClass(cls):
        quick_edit.reset()
        plugin.unregister()

    def setUp(self):
        quick_edit.reset()
        _reset_scene()
        self.img, self.layout, self.props = _setup_sheet()

    def _make_strip(self, length=2.5, width=0.25, region_id=4):
        mesh = bpy.data.meshes.new("Strip")
        mesh.from_pydata([(0, 0, 0), (length, 0, 0), (length, width, 0), (0, width, 0)], [], [(0, 1, 2, 3)])
        obj = bpy.data.objects.new("Strip", mesh)
        bpy.context.collection.objects.link(obj)
        bpy.context.view_layer.objects.active = obj
        obj.select_set(True)
        bpy.context.view_layer.update()
        self.assertTrue(assign_region_to_faces(obj, region_id, layout=self.layout, image=self.img)["ok"])
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_mode(type="EDGE")
        bpy.ops.mesh.select_all(action="DESELECT")
        bm = bmesh.from_edit_mesh(obj.data)
        tip = next(e for e in bm.edges if all(abs(v.co.x - length) < 1e-5 for v in e.verts))
        tip.select_set(True)
        bm.select_history.add(tip)
        bmesh.update_edit_mesh(obj.data)
        return obj

    def test_1_u_frame_mixed_miter_and_concentric_bevel_zero_chevron(self):
        """Exact screenshot repro: un-beveled 45-deg miter + concentric beveled corner -> zero bar chevron, exact width W."""
        obj = self._make_strip(length=2.5, width=0.25, region_id=4)
        for _ in range(2):
            self.assertTrue(
                turn_trim_strip(
                    obj,
                    self.layout,
                    length_m=2.5,
                    turn_direction="RIGHT",
                    turn_style="MITER_45",
                    corner_placement="INSET",
                    image=self.img,
                )["ok"]
            )
        bpy.ops.mesh.select_mode(type="FACE")
        bpy.ops.mesh.select_all(action="SELECT")
        self.assertTrue(
            solidify_trim_faces(obj, self.layout, thickness_m=0.25, fill_back=True, image=self.img)["ok"]
        )
        bpy.ops.mesh.select_all(action="DESELECT")

        guides = detect_bevel_corner_guides(obj)
        self.assertEqual(len(guides), 2)
        # Bevel ONLY Corner 2, leaving Corner 1 as an un-beveled 45-deg miter
        targets, err = collect_bevel_preview_targets(obj, guides=guides, selected_guide_ids={guides[1]["id"]})
        self.assertEqual(err, "")
        params = {"offset": 0.25, "offset_type": "OFFSET", "segments": 6, "profile": 0.5, "clamp_overlap": True}
        prev = compute_bevel_preview(obj, targets, params)
        self.assertTrue(prev["ok"] and prev["face_count"] == 24, prev)

        res = execute_bevel_with_params(obj, targets, params, self.layout, fallback_region_id=4, image=self.img)
        self.assertTrue(res["ok"] and res["count"] == 24, res)
        self.assertEqual(res["warnings"], [])

        bm = bmesh.from_edit_mesh(obj.data)
        bm.normal_update()
        bl = bm.faces.layers.int[ATTR_FACE_BEVEL]
        rl = bm.faces.layers.int[ATTR_FACE_RIM]
        uv = bm.loops.layers.uv.active

        # 1. Verify EVERY top concentric arc segment has exact constant radial width 0.25m (zero sqrt(2) widening!)
        top_bevels = [f for f in bm.faces if f[bl] == 1 and f.normal.z > 0.99]
        self.assertEqual(len(top_bevels), 6)
        for bf in top_bevels:
            radial_edges = [
                e for e in bf.edges
                if any(other != bf and other.normal.z > 0.99 for other in e.link_faces)
            ]
            self.assertEqual(len(radial_edges), 2)
            for re in radial_edges:
                self.assertAlmostEqual((re.verts[1].co - re.verts[0].co).length, 0.25, places=4)

        # 2. Verify BOTH bevel-to-bar boundary edges on the top cap are strictly 90-degree perpendicular to their straight bars!
        boundary_edges = [
            e for e in bm.edges
            if len(e.link_faces) == 2
            and all(f.normal.z > 0.99 for f in e.link_faces)
            and {f[bl] for f in e.link_faces} == {0, 1}
        ]
        self.assertEqual(len(boundary_edges), 2)
        for be in boundary_edges:
            bar_f = next(f for f in be.link_faces if f[bl] == 0)
            ev = (be.verts[1].co - be.verts[0].co).normalized()
            for v in be.verts:
                rail = next(le for le in bar_f.edges if le != be and v in le.verts)
                rv = (rail.other_vert(v).co - v.co).normalized()
                self.assertLess(abs(ev.dot(rv)), 1e-4, "Bevel boundary must be strictly 90 deg to straight bar")
            # Zero UV seam across the 90-deg bevel boundary
            self.assertLess(_edge_uv_seam_gap(uv, be), 1e-4)

        # 3. Verify middle straight bar (45-deg miter on one end, 90-deg concentric bevel on other) has ZERO chevron:
        #    both its inner (2.0m) and outer (2.25m) rails must have exact 512 px/m UV slope along U!
        mid_bar = next(
            f for f in bm.faces
            if f[bl] == 0 and f.normal.z > 0.99
            and any(abs((e.verts[1].co - e.verts[0].co).length - 0.25 * math.sqrt(2.0)) < 1e-3 for e in f.edges)
            and any(other[bl] == 1 for e in f.edges for other in e.link_faces if other != f)
        )
        for e in mid_bar.edges:
            elen = (e.verts[1].co - e.verts[0].co).length
            if elen > 1.5:  # the two long parallel rails (2.0m inner, 2.25m outer)
                u0 = next(lp[uv].uv.x for lp in mid_bar.loops if lp.vert == e.verts[0])
                u1 = next(lp[uv].uv.x for lp in mid_bar.loops if lp.vert == e.verts[1])
                expected_du = elen / 4.0  # 2048px / 512px/m = 4.0m U-period
                self.assertAlmostEqual(abs(u1 - u0), expected_du, places=4, msg="Straight bar has chevron UV shear!")

        # 4. Verify repeated '更新模型与UV' in BOTH 0..1 and wrap modes stays 100% healthy and seamless
        for keep_01 in (True, False):
            self.props.keep_uv_in_01 = keep_01
            for _ in range(2):
                bpy.ops.mesh.select_all(action="SELECT")
                self.assertEqual(bpy.ops.tss.apply_trim_sync(selected_only=False), {"FINISHED"})
                health = check_object_trim_health(obj, self.layout, keep_uv_in_01=keep_01)
                self.assertTrue(health["healthy"], (keep_01, health))
                bm = bmesh.from_edit_mesh(obj.data)
                bl = bm.faces.layers.int[ATTR_FACE_BEVEL]
                rl = bm.faces.layers.int[ATTR_FACE_RIM]
                uv = bm.loops.layers.uv.active
                for e in bm.edges:
                    if len(e.link_faces) == 2:
                        f0, f1 = e.link_faces
                        if f0[rl] == f1[rl] and f0.normal.dot(f1.normal) > 0.35 and (f0[bl] == 1 or f1[bl] == 1):
                            self.assertLess(_edge_uv_seam_gap(uv, e), 1e-4)

    def test_2_planar_2d_square_and_manual_miter_edge_concentric(self):
        """2D SQUARE_2D guide and manually-selected MITER_2D edge both produce pure rectangular bars & constant-width arc."""
        for style in ("SQUARE_CORNER", "MITER_45"):
            _reset_scene()
            self.img, self.layout, self.props = _setup_sheet(f"V0712_2D_{style}")
            obj = self._make_strip(length=2.0, width=0.25, region_id=4)
            self.assertTrue(
                turn_trim_strip(
                    obj,
                    self.layout,
                    length_m=1.5,
                    turn_direction="RIGHT",
                    turn_style=style,
                    corner_placement="INSET",
                    image=self.img,
                )["ok"]
            )
            bpy.ops.mesh.select_all(action="DESELECT")
            if style == "SQUARE_CORNER":
                guides = detect_bevel_corner_guides(obj)
                self.assertEqual(len(guides), 1)
                self.assertEqual(guides[0]["kind"], "SQUARE_2D")
                targets, err = collect_bevel_preview_targets(obj, guides=guides, selected_guide_ids={guides[0]["id"]})
            else:
                # Test manual edge selection of the 45-deg miter diagonal (no guide click!)
                bm = bmesh.from_edit_mesh(obj.data)
                miter_e = next(e for e in bm.edges if len(e.link_faces) == 2)
                miter_e.select_set(True)
                bmesh.update_edit_mesh(obj.data)
                targets, err = collect_bevel_preview_targets(obj)
                self.assertEqual(targets["source"], "GUIDES")
            self.assertEqual(err, "")
            res = execute_bevel_with_params(
                obj,
                targets,
                {"offset": 0.15, "offset_type": "OFFSET", "segments": 4, "profile": 0.5, "clamp_overlap": True},
                self.layout,
                fallback_region_id=4,
                image=self.img,
            )
            self.assertTrue(res["ok"] and res["count"] == 4, res)
            bm = bmesh.from_edit_mesh(obj.data)
            bl = bm.faces.layers.int[ATTR_FACE_BEVEL]
            # Both straight bars must now be 100% pure 90-degree rectangles!
            bars = [f for f in bm.faces if f[bl] == 0]
            self.assertEqual(len(bars), 2)
            for bf in bars:
                elens = sorted((e.verts[1].co - e.verts[0].co).length for e in bf.edges)
                self.assertAlmostEqual(elens[0], 0.25, places=4)
                self.assertAlmostEqual(elens[1], 0.25, places=4)
                self.assertAlmostEqual(elens[2], elens[3], places=4)
            bpy.ops.mesh.select_all(action="SELECT")
            self.assertEqual(bpy.ops.tss.apply_trim_sync(selected_only=False), {"FINISHED"})
            self.assertTrue(check_object_trim_health(obj, self.layout, keep_uv_in_01=True)["healthy"])

    def test_3_offset_types_profiles_single_segment_and_short_bar_clamp(self):
        """All 4 offset types, profile 0.25/0.5/0.75, segments=1 chamfer, and short-bar clamp produce valid 90-deg concentric geometry."""
        configs = [
            {"offset": 0.12, "offset_type": "OFFSET", "segments": 1, "profile": 0.5, "clamp_overlap": True},
            {"offset": 0.20, "offset_type": "WIDTH", "segments": 4, "profile": 0.25, "clamp_overlap": True},
            {"offset": 0.08, "offset_type": "DEPTH", "segments": 4, "profile": 0.75, "clamp_overlap": True},
            {"offset": 35.0, "offset_type": "PERCENT", "segments": 3, "profile": 0.5, "clamp_overlap": True},
            # Oversized offset on a short bar -> clamped cleanly without inversion
            {"offset": 5.0, "offset_type": "OFFSET", "segments": 3, "profile": 0.5, "clamp_overlap": True},
        ]
        for idx, params in enumerate(configs):
            _reset_scene()
            self.img, self.layout, self.props = _setup_sheet(f"V0712_Cfg_{idx}")
            obj = self._make_strip(length=1.2, width=0.25, region_id=4)
            self.assertTrue(
                turn_trim_strip(
                    obj,
                    self.layout,
                    length_m=1.2,
                    turn_direction="RIGHT",
                    turn_style="SQUARE_CORNER",
                    corner_placement="INSET",
                    image=self.img,
                )["ok"]
            )
            bpy.ops.mesh.select_mode(type="FACE")
            bpy.ops.mesh.select_all(action="SELECT")
            self.assertTrue(
                solidify_trim_faces(obj, self.layout, thickness_m=0.25, fill_back=True, image=self.img)["ok"]
            )
            bpy.ops.mesh.select_all(action="DESELECT")
            guides = detect_bevel_corner_guides(obj)
            targets, err = collect_bevel_preview_targets(obj, guides=guides, selected_guide_ids={guides[0]["id"]})
            self.assertEqual(err, "")
            res = execute_bevel_with_params(obj, targets, params, self.layout, fallback_region_id=4, image=self.img)
            self.assertTrue(res["ok"] and res["count"] == 4 * params["segments"], (idx, res))
            self.assertEqual(res["degen_faces"], 0, (idx, res))
            self.assertEqual(res["overlap_verts"], 0, (idx, res))
            bm = bmesh.from_edit_mesh(obj.data)
            bl = bm.faces.layers.int[ATTR_FACE_BEVEL]
            for bf in [f for f in bm.faces if f[bl] == 1 and f.normal.z > 0.99]:
                radial = [e for e in bf.edges if any(o != bf and o.normal.z > 0.99 for o in e.link_faces)]
                for re in radial:
                    self.assertAlmostEqual((re.verts[1].co - re.verts[0].co).length, 0.25, places=4)

    def test_4_closed_4_corner_frame_all_corners_multi_select(self):
        """Beveling all 4 corners of a closed solidified window frame simultaneously keeps 4 pure bars + 48 rim-preserved arc faces."""
        obj = self._make_strip(length=2.0, width=0.25, region_id=4)
        for seg_len in (1.5, 2.0, 1.5):
            self.assertTrue(
                turn_trim_strip(
                    obj,
                    self.layout,
                    length_m=seg_len,
                    turn_direction="RIGHT",
                    turn_style="SQUARE_CORNER",
                    corner_placement="INSET",
                    image=self.img,
                )["ok"]
            )
        bpy.ops.mesh.select_mode(type="FACE")
        bpy.ops.mesh.select_all(action="SELECT")
        self.assertTrue(
            solidify_trim_faces(obj, self.layout, thickness_m=0.25, fill_back=True, image=self.img)["ok"]
        )
        bpy.ops.mesh.select_all(action="DESELECT")

        guides = [g for g in detect_bevel_corner_guides(obj) if g["kind"] == "SQUARE_3D"]
        self.assertEqual(len(guides), 4)
        targets, err = collect_bevel_preview_targets(obj, guides=guides, selected_guide_ids={g["id"] for g in guides})
        self.assertEqual(err, "")
        params = {"offset": 0.15, "offset_type": "OFFSET", "segments": 3, "profile": 0.5, "clamp_overlap": True}
        prev = compute_bevel_preview(obj, targets, params)
        self.assertTrue(prev["ok"] and prev["face_count"] == 48, prev)

        res = execute_bevel_with_params(obj, targets, params, self.layout, fallback_region_id=4, image=self.img)
        self.assertTrue(res["ok"] and res["count"] == 48, res)
        bm = bmesh.from_edit_mesh(obj.data)
        bl = bm.faces.layers.int[ATTR_FACE_BEVEL]
        rl = bm.faces.layers.int[ATTR_FACE_RIM]
        bf = [f for f in bm.faces if f[bl] == 1]
        self.assertEqual(len(bf), 48)
        self.assertEqual(sum(1 for f in bf if f[rl] == 0), 24)
        self.assertEqual(sum(1 for f in bf if f[rl] == 1), 12)
        self.assertEqual(sum(1 for f in bf if f[rl] == 2), 12)

        # Every straight top bar between rounded corners must be a 100% pure rectangle!
        top_bars = [f for f in bm.faces if f[bl] == 0 and f.normal.z > 0.99]
        self.assertEqual(len(top_bars), 4)
        for tb in top_bars:
            elens = sorted((e.verts[1].co - e.verts[0].co).length for e in tb.edges)
            self.assertAlmostEqual(elens[0], 0.25, places=4)
            self.assertAlmostEqual(elens[1], 0.25, places=4)
            self.assertAlmostEqual(elens[2], elens[3], places=4)

        for keep_01 in (True, False):
            self.props.keep_uv_in_01 = keep_01
            bpy.ops.mesh.select_all(action="SELECT")
            self.assertEqual(bpy.ops.tss.apply_trim_sync(selected_only=False), {"FINISHED"})
            health = check_object_trim_health(obj, self.layout, keep_uv_in_01=keep_01)
            self.assertTrue(health["healthy"], (keep_01, health))


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestV0712ConcentricArcBevel)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
