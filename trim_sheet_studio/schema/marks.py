"""Pure geometry shared with Trim Sheet Studio. Coordinates are region-local UVs."""

import math

SHAPES = ("H_LINE", "V_LINE", "LINE", "CIRCLE", "ARC", "RECT", "ROUND_RECT")
SIDES = ("LEFT", "BOTTOM", "RIGHT", "TOP")
DEFAULT = {
    "kind": "GAP_BEVEL",
    "gap_mm": 4.0,
    "bevel_mm": 3.0,
    "depth_mm": 3.0,
    "dust": "AUTO",
    "dust_mm": 5.0,
    "strength": 1.0,
    "dust_side": "BOTH",
}
COMMON_FIELDS = {
    "id",
    "region",
    "anchor",
    "shape",
    "source_id",
    "locked",
    "origin",
    "t0",
    "t1",
} | set(DEFAULT)
GEOMETRY_FIELDS = {
    "SHARED": {"side", "other"},
    "BORDER": {"side"},
    "H_LINE": {"start", "end"},
    "V_LINE": {"start", "end"},
    "LINE": {"start", "end"},
    "CIRCLE": {"center", "radius_mm"},
    "ARC": {"center", "radius_mm", "start_deg", "sweep_deg"},
    "RECT": {"center", "width_mm", "height_mm"},
    "ROUND_RECT": {"center", "width_mm", "height_mm", "radius_mm"},
}
FIELDS = COMMON_FIELDS.union(*GEOMETRY_FIELDS.values())


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def dimensions(layout):
    size = layout["resolution"]
    density = layout.get("texel_density_px_per_m")
    if "texel_density_px_per_m" in layout:
        require(number(density) and density > 0, "invalid density")
        return tuple(1000 * x / density for x in size)
    r = layout["regions"][0]
    box = r["rect_uv"]
    return tuple(
        1000 * r["physical_size_m"][i] / (box[i + 2] - box[i]) for i in range(2)
    )


def overlaps(a, b):
    return all(max(a[i], b[i]) < min(a[i + 2], b[i + 2]) for i in (0, 1))


def validate_layout(layout):
    """Validate the same Studio 1.3 inputs before a batch edit or a build."""
    require(
        isinstance(layout, dict) and layout.get("schema_version") == "1.3",
        "layout.json: expected 1.3",
    )
    size = layout.get("resolution")
    require(
        isinstance(size, (list, tuple))
        and len(size) == 2
        and all(type(x) is int and 0 < x < 2**31 for x in size),
        "bad resolution",
    )
    items = layout.get("regions")
    require(
        isinstance(items, list) and 0 < len(items) <= 255, "invalid region capacity"
    )
    scale = None
    regions = {}
    modes = {}
    for item in items:
        require(isinstance(item, dict), "invalid region")
        uid = item.get("uuid")
        require(
            isinstance(uid, str) and uid.strip() and uid not in regions,
            f"duplicate/invalid UUID {uid}",
        )
        box = item.get("rect_uv")
        require(
            isinstance(box, (tuple, list))
            and len(box) == 4
            and all(number(x) for x in box)
            and all(0 <= box[i] < box[i + 2] <= 1 for i in range(2)),
            f"{uid}: bad UV",
        )
        require(
            not any(overlaps(box, old) for old in regions.values()),
            f"{uid}: region overlap",
        )
        physical = item.get("physical_size_m")
        require(
            isinstance(physical, (tuple, list))
            and len(physical) == 2
            and all(number(x) and x > 0 for x in physical),
            f"{uid}: invalid scale",
        )
        if scale is None:
            scale = dimensions(layout)
            require(all(number(x) and x > 0 for x in scale), f"{uid}: invalid scale")
        for i in range(2):
            span = box[i + 2] - box[i]
            if "texel_density_px_per_m" in layout:
                # Studio serializes physical_size_m rounded to four decimals.
                valid = abs(physical[i] - span * scale[i] / 1000) <= 0.00005 + 1e-12
            else:
                valid = math.isclose(1000 * physical[i] / span, scale[i], rel_tol=1e-6)
            require(valid, f"{uid}: inconsistent scale")
        mode = item.get("tile_mode")
        require(
            mode in ("NONE", "FIT_LOCKED", "TILE_U", "TILE_V", "TILE_UV"),
            f"{uid}: tile mode",
        )
        meta = item.get("ai_meta", {})
        require(
            isinstance(meta, dict)
            and type(meta.get("geometry_processed", False)) is bool
            and type(item.get("geometry_processed", False)) is bool,
            f"{uid}: geometry metadata",
        )
        edges = meta.get("bevel_edges", [])
        width = meta.get("bevel_width_px", 0)
        require(
            isinstance(edges, (list, tuple))
            and all(side in SIDES for side in edges)
            and number(width)
            and width >= 0,
            f"{uid}: geometry bevel data",
        )
        effective(item, size)
        regions[uid] = box
        modes[uid] = mode
    return regions, modes, scale


