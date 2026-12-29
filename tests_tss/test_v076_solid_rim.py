"""Exercise solid wall mapping, selection, region changes and real cut rings."""

from pathlib import Path
import sys
import unittest

import bpy
import bmesh

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_v075_continuity as continuity
from test_v073_quick_turn import live, plugin, snapshot, layout_service
from trim_sheet_studio.core.health_checker import check_object_trim_health
from trim_sheet_studio.schema.mesh_attrs import (
    ATTR_EDGE_AUTOCUT, ATTR_FACE_ORIENT, ATTR_FACE_REGION_ID, ATTR_FACE_RIM, get_bmesh_layers,
)


def rounded_shell():
    # Successive edge splits may differ by a float32 ULP. Compare both
    # geometry and UVs, with each face uniquely identified by its corners.
    return sorted(sorted(tuple(round(x, 5) for x in (*co, *uv)) for co, uv in f)
                  for f in snapshot())


def cap_snapshot():
    bm = live()
    layers = get_bmesh_layers(bm)
    uv = bm.loops.layers.uv.active
    return sorted((f[layers[ATTR_FACE_REGION_ID]], f.material_index,
                   sorted((lp.vert.co[:], lp[uv].uv[:]) for lp in f.loops))
                  for f in bm.faces if abs(f.normal.z) > .99)


