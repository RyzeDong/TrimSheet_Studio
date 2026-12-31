"""Numerical test fixture only. Generates the fixed two-strip reference files beside this script.
Requires numpy and Pillow. Do not use on production resources or arbitrary layouts.
"""

import hashlib
import json
from pathlib import Path

import numpy as np
from PIL import Image

D = Path(__file__).resolve().parent
read = lambda name: json.loads((D / name).read_text(encoding="utf-8-sig"))
spec = read("edges.json")
layout = read("layout.json")
a, b = layout["regions"]
assert a["rect_uv"] == [0, 0.5, 1, 1] and b["rect_uv"] == [0, 0, 1, 0.5]
assert all(r["padding_px"] == 0 and r["tile_mode"] == "TILE_U" for r in (a, b))
assert spec["boundary"]["members"] == [
    dict(uuid=a["uuid"], side="BOTTOM"),
    dict(uuid=b["uuid"], side="TOP"),
]
assert spec["height_mm"] == dict(black=-3, white=0)
W, H = layout["resolution"]
assert (W, H) == (1024, 1024) and layout["texel_density_px_per_m"] == 1000
mm = 1000 / layout["texel_density_px_per_m"]
t = (np.arange(W) + 0.5) / W
d = np.abs(np.arange(H) + 0.5 - H / 2) * mm
region = np.broadcast_to(
    np.where(
        np.arange(H)[:, None] < H // 2,
        spec["region_code"][a["uuid"]],
        spec["region_code"][b["uuid"]],
    ),
    (H, W),
)
gap = np.zeros((H, W), dtype=bool)
bevel = np.zeros_like(gap)
z = np.zeros((H, W), dtype=np.float64)
last = 0
for seg in spec["boundary"]["segments"]:
    lo, hi = seg["t0"], seg["t1"]
    assert last <= lo < hi <= 1
    last = hi
    cols = (lo <= t) & (t < hi)
    half = seg["gap_width_mm"] / 2
    run = seg["bevel_run_each_side_mm"]
    depth = seg["depth_mm"]
    assert half >= 0 and run >= 0 and 0 < depth <= 3 and seg["profile"] == "LINEAR"
    gap[:, cols] = (d < half)[:, None]
    bevel[:, cols] = ((d >= half) & (d < half + run))[:, None]
    if run:
        profile = np.clip((half + run - d) / run, 0, 1)
    else:
        profile = (d < half).astype(float)
    z[:, cols] = (-depth * profile)[:, None]
maps = {
    "region_id.png": region.astype("uint8"),
    "gap.png": gap.astype("uint8") * 255,
    "bevel.png": bevel.astype("uint8") * 255,
    "height16.png": np.rint((z + 3) / 3 * 65535).astype("uint16"),
}
for name, data in maps.items():
    Image.fromarray(data).save(D / name)
    with Image.open(D / name) as im:
        np.testing.assert_array_equal(np.asarray(im), data)
assert [int(np.sum(gap[:, x])) for x in (64, 256, 512, 768, 960)] == [0, 4, 4, 0, 0]
assert [int(np.sum(bevel[:, x])) for x in (64, 256, 512, 768, 960)] == [0, 0, 6, 6, 0]
assert not (gap & bevel).any()
assert int(region[0, 0]) == 64 and int(region[-1, 0]) == 192
assert abs(z[511, 768] + 2.5) < 1e-8 and abs(z[512, 512] + 3) < 1e-8
assert all(np.array_equal(m[:, 0], m[:, -1]) for m in maps.values())
checks = {
    "revision": spec["revision"],
    "sheet_uuid": spec["sheet_uuid"],
    "files_sha256": {
        n: hashlib.sha256((D / n).read_bytes()).hexdigest()
        for n in ["layout.json", "edges.json", *maps]
    },
    "gap_pixels": int(gap.sum()),
    "bevel_pixels": int(bevel.sum()),
    "overlap_pixels": int((gap & bevel).sum()),
    "origin_checked": True,
    "U_wrap_checked": True,
    "png_roundtrip_checked": True,
}
(D / "manifest.json").write_text(json.dumps(checks, indent=2), encoding="utf-8")
print(json.dumps(checks, indent=2))
