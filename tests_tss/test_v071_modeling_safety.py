# -*- coding: utf-8 -*-
"""
0.7.1 Modeling Safety & UX Hardening Regression Suite (runs inside Blender).

Covers:
1. Default INSET strip turn (preserves outer width, L==W square direct turn, FIT_LOCKED distinct zones, welded conflict guard & edge highlight)
2. Multi-strip tube wrap (disjoint collinear & parallel strips never merge across gaps, L-shape/bent rejection, integer-only circumference repeats)
3. Strict layout resolution (corrupt JSON atomic cancel with 0 mesh/UV damage, honest pure-geometry mode)
4. Solidify safety (mixed closed cube + open strip skips closed island, open-back 0 isolated verts, 90-degree folded even-thickness exact 0.25m, partial welded selection guard & detach_selection)
5. Dynamic side-region dropdown & width recommendation + linked mesh (Alt+D) notice, single-user detach, and cancel rollback
"""

import os
import sys
import unittest

import bmesh
import bpy

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import trim_sheet_studio


def _make_mesh_obj(name, verts, faces):
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(verts, [], faces)
    mesh.update()
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.collection.objects.link(obj)
    bpy.ops.object.select_all(action="DESELECT")
    obj.select_set(True)
    bpy.context.view_layer.objects.active = obj
    bpy.context.view_layer.update()
    return obj


def _mesh_stats(obj):
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    res = {
        "verts": len(bm.verts),
        "faces": len(bm.faces),
        "isolated": sum(1 for v in bm.verts if not v.link_edges),
        "triple": sum(1 for e in bm.edges if len(e.link_faces) > 2),
        "zero_area": sum(1 for f in bm.faces if f.calc_area() < 1e-8),
        "face_sides": sorted(len(f.verts) for f in bm.faces),
    }
    bm.free()
    return res


def _select_edge_at_x(obj, target_x, max_z=None):
    bpy.context.view_layer.objects.active = obj
    bpy.ops.object.mode_set(mode="EDIT")
    bm = bmesh.from_edit_mesh(obj.data)
    for v in bm.verts:
        v.select = False
    for e in bm.edges:
        e.select = False
    for f in bm.faces:
        f.select = False
    matches = [
        e
        for e in bm.edges
        if all(
            abs(v.co.x - target_x) < 1e-4 and (max_z is None or v.co.z <= max_z + 1e-4)
            for v in e.verts
        )
    ]
    assert len(matches) == 1, f"Expected 1 edge at x={target_x}, found {len(matches)}"
    matches[0].select = True
    bm.select_mode = {"EDGE"}
    bm.select_flush_mode()
    bmesh.update_edit_mesh(obj.data)


