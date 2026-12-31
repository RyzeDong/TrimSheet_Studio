"""Circular modeling safety, UV continuity and layout split regressions."""
import math
import sys
import unittest
from pathlib import Path

import bmesh
import bpy

root = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(root), str(root / "tests_tss")]
import test_v084_circular_modeling as fixture
from trim_sheet_studio.core.transaction import metric_matrix

ops = bpy.ops.tss


def live(obj):
    return bmesh.from_edit_mesh(obj.data)


def edit(obj, select=True):
    bpy.ops.object.mode_set(mode="EDIT")
    bpy.ops.mesh.select_all(action="SELECT" if select else "DESELECT")
    return live(obj)


def uv_splits(bm):
    layer = bm.loops.layers.uv.active
    return sum(
        len({tuple(round(x, 5) for x in lp[layer].uv) for lp in v.link_loops}) > 1
        for v in bm.verts
    )


def uv_snapshot(bm):
    uv = bm.loops.layers.uv.active
    return sorted(
        (tuple(round(x, 5) for x in lp.vert.co), tuple(round(x, 5) for x in lp[uv].uv))
        for f in bm.faces for lp in f.loops
    )


class CircleSafety(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.plugin.register()

    @classmethod
    def tearDownClass(cls):
        fixture.plugin.unregister()

    def test_wire_is_preserved(self):
        for op in (ops.circular_disc, ops.circular_ring):
            with self.subTest(op=op.idname()):
                fixture._reset_scene()
                obj = fixture._add_plane("Sheet", 4, .5)
                bm = edit(obj)
                ends = [(8, 0, 0), (9, 0, 0)]
                edge = bm.edges.new(tuple(bm.verts.new(pt) for pt in ends))
                edge.select_set(False)
                edge.hide_set(op.idname() == "TSS_OT_circular_ring")
                bmesh.update_edit_mesh(obj.data)
                self.assertTrue(edge.is_wire and not edge.select)
                self.assertEqual(op(), {"FINISHED"})
                remaining = [v for e in live(obj).edges if e.is_wire for v in e.verts]
                self.assertEqual(sorted(tuple(v.co) for v in remaining), ends)

    def test_units(self):
        for op in (ops.circular_disc, ops.circular_ring):
            for in_edit in (False, True):
                with self.subTest(op=op.idname(), edit=in_edit):
                    fixture._reset_scene()
                    scene = bpy.context.scene
                    scene.unit_settings.system = "METRIC"
                    scene.unit_settings.scale_length = .01
                    scene.cursor.location = (10, 20, 0)
                    if in_edit:
                        edit(fixture._add_plane("Sheet", 4, .5), select=False)
                    self.assertEqual(op(override_radius=True, radius_m=.5), {"FINISHED"})
                    obj = bpy.context.active_object
                    verts = ([v for v in live(obj).verts if v.select] if in_edit else obj.data.vertices)
                    xs = [(metric_matrix(obj) @ v.co).x for v in verts]
                    center = (max(xs) + min(xs)) / 2
                    diameter = max(xs) - min(xs)
                    self.assertAlmostEqual(center, .1, places=4)
                    expected = 1.0 if op.idname() == "TSS_OT_circular_disc" else 1.5
                    self.assertAlmostEqual(diameter, expected, places=4)

    def test_seam_phase(self):
        for n in (6, 32):
            with self.subTest(segments=n):
                fixture._reset_scene()
                obj = fixture._add_plane("Sheet", 4, .5)
                edit(obj)
                self.assertEqual(ops.circular_ring(segments=n, snap_to_period=True), {"FINISHED"})
                bm = live(obj)
                u0, _, u1, _ = fixture._uv_bounds(bm, bm.faces)
                # The 4 m strip is one full-width period on this 2048 px atlas.
                self.assertLess(abs(1 - (u1 - u0)) * 2048, .01)

    def test_partial_update(self):
        for kind, count in (("disc", 1), ("ring", 1), ("ring", 2)):
            with self.subTest(kind=kind, faces=count):
                fixture._reset_scene()
                if kind == "disc":
                    bpy.context.scene.tss_settings.active_region_id = 9
                    result = ops.circular_disc(segments=32, override_radius=True, radius_m=.45)
                else:
                    result = ops.circular_ring(segments=32, override_radius=True, radius_m=.55)
                self.assertEqual(result, {"FINISHED"})
                obj = bpy.context.active_object
                edit(obj)
                bpy.ops.mesh.select_mode(type="FACE")
                bpy.ops.mesh.select_all(action="DESELECT")
                bm = live(obj)
                bm.faces.ensure_lookup_table()
                for i in range(5, 5 + count):
                    bm.faces[i].select_set(True)
                bmesh.update_edit_mesh(obj.data)
                before = uv_splits(bm)
                original = uv_snapshot(bm)
                self.assertEqual(ops.apply_trim_sync(selected_only=True), {"FINISHED"})
                self.assertEqual(uv_splits(live(obj)), before)
                self.assertEqual(uv_snapshot(live(obj)), original)

    def test_non_uniform_match(self):
        fixture._reset_scene()
        ops.circular_ring(segments=32, override_radius=True, radius_m=.65,
                          override_width=True, width_m=.5)
        ring = bpy.context.active_object
        bpy.context.scene.tss_settings.active_region_id = 9
        ops.circular_disc(segments=32, override_radius=True, radius_m=.25)
        disc = bpy.context.active_object
        disc.scale = (2., 1., 1.)
        bpy.context.view_layer.update()
        before = tuple(disc.dimensions)
        ring.select_set(True)
        result = ops.match_ring_disc(direction="DISC_TO_RING")
        bpy.context.view_layer.update()
        self.assertEqual(result, {"CANCELLED"})
        self.assertEqual(tuple(disc.dimensions), before)

    def test_multi_period_resync(self):
        # Seven repeats on six quads replaces every face on each dissolve/recut.
        fixture._reset_scene()
        obj = fixture._add_plane("Seven", 28, .5)
        edit(obj)
        self.assertEqual(ops.circular_ring(segments=6), {"FINISHED"})
        original = uv_snapshot(live(obj))
        for _ in range(3):
            bpy.ops.mesh.select_all(action="DESELECT")
            bm = live(obj)
            bm.faces.ensure_lookup_table()
            bm.faces[4].select_set(True)
            bmesh.update_edit_mesh(obj.data)
            self.assertEqual(ops.apply_trim_sync(selected_only=True), {"FINISHED"})
            bm = live(obj)
            self.assertEqual(uv_snapshot(bm), original)
            uv = bm.loops.layers.uv.active
            spans = [[lp[uv].uv.x for lp in f.loops] for f in bm.faces]
            self.assertAlmostEqual(sum(max(u) - min(u) for u in spans), 7, places=5)

    def test_mirror_and_unsnapped(self):
        for mirror in (True, False):
            with self.subTest(mirror=mirror):
                img, layout = fixture._reset_scene()
                if mirror:
                    region = next(r for r in layout["regions"] if r["id"] == 3)
                    region["rules"] = {"role": "TILE_U", "repeat": "MIRROR"}
                    fixture.layout_service.save_layout(layout, image=img)
                obj = fixture._add_plane("Sheet", 4, .5)
                edit(obj)
                self.assertEqual(ops.circular_ring(segments=6, snap_to_period=mirror), {"FINISHED"})
                bm = live(obj)
                if mirror:
                    self.assertEqual(uv_splits(bm), 0)
                    self.assertEqual({f[bm.faces.layers.int["tss_ring_periods"]] for f in bm.faces}, {2})
                else:
                    u0, _, u1, _ = fixture._uv_bounds(bm, bm.faces)
                    self.assertAlmostEqual(u1 - u0, 3 / math.pi, places=5)

    def test_match_isolates_linked_mesh(self):
        for in_edit in (False, True):
            with self.subTest(edit=in_edit):
                fixture._reset_scene()
                ops.circular_ring(segments=32, override_radius=True, radius_m=.65)
                ring = bpy.context.active_object
                bpy.context.scene.tss_settings.active_region_id = 9
                ops.circular_disc(segments=32, override_radius=True, radius_m=.25)
                disc = bpy.context.active_object
                other = disc.copy()
                bpy.context.scene.collection.objects.link(other)
                other.select_set(False)
                ring.select_set(True)
                if in_edit:
                    edit(disc)
                self.assertEqual(ops.match_ring_disc(make_single_user=True), {"FINISHED"})
                self.assertNotEqual(disc.data, other.data)
                if in_edit:
                    self.assertEqual(disc.mode, "EDIT")
                    bpy.ops.object.mode_set(mode="OBJECT")
                self.assertAlmostEqual(other.dimensions.x, .5, places=5)
                self.assertAlmostEqual(disc.dimensions.x, .8, places=5)

    def test_partial_update_leaves_other_island_alone(self):
        fixture._reset_scene()
        bpy.context.scene.tss_settings.active_region_id = 9
        ops.circular_disc(segments=16, override_radius=True, radius_m=.25)
        obj = bpy.context.active_object
        edit(obj, select=False)
        bpy.context.scene.cursor.location = (4, 0, 0)
        self.assertEqual(ops.circular_disc(segments=16), {"FINISHED"})
        bm = live(obj)
        uv = bm.loops.layers.uv.active
        for face in bm.faces:
            if face.calc_center_median().x > 2:
                for lp in face.loops:
                    lp[uv].uv.x += .02
        bpy.ops.mesh.select_all(action="DESELECT")
        bm = live(obj)
        next(f for f in bm.faces if f.calc_center_median().x < 2).select_set(True)
        bmesh.update_edit_mesh(obj.data)
        original = uv_snapshot(bm)
        self.assertEqual(ops.apply_trim_sync(selected_only=True), {"FINISHED"})
        self.assertEqual(uv_snapshot(live(obj)), original)

    def test_excessive_cuts_leave_mesh_unchanged(self):
        fixture._reset_scene()
        obj = fixture._add_plane("LongStrip", 40000, .5)
        bm = edit(obj)
        original = sorted(tuple(v.co) for v in bm.verts)
        self.assertEqual(ops.circular_ring(segments=32), {"CANCELLED"})
        self.assertEqual(sorted(tuple(v.co) for v in live(obj).verts), original)

    def test_bevel_split(self):
        for axis, sides in (("HORIZONTAL", ["LEFT", "RIGHT"]), ("VERTICAL", ["BOTTOM", "TOP"])):
            with self.subTest(axis=axis):
                img, layout = fixture._reset_scene()
                src = layout["regions"][0]
                src["ai_meta"]["bevel_edges"] = sides[:]
                saved, child = fixture.layout_service.split_region(
                    layout, src["id"], direction=axis, image=img
                )
                first = next(r for r in saved["regions"] if r["id"] == src["id"])
                self.assertEqual([r["ai_meta"]["bevel_edges"] for r in (first, child)],
                                 [[sides[0]], [sides[1]]])


if __name__ == "__main__":
    unittest.main(argv=[__file__], verbosity=2)