class SolidRim(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        plugin.register()

    @classmethod
    def tearDownClass(cls):
        plugin.unregister()

    def setUp(self):
        fixture = continuity.ContinuousMapping()
        fixture.setUp()
        fixture.frame()
        self.obj, self.props = fixture.obj, fixture.props
        self.sync = fixture.sync

    def solid(self, depth, single=False, **kwargs):
        if single:
            self.props.auto_resize_single = True
        else:
            self.props.auto_resize_continuous = True
        self.sync()
        bpy.ops.mesh.select_all(action="SELECT")
        self.assertEqual(bpy.ops.tss.trim_solidify(thickness_m=depth, **kwargs), {"FINISHED"})

    def report(self):
        return check_object_trim_health(
            self.obj, layout_service.get_layout(scene=bpy.context.scene),
            keep_uv_in_01=self.props.effective_uv_limit,
            sheet_layouts=layout_service.build_sheet_layout_map(),
        )

    def check_shell(self, count):
        bm = live()
        self.assertEqual(len(bm.faces), count)
        self.assertTrue(all(len(f.verts) == 4 and f.calc_area() > 0 for f in bm.faces))
        self.assertTrue(all(e.is_contiguous for e in bm.edges))
        self.assertEqual(len(bm.verts) - len(bm.edges) + count, 0)

    def select(self, part="ALL"):
        self.assertEqual(bpy.ops.tss.select_rim(part=part), {"FINISHED"})
        faces = [f for f in live().faces if f.select]
        self.assertTrue(faces and all(abs(f.normal.z) < .01 for f in faces))
        return len(faces)

    def assign(self, rid):
        self.assertEqual(bpy.ops.tss.assign_region(region_id=rid), {"FINISHED"})

    def test_continuous_replace_and_shared_endpoints(self):
        self.solid(.12)
        h = self.report()
        self.assertEqual(len(h["density_errors"]), 16)
        self.assertIn("#6", h["rim_hints"][0])
        before = cap_snapshot()
        self.assertEqual(self.select(), 16)
        self.assign(6)
        self.assertEqual(before, cap_snapshot())
        self.assertTrue(self.report()["healthy"])
        fixed = snapshot()
        for _ in range(2):
            self.assertEqual(bpy.ops.tss.apply_trim_sync(), {"FINISHED"})
            self.assertEqual(fixed, snapshot())
        self.sync()
        self.check_shell(32)
        bm = live()
        layers = get_bmesh_layers(bm)
        self.assertFalse(any(e[layers[ATTR_EDGE_AUTOCUT]] for e in bm.edges))
        self.assertAlmostEqual(min(v.co.z for v in bm.verts), -.12)
        uv = bm.loops.layers.uv.active
        density = self.report()["density_px_per_m"]
        for i, f in enumerate(bm.faces):
            if f[layers[ATTR_FACE_RIM]]:
                self.assertAlmostEqual(density[i][0], 512, delta=.01)
                self.assertAlmostEqual(density[i][1], 500, delta=.01)
        # The outer perimeter is 34m, the inner perimeter is 32m.
        # One UV island boundary per loop, no per-corner phase resets.
        for role, cycles in [(1, 8.5), (2, 8)]:
            faces = {f for f in bm.faces if f[layers[ATTR_FACE_RIM]] == role}
            us = [lp[uv].uv.x for f in faces for lp in f.loops]
            self.assertAlmostEqual(max(us) - min(us), cycles, places=5)
            jumps = 0
            for e in bm.edges:
                if all(f in faces for f in e.link_faces):
                    a, b = continuity.shared_uv(e, uv)
                    jumps += a != b
            self.assertEqual(jumps, 1)
        self.select()
        self.assign(4)
        self.assertFalse(self.report()["healthy"])
        self.assign(6)
        self.assertTrue(self.report()["healthy"])

    def test_tube_ends_unroll_as_two_rectangular_strips(self):
        fixture = continuity.ContinuousMapping()
        fixture.setUp()
        fixture.props.auto_resize_continuous = True
        fixture.strip([0, 4])
        fixture.sync()
        bpy.ops.mesh.select_mode(type="FACE")
        bpy.ops.mesh.select_all(action="SELECT")
        self.assertEqual(bpy.ops.tss.strip_to_tube(segments=12, circumference_repeats=6), {"FINISHED"})
        self.assertEqual(bpy.ops.tss.trim_solidify(thickness_m=.125, side_region_id=6), {"FINISHED"})
        for attempt in range(3):
            if attempt:
                fixture.sync()
            bm = live()
            rim = get_bmesh_layers(bm)[ATTR_FACE_RIM]
            uv = bm.loops.layers.uv.active
            faces = {f for f in bm.faces if f[rim]}
            self.assertEqual(len(faces), 24)
            for f in faces:
                self.assertEqual(len({round(lp[uv].uv.x, 6) for lp in f.loops}), 2)
                self.assertEqual({lp[uv].uv.y for lp in f.loops}, {.625 + 2/2048, .65625 - 2/2048})
            joins = [e for e in bm.edges if e.is_contiguous and all(f in faces for f in e.link_faces)]
            self.assertEqual(len(joins), 24)
            self.assertEqual(sum(a != b for a, b in (continuity.shared_uv(e, uv) for e in joins)), 2)

    def test_missing_band_warns_without_moving_the_wall(self):
        self.solid(.10)
        before = snapshot()
        self.assertEqual(bpy.ops.tss.fix_issues(), {"CANCELLED"})
        self.assertEqual(snapshot(), before)
        self.assertIn("单独规划 10 cm", self.report()["rim_hints"][0])
        self.select()
        self.assign(6)
        self.assertEqual(len(self.report()["density_errors"]), 16)
        # A 51px strip is the nearest integer width to 10 cm at 512px/m.
        layout = layout_service.get_layout(scene=bpy.context.scene)
        layout["regions"].append(dict(id=11, name="Side", tile_mode="TILE_U",
                                      rect_uv=[0, .65625, 1, .65625 + 51 / 2048]))
        layout_service.save_layout(layout, image=self.props.active_image)
        self.assign(11)
        self.sync()
        self.check_shell(32)
        self.assertTrue(self.report()["healthy"])
        self.assertAlmostEqual(min(v.co.z for v in live().verts), -.10)

    def test_single_cuts_are_reversible(self):
        self.solid(.125, single=True, side_region_enum="6")
        self.check_shell(56)
        self.sync()
        self.assertTrue(self.report()["healthy"])
        fixed = rounded_shell()
        self.assertTrue(all(0 <= x <= 1 for f in snapshot() for _, uv in f for x in uv))
        self.select()
        self.assign(6)
        self.assertTrue(self.report()["healthy"])
        self.sync()
        self.assertEqual(len(fixed), len(live().faces))
        self.assertEqual(fixed, rounded_shell())
        self.props.auto_resize_continuous = True
        self.sync()
        self.check_shell(32)
        self.assertTrue(self.report()["healthy"])

    def test_protected_cut_and_secondary_uv(self):
        self.solid(.125, single=True, side_region_id=6)
        self.sync()
        bm = live()
        layers = get_bmesh_layers(bm)
        cut = next(e for e in bm.edges if e[layers[ATTR_EDGE_AUTOCUT]]
                   and all(f[layers[ATTR_FACE_RIM]] for f in e.link_faces))
        cut.seam = True
        seam = {v.co[:] for v in cut.verts}
        bmesh.update_edit_mesh(self.obj.data)
        self.props.auto_resize_continuous = True
        self.sync()
        bm = live()
        self.assertTrue(any(e.seam and {v.co[:] for v in e.verts} == seam for e in bm.edges))
        self.check_shell(36)
        self.select()
        bpy.ops.object.mode_set(mode="OBJECT")
        data = self.obj.data
        light = data.uv_layers.new(name="Lightmap")
        data.uv_layers.active = light
        for item in light.data:
            item.uv = (.123, .456)
        bpy.ops.object.mode_set(mode="EDIT")
        self.assign(4)
        self.assign(6)
        bm = live()
        uv = bm.loops.layers.uv["Lightmap"]
        for f in bm.faces:
            for lp in f.loops:
                self.assertAlmostEqual(lp[uv].uv.x, .123)
                self.assertAlmostEqual(lp[uv].uv.y, .456)
        self.assertTrue(self.report()["healthy"])

    def test_inner_outer_and_flip(self):
        self.solid(.25, split_outer_inner=True, inner_thickness_m=.125, flip_direction=True)
        before = cap_snapshot()
        self.assertEqual(self.select("INNER"), 4)
        self.assign(6)
        self.assertEqual(self.select("OUTER"), 12)
        self.assign(5)
        self.assertEqual(cap_snapshot(), before)
        self.check_shell(32)
        layers = get_bmesh_layers(live())
        for f in live().faces:
            role = f[layers[ATTR_FACE_RIM]]
            self.assertEqual(f[layers[ATTR_FACE_REGION_ID]], {0: 4, 1: 5, 2: 6}[role])
            if role:
                self.assertAlmostEqual(max(v.co.z for v in f.verts), .25 if role == 1 else .125)

    def test_vertical_strip_swap_and_invalid_id(self):
        self.solid(.125, side_region_id=6)
        self.select()
        original = snapshot()
        self.assertEqual(bpy.ops.tss.assign_region(region_id=99), {"CANCELLED"})
        self.assertEqual(snapshot(), original)
        layout = layout_service.get_layout(scene=bpy.context.scene)
        layout["regions"].append(dict(id=21, name="Vertical", tile_mode="TILE_V",
                                      rect_uv=[0, 0, .03125, 1]))
        layout_service.save_layout(layout, image=self.props.active_image)
        self.assign(21)
        self.assertTrue(self.report()["healthy"])
        self.assertTrue(any(v > 1 for f in snapshot() for _, (u, v) in f))
        self.assign(6)
        self.assertEqual(original, snapshot())

    def test_legacy_closed_frame_wrongly_rotated_end_pieces(self):
        self.solid(.12)
        bm = live()
        layers = get_bmesh_layers(bm)
        for f in bm.faces:
            if f[layers[ATTR_FACE_RIM]] and f.calc_area() < .04:
                f[layers[ATTR_FACE_ORIENT]] = (f[layers[ATTR_FACE_ORIENT]] + 1) % 4
        bm.faces.layers.int.remove(layers[ATTR_FACE_RIM])
        bmesh.update_edit_mesh(self.obj.data)
        bpy.ops.object.mode_set(mode="OBJECT")
        bpy.ops.object.mode_set(mode="EDIT")
        self.assertEqual(self.select(), 16)
        self.assign(6)
        self.sync()
        self.check_shell(32)
        self.assertTrue(self.report()["healthy"])


if __name__ == "__main__":
    unittest.main(argv=[__file__], verbosity=2)