def _periodic(r, i):
    axis = "UV"[i]
    b = r["rect_uv"]
    full = r.get("full_span_" + axis.lower(), b[i] <= 1e-4 and b[i + 2] >= 1 - 1e-4)
    require(type(full) is bool, "invalid full_span flag")
    return full and r["tile_mode"] in ("TILE_" + axis, "TILE_UV")


def effective(r, resolution):
    b = list(r["rect_uv"])
    pad = r.get("padding_px", 0)
    require(number(pad) and pad >= 0, "bad padding")
    for i in range(2):
        if _periodic(r, i):
            continue
        d = min(pad / resolution[i], (b[i + 2] - b[i]) / 4)
        b[i] += d
        b[i + 2] -= d
    return b


def local(b, uv):
    return [(uv[i] - b[i]) / (b[i + 2] - b[i]) for i in range(2)]


def atlas(b, uv):
    return [b[i] + uv[i] * (b[i + 2] - b[i]) for i in range(2)]


def neighbours(layout, uid):
    regions = {r["uuid"]: r for r in layout["regions"]}
    b = regions[uid]["rect_uv"]
    for other, r in regions.items():
        c = r["rect_uv"]
        if other == uid:
            continue
        for j, side in enumerate(SIDES):
            i = 1 - j % 2
            lo, hi = max(b[i], c[i]), min(b[i + 2], c[i + 2])
            if b[j] == c[(j + 2) % 4] and hi > lo:
                yield {
                    "other": other,
                    "side": side,
                    "t0": (lo - b[i]) / (b[i + 2] - b[i]),
                    "t1": (hi - b[i]) / (b[i + 2] - b[i]),
                }


def segment(m):
    s = {k: m.get(k, v) for k, v in DEFAULT.items()}
    for k in ("gap_mm", "bevel_mm", "depth_mm", "dust_mm", "strength"):
        require(number(s[k]) and s[k] >= 0, k)
    require(s["kind"] in ("NONE", "GAP", "BEVEL", "GAP_BEVEL"), "kind")
    require(
        s["dust"] in ("AUTO", "ADD", "EXCLUDE", "ONLY") and s["strength"] <= 1, "dust"
    )
    require(s["dust_side"] in ("BOTH", "LEFT", "RIGHT"), "dust_side")
    if s["dust"] == "ONLY":
        s["kind"] = "NONE"
    if "GAP" not in s["kind"]:
        s["gap_mm"] = 0
    if "BEVEL" not in s["kind"]:
        s["bevel_mm"] = 0
    if s["kind"] == "NONE":
        s["depth_mm"] = 0
        require(s["dust"] != "AUTO", "no effect")
    require(
        (s["gap_mm"] > 0) == ("GAP" in s["kind"])
        and (s["bevel_mm"] > 0) == ("BEVEL" in s["kind"])
        and (s["depth_mm"] > 0) == (s["kind"] != "NONE"),
        "width/depth",
    )
    if s["dust"] == "AUTO":
        s["dust_mm"] = 0
    else:
        require(s["dust_mm"] > 0 and s["strength"] > 0, "dust_mm/strength")
    return s


def _line_points(start, end, t0, t1):
    return [tuple(a + t * (b - a) for a, b in zip(start, end)) for t in (t0, t1)]


