"""EditMesh publishing, native undo, selection and UV safety in isolated Blender."""

from pathlib import Path
import sys
import time
import unittest

import bmesh
import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import trim_sheet_studio as plugin
from trim_sheet_studio.ai_bridge import api
from trim_sheet_studio.core import layout_service, transaction
from trim_sheet_studio.schema.mesh_attrs import ensure_bmesh_layers
from trim_sheet_studio.schema.presets import get_preset_layout


def live():
    return bmesh.from_edit_mesh(bpy.context.object.data)


def edit(mode):
    bpy.ops.object.mode_set(mode="EDIT")
    bpy.ops.mesh.select_mode(type=mode)
    bm = live()
    if mode == "EDGE":
        bpy.ops.mesh.select_all(action="DESELECT")
        item = next(e for e in bm.edges if all(v.co.x > 0 for v in e.verts))
    else:
        bpy.ops.mesh.select_all(action="SELECT")
        item = next(iter(bm.faces))
        bm.faces.active = item
    item.select_set(True)
    bm.select_history.add(item)
    bmesh.update_edit_mesh(bpy.context.object.data)


def strip(mode, assign=True, length=3):
    bpy.ops.mesh.primitive_plane_add(size=1, location=(1.5, .5, 0))
    obj = bpy.context.object
    obj.scale.x = length
    bpy.context.view_layer.update()
    if assign:
        image = bpy.context.scene.tss_settings.active_image
        assert api.assign_faces_region(obj.name, [0], 3, image_name=image.name)["ok"]
    edit(mode)
    return obj


def geometry():
    bm = live()
    mw = bpy.context.object.matrix_world
    uv = bm.loops.layers.uv.active
    return sorted(tuple(sorted(tuple(round(c, 5) for c in (*(mw @ lp.vert.co), *lp[uv].uv))
                               for lp in f.loops)) for f in bm.faces)


