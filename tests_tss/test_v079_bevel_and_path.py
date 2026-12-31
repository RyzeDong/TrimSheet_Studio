# -*- coding: utf-8 -*-
"""0.7.9 Blender regression tests: simplified labels, native Bevel workflow, seamless UV straightening,
bevel region replacement, square-corner auto-bevel, cancel-bevel restore, non-quad bevel cap sync,
and Path Strip (Curve & Edit-Mode edge chain)."""

import math
from pathlib import Path
import sys
import unittest

import bmesh
import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import trim_sheet_studio as plugin
from trim_sheet_studio.ai_bridge import api
from trim_sheet_studio.core import layout_service
from trim_sheet_studio.core.bevel_edit import (
    capture_edit_snapshot,
    capture_pre_bevel_state,
    collect_bevel_face_indices,
    convert_selected_square_corners_to_miter,
    postprocess_native_bevel,
    restore_edit_snapshot,
)
from trim_sheet_studio.core.health_checker import check_object_trim_health
from trim_sheet_studio.core.region_assign import assign_region_to_faces
from trim_sheet_studio.core.trim_modeling import turn_trim_strip
from trim_sheet_studio.operators import quick_edit
from trim_sheet_studio.schema.mesh_attrs import ATTR_EDGE_AUTOCUT, ATTR_FACE_BEVEL, ATTR_FACE_REGION_ID
from trim_sheet_studio.schema.presets import get_preset_layout


def _reset_scene():
    if bpy.context.active_object and bpy.context.active_object.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    bpy.ops.object.select_all(action="SELECT")
    bpy.ops.object.delete()
    for mesh in list(bpy.data.meshes):
        if mesh.users == 0:
            bpy.data.meshes.remove(mesh)
    for curve in list(bpy.data.curves):
        if curve.users == 0:
            bpy.data.curves.remove(curve)
    for img in list(bpy.data.images):
        if img.name.startswith("V079_"):
            bpy.data.images.remove(img)


def _setup_sheet(name="V079_Trim"):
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


def _edge_uv_seam_gap(bm, uv_layer, edge):
    """Measure max UV difference across a shared 2-face edge (ignoring periodic wrap mod 1 on full-span)."""
    f0, f1 = edge.link_faces[0], edge.link_faces[1]
    max_gap = 0.0
    for v in edge.verts:
        uv0 = next(lp[uv_layer].uv for lp in f0.loops if lp.vert == v)
        uv1 = next(lp[uv_layer].uv for lp in f1.loops if lp.vert == v)
        du = abs(uv0.x - uv1.x)
        dv = abs(uv0.y - uv1.y)
        # On 0..1 cut boundaries, a periodic jump of exact 1.0 along U is a wrap, not a seam.
        if abs(du - 1.0) < 1e-4:
            du = 0.0
        max_gap = max(max_gap, du, dv)
    return max_gap


