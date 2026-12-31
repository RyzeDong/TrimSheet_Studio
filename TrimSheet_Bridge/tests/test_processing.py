"""Contract 2.0: hand-computed probes independent of the distance implementation."""

from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from trimsheet_bridge import marks
from trimsheet_bridge.core import check, decode, encode, process, sha

SHEET = "09b53978-613c-4153-8b83-b85cd0ae210a"
LINE = {
    "id": "slot",
    "region": "plate",
    "shape": "H_LINE",
    "start": [0.25, 0.5],
    "end": [0.75, 0.5],
}
CIRCLE = {
    "id": "lid",
    "region": "plate",
    "shape": "CIRCLE",
    "center": [0.5, 0.5],
    "radius_mm": 20,
}
ARC = dict(CIRCLE, shape="ARC", start_deg=350, sweep_deg=20)
RECT = {
    "id": "vent",
    "region": "plate",
    "shape": "RECT",
    "center": [0.5, 0.5],
    "width_mm": 64,
    "height_mm": 40,
}
ROUNDED = dict(RECT, shape="ROUND_RECT", radius_mm=10)
VERTICAL = dict(LINE, shape="V_LINE", start=[0.5, 0.25], end=[0.5, 0.75], id="cut")
SHARED = {
    "id": "seam",
    "region": "left",
    "other": "right",
    "anchor": "SHARED",
    "shape": "V_LINE",
    "side": "RIGHT",
    "t0": 0.25,
    "t1": 0.75,
}
BORDER = {
    "id": "edge",
    "region": "left",
    "anchor": "BORDER",
    "shape": "V_LINE",
    "side": "RIGHT",
    "t0": 0.25,
    "t1": 0.75,
}


def plate():
    return {
        "schema_version": "1.3",
        "resolution": [192, 96],
        "texel_density_px_per_m": 1000,
        "regions": [
            {
                "uuid": "plate",
                "rect_uv": [0, 0, 1, 1],
                "tile_mode": "FIT_LOCKED",
                "physical_size_m": [0.192, 0.096],
            }
        ],
    }


def pair():
    return decode(Path("tests/fixtures/layout.json").read_bytes())


def inputs(tmp, layout, paths, **extra):
    a, b = tmp / "layout.json", tmp / "edges.json"
    a.write_bytes(encode(layout))
    edges = {
        "contract_version": "2.0",
        "sheet_uuid": SHEET,
        "revision": 1,
        "layout_sha256": sha(a.read_bytes()),
        "height_mm": {"black": -3, "white": 0},
        "default": "NONE",
        "region_code": {r["uuid"]: i + 1 for i, r in enumerate(layout["regions"])},
        "paths": paths,
    }
    b.write_bytes(encode({**edges, **extra}))
    return a, b


def build(tmp, layout, paths, **extra):
    marks.prepare(layout, paths)  # same preview invoked in Studio
    return process(*inputs(tmp, layout, paths, **extra), tmp / "加工 资源")[0]


def read(folder, name):
    with Image.open(folder / (name + ".png")) as image:
        return np.array(image)


def snapshot(folder):
    return {p.name: p.read_bytes() for p in folder.iterdir()}


def test_v2_coupon_matches_legacy_golden(tmp_path):
    base = Path("seed/bridge")
    layout = decode((base / "layout.json").read_bytes())
    draft = decode((base / "edges.json").read_bytes())
    paths = [
        {
            "anchor": "SHARED",
            "shape": "H_LINE",
            "region": "rgn_7b512811",
            "other": "rgn_85023a99",
            "side": "BOTTOM",
            "id": s["id"],
            "t0": s["t0"],
            "t1": s["t1"],
            "kind": s["kind"],
        }
        for s in draft["boundary"]["segments"]
    ]
    out = build(tmp_path, layout, paths, region_code=draft["region_code"])
    for channel in ("region_id", "gap", "bevel", "height16"):
        np.testing.assert_array_equal(read(base, channel), read(out, channel))


