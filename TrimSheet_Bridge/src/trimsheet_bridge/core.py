import hashlib
import json
import math
import tempfile
from pathlib import Path

import numpy as np
from jsonschema import Draft202012Validator, FormatChecker
from PIL import Image

from . import __version__, marks
from .render_v2 import raster


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode(data):
    return (json.dumps(data, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()


def require(ok, message):
    if not ok:
        raise ValueError(message)


def decode(raw):
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), "duplicate JSON key")
        return result

    def finite(value):
        number = float(value)
        require(math.isfinite(number), "non-finite number")
        return number

    return json.loads(
        raw, object_pairs_hook=unique, parse_constant=finite, parse_float=finite
    )


def check(name, data):
    require(isinstance(data, dict), f"{name}.json: expected object")
    version = data.get("contract_version")
    require(version in ("1.0", "2.0"), "unknown contract_version")
    path = Path(__file__).with_name("schemas") / f"{name}-{version}.json"
    validator = Draft202012Validator(
        json.loads(path.read_bytes()), format_checker=FormatChecker()
    )
    for error in validator.iter_errors(data):
        item = data
        context = []
        for key in error.path:
            item = item[key]
            if isinstance(item, dict) and "id" in item:
                context.append(item["id"])
        raise ValueError(f"{name}.json {context} {error.json_path}: {error.message}")


def convert(layout, draft, dest):
    digest = sha(layout.read_bytes())
    require(
        digest == "a2d7bcdf84fae5072ecd6759e563fb4e185546df3b5ad90beaeb3f689eeaffc2",
        "draft conversion only supports the original coupon",
    )
    e = decode(draft.read_bytes())
    require(e.pop("contract_version") == "0.1-draft", "expected 0.1-draft")
    e.pop("layout")
    e.pop("grid")
    e.update(
        contract_version="1.0", layout_sha256=digest, boundaries=[e.pop("boundary")]
    )
    validate(decode(layout.read_bytes()), e)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("xb") as stream:
        stream.write(encode(e))


def validate(layout, e):
    check("edges", e)
    regions, modes, scale = marks.validate_layout(layout)
    require(
        layout.get("sheet_uuid", e["sheet_uuid"]) == e["sheet_uuid"],
        "sheet UUID mismatch",
    )
    size = layout["resolution"]
    require(type(e["revision"]) is int, "expected integer revision")
    if Image.MAX_IMAGE_PIXELS:
        require(
            math.prod(size) <= Image.MAX_IMAGE_PIXELS * 2,
            "resolution exceeds PNG readback limit",
        )
    codes = e["region_code"]
    require(
        0 < len(regions) <= 255
        and regions.keys() == codes.keys()
        and len(set(codes.values())) == len(codes)
        and all(type(code) is int for code in codes.values()),
        "invalid region_code or capacity",
    )
    ids, joins, footprints, jobs, warnings = set(), set(), [], [], []
    if e["contract_version"] == "2.0":
        jobs = marks.prepare(layout, e["paths"], check_pixels=False)
        for m, job in jobs:
            opt = job["options"]
            require(
                opt["depth_mm"] <= -e["height_mm"]["black"], f"{m['id']}: invalid depth"
            )
            pixel_size = max(a / b for a, b in zip(scale, size))
            if job["length"] < pixel_size:
                warnings.append(f"{m['id']}: length < 1 px")
            for k in ("gap_mm", "bevel_mm", "dust_mm"):
                if 0 < opt[k] < pixel_size:
                    warnings.append(f"{m['id']}: {k} < 1 px")
        return regions, modes, scale, jobs, warnings
    for b in e["boundaries"]:
        bid = b["id"]
        require(bid not in ids, f"{bid}: duplicate ID")
        ids.add(bid)
        a = "UV".index(b["axis"])
        n = 1 - a
        sides = [("LEFT", "RIGHT"), ("BOTTOM", "TOP")][n]
        members = {m["side"]: m["uuid"] for m in b["members"]}
        require(
            set(members) == set(sides) and b["direction"] == "+" + b["axis"],
            f"{bid}: axis/sides",
        )
        pair = tuple(members[s] for s in sides)
        require(
            pair not in joins
            and len(set(pair)) == 2
            and b["owner"] in pair
            and all(u in regions for u in pair),
            f"{bid}: duplicate join or invalid member/owner",
        )
        joins.add(pair)
        high, low = (regions[u] for u in pair)
        line = high[n]
        require(line == low[n + 2], f"{bid}: non-collinear or wrapped join")
        owner = regions[b["owner"]]
        for r in layout["regions"]:
            if r["uuid"] in pair:
                meta = r.get("ai_meta") or {}
                require(
                    not meta.get("bevel_edges")
                    and not meta.get("geometry_processed")
                    and not r.get("geometry_processed"),
                    f"{bid}: exclude geometry bevels first",
                )
        for s in b["segments"]:
            sid = s["id"]
            require(sid not in ids, f"{sid}: duplicate ID")
            ids.add(sid)
            start, end = [
                owner[a] + s[k] * (owner[a + 2] - owner[a]) for k in ("t0", "t1")
            ]
            require(
                max(high[a], low[a]) <= start < end <= min(high[a + 2], low[a + 2]),
                f"{sid}: outside shared interval",
            )
            half, run, depth = (
                s["gap_width_mm"] / 2,
                s["bevel_run_each_side_mm"],
                s["depth_mm"],
            )
            require(
                (half > 0, run > 0) == ("GAP" in s["kind"], "BEVEL" in s["kind"])
                and 0 < depth <= -e["height_mm"]["black"],
                f"{sid}: widths or depth",
            )
            radius = (half + run) / scale[n]
            require(
                low[n] <= line - radius and line + radius <= high[n + 2],
                f"{sid}: outside members",
            )
            rect = (
                (start, line - radius, end, line + radius)
                if not a
                else (line - radius, start, line + radius, end)
            )
            require(
                not any(marks.overlaps(rect, old) for old in footprints),
                f"{sid}: crossing or overlap",
            )
            footprints.append(rect)
            for label, px in [
                ("length", (end - start) * size[a]),
                ("gap", 2 * half * size[n] / scale[n]),
                ("bevel", run * size[n] / scale[n]),
            ]:
                if 0 < px < 1:
                    warnings.append(f"{sid}: {label} < 1 px")
            jobs.append((a, start, end, line, half, run, depth))
    return regions, modes, scale, jobs, warnings


