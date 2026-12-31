"""Compare edit-mode adjustments with the same dimensions entered directly."""
from pathlib import Path
import sys
import unittest

import bmesh
import bpy

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_v075_continuity as continuity
from test_v073_quick_turn import live, selected, snapshot, plugin, layout_service
from trim_sheet_studio.core.trim_modeling import turn_trim_strip
from trim_sheet_studio.core.turn_edit import edit_turn_tip, inspect_tip
from trim_sheet_studio.schema.mesh_attrs import ATTR_EDGE_AUTOCUT


def geometry():
    bm = live()
    auto = bm.edges.layers.int[ATTR_EDGE_AUTOCUT]
    # Float32 edge splits may differ by one ULP. Keep micron precision.
    def point(values):
        return tuple(round(x, 6) for x in values)
    cuts = sorted(sorted(point(v.co) for v in e.verts) for e in bm.edges if e[auto])
    faces = sorted(sorted((point(p), point(uv)) for p, uv in f) for f in snapshot())
    return len(bm.verts), len(bm.edges), cuts, faces


def move(x=0, y=0):
    assert bpy.ops.transform.translate(value=(x, y, 0), orient_type="GLOBAL") == {"FINISHED"}


class QuickEdit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        plugin.register()

    @classmethod
    def tearDownClass(cls):
        plugin.unregister()

    def start(self, mode="DEFAULT"):
        a = continuity.ContinuousMapping()
        a.setUp()
        if mode == "CONTINUOUS":
            a.props.auto_resize_continuous = True
        a.strip([0, 12])
        a.sync()
        if mode == "SINGLE":
            a.props.auto_resize_single = True
        self.obj, self.props, self.sync = a.obj, a.props, a.sync
        self.layout = layout_service.get_layout(scene=bpy.context.scene)
        bpy.ops.mesh.select_mode(type="EDGE")
        bpy.ops.mesh.select_all(action="DESELECT")
        bm = live()
        edge = next(e for e in bm.edges if all(v.co.x == 12 for v in e.verts))
        edge.select_set(True)
        bm.select_history.add(edge)
        bmesh.update_edit_mesh(self.obj.data)

    def turn(self, length, direction="RIGHT", closure="AUTO"):
        res = turn_trim_strip(self.obj, self.layout, length_m=length, turn_direction=direction,
                              closure_mode=closure, interactive=True, image=self.props.active_image,
                              keep_uv_in_01=self.props.effective_uv_limit)
        self.assertTrue(res["ok"], res)
        return res["closed"]

    def finish(self, **kwargs):
        return edit_turn_tip(self.obj, self.layout, keep_uv_in_01=self.props.effective_uv_limit, **kwargs)

    def check_closed(self):
        bm = live()
        self.assertTrue(selected(bm).is_contiguous)
        self.assertEqual(len(bm.verts) - len(bm.edges) + len(bm.faces), 0)
        self.assertTrue(all(f.normal.z > .999 and len(f.verts) == 4 for f in bm.faces))
        self.assertEqual(len(set(v.co[:] for v in bm.verts)), len(bm.verts))

    def test_exact_cut_positions_uv_and_repeated_sync(self):
        for mode in ("DEFAULT", "SINGLE", "CONTINUOUS"):
            with self.subTest(mode=mode):
                self.start(mode)
                self.turn(5)
                self.turn(12)
                self.assertTrue(self.turn(5))
                self.check_closed()
                reference = geometry()
                self.sync()
                self.assertEqual(geometry(), reference)
                self.start(mode)
                self.turn(1)
                move(y=-4)
                self.turn(1)
                move(x=-11)
                self.turn(1)
                move(y=3.75)
                self.assertTrue(inspect_tip(self.obj)[1])
                self.assertTrue(self.finish())
                self.check_closed()
                self.assertEqual(geometry(), reference)
                for _ in range(3):
                    self.sync()
                    self.assertEqual(geometry(), reference)

    def test_left_turn_and_numeric_length(self):
        self.start()
        self.turn(1, "LEFT")
        self.assertTrue(self.finish(length=5))
        self.turn(1, "LEFT")
        self.assertTrue(self.finish(length=12))
        self.turn(1, "LEFT")
        move(y=-3.75)
        self.assertTrue(self.finish())
        self.check_closed()

    def test_retract_across_period_and_keep_tip(self):
        for local_update in (True, False):
            self.start()
            self.turn(5)
            self.turn(17)
            move(x=5)
            if local_update:
                self.assertEqual(bpy.ops.tss.apply_trim_sync(), {"FINISHED"})
                bm = live()
                self.assertTrue(selected(bm).is_boundary)
            self.assertTrue(self.turn(5))
            self.check_closed()
            self.assertEqual(len(live().faces), 14)

    def test_submillimeter_correction_and_miss(self):
        for off, expected in ((.0005, True), (.002, False)):
            self.start()
            self.turn(5)
            self.turn(11)
            move(x=-1 + off)
            self.turn(1)
            move(y=3.75)
            result = self.finish()
            if expected:
                self.assertAlmostEqual(result, 5.0, places=5)
                self.check_closed()
            else:
                self.assertIs(result, False)

    def test_protected_seam_and_free_extension(self):
        self.start()
        self.turn(5)
        self.turn(12)
        self.turn(1, closure="OPEN")
        move(y=3.75)
        before = geometry()
        self.assertFalse(self.finish(close=False))
        bm = live()
        selected(bm).seam = True
        self.assertFalse(self.finish())
        self.assertEqual(geometry(), before)
        self.assertTrue(selected(bm).is_boundary)

    def test_drag_overshoot_and_multistep_clamps_and_welds(self):
        self.start("CONTINUOUS")
        self.turn(5)
        self.turn(12)
        self.assertTrue(self.turn(5))
        self.check_closed()
        reference = geometry()

        # Single overshoot drag well past the starting strip (delta >> width)
        self.start("CONTINUOUS")
        self.turn(1)
        move(y=-4)
        self.turn(1)
        move(x=-11)
        self.turn(1)
        move(y=5.5)
        info = inspect_tip(self.obj)
        self.assertIsNotNone(info)
        self.assertTrue(info[1])
        self.assertAlmostEqual(self.finish(), 5.0, places=5)
        self.check_closed()
        self.assertEqual(geometry(), reference)
        for _ in range(2):
            self.sync()
            self.assertEqual(geometry(), reference)

        # Two-step drag: first short (does not weld), second crosses past start strip (clamps & welds)
        self.start("CONTINUOUS")
        self.turn(1)
        move(y=-4)
        self.turn(1)
        move(x=-11)
        self.turn(1)
        move(y=2.5)
        self.assertIs(self.finish(), False)
        move(y=2.5)
        self.assertAlmostEqual(self.finish(), 5.0, places=5)
        self.check_closed()
        self.assertEqual(geometry(), reference)

    def test_inspect_tip_without_select_history_and_vertex_mode(self):
        self.start()
        self.turn(5)
        self.turn(12)
        self.turn(1)
        move(y=4.8)

        # Cleared select_history (e.g. box-select or post-sync)
        bm = live()
        bm.select_history.clear()
        bmesh.update_edit_mesh(self.obj.data)
        info = inspect_tip(self.obj)
        self.assertIsNotNone(info)
        self.assertTrue(info[1])

        # Vertex select mode where active history item is a BMVert, not BMEdge
        bpy.ops.mesh.select_mode(type="VERT")
        bm = live()
        tip = next(e for e in bm.edges if e.select)
        bm.select_history.clear()
        bm.select_history.add(tip.verts[0])
        bmesh.update_edit_mesh(self.obj.data)
        info_v = inspect_tip(self.obj)
        self.assertIsNotNone(info_v)
        self.assertTrue(info_v[1])
        self.assertAlmostEqual(self.finish(), 5.0, places=5)
        self.check_closed()

    def test_translate_f9_redo_history_tracking(self):
        from trim_sheet_studio.operators import quick_edit

        class _DummyProps:
            def __init__(self, val):
                self.value = val

        class _DummyOp:
            bl_idname = "TRANSFORM_OT_translate"

            def __init__(self, ptr, val):
                self._ptr = ptr
                self.properties = _DummyProps(val)

            def as_pointer(self):
                return self._ptr

        op_drag = _DummyOp(1001, (0.0, 5.0, 0.0))
        old_session = dict(quick_edit._session)
        old_last = quick_edit._last
        try:
            quick_edit._session.clear()
            quick_edit._session.update(
                tool="strip_turn",
                last=quick_edit._token(op_drag),
                last_tsig=quick_edit._translate_sig(op_drag),
            )
            # Simulate F9 Move panel edit: same operator pointer, edited vector during undo_post
            op_drag.properties.value = (0.0, 6.0, 0.0)
            quick_edit._last = lambda _wm: op_drag
            quick_edit._remember_undo()
            # Must NOT swallow the new vector as already processed
            self.assertEqual(quick_edit._session["last_tsig"], (0.0, 5.0, 0.0))

            # Simulate plain Ctrl+Z back to an earlier translate operator (different pointer)
            op_prev = _DummyOp(999, (0.0, 2.0, 0.0))
            quick_edit._last = lambda _wm: op_prev
            quick_edit._remember_undo()
            self.assertEqual(quick_edit._session["last"], ("TRANSFORM_OT_translate", 999))
            self.assertEqual(quick_edit._session["last_tsig"], (0.0, 2.0, 0.0))
        finally:
            quick_edit._last = old_last
            quick_edit._session.clear()
            quick_edit._session.update(old_session)


if __name__ == "__main__":
    unittest.main(argv=[__file__], verbosity=2)
