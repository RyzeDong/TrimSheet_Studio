# -*- coding: utf-8 -*-
"""0.8.0 Blender regression tests for Bevel Edit-Mode cache & corner resilience:
1. Live Edit-Mode `_mesh_sig` & forced refresh on Start Bevel survive face-index shifts (no stale-guide deadlock).
2. Minor float/transform jitter (<= 0.5%) stays bevelable, while large deformation auto-refreshes guides (no infinite loop).
3. Live Edit-Mode `_topo_sig` detects both BMesh face count changes and vertex moves during active preview.
4. Unequal inner/outer thickness (`split_outer_inner=True`, closed-back & open-back, SQUARE_3D & MITER_3D) bevels cleanly.
5. High-density (>1500 faces) 2-ring ROI extraction syncs indices/normals and preserves hidden faces.
"""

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
from trim_sheet_studio.schema.presets import get_preset_layout
from trim_sheet_studio.viewport.bevel_overlay import (
    _mesh_sig,
    get_selected_guide_ids,
    refresh_guides,
    reset_bevel_overlay,
    set_selected_guide_ids,
)


def _reset_scene():
    if bpy.context.active_object and bpy.context.active_object.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    bpy.ops.object.select_all(action="SELECT")
    bpy.ops.object.delete()
    for mesh in list(bpy.data.meshes):
        if mesh.users == 0:
            bpy.data.meshes.remove(mesh)
    for img in list(bpy.data.images):
        if img.name.startswith("V080_"):
            bpy.data.images.remove(img)


def _setup_sheet(name="V080_Trim"):
    img = bpy.data.images.new(name, width=2048, height=2048)
    layout = get_preset_layout("ULTIMATE_TRIM", image_name=img.name)
    layout_service.save_layout(layout, image=img)
    props = bpy.context.scene.tss_settings
    props.active_image = img
    props.active_region_id = 3
    props.auto_resize_single = False
    props.auto_resize_continuous = False
    props.keep_uv_in_01 = True
    return img, layout_service.get_layout(scene=bpy.context.scene), props


