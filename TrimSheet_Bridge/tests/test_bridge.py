import json
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from trimsheet_bridge.core import convert, encode, process, sha

seed = Path("seed/bridge")
sample = Path("tests/fixtures")


def read(folder, name):
    with Image.open(folder / (name + ".png")) as image:
        return np.array(image)


def test_coupon(tmp_path):
    layout = seed / "layout.json"
    edges = tmp_path / "edges.json"
    convert(layout, seed / "edges.json", edges)
    out, _ = process(layout, edges, tmp_path)
    for name in ("gap", "bevel", "height16", "region_id"):
        np.testing.assert_array_equal(read(out, name), read(seed, name))
    cols = [64, 127, 128, 256, 383, 384, 512, 639, 640, 768, 895, 896, 960]
    assert np.count_nonzero(read(out, "gap")[:, cols], axis=0).tolist() == [
        0,
        0,
        4,
        4,
        4,
        4,
        4,
        4,
        0,
        0,
        0,
        0,
        0,
    ]
    assert np.count_nonzero(read(out, "bevel")[:, cols], axis=0).tolist() == [
        0,
        0,
        0,
        0,
        0,
        6,
        6,
        6,
        6,
        6,
        6,
        0,
        0,
    ]
    assert process(layout, edges, tmp_path)[0] == out
    e = json.loads(edges.read_bytes())
    e["boundaries"][0]["segments"][1]["depth_mm"] = 1
    edges.write_bytes(encode(e))
    new, _ = process(layout, edges, tmp_path)
    diff = read(out, "height16") != read(new, "height16")
    assert diff.any() and not diff[:, :384].any() and not diff[:, 640:].any()


@pytest.mark.parametrize("factor", [1, 2])
def test_vertical(tmp_path, factor):
    l = json.loads((sample / "layout.json").read_bytes())
    e = json.loads((sample / "edges.json").read_bytes())
    l["resolution"] = [factor * x for x in l["resolution"]]
    l["texel_density_px_per_m"] *= factor
    layout, edges = tmp_path / "layout", tmp_path / "edges"
    layout.write_bytes(encode(l))
    e["layout_sha256"] = sha(layout.read_bytes())
    edges.write_bytes(encode(e))
    out, _ = process(layout, edges, tmp_path)
    for name, width in [("gap", 4), ("bevel", 6)]:
        rows = np.count_nonzero(read(out, name), axis=1)
        expected = np.zeros_like(rows)
        expected[120 * factor : 240 * factor] = width * factor
        np.testing.assert_array_equal(rows, expected)
    assert read(out, "region_id")[0, -1] == 0


@pytest.mark.parametrize(
    "case",
    [
        "owner",
        "overlap",
        "expired",
        "side",
        "outside",
        "version",
        "uuid",
        "scale",
        "geometry",
        "code",
    ],
)
def test_failure(tmp_path, case):
    layout = sample / "layout.json"
    out, _ = process(layout, sample / "edges.json", tmp_path)
    before = {p.name: p.read_bytes() for p in out.iterdir()}
    e = json.loads(before["edges.json"])
    l = json.loads(before["layout.json"])
    b = e["boundaries"][0]
    s = b["segments"][0]
    if case == "owner":
        b["owner"] = "missing"
    if case == "overlap":
        b["segments"].append(dict(s, id="conflict"))
    if case == "side":
        b["members"][0]["side"] = "TOP"
    if case == "outside":
        s["t0"] = 0
    if case == "version":
        e["contract_version"] = "9"
    if case == "uuid":
        l["regions"][1]["uuid"] = "left"
    if case == "scale":
        l["regions"][0]["physical_size_m"] = [0, 0]
    if case == "geometry":
        l["regions"][0]["geometry_processed"] = True
    if case == "code":
        e["region_code"]["right"] = 1
    layout, edges = tmp_path / "layout", tmp_path / "edges"
    layout.write_bytes(encode(l))
    if case != "expired":
        e["layout_sha256"] = sha(layout.read_bytes())
    edges.write_bytes(encode(e))
    with pytest.raises(ValueError):
        process(layout, edges, tmp_path)
    assert before == {p.name: p.read_bytes() for p in out.iterdir()}


def test_readback_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(np, "array_equal", lambda *args: False)
    with pytest.raises(ValueError, match="readback"):
        process(sample / "layout.json", sample / "edges.json", tmp_path)
    assert not list(tmp_path.iterdir())