class TestEditMesh(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        plugin.register()

    def setUp(self):
        ctx = bpy.context
        if ctx.object and ctx.object.mode == "EDIT":
            bpy.ops.object.mode_set(mode="OBJECT")
        bpy.ops.object.select_all(action="DESELECT")
        img = bpy.data.images.new("Mixed072", width=2048, height=2048)
        layout_service.save_layout(get_preset_layout("MIXED_TEST_BLOCKS", image_name=img.name), image=img)
        settings = ctx.scene.tss_settings
        settings.active_image = img
        settings.active_region_id = 3
        settings.keep_uv_in_01 = True
        settings.strip_scale_mode = "KEEP_ASPECT"

    def check_selection(self, mode):
        bm = live()
        self.assertEqual(bm.select_mode, {mode})
        self.assertEqual(tuple(bpy.context.tool_settings.mesh_select_mode),
                         tuple(m == mode for m in ("VERT", "EDGE", "FACE")))
        self.assertTrue(bm.select_history.active and bm.select_history.active.select)
        if mode == "FACE":
            self.assertEqual(bm.faces.active, bm.select_history.active)
        else:
            self.assertTrue(isinstance(bm.select_history.active, bmesh.types.BMEdge))
        self.assertEqual(tuple(bpy.context.object.data.count_selected_items()),
                         tuple(sum(e.select for e in seq) for seq in (bm.verts, bm.edges, bm.faces)))

    def check_evaluated(self):
        obj = bpy.context.object
        ev = obj.evaluated_get(bpy.context.evaluated_depsgraph_get())
        mesh = ev.to_mesh()
        try:
            self.assertEqual(sorted(v.co[:] for v in live().verts), sorted(v.co[:] for v in mesh.vertices))
            self.assertEqual(len(live().faces), len(mesh.polygons))
        finally:
            ev.to_mesh_clear()

    def check_undo(self, obj, initial_count):
        ptr = obj.as_pointer()
        bpy.ops.ed.undo_push(message="Result")
        self.assertEqual(bpy.ops.ed.undo(), {"FINISHED"})
        self.assertEqual(obj.as_pointer(), ptr)
        self.assertEqual(bpy.context.object.as_pointer(), ptr)
        self.assertEqual(len(live().faces), initial_count)
        self.assertEqual(bpy.ops.ed.redo(), {"FINISHED"})
        self.assertEqual(obj.as_pointer(), ptr)
        self.check_evaluated()

    def test_retarget_second_turn_and_continue_editing(self):
        obj = strip("EDGE")
        bpy.ops.ed.undo_push(message="Original")
        self.assertEqual(bpy.ops.tss.strip_turn(turn_direction="RIGHT"), {"FINISHED"})
        self.check_selection("EDGE")
        self.check_undo(obj, 1)
        first = geometry()
        self.assertEqual(bpy.ops.tss.strip_turn(turn_direction="RIGHT"), {"FINISHED"})
        bpy.ops.ed.undo_push(message="Two turns")
        self.assertEqual(bpy.ops.ed.undo(), {"FINISHED"})
        self.assertEqual(geometry(), first)
        self.assertEqual(bpy.ops.tss.strip_turn(turn_direction="LEFT"), {"FINISHED"})
        self.check_selection("EDGE")
        result = geometry()
        self.assertEqual(len(result), 4)
        self.assertTrue(all(f in result for f in first))
        self.assertTrue(all(len(e.link_faces) <= 2 for e in live().edges))
        bpy.ops.object.mode_set(mode="OBJECT")
        strip("EDGE")
        for direction in ("RIGHT", "LEFT"):
            self.assertEqual(bpy.ops.tss.strip_turn(turn_direction=direction), {"FINISHED"})
        self.assertEqual(geometry(), result)
        for op, kwargs in (
            (bpy.ops.transform.translate, {"value": (2, 0, 0)}),
            (bpy.ops.transform.rotate, {"value": .1, "orient_axis": "Z"}),
            (bpy.ops.transform.resize, {"value": (1.1, 1.1, 1.1)}),
            (bpy.ops.mesh.extrude_edges_move, {"TRANSFORM_OT_translate": {"value": (1, 0, 0)}}),
            (bpy.ops.mesh.select_more, {}),
        ):
            self.assertEqual(op(**kwargs), {"FINISHED"})
            self.check_evaluated()
        self.assertEqual(len(live().faces), 5)

    def test_cancel_has_no_material_side_effects(self):
        obj = strip("EDGE", assign=False)
        bpy.ops.mesh.select_all(action="DESELECT")
        before = set(bpy.data.materials)
        for op in (bpy.ops.tss.strip_turn, bpy.ops.tss.trim_bevel,
                   bpy.ops.tss.strip_to_tube, bpy.ops.tss.trim_solidify):
            with self.subTest(op=op.idname()):
                self.assertEqual(op(), {"CANCELLED"})
                self.assertEqual(set(bpy.data.materials), before)
                self.assertEqual(len(obj.data.materials), 0)
                self.assertEqual(len(live().faces), 1)

    def test_first_material_and_drag(self):
        strip("EDGE", assign=False)
        bpy.ops.ed.undo_push(message="Before first slot")
        self.assertEqual(bpy.ops.tss.strip_turn(), {"FINISHED"})
        self.assertEqual(len(bpy.context.object.data.materials), 1)
        bpy.ops.ed.undo_push(message="First slot")
        self.assertEqual(bpy.ops.ed.undo(), {"FINISHED"})
        self.assertEqual(bpy.ops.tss.strip_turn(turn_direction="LEFT"), {"FINISHED"})
        self.check_selection("EDGE")
        obj = bpy.context.object
        edge = live().select_history.active
        self.assertAlmostEqual((obj.matrix_world.to_3x3() @ (edge.verts[0].co - edge.verts[1].co)).length, 1, places=5)
        self.assertEqual(bpy.ops.transform.translate(value=(0, 2, 0)), {"FINISHED"})
        self.assertAlmostEqual(max((obj.matrix_world @ v.co).y for v in live().verts), 4)
        self.check_evaluated()

    def test_solidify_does_not_cut_caps(self):
        obj = strip("FACE")
        bpy.ops.ed.undo_push(message="Before solidify")
        self.assertEqual(bpy.ops.tss.trim_solidify(thickness_m=.1), {"FINISHED"})
        self.check_selection("FACE")
        bm = live()
        self.assertEqual((len(bm.verts), len(bm.faces)), (8, 6))
        self.assertTrue(all(e.is_manifold for e in bm.edges))
        uv = bm.loops.layers.uv.active
        for f in bm.faces:
            self.assertTrue(f.select and f.calc_area() > 0)
            pts = [lp[uv].uv.copy() for lp in f.loops]
            self.assertTrue(all(-1e-6 <= x <= 1.000001 for pt in pts for x in pt))
            self.assertGreater(abs(sum(a.cross(b) for a, b in zip(pts, pts[1:] + pts[:1]))), 1e-7)
        self.check_undo(obj, 1)

    def test_bevel_selects_only_new_face(self):
        bpy.ops.mesh.primitive_cube_add()
        obj = bpy.context.object
        img = bpy.context.scene.tss_settings.active_image
        self.assertTrue(api.assign_faces_region(obj.name, list(range(6)), 3, image_name=img.name)["ok"])
        edit("EDGE")
        bpy.ops.ed.undo_push(message="Before bevel")
        self.assertEqual(bpy.ops.tss.trim_bevel(width_m=.05, snap_to_region_width=False), {"FINISHED"})
        self.check_selection("FACE")
        self.assertEqual(len(live().faces), 7)
        self.assertEqual(sum(f.select for f in live().faces), 1)
        self.assertLess(live().faces.active.calc_area(), .2)
        self.check_undo(obj, 6)

    def test_tube_and_sync(self):
        obj = strip("FACE")
        bpy.ops.ed.undo_push(message="Before tube")
        self.assertEqual(bpy.ops.tss.strip_to_tube(segments=12), {"FINISHED"})
        self.check_selection("FACE")
        self.assertTrue(all(f.select for f in live().faces))
        self.check_undo(obj, 1)
        initial = len(live().faces)
        bpy.ops.ed.undo_push(message="Before sync")
        self.assertEqual(bpy.ops.tss.apply_trim_sync(), {"FINISHED"})
        self.check_selection("FACE")
        self.check_undo(obj, initial)

    def test_other_edit_operators(self):
        strip("FACE", assign=False, length=1)
        for op, kw in (
            (bpy.ops.tss.assign_region, {"region_id": 3}),
            (bpy.ops.tss.transform_orient, {"flip_u": True}),
            (bpy.ops.tss.assembly, {"action": "LOCK"}),
            (bpy.ops.tss.assembly, {"action": "UNLOCK"}),
            (bpy.ops.tss.snap_rotate, {"angle_deg": 90}),
            (bpy.ops.tss.mirror_trim, {"axis": "X"}),
            (bpy.ops.tss.apply_trim_sync, {}),
            (bpy.ops.tss.clear_autocuts, {}),
        ):
            with self.subTest(op=op.idname()):
                self.assertEqual(op(**kw), {"FINISHED"})
                self.check_selection("FACE")
                self.check_evaluated()

    def test_native_custom_data_and_rollback(self):
        bpy.ops.mesh.primitive_cube_add()
        obj = bpy.context.object
        mesh = obj.data
        mesh.uv_layers.new(name="Lightmap")
        mesh.uv_layers.active_index = 1
        mesh.uv_layers[0].active_render = True
        mesh.attributes.new("unexposed", "INT8", "POINT").data[0].value = 73
        edit("FACE")
        bm = live()
        group = bm.verts.layers.deform.verify()
        skin = bm.verts.layers.skin.verify()
        colors = bm.loops.layers.color.new("Paint")
        weight = bm.edges.layers.float.new("EdgeWeight")
        tag = bm.faces.layers.int.new("FaceID")
        for i, f in enumerate(bm.faces):
            f[tag] = i + 1
        v = next(iter(bm.verts))
        v[group][1] = .75
        v[skin].radius = (.1, .5)
        e = next(iter(bm.edges))
        e.seam = True
        e[weight] = .6
        f = next(iter(bm.faces))
        f.smooth = True
        f.material_index = 2
        lp = f.loops[0]
        lp[colors] = (1, .5, .25, 1)
        channel = bm.loops.layers.uv["Lightmap"]
        lp[channel].uv = (.2, .3)
        lp[channel].pin_uv = True
        if hasattr(lp, "uv_select_vert"):
            lp.uv_select_vert = True
            lp.uv_select_edge = True
        else:
            lp[channel].select = True
            lp[channel].select_edge = True
        bmesh.update_edit_mesh(mesh)
        with transaction.draft(obj) as draft:
            ensure_bmesh_layers(draft)
            transaction.commit_group([(obj, draft, ())])
        self.check_selection("FACE")
        bm = live()
        self.assertEqual(mesh.uv_layers.active.name, "Lightmap")
        self.assertTrue(mesh.uv_layers[0].active_render)
        self.assertEqual([f[bm.faces.layers.int["FaceID"]] for f in bm.faces], list(range(1, 7)))
        v = next(iter(bm.verts))
        self.assertAlmostEqual(v[bm.verts.layers.deform.active][1], .75)
        self.assertAlmostEqual(v[bm.verts.layers.skin.active].radius[1], .5)
        e = next(iter(bm.edges))
        self.assertTrue(e.seam)
        self.assertAlmostEqual(e[bm.edges.layers.float["EdgeWeight"]], .6)
        f = next(iter(bm.faces))
        self.assertTrue(f.smooth and f.material_index == 2)
        lp = f.loops[0]
        self.assertAlmostEqual(lp[bm.loops.layers.color["Paint"]][1], .5, delta=.005)
        uv = lp[bm.loops.layers.uv["Lightmap"]]
        self.assertAlmostEqual(uv.uv.x, .2)
        self.assertTrue(uv.pin_uv)
        self.assertTrue((lp.uv_select_vert and lp.uv_select_edge) if hasattr(lp, "uv_select_vert")
                        else (uv.select and uv.select_edge))

        write = transaction._write
        before = geometry()

        def fail_once(obj, bm):
            transaction._write = write
            write(obj, bm)
            raise RuntimeError("after publishing")

        try:
            with transaction.draft(obj) as draft:
                transaction._write = fail_once
                draft.faces.layers.int.new("NewLayer")
                bmesh.ops.delete(draft, geom=[next(iter(draft.verts))], context="VERTS")
                with self.assertRaisesRegex(RuntimeError, "after publishing"):
                    transaction.commit_group([(obj, draft, (bpy.data.materials.new("Temporary"),))])
        finally:
            transaction._write = write
        self.assertEqual(before, geometry())
        self.assertEqual(len(mesh.materials), 0)
        self.assertNotIn("NewLayer", live().faces.layers.int.keys())
        bpy.ops.object.mode_set(mode="OBJECT")
        self.assertEqual(mesh.attributes["unexposed"].data[0].value, 73)

    def test_real_cuts_then_clear_and_keep_editing(self):
        obj = strip("FACE", length=5)
        self.assertEqual(bpy.ops.tss.apply_trim_sync(), {"FINISHED"})
        self.assertGreater(len(live().faces), 1)
        self.check_selection("FACE")
        cut_count = len(live().faces)
        bpy.ops.ed.undo_push(message="Before clearing")
        self.assertEqual(bpy.ops.tss.clear_autocuts(), {"FINISHED"})
        self.assertEqual(len(live().faces), 1)
        self.check_selection("FACE")
        self.check_undo(obj, cut_count)

    def test_no_uv_and_hidden_attributes(self):
        bpy.ops.mesh.primitive_cube_add()
        mesh = bpy.context.object.data
        mesh.uv_layers.remove(mesh.uv_layers.active)
        # 4.2 exposes a Freestyle layer but cannot write its data via BMesh.
        freestyle = hasattr(mesh.polygons[0], "use_freestyle_mark")
        if freestyle:
            mesh.polygons[-1].use_freestyle_mark = True
        edit("FACE")
        bm = live()
        flags = getattr(bm.faces.layers, "bool", None)
        slot = flags.new("UserFlag") if flags is not None else None
        hidden = list(bm.faces)[-1]
        if slot is not None:
            hidden[slot] = True
        hidden.hide_set(True)
        bmesh.update_edit_mesh(mesh)
        self.assertEqual(bpy.ops.tss.assign_region(region_id=3), {"FINISHED"})
        bm = live()
        self.assertEqual(bm.loops.layers.uv.active.name, "UVMap")
        flags = getattr(bm.faces.layers, "bool", None)
        hidden = list(bm.faces)[-1]
        self.assertTrue(hidden.hide and not hidden.select)
        if flags is not None:
            self.assertTrue(hidden[flags["UserFlag"]])
        self.check_evaluated()
        bpy.ops.object.mode_set(mode="OBJECT")
        if freestyle:
            self.assertTrue(mesh.polygons[-1].use_freestyle_mark)

    def test_opposite_edge_after_stretch(self):
        obj = strip("EDGE", length=4, assign=False)
        self.assertEqual(bpy.ops.tss.strip_turn(), {"FINISHED"})
        self.assertEqual(bpy.ops.transform.translate(value=(0, -2, 0)), {"FINISHED"})
        self.check_evaluated()
        bpy.ops.mesh.select_all(action="DESELECT")
        bm = live()
        edge = next(e for e in bm.edges if all(v.co.x < -.49999 for v in e.verts))
        edge.select_set(True)
        bm.select_history.add(edge)
        bmesh.update_edit_mesh(obj.data)
        initial_count = len(bm.faces)
        bpy.ops.ed.undo_push(message="Opposite edge")
        self.assertEqual(bpy.ops.tss.strip_turn(), {"FINISHED"})
        self.check_undo(obj, initial_count)
        self.assertEqual(bpy.ops.ed.undo(), {"FINISHED"})
        self.assertEqual(bpy.ops.tss.strip_turn(turn_direction="LEFT"), {"FINISHED"})
        self.check_selection("EDGE")
        for e in live().edges:
            d = obj.matrix_world.to_3x3() @ (e.verts[1].co - e.verts[0].co)
            self.assertLess(min(abs(d.x), abs(d.y)), 1e-5)
        self.assertAlmostEqual(min((obj.matrix_world @ v.co).y for v in live().verts), -3)
        self.check_evaluated()

    def test_grid_publish(self):
        bpy.ops.mesh.primitive_grid_add(x_subdivisions=50, y_subdivisions=50)
        obj = bpy.context.object
        edit("FACE")
        with transaction.draft(obj) as bm:
            ensure_bmesh_layers(bm)
            bm.verts.layers.deform.verify()
            bm.loops.layers.color.new("Colors")
            samples = []
            for _ in range(3):
                start = time.perf_counter()
                transaction._write(obj, bm)
                samples.append(1000 * (time.perf_counter() - start))
            print(f"[METRIC] EditMesh {len(bm.faces)} faces {sorted(samples)[1]:.2f} ms", flush=True)
            self.assertEqual(len(live().faces), len(bm.faces))
        self.check_evaluated()


if __name__ == "__main__":
    unittest.main(argv=[__file__], verbosity=2)
