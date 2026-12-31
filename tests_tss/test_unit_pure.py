# -*- coding: utf-8 -*-
"""
Pure-Python unit & contract test suite for Trim Sheet Studio (zero Blender dependency).

Run directly with:
    python3 -m unittest tests_tss/test_unit_pure.py -v
"""

import ast
import importlib.util
import json
import math
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
PKG_ROOT = ROOT / "trim_sheet_studio"


def _load_module_direct(mod_name, file_path):
    """Load a pure-Python submodule without triggering trim_sheet_studio/__init__.py or bpy."""
    spec = importlib.util.spec_from_file_location(mod_name, str(file_path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


# Bootstrap pure packages cleanly in sys.modules without importing bpy
def _bootstrap_pure_packages():
    import types

    for pkg_name, pkg_path in (
        ("trim_sheet_studio", PKG_ROOT),
        ("trim_sheet_studio.schema", PKG_ROOT / "schema"),
        ("trim_sheet_studio.core", PKG_ROOT / "core"),
    ):
        if pkg_name not in sys.modules:
            pkg = types.ModuleType(pkg_name)
            pkg.__path__ = [str(pkg_path)]
            sys.modules[pkg_name] = pkg


_bootstrap_pure_packages()
rules_mod = _load_module_direct("trim_sheet_studio.schema.rules", PKG_ROOT / "schema" / "rules.py")
schema_mod = _load_module_direct("trim_sheet_studio.schema.layout_schema", PKG_ROOT / "schema" / "layout_schema.py")
attrs_mod = _load_module_direct("trim_sheet_studio.schema.mesh_attrs", PKG_ROOT / "schema" / "mesh_attrs.py")
presets_mod = _load_module_direct("trim_sheet_studio.schema.presets", PKG_ROOT / "schema" / "presets.py")
gap_mod = _load_module_direct("trim_sheet_studio.core.gap_solver", PKG_ROOT / "core" / "gap_solver.py")
period_mod = _load_module_direct("trim_sheet_studio.core.period_math", PKG_ROOT / "core" / "period_math.py")
modeling_math_mod = _load_module_direct(
    "trim_sheet_studio.core.trim_modeling_math", PKG_ROOT / "core" / "trim_modeling_math.py"
)


class TestSchemaRules(unittest.TestCase):
    def test_legacy_aliases_and_defaults(self):
        for alias, expected_role, exp_fixed, exp_stretch in (
            ("SKIRT", "TILE_U", True, False),
            ("PANEL", "TILE_U", True, False),
            ("FIXED_U", "TILE_U", True, False),
            ("WALL", "TILE_UV", False, True),
            ("JAMB", "TILE_V", False, False),
            ("LOCKED", "FIT_LOCKED", False, False),
        ):
            r = rules_mod.normalize_rules({"role": alias})
            self.assertEqual(r["role"], expected_role)
            self.assertEqual(r["fixed_height"], exp_fixed)
            self.assertEqual(r["stretch"], exp_stretch)

    def test_invalid_rules_rejected(self):
        with self.assertRaises(ValueError):
            rules_mod.normalize_rules({"unknown_field": 1})
        with self.assertRaises(ValueError):
            rules_mod.normalize_rules({"role": "TILE_U", "stretch": True})
        with self.assertRaises(ValueError):
            rules_mod.normalize_rules({"role": "TILE_V", "fixed_height": True})
        with self.assertRaises(ValueError):
            rules_mod.normalize_rules({"role": "TILE_U", "fixed_height": False, "height_m": 0.5})
        for bad_h in (-0.1, float("nan"), float("inf"), True, "0.5"):
            with self.assertRaises(ValueError):
                rules_mod.normalize_rules({"role": "TILE_U", "fixed_height": True, "height_m": bad_h})

    def test_wall_alias_reports_locked_stretch_in_blocked(self):
        reg = {
            "tile_mode": "TILE_UV",
            "rules": rules_mod.normalize_rules({"role": "TILE_UV", "stretch": False}),
            "locks": ["stretch"],
            "physical_size_m": [1.0, 1.0],
        }
        blocked = rules_mod.merge(reg, {"role": "WALL"})
        self.assertEqual(blocked, ["stretch"])
        self.assertFalse(reg["rules"]["stretch"])

    def test_manual_lock_and_unlock(self):
        reg = {"tile_mode": "TILE_U", "rules": {}, "locks": [], "physical_size_m": [1.0, 0.5]}
        rules_mod.merge(reg, {"role": "TILE_U", "fixed_height": True, "height_m": 0.3}, manual=True)
        self.assertIn("fixed_height", reg["locks"])
        self.assertIn("height_m", reg["locks"])
        self.assertAlmostEqual(rules_mod.height(reg), 0.3)
        blocked = rules_mod.merge(reg, {"height_m": 0.4})
        self.assertEqual(blocked, ["height_m"])
        self.assertAlmostEqual(reg["rules"]["height_m"], 0.3)
        with self.assertRaises(ValueError):
            rules_mod.merge(reg, {}, manual=False, unlock=["height_m"])
        rules_mod.merge(reg, {"height_m": 0.0}, manual=True, unlock=["height_m"])
        self.assertNotIn("height_m", reg["locks"])
        self.assertAlmostEqual(rules_mod.height(reg), 0.5)


class TestLayoutSchemaAndPresets(unittest.TestCase):
    def test_zero_width_clamp_at_uv_one(self):
        reg = schema_mod.normalize_region({"id": 1, "rect_uv": [1.0, 1.0, 1.0, 1.0]}, [2048, 2048], 512.0)
        u0, v0, u1, v1 = reg["rect_uv"]
        self.assertGreater(u1 - u0, 0.05)
        self.assertGreater(v1 - v0, 0.05)
        self.assertLessEqual(u1, 1.0)
        self.assertLessEqual(v1, 1.0)
        self.assertGreater(reg["physical_size_m"][0], 0.0)
        self.assertGreater(reg["physical_size_m"][1], 0.0)

    def test_explicit_json_nulls_handled(self):
        raw = {
            "schema_version": None,
            "resolution": None,
            "texel_density_px_per_m": None,
            "default_padding_px": None,
            "grid_snap_px": None,
            "next_region_id": None,
            "regions": [
                {
                    "id": None,
                    "rect_uv": None,
                    "tile_mode": None,
                    "padding_px": None,
                    "rules": None,
                    "locks": None,
                    "ai_meta": None,
                }
            ],
        }
        lay = schema_mod.normalize_layout(raw)
        self.assertEqual(lay["schema_version"], schema_mod.SCHEMA_VERSION)
        self.assertEqual(lay["resolution"], [2048, 2048])
        self.assertEqual(len(lay["regions"]), 1)
        self.assertEqual(lay["regions"][0]["id"], 1)

    def test_get_region_by_id_guards_none_and_index(self):
        lay = presets_mod.get_preset_layout("ULTIMATE_TRIM")
        self.assertIsNone(schema_mod.get_region_by_id(lay, None))
        self.assertIsNone(schema_mod.get_region_by_id(lay, 0))
        idx = schema_mod.index_regions_by_id(lay)
        self.assertEqual(len(idx), 10)
        self.assertEqual(idx[9]["tile_mode"], "TILE_UV")
        self.assertEqual(idx[8]["tile_mode"], "FIT_LOCKED")

    def test_layout_to_json_fast_path_and_future_version_rejection(self):
        lay = presets_mod.get_preset_layout("SIMPLE_ARCH")
        j1 = schema_mod.layout_to_json(lay)
        j2 = schema_mod.layout_to_json(lay, normalized=True)
        self.assertEqual(j1, j2)
        with self.assertRaises(ValueError):
            schema_mod.layout_from_json('{"schema_version": "99.0", "regions": []}')

    def test_presets_reject_unknown_key(self):
        for key in presets_mod.VALID_PRESETS:
            lay = presets_mod.get_preset_layout(key)
            self.assertGreaterEqual(len(lay["regions"]), 4)
        with self.assertRaises(ValueError):
            presets_mod.get_preset_layout("NON_EXISTENT_PRESET")

    def test_orient_codec_roundtrip(self):
        for rot in range(4):
            for fu in (False, True):
                for fv in (False, True):
                    mask = attrs_mod.encode_orient(rot, fu, fv)
                    self.assertEqual(attrs_mod.decode_orient(mask), (rot, fu, fv))


class TestGapSolverAndPeriodMath(unittest.TestCase):
    def test_uncut_phase_preserves_density_and_clamps_long_spans(self):
        phase = period_mod.uncut_phase
        self.assertEqual(phase((1.25, 0.5)), (0.25, 0.75, 1))
        self.assertEqual(phase((0.875, 0.25)), (0.0, 0.25, 0))
        self.assertEqual(phase((1.125, -0.25)), (0.25, 0.0, 0))
        self.assertEqual(phase((0.0, 15)), (0.0, 1.0, 0))

    def test_gap_solver_ultimate_trim(self):
        lay = presets_mod.get_preset_layout("ULTIMATE_TRIM")
        gap = gap_mod.find_empty_gap_rect(lay, 0.5, 0.70)
        self.assertEqual(gap, (0.0, 0.65625, 1.0, 0.75))
        self.assertIsNone(gap_mod.find_empty_gap_rect(lay, 0.5, 0.1))
        largest = gap_mod.find_largest_empty_gap(lay)
        self.assertEqual(largest, (0.0, 0.65625, 1.0, 0.75))
        self.assertEqual(gap_mod.find_largest_empty_gap({"regions": []}), (0.0, 0.0, 1.0, 1.0))

    def test_snap_value_with_guides(self):
        v, g = gap_mod.snap_value_with_guides(0.746, [0.0, 0.75, 1.0], 0.01, 2048, 32, False)
        self.assertEqual((v, g), (0.75, 0.75))
        v2, g2 = gap_mod.snap_value_with_guides(0.30, [0.0, 1.0], 0.01, 2048, 32, False)
        self.assertIsNone(g2)
        self.assertAlmostEqual((v2 * 2048) % 32, 0.0, places=3)
        v3, g3 = gap_mod.snap_value_with_guides(0.746, [0.0, 0.75, 1.0], 0.01, 2048, 32, True)
        self.assertEqual((v3, g3), (0.746, None))

    def test_cycle_all_modes_and_anchors(self):
        self.assertEqual(period_mod.cycle(2.3, 1.0, "FIT_NEAREST", "START"), (0.0, 2))
        self.assertEqual(period_mod.cycle(2.3, 1.0, "FIT_CEIL", "START"), (0.0, 3))
        self.assertEqual(period_mod.cycle(2.3, 1.0, "FIT_FLOOR", "START"), (0.0, 2))
        self.assertEqual(period_mod.cycle(0.3, 1.0, "FIT_FLOOR", "START"), (0.0, 1))
        self.assertEqual(period_mod.breakpoints(period_mod.cycle(5.0, 4.0, "STRICT_CROP", "CENTER")), [0.1, 0.9])
        p0, p1, _ = period_mod.phase(period_mod.cycle(1.0, 4.0, "STRICT_CROP", "END"), 0.0, 1.0)
        self.assertAlmostEqual(p0, 0.75, places=6)
        self.assertAlmostEqual(p1, 1.0, places=6)
        with self.assertRaises(ValueError):
            period_mod.cycle(2.0, 1.0, "NONE", "START")
        with self.assertRaises(ValueError):
            period_mod.cycle(100000.0, 0.01, "STRICT_CROP", "START")

    def test_tile_v_and_keep_aspect_period(self):
        reg_v = {
            "tile_mode": "TILE_V",
            "physical_size_m": [0.5, 1.0],
            "full_span_u": False,
            "full_span_v": False,
        }
        self.assertIsNone(period_mod.get_face_cut_period(reg_v, "U", True, "KEEP_ASPECT", 1.0, 2.0))
        self.assertAlmostEqual(period_mod.get_face_cut_period(reg_v, "V", True, "KEEP_ASPECT", 1.0, 2.0), 2.0)
        self.assertAlmostEqual(period_mod.get_face_cut_period(reg_v, "V", True, "STRICT_TD", 1.0, 2.0), 1.0)

    def test_compute_target_panel_size_all_tile_modes(self):
        from types import SimpleNamespace

        self.assertEqual(rules_mod.normalize_resize_mode(None), "NONE")
        self.assertEqual(rules_mod.normalize_resize_mode("continuous"), "CONTINUOUS")
        with self.assertRaises(ValueError):
            rules_mod.normalize_resize_mode("UNKNOWN")
        self.assertEqual(rules_mod.resize_mode_from_settings(SimpleNamespace(auto_resize_single=False, auto_resize_continuous=False)), "NONE")
        self.assertEqual(rules_mod.resize_mode_from_settings(SimpleNamespace(auto_resize_single=True, auto_resize_continuous=False)), "SINGLE")
        self.assertEqual(rules_mod.resize_mode_from_settings(SimpleNamespace(auto_resize_single=False, auto_resize_continuous=True)), "CONTINUOUS")

        reg_fit = {"tile_mode": "FIT_LOCKED", "physical_size_m": [2.0, 1.0], "rules": {}}
        reg_u = {"tile_mode": "TILE_U", "physical_size_m": [1.0, 0.5], "rules": {}}
        reg_u_fixed = {
            "tile_mode": "TILE_U",
            "physical_size_m": [1.0, 0.5],
            "rules": {"role": "TILE_U", "fixed_height": True, "height_m": 0.4, "crop": "STRICT_CROP"},
        }
        reg_v = {"tile_mode": "TILE_V", "physical_size_m": [0.5, 1.0], "rules": {}}
        reg_uv = {"tile_mode": "TILE_UV", "physical_size_m": [1.0, 1.0], "rules": {}}

        # NONE preserves original dimensions
        self.assertEqual(period_mod.compute_target_panel_size(reg_u, 2.6, 0.8, "NONE"), (2.6, 0.8))
        # SINGLE matches 1x (W, H) for every tile mode
        self.assertEqual(period_mod.compute_target_panel_size(reg_fit, 4.0, 2.0, "SINGLE"), (2.0, 1.0))
        self.assertEqual(period_mod.compute_target_panel_size(reg_u, 2.6, 0.8, "SINGLE"), (1.0, 0.5))
        self.assertEqual(period_mod.compute_target_panel_size(reg_v, 0.9, 2.6, "SINGLE"), (0.5, 1.0))
        self.assertEqual(period_mod.compute_target_panel_size(reg_uv, 2.6, 1.7, "SINGLE"), (1.0, 1.0))
        # CONTINUOUS snaps tiling axis(es) to integer periods and non-tiling axis to exact region size
        self.assertEqual(period_mod.compute_target_panel_size(reg_fit, 4.0, 2.0, "CONTINUOUS"), (2.0, 1.0))
        self.assertEqual(period_mod.compute_target_panel_size(reg_u, 2.6, 0.8, "CONTINUOUS", "FIT_NEAREST"), (3.0, 0.5))
        self.assertEqual(period_mod.compute_target_panel_size(reg_u, 2.3, 0.8, "CONTINUOUS", "FIT_CEIL"), (3.0, 0.5))
        self.assertEqual(period_mod.compute_target_panel_size(reg_u, 2.7, 0.8, "CONTINUOUS", "FIT_FLOOR"), (2.0, 0.5))
        self.assertEqual(period_mod.compute_target_panel_size(reg_u, 2.6, 0.8, "CONTINUOUS", "STRICT_CROP"), (3.0, 0.5))
        self.assertEqual(period_mod.compute_target_panel_size(reg_u_fixed, 2.6, 0.8, "CONTINUOUS"), (3.0, 0.4))
        self.assertEqual(period_mod.compute_target_panel_size(reg_v, 0.9, 2.6, "CONTINUOUS", "FIT_NEAREST"), (0.5, 3.0))
        self.assertEqual(period_mod.compute_target_panel_size(reg_uv, 2.6, 1.7, "CONTINUOUS", "FIT_NEAREST"), (3.0, 2.0))
        self.assertEqual(period_mod.compute_target_panel_size(reg_uv, 0.2, 0.2, "CONTINUOUS", "FIT_FLOOR"), (1.0, 1.0))

    def test_resolve_grid_axis_target_welded_courses(self):
        # Empty request preserves unselected row/column dimension
        self.assertEqual(period_mod.resolve_grid_axis_target([], 1.75, "SINGLE"), (1.75, None))
        # Equal periods (4m baseboard + 4m wall)
        reqs_4 = [
            {"target": 4.0, "is_tiling": True, "period": 4.0, "crop": "FIT_NEAREST"},
            {"target": 4.0, "is_tiling": True, "period": 4.0, "crop": "FIT_NEAREST"},
        ]
        self.assertEqual(period_mod.resolve_grid_axis_target(reqs_4, 2.0, "SINGLE"), (4.0, None))
        self.assertEqual(period_mod.resolve_grid_axis_target(reqs_4, 7.5, "CONTINUOUS"), (8.0, None))
        # Different power-of-2 periods (1m baseboard + 2m wall -> LCM 2m)
        reqs_1_2 = [
            {"target": 1.0, "is_tiling": True, "period": 1.0, "crop": "FIT_NEAREST"},
            {"target": 2.0, "is_tiling": True, "period": 2.0, "crop": "FIT_NEAREST"},
        ]
        self.assertEqual(period_mod.resolve_grid_axis_target(reqs_1_2, 5.3, "SINGLE"), (2.0, None))
        self.assertEqual(period_mod.resolve_grid_axis_target(reqs_1_2, 5.3, "CONTINUOUS"), (6.0, None))
        # Rational LCM (1.5m + 2.0m -> 6.0m in CONTINUOUS; stays 2.0m in SINGLE to avoid multi-tile blowup)
        reqs_15_2 = [
            {"target": 1.5, "is_tiling": True, "period": 1.5, "crop": "FIT_NEAREST"},
            {"target": 2.0, "is_tiling": True, "period": 2.0, "crop": "FIT_NEAREST"},
        ]
        self.assertEqual(period_mod.resolve_grid_axis_target(reqs_15_2, 5.3, "SINGLE"), (2.0, None))
        self.assertEqual(period_mod.resolve_grid_axis_target(reqs_15_2, 5.3, "CONTINUOUS"), (6.0, None))
        # Rational third (1/3 m + 1.0 m -> 1.0 m)
        reqs_third = [
            {"target": 1.0 / 3.0, "is_tiling": True, "period": 1.0 / 3.0, "crop": "FIT_NEAREST"},
            {"target": 1.0, "is_tiling": True, "period": 1.0, "crop": "FIT_NEAREST"},
        ]
        val_third, warn_third = period_mod.resolve_grid_axis_target(reqs_third, 2.7, "CONTINUOUS")
        self.assertAlmostEqual(val_third, 3.0, places=5)
        self.assertIsNone(warn_third)
        # Incommensurate periods cap LCM to avoid huge blowups (fallback to max period = 1.93m)
        reqs_weird = [
            {"target": 1.37, "is_tiling": True, "period": 1.37, "crop": "FIT_NEAREST"},
            {"target": 1.93, "is_tiling": True, "period": 1.93, "crop": "FIT_NEAREST"},
        ]
        val_weird, warn_weird = period_mod.resolve_grid_axis_target(reqs_weird, 3.8, "CONTINUOUS")
        self.assertAlmostEqual(val_weird, 3.86, places=4)
        self.assertIsNone(warn_weird)
        # Rigid (FIT_LOCKED 2.0m) governs over tiling (TILE_U 4.0m)
        reqs_rigid_tile = [
            {"target": 4.0, "is_tiling": True, "period": 4.0, "crop": "FIT_NEAREST"},
            {"target": 2.0, "is_tiling": False, "period": 2.0, "crop": "FIT_NEAREST"},
        ]
        self.assertEqual(period_mod.resolve_grid_axis_target(reqs_rigid_tile, 3.0, "CONTINUOUS"), (2.0, None))
        self.assertEqual(period_mod.resolve_grid_axis_target(reqs_rigid_tile, 3.0, "SINGLE"), (2.0, None))
        # Conflicting rigid widths preserve cur_len and emit warning
        reqs_conflict = [
            {"target": 1.5, "is_tiling": False, "period": 1.5, "crop": "FIT_NEAREST"},
            {"target": 2.0, "is_tiling": False, "period": 2.0, "crop": "FIT_NEAREST"},
        ]
        val_c, warn_c = period_mod.resolve_grid_axis_target(reqs_conflict, 2.4, "SINGLE", axis_label="X")
        self.assertAlmostEqual(val_c, 2.4, places=5)
        self.assertIn("不同固定宽度", warn_c)

    def test_compute_anchored_grid_coords_and_bevel_meta(self):
        # 1) Bottom-left pivot (0.0 == c0) -> pins start at 0.0, grows rightward
        self.assertEqual(
            period_mod.compute_anchored_grid_coords([0.0, 2.0], [4.0], pivot_coord=0.0),
            [0.0, 4.0],
        )
        # 2) Top-right pivot (0.0 == cn) -> pins end at 0.0, grows leftward
        self.assertEqual(
            period_mod.compute_anchored_grid_coords([-2.0, 0.0], [4.0], pivot_coord=0.0),
            [-4.0, 0.0],
        )
        # 3) Center pivot (0.0 == mid) -> symmetric resize around 0.0
        self.assertEqual(
            period_mod.compute_anchored_grid_coords([-1.0, 1.0], [4.0], pivot_coord=0.0),
            [-2.0, 2.0],
        )
        # 4) Internal grid seam pivot (0.0 == c1) -> pins seam at 0.0
        self.assertEqual(
            period_mod.compute_anchored_grid_coords([-0.5, 0.0, 1.5], [0.25, 1.0], pivot_coord=0.0),
            [-0.25, 0.0, 1.0],
        )
        # 5) Proportional interior pivot (t = 0.25) -> preserves pivot at 0.0
        res_prop = period_mod.compute_anchored_grid_coords([-0.5, 1.5], [4.0], pivot_coord=0.0)
        self.assertAlmostEqual(res_prop[0], -1.0, places=5)
        self.assertAlmostEqual(res_prop[1], 3.0, places=5)
        # 6) External pivot (outside [10, 12.6]) -> pins start (10.0) by default or end when prefer_end=True
        self.assertEqual(
            period_mod.compute_anchored_grid_coords([10.0, 12.6], [3.0], pivot_coord=0.0),
            [10.0, 13.0],
        )
        self.assertEqual(
            period_mod.compute_anchored_grid_coords([10.0, 12.6], [3.0], pivot_coord=0.0, prefer_end=True),
            [9.6, 12.6],
        )
        # 7) SD 45-degree bevel edge contract normalization in ai_meta
        lay = schema_mod.normalize_layout(
            {
                "version": "1.3",
                "resolution": [2048, 2048],
                "texel_density_px_per_m": 512.0,
                "regions": [
                    {
                        "id": 1,
                        "rect_uv": [0, 0, 1, 0.125],
                        "ai_meta": {"bevel_edges": ["top", "BOTTOM", "top", "BOGUS"], "bevel_width_px": 12},
                    },
                    {"id": 2, "rect_uv": [0, 0.5, 1, 1.0]},
                ],
            }
        )
        m1 = lay["regions"][0]["ai_meta"]
        self.assertEqual(m1["bevel_edges"], ["TOP", "BOTTOM"])
        self.assertAlmostEqual(m1["bevel_angle_deg"], 45.0)
        self.assertEqual(m1["bevel_width_px"], 12)
        m2 = lay["regions"][1]["ai_meta"]
        self.assertEqual(m2["bevel_edges"], [])
        self.assertAlmostEqual(m2["bevel_angle_deg"], 0.0)
        self.assertEqual(m2["bevel_width_px"], 0)

    def test_v069_miter_redline_snap_and_frame_recipes(self):
        # 1) Image 3 right miter: top [0, 4.3], bottom [0, 3.8], period 4.0 -> cut at 4.0/4.3 snaps to 3.8/4.3!
        top_hi = 3.8 / 4.3
        cuts, edge_cuts, inner_idxs = period_mod.resolve_miter_cut_positions(
            [4.0 / 4.3], [(0.0, top_hi), (0.0, 1.0)]
        )
        self.assertEqual(len(cuts), 1)
        self.assertAlmostEqual(cuts[0], top_hi, places=6)
        self.assertEqual(inner_idxs, {0})
        self.assertAlmostEqual(edge_cuts[0][0], 1.0, places=6)  # existing bottom inner corner vert (NO split)
        self.assertAlmostEqual(edge_cuts[1][0], top_hi, places=6)  # exact top red-line split

        # 2) Long double cut: top [0, 8.3], bottom [0, 7.8], cuts at 4.0 and 8.0 -> interior quad + red-line cap
        cuts2, edge_cuts2, inner2 = period_mod.resolve_miter_cut_positions(
            [4.0 / 8.3, 8.0 / 8.3], [(0.0, 7.8 / 8.3), (0.0, 1.0)]
        )
        self.assertEqual(len(cuts2), 2)
        self.assertAlmostEqual(cuts2[0], 4.0 / 8.3, places=6)
        self.assertAlmostEqual(cuts2[1], 7.8 / 8.3, places=6)
        self.assertEqual(inner2, {1})
        self.assertAlmostEqual(edge_cuts2[0][1], 1.0, places=6)

        # 3) Left miter: top [0, 4.3], bottom [0.5, 4.3], cut at 0.3/4.3 snaps to left inner corner 0.5/4.3!
        cuts_l, edge_cuts_l, inner_l = period_mod.resolve_miter_cut_positions(
            [0.3 / 4.3], [(0.5 / 4.3, 1.0), (0.0, 1.0)]
        )
        self.assertEqual(len(cuts_l), 1)
        self.assertAlmostEqual(cuts_l[0], 0.5 / 4.3, places=6)
        self.assertEqual(inner_l, {0})
        self.assertAlmostEqual(edge_cuts_l[0][0], 0.0, places=6)

        # 4) Interior cut strictly inside body stays unchanged; stubby no-body miter returns empty safely
        cuts_in, _, inner_in = period_mod.resolve_miter_cut_positions(
            [4.0 / 5.0], [(0.0, 4.5 / 5.0), (0.0, 1.0)]
        )
        self.assertEqual(len(cuts_in), 1)
        self.assertAlmostEqual(cuts_in[0], 0.8, places=6)
        self.assertEqual(inner_in, set())
        self.assertEqual(
            period_mod.resolve_miter_cut_positions([0.5], [(0.6, 1.0), (0.0, 0.4)]),
            ([], [], set()),
        )

        # 5) Strip width resolver & angle snapping
        self.assertAlmostEqual(
            modeling_math_mod.resolve_region_strip_width({"tile_mode": "TILE_U", "physical_size_m": [4.0, 0.25]}),
            0.25,
        )
        self.assertAlmostEqual(
            modeling_math_mod.resolve_region_strip_width({"tile_mode": "TILE_V", "physical_size_m": [0.5, 4.0]}),
            0.5,
        )
        self.assertAlmostEqual(modeling_math_mod.snap_angle_deg(89.9999, 0.0), 90.0)
        self.assertAlmostEqual(modeling_math_mod.snap_angle_deg(180.0, 90.0), -90.0)
        self.assertAlmostEqual(modeling_math_mod.snap_angle_deg(45.0, 45.0), 90.0)

        # 6) Frame recipes: positive signed volume, exact outward normals, watertight MITER_45 manifoldness
        def _signed_volume(verts, faces):
            vol6 = 0.0
            for a, b, c, d in faces:
                for i0, i1, i2 in ((a, b, c), (a, c, d)):
                    x0, y0, z0 = verts[i0]
                    x1, y1, z1 = verts[i1]
                    x2, y2, z2 = verts[i2]
                    vol6 += x0 * (y1 * z2 - z1 * y2) - y0 * (x1 * z2 - z1 * x2) + z0 * (x1 * y2 - y1 * x2)
            return vol6 / 6.0

        r_door = modeling_math_mod.build_trim_frame_recipe(
            width_m=1.2, height_m=2.2, depth_m=0.25, bar_width_m=0.25, frame_type="DOOR_3", corner_style="BUTT_JOINT"
        )
        self.assertEqual(len(r_door["faces"]), 18)  # 3 solid rectangular bars * 6 faces
        self.assertGreater(_signed_volume(r_door["verts"], r_door["faces"]), 0.2)
        self.assertEqual(min(v[0] for v in r_door["verts"]), 0.0)
        self.assertEqual(min(v[2] for v in r_door["verts"]), 0.0)

        r_win = modeling_math_mod.build_trim_frame_recipe(
            width_m=1.6,
            height_m=1.8,
            depth_m=0.25,
            bar_width_m=0.25,
            frame_type="WINDOW_4",
            corner_style="BUTT_JOINT",
            mullion_v=1,
            mullion_h=1,
            pivot="BOTTOM_CENTER",
        )
        self.assertEqual(len(r_win["faces"]), 42)  # 4 outer + 1 vertical + 2 split horizontal transoms = 7 boxes
        self.assertAlmostEqual(min(v[0] for v in r_win["verts"]), -0.8, places=5)
        self.assertAlmostEqual(max(v[0] for v in r_win["verts"]), 0.8, places=5)
        self.assertGreater(_signed_volume(r_win["verts"], r_win["faces"]), 0.3)

        for ft, exp_faces in (("DOOR_3", 14), ("WINDOW_4", 16)):
            rm = modeling_math_mod.build_trim_frame_recipe(
                width_m=1.4, height_m=2.0, depth_m=0.25, bar_width_m=0.25, frame_type=ft, corner_style="MITER_45"
            )
            self.assertEqual(len(rm["faces"]), exp_faces)
            self.assertGreater(_signed_volume(rm["verts"], rm["faces"]), 0.2)
            # Every directed half-edge in a watertight manifold has an exact reverse partner
            half_edges = {}
            for f in rm["faces"]:
                for k in range(4):
                    he = (f[k], f[(k + 1) % 4])
                    half_edges[he] = half_edges.get(he, 0) + 1
            self.assertTrue(all(cnt == 1 for cnt in half_edges.values()))
            self.assertTrue(all((b, a) in half_edges for (a, b) in half_edges))

    def test_v0610_strict_json_validation_ai_meta_preservation_and_dynamic_presets(self):
        # 1) Strict external JSON rejects unrelated dicts, arrays, nulls, non-dict regions, and bad rect_uv
        for bad_json in (
            '{"project": "demo"}',
            "[]",
            "null",
            '{"regions": [42]}',
            '{"regions": [{}]}',
            '{"regions": [{"id": 1, "rect_uv": [0, 0, "x", 1]}]}',
            '{"regions": [{"id": 1, "rect_uv": [0, 0, 1, 0.25], "ai_meta": "not-a-dict"}]}',
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad_json}"):
                schema_mod.layout_from_json(bad_json, strict=True)

        # Non-dict ai_meta also fails cleanly (ValueError, never unhandled AttributeError) in non-strict normalize_layout
        with self.assertRaises(ValueError):
            schema_mod.normalize_layout({"regions": [{"id": 1, "rect_uv": [0, 0, 1, 0.25], "ai_meta": "bad"}]})

        # 2) Unknown ai_meta extension keys survive normalization & JSON round-trip
        lay_ext = schema_mod.normalize_layout(
            {
                "resolution": [2048, 2048],
                "texel_density_px_per_m": 512.0,
                "regions": [
                    {
                        "id": 1,
                        "rect_uv": [0.0, 0.0, 1.0, 0.0625],
                        "padding_px": 2,
                        "tile_mode": "TILE_U",
                        "ai_meta": {
                            "semantic_role": "frame",
                            "bevel_edges": ["TOP", "BOTTOM"],
                            "edge_extra": {"normal_handedness": "RIGHT", "tag": "custom_v2"},
                        },
                    }
                ],
            },
            strict=True,
        )
        rt = schema_mod.layout_from_json(schema_mod.layout_to_json(lay_ext, normalized=True), strict=True)
        self.assertEqual(rt["regions"][0]["ai_meta"]["edge_extra"], {"normal_handedness": "RIGHT", "tag": "custom_v2"})

        # 3) Effective pixel size helper vs raw pixels (full-span U unpadded, non-full-span V inset by 2px top/bottom)
        raw_w, raw_h, eff_w, eff_h = schema_mod.compute_effective_pixel_size(rt["regions"][0], [2048, 2048])
        self.assertEqual((raw_w, raw_h, eff_w, eff_h), (2048.0, 128.0, 2048.0, 124.0))

        # 4) Dynamic preset names accurately reflect 2K vs 4K physical widths at 512 px/m
        p2k = presets_mod.get_preset_layout("ULTIMATE_TRIM", resolution=(2048, 2048), texel_density=512.0)
        p4k = presets_mod.get_preset_layout("ULTIMATE_TRIM", resolution=(4096, 4096), texel_density=512.0)
        r4_2k = schema_mod.get_region_by_id(p2k, 4)
        r4_4k = schema_mod.get_region_by_id(p4k, 4)
        self.assertIn("(0.25m)", r4_2k["name"])
        self.assertAlmostEqual(r4_2k["physical_size_m"][1], 0.25, places=4)
        self.assertIn("(0.5m)", r4_4k["name"])
        self.assertAlmostEqual(r4_4k["physical_size_m"][1], 0.5, places=4)

    def test_v0610_frame_recipe_face_surfaces_and_cross_widths(self):
        # Shallow 7-bar BUTT_JOINT window (1.6x1.8m, bar=0.25m, depth=0.125m): 14 FRONT_BACK, 14 DEPTH_SIDE, 14 END_CAP
        r_win = modeling_math_mod.build_trim_frame_recipe(
            width_m=1.6,
            height_m=1.8,
            depth_m=0.125,
            bar_width_m=0.25,
            frame_type="WINDOW_4",
            corner_style="BUTT_JOINT",
            mullion_v=1,
            mullion_h=1,
            pivot="BOTTOM_CENTER",
        )
        surfs = r_win["face_surfaces"]
        cws = r_win["face_cross_widths_m"]
        self.assertEqual(len(surfs), 42)
        self.assertEqual(surfs.count("FRONT_BACK"), 14)
        self.assertEqual(surfs.count("DEPTH_SIDE"), 14)
        self.assertEqual(surfs.count("END_CAP"), 14)
        for s, cw in zip(surfs, cws):
            if s == "DEPTH_SIDE":
                self.assertAlmostEqual(cw, 0.125, places=5)
            else:
                self.assertAlmostEqual(cw, 0.25, places=5)

        # MITER_45 4-sided window with mullions
        r_miter = modeling_math_mod.build_trim_frame_recipe(
            width_m=1.6,
            height_m=1.8,
            depth_m=0.125,
            bar_width_m=0.25,
            frame_type="WINDOW_4",
            corner_style="MITER_45",
            mullion_v=1,
            mullion_h=1,
        )
        self.assertEqual(r_miter["face_surfaces"].count("DEPTH_SIDE"), 14)
        self.assertEqual(r_miter["face_surfaces"].count("FRONT_BACK"), 14)
        self.assertEqual(r_miter["face_surfaces"].count("END_CAP"), 6)  # 3 mullion boxes * 2 end caps each

    def test_inset_turn_measures_from_outer_corner(self):
        solve = modeling_math_mod.compute_strip_turn_geometry
        for width in (.125, .25, .6):
            p, q = (4, 0, 0), (4, width, 0)
            for direction in ("RIGHT", "LEFT"):
                for a, b in ((p, q), (q, p)):
                    plan = solve(a, b, (1, 0, 0), (0, 0, 1), 4, direction)
                    self.assertAlmostEqual(plan["straight_m"], 4 - width)
                    expected_y = width - 4 if direction == "RIGHT" else 4
                    for point in plan["new_verts"]:
                        self.assertAlmostEqual(point[1], expected_y)
            with self.assertRaises(ValueError):
                solve(p, q, (1, 0, 0), (0, 0, 1), width)
            legacy = solve(p, q, (1, 0, 0), (0, 0, 1), width, include_corner=False)
            self.assertAlmostEqual(legacy["straight_m"], width)

    def test_v070_strip_turn_tube_and_boundary_loop_math(self):
        # 1) Strip turn: SQUARE_CORNER (EXTEND & INSET), MITER_45 (EXTEND & INSET), FOLD_OUT
        p0, p1 = (2.0, 0.0, 0.0), (2.0, 0.0, 0.25)
        fwd, normal = (1.0, 0.0, 0.0), (0.0, -1.0, 0.0)
        for td in ("RIGHT", "LEFT"):
            sq = modeling_math_mod.compute_strip_turn_geometry(
                p0, p1, fwd, normal, length_m=1.5, turn_direction=td, turn_style="SQUARE_CORNER", corner_placement="EXTEND"
            )
            self.assertFalse(sq["swapped"])
            self.assertAlmostEqual(sq["width_m"], 0.25, places=6)
            self.assertEqual(sq["face_kinds"], ["CORNER", "BAR"])
            verts = [p0, p1] + sq["new_verts"]
            for f_ids in sq["faces"]:
                a, b, c, _d = [verts[i] for i in f_ids]
                ab = (b[0] - a[0], b[1] - a[1], b[2] - a[2])
                ac = (c[0] - a[0], c[1] - a[1], c[2] - a[2])
                nx = ab[1] * ac[2] - ab[2] * ac[1]
                ny = ab[2] * ac[0] - ab[0] * ac[2]
                nz = ab[0] * ac[1] - ab[1] * ac[0]
                self.assertGreater(nx * normal[0] + ny * normal[1] + nz * normal[2], 1e-4, (td, f_ids))

            # Reversed input endpoint order must produce identical swapped canonical geometry
            sq_rev = modeling_math_mod.compute_strip_turn_geometry(
                p1, p0, fwd, normal, length_m=1.5, turn_direction=td, turn_style="SQUARE_CORNER", corner_placement="EXTEND"
            )
            self.assertTrue(sq_rev["swapped"])
            self.assertEqual(len(sq_rev["faces"]), 2)

            sq_def = modeling_math_mod.compute_strip_turn_geometry(
                p0, p1, fwd, normal, length_m=1.5, turn_direction=td, turn_style="SQUARE_CORNER"
            )
            self.assertEqual(sq_def["corner_placement"], "INSET")
            self.assertTrue(sq_def["requires_inset_cut"])
            self.assertEqual(sq_def["face_kinds"], ["BAR"])

            sq_in = modeling_math_mod.compute_strip_turn_geometry(
                p0, p1, fwd, normal, length_m=1.5, turn_direction=td, turn_style="SQUARE_CORNER", corner_placement="INSET"
            )
            self.assertTrue(sq_in["requires_inset_cut"])
            self.assertEqual(sq_in["face_kinds"], ["BAR"])

            mt = modeling_math_mod.compute_strip_turn_geometry(
                p0, p1, fwd, normal, length_m=1.5, turn_direction=td, turn_style="MITER_45", corner_placement="EXTEND"
            )
            self.assertEqual(len(mt["move_verts"]), 1)
            self.assertEqual(mt["face_kinds"], ["BAR"])

            fl = modeling_math_mod.compute_strip_turn_geometry(
                p0, p1, fwd, normal, length_m=1.0, turn_direction=td, turn_style="FOLD_OUT", fold_angle_deg=90.0
            )
            self.assertEqual(len(fl["faces"]), 1)
            self.assertAlmostEqual(abs(fl["bar_axis_long"][1]), 1.0, places=5)

        # 2) Exact polygon-chord tube wrap across low-poly & smooth segment counts
        for segs in (6, 8, 12, 24, 32):
            for rep in (1.0, 2.0):
                tube = modeling_math_mod.compute_strip_to_tube_geometry(
                    origin=(0.0, 0.0, 0.0),
                    axis_len=(1.0, 0.0, 0.0),
                    axis_wrap=(0.0, 0.0, 1.0),
                    axial_positions=(-1.0, 1.0),
                    wrap_width_m=0.25,
                    segments=segs,
                    circumference_repeats=rep,
                    invert_normals=False,
                    cap_ends=True,
                )
                self.assertEqual(len(tube["barrel_faces"]), segs)
                self.assertEqual(len(tube["cap_faces"]), 2)
                self.assertEqual(len(tube["seam_edge_vert_pairs"]), 1)
                # Sum of all N actual 3D facet chord widths must equal exact wrap_width_m * rep
                total_circ = 0.0
                for f_ids in tube["barrel_faces"]:
                    va, vb, vc, vd = [tube["verts"][i] for i in f_ids]
                    chord = math.dist(va, vb)
                    total_circ += chord
                    self.assertAlmostEqual(chord, 0.25 * rep / segs, places=7)
                    # Outward radial normal check (dot with radial midpoint > 0)
                    mid = (0.25 * (va[0] + vb[0] + vc[0] + vd[0]), 0.25 * (va[1] + vb[1] + vc[1] + vd[1]), 0.25 * (va[2] + vb[2] + vc[2] + vd[2]))
                    e1 = (vb[0] - va[0], vb[1] - va[1], vb[2] - va[2])
                    e2 = (vd[0] - va[0], vd[1] - va[1], vd[2] - va[2])
                    n = (e1[1] * e2[2] - e1[2] * e2[1], e1[2] * e2[0] - e1[0] * e2[2], e1[0] * e2[1] - e1[1] * e2[0])
                    self.assertGreater(n[1] * mid[1] + n[2] * mid[2], 0.0)
                self.assertAlmostEqual(total_circ, 0.25 * rep, places=7)

        # 3) 2D boundary loop outer vs inner hole classification
        outer_sq = [(0, 0), (2, 0), (2, 2), (0, 2)]
        inner_h1 = [(0.25, 0.25), (0.75, 0.25), (0.75, 1.75), (0.25, 1.75)]
        inner_h2 = [(1.25, 0.25), (1.75, 0.25), (1.75, 1.75), (1.25, 1.75)]
        res_cls = modeling_math_mod.classify_boundary_loops_2d([inner_h1, outer_sq, inner_h2])
        self.assertEqual([r["role"] for r in res_cls], ["INNER", "OUTER", "INNER"])
        self.assertAlmostEqual(res_cls[1]["area"], 4.0, places=6)
        self.assertEqual(modeling_math_mod.classify_boundary_loops_2d([outer_sq])[0]["role"], "OUTER")

    def test_v079_path_strip_geometry_solver(self):
        # 1) Planar XZ semicircle arch (open path) -> constant width, pure quads, outward +Y/-Y consistent normals
        arch_pts = [(math.cos(math.pi * i / 8.0), 0.0, math.sin(math.pi * i / 8.0)) for i in range(9)]
        rec = modeling_math_mod.compute_path_strip_geometry(arch_pts, 0.25, closed=False, align="CENTER")
        self.assertTrue(rec["is_planar"])
        self.assertFalse(rec["is_closed"])
        self.assertEqual(len(rec["faces"]), 8)
        self.assertEqual(len(rec["verts"]), 18)
        for i in range(9):
            vr = rec["verts"][2 * i]
            vl = rec["verts"][2 * i + 1]
            # Endpoints have exact width 0.25; interior miter vertices stay close to 0.25 for gentle 22.5 deg bend
            d = math.dist(vr, vl)
            self.assertGreaterEqual(d, 0.249)
            self.assertLessEqual(d, 0.27)

        # 2) Closed rectangular loop -> exact 4 quads, exact sqrt(2)*W diagonals at 90-deg miters
        rect_pts = [(0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (2.0, 1.0, 0.0), (0.0, 1.0, 0.0)]
        crec = modeling_math_mod.compute_path_strip_geometry(rect_pts, 0.2, closed=True, align="LEFT")
        self.assertTrue(crec["is_closed"])
        self.assertEqual(len(crec["faces"]), 4)
        self.assertEqual(len(crec["verts"]), 8)
        for i in range(4):
            self.assertAlmostEqual(math.dist(crec["verts"][2 * i], crec["verts"][2 * i + 1]), 0.2 * math.sqrt(2.0), places=5)

        # 3) 3D S-curve (non-planar) -> RMF frames keep consecutive face normals smooth without flip
        s_pts = [(i * 0.5, math.sin(i * 0.6), 0.2 * math.cos(i * 0.4)) for i in range(10)]
        srec = modeling_math_mod.compute_path_strip_geometry(s_pts, 0.2, closed=False, align="RIGHT")
        self.assertFalse(srec["is_planar"])
        self.assertEqual(len(srec["faces"]), 9)
        prev_n = None
        for f in srec["faces"]:
            a, b, _c, d = (srec["verts"][idx] for idx in f)
            e1 = (b[0] - a[0], b[1] - a[1], b[2] - a[2])
            e2 = (d[0] - a[0], d[1] - a[1], d[2] - a[2])
            n = (e1[1] * e2[2] - e1[2] * e2[1], e1[2] * e2[0] - e1[0] * e2[2], e1[0] * e2[1] - e1[1] * e2[0])
            ln = math.sqrt(n[0] * n[0] + n[1] * n[1] + n[2] * n[2])
            self.assertGreater(ln, 1e-5)
            nu = (n[0] / ln, n[1] / ln, n[2] / ln)
            if prev_n is not None:
                self.assertGreater(nu[0] * prev_n[0] + nu[1] * prev_n[1] + nu[2] * prev_n[2], 0.5)
            prev_n = nu

        # 4) Invalid input guards
        with self.assertRaises(ValueError):
            modeling_math_mod.compute_path_strip_geometry([(0, 0, 0)], 0.25)
        with self.assertRaises(ValueError):
            modeling_math_mod.compute_path_strip_geometry([(0, 0, 0), (1, 0, 0)], 0.0)

    def test_calibration_paint_region_clamped(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest("numpy not installed in host python")
        cal_mod = _load_module_direct("trim_sheet_studio.core.calibration", PKG_ROOT / "core" / "calibration.py")
        for role, fixed in (("TILE_U", True), ("TILE_UV", False), ("FIT_LOCKED", False)):
            buf = np.zeros((128, 256, 4), dtype=np.float32)
            reg = {"color": [1.0, 1.0, 1.0, 1.0], "rules": {"role": role, "fixed_height": fixed}}
            cal_mod.paint_region(buf, reg, 256.0)
            self.assertGreaterEqual(float(buf.min()), 0.0)
            self.assertLessEqual(float(buf.max()), 1.0)
            self.assertTrue(bool(np.all(buf[:, :, 3] == 1.0)))


class TestContractsAndArchitecture(unittest.TestCase):
    def test_mcp_tools_json_bidirectional_contract_with_api_py(self):
        api_path = PKG_ROOT / "ai_bridge" / "api.py"
        mcp_path = PKG_ROOT / "ai_bridge" / "mcp_tools.json"

        tree = ast.parse(api_path.read_text(encoding="utf-8"), filename=str(api_path))
        api_funcs = {}
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and not node.name.startswith("_"):
                args = node.args
                all_args = [a.arg for a in args.args]
                n_defaults = len(args.defaults)
                n_required = len(all_args) - n_defaults
                required = set(all_args[:n_required])
                defaults = {}
                for arg_name, def_node in zip(all_args[n_required:], args.defaults):
                    defaults[arg_name] = ast.literal_eval(def_node)
                api_funcs[node.name] = (set(all_args), required, defaults)

        mcp = json.loads(mcp_path.read_text(encoding="utf-8"))
        self.assertEqual(mcp["schema_version"], schema_mod.SCHEMA_VERSION)
        schema_tools = {t["name"]: t for t in mcp["tools"]}

        # 1. Exact bidirectional tool set match
        self.assertEqual(set(schema_tools.keys()), set(api_funcs.keys()))

        # 2. Exact parameter, required, additionalProperties, and default match for every tool
        for name, tool in schema_tools.items():
            inp = tool["input_schema"]
            self.assertIs(inp.get("additionalProperties"), False, f"{name} missing additionalProperties: false")
            schema_props = inp.get("properties", {})
            schema_req = set(inp.get("required", []))
            py_params, py_req, py_defaults = api_funcs[name]

            self.assertEqual(set(schema_props.keys()), py_params, f"{name} parameter mismatch")
            self.assertEqual(schema_req, py_req, f"{name} required parameter mismatch")
            for pname, pspec in schema_props.items():
                if "default" in pspec:
                    self.assertIn(pname, py_defaults, f"{name}.{pname} has JSON default but no Python default")
                    self.assertEqual(pspec["default"], py_defaults[pname], f"{name}.{pname} default mismatch")

    def test_pure_modules_have_zero_blender_imports(self):
        pure_files = [
            PKG_ROOT / "schema" / "rules.py",
            PKG_ROOT / "schema" / "layout_schema.py",
            PKG_ROOT / "schema" / "mesh_attrs.py",
            PKG_ROOT / "schema" / "presets.py",
            PKG_ROOT / "core" / "gap_solver.py",
            PKG_ROOT / "core" / "period_math.py",
            PKG_ROOT / "core" / "calibration.py",
            PKG_ROOT / "core" / "trim_modeling_math.py",
            PKG_ROOT / "core" / "circle_math.py",
        ]
        forbidden = {"bpy", "bmesh", "gpu", "blf", "mathutils"}
        for path in pure_files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotIn(alias.name.split(".")[0], forbidden, f"{path.name} imports {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertNotIn(node.module.split(".")[0], forbidden, f"{path.name} imports {node.module}")

    def test_core_policy_is_headless_no_ui_viewport_imports(self):
        policy_path = PKG_ROOT / "core" / "policy.py"
        tree = ast.parse(policy_path.read_text(encoding="utf-8"), filename=str(policy_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                self.assertNotIn("properties", node.module)
                self.assertNotIn("viewport", node.module)
                self.assertNotIn("ui", node.module)

    def test_build_script_import_has_no_side_effects(self):
        build_mod = _load_module_direct("build_trim_zip_test_import", ROOT / "build_trim_zip.py")
        self.assertTrue(callable(build_mod.build_zip))
        self.assertTrue(callable(build_mod.main))

    def test_changelog_structure_and_build_verification(self):
        build_mod = _load_module_direct("build_trim_zip_test_changelog", ROOT / "build_trim_zip.py")
        ver = build_mod._read_manifest_version(str(PKG_ROOT))
        self.assertEqual(ver, build_mod._read_init_version(str(PKG_ROOT)))
        build_mod._verify_changelog(str(ROOT), ver)
        with self.assertRaises(ValueError):
            build_mod._verify_changelog(str(ROOT), "9.9.9")

        index_text = (ROOT / "开发日志" / "更新日志.md").read_text(encoding="utf-8")
        archive_dir = ROOT / "开发日志" / "archive"
        archived = sorted(p.name for p in archive_dir.glob("*.md"))
        self.assertGreaterEqual(len(archived), 4)
        for fname in archived:
            self.assertIn(f"archive/{fname}", index_text, f"{fname} missing from 更新日志.md index")

    def test_v0710_spatial_phase_math(self):
        pm = _load_module_direct("period_math_v0710", PKG_ROOT / "core" / "period_math.py")

        # 1. wrap_phase_cycles preserves MIRROR parity mod 2.0 and snaps eps near 0/2
        self.assertAlmostEqual(pm.wrap_phase_cycles(3.4, 2.0), 1.4, places=6)
        self.assertAlmostEqual(pm.wrap_phase_cycles(-0.25, 2.0), 1.75, places=6)
        self.assertEqual(pm.wrap_phase_cycles(1.9999999, 2.0), 0.0)

        # 2. cycle() supports manual phase_shift and spatial lock_phase
        st, cnt = pm.cycle(2.3, 1.0, "FIT_NEAREST", "START", phase_shift=0.25, lock_phase=False)
        self.assertAlmostEqual(st, 0.25, places=6)
        self.assertAlmostEqual(cnt, 2.0, places=6)
        st_lock, cnt_lock = pm.cycle(2.3, 1.0, "FIT_NEAREST", "END", phase_shift=0.6, lock_phase=True)
        self.assertAlmostEqual(st_lock, 0.6, places=6)
        self.assertAlmostEqual(cnt_lock, 2.3, places=6)

        # 3. solve_linear_phase_from_samples recovers affine UV field exactly
        pts = [(0.0, 0.0), (1.2, 0.0), (1.0, 0.5), (0.3, 0.5), (0.0, 0.25)]
        vals = [0.2 + 0.5 * x for x, _y in pts]
        fit = pm.solve_linear_phase_from_samples(pts, vals)
        self.assertIsNotNone(fit)
        c0, gx, gy, err = fit
        self.assertAlmostEqual(c0, 0.2, places=6)
        self.assertAlmostEqual(gx, 0.5, places=6)
        self.assertAlmostEqual(gy, 0.0, places=6)
        self.assertLess(err, 1e-10)

        # 4. compute_spatial_phase_projection across a jagged gap (x=3.4..6.0, period=1.0)
        jagged_pts = [(3.4, 0.0, 0.0), (6.0, 0.0, 0.0), (6.0, 0.0, 0.5), (3.7, 0.0, 0.5), (3.55, 0.0, 0.25)]
        proj = pm.compute_spatial_phase_projection(
            (0.0, 0.0, 0.0),
            (1.0, 0.0, 0.0),
            (0.0, 0.0, 1.0),
            0.0,
            0.0,
            1.0,
            0.5,
            jagged_pts,
            tile_mode="TILE_U",
            ref_v_bounds=(0.0, 0.5),
        )
        self.assertAlmostEqual(proj["phase_u"], 1.4, places=6)
        self.assertAlmostEqual(proj["phase_v"], 0.0, places=6)
        self.assertEqual([round(x, 4) for x in proj["u_cut_planes_m"]], [4.0, 5.0])

        # 5. Chipped bottom-edge strip keeps exact V crop offset
        chipped_pts = [(3.4, 0.0, 0.2), (4.4, 0.0, 0.2), (4.4, 0.0, 0.5), (3.4, 0.0, 0.5)]
        proj_chip = pm.compute_spatial_phase_projection(
            (0.0, 0.0, 0.0),
            (1.0, 0.0, 0.0),
            (0.0, 0.0, 1.0),
            0.0,
            0.0,
            1.0,
            0.5,
            chipped_pts,
            tile_mode="TILE_U",
            ref_v_bounds=(0.0, 0.5),
        )
        self.assertAlmostEqual(proj_chip["phase_v"], 0.4, places=6)
        self.assertAlmostEqual(proj_chip["v_cycles"][0], 0.4, places=6)
        self.assertAlmostEqual(proj_chip["v_cycles"][2], 1.0, places=6)

    def test_v0712_concentric_arc_bevel_math(self):
        tmm = _load_module_direct("trim_modeling_math_v0712", PKG_ROOT / "core" / "trim_modeling_math.py")

        # 1. Exact 90-degree concentric circle (profile=0.5): constant width W, 90-deg bar tangents, exact radii
        arc90 = tmm.compute_concentric_arc_stations(
            (1.75, 0.0, 0.0), (-1.0, 0.0, 0.0), (0.0, -1.0, 0.0), 0.25, 0.20, segments=6, profile=0.5
        )
        cx, cy, cz = arc90["center"]
        self.assertAlmostEqual(cx, 1.55, places=6)
        self.assertAlmostEqual(cy, -0.20, places=6)
        self.assertAlmostEqual(arc90["r_in"], 0.20, places=6)
        self.assertAlmostEqual(arc90["r_out"], 0.45, places=6)
        for pi, po in zip(arc90["inner_pts"], arc90["outer_pts"]):
            w_cur = math.hypot(po[0] - pi[0], po[1] - pi[1])
            self.assertAlmostEqual(w_cur, 0.25, places=6)
            self.assertAlmostEqual(math.hypot(pi[0] - cx, pi[1] - cy), 0.20, places=6)
            self.assertAlmostEqual(math.hypot(po[0] - cx, po[1] - cy), 0.45, places=6)
        # Start & end cross-sections strictly perpendicular to bar A (-1,0,0) and bar B (0,-1,0)
        self.assertAlmostEqual(arc90["outer_pts"][0][0] - arc90["inner_pts"][0][0], 0.0, places=6)
        self.assertAlmostEqual(arc90["outer_pts"][-1][1] - arc90["inner_pts"][-1][1], 0.0, places=6)

        # 2. Arbitrary turn angles (60 deg & 120 deg) and superellipse profiles (0.25 flat, 0.75 squircle)
        for deg in (60.0, 120.0):
            rad = math.radians(deg)
            ua = (-1.0, 0.0, 0.0)
            ub = (-math.cos(rad), -math.sin(rad), 0.0)
            for prof in (0.25, 0.5, 0.75):
                res = tmm.compute_concentric_arc_stations((0.0, 0.0, 0.0), ua, ub, 0.30, 0.15, segments=4, profile=prof)
                for pi, po in zip(res["inner_pts"], res["outer_pts"]):
                    d = math.sqrt(sum((po[i] - pi[i]) ** 2 for i in range(3)))
                    self.assertAlmostEqual(d, 0.30, places=6)
                # End tangents stay 90 deg perpendicular for every profile
                d0 = tuple(res["outer_pts"][0][i] - res["inner_pts"][0][i] for i in range(3))
                dn = tuple(res["outer_pts"][-1][i] - res["inner_pts"][-1][i] for i in range(3))
                self.assertAlmostEqual(sum(d0[i] * ua[i] for i in range(3)), 0.0, places=6)
                self.assertAlmostEqual(sum(dn[i] * ub[i] for i in range(3)), 0.0, places=6)

        # 3. All 4 offset types & clamp_overlap
        r_off, cl_off = tmm.resolve_concentric_inner_radius(0.10, "OFFSET", math.pi * 0.5, 0.50, True)
        self.assertAlmostEqual(r_off, 0.10, places=6)
        self.assertFalse(cl_off)
        r_wid, _ = tmm.resolve_concentric_inner_radius(0.10 * math.sqrt(2.0), "WIDTH", math.pi * 0.5, 0.50, True)
        self.assertAlmostEqual(r_wid, 0.10, places=6)
        r_dep, _ = tmm.resolve_concentric_inner_radius(0.10 * (math.sqrt(2.0) - 1.0), "DEPTH", math.pi * 0.5, 0.50, True)
        self.assertAlmostEqual(r_dep, 0.10, places=6)
        r_pct, _ = tmm.resolve_concentric_inner_radius(50.0, "PERCENT", math.pi * 0.5, 0.40, True)
        self.assertAlmostEqual(r_pct, 0.20, places=6)
        r_clamped, was_clamped = tmm.resolve_concentric_inner_radius(0.90, "OFFSET", math.pi * 0.5, 0.35, True)
        self.assertAlmostEqual(r_clamped, 0.35, places=6)
        self.assertTrue(was_clamped)

    def test_v084_circular_ring_and_disc_math(self):
        cm = _load_module_direct("circle_math_v084", PKG_ROOT / "core" / "circle_math.py")

        # 1. Strip-to-ring 360 deg with integer period snap and inner-radius self-intersection guard
        ring = cm.compute_ring_from_strip_params(3.9, 0.5, segments=32, angle_deg=360.0, snap_to_period=True, period_m=4.0)
        self.assertTrue(ring["closed"])
        self.assertEqual(len(ring["faces"]), 32)
        self.assertEqual(ring["repeats"], 1)
        self.assertAlmostEqual(ring["outer_radius_m"] - ring["inner_radius_m"], 0.5, places=6)
        self.assertAlmostEqual(2.0 * math.pi * ring["mid_radius_m"], 4.0, places=6)

        # Tiny strip must still clamp inner radius safely above zero
        tiny = cm.compute_ring_from_strip_params(0.1, 0.5, segments=16, angle_deg=360.0, snap_to_period=False)
        self.assertGreater(tiny["inner_radius_m"], 0.004)
        self.assertAlmostEqual(tiny["outer_radius_m"] - tiny["inner_radius_m"], 0.5, places=6)

        # Open 180-deg arc
        arc = cm.compute_circular_ring_recipe(1.0, 0.25, segments=16, angle_deg=180.0, radius_mode="INNER")
        self.assertFalse(arc["closed"])
        self.assertAlmostEqual(arc["inner_radius_m"], 1.0, places=6)
        self.assertAlmostEqual(arc["outer_radius_m"], 1.25, places=6)
        self.assertEqual(len(arc["faces"]), 16)

        # 2. Pure-quad Coons disc across multiple even segment counts (0 triangles, 0 N-gons, positive quad areas)
        for segs in (8, 18, 24, 32, 48):
            disc = cm.compute_quad_disc_recipe(0.6, segments=segs)
            self.assertEqual(disc["segments"], segs)
            self.assertEqual(len(disc["boundary_indices"]), segs)
            pts = disc["verts_2d"]
            for bi in disc["boundary_indices"]:
                self.assertAlmostEqual(math.hypot(pts[bi][0], pts[bi][1]), 0.6, places=6)
            for f in disc["faces"]:
                self.assertEqual(len(f), 4)
                area2 = sum(
                    pts[f[i]][0] * pts[f[(i + 1) % 4]][1] - pts[f[(i + 1) % 4]][0] * pts[f[i]][1]
                    for i in range(4)
                )
                self.assertGreater(area2, 1e-6)

        # 3. 3D tilted circle fitting
        tilted = []
        n_pts = 24
        for i in range(n_pts):
            th = 2.0 * math.pi * i / n_pts
            x = 0.75 * math.cos(th)
            y = 0.75 * math.sin(th)
            # Tilt 45 deg around X and shift to (1, 2, 3)
            tilted.append((1.0 + x, 2.0 + y * math.sqrt(0.5), 3.0 + y * math.sqrt(0.5)))
        fit = cm.fit_circle_from_loop_points(tilted)
        self.assertAlmostEqual(fit["radius_m"], 0.75, places=6)
        self.assertLess(fit["max_rel_dev"], 1e-6)
        self.assertAlmostEqual(fit["center"][0], 1.0, places=6)
        self.assertAlmostEqual(fit["center"][1], 2.0, places=6)
        self.assertAlmostEqual(fit["center"][2], 3.0, places=6)

        # 4. Exact pixel-density planar disc UV & isotropic non-wrapping clamp
        sample_pts = [(0.4, 0.0), (-0.4, 0.0), (0.0, 0.4), (0.0, -0.4)]
        res_fit = cm.compute_planar_disc_uvs(sample_pts, 0.4, (0.5, 0.75, 0.75, 1.0), (1.0, 1.0))
        self.assertFalse(res_fit["clamped"])
        us = [p[0] for p in res_fit["uvs"]]
        vs = [p[1] for p in res_fit["uvs"]]
        self.assertAlmostEqual(max(us) - min(us), 0.20, places=6)
        self.assertAlmostEqual(max(vs) - min(vs), 0.20, places=6)

        big_pts = [(0.8, 0.0), (-0.8, 0.0), (0.0, 0.8), (0.0, -0.8)]
        res_clamp = cm.compute_planar_disc_uvs(big_pts, 0.8, (0.5, 0.75, 0.75, 1.0), (1.0, 1.0))
        self.assertTrue(res_clamp["clamped"])
        us_c = [p[0] for p in res_clamp["uvs"]]
        vs_c = [p[1] for p in res_clamp["uvs"]]
        self.assertAlmostEqual(max(us_c) - min(us_c), 0.25, places=6)
        self.assertAlmostEqual(max(vs_c) - min(vs_c), 0.25, places=6)

        res_wrap = cm.compute_planar_disc_uvs(
            big_pts, 0.8, (0.5, 0.75, 0.75, 1.0), (1.0, 1.0), allow_u_wrap=True, allow_v_wrap=True
        )
        self.assertFalse(res_wrap["clamped"])
        us_w = [p[0] for p in res_wrap["uvs"]]
        self.assertAlmostEqual(max(us_w) - min(us_w), 0.40, places=6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
