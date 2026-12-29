"""Reproduce incorrect Quick Turn density and stale diagnostics in a clean Blender."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import bpy
import bmesh
from mathutils import Matrix

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_v073_quick_turn as turns

from trim_sheet_studio.core.ring_topology import square_turn_strips
from trim_sheet_studio.operators.sync_ops import TSS_OT_apply_trim_sync
from trim_sheet_studio.schema.mesh_attrs import ensure_bmesh_layers
from trim_sheet_studio.viewport import batch_cache, overlay_3d


class CornerOverlay(unittest.TestCase):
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

    def frame(self, width=4, height=3, scaled=False):
        self.obj = self.fixture.strip(width, scaled)
        for length in (height, width, height):
            self.fixture.turn(length)
        bpy.ops.mesh.select_mode(type="FACE")
        bpy.ops.mesh.select_all(action="DESELECT")

    def check_density(self):
        health = batch_cache.rebuild_cache_safe()["health_report"]
        self.assertTrue(health["healthy"], health)
        for u, v in health["density_px_per_m"].values():
            self.assertAlmostEqual(u, 512, delta=.1)
            self.assertAlmostEqual(v, 480, delta=.1)  # 60 usable pixels across a 64 px strip

    def damage_corner(self):
        bm = turns.live()
        face = next(f for f in bm.faces if abs(f.calc_area() - .125 ** 2) < 1e-6)
        face.select_set(True)
        uv = bm.loops.layers.uv.active
        # A 0.7.3 single-face FIT_NEAREST update packed all 2048 px onto 0.125 m.
        for loop, (u, v) in zip(face.loops, ((0, 2), (1, 2), (1, 62), (0, 62))):
            loop[uv].uv = (u, .625 + v / 2048)
            loop.edge.seam = True
        bmesh.update_edit_mesh(self.obj.data)
        cache = batch_cache.rebuild_cache_safe()
        self.assertEqual(len(cache["health_report"]["issue_face_indices"]), 1)
        return cache

    def test_repair_existing_square_then_update_single_and_whole_frame(self):
        self.frame()
        cache = self.damage_corner()
        self.assertTrue(cache["issue_lines"])
        self.assertNotIn("batch_issue_tris", cache)
        before = turns.snapshot()
        self.assertEqual(bpy.ops.tss.fix_issues(), {"FINISHED"})
        self.check_density()
        self.assertFalse(cache["issue_lines"])
        self.assertEqual(sum(a != b for a, b in zip(before, turns.snapshot())), 1)
        self.assertEqual(sum(e.seam for e in turns.live().edges), 4)
        self.assertEqual(bpy.ops.tss.apply_trim_sync(), {"FINISHED"})
        self.check_density()
        self.assertEqual(bpy.ops.tss.apply_trim_sync(selected_only=False), {"FINISHED"})
        self.check_density()

    def test_open_l_corner_and_explicit_region_override(self):
        self.obj = self.fixture.strip()
        self.fixture.turn(3, direction="LEFT")
        bpy.ops.mesh.select_mode(type="FACE")
        bpy.ops.mesh.select_all(action="DESELECT")
        self.damage_corner()
        self.assertEqual(bpy.ops.tss.apply_trim_sync(), {"FINISHED"})
        self.check_density()

        # Only the default FIT_NEAREST behaviour is overridden on a turn.
        layout = turns.layout_service.get_layout(image=self.fixture.image)
        region = next(r for r in layout["regions"] if r["id"] == 6)
        region["rules"] = {"role": "TILE_U", "crop": "FIT_NEAREST"}
        turns.layout_service.save_layout(layout, image=self.fixture.image)
        self.assertEqual(bpy.ops.tss.apply_trim_sync(), {"FINISHED"})
        health = batch_cache.rebuild_cache_safe()["health_report"]
        self.assertEqual(len(health["issue_face_indices"]), 1)
        self.assertAlmostEqual(max(u for u, v in health["density_px_per_m"].values()), 16384, delta=.1)

    def test_periodic_14_face_frame(self):
        self.frame(6, 9)
        bm = turns.live()
        self.assertEqual((len(bm.verts), len(bm.edges), len(bm.faces)), (28, 42, 14))
        self.damage_corner()
        self.assertEqual(bpy.ops.tss.fix_issues(), {"FINISHED"})
        self.check_density()
        self.assertEqual(bpy.ops.tss.apply_trim_sync(selected_only=False), {"FINISHED"})
        self.check_density()

    def test_transformed_centimeter_frame(self):
        self.frame(scaled=True)
        self.check_density()
        self.assertEqual(bpy.ops.tss.apply_trim_sync(selected_only=False), {"FINISHED"})
        self.check_density()

    def test_regular_grid_is_not_a_turn(self):
        bm = bmesh.new()
        try:
            bmesh.ops.create_grid(bm, x_segments=2, y_segments=2, size=1)
            bm.normal_update()
            layers = ensure_bmesh_layers(bm)
            self.assertEqual(len(bm.faces), 4)
            self.assertFalse(square_turn_strips(set(bm.faces), layers, Matrix.Identity(4)))
        finally:
            bm.free()

    def test_checker_uses_bound_uv_never_writes_or_draws_stale_batches(self):
        self.frame()
        self.damage_corner()
        self.assertFalse(self.props.show_density_checker)
        bpy.ops.object.mode_set(mode="OBJECT")
        mesh = self.obj.data
        uv2 = mesh.uv_layers.new(name="Lightmap", do_init=False)
        mesh.uv_layers.active = uv2
        before = [l.uv[:] for layer in mesh.uv_layers for l in layer.data]
        self.props.show_density_checker = True
        self.props.show_id_overlay = self.props.show_cut_preview = self.props.show_health_overlay = False
        cache = batch_cache.rebuild_cache_safe()
        self.assertEqual(len(cache["checker"]["pos"]), 48)
        self.assertEqual(max(p[0] for p in cache["checker"]["texel"]), 2048)
        self.props.target_uv_layer = "Lightmap"
        batch_cache.rebuild_cache_safe()
        self.assertEqual(set(cache["checker"]["texel"]), {(0., 0.)})
        self.assertEqual(before, [l.uv[:] for layer in mesh.uv_layers for l in layer.data])
        self.assertEqual(mesh.uv_layers.active.name, "Lightmap")
        self.obj.location.x += 2
        bpy.context.view_layer.update()
        self.assertNotEqual(cache["cache_key"], batch_cache.overlay_key(bpy.context.scene, self.obj))
        batch_cache.mark_dirty()
        with patch.object(overlay_3d, "ensure_gpu_batches_compiled") as compile_batches:
            overlay_3d._draw_3d_overlay()
            compile_batches.assert_not_called()
        self.props.show_density_checker = False
        self.assertIsNone(batch_cache.rebuild_cache_safe()["checker"])

    def test_resize_hint_keeps_uv_sync_enabled(self):
        self.fixture.strip()
        messages = []
        operator = SimpleNamespace(
            properties=SimpleNamespace(is_property_set=lambda name: False),
            remainder_mode="FIT_NEAREST", repeat_mode="REPEAT", anchor_mode="START",
            selected_only=False, report=lambda level, message: messages.append(message),
        )
        for setting in (None, "auto_resize_single", "auto_resize_continuous"):
            if setting:
                setattr(self.props, setting, True)
            self.assertEqual(TSS_OT_apply_trim_sync.execute(operator, bpy.context), {"FINISHED"})
            self.assertEqual("请勾选适配方式后重试" in messages[-1], setting is None)
            self.assertIn("已贴齐", messages[-1])


if __name__ == "__main__":
    unittest.main(argv=[__file__], verbosity=2)
