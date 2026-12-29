"""Quick Turn outside dimensions and rectangular closure in an isolated Blender."""

from pathlib import Path
import sys
import unittest

import bmesh
import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import trim_sheet_studio as plugin
from trim_sheet_studio.ai_bridge import api
from trim_sheet_studio.core import layout_service
from trim_sheet_studio.core.transaction import metric_matrix
from trim_sheet_studio.schema.presets import get_preset_layout


def live():
    return bmesh.from_edit_mesh(bpy.context.object.data)


def selected(bm):
    edge, = [e for e in bm.edges if e.select]
    assert edge == bm.select_history.active and bm.select_mode == {"EDGE"}
    return edge


def tip_coords():
    bm = live()
    return {v.co[:] for v in selected(bm).verts}


def is_open():
    bm = live()
    return selected(bm).is_boundary


def snapshot():
    bm = live()
    uv = bm.loops.layers.uv.active
    return sorted(tuple(sorted((lp.vert.co[:], lp[uv].uv[:]) for lp in f.loops)) for f in bm.faces)


class QuickTurn(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        plugin.register()

    @classmethod
    def tearDownClass(cls):
        plugin.unregister()

    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.image = bpy.data.images.new("Turn073", width=2048, height=2048)
        layout = get_preset_layout("ULTIMATE_TRIM", image_name=self.image.name)
        layout_service.save_layout(layout, image=self.image)
        settings = bpy.context.scene.tss_settings
        settings.active_image = self.image
        settings.active_region_id = 6

    def strip(self, length=4, scaled=False):
        if scaled:
            units = bpy.context.scene.unit_settings
            units.system, units.scale_length = "METRIC", .01
        mesh = bpy.data.meshes.new("Trim")
        mesh.from_pydata([(0, 0, 0), (length, 0, 0), (length, .125, 0), (0, .125, 0)], [], [(0, 1, 2, 3)])
        obj = bpy.data.objects.new("Trim", mesh)
        bpy.context.collection.objects.link(obj)
        bpy.context.view_layer.objects.active = obj
        obj.select_set(True)
        if scaled:
            for v in mesh.vertices:
                v.co.x /= 2
            obj.scale = (200, 100, 50)
            obj.rotation_euler = (.45, -.2, .76)
            obj.location = (24000, -15000, 5000)
        bpy.context.view_layer.update()
        self.assertTrue(api.assign_faces_region(obj.name, [0], 6, image_name=self.image.name)["ok"])
        self.assertTrue(api.apply_trim_sync(obj.name, image_name=self.image.name)["ok"])
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_mode(type="EDGE")
        bpy.ops.mesh.select_all(action="DESELECT")
        bm = live()
        xmax = max(v.co.x for v in bm.verts)
        edge = next(e for e in bm.edges if all(v.co.x == xmax for v in e.verts))
        edge.select_set(True)
        bm.select_history.add(edge)
        bmesh.update_edit_mesh(mesh)
        return obj

    def turn(self, length, direction="RIGHT", **kwargs):
        result = bpy.ops.tss.strip_turn(length_m=length, turn_direction=direction, **kwargs)
        self.assertEqual(result, {"FINISHED"})

    def check_frame(self, length, height):
        bm = live()
        self.assertTrue(selected(bm).is_contiguous)
        self.assertEqual(len(bm.verts) - len(bm.edges) + len(bm.faces), 0)
        self.assertTrue(all(e.is_boundary or e.is_contiguous for e in bm.edges))
        self.assertTrue(all(len(f.verts) == 4 and f.calc_area() > 0 for f in bm.faces))
        self.assertEqual(len(set(v.co[:] for v in bm.verts)), len(bm.verts))
        self.assertTrue(all(sum(e.is_boundary for e in v.link_edges) == 2 for v in bm.verts))
        linear = metric_matrix(bpy.context.object).to_3x3()
        area = 0
        for f in bm.faces:
            a, b, _, d = (linear @ v.co for v in f.verts)
            self.assertAlmostEqual((b - a).dot(d - a), 0, places=5)
            area += (b - a).cross(d - a).length
        self.assertAlmostEqual(area, length * height - (length - .25) * (height - .25), places=5)

    def test_screenshot_dimensions_closure_undo_and_redo(self):
        obj = self.strip()
        self.turn(3)
        self.turn(4)
        self.assertEqual({p[0] for p in tip_coords()}, {0.0})
        self.assertEqual(min(v.co.y for v in live().verts), -2.875)
        opening = snapshot()
        bpy.ops.ed.undo_push(message="U")
        self.turn(4)  # Deliberately overshoot the 3 m outside height.
        self.assertEqual(tip_coords(), {(0, 0, 0), (.125, 0, 0)})
        self.assertEqual((len(live().faces), len(live().verts)), (8, 16))
        self.assertEqual(max(v.co.y for v in live().verts), .125)
        self.check_frame(4, 3)
        closed = snapshot()
        bpy.ops.ed.undo_push(message="Closed")
        self.assertEqual(bpy.ops.ed.undo(), {"FINISHED"})
        self.assertEqual(snapshot(), opening)
        self.assertTrue(is_open())
        self.assertEqual(bpy.ops.ed.redo(), {"FINISHED"})
        self.assertEqual(snapshot(), closed)
        self.check_frame(4, 3)
        bpy.ops.object.mode_set(mode="OBJECT")
        health = api.check_trim_health(obj.name, image_name=self.image.name)
        self.assertTrue(health["healthy"], health)

    def test_opposite_direction_scaled_centimeters_and_forced_closure(self):
        self.strip(scaled=True)
        self.turn(3, "LEFT")
        self.turn(4, "LEFT")
        self.turn(1, "LEFT", closure_mode="CLOSE")
        self.check_frame(4, 3)

    def test_long_periodic_strip_closes_at_exact_height(self):
        obj = self.strip(6)
        self.turn(5)
        self.turn(6)
        self.turn(5)
        self.assertGreater(len(live().faces), 8)
        self.check_frame(6, 5)
        bpy.ops.object.mode_set(mode="OBJECT")
        health = api.check_trim_health(obj.name, image_name=self.image.name)
        self.assertTrue(health["healthy"], health)

    def test_short_extension_and_free_extension_remain_open(self):
        self.strip()
        self.turn(3)
        self.turn(4)
        bpy.ops.ed.undo_push(message="U")
        self.turn(2)
        self.assertTrue(is_open())
        self.assertEqual({p[1] for p in tip_coords()}, {-.875})
        bpy.ops.ed.undo_push(message="Short")
        bpy.ops.ed.undo()
        self.turn(4, closure_mode="OPEN", include_corner=False)
        self.assertTrue(is_open())
        self.assertEqual({p[1] for p in tip_coords()}, {1.25})

    def test_misaligned_forced_closure_cancels_without_mutation(self):
        self.strip()
        self.turn(3)
        self.turn(3.875)
        before = snapshot()
        self.assertEqual(bpy.ops.tss.strip_turn(length_m=4, closure_mode="CLOSE"), {"CANCELLED"})
        self.assertEqual(snapshot(), before)
        self.turn(4, "LEFT")
        self.assertTrue(is_open())

    def test_invalid_outside_length_leaves_strip_and_selection_intact(self):
        self.strip()
        before, tip = snapshot(), tip_coords()
        for length in (.1, .125):
            self.assertEqual(bpy.ops.tss.strip_turn(length_m=length), {"CANCELLED"})
            self.assertEqual(snapshot(), before)
            self.assertEqual(tip_coords(), tip)
        self.turn(.125, include_corner=False)
        self.assertEqual({p[1] for p in tip_coords()}, {-.125})

    def test_nearby_disconnected_tip_is_never_welded(self):
        self.strip()
        self.turn(3)
        self.turn(4)
        bm = live()
        edge = next(e for e in bm.edges if all(v.co.x == 0 and v.co.y >= 0 for v in e.verts))
        face = edge.link_faces[0]
        joint = next(e for e in face.edges if e.is_manifold)
        bmesh.ops.split_edges(bm, edges=[joint])
        bmesh.update_edit_mesh(bpy.context.object.data)
        self.turn(4)
        self.assertTrue(is_open())


if __name__ == "__main__":
    unittest.main(argv=[__file__], verbosity=2)
