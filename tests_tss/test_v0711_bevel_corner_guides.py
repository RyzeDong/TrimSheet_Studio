# -*- coding: utf-8 -*-
"""0.7.11 Blender regression tests:
1. Solidified 3D L-frame corner bevel (top + bottom + outer rim=1 + inner rim=2) ->
   zero 90-deg UV flips, zero seams, healthy before & after repeated `更新模型与UV` (keep_uv_in_01 True & False).
2. Clickable blue corner guides (SQUARE_3D closed/open-back, MITER_3D, SQUARE_2D, MITER_2D),
   Plan B multi-select, zero-mutation preview wireframe, and exact `取消倒角` restoration.
3. Standalone 3D box edge fillet via unified preview/execute still classifies as `tss_bevel == 2`.
4. Performance: dense >2000-face mesh uses 2-ring local ROI preview in well under 250ms with 0 mesh mutation.
5. Operator, WindowManager property, and keymap contract (`start_bevel`, `confirm_bevel`, `Ctrl+B`).
"""

import math
from pathlib import Path
import sys
import time
import unittest

import bmesh
import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import trim_sheet_studio as plugin
from trim_sheet_studio.core import layout_service
from trim_sheet_studio.core.bevel_edit import (
    capture_edit_snapshot,
    collect_bevel_preview_targets,
    compute_bevel_preview,
    detect_bevel_corner_guides,
    execute_bevel_with_params,
    restore_edit_snapshot,
)
from trim_sheet_studio.core.health_checker import check_object_trim_health
from trim_sheet_studio.core.region_assign import assign_region_to_faces
from trim_sheet_studio.core.trim_modeling import solidify_trim_faces, turn_trim_strip
from trim_sheet_studio.operators import quick_edit
from trim_sheet_studio.schema.mesh_attrs import (
    ATTR_EDGE_AUTOCUT,
    ATTR_FACE_BEVEL,
    ATTR_FACE_REGION_ID,
    ATTR_FACE_RIM,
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
        if img.name.startswith("V0711_"):
            bpy.data.images.remove(img)


def _setup_sheet(name="V0711_Trim"):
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
    """Max UV difference across a shared 2-face edge (ignoring exact integer 1.0 periodic wrap)."""
    f0, f1 = edge.link_faces[0], edge.link_faces[1]
    max_gap = 0.0
    for v in edge.verts:
        uv0 = next(lp[uv_layer].uv for lp in f0.loops if lp.vert == v)
        uv1 = next(lp[uv_layer].uv for lp in f1.loops if lp.vert == v)
        du = abs(uv0.x - uv1.x)
        dv = abs(uv0.y - uv1.y)
        du_mod = min(du, abs(du - round(du)))
        max_gap = max(max_gap, du_mod, dv)
    return max_gap


class TestV0711BevelCornerGuides(unittest.TestCase):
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

    def _make_strip(self, length=2.0, width=0.25, region_id=4):
        mesh = bpy.data.meshes.new("Strip")
        mesh.from_pydata([(0, 0, 0), (length, 0, 0), (length, width, 0), (0, width, 0)], [], [(0, 1, 2, 3)])
        obj = bpy.data.objects.new("Strip", mesh)
        bpy.context.collection.objects.link(obj)
        bpy.context.view_layer.objects.active = obj
        obj.select_set(True)
        bpy.context.view_layer.update()
        res = assign_region_to_faces(obj, region_id, layout=self.layout, image=self.img)
        self.assertTrue(res["ok"], res)
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_mode(type="EDGE")
        bpy.ops.mesh.select_all(action="DESELECT")
        bm = bmesh.from_edit_mesh(obj.data)
        tip = next(e for e in bm.edges if all(abs(v.co.x - length) < 1e-5 for v in e.verts))
        tip.select_set(True)
        bm.select_history.add(tip)
        bmesh.update_edit_mesh(obj.data)
        return obj

    def _make_solid_l_frame(self, turn_style="SQUARE_CORNER", fill_back=True, thickness=0.2):
        obj = self._make_strip(length=2.0, width=0.25, region_id=4)
        res_turn = turn_trim_strip(
            obj,
            self.layout,
            length_m=1.5,
            turn_direction="RIGHT",
            turn_style=turn_style,
            corner_placement="INSET",
            image=self.img,
            keep_uv_in_01=True,
        )
        self.assertTrue(res_turn["ok"], res_turn)
        bpy.ops.mesh.select_mode(type="FACE")
        bpy.ops.mesh.select_all(action="SELECT")
        res_sol = solidify_trim_faces(
            obj,
            self.layout,
            thickness_m=thickness,
            fill_back=fill_back,
            image=self.img,
            keep_uv_in_01=True,
        )
        self.assertTrue(res_sol["ok"], res_sol)
        bpy.ops.mesh.select_all(action="DESELECT")
        return obj

    def test_1_solidified_3d_l_frame_bevel_uv_and_resync(self):
        """Repro Screenshots 1 & 2: solidified L-frame & closed 4-corner frame bevel stay straightened, seamless, and healthy."""
        obj = self._make_solid_l_frame(turn_style="SQUARE_CORNER", fill_back=True, thickness=0.25)

        guides = detect_bevel_corner_guides(obj)
        sq3d = [g for g in guides if g["kind"] == "SQUARE_3D"]
        self.assertEqual(len(sq3d), 1, guides)
        self.assertEqual(len(sq3d[0]["segments_world"]), 4)

        bm_before = bmesh.from_edit_mesh(obj.data)
        orig_counts = (len(bm_before.verts), len(bm_before.edges), len(bm_before.faces))

        # Plan B: target via clicked guide ID -> preview mutates ZERO geometry
        targets, err = collect_bevel_preview_targets(obj, guides=guides, selected_guide_ids={sq3d[0]["id"]})
        self.assertEqual(err, "")
        self.assertEqual(targets["source"], "GUIDES")

        prev3 = compute_bevel_preview(
            obj, targets, {"offset": 0.06, "offset_type": "OFFSET", "segments": 3, "profile": 0.5, "clamp_overlap": True}
        )
        self.assertTrue(prev3["ok"], prev3)
        self.assertEqual(prev3["face_count"], 12)
        self.assertGreater(len(prev3["wire_segments"]), 20)
        self.assertGreater(len(prev3["tri_verts"]), 30)

        prev4 = compute_bevel_preview(
            obj, targets, {"offset": 0.08, "offset_type": "OFFSET", "segments": 4, "profile": 0.5, "clamp_overlap": True}
        )
        self.assertTrue(prev4["ok"], prev4)
        self.assertEqual(prev4["face_count"], 16)

        # Confirm zero mesh mutation during preview
        bm_mid = bmesh.from_edit_mesh(obj.data)
        self.assertEqual((len(bm_mid.verts), len(bm_mid.edges), len(bm_mid.faces)), orig_counts)

        # Commit bevel atomically
        res = execute_bevel_with_params(
            obj,
            targets,
            {"offset": 0.08, "offset_type": "OFFSET", "segments": 4, "profile": 0.5, "clamp_overlap": True},
            self.layout,
            fallback_region_id=4,
            image=self.img,
            keep_uv_in_01=True,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["count"], 16)
        self.assertEqual(res["warnings"], [])

        bm = bmesh.from_edit_mesh(obj.data)
        bm.normal_update()
        bevel_layer = bm.faces.layers.int[ATTR_FACE_BEVEL]
        rim_layer = bm.faces.layers.int[ATTR_FACE_RIM]
        auto_layer = bm.edges.layers.int[ATTR_EDGE_AUTOCUT]
        uv_layer = bm.loops.layers.uv.active

        bevel_faces = [f for f in bm.faces if f[bevel_layer] > 0]
        self.assertEqual(len(bevel_faces), 16)
        # Every top/bottom/outer/inner arc quad must be bevel==1 (ZERO misclassified bevel==2!)
        self.assertTrue(all(f[bevel_layer] == 1 for f in bevel_faces))
        # Open L-frame has single outer perimeter (rim=1): 8 caps (rim=0) + 8 side-wall arcs (rim=1)
        self.assertEqual(sum(1 for f in bevel_faces if f[rim_layer] == 0), 8)
        self.assertEqual(sum(1 for f in bevel_faces if f[rim_layer] == 1), 8)
        for bf in bevel_faces:
            self.assertTrue(all(e[auto_layer] == 0 for e in bf.edges))

        # Check ZERO seams on all smooth same-rim edges (top, bottom, outer wall, inner wall)
        for e in bm.edges:
            if len(e.link_faces) == 2:
                f0, f1 = e.link_faces[0], e.link_faces[1]
                if f0[rim_layer] == f1[rim_layer] and f0.normal.dot(f1.normal) > 0.35:
                    self.assertLess(_edge_uv_seam_gap(uv_layer, e), 1e-4)

        # Repeatedly click '更新模型与UV' in BOTH single-block (keep_uv_in_01=True) & continuous (False)
        for keep_01 in (True, False):
            self.props.keep_uv_in_01 = keep_01
            for _ in range(2):
                bpy.ops.mesh.select_all(action="SELECT")
                self.assertEqual(bpy.ops.tss.apply_trim_sync(selected_only=False), {"FINISHED"})
                bm = bmesh.from_edit_mesh(obj.data)
                bm.normal_update()
                bevel_layer = bm.faces.layers.int[ATTR_FACE_BEVEL]
                rim_layer = bm.faces.layers.int[ATTR_FACE_RIM]
                uv_layer = bm.loops.layers.uv.active
                # Zero bevel faces flipped to bevel==2 or lost
                self.assertEqual(sum(1 for f in bm.faces if f[bevel_layer] == 1), 16)
                self.assertEqual(sum(1 for f in bm.faces if f[bevel_layer] == 2), 0)
                for e in bm.edges:
                    if len(e.link_faces) == 2:
                        f0, f1 = e.link_faces[0], e.link_faces[1]
                        if (
                            f0[rim_layer] == f1[rim_layer]
                            and f0.normal.dot(f1.normal) > 0.35
                            and (f0[bevel_layer] == 1 or f1[bevel_layer] == 1)
                        ):
                            self.assertLess(_edge_uv_seam_gap(uv_layer, e), 1e-4)
                health = check_object_trim_health(obj, self.layout, keep_uv_in_01=keep_01)
                self.assertTrue(health["healthy"], (keep_01, health))

        # Also test a CLOSED solidified 4-corner frame (has distinct outer rim=1 AND inner hole rim=2!)
        _reset_scene()
        self.img, self.layout, self.props = _setup_sheet("V0711_ClosedFrame")
        obj_cl = self._make_strip(length=2.0, width=0.25, region_id=4)
        for seg_len in (1.5, 2.0, 1.5):
            self.assertTrue(
                turn_trim_strip(
                    obj_cl,
                    self.layout,
                    length_m=seg_len,
                    turn_direction="RIGHT",
                    turn_style="SQUARE_CORNER",
                    corner_placement="INSET",
                    image=self.img,
                    keep_uv_in_01=True,
                )["ok"]
            )
        bpy.ops.mesh.select_mode(type="FACE")
        bpy.ops.mesh.select_all(action="SELECT")
        self.assertTrue(
            solidify_trim_faces(obj_cl, self.layout, thickness_m=0.25, fill_back=True, image=self.img)["ok"]
        )
        bpy.ops.mesh.select_all(action="DESELECT")
        guides_cl = [g for g in detect_bevel_corner_guides(obj_cl) if g["kind"] == "SQUARE_3D"]
        self.assertEqual(len(guides_cl), 4, guides_cl)
        targets_cl, err_cl = collect_bevel_preview_targets(
            obj_cl, guides=guides_cl, selected_guide_ids={guides_cl[0]["id"]}
        )
        self.assertEqual(err_cl, "")
        res_cl = execute_bevel_with_params(
            obj_cl,
            targets_cl,
            {"offset": 0.06, "offset_type": "OFFSET", "segments": 3, "profile": 0.5, "clamp_overlap": True},
            self.layout,
            fallback_region_id=4,
            image=self.img,
        )
        self.assertTrue(res_cl["ok"] and res_cl["count"] == 12, res_cl)
        bm_cl = bmesh.from_edit_mesh(obj_cl.data)
        bl_cl = bm_cl.faces.layers.int[ATTR_FACE_BEVEL]
        rl_cl = bm_cl.faces.layers.int[ATTR_FACE_RIM]
        bf_cl = [f for f in bm_cl.faces if f[bl_cl] == 1]
        self.assertEqual(len(bf_cl), 12)
        self.assertEqual(sum(1 for f in bf_cl if f[rl_cl] == 0), 6)  # 3 top + 3 bottom
        self.assertEqual(sum(1 for f in bf_cl if f[rl_cl] == 1), 3)  # 3 outer rim
        self.assertEqual(sum(1 for f in bf_cl if f[rl_cl] == 2), 3)  # 3 inner hole rim
        bpy.ops.mesh.select_all(action="SELECT")
        self.assertEqual(bpy.ops.tss.apply_trim_sync(selected_only=False), {"FINISHED"})
        self.assertTrue(check_object_trim_health(obj_cl, self.layout, keep_uv_in_01=True)["healthy"])

    def test_2_open_back_square_and_45_miter_3d_guides_multi_select_and_cancel(self):
        """Repro Screenshots 3 & 4: open-back 3D square corner, 45-deg miter 3D corner, multi-select, cancel restore."""
        # A. Open-back solidified 3D square corner (fill_back=False)
        obj_open = self._make_solid_l_frame(turn_style="SQUARE_CORNER", fill_back=False, thickness=0.25)
        guides_open = detect_bevel_corner_guides(obj_open)
        sq_open = [g for g in guides_open if g["kind"] == "SQUARE_3D"]
        self.assertEqual(len(sq_open), 1, guides_open)
        self.assertEqual(len(sq_open[0]["segments_world"]), 3)
        targets_open, err = collect_bevel_preview_targets(
            obj_open, guides=guides_open, selected_guide_ids={sq_open[0]["id"]}
        )
        self.assertEqual(err, "")
        res_open = execute_bevel_with_params(
            obj_open,
            targets_open,
            {"offset": 0.06, "offset_type": "OFFSET", "segments": 3, "profile": 0.5, "clamp_overlap": True},
            self.layout,
            fallback_region_id=4,
            image=self.img,
        )
        self.assertTrue(res_open["ok"], res_open)
        self.assertEqual(res_open["count"], 9)  # 3 top + 3 outer + 3 inner
        bpy.ops.mesh.select_all(action="SELECT")
        self.assertEqual(bpy.ops.tss.apply_trim_sync(selected_only=False), {"FINISHED"})
        self.assertTrue(check_object_trim_health(obj_open, self.layout, keep_uv_in_01=True)["healthy"])

        # B. 2-corner U-frame with one 3D square corner + one 45-deg miter 3D corner (multi-select + cancel restore)
        _reset_scene()
        self.img, self.layout, self.props = _setup_sheet("V0711_UFrame")
        obj = self._make_strip(length=2.0, width=0.25, region_id=4)
        self.assertTrue(
            turn_trim_strip(
                obj,
                self.layout,
                length_m=1.5,
                turn_direction="RIGHT",
                turn_style="SQUARE_CORNER",
                corner_placement="INSET",
                image=self.img,
            )["ok"]
        )
        self.assertTrue(
            turn_trim_strip(
                obj,
                self.layout,
                length_m=1.5,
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

        bm = bmesh.from_edit_mesh(obj.data)
        orig_verts = sorted(tuple(round(c, 5) for c in v.co) for v in bm.verts)
        orig_face_count = len(bm.faces)
        snap = capture_edit_snapshot(obj)

        guides = detect_bevel_corner_guides(obj)
        kinds = sorted(g["kind"] for g in guides)
        self.assertEqual(kinds, ["MITER_3D", "SQUARE_3D"], guides)

        # Select BOTH guides (Plan B Shift multi-select) -> preview & commit atomically
        all_ids = {g["id"] for g in guides}
        targets, err = collect_bevel_preview_targets(obj, guides=guides, selected_guide_ids=all_ids)
        self.assertEqual(err, "")
        prev = compute_bevel_preview(
            obj, targets, {"offset": 0.05, "offset_type": "OFFSET", "segments": 3, "profile": 0.5, "clamp_overlap": True}
        )
        self.assertTrue(prev["ok"], prev)
        self.assertEqual(prev["face_count"], 24)  # 2 corners x 4 bands x 3 segs

        res = execute_bevel_with_params(
            obj,
            targets,
            {"offset": 0.05, "offset_type": "OFFSET", "segments": 3, "profile": 0.5, "clamp_overlap": True},
            self.layout,
            fallback_region_id=4,
            image=self.img,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["count"], 24)
        bm = bmesh.from_edit_mesh(obj.data)
        bevel_layer = bm.faces.layers.int[ATTR_FACE_BEVEL]
        self.assertEqual(sum(1 for f in bm.faces if f[bevel_layer] == 1), 24)
        bpy.ops.mesh.select_all(action="SELECT")
        self.assertEqual(bpy.ops.tss.apply_trim_sync(selected_only=False), {"FINISHED"})
        self.assertTrue(check_object_trim_health(obj, self.layout, keep_uv_in_01=True)["healthy"])

        # Cancel bevel -> exact original square + miter U-frame restoration!
        self.assertTrue(restore_edit_snapshot(obj, snap))
        snap.free()
        bm = bmesh.from_edit_mesh(obj.data)
        self.assertEqual(len(bm.faces), orig_face_count)
        self.assertEqual(sorted(tuple(round(c, 5) for c in v.co) for v in bm.verts), orig_verts)

    def test_3_box_edge_fillet_via_unified_preview_execute(self):
        """Ordinary 3D box edge with 5-gon caps via unified preview/execute still classifies as tss_bevel == 2."""
        bpy.ops.mesh.primitive_cube_add(size=1.0)
        obj = bpy.context.active_object
        obj.scale = (2.0, 1.0, 1.0)
        bpy.ops.object.transform_apply(location=False, rotation=False, scale=True)
        self.assertTrue(assign_region_to_faces(obj, 4, layout=self.layout, image=self.img)["ok"])
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_mode(type="EDGE")
        bpy.ops.mesh.select_all(action="DESELECT")
        bm = bmesh.from_edit_mesh(obj.data)
        v_edge = next(e for e in bm.edges if abs(e.verts[0].co.z - e.verts[1].co.z) > 0.5)
        v_edge.select_set(True)
        bmesh.update_edit_mesh(obj.data)

        targets, err = collect_bevel_preview_targets(obj)
        self.assertEqual(err, "")
        self.assertEqual(targets["source"], "EDGES")
        prev = compute_bevel_preview(
            obj, targets, {"offset": 0.15, "offset_type": "OFFSET", "segments": 3, "profile": 0.5, "clamp_overlap": True}
        )
        self.assertTrue(prev["ok"] and prev["face_count"] == 3, prev)

        res = execute_bevel_with_params(
            obj,
            targets,
            {"offset": 0.15, "offset_type": "OFFSET", "segments": 3, "profile": 0.5, "clamp_overlap": True},
            self.layout,
            fallback_region_id=4,
            image=self.img,
        )
        self.assertTrue(res["ok"] and res["count"] == 3, res)
        bm = bmesh.from_edit_mesh(obj.data)
        bevel_layer = bm.faces.layers.int[ATTR_FACE_BEVEL]
        self.assertEqual(sum(1 for f in bm.faces if f[bevel_layer] == 2), 3)
        bpy.ops.mesh.select_all(action="SELECT")
        self.assertEqual(bpy.ops.tss.apply_trim_sync(selected_only=False), {"FINISHED"})

    def test_4_dense_mesh_2ring_roi_preview_performance(self):
        """Dense >2000-face mesh triggers 2-ring local ROI sub-BMesh preview cleanly and rapidly with 0 mutation."""
        obj = self._make_solid_l_frame(turn_style="SQUARE_CORNER", fill_back=True, thickness=0.2)
        bm = bmesh.from_edit_mesh(obj.data)
        from mathutils import Matrix

        # Add a 50x50 = 2500-quad background grid inside the same EditMesh (forces 2-ring ROI path > 1500 faces)
        bmesh.ops.create_grid(
            bm, x_segments=50, y_segments=50, size=2.0, matrix=Matrix.Translation((0.0, 0.0, -5.0))
        )
        orig_len = len(bm.faces)
        self.assertGreater(orig_len, 2400)
        bmesh.update_edit_mesh(obj.data, loop_triangles=True, destructive=True)

        guides = detect_bevel_corner_guides(obj)
        sq3d = [g for g in guides if g["kind"] == "SQUARE_3D"]
        self.assertEqual(len(sq3d), 1)
        targets, err = collect_bevel_preview_targets(obj, guides=guides, selected_guide_ids={sq3d[0]["id"]})
        self.assertEqual(err, "")

        t0 = time.perf_counter()
        prev = compute_bevel_preview(
            obj, targets, {"offset": 0.06, "offset_type": "OFFSET", "segments": 3, "profile": 0.5, "clamp_overlap": True}
        )
        dt_ms = (time.perf_counter() - t0) * 1000.0
        self.assertTrue(prev["ok"], prev)
        self.assertEqual(prev["face_count"], 12)
        self.assertLess(dt_ms, 250.0, f"2-ring ROI preview took too long: {dt_ms:.1f} ms")
        self.assertEqual(len(bmesh.from_edit_mesh(obj.data).faces), orig_len)
        print(f"[METRIC] bevel_2ring_roi_preview_ms={dt_ms:.2f} faces={orig_len}")

    def test_5_operators_wm_props_and_keymap_contract(self):
        """Verify 0.7.11 operators, WindowManager SKIP_SAVE bevel params, and Ctrl+B -> tss.start_bevel."""
        for op_name in (
            "start_bevel",
            "confirm_bevel",
            "cancel_bevel_preview",
            "bevel_guide_click",
            "bevel_guide_hover",
            "cancel_bevel",
            "select_bevel",
        ):
            self.assertTrue(hasattr(bpy.ops.tss, op_name), op_name)

        wm = bpy.context.window_manager
        for prop_name in (
            "tss_bevel_offset",
            "tss_bevel_offset_pct",
            "tss_bevel_segments",
            "tss_bevel_profile",
            "tss_bevel_offset_type",
            "tss_bevel_clamp_overlap",
        ):
            self.assertTrue(hasattr(wm, prop_name), prop_name)

        # Verify Ctrl+B binding points to tss.start_bevel
        addon_kc = wm.keyconfigs.addon
        if addon_kc is not None:
            mesh_km = addon_kc.keymaps.get("Mesh")
            self.assertIsNotNone(mesh_km)
            ctrl_b_ops = [kmi.idname for kmi in mesh_km.keymap_items if kmi.type == "B" and kmi.ctrl]
            self.assertIn("tss.start_bevel", ctrl_b_ops)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestV0711BevelCornerGuides)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
