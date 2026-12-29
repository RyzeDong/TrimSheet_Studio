# -*- coding: utf-8 -*-
"""Blender regression tests for 0.7.10: Spatial Gap Phase Continuation & Persistent Phase Nudge."""

import math
import os
import sys
import unittest

import bmesh
import bpy

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import trim_sheet_studio
from trim_sheet_studio.core.health_checker import check_object_trim_health
from trim_sheet_studio.core.layout_service import get_layout, save_layout
from trim_sheet_studio.core.region_assign import assign_region_to_faces
from trim_sheet_studio.core.slice_engine import apply_trim_sync_to_object, clear_autocuts_on_object
from trim_sheet_studio.schema.layout_schema import compute_padded_rect_uv
from trim_sheet_studio.schema.mesh_attrs import (
    ATTR_FACE_PHASE_MODE,
    ATTR_FACE_PHASE_U,
    ATTR_FACE_PHASE_V,
    ATTR_FACE_REGION_ID,
)
from trim_sheet_studio.schema.presets import get_preset_layout


def _fresh_scene_with_sheet():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    if not hasattr(bpy.types.Scene, "tss_settings"):
        trim_sheet_studio.register()
    img = bpy.data.images.new("TSS_V0710_Sheet", width=2048, height=2048)
    layout = get_preset_layout("ULTIMATE_TRIM", image_name=img.name)
    save_layout(layout, image=img)
    scene = bpy.context.scene
    props = scene.tss_settings
    props.active_image = img
    props.keep_uv_in_01 = True
    props.repeat_mode = "REPEAT"
    props.remainder_mode = "FIT_NEAREST"
    props.auto_resize_single = False
    props.auto_resize_continuous = False
    layout = get_layout(scene=scene)
    # Find a horizontal TILE_U strip region (prefer full_span_u)
    reg_u = next(
        r for r in layout["regions"]
        if r.get("tile_mode") == "TILE_U" and r.get("full_span_u")
    )
    return scene, props, layout, reg_u


def _make_mesh_object(name, polys_xyz):
    mesh = bpy.data.meshes.new(name)
    bm = bmesh.new()
    for pts in polys_xyz:
        verts = [bm.verts.new(p) for p in pts]
        bm.faces.new(verts)
    bm.normal_update()
    bm.to_mesh(mesh)
    bm.free()
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.collection.objects.link(obj)
    bpy.context.view_layer.objects.active = obj
    obj.select_set(True)
    return obj


def _enter_edit_select_all(obj, active_idx=0):
    if bpy.context.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    bpy.ops.object.select_all(action="DESELECT")
    obj.select_set(True)
    bpy.context.view_layer.objects.active = obj
    bpy.ops.object.mode_set(mode="EDIT")
    bpy.context.tool_settings.mesh_select_mode = (False, False, True)
    bm = bmesh.from_edit_mesh(obj.data)
    bm.faces.ensure_lookup_table()
    for f in bm.faces:
        f.select = True
    bm.faces.active = bm.faces[active_idx] if active_idx is not None else None
    bm.select_flush_mode()
    bmesh.update_edit_mesh(obj.data)
    return bm