def _arc_points(cx, cy, radius, start, span):
    """Preview vertices, including exact extrema even for arcs crossing 0°."""
    n = max(1, math.ceil(128 * span / math.tau))
    angles = {start + span * i / n for i in range(n + 1)}
    angles.update(
        a for a in (i * math.pi / 2 for i in range(-1, 9)) if start < a < start + span
    )
    points = [
        (cx + radius * math.cos(a), cy + radius * math.sin(a)) for a in sorted(angles)
    ]
    if span == math.tau:
        points[-1] = points[0]
    return points


def _rect_points(cx, cy, w, h, r, t0, t1):
    """CCW from the left tangent of the bottom edge. w,h are half extents."""
    length = 4 * (w + h - 2 * r) + math.tau * r
    start, end = t0 * length, t1 * length
    points = []
    offset = 0
    for j, (sx, sy) in enumerate(((1, -1), (1, 1), (-1, 1), (-1, -1))):
        corner = (cx + sx * (w - r), cy + sy * (h - r))
        dx, dy = [(1, 0), (0, 1), (-1, 0), (0, -1)][j]
        tangent = (corner[0] + dy * r, corner[1] - dx * r)
        delta = 2 * ((h if j % 2 else w) - r)
        for d in (max(start, offset), min(end, offset + delta)):
            if delta and offset <= d <= offset + delta and start <= d <= end:
                along = d - offset - delta
                points.append((tangent[0] + dx * along, tangent[1] + dy * along))
        offset += delta
        turn = math.pi / 2 * r
        a, b = max(offset, start), min(offset + turn, end)
        if a < b:
            points.extend(
                _arc_points(
                    *corner, r, (j - 1) * math.pi / 2 + (a - offset) / r, (b - a) / r
                )
            )
        offset += turn
    # Adjacent runs and quarter circles share a tangent.
    merged = []
    for point in points:
        if not merged or math.dist(point, merged[-1]) > 1e-10:
            merged.append(point)
    require(len(merged) > 1, "empty rectangle segment")
    if t0 == 0 and t1 == 1:
        merged[-1] = merged[0]
    return merged, length * (t1 - t0)


def _coverage(options, gap):
    """Max reach on each side, positive (left/inside) then negative."""
    geometry = gap + options["bevel_mm"]
    return tuple(
        max(geometry, options["dust_mm"] if options["dust_side"] != skip else 0)
        for skip in ("RIGHT", "LEFT")
    )


def _check_geometry(region, side, options):
    if options["kind"] == "NONE":
        return
    meta = region.get("ai_meta", {})
    if (
        region.get("geometry_processed")
        or meta.get("geometry_processed")
        or side in meta.get("bevel_edges", ())
    ):
        raise ValueError(
            f"geometry bevel conflict: {region['uuid']} {side or 'REGION'}"
        )


def _footprint(job, left, right):
    """Bounds of a stroke with butt caps. Curved paths include cardinal extrema."""
    points = job["points"]
    if job["shape"] in SHAPES[:3]:
        (a, b), (u, v) = points
        nx = (b - v) / job["length"]
        ny = (u - a) / job["length"]
        sample = [(x + nx * s, y + ny * s) for x, y in points for s in (left, -right)]
    elif job["shape"] in ("ARC", "CIRCLE"):
        a, b = job["center"]
        radius = job["curve_radius"]
        sample = [
            (x + (x - a) * s / radius, y + (y - b) * s / radius)
            for x, y in points
            for s in (-left, right)
        ]
    else:
        # For a clipped interval, inward-facing corners may extend beyond
        # the two cap points but can never leave the enclosing rectangle.
        return [
            clamp(
                extreme(p[i] for p in points) + sign * max(left, right),
                extreme(p[i] for p in job["full_points"]) + sign * right,
            )
            for extreme, clamp, sign in ((min, max, -1), (max, min, 1))
            for i in (0, 1)
        ]
    return [fn(p[i] for p in sample) for fn in (min, max) for i in (0, 1)]


