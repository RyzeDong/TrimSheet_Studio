"""Rasterise analytic profiles at texel centres, in bounded strips."""

import numpy as np

from . import marks


def distance(m, job, x, y):
    return marks.distance(
        m,
        job,
        x,
        y,
        choose=np.where,
        atan2=np.arctan2,
        hypot=np.hypot,
        minimum=np.minimum,
        maximum=np.maximum,
    )


def raster(size, e, regions, scale, jobs):
    w, h = size
    x = (np.arange(w) + 0.5) / w
    y = (np.arange(h)[::-1] + 0.5) / h
    region = np.zeros((h, w), np.uint8)
    out = {
        "region_id": region,
        "gap": np.zeros_like(region),
        "bevel": np.zeros_like(region),
        "height16": np.full((h, w), 65535, np.uint16),
    }
    for uid, (a, b, u, v) in regions.items():
        region[np.ix_((y >= b) & (y < v), (x >= a) & (x < u))] = e["region_code"][uid]
    owners = np.zeros((h, w), np.min_scalar_type(len(jobs)))
    for n, (m, job) in enumerate(jobs, 1):
        opt = job["options"]
        a, b, u, v = job["box"]
        i0, j0, i1, j1 = marks.pixel_bounds(job, size)
        run = opt["bevel_mm"]
        gap = job["gap"]
        dust = opt["dust"]
        if dust != "AUTO":
            key = "dust_exclude" if dust == "EXCLUDE" else "dust_add"
            if key not in out:
                out[key] = np.zeros_like(region)
        sampled = opt["kind"] == "NONE"
        dust_sampled = dust == "AUTO"
        for row in range(h - j1, h - j0, 128):
            ix = np.s_[row : min(h - j0, row + 128), i0:i1]
            X = x[None, ix[1]] * scale[0]
            Y = y[ix[0], None] * scale[1]
            signed, live = distance(m, job, X, Y)
            live = live & (X >= a) & (X <= u) & (Y >= b) & (Y <= v)
            if job["owner"] is not None:
                live &= region[ix] == e["region_code"][m["region"]]
            d = np.abs(signed)
            if opt["kind"] != "NONE":
                within = live & (d < gap + run)
                sampled |= bool(within.any())
                collision = within & (owners[ix] != 0)
                if collision.any():
                    j, i = map(
                        int, np.unravel_index(collision.argmax(), collision.shape)
                    )
                    previous = jobs[int(owners[ix][j, i]) - 1][0]["id"]
                    raise ValueError(
                        f"{m['id']}: crossing or overlap with {previous} at PNG {(i0 + i, row + j)}"
                    )
                owners[ix][within] = n
                out["gap"][ix][within & (d < gap)] = 255
                out["bevel"][ix][within & (d >= gap)] = 255
                fraction = np.clip((gap + run - d[within]) / run, 0, 1) if run else 1.0
                span = -e["height_mm"]["black"]
                out["height16"][ix][within] = np.rint(
                    (span - opt["depth_mm"] * fraction) / span * 65535
                )
            if dust != "AUTO":
                if opt["dust_side"] != "BOTH":
                    live &= signed >= 0 if opt["dust_side"] == "LEFT" else signed <= 0
                weight = np.maximum(1 - d / opt["dust_mm"], 0) * live
                mask = np.rint(255 * opt["strength"] * weight).astype(np.uint8)
                dust_sampled |= bool(mask.any())
                np.maximum(out[key][ix], mask, out=out[key][ix])
        marks.require(sampled, f"{m['id']}: no sampled pixels")
        marks.require(dust_sampled, f"{m['id']}: dust: no sampled pixels")
    return out