def _check_world_x_to_uv_u(obj, reg, layout, *, x_min_filter, period_u, offset_x=0.0, mirror=False, flip_u=False):
    """Verify every vertex with world x >= x_min_filter has exact gap-continued UV U coordinate."""
    u_min, _v_min, u_max, _v_max = compute_padded_rect_uv(reg, layout["resolution"])
    u_span = u_max - u_min
    mesh = obj.data
    if obj.mode == "EDIT":
        bm = bmesh.from_edit_mesh(mesh)
        uv_layer = bm.loops.layers.uv.active
        faces = list(bm.faces)
        mw = obj.matrix_world
        checked = 0
        for f in faces:
            xs = [(mw @ l.vert.co).x for l in f.loops]
            if max(xs) < x_min_filter:
                continue
            for l in f.loops:
                wx = (mw @ l.vert.co).x
                uv_u = l[uv_layer].uv.x
                local_u = (uv_u - u_min) / u_span
                c = (wx - offset_x) / period_u
                # Cycle index of this face determined by its midpoint X
                mid_c = (0.5 * (min(xs) + max(xs)) - offset_x) / period_u
                c_idx = math.floor(mid_c)
                expected = c - c_idx
                if mirror and (c_idx % 2 == 1):
                    expected = 1.0 - expected
                if flip_u:
                    expected = 1.0 - expected
                if abs(local_u - expected) > 2e-3:
                    raise AssertionError(
                        f"UV U mismatch at x={wx:.4f}: got local_u={local_u:.4f}, expected={expected:.4f} "
                        f"(face x=[{min(xs):.3f},{max(xs):.3f}], c_idx={c_idx})"
                    )
                checked += 1
        assert checked > 0, "No target vertices checked!"
    else:
        uv_layer = mesh.uv_layers.active
        mw = obj.matrix_world
        checked = 0
        for poly in mesh.polygons:
            xs = [(mw @ mesh.vertices[mesh.loops[li].vertex_index].co).x for li in poly.loop_indices]
            if max(xs) < x_min_filter:
                continue
            mid_c = (0.5 * (min(xs) + max(xs)) - offset_x) / period_u
            c_idx = math.floor(mid_c)
            for li in poly.loop_indices:
                wx = (mw @ mesh.vertices[mesh.loops[li].vertex_index].co).x
                uv_u = uv_layer.data[li].uv.x
                local_u = (uv_u - u_min) / u_span
                expected = (wx - offset_x) / period_u - c_idx
                if mirror and (c_idx % 2 == 1):
                    expected = 1.0 - expected
                if flip_u:
                    expected = 1.0 - expected
                if abs(local_u - expected) > 2e-3:
                    raise AssertionError(
                        f"UV U mismatch at x={wx:.4f}: got local_u={local_u:.4f}, expected={expected:.4f}"
                    )
                checked += 1
        assert checked > 0, "No target vertices checked!"


