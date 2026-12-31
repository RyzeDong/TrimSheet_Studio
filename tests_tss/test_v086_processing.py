"""Processing mark persistence, inheritance, atomic edits and exports in Blender."""

import hashlib
import json
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

import bpy

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
import trim_sheet_studio as plugin
from trim_sheet_studio.ai_bridge import api
from trim_sheet_studio.core import layout_service as service, processing
from trim_sheet_studio.schema import marks
from trim_sheet_studio.schema.layout_schema import IMAGE_PROP_KEY


def sheet(*boxes, padding=0):
    image = bpy.data.images.new("TSS Test 086", width=1024, height=1024)
    image.use_fake_user = True
    layout = service.save_layout(dict(
        texel_density_px_per_m=1000, default_padding_px=padding,
        regions=[dict(uuid=f"rgn_{i}", rect_uv=b, tile_mode="FIT_LOCKED")
                 for i, b in enumerate(boxes or [[0, 0, 1, 1]])],
    ), image=image)
    return image, layout


def add(key, shape, region="rgn_0", **values):
    return dict(op="add", id=key, values=dict(shape=shape, region=region, **values))


def samples():
    return [
        add("horizontal", "H_LINE", start=[.1, .1], end=[.25, .1]),
        add("vertical", "V_LINE", start=[.4, .1], end=[.4, .25]),
        add("diagonal", "LINE", start=[.6, .1], end=[.7, .2]),
        add("disc", "CIRCLE", center=[.2, .4], radius_mm=40),
        add("arc", "ARC", center=[.2, .4], radius_mm=80, start_deg=350, sweep_deg=20),
        add("rect", "RECT", center=[.2, .75], width_mm=80, height_mm=90),
        add("lid", "ROUND_RECT", center=[.7, .75], width_mm=200, height_mm=180,
            radius_mm=20, dust="ADD", dust_mm=8, strength=.75, dust_side="RIGHT"),
    ]


def by_id(state):
    return {m["id"]: m for m in state["paths"]}