@pytest.mark.parametrize("density", [None, 3000])
def test_fit_locked_and_roundoff(tmp_path, density):
    layout = plate()
    if density:
        layout.update(texel_density_px_per_m=density, resolution=[191, 95])
        layout["regions"][0]["physical_size_m"] = [0.0637, 0.0317]
    else:
        del layout["texel_density_px_per_m"]
    out = build(tmp_path, layout, [LINE])
    manifest = decode((out / "manifest.json").read_bytes())
    assert manifest["tile_modes"] == {"plate": "FIT_LOCKED"}
    assert manifest["scale_mm"] == pytest.approx(
        [1000 * x / (density or 1000) for x in layout["resolution"]]
    )
    assert np.count_nonzero(read(out, "gap")[:, 96]) == (12 if density else 4)
    if density:
        layout["regions"][0]["physical_size_m"][0] += 0.0001
        with pytest.raises(ValueError, match="inconsistent scale"):
            process(*inputs(tmp_path, layout, [LINE]))


def test_missing_density_still_checks_scale(tmp_path):
    layout = pair()
    del layout["texel_density_px_per_m"]
    build(tmp_path, layout, [SHARED])
    layout["regions"][1]["physical_size_m"][1] += 0.00004
    with pytest.raises(ValueError, match="inconsistent scale"):
        process(*inputs(tmp_path, layout, [SHARED]))


def test_shared_unequal_and_reverse(tmp_path):
    layout = pair()
    out = build(tmp_path, layout, [SHARED])
    other = dict(SHARED, region="right", other="left", side="LEFT", t0=0, t1=1)
    back = build(tmp_path, layout, [other])
    for name in ("gap", "bevel", "height16"):
        np.testing.assert_array_equal(read(out, name), read(back, name))
    assert np.where(read(out, "gap")[:, 319])[0].tolist() == list(range(80, 240))
    assert read(out, "height16")[120, 315:325].tolist() == [
        54612,
        32768,
        10922,
        0,
        0,
        0,
        0,
        10922,
        32768,
        54612,
    ]
    layout["regions"][0]["padding_px"] = 2
    with pytest.raises(ValueError, match="padding separates"):
        process(*inputs(tmp_path, layout, [SHARED]))


def test_border_inward_with_padding_and_geometry_bevel(tmp_path):
    layout = pair()
    left = layout["regions"][0]
    left.update(padding_px=3, ai_meta={"bevel_edges": ["TOP"]})
    out = build(tmp_path, layout, [BORDER])
    assert np.where(read(out, "gap")[120])[0].tolist() == list(range(313, 317))
    assert np.where(read(out, "bevel")[120])[0].tolist() == [310, 311, 312]
    assert np.all(read(out, "height16")[:, 317:] == 65535)
    left["ai_meta"]["bevel_edges"].append("RIGHT")
    with pytest.raises(ValueError, match="geometry bevel conflict"):
        process(*inputs(tmp_path, layout, [BORDER]))
    dust = build(tmp_path, layout, [dict(BORDER, dust="ONLY")])
    assert read(dust, "dust_add")[120, 316] > 0
    assert np.all(read(dust, "height16") == 65535)


def test_border_split_preserves_height_and_half_open_ends(tmp_path):
    layout = plate()
    edge = {
        "id": "edge",
        "region": "plate",
        "anchor": "BORDER",
        "shape": "H_LINE",
        "side": "TOP",
        "t0": 0.25,
        "t1": 0.75,
    }
    original = build(tmp_path, layout, [edge])
    second = dict(
        layout["regions"][0],
        uuid="right",
        rect_uv=[0.5, 0, 1, 1],
        physical_size_m=[0.096, 0.096],
    )
    layout["regions"][0].update(rect_uv=[0, 0, 0.5, 1], physical_size_m=[0.096, 0.096])
    layout["regions"].append(second)
    split = build(
        tmp_path,
        layout,
        [
            dict(edge, id="a", source_id="edge", t0=0.5, t1=1),
            dict(edge, id="b", source_id="edge", region="right", t0=0, t1=0.5),
        ],
    )
    for name in ("gap", "bevel", "height16"):
        np.testing.assert_array_equal(read(original, name), read(split, name))


