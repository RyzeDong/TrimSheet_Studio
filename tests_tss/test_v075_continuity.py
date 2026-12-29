"""Check actual welded UV endpoints, retained topology and repeated updates."""
from pathlib import Path
import sys
import unittest

import bpy
import bmesh

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_v073_quick_turn as turns
from trim_sheet_studio.schema.mesh_attrs import ATTR_EDGE_AUTOCUT, ATTR_FACE_ORIENT
from trim_sheet_studio.viewport import batch_cache


def shared_uv(edge, uv):
    return [tuple(next(lp[uv].uv[:] for lp in f.loops if lp.vert == v) for v in edge.verts)
            for f in edge.link_faces]


class ContinuousMapping(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        turns.plugin.register()

    @classmethod
    def tearDownClass(cls):
        turns.plugin.unregister()

    def setUp(self):
        self.fixture = turns.QuickTurn()
        self.fixture.setUp()
        self.props = bpy.context.scene.tss_settings
        self.props.active_region_id = 4

    def strip(self, xs):
        mesh = bpy.data.meshes.new("Belt")
        mesh.from_pydata([(x, y, 0) for x in xs for y in (0, .25)], [],
                         [(i, i+2, i+3, i+1) for i in range(0, 2*len(xs)-2, 2)])
        obj = bpy.data.objects.new("Belt", mesh)
        bpy.context.collection.objects.link(obj)
        bpy.context.view_layer.objects.active = obj
        obj.select_set(True)
        self.assertTrue(turns.api.assign_faces_region(
            obj.name, list(range(len(xs)-1)), 4, image_name=self.fixture.image.name)["ok"])
        self.obj = obj
        bpy.ops.object.mode_set(mode="EDIT")

    def frame(self):
        self.strip([0, 12])
        self.sync()
        bpy.ops.mesh.select_mode(type="EDGE")
        bpy.ops.mesh.select_all(action="DESELECT")
        bm = turns.live()
        edge = next(e for e in bm.edges if all(v.co.x == 12 for v in e.verts))
        edge.select_set(True)
        bm.select_history.add(edge)
        bmesh.update_edit_mesh(self.obj.data)
        for length in (5, 12, 5):
            self.fixture.turn(length)
        bpy.ops.mesh.select_mode(type="FACE")
        bpy.ops.mesh.select_all(action="SELECT")

    def sync(self, **kwargs):
        self.assertEqual(bpy.ops.tss.apply_trim_sync(selected_only=False, **kwargs), {"FINISHED"})

    def test_existing_12_by_5_frame_and_local_resync(self):
        self.frame()
        self.assertEqual(len(turns.live().faces), 14)
        self.props.auto_resize_continuous = True
        self.assertTrue(self.props.keep_uv_in_01)
        before = turns.snapshot()
        preview = turns.api.preview_trim_cuts(self.obj.name, image_name=self.fixture.image.name)
        self.assertEqual(preview["planned_cut_segments"], 0)
        self.assertEqual(before, turns.snapshot())
        self.sync()
        bm = turns.live()
        self.assertEqual((len(bm.verts), len(bm.edges), len(bm.faces)), (16, 24, 8))
        self.assertFalse(any(e[bm.edges.layers.int[ATTR_EDGE_AUTOCUT]] for e in bm.edges))
        uv = bm.loops.layers.uv.active
        joined = [e for e in bm.edges if e.is_contiguous and
                  all(abs(v.co.y - e.verts[0].co.y) < 1e-6 for v in e.verts)]
        self.assertEqual(len(joined), 4)
        for edge in joined:
            a, b = shared_uv(edge, uv)
            self.assertEqual(a, b)
        self.assertAlmostEqual(max(lp[uv].uv.x for f in bm.faces for lp in f.loops), 2.875)
        self.assertTrue(batch_cache.rebuild_cache_safe()["health_report"]["healthy"])
        fixed = turns.snapshot()
        self.sync()
        self.assertEqual(fixed, turns.snapshot())
        bpy.ops.mesh.select_all(action="DESELECT")
        bm = turns.live()
        side = max(bm.faces, key=lambda f: (f.calc_center_median().x, f.calc_area()))
        side.select_set(True)
        self.assertEqual(bpy.ops.tss.apply_trim_sync(), {"FINISHED"})
        self.assertEqual(fixed, turns.snapshot())
        self.props.keep_uv_in_01 = False
        self.props.auto_resize_single = True
        self.sync()
        bm = turns.live()
        uv = bm.loops.layers.uv.active
        self.assertEqual(len(bm.faces), 14)
        for f in bm.faces:
            for lp in f.loops:
                self.assertTrue(0 <= lp[uv].uv.x <= 1)
                self.assertTrue(.5 <= lp[uv].uv.y <= .5625)
        self.props.auto_resize_continuous = True
        self.sync()
        self.assertEqual(fixed, turns.snapshot())

    def test_flipped_hand_divisions_share_uv(self):
        self.strip([0, 4, 12])
        bm = turns.live()
        for f in bm.faces:
            f[bm.faces.layers.int[ATTR_FACE_ORIENT]] = 4
        self.props.auto_resize_continuous = True
        self.sync()
        bm = turns.live()
        self.assertEqual(len(bm.faces), 2)
        uv = bm.loops.layers.uv.active
        edge, = [e for e in bm.edges if e.is_contiguous]
        a, b = shared_uv(edge, uv)
        self.assertEqual(a, b)
        for f in bm.faces:
            for loop in f.loops:
                self.assertAlmostEqual(loop[uv].uv.x, 3 - loop.vert.co.x / 4)

    def test_mirror_still_needs_boundaries(self):
        self.props.auto_resize_continuous = True
        self.strip([0, 12])
        self.sync(repeat_mode="MIRROR")
        bm = turns.live()
        self.assertEqual(len(bm.faces), 3)
        for edge in bm.edges:
            if edge.is_contiguous:
                a, b = shared_uv(edge, bm.loops.layers.uv.active)
                self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main(argv=[__file__], verbosity=2)