class TestV071ModelingSafety(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            trim_sheet_studio.unregister()
        except Exception:
            pass
        trim_sheet_studio.register()

    @classmethod
    def tearDownClass(cls):
        try:
            trim_sheet_studio.unregister()
        except Exception:
            pass

    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        from trim_sheet_studio.ai_bridge import api
        from trim_sheet_studio.core import layout_service as service
        from trim_sheet_studio.schema.presets import get_preset_layout

        self.api = api
        self.service = service
        self.img = bpy.data.images.new("V071SafetySheet", width=2048, height=2048, alpha=True)
        self.layout = get_preset_layout("ULTIMATE_TRIM", resolution=[2048, 2048], texel_density=512.0)
        self.layout["image_name"] = self.img.name
        service.save_layout(self.layout, image=self.img)

        props = bpy.context.scene.tss_settings
        props.active_image = self.img
        props.active_region_id = 4

    def _make_flat_strip(self, name, length=2.0, width=0.25, rid=4, x0=0.0, y0=0.0):
        obj = _make_mesh_obj(
            name,
            [
                (x0, y0, 0.0),
                (x0 + length, y0, 0.0),
                (x0 + length, y0, width),
                (x0, y0, width),
            ],
            [(0, 1, 2, 3)],
        )
        if rid is not None:
            self.assertTrue(self.api.assign_faces_region(obj.name, [0], rid, image_name=self.img.name)["ok"])
            self.assertTrue(
                self.api.apply_trim_sync(obj.name, image_name=self.img.name, remainder_mode="STRICT_CROP")["ok"]
            )
        return obj

    def test_01_default_inset_strip_turn_and_welded_conflict_guard(self):
        # 1) Default strip_turn (omitting corner_placement) MUST use INSET so outer X stays exact 2.0m!
        bar = self._make_flat_strip("V071DefaultInset", length=2.0, width=0.25, rid=4)
        _select_edge_at_x(bar, 2.0)
        self.assertEqual(bpy.ops.tss.strip_turn(length_m=1.2, turn_direction="RIGHT"), {"FINISHED"})

        # Chain a second default INSET turn immediately (without manual re-selection) into a U-frame!
        self.assertEqual(bpy.ops.tss.strip_turn(length_m=1.5, turn_direction="RIGHT"), {"FINISHED"})
        bpy.ops.object.mode_set(mode="OBJECT")

        self.assertAlmostEqual(max(v.co.x for v in bar.data.vertices), 2.0, places=5)
        # 0.7.3 includes the existing 0.25 m corner in the 1.2 m outer height.
        self.assertAlmostEqual(min(v.co.z for v in bar.data.vertices), 0.25 - 1.2, places=5)
        st = _mesh_stats(bar)
        self.assertEqual(st["triple"], 0)
        self.assertEqual(st["faces"], 5)  # top body + corner1 + right body + corner2 + bottom bar
        self.assertTrue(all(s == 4 for s in st["face_sides"]))
        h_bar = self.api.check_trim_health(bar.name, image_name=self.img.name)
        self.assertTrue(h_bar["healthy"], h_bar)

        # 2) L == W square (0.25m x 0.25m) turns directly off free side without failing or slicing
        sq = self._make_flat_strip("V071SquareTurn", length=0.25, width=0.25, rid=4)
        _select_edge_at_x(sq, 0.25)
        self.assertEqual(bpy.ops.tss.strip_turn(length_m=1.0, turn_direction="RIGHT"), {"FINISHED"})
        bpy.ops.object.mode_set(mode="OBJECT")
        self.assertAlmostEqual(max(v.co.x for v in sq.data.vertices), 0.25, places=5)
        self.assertEqual(len(sq.data.polygons), 2)
        self.assertTrue(self.api.check_trim_health(sq.name, image_name=self.img.name)["healthy"])

        # 3) FIT_LOCKED region (#8): independent zones per created face avoid false incomplete_fit red highlight
        fit_strip = self._make_flat_strip("V071FitLockedTurn", length=1.0, width=0.5, rid=8)
        _select_edge_at_x(fit_strip, 1.0)
        self.assertEqual(
            bpy.ops.tss.strip_turn(length_m=0.5, turn_direction="RIGHT", corner_placement="EXTEND"),
            {"FINISHED"},
        )
        bpy.ops.object.mode_set(mode="OBJECT")
        zones = [d.value for d in fit_strip.data.attributes["tss_zone"].data]
        self.assertEqual(len(set(zones)), len(zones), f"Expected distinct zones per face, got {zones}")
        h_fit = self.api.check_trim_health(fit_strip.name, image_name=self.img.name)
        self.assertEqual(h_fit.get("incomplete_fit", []), [], h_fit)

        # 4) Welded side-edge conflict (2 stacked courses): INSET cancels cleanly with 0 5-gons & 0 triple edges and highlights conflict edge!
        stacked = _make_mesh_obj(
            "V071StackedWelded",
            [
                (0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (2.0, 0.0, 0.25), (0.0, 0.0, 0.25),
                (2.0, 0.0, 0.50), (0.0, 0.0, 0.50),
            ],
            [(0, 1, 2, 3), (3, 2, 4, 5)],
        )
        self.assertTrue(self.api.assign_faces_region(stacked.name, [0, 1], 4, image_name=self.img.name)["ok"])
        self.assertTrue(self.api.apply_trim_sync(stacked.name, image_name=self.img.name, remainder_mode="STRICT_CROP")["ok"])
        _select_edge_at_x(stacked, 2.0, max_z=0.25)
        self.assertEqual(
            bpy.ops.tss.strip_turn(length_m=1.0, turn_direction="LEFT", turn_style="SQUARE_CORNER", corner_placement="INSET"),
            {"CANCELLED"},
        )
        bm = bmesh.from_edit_mesh(stacked.data)
        sel_edges = [e for e in bm.edges if e.select]
        self.assertEqual(len(sel_edges), 1, "Must highlight ONLY the conflicting welded shared edge")
        self.assertEqual(len(sel_edges[0].link_faces), 2)
        bpy.ops.object.mode_set(mode="OBJECT")
        st_w = _mesh_stats(stacked)
        self.assertEqual(st_w["face_sides"], [4, 4])
        self.assertEqual(st_w["triple"], 0)

    def test_02_multi_strip_tube_wrap_and_integer_repeats(self):
        from trim_sheet_studio.core.trim_modeling import wrap_strip_to_tube

        # 1) Two disjoint collinear strips (x=[0,2] and x=[4,6], 2m empty gap): rolls into 2 independent 2m pipes!
        collinear = _make_mesh_obj(
            "V071TwoCollinear",
            [
                (0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (2.0, 0.0, 0.25), (0.0, 0.0, 0.25),
                (4.0, 0.0, 0.0), (6.0, 0.0, 0.0), (6.0, 0.0, 0.25), (4.0, 0.0, 0.25),
            ],
            [(0, 1, 2, 3), (4, 5, 6, 7)],
        )
        self.assertTrue(self.api.assign_faces_region(collinear.name, [0, 1], 4, image_name=self.img.name)["ok"])
        self.assertTrue(self.api.apply_trim_sync(collinear.name, image_name=self.img.name, remainder_mode="STRICT_CROP")["ok"])
        self.assertEqual(bpy.ops.tss.strip_to_tube(segments=12, circumference_repeats=1), {"FINISHED"})
        st_c = _mesh_stats(collinear)
        self.assertEqual(st_c["faces"], 24)
        self.assertEqual(st_c["triple"], 0)
        self.assertEqual(st_c["isolated"], 0)
        gap_verts = [v for v in collinear.data.vertices if 2.05 < v.co.x < 3.95]
        self.assertEqual(gap_verts, [], "Gap between disjoint collinear strips must be preserved")
        self.assertTrue(self.api.check_trim_health(collinear.name, image_name=self.img.name)["healthy"])

        # 2) Two parallel offset strips (y=0 and y=1): rolls into 2 independent pipes centered at y=0 and y=1!
        parallel = _make_mesh_obj(
            "V071TwoParallel",
            [
                (0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (2.0, 0.0, 0.25), (0.0, 0.0, 0.25),
                (0.0, 1.0, 0.0), (2.0, 1.0, 0.0), (2.0, 1.0, 0.25), (0.0, 1.0, 0.25),
            ],
            [(0, 1, 2, 3), (4, 5, 6, 7)],
        )
        self.assertTrue(self.api.assign_faces_region(parallel.name, [0, 1], 4, image_name=self.img.name)["ok"])
        self.assertTrue(self.api.apply_trim_sync(parallel.name, image_name=self.img.name, remainder_mode="STRICT_CROP")["ok"])
        self.assertEqual(bpy.ops.tss.strip_to_tube(segments=12, circumference_repeats=1), {"FINISHED"})
        st_p = _mesh_stats(parallel)
        self.assertEqual(st_p["faces"], 24)
        mid_y_verts = [v for v in parallel.data.vertices if 0.2 < v.co.y < 0.8]
        self.assertEqual(mid_y_verts, [], "Parallel offset strips must not merge across Y gap")
        self.assertTrue(self.api.check_trim_health(parallel.name, image_name=self.img.name)["healthy"])

        # 3) Non-rectangular L-shapes (both T-junction and welded 3-quad) & folded 90-deg strip are cleanly rejected
        l_t = _make_mesh_obj(
            "V071LShapeTJunction",
            [
                (0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (1.0, 0.0, 0.25), (0.0, 0.0, 0.25),
                (0.25, 0.0, 0.25), (0.25, 0.0, 1.0), (0.0, 0.0, 1.0),
            ],
            [(0, 1, 2, 3), (3, 4, 5, 6)],
        )
        self.assertEqual(bpy.ops.tss.strip_to_tube(segments=12), {"CANCELLED"})
        self.assertEqual(len(l_t.data.polygons), 2)

        l_welded = _make_mesh_obj(
            "V071LShapeWelded",
            [
                (0.0, 0.0, 0.0), (0.25, 0.0, 0.0), (1.0, 0.0, 0.0),
                (0.0, 0.0, 0.25), (0.25, 0.0, 0.25), (1.0, 0.0, 0.25),
                (0.0, 0.0, 1.0), (0.25, 0.0, 1.0),
            ],
            [(0, 1, 4, 3), (1, 2, 5, 4), (3, 4, 7, 6)],
        )
        self.assertEqual(bpy.ops.tss.strip_to_tube(segments=12), {"CANCELLED"})
        self.assertEqual(len(l_welded.data.polygons), 3)

        bent = _make_mesh_obj(
            "V071BentNoTube",
            [(0, 0, 0), (2, 0, 0), (2, 0, 0.25), (0, 0, 0.25), (2, 2, 0), (2, 2, 0.25)],
            [(0, 1, 2, 3), (1, 4, 5, 2)],
        )
        self.assertEqual(bpy.ops.tss.strip_to_tube(segments=12), {"CANCELLED"})
        self.assertEqual(len(bent.data.polygons), 2)

        # 4) Fractional circumference_repeats rejected; all integer repeats 1..8 produce 100% exact 1:1 TD
        frac_strip = self._make_flat_strip("V071FracTube", length=2.0, width=0.25, rid=4)
        for bad_k in (0.5, 1.1, 1.5, 0, 9):
            res_bad = wrap_strip_to_tube(frac_strip, self.layout, segments=12, circumference_repeats=bad_k)
            self.assertFalse(res_bad["ok"], (bad_k, res_bad))
        with self.assertRaises(TypeError):
            bpy.ops.tss.strip_to_tube(segments=12, circumference_repeats=1.5)
        self.assertEqual(len(frac_strip.data.polygons), 1)

        for n_seg, k_int in ((12, 1), (7, 2), (16, 3), (12, 5), (12, 8)):
            p_obj = self._make_flat_strip(f"V071Tube_{n_seg}_{k_int}", length=2.0, width=0.25, rid=4)
            self.assertEqual(bpy.ops.tss.strip_to_tube(segments=n_seg, circumference_repeats=k_int), {"FINISHED"})
            h = self.api.check_trim_health(p_obj.name, image_name=self.img.name)
            self.assertTrue(h["healthy"], (n_seg, k_int, h))

    def test_03_broken_layout_atomic_rejection_and_honest_no_trim_mode(self):
        # 1) Corrupt JSON in active image -> strip_to_tube, strip_turn, trim_solidify ALL cancel atomically!
        bar = self._make_flat_strip("V071BrokenLayout", length=2.0, width=0.25, rid=4)
        uv_before = sorted((round(l.uv.x, 6), round(l.uv.y, 6)) for l in bar.data.uv_layers.active.data)
        self.img[self.service.IMAGE_PROP_KEY] = "{"

        self.assertEqual(bpy.ops.tss.strip_to_tube(segments=12, circumference_repeats=1), {"CANCELLED"})
        self.assertEqual(bpy.ops.tss.trim_solidify(thickness_m=0.10), {"CANCELLED"})
        _select_edge_at_x(bar, 2.0)
        self.assertEqual(bpy.ops.tss.strip_turn(length_m=1.0), {"CANCELLED"})
        bpy.ops.object.mode_set(mode="OBJECT")

        self.assertEqual(len(bar.data.polygons), 1)
        uv_after = sorted((round(l.uv.x, 6), round(l.uv.y, 6)) for l in bar.data.uv_layers.active.data)
        self.assertEqual(uv_after, uv_before, "Corrupt layout must leave original UVs untouched")

        # Remove layout image completely -> assigned Trim object MUST still cancel (both Object & Edit Mode)!
        bpy.context.scene.tss_settings.active_image = None
        bpy.data.images.remove(self.img)
        self.img = None
        self.assertEqual(bpy.ops.tss.trim_solidify(thickness_m=0.10), {"CANCELLED"})
        _select_edge_at_x(bar, 2.0)
        self.assertEqual(bpy.ops.tss.strip_turn(length_m=1.0), {"CANCELLED"})
        bpy.ops.object.mode_set(mode="OBJECT")

        # 2) Pure unassigned geometry with no layout works cleanly and reports mapped_uv=False
        from trim_sheet_studio.core.trim_modeling import solidify_trim_faces, turn_trim_strip, wrap_strip_to_tube

        raw1 = self._make_flat_strip("V071PureGeom1", length=2.0, width=0.25, rid=None)
        r_tube = wrap_strip_to_tube(raw1, None, segments=8)
        self.assertTrue(r_tube["ok"] and not r_tube["mapped_uv"], r_tube)

        raw2 = self._make_flat_strip("V071PureGeom2", length=2.0, width=0.25, rid=None)
        _select_edge_at_x(raw2, 2.0)
        r_turn = turn_trim_strip(raw2, None, length_m=1.0)
        bpy.ops.object.mode_set(mode="OBJECT")
        self.assertTrue(r_turn["ok"] and not r_turn["mapped_uv"], r_turn)

        raw3 = self._make_flat_strip("V071PureGeom3", length=2.0, width=0.25, rid=None)
        r_sol = solidify_trim_faces(raw3, None, thickness_m=0.10)
        self.assertTrue(r_sol["ok"] and not r_sol["mapped_uv"], r_sol)

    def test_04_solidify_mixed_closed_open_back_fold_even_thickness_and_welded_guard(self):
        from trim_sheet_studio.core.trim_modeling import solidify_trim_faces

        # 1) Mixed closed cube + open strip: skips closed cube (stays 6 faces), thickens open strip cleanly!
        cube = [(x, y, z) for z in (0, 0.25) for y in (0, 0.25) for x in (0, 0.25)]
        cube_faces = [
            (0, 2, 3, 1), (4, 5, 7, 6), (0, 1, 5, 4),
            (2, 6, 7, 3), (0, 4, 6, 2), (1, 3, 7, 5),
        ]
        strip = [(3.0, 0.0, 0.0), (5.0, 0.0, 0.0), (5.0, 0.0, 0.25), (3.0, 0.0, 0.25)]
        mixed = _make_mesh_obj("V071MixedClosedOpen", cube + strip, cube_faces + [(8, 9, 10, 11)])
        r_mix = solidify_trim_faces(mixed, self.layout, thickness_m=0.10, fill_back=True, region_id=4, image=self.img)
        self.assertTrue(r_mix["ok"], r_mix)
        self.assertEqual(r_mix["skipped_closed_islands"], 1)
        cube_faces_after = sum(1 for p in mixed.data.polygons if p.center.x < 1.0)
        strip_faces_after = sum(1 for p in mixed.data.polygons if p.center.x > 1.0)
        self.assertEqual(cube_faces_after, 6, "Closed cube inside mixed mesh must NOT be doubled!")
        self.assertGreaterEqual(strip_faces_after, 6)
        st_m = _mesh_stats(mixed)
        self.assertTrue(all(s == 4 for s in st_m["face_sides"]))
        self.assertEqual(st_m["triple"], 0)
        self.assertEqual(st_m["isolated"], 0)

        # 2) Open-back solidify (fill_back=False) on 2x2 welded grid leaves ZERO isolated vertices!
        grid_v = [(x, 0.0, z) for z in range(3) for x in range(3)]
        grid_f = [(i, i + 1, i + 4, i + 3) for i in (0, 1, 3, 4)]
        grid_open = _make_mesh_obj("V071GridOpenBack", grid_v, grid_f)
        self.assertEqual(bpy.ops.tss.trim_solidify(thickness_m=0.25, fill_back=False), {"FINISHED"})
        st_go = _mesh_stats(grid_open)
        self.assertEqual(st_go["isolated"], 0, "Open-back solidify must not leave isolated interior vertices")
        self.assertEqual(st_go["triple"], 0)
        self.assertEqual(st_go["faces"], 12)  # 4 front + 8 outer rim

        # 3) 90-degree folded bend solidify: exact Even-Thickness 0.25m on BOTH panels!
        fold = _make_mesh_obj(
            "V071Fold90",
            [
                (0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (2.0, 0.0, 0.25), (0.0, 0.0, 0.25),
                (2.0, 2.0, 0.0), (2.0, 2.0, 0.25),
            ],
            [(0, 1, 2, 3), (1, 4, 5, 2)],
        )
        self.assertTrue(self.api.assign_faces_region(fold.name, [0, 1], 4, image_name=self.img.name)["ok"])
        self.assertTrue(self.api.apply_trim_sync(fold.name, image_name=self.img.name, remainder_mode="STRICT_CROP")["ok"])
        normals_before = [p.normal.copy() for p in fold.data.polygons]
        verts_before = [v.co.copy() for v in fold.data.vertices]

        # Split outer/inner thickness on non-planar bend must cancel cleanly
        self.assertEqual(
            bpy.ops.tss.trim_solidify(thickness_m=0.25, split_outer_inner=True, inner_thickness_m=0.10, fill_back=True),
            {"CANCELLED"},
        )
        self.assertEqual(len(fold.data.polygons), 2)

        # Oversized thickness causing inner corner self-intersection (2.5m on 2.0m panels) must cancel cleanly
        self.assertEqual(bpy.ops.tss.trim_solidify(thickness_m=2.5, fill_back=True), {"CANCELLED"})
        self.assertEqual(len(fold.data.polygons), 2)

        # Uniform 0.25m solidify produces exact [0.25, 0.25] perpendicular thickness & 100% Trim health!
        self.assertEqual(bpy.ops.tss.trim_solidify(thickness_m=0.25, fill_back=True), {"FINISHED"})
        st_f = _mesh_stats(fold)
        self.assertEqual(st_f["triple"], 0)
        self.assertEqual(st_f["isolated"], 0)
        self.assertEqual(st_f["zero_area"], 0)
        depths = []
        new_verts = list(fold.data.vertices)[6:]
        for vi, nrm in zip((0, 4), normals_before):
            delta = min((v.co - verts_before[vi] for v in new_verts), key=lambda d: d.length)
            depths.append(round(abs(delta.dot(nrm)), 5))
        self.assertEqual(depths, [0.25, 0.25], f"Expected exact 0.25m thickness on both panels, got {depths}")
        h_fold = self.api.check_trim_health(fold.name, image_name=self.img.name)
        self.assertTrue(h_fold["healthy"], h_fold)

        # 4) Partial Edit Mode selection on welded 2x2 grid:
        #    Default cancels with 0 triple edges and highlights the 2 welded conflict edges; detach_selection=True duplicates cleanly!
        grid_p = _make_mesh_obj("V071PartialGrid", grid_v, grid_f)
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_mode(type="FACE")
        bpy.ops.mesh.select_all(action="DESELECT")
        bm = bmesh.from_edit_mesh(grid_p.data)
        bm.faces.ensure_lookup_table()
        bm.faces[0].select_set(True)
        bmesh.update_edit_mesh(grid_p.data)

        self.assertEqual(bpy.ops.tss.trim_solidify(thickness_m=0.25, fill_back=True, detach_selection=False), {"CANCELLED"})
        bm_chk = bmesh.from_edit_mesh(grid_p.data)
        self.assertEqual(len([e for e in bm_chk.edges if e.select]), 2, "Must highlight the 2 welded conflict edges")

        # Re-select face 0 and run with detach_selection=True -> creates independent solid plaque with 0 triple edges!
        bpy.ops.mesh.select_mode(type="FACE")
        bpy.ops.mesh.select_all(action="DESELECT")
        bm = bmesh.from_edit_mesh(grid_p.data)
        bm.faces.ensure_lookup_table()
        bm.faces[0].select_set(True)
        bmesh.update_edit_mesh(grid_p.data)
        self.assertEqual(bpy.ops.tss.trim_solidify(thickness_m=0.25, fill_back=True, detach_selection=True), {"FINISHED"})
        bpy.ops.object.mode_set(mode="OBJECT")
        st_gp = _mesh_stats(grid_p)
        self.assertEqual(st_gp["triple"], 0)
        self.assertEqual(st_gp["faces"], 10)  # original 4 untouched + detached 6-face solid plaque

    def test_05_solidify_side_region_dropdown_and_linked_mesh_instances(self):
        from trim_sheet_studio.core.modeling_preflight import (
            count_mesh_instances,
            recommend_side_region_for_thickness,
        )
        from trim_sheet_studio.operators.modeling_ops import _get_solidify_side_region_items

        # 1) Dynamic side-region dropdown & width recommendation
        items = _get_solidify_side_region_items(None, bpy.context)
        self.assertEqual(items[0][0], "0")
        self.assertEqual(items[0][1], "跟随原区块")
        ids_in_menu = [it[0] for it in items]
        self.assertIn("6", ids_in_menu)
        lbl6 = next(it[1] for it in items if it[0] == "6")
        self.assertIn("#6", lbl6)
        self.assertIn("12.5cm", lbl6)

        best_125, w_125, _ = recommend_side_region_for_thickness(self.layout, 0.125)
        self.assertIsNotNone(best_125)
        self.assertAlmostEqual(w_125, 0.125, places=4)

        # Operator call with side_region_enum="6" assigns all rim faces to #6 with 100% Trim health
        strip_side = self._make_flat_strip("V071SideEnum", length=1.0, width=0.25, rid=4)
        self.assertEqual(bpy.ops.tss.trim_solidify(thickness_m=0.125, side_region_enum="6", fill_back=True), {"FINISHED"})
        rids = [d.value for d in strip_side.data.attributes["tss_region_id"].data]
        self.assertEqual(rids.count(6), 4, rids)
        self.assertEqual(rids.count(4), 2, rids)
        self.assertTrue(self.api.check_trim_health(strip_side.name, image_name=self.img.name)["healthy"])

        # 2) Linked mesh (Alt+D): default updates shared mesh, make_single_user=True detaches cleanly, failure rolls back!
        inst_a = self._make_flat_strip("V071LinkedA", length=2.0, width=0.25, rid=4)
        inst_b = inst_a.copy()
        bpy.context.collection.objects.link(inst_b)
        self.assertEqual(count_mesh_instances(inst_a)[0], 2)

        # Failed op with make_single_user=True must roll back so inst_a.data == inst_b.data and 0 orphan meshes leak!
        meshes_before = len(bpy.data.meshes)
        self.assertEqual(bpy.ops.tss.trim_solidify(thickness_m=0.0, make_single_user=True), {"CANCELLED"})
        self.assertEqual(inst_a.data, inst_b.data)
        self.assertEqual(len(bpy.data.meshes), meshes_before)

        # Successful op with make_single_user=True mutates ONLY inst_a; inst_b stays untouched 1-face strip!
        self.assertEqual(bpy.ops.tss.strip_to_tube(segments=12, make_single_user=True), {"FINISHED"})
        self.assertNotEqual(inst_a.data, inst_b.data)
        self.assertEqual(len(inst_a.data.polygons), 12)
        self.assertEqual(len(inst_b.data.polygons), 1)

        # Default make_single_user=False keeps native Blender linked-mesh sharing across instances
        inst_c = self._make_flat_strip("V071LinkedC", length=2.0, width=0.25, rid=4)
        inst_d = inst_c.copy()
        bpy.context.collection.objects.link(inst_d)
        self.assertEqual(bpy.ops.tss.strip_to_tube(segments=8, make_single_user=False), {"FINISHED"})
        self.assertEqual(inst_c.data, inst_d.data)
        self.assertEqual(len(inst_d.data.polygons), 8)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestV071ModelingSafety)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        sys.exit(1)