@pytest.mark.parametrize("sign", [-1, 1])
def test_diagonal_butt_caps(tmp_path, sign):
    start = [0.375, 0.5 - sign * 0.25]
    end = [0.625, 0.5 + sign * 0.25]
    line = dict(LINE, shape="LINE", start=start, end=end, kind="GAP")
    out = build(tmp_path, plate(), [line])
    y, x = np.mgrid[0:96, 0:192]
    dx = x + 0.5 - 72
    dy = (95.5 - y - 48) * sign + 24
    expected = (dx + dy >= 0) & (dx + dy < 96) & (abs(dx - dy) < 2 * np.sqrt(2))
    np.testing.assert_array_equal(read(out, "gap") > 0, expected)
    assert not read(out, "bevel").any()


def test_circle_and_cross_zero_arc(tmp_path):
    y, x = np.mgrid[0:96, 0:192]
    x = x + 0.5 - 96
    y = 47.5 - y
    dist2 = x * x + y * y
    gap = (dist2 > 18**2) & (dist2 < 22**2)
    arc = (x > 0) & (np.abs(y) < x * np.tan(np.deg2rad(10)))
    for path, expected in [
        (CIRCLE, gap),
        (ARC, gap & arc),
        (dict(ARC, start_deg=-10), gap & arc),
    ]:
        out = build(tmp_path, plate(), [path])
        np.testing.assert_array_equal(read(out, "gap") > 0, expected)
        assert not np.any(read(out, "gap") & read(out, "bevel"))
        assert read(out, "height16").dtype == np.uint16


@pytest.mark.parametrize("path", [RECT, ROUNDED, dict(ROUNDED, radius_mm=20)])
def test_rectangle_corners_and_straights(tmp_path, path):
    out = build(tmp_path, plate(), [path])
    gap = read(out, "gap") > 0
    assert np.where(gap[:, 96])[0].tolist() == [26, 27, 28, 29, 66, 67, 68, 69]
    assert np.where(gap[48])[0].tolist() == [62, 63, 64, 65, 126, 127, 128, 129]
    assert gap[28, 127] == (path == RECT)
    np.testing.assert_array_equal(gap, gap[::-1, ::-1])
    assert not np.any(gap & (read(out, "bevel") > 0))


@pytest.mark.parametrize("path", [LINE, VERTICAL, CIRCLE, ARC, RECT, ROUNDED])
def test_half_open_segments_recompose(tmp_path, path):
    out = build(tmp_path, plate(), [path])
    chunks = [dict(path, id=str(i), t0=i / 2, t1=(i + 1) / 2) for i in range(2)]
    cut = build(tmp_path, plate(), chunks)
    for name in ("gap", "bevel", "height16"):
        np.testing.assert_array_equal(read(out, name), read(cut, name))


def test_dust_strength_sides_max_and_removal(tmp_path):
    layout = plate()
    paths = [
        LINE,
        dict(LINE, id="light", dust="ONLY", strength=0.25, dust_side="LEFT"),
        dict(LINE, id="heavy", dust="ONLY", strength=0.8, dust_side="LEFT"),
        dict(LINE, id="block", kind="NONE", dust="EXCLUDE", dust_side="RIGHT"),
    ]
    original = build(tmp_path, layout, paths)
    reversed_order = build(tmp_path, layout, paths[::-1])
    base = build(tmp_path, layout, [LINE], revision=2)
    for name in ("height16", "bevel", "gap", "region_id"):
        np.testing.assert_array_equal(read(original, name), read(base, name))
    for name in ("dust_add", "dust_exclude"):
        np.testing.assert_array_equal(read(original, name), read(reversed_order, name))
        assert not (base / (name + ".png")).exists()
    assert not read(original, "dust_add")[48:].any()
    assert not read(original, "dust_exclude")[:48].any()
    assert read(original, "dust_add")[47, 96] == round(255 * 0.8 * 0.9)
    assert read(original, "dust_exclude")[48, 96] == round(255 * 0.9)
    assert not any(
        "dust" in key
        for key in decode((base / "manifest.json").read_bytes())["channels"]
    )