class Processing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        plugin.register()

    @classmethod
    def tearDownClass(cls):
        plugin.unregister()

    def tearDown(self):
        for image in list(bpy.data.images):
            if image.name.startswith("TSS Test 086"):
                bpy.data.images.remove(image)
        service.clear_layout_cache()

    def commit(self, uid, rev, ops, key="batch"):
        preview = api.preview_processing_patch(uid, rev, ops)
        self.assertTrue(preview["ok"], preview)
        result = api.apply_processing_patch(uid, rev, ops, preview["preview_hash"], key)
        self.assertTrue(result["ok"], result)
        return result

    def test_shapes_and_undo(self):
        image, layout = sheet()
        name = image.name
        self.assertNotIn(processing.KEY, image)
        uid = api.enable_processing(name)["sheet_uuid"]
        result = self.commit(uid, 1, samples())
        self.assertEqual(result["edit_revision"], 2)
        active = api.get_processing_marks(uid)
        self.assertEqual([m["shape"] for m in active["paths"]], list(marks.SHAPES))
        self.assertEqual(bpy.ops.ed.undo(), {"FINISHED"})
        self.assertEqual(api.get_processing_marks(uid)["paths"], [])
        self.assertEqual(bpy.ops.ed.redo(), {"FINISHED"})
        self.assertEqual(api.get_processing_marks(uid), active)
        other, other_layout = sheet()
        processing.initialize(other, other_layout)
        processing.patch(other, other_layout, 1, samples(), manual=True)
        manual = processing.state_for(other, other_layout)
        self.assertEqual([m.pop("origin") for m in manual["paths"]], ["MANUAL"] * 7)
        self.assertEqual([m.pop("origin") for m in active["paths"]], ["AI"] * 7)
        self.assertEqual(manual["paths"], active["paths"])

    def test_retry_stale_and_manual_guard(self):
        image, layout = sheet()
        uid = api.enable_processing(image.name)["sheet_uuid"]
        saved = image[processing.KEY]
        ops = samples()
        bad = ops + [add("bad", "CIRCLE", center=[.5, .5], radius_mm=-1)]
        for batch in (bad, [None], [], [{"op": "add"}], ops + [ops[0]], [dict(ops[0], extra=True)]):
            self.assertFalse(api.preview_processing_patch(uid, 1, batch)["ok"])
        self.assertEqual(image[processing.KEY], saved)
        token = api.preview_processing_patch(uid, 1, ops)["preview_hash"]
        self.assertFalse(api.apply_processing_patch(uid, 1, ops, None, None)["ok"])
        self.assertFalse(api.apply_processing_patch(uid, 1, ops[:1], token, "first")["ok"])
        self.assertEqual(image[processing.KEY], saved)
        self.commit(uid, 1, ops, "first")
        edit = [dict(op="update", id="disc", values=dict(radius_mm=45))]
        stale = api.preview_processing_patch(uid, 2, edit)["preview_hash"]
        processing.patch(image, layout, 2, [
            dict(op="update", id="disc", values=dict(radius_mm=50)),
            dict(op="lock", id="arc"),
        ], manual=True)
        saved = image[processing.KEY]
        self.assertFalse(api.apply_processing_patch(uid, 2, edit, stale, "stale")["ok"])
        self.assertTrue(api.apply_processing_patch(uid, 1, ops, token, "first")["replayed"])
        self.assertFalse(api.apply_processing_patch(uid, 1, ops[:1], token, "first")["ok"])
        self.assertFalse(api.apply_processing_patch(uid, 1, ops, "changed", "first")["ok"])
        self.assertFalse(api.preview_processing_patch(uid, 3, [dict(op="unlock", id="arc")])["ok"])
        self.assertFalse(api.preview_processing_patch(uid, 3, edit)["ok"])
        self.assertFalse(api.preview_processing_patch(uid, 3, [dict(op="delete", id="arc")])["ok"])
        self.assertEqual(image[processing.KEY], saved)
        change = [dict(op="delete", id=k, skip_locked=True) for k in ("disc", "arc", "vertical")]
        result = self.commit(uid, 3, change, "approved")
        self.assertEqual(result["skipped"], ["disc", "arc"])
        self.assertEqual(result["changed"], ["vertical"])
        targets = api.list_processing_targets(uid)
        self.assertEqual(targets["locked"], ["arc"])
        self.assertEqual(targets["manual"], ["disc"])

    def test_isolation_copy_and_legacy(self):
        first, a = sheet()
        second, b = sheet()
        legacy = first[IMAGE_PROP_KEY]
        uid = api.enable_processing(first.name)["sheet_uuid"]
        self.assertEqual(first[IMAGE_PROP_KEY], legacy)
        self.assertNotIn(processing.KEY, second)
        uid2 = api.enable_processing(second.name)["sheet_uuid"]
        self.commit(uid, 1, samples()[:1])
        self.assertEqual(api.get_processing_marks(uid2)["paths"], [])
        first[processing.BINDING] = "original"
        first[processing.STATUS] = "verified"
        original_id = service.get_image_sheet_id(first)
        copy = first.copy()
        self.assertFalse(api.list_processing_targets(uid)["ok"])
        self.assertTrue(api.list_processing_targets(uid2)["ok"])
        fresh = processing.initialize(copy, service.get_layout(copy), renew=True)
        self.assertNotEqual(uid, fresh["sheet_uuid"])
        self.assertNotIn(processing.BINDING, copy)
        self.assertNotIn(processing.STATUS, copy)
        self.assertEqual(service.get_image_sheet_id(first), original_id)
        self.assertNotEqual(service.get_image_sheet_id(copy), original_id)
        self.assertEqual(service.find_image_by_sheet_id(original_id), first)
        self.assertEqual(first[processing.BINDING], "original")
        self.assertEqual(len(api.get_processing_marks(uid)["paths"]), 1)
        self.assertEqual(fresh["receipts"], {})
        copy[processing.KEY] = "{"
        self.assertTrue(api.list_processing_targets(uid)["ok"])
        with self.assertRaises(ValueError):
            service.save_layout(a, image=copy)
        self.assertEqual(copy[processing.KEY], "{")
        plain = bpy.data.images.new("TSS Test 086", width=128, height=128)
        fresh_uid = api.enable_processing(plain.name)["sheet_uuid"]
        service.clear_layout_cache()
        self.assertTrue(api.list_processing_targets(fresh_uid)["ok"])

    def test_split_and_review(self):
        image, layout = sheet()
        uid = processing.initialize(image, layout)["sheet_uuid"]
        ops = [
            add("disc", "CIRCLE", center=[.25, .25], radius_mm=60),
            add("groove", "V_LINE", start=[.75, .2], end=[.75, .4]),
            add("top", "H_LINE", anchor="BORDER", side="TOP", t0=.25, t1=.75),
            add("crossing", "ROUND_RECT", center=[.5, .7], width_mm=150, height_mm=80, radius_mm=20),
        ]
        self.commit(uid, 1, ops)
        new, child = service.split_region(layout, 1, "HORIZONTAL", image=image)
        state = processing.state_for(image, new)
        kept = by_id(state)
        self.assertEqual(kept["disc"]["center"], [.5, .25])
        self.assertEqual(kept["groove"]["region"], child["uuid"])
        self.assertEqual(kept["groove"]["start"], [.5, .2])
        borders = [p for p in state["paths"] if p.get("source_id") == "top"]
        self.assertEqual([(p["side"], p["t0"], p["t1"]) for p in borders],
                         [("TOP", .5, 1.), ("TOP", 0., .5)])
        review = state["conflicts"]
        self.assertEqual(review[0]["mark"]["center"], [.5, .7])
        self.assertEqual(len(review[0]["candidates"]), 2)
        self.assertEqual(api.get_processing_marks(uid)["conflicts"], review)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                processing.export_pair(image, new, tmp)
            self.assertEqual(list(Path(tmp).iterdir()), [])
        self.commit(uid, 3, [dict(op="resolve", id="crossing", values=dict(region=child["uuid"]))], "review")
        self.assertFalse(api.get_processing_marks(uid)["conflicts"])

    def test_shared_split_padding_and_lock(self):
        image, layout = sheet([0, 0, .5, 1], [.5, 0, 1, 1])
        uid = processing.initialize(image, layout)["sheet_uuid"]
        op = add("joint", "V_LINE", anchor="SHARED", other="rgn_1", side="RIGHT", t0=.25, t1=.75)
        self.commit(uid, 1, [op])
        new, child = service.split_region(layout, 2, "VERTICAL", image=image)
        state = processing.state_for(image, new)
        halves = state["paths"]
        self.assertEqual([p["other"] for p in halves], ["rgn_1", child["uuid"]])
        self.assertEqual([(p["t0"], p["t1"]) for p in halves], [(.25, .5), (.5, .75)])
        locked_id = halves[0]["id"]
        processing.patch(image, new, 3, [dict(op="lock", id=locked_id)], manual=True)
        new, _ = service.update_region(new, 2, {"padding_px": 5}, image=image)
        result = api.get_processing_marks(uid)
        self.assertTrue(result["conflicts"][0]["mark"]["locked"])
        self.assertEqual(result["conflicts"][0]["mark"]["source_id"], "joint")
        self.assertEqual(len(result["paths"]), 1)
        self.assertFalse(api.preview_processing_patch(uid, 5, [dict(op="disable", id=locked_id)])["ok"])
        processing.patch(image, new, 5, [dict(op="unlock", id=locked_id)], manual=True)
        processing.patch(image, new, 6, [dict(op="disable", id=locked_id)], manual=True)
        self.assertFalse(api.get_processing_marks(uid)["conflicts"])

    def test_move_resize_delete_and_replacement(self):
        image, layout = sheet([0, 0, .5, 1])
        uid = processing.initialize(image, layout)["sheet_uuid"]
        self.commit(uid, 1, samples()[:1])
        layout, _ = service.update_region(layout, 1, dict(rect_uv=[.25, 0, .75, 1]), image=image)
        self.assertFalse(api.get_processing_marks(uid)["conflicts"])
        layout, _ = service.update_region(layout, 1, dict(rect_uv=[.25, 0, 1, 1]), image=image)
        conflict = api.get_processing_marks(uid)["conflicts"][0]
        self.assertIn("缩放", conflict["reason"])
        self.commit(uid, 4, [dict(op="resolve", id="horizontal", values={"end": [.2, .1]})], "accept")
        layout = service.remove_region(layout, 1, image=image)
        self.assertEqual(api.get_processing_marks(uid)["conflicts"][0]["mark"]["end"], [.2, .1])
        replacement, _ = service.add_region(layout, rect_uv=[0, 0, 1, 1], padding_px=0, image=image)
        state = processing.state_for(image, replacement)
        self.assertEqual(state["retired"], [1])
        self.assertEqual(list(state["region_code"].values()), [2])
        self.assertEqual(len(state["conflicts"][0]["candidates"]), 1)

    def test_code_exhaustion_stale_snapshot_and_corruption(self):
        image, layout = sheet([0, 0, .5, 1], [.5, 0, 1, 1])
        state = processing.initialize(image, layout)
        layout["regions"].reverse()
        layout = service.save_layout(layout, image=image)
        self.assertEqual(processing.state_for(image, layout)["region_code"], state["region_code"])
        old = image[IMAGE_PROP_KEY], image[processing.KEY]
        stale = deepcopy(layout)
        stale["regions"][0]["uuid"] = "rgn_0"
        with self.assertRaises(ValueError):
            processing.state_for(image, stale)
        with self.assertRaises(ValueError):
            service.save_layout(stale, image=image)
        self.assertEqual((image[IMAGE_PROP_KEY], image[processing.KEY]), old)
        state = processing.identify(image)
        state["retired"] = list(range(3, 256))
        image[processing.KEY] = processing.encode(state)
        stale["regions"][0]["uuid"] = "new"
        with self.assertRaisesRegex(ValueError, "已耗尽"):
            service.save_layout(stale, image=image)
        self.assertEqual(image[IMAGE_PROP_KEY], old[0])
        for broken in ('{"version":2,"version":1}', '{"version":3}',
                       processing.encode(dict(state, retired=[1]))):
            image[processing.KEY] = broken
            with self.assertRaises(ValueError):
                processing.identify(image)

    def test_import_replacement_and_lost_shared_edge(self):
        image, layout = sheet([0, 0, .5, 1], [.5, 0, 1, 1])
        uid = processing.initialize(image, layout)["sheet_uuid"]
        joint = add("joint", "V_LINE", anchor="SHARED", other="rgn_1", side="RIGHT")
        self.commit(uid, 1, [joint, samples()[0]])
        changed, _ = service.update_region(layout, 2, dict(rect_uv=[.6, 0, 1, 1]), image=image)
        self.assertEqual(api.list_processing_targets(uid)["unresolved"], ["joint"])
        before = image[processing.KEY]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "新版布局.json"
            changed["regions"][0]["uuid"] = "rgn_1"
            path.write_text(json.dumps(changed), encoding="utf-8")
            self.assertFalse(service.import_layout_file(path, image=image)["ok"])
            self.assertEqual(image[processing.KEY], before)
            changed["regions"][0]["uuid"] = "rgn_3"
            path.write_text(json.dumps(changed), encoding="utf-8")
            self.assertTrue(service.import_layout_file(path, image=image)["ok"])
        self.assertEqual(api.list_processing_targets(uid)["unresolved"], ["joint", "horizontal"])
        self.assertEqual(api.get_processing_marks(uid, "rgn_1")["paths"], [])
        self.assertEqual(len(api.get_processing_marks(uid, "rgn_1")["conflicts"]), 1)

    def test_resize_overlap_and_empty_layout_review(self):
        image, layout = sheet()
        uid = processing.initialize(image, layout)["sheet_uuid"]
        circles = [add(str(i), "CIRCLE", center=[x, .5], radius_mm=100)
                   for i, x in enumerate((.3, .7))]
        self.commit(uid, 1, circles)
        changed, _ = service.update_region(layout, 1, dict(rect_uv=[0, 0, .45, 1]), image=image)
        review = api.get_processing_marks(uid)
        self.assertEqual(len(review["paths"]), 1)
        self.assertEqual(len(review["conflicts"]), 1)
        self.assertIn("overlap", review["conflicts"][0]["reason"])
        service.remove_region(changed, 1, image=image)
        self.commit(uid, 4, [dict(op="disable", id=k) for k in ("0", "1")], "empty")
        self.assertFalse(api.get_processing_marks(uid)["conflicts"])

    def test_mcp_fields_and_undo_branch(self):
        tools = json.loads((root / "trim_sheet_studio/ai_bridge/mcp_tools.json").read_text(encoding="utf-8"))
        contracts = [t["input_schema"]["properties"]["operations"] for t in tools["tools"]
                     if t["name"].endswith("_processing_patch")]
        self.assertEqual(len(contracts), 2)
        self.assertEqual(contracts[0], contracts[1])
        fields = contracts[0]["items"]["properties"]["values"]["properties"]
        self.assertEqual(set(fields), marks.FIELDS - {"id", "locked", "source_id", "origin"})
        self.assertEqual(fields["shape"]["enum"], list(marks.SHAPES))
        image, layout = sheet()
        uid = api.enable_processing(image.name)["sheet_uuid"]
        ops = samples()[:1]
        self.commit(uid, 1, ops)
        remove = [dict(op="delete", id="horizontal")]
        token = api.preview_processing_patch(uid, 2, remove)["preview_hash"]
        self.assertEqual(bpy.ops.ed.undo(), {"FINISHED"})
        ops[0]["values"]["gap_mm"] = 8.
        self.commit(uid, 1, ops, "other")
        self.assertFalse(api.apply_processing_patch(uid, 2, remove, token, "delete")["ok"])
        self.assertEqual(api.get_processing_marks(uid)["paths"][0]["gap_mm"], 8.)

    def test_immutable_export_and_reopen(self):
        image, layout = sheet()
        uid = api.enable_processing(image.name)["sheet_uuid"]
        self.commit(uid, 1, samples())
        with tempfile.TemporaryDirectory() as tmp:
            first = processing.export_pair(image, layout, tmp)
            self.assertEqual(first, processing.export_pair(image, layout, tmp))
            data = (first / "layout.json").read_bytes()
            self.assertEqual(data.decode(), image[IMAGE_PROP_KEY])
            edges = json.loads((first / "edges.json").read_bytes())
            self.assertEqual(edges["layout_sha256"], hashlib.sha256(data).hexdigest())
            self.assertEqual(edges["contract_version"], "2.0")
            self.assertEqual(edges["revision"], 1)
            self.assertEqual(len(edges["paths"]), 7)
            self.commit(uid, 2, [dict(op="delete", id="lid")], "second")
            second = processing.export_pair(image, layout, tmp)
            self.assertNotEqual(first, second)
            self.assertEqual(edges, json.loads((first / "edges.json").read_bytes()))
            (second / "edges.json").write_text("tampered")
            with self.assertRaises(ValueError):
                processing.export_pair(image, layout, tmp)
            self.assertEqual((second / "edges.json").read_text(), "tampered")
            expected = api.get_processing_marks(uid)
            path = str(Path(tmp) / "roundtrip.blend")
            bpy.ops.wm.save_as_mainfile(filepath=path, copy=True, check_existing=False)
            bpy.ops.wm.open_mainfile(filepath=path, load_ui=False, use_scripts=False)
            self.assertEqual(api.get_processing_marks(uid), expected)


if __name__ == "__main__":
    unittest.main(argv=[__file__], verbosity=2)