def render(size, e, regions, scale, jobs):
    w, h = size
    coords = [(np.arange(w) + 0.5) / w, (np.arange(h)[::-1] + 0.5) / h]
    region = np.zeros((h, w), np.uint8)
    gap, bevel = np.zeros_like(region), np.zeros_like(region)
    height = np.full((h, w), 65535, np.uint16)
    for uid, box in regions.items():
        x, y = [(box[i] <= v) & (v < box[i + 2]) for i, v in enumerate(coords)]
        region[np.ix_(y, x)] = e["region_code"][uid]
    span = -e["height_mm"]["black"]
    for a, start, end, line, half, run, depth in jobs:
        t = coords[a]
        d = np.abs(coords[1 - a] - line) * scale[1 - a]
        active = d < half + run
        index = np.ix_(active, (t >= start) & (t < end))
        dist = d[active, None]
        profile = np.clip((half + run - dist) / run, 0, 1) if run else 1
        for channel, values in (
            (gap, 255 * (dist < half)),
            (bevel, 255 * (dist >= half)),
            (height, np.rint((span - depth * profile) / span * 65535)),
        ):
            view = channel.T if a else channel
            view[index] = values
    return {"region_id": region, "gap": gap, "bevel": bevel, "height16": height}


def process(layout, edges, out=None):
    inputs = {"layout.json": layout.read_bytes(), "edges.json": edges.read_bytes()}
    data, e = map(decode, inputs.values())
    require(isinstance(e, dict), "edges.json: expected object")
    require(
        e.get("layout_sha256") == sha(inputs["layout.json"]),
        "stale layout_sha256 or unconverted edges",
    )
    regions, modes, scale, jobs, warnings = validate(data, e)
    v2 = e["contract_version"] == "2.0"
    if out is None:
        if v2:
            raster(data["resolution"], e, regions, scale, jobs)
        return None, warnings
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        root = Path(tmp)
        for name, raw in inputs.items():
            (root / name).write_bytes(raw)
            require((root / name).read_bytes() == raw, name)
        hashes = {name: sha(raw) for name, raw in inputs.items()}
        renderer = raster if v2 else render
        for name, pixels in renderer(
            data["resolution"], e, regions, scale, jobs
        ).items():
            path = root / (name + ".png")
            Image.fromarray(pixels).save(path)
            png = path.read_bytes()
            # Pillow versions differ in how they expose a decoded 16-bit PNG.
            # Check IHDR bit depth and grey colour type on disk as well as values.
            expected = bytes((16 if name == "height16" else 8, 0))
            with Image.open(path) as image:
                require(
                    image.format == "PNG"
                    and png[24:26] == expected
                    and np.array_equal(pixels, np.asarray(image)),
                    f"{path}: readback failed",
                )
            hashes[path.name] = sha(png)
        require(
            set(hashes) == {p.name for p in root.iterdir()}, "unexpected package files"
        )
        manifest = {
            k: e[k]
            for k in (
                "contract_version",
                "sheet_uuid",
                "revision",
                "region_code",
                "height_mm",
            )
        }
        manifest.update(
            generator=f"trimsheet_bridge/{__version__}",
            layout_version="1.3",
            resolution=data["resolution"],
            tile_modes=modes,
            grid="UV bottom-left; texel centers; PNG top first",
            background=0,
            color_space="data",
            files_sha256=hashes,
            warnings=warnings,
        )
        if v2:
            manifest["scale_mm"] = list(scale)
            manifest["channels"] = {
                name: ("L16" if name == "height16.png" else "L8")
                for name in hashes
                if name.endswith(".png")
            }
        check("manifest", manifest)
        raw = encode(manifest)
        (root / "manifest.json").write_bytes(raw)
        require(
            (root / "manifest.json").read_bytes() == raw, "manifest readback failed"
        )
        dest = out / f"r{e['revision']}-{sha(raw)[:16]}"
        if dest.exists():
            require(
                not dest.is_symlink() and dest.is_dir(),
                "modified package: invalid directory",
            )
            require(
                {p.name for p in root.iterdir()} == {p.name for p in dest.iterdir()},
                "modified package: file set",
            )
            for p in root.iterdir():
                require(
                    (dest / p.name).is_file()
                    and not (dest / p.name).is_symlink()
                    and (dest / p.name).read_bytes() == p.read_bytes(),
                    f"modified package: {dest}",
                )
        else:
            root.rename(dest)
        return dest, warnings