def _edge_points(layout, m, regions, bounds, job):
    """Use the owning edge's full parameterisation even on an unequal join."""
    r = regions[m["region"]]
    b = r["rect_uv"]
    scale = job["scale"]
    t0, t1 = job["interval"]
    require(m.get("side") in SIDES, "side")
    edge = SIDES.index(m["side"])
    axis = 1 - edge % 2
    require(job["shape"] == ("H_LINE", "V_LINE")[axis], "wrong edge direction")
    require(
        not _periodic(r, edge % 2), f"{m['side']}: wrapped tile edge is unsupported"
    )
    line = bounds[edge]
    if m["anchor"] == "SHARED":
        pair = next(
            (
                p
                for p in neighbours(layout, r["uuid"])
                if p["other"] == m.get("other") and p["side"] == m["side"]
            ),
            None,
        )
        require(
            pair and t0 >= pair["t0"] - 1e-10 and t1 <= pair["t1"] + 1e-10,
            "outside shared interval",
        )
        other = regions[m["other"]]
        opposite = (edge + 2) % 4
        _check_geometry(other, SIDES[opposite], job["options"])
        ob = effective(other, layout["resolution"])
        require(line == ob[opposite], "padding separates shared edges")
        bounds[edge] = ob[edge]
        bounds[axis] = max(bounds[axis], ob[axis])
        bounds[axis + 2] = min(bounds[axis + 2], ob[axis + 2])
    points = []
    for t in (t0, t1):
        point = [line * scale[0], line * scale[1]]
        point[axis] = (b[axis] + t * (b[axis + 2] - b[axis])) * scale[axis]
        points.append(tuple(point))
    job.update(points=points, full_points=points, length=math.dist(*points))


def _region_points(m, b, job, inside):
    def uv(key):
        v = m.get(key)
        require(
            isinstance(v, (tuple, list))
            and len(v) == 2
            and all(number(x) and 0 <= x <= 1 for x in v),
            key,
        )
        return tuple(x * y for x, y in zip(atlas(b, v), job["scale"]))

    def positive(key):
        value = m.get(key)
        require(number(value) and value > 0, key)
        return value

    t0, t1 = job["interval"]
    shape = job["shape"]
    if shape in SHAPES[:3]:
        full = [uv("start"), uv("end")]
        if shape != "LINE":
            axis = int(shape == "H_LINE")
            require(full[0][axis] == full[1][axis], "axis mismatch")
        points = _line_points(*full, t0, t1)
        job.update(points=points, full_points=full, length=math.dist(*points))
        return
    job["center"] = x, y = uv("center")
    if shape in ("CIRCLE", "ARC"):
        radius = positive("radius_mm")
        start = m.get("start_deg", 0)
        sweep = m.get("sweep_deg") if shape == "ARC" else 360
        require(
            number(start) and number(sweep) and 0 < sweep <= 360 and radius > inside,
            "arc/radius",
        )
        angle = math.radians(start % 360)
        span = math.radians(sweep)
        points = full = _arc_points(x, y, radius, angle, span)
        if (t0, t1) != (0, 1):
            angle = (angle + span * t0) % math.tau
            span *= t1 - t0
            points = _arc_points(x, y, radius, angle, span)
        job.update(angle=angle, span=span, curve_radius=radius)
        length = radius * span
    else:
        w, h = positive("width_mm") / 2, positive("height_mm") / 2
        radius = positive("radius_mm") if shape == "ROUND_RECT" else 0
        require(radius <= min(w, h) and min(w, h) > inside, "rectangle radius/width")
        full, length = _rect_points(x, y, w, h, radius, 0, 1)
        points = full
        if (t0, t1) != (0, 1):
            points, length = _rect_points(x, y, w, h, radius, t0, t1)
    job.update(points=points, full_points=full, length=length)