class TestV080BevelCacheResilience(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        plugin.register()

    @classmethod
    def tearDownClass(cls):
        quick_edit.reset()
        plugin.unregister()

    def setUp(self):
        quick_edit.reset()
        reset_bevel_overlay()
        _reset_scene()
        self.img, self.layout, self.props = _setup_sheet()

    def _make_closed_solid_frame(
        self,
        *,
        length=3.0,
        width=0.5,
        turn_style="SQUARE_CORNER",
        thickness_m=0.25,
        split_outer_inner=False,
        inner_thickness_m=0.25,
        fill_back=True,
    ):
        mesh = bpy.data.meshes.new("Frame")
        mesh.from_pydata([(0, 0, 0), (length, 0, 0), (length, width, 0), (0, width, 0)], [], [(0, 1, 2, 3)])
        obj = bpy.data.objects.new("Frame", mesh)
        bpy.context.collection.objects.link(obj)
        bpy.context.view_layer.objects.active = obj
        obj.select_set(True)
        bpy.context.view_layer.update()
        self.assertTrue(assign_region_to_faces(obj, 3, layout=self.layout, image=self.img)["ok"])
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_mode(type="EDGE")
        bpy.ops.mesh.select_all(action="DESELECT")
        bm = bmesh.from_edit_mesh(obj.data)
        tip = next(e for e in bm.edges if all(abs(v.co.x - length) < 1e-5 for v in e.verts))
        tip.select_set(True)
        bm.select_history.add(tip)
        bmesh.update_edit_mesh(obj.data)
        for _ in range(3):
            self.assertTrue(
                turn_trim_strip(
                    obj,
                    self.layout,
                    length_m=length,
                    turn_direction="RIGHT",
                    turn_style=turn_style,
                    corner_placement="INSET",
                    image=self.img,
                )["ok"]
            )
        bpy.ops.mesh.select_mode(type="FACE")
        bpy.ops.mesh.select_all(action="SELECT")
        self.assertTrue(
            solidify_trim_faces(
                obj,
                self.layout,
                thickness_m=thickness_m,
                split_outer_inner=split_outer_inner,
                inner_thickness_m=inner_thickness_m,
                fill_back=fill_back,
                side_region_id=5,
                image=self.img,
            )["ok"]
        )
        bpy.ops.mesh.select_mode(type="EDGE")
        bpy.ops.mesh.select_all(action="DESELECT")
        return obj

    def test_1_edit_mode_sig_and_face_reorder_never_deadlock(self):
        """Edit-Mode face count & face reordering never deadlock bevel guide selection or preview."""
        obj = self._make_closed_solid_frame()
        # Frozen Object-mode mesh still has 1 polygon while live Edit BMesh has 32 faces
        self.assertEqual(len(obj.data.polygons), 1)
        sig1 = _mesh_sig(obj)
        self.assertEqual(sig1[7], 32)  # live len(bm.faces)

        guides1 = refresh_guides(obj, force=True)
        self.assertEqual(len(guides1), 4)
        sel_ids = {guides1[1]["id"], guides1[2]["id"]}
        set_selected_guide_ids(sel_ids)

        # Reorder all faces in Edit Mode (shifts every face index while face count stays 32)
        bpy.ops.mesh.select_all(action="SELECT")
        bpy.ops.mesh.sort_elements(type="REVERSE", elements={"FACE"})
        bpy.ops.mesh.select_all(action="DESELECT")

        # Start-bevel path: forced refresh preserves clicked guides by stable 3D ID and updates face_indices
        guides2 = refresh_guides(obj, force=True)
        self.assertEqual(get_selected_guide_ids(), sel_ids)
        targets, err = collect_bevel_preview_targets(obj, guides=guides2, selected_guide_ids=get_selected_guide_ids())
        self.assertEqual(err, "")
        params = {"offset": 0.10, "offset_type": "OFFSET", "segments": 3, "profile": 0.5, "clamp_overlap": True}
        prev = compute_bevel_preview(obj, targets, params)
        self.assertTrue(prev["ok"] and prev["face_count"] == 24, prev)

        res = execute_bevel_with_params(obj, targets, params, self.layout, fallback_region_id=3, image=self.img)
        self.assertTrue(res["ok"] and res["count"] == 24, res)
        self.assertTrue(check_object_trim_health(obj, self.layout, keep_uv_in_01=False)["healthy"])
        bpy.ops.mesh.select_all(action="SELECT")
        self.assertEqual(bpy.ops.tss.apply_trim_sync(selected_only=False), {"FINISHED"})
        self.assertTrue(check_object_trim_health(obj, self.layout, keep_uv_in_01=True)["healthy"])

    def test_2_minor_jitter_vs_real_geometry_change_no_infinite_loop(self):
        """Minor 1mm jitter still bevels cleanly; large deformation refreshes guides without looping."""
        obj = self._make_closed_solid_frame()
        guides1 = refresh_guides(obj, force=True)
        right_guides = [g for g in guides1 if g["center_world"].x > 2.0]
        self.assertEqual(len(right_guides), 2)
        set_selected_guide_ids({g["id"] for g in right_guides})

        # 1mm (0.2%) nudge on the right outer edge: anchor check triggers refresh, 0.5% tolerance still accepts square
        bm = bmesh.from_edit_mesh(obj.data)
        for v in bm.verts:
            if abs(v.co.x - 3.0) < 1e-4:
                v.co.x += 0.001
        bm.normal_update()
        bmesh.update_edit_mesh(obj.data)

        guides_after_nudge = refresh_guides(obj, force=False)
        self.assertEqual(len(guides_after_nudge), 4)
        right_after = [g for g in guides_after_nudge if g["center_world"].x > 2.0]
        self.assertEqual(len(right_after), 2)
        targets, err = collect_bevel_preview_targets(obj, guides=guides_after_nudge, selected_guide_ids={g["id"] for g in right_after})
        self.assertEqual(err, "")
        params = {"offset": 0.08, "offset_type": "OFFSET", "segments": 3, "profile": 0.5, "clamp_overlap": True}
        prev = compute_bevel_preview(obj, targets, params)
        self.assertTrue(prev["ok"] and prev["face_count"] == 24, prev)

        # Large 15cm non-orthogonal trapezoid skew breaks those 2 corners' right-angle orthogonality:
        # auto-refresh drops them and clears stale selection instead of deadlocking.
        set_selected_guide_ids({g["id"] for g in right_after})
        bm = bmesh.from_edit_mesh(obj.data)
        right_ys = [v.co.y for v in bm.verts if abs(v.co.x - 3.001) < 1e-3]
        y_lo, y_hi = min(right_ys), max(right_ys)
        for v in bm.verts:
            if abs(v.co.x - 3.001) < 1e-3 and (abs(v.co.y - y_lo) < 1e-3 or abs(v.co.y - y_hi) < 1e-3):
                v.co.x += 0.15
        bm.normal_update()
        bmesh.update_edit_mesh(obj.data)

        guides_deformed = refresh_guides(obj, force=False)
        self.assertEqual(len(guides_deformed), 2)
        self.assertEqual(get_selected_guide_ids(), set())

    def test_3_topo_sig_detects_edit_mode_mutations_during_preview(self):
        """Live `_topo_sig` invalidates preview on BOTH Edit-Mode face edits and target vertex translation."""
        obj = self._make_closed_solid_frame()
        guides = refresh_guides(obj, force=True)
        targets, err = collect_bevel_preview_targets(obj, guides=guides, selected_guide_ids={guides[0]["id"]})
        self.assertEqual(err, "")

        sig0 = quick_edit._topo_sig(obj, targets=targets)
        # Move one corner vertex by 2cm without changing face count
        bm = bmesh.from_edit_mesh(obj.data)
        bm.verts.ensure_lookup_table()
        vi = guides[0]["vert_indices"][0]
        bm.verts[vi].co.z += 0.02
        bmesh.update_edit_mesh(obj.data)
        sig_moved = quick_edit._topo_sig(obj, targets=targets)
        self.assertNotEqual(sig0, sig_moved)

        # Restore vertex, then run apply_trim_sync / subdivide (changes live bm.faces while obj.data.polygons stays 1)
        bm.verts[vi].co.z -= 0.02
        bm.edges.ensure_lookup_table()
        bmesh.ops.subdivide_edges(bm, edges=[bm.edges[0]], cuts=1)
        bmesh.update_edit_mesh(obj.data)
        sig_subdiv = quick_edit._topo_sig(obj, targets=targets)
        self.assertNotEqual(sig0, sig_subdiv)

    def test_4_split_outer_inner_thickness_closed_and_open_back(self):
        """Unequal inner/outer thickness (`split_outer_inner=True`) detects guides & concentric-bevels cleanly."""
        for style, fill_back, expected_faces_per_corner in (
            ("SQUARE_CORNER", True, 12),
            ("SQUARE_CORNER", False, 9),
            ("MITER_45", True, 12),
            ("MITER_45", False, 9),
        ):
            _reset_scene()
            self.img, self.layout, self.props = _setup_sheet(f"V080_Split_{style}_{fill_back}")
            obj = self._make_closed_solid_frame(
                length=2.5,
                width=0.5,
                turn_style=style,
                thickness_m=0.25,
                split_outer_inner=True,
                inner_thickness_m=0.12,
                fill_back=fill_back,
            )
            guides = detect_bevel_corner_guides(obj)
            expected_kind = "SQUARE_3D" if style == "SQUARE_CORNER" else "MITER_3D"
            matching = [g for g in guides if g["kind"] == expected_kind]
            self.assertGreaterEqual(len(matching), 3, (style, fill_back, guides))
            targets, err = collect_bevel_preview_targets(obj, guides=matching, selected_guide_ids={matching[0]["id"], matching[1]["id"]})
            self.assertEqual(err, "")
            params = {"offset": 0.12, "offset_type": "OFFSET", "segments": 3, "profile": 0.5, "clamp_overlap": True}
            prev = compute_bevel_preview(obj, targets, params)
            self.assertTrue(prev["ok"] and prev["face_count"] == 2 * expected_faces_per_corner, (style, fill_back, prev))
            res = execute_bevel_with_params(obj, targets, params, self.layout, fallback_region_id=3, image=self.img)
            self.assertTrue(res["ok"] and res["count"] == 2 * expected_faces_per_corner, (style, fill_back, res))
            self.assertEqual(res["degen_faces"], 0)
            self.assertEqual(res["overlap_verts"], 0)

    def test_5_dense_2ring_roi_preserves_hidden_faces_and_indices(self):
        """High-density (>1500 faces) 2-ring ROI bevel preview handles dirty indices and hidden faces cleanly."""
        obj = self._make_closed_solid_frame(length=2.5, width=0.5)
        bm = bmesh.from_edit_mesh(obj.data)
        ret = bmesh.ops.create_grid(bm, x_segments=42, y_segments=42, size=1.0)
        for v in ret["verts"]:
            v.co.x += 12.0
        # Hide a few distant grid faces and leave indices dirty before preview
        for f in bm.faces[-10:]:
            f.hide = True
        bmesh.update_edit_mesh(obj.data)

        guides = detect_bevel_corner_guides(obj)
        self.assertEqual(len(guides), 4)
        targets, err = collect_bevel_preview_targets(obj, guides=guides, selected_guide_ids={guides[0]["id"]})
        self.assertEqual(err, "")
        params = {"offset": 0.10, "offset_type": "OFFSET", "segments": 3, "profile": 0.5, "clamp_overlap": True}
        prev = compute_bevel_preview(obj, targets, params)
        self.assertTrue(prev["ok"] and prev["face_count"] == 12, prev)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestV080BevelCacheResilience)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