@pytest.mark.parametrize("side", ["LEFT", "RIGHT"])
def test_closed_path_dust_inner_outer(tmp_path, side):
    out = build(tmp_path, plate(), [dict(CIRCLE, dust="ONLY", dust_side=side)])
    mask = read(out, "dust_add")
    assert (mask[47, 115] > 0) == (side == "LEFT")
    assert (mask[47, 116] > 0) == (side == "RIGHT")
    assert not read(out, "gap").any()
    assert np.all(read(out, "height16") == 65535)


def test_subpixel_and_validate_only(tmp_path):
    path = dict(
        LINE,
        start=[96.1 / 192, 48.5 / 96],
        end=[96.9 / 192, 48.5 / 96],
        kind="GAP",
        gap_mm=0.25,
    )
    layout = plate()
    args = inputs(tmp_path, layout, [path])
    assert process(*args) == (None, ["slot: length < 1 px", "slot: gap_mm < 1 px"])
    out = build(tmp_path, layout, [path])
    assert np.count_nonzero(read(out, "gap")) == 1
    assert read(out, "gap")[47, 96] == 255


@pytest.mark.parametrize(
    ("paths", "message"),
    [
        ([LINE, VERTICAL], "cut: crossing or overlap with slot at PNG"),
        ([LINE, LINE], "duplicate ID"),
        ([dict(LINE, id=" ")], "id"),
        ([dict(LINE, region="deleted")], "missing region"),
        ([dict(LINE, unknown=True)], "unknown path fields|Additional properties"),
        ([dict(LINE, origin="BOT")], "origin"),
        ([dict(LINE, locked=1)], "locked"),
        ([dict(LINE, radius_mm=12)], "unexpected geometry fields"),
        ([dict(LINE, kind="NONE")], "no effect"),
        ([dict(LINE, gap_mm=0)], "width/depth"),
        ([dict(LINE, kind="GAP", gap_mm=0.25)], "no sampled pixels"),
        ([dict(LINE, dust="ADD", dust_mm=0.1)], "dust: no sampled pixels"),
        ([dict(LINE, start=[0.25, 0.51])], "axis mismatch"),
        ([dict(LINE, end=LINE["start"])], "empty line"),
        ([dict(LINE, t0=0.7, t1=0.6)], "interval"),
        ([dict(CIRCLE, center=[0.05, 0.5])], "outside effective region"),
        ([dict(CIRCLE, radius_mm=-1)], "radius_mm"),
        ([dict(ARC, sweep_deg=0)], "arc/radius|sweep_deg"),
        ([dict(ARC, sweep_deg=361)], "arc/radius|sweep_deg"),
        ([dict(ROUNDED, radius_mm=20.01)], "rectangle radius"),
        ([dict(RECT, width_mm=9)], "rectangle radius"),
    ],
)
def test_preflight_agrees_with_bridge(tmp_path, paths, message):
    layout = plate()
    with pytest.raises(ValueError, match=message):
        marks.prepare(layout, paths)
    with pytest.raises(ValueError, match=message):
        process(*inputs(tmp_path, layout, paths))


@pytest.mark.parametrize(
    "paths",
    [
        [dict(SHARED, t0=0.1)],
        [dict(SHARED, side="LEFT")],
        [dict(SHARED, shape="H_LINE")],
        [dict(SHARED, other="missing")],
        [dict(BORDER, dust="ONLY", dust_side="RIGHT")],
    ],
)
def test_bad_edge_references_and_outward_dust(tmp_path, paths):
    with pytest.raises(ValueError):
        marks.prepare(pair(), paths)
    with pytest.raises(ValueError):
        process(*inputs(tmp_path, pair(), paths))