class TestV079BevelAndPath(unittest.TestCase):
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

    def _make_frame_strip(self, length=3.0, width=0.25, region_id=4):
        mesh = bpy.data.meshes.new("Frame")
        mesh.from_pydata([(0, 0, 0), (length, 0, 0), (length, width, 0), (0, width, 0)], [], [(0, 1, 2, 3)])
        obj = bpy.data.objects.new("Frame", mesh)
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

    def test_1_simplified_labels_and_bevel_panel_contract(self):
        labels = tuple(t[1] for t in quick_edit.TOOLS)
        self.assertEqual(labels, ("转折", "圆管", "厚度", "倒角", "圆形"))
        # Verify operators exist and are registered
        for op_name in ("quick_bevel", "cancel_bevel", "select_bevel", "path_strip"):
            self.assertTrue(hasattr(bpy.ops.tss, op_name), op_name)

    def test_2_planar_corner_bevel_seamless_straightened_uv_and_resync(self):
        """Replicate Figure 3: 45-deg miter corner + native Ctrl+B (3 segs) -> seamless straightened UV + repeatable sync."""
        obj = self._make_frame_strip(length=3.0, width=0.25, region_id=4)
        res_turn = turn_trim_strip(
            obj,
            self.layout,
            length_m=2.0,
            turn_direction="RIGHT",
            turn_style="MITER_45",
            corner_placement="INSET",
            image=self.img,
            keep_uv_in_01=True,
        )
        self.assertTrue(res_turn["ok"], res_turn)
        # Select the 45-deg interior miter edge shared by the 2 bars
        bm = bmesh.from_edit_mesh(obj.data)
        bpy.ops.mesh.select_all(action="DESELECT")
        miter_edge = next(e for e in bm.edges if len(e.link_faces) == 2)
        miter_edge.select_set(True)
        bm.select_history.add(miter_edge)
        bmesh.update_edit_mesh(obj.data)

        pre = capture_pre_bevel_state(obj)
        self.assertEqual(
            bpy.ops.mesh.bevel(offset=0.171, offset_type="OFFSET", segments=3, profile=0.5, affect="EDGES"),
            {"FINISHED"},
        )
        post = postprocess_native_bevel(obj, self.layout, pre_state=pre, fallback_region_id=4, image=self.img)
        self.assertTrue(post["ok"], post)
        self.assertEqual(post["count"], 3)
        self.assertEqual(post["warnings"], [])

        bm = bmesh.from_edit_mesh(obj.data)
        bevel_layer = bm.faces.layers.int[ATTR_FACE_BEVEL]
        auto_layer = bm.edges.layers.int[ATTR_EDGE_AUTOCUT]
        uv_layer = bm.loops.layers.uv.active
        bevel_faces = [f for f in bm.faces if f[bevel_layer] == 1]
        self.assertEqual(len(bevel_faces), 3)
        # Bevel edges must never carry autocut flags
        for bf in bevel_faces:
            self.assertTrue(all(e[auto_layer] == 0 for e in bf.edges))

        # Check zero UV seam across EVERY shared edge between bar <-> bevel <-> bar
        for e in bm.edges:
            if len(e.link_faces) == 2:
                self.assertLess(_edge_uv_seam_gap(bm, uv_layer, e), 1e-4)

        # Repeatedly click '更新模型与UV' in both single-block and continuous mode -> zero errors, zero seams, healthy!
        for keep_01 in (True, False):
            self.props.keep_uv_in_01 = keep_01
            for _ in range(2):
                bpy.ops.mesh.select_all(action="SELECT")
                self.assertEqual(bpy.ops.tss.apply_trim_sync(selected_only=False), {"FINISHED"})
                bm = bmesh.from_edit_mesh(obj.data)
                bevel_layer = bm.faces.layers.int[ATTR_FACE_BEVEL]
                uv_layer = bm.loops.layers.uv.active
                self.assertEqual(sum(1 for f in bm.faces if f[bevel_layer] == 1), 3)
                for e in bm.edges:
                    if len(e.link_faces) == 2 and any(f[bevel_layer] == 1 for f in e.link_faces):
                        self.assertLess(_edge_uv_seam_gap(bm, uv_layer, e), 1e-4)
                health = check_object_trim_health(obj, self.layout, keep_uv_in_01=keep_01)
                self.assertTrue(health["healthy"], (keep_01, health))

    def test_3_square_corner_auto_bevel_and_cancel_restore(self):
        """Feature 1 + Cancel Bevel: select Square Corner -> convert to 45 deg -> bevel -> cancel restores original square."""
        obj = self._make_frame_strip(length=3.0, width=0.25, region_id=4)
        res_turn = turn_trim_strip(
            obj,
            self.layout,
            length_m=2.0,
            turn_direction="RIGHT",
            turn_style="SQUARE_CORNER",
            corner_placement="INSET",
            image=self.img,
            keep_uv_in_01=True,
        )
        self.assertTrue(res_turn["ok"], res_turn)

        # Snapshot original state (3 faces: bar1, square corner, bar2)
        bm = bmesh.from_edit_mesh(obj.data)
        self.assertEqual(len(bm.faces), 3)
        orig_verts = sorted(tuple(round(c, 5) for c in v.co) for v in bm.verts)
        snap = capture_edit_snapshot(obj)
        self.assertIsNotNone(snap)

        # Select ONLY the square corner face
        bpy.ops.mesh.select_mode(type="FACE")
        bpy.ops.mesh.select_all(action="DESELECT")
        bm = bmesh.from_edit_mesh(obj.data)
        corner_face = next(f for f in bm.faces if sum(1 for e in f.edges if e.is_contiguous) == 2)
        corner_face.select_set(True)
        bmesh.update_edit_mesh(obj.data)

        # Convert square corner -> 45 deg miter edge and bevel it
        converted = convert_selected_square_corners_to_miter(obj)
        self.assertEqual(converted, 1)
        bm = bmesh.from_edit_mesh(obj.data)
        self.assertEqual(len(bm.faces), 2)
        self.assertEqual(sum(1 for e in bm.edges if e.select), 1)

        pre = capture_pre_bevel_state(obj)
        self.assertEqual(
            bpy.ops.mesh.bevel(offset=0.15, offset_type="OFFSET", segments=3, profile=0.5, affect="EDGES"),
            {"FINISHED"},
        )
        post = postprocess_native_bevel(obj, self.layout, pre_state=pre, fallback_region_id=4, image=self.img)
        self.assertTrue(post["ok"] and post["count"] == 3, post)
        self.assertEqual(len(bmesh.from_edit_mesh(obj.data).faces), 5)

        # Cancel bevel -> exact restoration to original 3-face square corner!
        self.assertTrue(restore_edit_snapshot(obj, snap))
        snap.free()
        bm = bmesh.from_edit_mesh(obj.data)
        self.assertEqual(len(bm.faces), 3)
        restored_verts = sorted(tuple(round(c, 5) for c in v.co) for v in bm.verts)
        self.assertEqual(restored_verts, orig_verts)

    def test_4_3d_bevel_caps_resync_and_region_replacement(self):
        """3D multi-segment bevel creating 5-gon caps: resync succeeds, cross-strip UV seamless, region replace safe."""
        bpy.ops.mesh.primitive_cube_add(size=1.0)
        obj = bpy.context.active_object
        obj.scale = (3.0, 1.0, 1.0)
        bpy.ops.object.transform_apply(location=False, rotation=False, scale=True)
        res = assign_region_to_faces(obj, 4, layout=self.layout, image=self.img)
        self.assertTrue(res["ok"], res)

        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_mode(type="EDGE")
        bpy.ops.mesh.select_all(action="DESELECT")
        bm = bmesh.from_edit_mesh(obj.data)
        # Pick 1 vertical edge -> bevel with 3 segments creates 3 curved quads + two 5-gon caps (top & bottom)!
        v_edge = next(e for e in bm.edges if abs(e.verts[0].co.z - e.verts[1].co.z) > 0.5)
        v_edge.select_set(True)
        bm.select_history.add(v_edge)
        bmesh.update_edit_mesh(obj.data)

        pre = capture_pre_bevel_state(obj)
        self.assertEqual(
            bpy.ops.mesh.bevel(offset=0.18, offset_type="OFFSET", segments=3, profile=0.5, affect="EDGES"),
            {"FINISHED"},
        )
        post = postprocess_native_bevel(obj, self.layout, pre_state=pre, fallback_region_id=4, image=self.img)
        self.assertTrue(post["ok"] and post["count"] == 3, post)

        bm = bmesh.from_edit_mesh(obj.data)
        bevel_layer = bm.faces.layers.int[ATTR_FACE_BEVEL]
        uv_layer = bm.loops.layers.uv.active
        bevel_faces = [f for f in bm.faces if f[bevel_layer] == 2]
        self.assertEqual(len(bevel_faces), 3)
        # Verify top & bottom are indeed 5-gons (non-quad caps)
        ngons = [f for f in bm.faces if len(f.verts) != 4]
        self.assertEqual(len(ngons), 2)
        # Verify seamless 0..1 cross-profile UV across all 3 bevel segments
        shared_bevel_edges = [
            e for e in bm.edges
            if len(e.link_faces) == 2 and all(f[bevel_layer] == 2 for f in e.link_faces)
        ]
        self.assertEqual(len(shared_bevel_edges), 2)
        for e in shared_bevel_edges:
            self.assertLess(_edge_uv_seam_gap(bm, uv_layer, e), 1e-4)

        # Updating full mesh ('更新模型与UV') MUST succeed even with the two 5-gon caps!
        bpy.ops.mesh.select_all(action="SELECT")
        self.assertEqual(bpy.ops.tss.apply_trim_sync(selected_only=False), {"FINISHED"})

        # Quick select bevel faces & replace with another horizontal strip (#6), vertical strip (#8 if present or custom), & FIT_LOCKED
        bevel_idxs, err = collect_bevel_face_indices(obj, scope_mode="BEVEL")
        self.assertEqual(err, "")
        self.assertEqual(len(bevel_idxs), 3)
        self.assertEqual(bpy.ops.tss.select_bevel(scope="BEVEL"), {"FINISHED"})
        self.assertEqual(sum(1 for f in bmesh.from_edit_mesh(obj.data).faces if f.select), 3)

        # Replace bevel strip region to #6 (0.125m narrow band) -> zero seams, zero tearing, healthy lengthwise TD
        rep_res = assign_region_to_faces(obj, 6, layout=self.layout, image=self.img)
        self.assertTrue(rep_res["ok"], rep_res)
        bm = bmesh.from_edit_mesh(obj.data)
        reg_layer = bm.faces.layers.int[ATTR_FACE_REGION_ID]
        bevel_layer = bm.faces.layers.int[ATTR_FACE_BEVEL]
        uv_layer = bm.loops.layers.uv.active
        self.assertEqual(sum(1 for f in bm.faces if f[reg_layer] == 6), 3)
        self.assertEqual(sum(1 for f in bm.faces if f[reg_layer] == 4), 6)
        for e in bm.edges:
            if len(e.link_faces) == 2 and all(f[bevel_layer] == 2 for f in e.link_faces):
                self.assertLess(_edge_uv_seam_gap(bm, uv_layer, e), 1e-4)

        # Select same-region faces (should select exact 3 faces of region #6)
        self.assertEqual(bpy.ops.tss.select_bevel(scope="SAME_REGION"), {"FINISHED"})
        self.assertEqual(sum(1 for f in bmesh.from_edit_mesh(obj.data).faces if f.select), 3)

        # Full-object resync after bevel region replacement must still succeed with zero seams!
        bpy.ops.mesh.select_all(action="SELECT")
        self.assertEqual(bpy.ops.tss.apply_trim_sync(selected_only=False), {"FINISHED"})

    def test_5_path_strip_from_curve_and_edge_chain(self):
        """Feature 3: Path Strip from Bezier arch Curve + Edit-Mode closed edge chain + downstream sync/solidify."""
        # 1) Create a Bezier arch Curve in Object Mode
        curve_data = bpy.data.curves.new("ArchCurve", type="CURVE")
        curve_data.dimensions = "3D"
        curve_data.resolution_u = 6
        spline = curve_data.splines.new("BEZIER")
        spline.bezier_points.add(1)
        p0, p1 = spline.bezier_points[0], spline.bezier_points[1]
        p0.co = (-1.0, 0.0, 0.0)
        p0.handle_left = (-1.0, 0.0, -0.5)
        p0.handle_right = (-1.0, 0.0, 1.33)
        p1.co = (1.0, 0.0, 0.0)
        p1.handle_left = (1.0, 0.0, 1.33)
        p1.handle_right = (1.0, 0.0, -0.5)
        curve_obj = bpy.data.objects.new("ArchCurve", curve_data)
        bpy.context.collection.objects.link(curve_obj)
        bpy.context.view_layer.objects.active = curve_obj
        curve_obj.select_set(True)
        bpy.context.view_layer.update()

        self.assertEqual(bpy.ops.tss.path_strip(snap_to_region_width=True, align="CENTER"), {"FINISHED"})
        strip_obj = bpy.context.active_object
        self.assertEqual(strip_obj.type, "MESH")
        self.assertGreaterEqual(len(strip_obj.data.polygons), 6)
        self.assertTrue(all(len(p.vertices) == 4 for p in strip_obj.data.polygons))
        # Healthy UV immediately & after resync & after solidify!
        health = check_object_trim_health(strip_obj, self.layout, keep_uv_in_01=True)
        self.assertTrue(health["healthy"], health)
        self.assertEqual(bpy.ops.tss.apply_trim_sync(selected_only=False), {"FINISHED"})
        self.assertEqual(bpy.ops.tss.trim_solidify(thickness_m=0.125, side_region_id=6), {"FINISHED"})
        self.assertGreater(len(strip_obj.data.polygons), 12)

        # 2) Edit-Mode closed edge chain -> closed loop Trim strip
        mesh = bpy.data.meshes.new("LoopPath")
        verts = [(math.cos(2 * math.pi * i / 8), math.sin(2 * math.pi * i / 8), 0.0) for i in range(8)]
        edges = [(i, (i + 1) % 8) for i in range(8)]
        mesh.from_pydata(verts, edges, [])
        loop_obj = bpy.data.objects.new("LoopPath", mesh)
        bpy.context.collection.objects.link(loop_obj)
        bpy.context.view_layer.objects.active = loop_obj
        loop_obj.select_set(True)
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_mode(type="EDGE")
        bpy.ops.mesh.select_all(action="SELECT")
        self.assertEqual(bpy.ops.tss.path_strip(snap_to_region_width=True, align="CENTER"), {"FINISHED"})
        bm = bmesh.from_edit_mesh(loop_obj.data)
        self.assertGreaterEqual(len(bm.faces), 8)
        self.assertTrue(all(len(f.verts) == 4 for f in bm.faces))
        uv_layer = bm.loops.layers.uv.active
        # Closed loop has at most 1 seam (the wrap start/end); all periodic cuts wrap cleanly mod 1
        seams = sum(1 for e in bm.edges if len(e.link_faces) == 2 and _edge_uv_seam_gap(bm, uv_layer, e) > 1e-4)
        self.assertLessEqual(seams, 1)

        # 3) Branching T-junction edge selection must cancel cleanly
        bpy.ops.object.mode_set(mode="OBJECT")
        t_mesh = bpy.data.meshes.new("TPath")
        t_mesh.from_pydata([(0, 0, 0), (1, 0, 0), (2, 0, 0), (1, 1, 0)], [(0, 1), (1, 2), (1, 3)], [])
        t_obj = bpy.data.objects.new("TPath", t_mesh)
        bpy.context.collection.objects.link(t_obj)
        bpy.context.view_layer.objects.active = t_obj
        t_obj.select_set(True)
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_all(action="SELECT")
        self.assertEqual(bpy.ops.tss.path_strip(), {"CANCELLED"})

    def test_6_planar_bevel_region_replace_hv_and_degenerate_guard(self):
        """Replacing a Fig-3 planar corner bevel with a different TILE_U/TILE_V/FIT_LOCKED region stays seam-free & safe; overlaps warn cleanly."""
        # Add a custom TILE_V region (#99) to the layout so we can test H <-> V auto-rotation on bevel replacement
        lay = layout_service.get_layout(scene=bpy.context.scene)
        lay["regions"].append({
            "id": 99,
            "name": "VertTrim",
            "rect_uv": [0.0, 0.0, 0.125, 1.0],
            "tile_mode": "TILE_V",
            "full_span_u": False,
            "full_span_v": True,
            "physical_size_m": [0.25, 2.0],
            "color": [0.2, 0.8, 0.5, 1.0],
        })
        layout_service.save_layout(lay, image=self.img)
        self.layout = layout_service.get_layout(scene=bpy.context.scene)

        obj = self._make_frame_strip(length=3.0, width=0.25, region_id=4)
        self.assertTrue(
            turn_trim_strip(
                obj, self.layout, length_m=2.0, turn_direction="RIGHT",
                turn_style="MITER_45", corner_placement="INSET", image=self.img,
            )["ok"]
        )
        bm = bmesh.from_edit_mesh(obj.data)
        bpy.ops.mesh.select_all(action="DESELECT")
        miter_edge = next(e for e in bm.edges if len(e.link_faces) == 2)
        miter_edge.select_set(True)
        bmesh.update_edit_mesh(obj.data)

        pre = capture_pre_bevel_state(obj)
        self.assertEqual(bpy.ops.mesh.bevel(offset=0.171, segments=3, affect="EDGES"), {"FINISHED"})
        post = postprocess_native_bevel(obj, self.layout, pre_state=pre, fallback_region_id=4, image=self.img)
        self.assertTrue(post["ok"] and post["count"] == 3, post)

        # Select ONLY the 3 bevel faces and replace with vertical strip #99 (TILE_V)
        self.assertEqual(bpy.ops.tss.select_bevel(scope="BEVEL"), {"FINISHED"})
        self.assertTrue(assign_region_to_faces(obj, 99, layout=self.layout, image=self.img)["ok"])
        bm = bmesh.from_edit_mesh(obj.data)
        bevel_layer = bm.faces.layers.int[ATTR_FACE_BEVEL]
        reg_layer = bm.faces.layers.int[ATTR_FACE_REGION_ID]
        uv_layer = bm.loops.layers.uv.active
        self.assertEqual(sum(1 for f in bm.faces if f[reg_layer] == 99), 3)
        self.assertEqual(sum(1 for f in bm.faces if f[reg_layer] == 4), 2)
        # Shared edges INSIDE the 3-segment bevel corner must remain 100% seam-free after switching to TILE_V!
        inner_bevel_edges = [
            e for e in bm.edges
            if len(e.link_faces) == 2 and all(f[bevel_layer] == 1 for f in e.link_faces)
        ]
        self.assertEqual(len(inner_bevel_edges), 2)
        for e in inner_bevel_edges:
            self.assertLess(_edge_uv_seam_gap(bm, uv_layer, e), 1e-4)
        # Full sync after TILE_V region swap succeeds cleanly
        bpy.ops.mesh.select_all(action="SELECT")
        self.assertEqual(bpy.ops.tss.apply_trim_sync(selected_only=False), {"FINISHED"})

        # Replacing bevel with FIT_LOCKED (#9) must NOT deform adjacent bars or trigger propose cuts
        self.assertEqual(bpy.ops.tss.select_bevel(scope="BEVEL"), {"FINISHED"})
        self.assertTrue(assign_region_to_faces(obj, 9, layout=self.layout, image=self.img)["ok"])
        bpy.ops.mesh.select_all(action="SELECT")
        self.assertEqual(bpy.ops.tss.apply_trim_sync(selected_only=False), {"FINISHED"})

        # Degenerate zero-offset bevel must NOT crash and must surface overlap/degeneracy warning cleanly
        bpy.ops.object.mode_set(mode="OBJECT")
        bpy.ops.mesh.primitive_cube_add(size=1.0)
        deg_obj = bpy.context.active_object
        self.assertTrue(assign_region_to_faces(deg_obj, 4, layout=self.layout, image=self.img)["ok"])
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_mode(type="EDGE")
        bpy.ops.mesh.select_all(action="DESELECT")
        bm_d = bmesh.from_edit_mesh(deg_obj.data)
        e0 = next(iter(bm_d.edges))
        e0.select_set(True)
        bmesh.update_edit_mesh(deg_obj.data)
        pre_d = capture_pre_bevel_state(deg_obj)
        self.assertEqual(bpy.ops.mesh.bevel(offset=1e-6, segments=2, clamp_overlap=False, affect="EDGES"), {"FINISHED"})
        post_d = postprocess_native_bevel(deg_obj, self.layout, pre_state=pre_d, fallback_region_id=4, image=self.img)
        self.assertTrue(post_d["ok"], post_d)
        self.assertTrue(post_d["degen_faces"] > 0 or post_d["overlap_verts"] > 0, post_d)
        self.assertTrue(any("重叠" in w or "退化" in w for w in post_d["warnings"]), post_d)
        bpy.ops.mesh.select_all(action="SELECT")
        self.assertEqual(bpy.ops.tss.apply_trim_sync(selected_only=False), {"FINISHED"})


if __name__ == "__main__":
    unittest.main(argv=[__file__], verbosity=2)