class TestV0710SpatialPhase(unittest.TestCase):
    def test_1_jagged_pentagon_broken_beam_roundtrip(self):
        """Reference image scenario: 5-gon jagged broken beam bridges gap, persists on resync, clears & reslices cleanly."""
        scene, props, layout, reg = _fresh_scene_with_sheet()
        pw, ph = reg["physical_size_m"]
        # Left broken 5-gon (x=0..1.35*pw with jagged concave V-notch) and right broken 5-gon (x=1.8*pw..3.3*pw)
        left_5gon = [
            (0.0, 0.0, 0.0),
            (1.35 * pw, 0.0, 0.0),
            (1.15 * pw, 0.0, 0.5 * ph),
            (1.30 * pw, 0.0, ph),
            (0.0, 0.0, ph),
        ]
        right_5gon = [
            (1.80 * pw, 0.0, 0.0),
            (3.30 * pw, 0.0, 0.0),
            (3.30 * pw, 0.0, ph),
            (1.95 * pw, 0.0, ph),
            (1.90 * pw, 0.0, 0.45 * ph),
        ]
        obj = _make_mesh_object("BrokenBeam5Gon", [left_5gon, right_5gon])
        res_a = assign_region_to_faces(obj, reg["id"], layout=layout, image=props.active_image)
        self.assertTrue(res_a["ok"], res_a)

        _enter_edit_select_all(obj, active_idx=0)
        ret = bpy.ops.tss.align_spatial_phase()
        self.assertEqual(ret, {"FINISHED"})

        # Check right broken beam fragments match world-space phase from x=0 across missing gap
        _check_world_x_to_uv_u(obj, reg, layout, x_min_filter=1.75 * pw, period_u=pw)

        health = check_object_trim_health(obj, layout, keep_uv_in_01=True)
        self.assertTrue(health["healthy"], health)

        # Subsequent '更新模型与UV' must preserve spatial phase & jagged polygons without error
        bpy.ops.object.mode_set(mode="OBJECT")
        res_sync = apply_trim_sync_to_object(obj, layout, remainder_mode="FIT_NEAREST", keep_uv_in_01=True)
        self.assertTrue(res_sync["ok"], res_sync)
        _check_world_x_to_uv_u(obj, reg, layout, x_min_filter=1.75 * pw, period_u=pw)
        health2 = check_object_trim_health(obj, layout, keep_uv_in_01=True)
        self.assertTrue(health2["healthy"], health2)

        # Clear autocuts restores back to 2 intact 5-gons while keeping leading phase, then resync rebuilds identically
        res_clr = clear_autocuts_on_object(obj)
        self.assertTrue(res_clr["ok"], res_clr)
        self.assertEqual(len(obj.data.polygons), 2)
        res_resync = apply_trim_sync_to_object(obj, layout, remainder_mode="FIT_NEAREST", keep_uv_in_01=True)
        self.assertTrue(res_resync["ok"], res_resync)
        self.assertGreater(len(obj.data.polygons), 2)
        _check_world_x_to_uv_u(obj, reg, layout, x_min_filter=1.75 * pw, period_u=pw)

    def test_2_miter_cutout_01_and_wrap_modes(self):
        """Slanted trapezoidal broken quad bridges gap accurately in both 0..1 cut mode and continuous wrap mode."""
        scene, props, layout, reg = _fresh_scene_with_sheet()
        pw, ph = reg["physical_size_m"]
        left_quad = [(0.0, 0.0, 0.0), (1.25 * pw, 0.0, 0.0), (1.25 * pw, 0.0, ph), (0.0, 0.0, ph)]
        right_miter = [(1.70 * pw, 0.0, 0.0), (3.10 * pw, 0.0, 0.0), (3.10 * pw, 0.0, ph), (1.85 * pw, 0.0, ph)]
        obj = _make_mesh_object("BrokenMiterBeam", [left_quad, right_miter])
        assign_region_to_faces(obj, reg["id"], layout=layout, image=props.active_image)
        apply_trim_sync_to_object(obj, layout, face_indices=[0], remainder_mode="STRICT_CROP", keep_uv_in_01=True)

        # Active face = face 0 (left strip start), select all including right miter
        bm = _enter_edit_select_all(obj, active_idx=0)
        # Find the right miter face (max X > 1.5*pw) and left face (min X == 0)
        left_f = min(bm.faces, key=lambda f: min((obj.matrix_world @ v.co).x for v in f.verts))
        bm.faces.active = left_f
        bmesh.update_edit_mesh(obj.data)

        ret = bpy.ops.tss.align_spatial_phase()
        self.assertEqual(ret, {"FINISHED"})
        _check_world_x_to_uv_u(obj, reg, layout, x_min_filter=1.65 * pw, period_u=pw)
        self.assertTrue(check_object_trim_health(obj, layout, keep_uv_in_01=True)["healthy"])

        # Switch to continuous wrap mode (keep_uv_in_01=False): zero cuts, exact continuous wrap phase
        bpy.ops.object.mode_set(mode="OBJECT")
        props.keep_uv_in_01 = False
        res_wrap = apply_trim_sync_to_object(obj, layout, remainder_mode="STRICT_CROP", keep_uv_in_01=False)
        self.assertTrue(res_wrap["ok"], res_wrap)
        self.assertEqual(len(obj.data.polygons), 2)
        uv_layer = obj.data.uv_layers.active
        right_poly = max(obj.data.polygons, key=lambda p: p.center.x)
        for li in right_poly.loop_indices:
            wx = (obj.matrix_world @ obj.data.vertices[obj.data.loops[li].vertex_index].co).x
            uv_u = uv_layer.data[li].uv.x
            self.assertAlmostEqual((uv_u - wx / pw) % 1.0, 0.0, places=3)

    def test_3_chipped_height_v_crop_preserves_density(self):
        """Top-chipped and bottom-chipped broken pieces keep exact motif height & native TD without squashing."""
        scene, props, layout, reg = _fresh_scene_with_sheet()
        pw, ph = reg["physical_size_m"]
        u_min, v_min, u_max, v_max = compute_padded_rect_uv(reg, layout["resolution"])
        v_span = v_max - v_min

        ref_quad = [(0.0, 0.0, 0.0), (1.0 * pw, 0.0, 0.0), (1.0 * pw, 0.0, ph), (0.0, 0.0, ph)]
        top_chipped = [(1.4 * pw, 0.0, 0.0), (2.2 * pw, 0.0, 0.0), (2.2 * pw, 0.0, 0.6 * ph), (1.4 * pw, 0.0, 0.6 * ph)]
        bot_chipped = [(2.6 * pw, 0.0, 0.4 * ph), (3.4 * pw, 0.0, 0.4 * ph), (3.4 * pw, 0.0, ph), (2.6 * pw, 0.0, ph)]
        obj = _make_mesh_object("ChippedBeam", [ref_quad, top_chipped, bot_chipped])
        assign_region_to_faces(obj, reg["id"], layout=layout, image=props.active_image)

        _enter_edit_select_all(obj, active_idx=0)
        self.assertEqual(bpy.ops.tss.align_spatial_phase(), {"FINISHED"})
        bpy.ops.object.mode_set(mode="OBJECT")

        health = check_object_trim_health(obj, layout, keep_uv_in_01=True)
        self.assertTrue(health["healthy"], health)

        # Verify V coordinates match real physical Z/ph height without squashing
        uv_layer = obj.data.uv_layers.active
        for poly in obj.data.polygons:
            for li in poly.loop_indices:
                wz = (obj.matrix_world @ obj.data.vertices[obj.data.loops[li].vertex_index].co).z
                local_v = (uv_layer.data[li].uv.y - v_min) / v_span
                self.assertAlmostEqual(local_v, wz / ph, places=3)

    def test_4_mirror_and_flip_u_continuity_across_gap(self):
        """MIRROR repeat mode preserves odd/even cycle parity across gaps, and flip_u propagates seamlessly."""
        scene, props, layout, reg = _fresh_scene_with_sheet()
        pw, ph = reg["physical_size_m"]
        props.repeat_mode = "MIRROR"
        left_q = [(0.0, 0.0, 0.0), (1.0 * pw, 0.0, 0.0), (1.0 * pw, 0.0, ph), (0.0, 0.0, ph)]
        # Right piece spans odd cycle 1 (1.35..2.0 -> mirrored) and even cycle 2 (2.0..2.4 -> forward)
        right_q = [(1.35 * pw, 0.0, 0.0), (2.40 * pw, 0.0, 0.0), (2.40 * pw, 0.0, ph), (1.35 * pw, 0.0, ph)]
        obj = _make_mesh_object("MirrorGapBeam", [left_q, right_q])
        assign_region_to_faces(obj, reg["id"], layout=layout, image=props.active_image)
        apply_trim_sync_to_object(obj, layout, face_indices=[0], remainder_mode="STRICT_CROP", repeat_mode="MIRROR")

        _enter_edit_select_all(obj, active_idx=0)
        self.assertEqual(bpy.ops.tss.align_spatial_phase(), {"FINISHED"})
        _check_world_x_to_uv_u(obj, reg, layout, x_min_filter=1.30 * pw, period_u=pw, mirror=True)

        # Also test flip_u=True in REPEAT mode
        bpy.ops.object.mode_set(mode="OBJECT")
        props.repeat_mode = "REPEAT"
        obj2 = _make_mesh_object("FlipGapBeam", [left_q, right_q])
        assign_region_to_faces(obj2, reg["id"], layout=layout, image=props.active_image)
        _enter_edit_select_all(obj2, active_idx=0)
        bm2 = bmesh.from_edit_mesh(obj2.data)
        bm2.faces[1].select = False
        bmesh.update_edit_mesh(obj2.data)
        self.assertEqual(bpy.ops.tss.transform_orient(flip_u=True), {"FINISHED"})
        _enter_edit_select_all(obj2, active_idx=0)
        self.assertEqual(bpy.ops.tss.align_spatial_phase(), {"FINISHED"})
        _check_world_x_to_uv_u(obj2, reg, layout, x_min_filter=1.30 * pw, period_u=pw, flip_u=True)

    def test_5_multi_object_mode_and_no_active_face_fallback(self):
        """Object Mode aligns unassigned target object from active reference object; Edit Mode handles missing active face."""
        scene, props, layout, reg = _fresh_scene_with_sheet()
        pw, ph = reg["physical_size_m"]
        left_obj = _make_mesh_object(
            "Beam_Left",
            [[(0.0, 0.0, 0.0), (1.1 * pw, 0.0, 0.0), (1.1 * pw, 0.0, ph), (0.0, 0.0, ph)]],
        )
        right_obj = _make_mesh_object(
            "Beam_Right",
            [[(1.65 * pw, 0.0, 0.0), (2.85 * pw, 0.0, 0.0), (2.85 * pw, 0.0, ph), (1.65 * pw, 0.0, ph)]],
        )
        assign_region_to_faces(left_obj, reg["id"], layout=layout, image=props.active_image)
        apply_trim_sync_to_object(left_obj, layout, remainder_mode="STRICT_CROP")

        bpy.ops.object.select_all(action="DESELECT")
        left_obj.select_set(True)
        right_obj.select_set(True)
        bpy.context.view_layer.objects.active = left_obj

        self.assertEqual(bpy.ops.tss.align_spatial_phase(), {"FINISHED"})
        # Right object inherited region & material and bridged the gap cleanly
        r_attr = right_obj.data.attributes.get(ATTR_FACE_REGION_ID)
        self.assertIsNotNone(r_attr)
        self.assertTrue(all(item.value == reg["id"] for item in r_attr.data))
        self.assertGreater(len(right_obj.data.materials), 0)
        _check_world_x_to_uv_u(right_obj, reg, layout, x_min_filter=1.60 * pw, period_u=pw)
        self.assertTrue(check_object_trim_health(right_obj, layout, keep_uv_in_01=True)["healthy"])

        # Edit Mode fallback when bm.faces.active is None (box-select both pieces)
        box_obj = _make_mesh_object(
            "BoxSelectGap",
            [
                [(0.0, 0.0, 0.0), (1.0 * pw, 0.0, 0.0), (1.0 * pw, 0.0, ph), (0.0, 0.0, ph)],
                [(1.4 * pw, 0.0, 0.0), (2.3 * pw, 0.0, 0.0), (2.3 * pw, 0.0, ph), (1.4 * pw, 0.0, ph)],
            ],
        )
        assign_region_to_faces(box_obj, reg["id"], layout=layout, image=props.active_image)
        _enter_edit_select_all(box_obj, active_idx=None)
        self.assertEqual(bpy.ops.tss.align_spatial_phase(), {"FINISHED"})
        _check_world_x_to_uv_u(box_obj, reg, layout, x_min_filter=1.35 * pw, period_u=pw)

    def test_6_phase_nudge_visual_direction_persistence_reset_and_guards(self):
        """Phase nudge moves pattern intuitively (+shift_u moves visual pattern right), persists, resets, and keeps non-quad guard."""
        scene, props, layout, reg = _fresh_scene_with_sheet()
        pw, ph = reg["physical_size_m"]
        u_min, _v_min, u_max, _v_max = compute_padded_rect_uv(reg, layout["resolution"])
        u_span = u_max - u_min

        beam = _make_mesh_object(
            "NudgeBeam",
            [[(0.0, 0.0, 0.0), (2.0 * pw, 0.0, 0.0), (2.0 * pw, 0.0, ph), (0.0, 0.0, ph)]],
        )
        assign_region_to_faces(beam, reg["id"], layout=layout, image=props.active_image)
        apply_trim_sync_to_object(beam, layout, remainder_mode="FIT_NEAREST", keep_uv_in_01=True)

        # Nudge visual pattern RIGHT by +0.25 cycle -> x=0 samples u=0.75 (motif at u=0.5 moves from x=0.5 to x=0.75)
        _enter_edit_select_all(beam, active_idx=0)
        self.assertEqual(bpy.ops.tss.nudge_phase(shift_u=0.25, shift_v=0.0), {"FINISHED"})
        bm = bmesh.from_edit_mesh(beam.data)
        uv_layer = bm.loops.layers.uv.active
        left_loops = [
            l for f in bm.faces for l in f.loops
            if abs((beam.matrix_world @ l.vert.co).x) < 1e-4
        ]
        self.assertTrue(left_loops)
        for l in left_loops:
            local_u = (l[uv_layer].uv.x - u_min) / u_span
            self.assertAlmostEqual(local_u, 0.75, places=3)

        # Second nudge (+0.25) accumulates across autocuts to +0.50 visual right shift -> x=0 samples u=0.50
        self.assertEqual(bpy.ops.tss.nudge_phase(shift_u=0.25, shift_v=0.0), {"FINISHED"})
        bm = bmesh.from_edit_mesh(beam.data)
        uv_layer = bm.loops.layers.uv.active
        for l in (l for f in bm.faces for l in f.loops if abs((beam.matrix_world @ l.vert.co).x) < 1e-4):
            self.assertAlmostEqual((l[uv_layer].uv.x - u_min) / u_span, 0.50, places=3)

        # '更新模型与UV' persists nudged phase
        bpy.ops.object.mode_set(mode="OBJECT")
        res_sync = apply_trim_sync_to_object(beam, layout, remainder_mode="FIT_NEAREST", keep_uv_in_01=True)
        self.assertTrue(res_sync["ok"], res_sync)
        self.assertTrue(check_object_trim_health(beam, layout, keep_uv_in_01=True)["healthy"])
        uv_data = beam.data.uv_layers.active.data
        for poly in beam.data.polygons:
            for li in poly.loop_indices:
                if abs((beam.matrix_world @ beam.data.vertices[beam.data.loops[li].vertex_index].co).x) < 1e-4:
                    self.assertAlmostEqual((uv_data[li].uv.x - u_min) / u_span, 0.50, places=3)

        # Nudging V on a horizontal TILE_U strip is safely rejected without breaking UV
        self.assertEqual(bpy.ops.tss.nudge_phase(shift_u=0.0, shift_v=0.25), {"CANCELLED"})

        # Reset phase restores default phase_mode == 0 and x=0 -> u=0.0
        self.assertEqual(bpy.ops.tss.reset_phase(), {"FINISHED"})
        pm_attr = beam.data.attributes.get(ATTR_FACE_PHASE_MODE)
        self.assertTrue(all(item.value == 0 for item in pm_attr.data))
        uv_data = beam.data.uv_layers.active.data
        for poly in beam.data.polygons:
            for li in poly.loop_indices:
                if abs((beam.matrix_world @ beam.data.vertices[beam.data.loops[li].vertex_index].co).x) < 1e-4:
                    self.assertAlmostEqual((uv_data[li].uv.x - u_min) / u_span, 0.0, places=3)

        # Guard: unmarked ordinary triangle must still be refused by apply_trim_sync
        tri = _make_mesh_object("OrdinaryTri", [[(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.5, 0.0, 0.5)]])
        assign_region_to_faces(tri, reg["id"], layout=layout, image=props.active_image)
        res_tri = apply_trim_sync_to_object(tri, layout)
        self.assertFalse(res_tri["ok"])


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestV0710SpatialPhase)
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