def test_padding_and_bevel_effective_regions(tmp_path):
    layout = plate()
    p = layout["regions"][0]
    p.update(tile_mode="TILE_U", padding_px=4, full_span_u=True, full_span_v=True)
    assert marks.effective(p, layout["resolution"]) == pytest.approx(
        [0, 4 / 96, 1, 92 / 96]
    )
    p["tile_mode"] = "FIT_LOCKED"
    assert marks.effective(p, layout["resolution"]) == pytest.approx(
        [4 / 192, 4 / 96, 188 / 192, 92 / 96]
    )
    with pytest.raises(ValueError, match="outside effective region"):
        process(*inputs(tmp_path, layout, [dict(LINE, start=[0, 0.5])]))
    p["ai_meta"] = {"bevel_edges": ["BOTTOM"], "bevel_width_px": 12}
    near = dict(LINE, start=[0.25, 0.125], end=[0.75, 0.125], dust="ADD")
    with pytest.raises(ValueError, match="geometry bevel conflict"):
        process(*inputs(tmp_path, layout, [near]))
    build(tmp_path, layout, [LINE, dict(near, id="pure", dust="ONLY")])
    p["ai_meta"] = {"geometry_processed": True}
    with pytest.raises(ValueError, match="geometry bevel conflict"):
        process(*inputs(tmp_path, layout, [LINE]))


@pytest.mark.parametrize(
    "raw", [b'{"paths":[],"paths":[]}', b'{"a":1e999}', b"[NaN]", b"[Infinity]"]
)
def test_reject_ambiguous_json(raw):
    with pytest.raises(ValueError):
        decode(raw)


@pytest.mark.parametrize(
    "case",
    [
        "duplicate_uuid",
        "unknown_mode",
        "unknown_contract",
        "expired",
        "wrong_sheet",
        "bad_density",
        "bad_scale",
        "bad_padding",
        "overlap",
        "capacity",
        "duplicate_code",
        "fraction_revision",
        "deep",
        "missing_code",
        "bad_origin",
        "invalid_code",
    ],
)
def test_bad_inputs_do_not_change_snapshot(tmp_path, case):
    layout = pair()
    old = build(tmp_path, layout, [SHARED])
    before = snapshot(old)
    left, right = layout["regions"]
    extra = {}
    if case == "duplicate_uuid":
        right.update(uuid="left")
    elif case == "unknown_mode":
        left.update(tile_mode="UNKNOWN")
    elif case == "unknown_contract":
        extra.update(contract_version="3.0")
    elif case == "expired":
        extra.update(layout_sha256="0" * 64)
    elif case == "wrong_sheet":
        layout.update(sheet_uuid="cb5edf53-84df-4198-af71-824af193b4bc")
    elif case == "bad_density":
        layout.update(texel_density_px_per_m=None)
    elif case == "bad_scale":
        right.update(physical_size_m=[0, 0.16])
    elif case == "bad_padding":
        left.update(padding_px=-2)
    elif case == "overlap":
        right.update(rect_uv=[0.4, 0.25, 0.9, 0.75])
    elif case == "capacity":
        layout["regions"] = [dict(left, uuid=str(i)) for i in range(256)]
    elif case == "duplicate_code":
        extra.update(region_code={"left": 1, "right": 1})
    elif case == "fraction_revision":
        extra.update(revision=1.0)
    elif case == "deep":
        extra.update(height_mm={"black": -1, "white": 0})
    elif case == "missing_code":
        extra.update(region_code={"left": 1})
    elif case == "bad_origin":
        extra.update(sheet_uuid="not-a-uuid")
    elif case == "invalid_code":
        extra.update(region_code={"left": 0, "right": 1})
    with pytest.raises(ValueError):
        process(*inputs(tmp_path, layout, [SHARED], **extra), old.parent)
    assert before == snapshot(old)
    assert list(old.parent.iterdir()) == [old]