def describe(layout, m):
    """Return active preview points and analytic geometry in atlas millimetres."""
    require(isinstance(m, dict) and not set(m) - FIELDS, "unknown path fields")
    for key in ("id", "region", "source_id", "other"):
        if key in ("id", "region") or key in m:
            require(isinstance(m.get(key), str) and m[key].strip(), key)
    require(type(m.get("locked", False)) is bool, "locked")
    require(m.get("origin", "MANUAL") in ("MANUAL", "AI"), "origin")
    regions = {r["uuid"]: r for r in layout["regions"]}
    r = regions.get(m["region"])
    require(r is not None, "missing region")
    scale = dimensions(layout)
    anchor = m.get("anchor", "REGION")
    b = r["rect_uv"]
    bounds = effective(r, layout["resolution"])
    shape = m.get("shape")
    require(
        anchor in ("SHARED", "REGION", "BORDER") and shape in SHAPES, "anchor/shape"
    )
    allowed = GEOMETRY_FIELDS[shape if anchor == "REGION" else anchor]
    unused = set(m) - COMMON_FIELDS - allowed
    require(not unused, f"unexpected geometry fields: {sorted(unused)}")
    opt = segment(m)
    t0, t1 = m.get("t0", 0), m.get("t1", 1)
    require(number(t0) and number(t1) and 0 <= t0 < t1 <= 1, "interval")
    border = anchor == "BORDER"
    gap = opt["gap_mm"] / (1 if border else 2)
    left, right = _coverage(opt, gap)
    job = {
        "shape": shape,
        "gap": gap,
        "options": opt,
        "scale": scale,
        "center": None,
        "interval": (t0, t1),
        "radius": max(left, right),
        "owner": b if border else None,
    }
    _check_geometry(r, m.get("side"), opt)
    if anchor == "REGION":
        _region_points(m, b, job, left)
    else:
        _edge_points(layout, m, regions, bounds, job)
    if shape in SHAPES[:3]:
        require(job["length"] > 1e-8, "empty line")
    require(number(job["length"]) and job["length"] > 0, "invalid length")
    box = _footprint(job, left, right)
    if border:
        edge = SIDES.index(m["side"])
        box[edge] = bounds[edge] * scale[edge % 2]
    for k in range(4):
        diff = box[k] - bounds[k] * scale[k % 2]
        require((diff if k < 2 else -diff) >= -1e-7, "outside effective region")
    meta = r.get("ai_meta", {})
    if anchor == "REGION" and opt["kind"] != "NONE" and meta.get("bevel_edges"):
        extent = gap + opt["bevel_mm"]
        profile = _footprint(job, extent, extent)
        for side in meta["bevel_edges"]:
            k = SIDES.index(side)
            axis = k % 2
            clearance = abs(profile[k] - b[k] * scale[axis])
            width = (
                meta.get("bevel_width_px", 0) * scale[axis] / layout["resolution"][axis]
            )
            if clearance < width:
                _check_geometry(r, side, opt)
    job["box"] = box
    return job


def _pick(test, yes, no):
    return yes if test else no


def _rect_fraction(x, y, a, b, r, u, v, choose, atan2):
    """Closest point's CCW arc length. Each corner belongs to one segment."""
    turn = math.pi * r / 2
    half = 2 * (a + b + turn)
    horizontal = choose(y < 0, x + a, half + a - x)
    vertical = choose(x >= 0, 2 * a + turn + y + b, half + 2 * a + turn + b - y)
    corner = choose(
        y < 0,
        choose(x >= 0, 2 * a, 2 * half - turn),
        choose(x >= 0, half - turn, half + 2 * a),
    )
    if r:
        angle = r * atan2(v, u)
        corner = corner + choose((x >= 0) == (y >= 0), angle, turn - angle)
    length = choose((u >= 0) & (v >= 0), corner, choose(u > v, vertical, horizontal))
    return (length / (2 * half) + 1e-12) % 1


def distance(
    m,
    job,
    x,
    y,
    *,
    choose=_pick,
    atan2=math.atan2,
    hypot=math.hypot,
    minimum=min,
    maximum=max,
):
    """Signed distance and half-open membership for scalar or array samples."""
    shape = job["shape"]
    if shape in SHAPES[:3]:
        (a, b), (u, v) = job["points"]
        dx, dy = u - a, v - b
        length = job["length"]
        t = ((x - a) * dx + (y - b) * dy) / (length * length)
        return ((y - b) * dx - (x - a) * dy) / length, (t >= -1e-12) & (t < 1 - 1e-12)
    cx, cy = job["center"]
    x, y = x - cx, y - cy
    active = True
    if shape in ("CIRCLE", "ARC"):
        if job["span"] < math.tau:
            angle = (atan2(y, x) - job["angle"] + 1e-12) % math.tau
            active = angle < job["span"]
        return m["radius_mm"] - hypot(x, y), active
    r = m.get("radius_mm", 0)
    a, b = m["width_mm"] / 2 - r, m["height_mm"] / 2 - r
    u, v = abs(x) - a, abs(y) - b
    t0, t1 = job["interval"]
    if (t0, t1) != (0, 1):
        t = _rect_fraction(x, y, a, b, r, u, v, choose, atan2)
        active = (t >= t0) & (t < t1)
    return r - hypot(maximum(u, 0), maximum(v, 0)) - minimum(maximum(u, v), 0), active


def pixel_bounds(job, size):
    """Exclusive upper limits in texels, bottom-left origin."""
    result = []
    for i, c in enumerate(job["box"]):
        axis = i % 2
        fn = math.floor if i < 2 else math.ceil
        result.append(max(0, min(size[axis], fn(c / job["scale"][axis] * size[axis]))))
    return tuple(result)


def _find_sample(size, pair, other=None, *, dust=False):
    """Find one witness without allocating a bitmap inside Blender.

    Signed distance changes by at most the half diagonal within each tile.
    Reject entire empty tiles before bisecting along their longest axis.
    """
    jobs = [pair] if other is None else [pair, other]
    w, h = size
    a, b, u, v = pixel_bounds(pair[1], size)
    if other:
        c, d, s, t = pixel_bounds(other[1], size)
        a, b, u, v = max(a, c), max(b, d), min(u, s), min(v, t)
    sx, sy = pair[1]["scale"]
    stack = [(a, b, u, v)]
    while stack:
        a, b, u, v = stack.pop()
        if u <= a or v <= b:
            continue
        i, j = (a + u - 1) // 2, (b + v - 1) // 2
        X, Y = (i + 0.5) / w, (j + 0.5) / h
        x, y = X * sx, Y * sy
        reach = math.hypot((u - i - 1) * sx / w, (v - j - 1) * sy / h)
        found = True
        for m, job in jobs:
            signed, active = distance(m, job, x, y)
            opt = job["options"]
            radius = opt["dust_mm"] if dust else job["gap"] + opt["bevel_mm"]
            if abs(signed) > radius + reach:
                break
            lo, bot, hi, top = job["box"]
            active = active and lo <= x <= hi and bot <= y <= top
            owner = job["owner"]
            if owner:
                active = (
                    active and owner[0] <= X < owner[2] and owner[1] <= Y < owner[3]
                )
            if dust:
                side = opt["dust_side"]
                active = active and (
                    side == "BOTH" or (signed >= 0 if side == "LEFT" else signed <= 0)
                )
                active = (
                    active
                    and round(255 * opt["strength"] * (1 - abs(signed) / radius)) > 0
                )
            found = found and active and abs(signed) < radius
        else:
            if found:
                return i, h - j - 1
            if u - a > v - b:
                stack.extend(((a, b, i + 1, v), (i + 1, b, u, v)))
            elif v - b > 1:
                stack.extend(((a, b, u, j + 1), (a, j + 1, u, v)))
    return None


def prepare(layout, paths, *, check_pixels=True):
    """Stage an entire batch. Bridge can defer pixel tests to its array renderer."""
    require(isinstance(paths, (list, tuple)), "paths must be an array")
    ids = set()
    result = []
    size = layout["resolution"]
    for m in paths:
        try:
            job = describe(layout, m)
            require(m["id"] not in ids, "duplicate ID")
            ids.add(m["id"])
            pair = (m, job)
            opt = job["options"]
            if check_pixels and opt["kind"] != "NONE":
                require(_find_sample(size, pair) is not None, "no sampled pixels")
                for previous in result:
                    old = previous[1]
                    if old["options"]["kind"] == "NONE" or not overlaps(
                        old["box"], job["box"]
                    ):
                        continue
                    hit = _find_sample(size, pair, previous)
                    if hit:
                        raise ValueError(
                            f"crossing or overlap with {previous[0]['id']} at PNG {hit}"
                        )
            if check_pixels and opt["dust"] != "AUTO":
                require(
                    _find_sample(size, pair, dust=True) is not None,
                    "dust: no sampled pixels",
                )
            result.append(pair)
        except (ValueError, KeyError, TypeError, IndexError, OverflowError) as exc:
            raise ValueError(
                f"{m.get('id', '?') if isinstance(m, dict) else '?'}: {exc}"
            ) from exc
    return result