def test_manifest_hashes_channels_and_immutable_reuse(tmp_path):
    layout = plate()
    paths = [dict(CIRCLE, dust="ADD")]
    out = build(tmp_path, layout, paths)
    initial = snapshot(out)
    manifest = decode(initial["manifest.json"])
    check("manifest", manifest)
    files = {
        key: sha(value) for key, value in initial.items() if key != "manifest.json"
    }
    assert files == manifest["files_sha256"]
    assert manifest["channels"] == {
        name: ("L16" if name == "height16.png" else "L8")
        for name in files
        if name.endswith(".png")
    }
    assert build(tmp_path, layout, paths) == out
    different = build(tmp_path, layout, [dict(CIRCLE, radius_mm=22)])
    assert different != out and snapshot(out) == initial
    assert build(tmp_path, layout, paths) == out
    missing = out / "dust_add.png"
    missing.unlink()
    with pytest.raises(ValueError, match="modified package"):
        build(tmp_path, layout, paths)
    missing.write_bytes(initial["dust_add.png"])
    (out / "height16.png").write_bytes(b"corrupted")
    with pytest.raises(ValueError, match="modified package"):
        build(tmp_path, layout, paths)
    (out / "height16.png").write_bytes(initial["height16.png"])
    (out / "dust_exclude.png").write_bytes(b"extra")
    with pytest.raises(ValueError, match="modified package"):
        build(tmp_path, layout, paths)


def test_interrupted_publication(tmp_path, monkeypatch):
    layout = plate()
    old = build(tmp_path, layout, [LINE])
    before = snapshot(old)

    def interrupt(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(Image.Image, "save", interrupt)
    with pytest.raises(OSError, match="disk full"):
        build(tmp_path, layout, [CIRCLE], revision=2)
    assert snapshot(old) == before
    assert list(old.parent.iterdir()) == [old]


def test_rounded_rectangle_partial_bottom_tracks_tangent(tmp_path):
    # Bottom tangent goes from (74,28) to (118,28). Arc length is measured
    # from this point, before the first lower-right turn.
    length = 2 * (44 + 20) + 20 * np.pi
    piece = dict(ROUNDED, t0=6 / length, t1=38 / length)
    points = marks.describe(plate(), piece)["points"]
    np.testing.assert_allclose(points, [(80, 28), (112, 28)])
    out = build(tmp_path, plate(), [piece])
    expected = np.zeros((96, 192), np.uint8)
    expected[66:70, 80:112] = 255
    np.testing.assert_array_equal(read(out, "gap"), expected)


def test_border_perpendicular_to_periodic_axis(tmp_path):
    layout = plate()
    layout["regions"][0].update(tile_mode="TILE_U", full_span_u=True)
    path = dict(BORDER, region="plate")
    with pytest.raises(ValueError, match="wrapped tile edge"):
        process(*inputs(tmp_path, layout, [path]))
    build(tmp_path, layout, [dict(path, shape="H_LINE", side="TOP")])


def test_hatch_with_dust_has_valid_samples(tmp_path):
    layout = plate()
    layout.update(resolution=[1024, 1024])
    layout["regions"][0].update(physical_size_m=[1.024, 1.024])
    path = dict(
        ROUNDED,
        id="hatch",
        width_mm=800,
        height_mm=640,
        radius_mm=60,
        dust="ADD",
        dust_mm=14,
        strength=0.45,
        bevel_mm=8,
    )
    assert marks.describe(layout, path)["box"] == pytest.approx([98, 178, 926, 846])
    out = build(tmp_path, layout, [path])
    assert np.count_nonzero(read(out, "gap")[:, 512]) == 8
    assert np.count_nonzero(read(out, "bevel")[:, 512]) == 32
    assert np.count_nonzero(read(out, "dust_add")[:, 512]) == 56
