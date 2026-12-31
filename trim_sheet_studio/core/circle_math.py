# -*- coding: utf-8 -*-
"""
Pure-Python geometry & UV math for circular Trim rings and pure-quad circular discs.
Zero Blender / bpy / bmesh / mathutils imports so it is directly unit-testable.
"""

import math


def _vec_sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _vec_add(a, b):
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _vec_scale(a, s):
    return (a[0] * s, a[1] * s, a[2] * s)


def _vec_dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _vec_cross(a, b):
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _vec_len(a):
    return math.sqrt(a[0] * a[0] + a[1] * a[1] + a[2] * a[2])


def _vec_norm(a, fallback=(0.0, 0.0, 1.0)):
    length = _vec_len(a)
    if length < 1e-12:
        return fallback
    return (a[0] / length, a[1] / length, a[2] / length)


def build_ortho_basis(normal, hint_u=None):
    """Build a right-handed orthonormal basis `(tu, tv, n)` from plane normal and optional U hint."""
    n = _vec_norm(normal, (0.0, 0.0, 1.0))
    tu = None
    if hint_u is not None:
        proj = _vec_sub(hint_u, _vec_scale(n, _vec_dot(hint_u, n)))
        if _vec_len(proj) > 1e-8:
            tu = _vec_norm(proj)
    if tu is None:
        ref = (1.0, 0.0, 0.0) if abs(n[0]) < 0.9 else (0.0, 1.0, 0.0)
        proj = _vec_sub(ref, _vec_scale(n, _vec_dot(ref, n)))
        tu = _vec_norm(proj, (1.0, 0.0, 0.0))
    tv = _vec_norm(_vec_cross(n, tu), (0.0, 1.0, 0.0))
    return tu, tv, n


def compute_circular_ring_recipe(
    radius_m,
    width_m,
    *,
    segments=32,
    angle_deg=360.0,
    radius_mode="MID",
    snap_to_period=False,
    period_m=None,
    flip_normal=False,
    start_angle_rad=0.0,
):
    """
    Generate a 2D planar circular ring / arc strip recipe of pure trapezoidal quads.

    `radius_mode`:
      - "MID": `radius_m` is the centerline radius (default for strip-to-ring)
      - "INNER": `radius_m` is the inner hole radius (for outward concentric rings / disc matching)
      - "OUTER": `radius_m` is the outer rim radius (for inward concentric rings)

    Returns a dict with `verts_2d`, `faces`, `closed`, `inner_radius_m`, `mid_radius_m`,
    `outer_radius_m`, `width_m`, `arc_length_m`, `segments`, `repeats`.
    """
    width = max(0.002, float(width_m))
    angle = max(5.0, min(360.0, float(angle_deg)))
    closed = abs(angle - 360.0) < 1e-4
    segs = max(6 if closed else 2, min(256, int(segments)))
    mode = str(radius_mode or "MID").upper()
    if mode not in ("INNER", "MID", "OUTER"):
        raise ValueError(f"不支持的半径基准模式: {radius_mode}")

    r_in_param = float(radius_m)
    if mode == "INNER":
        mid_r = r_in_param + 0.5 * width
    elif mode == "OUTER":
        mid_r = r_in_param - 0.5 * width
    else:
        mid_r = r_in_param

    min_inner_r = max(0.005, 0.02 * width)
    min_mid_r = min_inner_r + 0.5 * width
    if mid_r < min_mid_r:
        mid_r = min_mid_r

    angle_rad = math.radians(360.0 if closed else angle)
    repeats = 0
    if closed and snap_to_period and period_m is not None and float(period_m) > 1e-5:
        per = float(period_m)
        min_circ = 2.0 * math.pi * min_mid_r
        raw_circ = 2.0 * math.pi * mid_r
        repeats = max(1, int(round(raw_circ / per)))
        while repeats * per < min_circ - 1e-6:
            repeats += 1
        mid_r = (repeats * per) / (2.0 * math.pi)

    inner_r = mid_r - 0.5 * width
    outer_r = mid_r + 0.5 * width
    if inner_r <= 1e-5:
        raise ValueError("圆环内径过小，请增大半径或减小条带宽度")

    # Build vertex rings: inner ring [0..n_ring-1], outer ring [n_ring..2*n_ring-1]
    n_ring = segs if closed else segs + 1
    verts_2d = []
    for i in range(n_ring):
        t = (i / float(segs)) if closed else (i / float(segs))
        theta = start_angle_rad + angle_rad * t
        verts_2d.append((inner_r * math.cos(theta), inner_r * math.sin(theta)))
    for i in range(n_ring):
        t = (i / float(segs)) if closed else (i / float(segs))
        theta = start_angle_rad + angle_rad * t
        verts_2d.append((outer_r * math.cos(theta), outer_r * math.sin(theta)))

    faces = []
    for i in range(segs):
        j = (i + 1) % segs if closed else (i + 1)
        i_in = i
        j_in = j
        i_out = n_ring + i
        j_out = n_ring + j
        # Counter-clockwise (+Z normal): (i_out, j_out, j_in, i_in) or (i_in, i_out, j_out, j_in)
        # Check cross product of (i_out - i_in) x (j_out - i_out):
        # radial (+r) x tangent (+theta) = +Z!
        # Wait: (i_in -> i_out) is +r, (i_out -> j_out) is +theta => cross = +Z!
        # Let's check vertex order: (i_in, i_out, j_out, j_in) -> edges: +r, +theta, -r, -theta => +Z normal!
        # And tangent runs from (i_in, i_out) -> (j_in, j_out) along +theta!
        if flip_normal:
            faces.append((i_in, j_in, j_out, i_out))
        else:
            faces.append((i_in, i_out, j_out, j_in))

    # True polygonal midline perimeter (matches sum of chord midlines on the generated mesh)
    chord_mid = 2.0 * mid_r * math.sin(0.5 * angle_rad / float(segs))
    arc_length_m = segs * chord_mid
    return {
        "verts_2d": verts_2d,
        "faces": faces,
        "closed": closed,
        "inner_radius_m": inner_r,
        "mid_radius_m": mid_r,
        "outer_radius_m": outer_r,
        "width_m": width,
        "arc_length_m": arc_length_m,
        "true_arc_length_m": mid_r * angle_rad,
        "segments": segs,
        "repeats": repeats,
        "angle_deg": 360.0 if closed else angle,
    }


def compute_ring_from_strip_params(
    length_m,
    width_m,
    *,
    segments=32,
    angle_deg=360.0,
    snap_to_period=True,
    period_m=None,
    flip_normal=False,
    start_angle_rad=0.0,
):
    """Derive a circular ring recipe whose midline arc length matches a flat strip's `length_m`."""
    length = max(0.01, float(length_m))
    angle = max(5.0, min(360.0, float(angle_deg)))
    angle_rad = math.radians(angle)
    mid_r = length / max(angle_rad, 1e-4)
    return compute_circular_ring_recipe(
        mid_r,
        width_m,
        segments=segments,
        angle_deg=angle,
        radius_mode="MID",
        snap_to_period=snap_to_period,
        period_m=period_m,
        flip_normal=flip_normal,
        start_angle_rad=start_angle_rad,
    )


def compute_quad_disc_recipe(
    radius_m,
    *,
    segments=32,
    start_angle_rad=0.0,
    flip_normal=False,
    smooth_iters=4,
):
    """
    Generate a 100% pure-quad circular disc (Coons Patch / Grid Fill, ZERO polar triangles,
    ZERO N-gons) whose `segments` perimeter vertices sit at exact uniform angles on the
    circle of radius `radius_m`.

    Supports any even `segments >= 8` (odd inputs are rounded up to the next even >= 8).
    """
    rad = max(0.005, float(radius_m))
    segs = max(8, min(256, int(segments)))
    if segs % 2 != 0:
        segs += 1

    # Perimeter of a k1 x k2 quad grid is 2 * (k1 + k2) = segs
    half = segs // 2
    k1 = max(2, half // 2)
    k2 = max(2, half - k1)

    # Walk perimeter CCW starting at grid corner (0, 0) mapped to angle start_angle_rad
    # Bottom: (i, 0) for i=0..k1-1 -> indices 0..k1-1
    # Right:  (k1, j) for j=0..k2-1 -> indices k1..k1+k2-1
    # Top:    (k1-i, k2) for i=0..k1-1 -> indices k1+k2..2*k1+k2-1
    # Left:   (0, k2-j) for j=0..k2-1 -> indices 2*k1+k2..segs-1
    perim_grid_order = []
    for i in range(k1):
        perim_grid_order.append((i, 0))
    for j in range(k2):
        perim_grid_order.append((k1, j))
    for i in range(k1, 0, -1):
        perim_grid_order.append((i, k2))
    for j in range(k2, 0, -1):
        perim_grid_order.append((0, j))

    # Offset corner angle so perimeter vertex 0 lands at start_angle_rad
    grid_pts = {}
    for m, (gi, gj) in enumerate(perim_grid_order):
        theta = start_angle_rad + (2.0 * math.pi * m) / float(segs)
        grid_pts[(gi, gj)] = (rad * math.cos(theta), rad * math.sin(theta))

    # Coons Patch (Transfinite Interpolation) for interior grid vertices
    c00 = grid_pts[(0, 0)]
    c10 = grid_pts[(k1, 0)]
    c01 = grid_pts[(0, k2)]
    c11 = grid_pts[(k1, k2)]
    for i in range(1, k1):
        u = i / float(k1)
        b_bot = grid_pts[(i, 0)]
        b_top = grid_pts[(i, k2)]
        for j in range(1, k2):
            v = j / float(k2)
            b_lft = grid_pts[(0, j)]
            b_rgt = grid_pts[(k1, j)]
            x = (
                (1.0 - v) * b_bot[0]
                + v * b_top[0]
                + (1.0 - u) * b_lft[0]
                + u * b_rgt[0]
                - (1.0 - u) * (1.0 - v) * c00[0]
                - u * (1.0 - v) * c10[0]
                - (1.0 - u) * v * c01[0]
                - u * v * c11[0]
            )
            y = (
                (1.0 - v) * b_bot[1]
                + v * b_top[1]
                + (1.0 - u) * b_lft[1]
                + u * b_rgt[1]
                - (1.0 - u) * (1.0 - v) * c00[1]
                - u * (1.0 - v) * c10[1]
                - (1.0 - u) * v * c01[1]
                - u * v * c11[1]
            )
            grid_pts[(i, j)] = (x, y)

    # Gentle interior-only Laplacian relaxation for near-uniform interior quads
    for _ in range(max(0, int(smooth_iters))):
        updated = {}
        for i in range(1, k1):
            for j in range(1, k2):
                p_l = grid_pts[(i - 1, j)]
                p_r = grid_pts[(i + 1, j)]
                p_d = grid_pts[(i, j - 1)]
                p_u = grid_pts[(i, j + 1)]
                updated[(i, j)] = (
                    0.25 * (p_l[0] + p_r[0] + p_d[0] + p_u[0]),
                    0.25 * (p_l[1] + p_r[1] + p_d[1] + p_u[1]),
                )
        grid_pts.update(updated)

    idx_map = {}
    verts_2d = []
    for j in range(k2 + 1):
        for i in range(k1 + 1):
            idx_map[(i, j)] = len(verts_2d)
            verts_2d.append(grid_pts[(i, j)])

    faces = []
    for j in range(k2):
        for i in range(k1):
            v00 = idx_map[(i, j)]
            v10 = idx_map[(i + 1, j)]
            v11 = idx_map[(i + 1, j + 1)]
            v01 = idx_map[(i, j + 1)]
            if flip_normal:
                faces.append((v00, v01, v11, v10))
            else:
                faces.append((v00, v10, v11, v01))

    boundary_indices = [idx_map[key] for key in perim_grid_order]
    return {
        "verts_2d": verts_2d,
        "faces": faces,
        "boundary_indices": boundary_indices,
        "radius_m": rad,
        "diameter_m": 2.0 * rad,
        "segments": segs,
        "grid_dims": (k1, k2),
    }


def fit_circle_from_loop_points(pts_3d):
    """
    Fit a best-fit 3D circle `(center, normal, tu, tv, radius_m, max_rel_dev)` to an ordered
    closed 3D boundary loop. Filters out exact collinear mid-chord split vertices (such as
    radial period autocuts) so center, circumradius, and corner count remain invariant.
    """
    n_raw = len(pts_3d)
    if n_raw < 3:
        raise ValueError("闭合环顶点数不足，无法拟合圆")

    # Exclude exact collinear mid-chord split points (turn angle < 0.08 deg) so autocuts
    # along a single chord never skew the unweighted centroid or circumradius.
    corners = []
    for i in range(n_raw):
        p_prev = pts_3d[(i - 1) % n_raw]
        p_cur = pts_3d[i]
        p_next = pts_3d[(i + 1) % n_raw]
        d0 = _vec_sub(p_prev, p_cur)
        d1 = _vec_sub(p_next, p_cur)
        l0, l1 = _vec_len(d0), _vec_len(d1)
        if l0 > 1e-9 and l1 > 1e-9:
            cos_a = _vec_dot(d0, d1) / (l0 * l1)
            if cos_a < -0.999999:
                continue
        corners.append(p_cur)
    pts = corners if len(corners) >= 3 else list(pts_3d)
    n = len(pts)

    cx = sum(p[0] for p in pts) / float(n)
    cy = sum(p[1] for p in pts) / float(n)
    cz = sum(p[2] for p in pts) / float(n)
    center = (cx, cy, cz)

    # Newell normal from ordered loop
    nx = ny = nz = 0.0
    for i in range(n):
        a = pts[i]
        b = pts[(i + 1) % n]
        nx += (a[1] - b[1]) * (a[2] + b[2])
        ny += (a[2] - b[2]) * (a[0] + b[0])
        nz += (a[0] - b[0]) * (a[1] + b[1])
    if _vec_len((nx, ny, nz)) < 1e-12:
        raise ValueError("闭合环退化或共线，无法识别圆平面")

    hint_u = _vec_sub(pts[0], center)
    tu, tv, normal = build_ortho_basis((nx, ny, nz), hint_u=hint_u)

    radii = []
    max_plane_dev = 0.0
    for p in pts:
        rel = _vec_sub(p, center)
        plane_d = abs(_vec_dot(rel, normal))
        if plane_d > max_plane_dev:
            max_plane_dev = plane_d
        u = _vec_dot(rel, tu)
        v = _vec_dot(rel, tv)
        radii.append(math.hypot(u, v))

    radius = sum(radii) / float(n)
    if radius < 1e-5:
        raise ValueError("拟合圆半径过小")
    max_rad_dev = max(abs(r - radius) for r in radii) / radius
    return {
        "center": center,
        "normal": normal,
        "tu": tu,
        "tv": tv,
        "radius_m": radius,
        "diameter_m": 2.0 * radius,
        "max_rel_dev": max_rad_dev,
        "max_plane_dev_m": max_plane_dev,
        "count": n_raw,
        "corner_count": n,
        "first_corner": pts[0],
    }


def compute_planar_disc_uvs(
    pts_2d,
    radius_m,
    padded_rect_uv,
    phys_size_m,
    *,
    rot_steps=0,
    flip_u=False,
    flip_v=False,
    allow_u_wrap=False,
    allow_v_wrap=False,
):
    """
    Compute exact pixel-density planar UVs for a circular disc given 2D local metric offsets
    `pts_2d` relative to the disc center.

    - Preserves true pixel density: `u_per_m = u_span / phys_w`, `v_per_m = v_span / phys_h`.
    - When UV wrapping is disallowed on an axis and the disc diameter exceeds the region's
      physical dimension, applies isotropic clamping so the disc stays a true 1:1 circle inside
      the padded region rect without bleeding into neighboring trim strips.
    """
    u0, v0, u1, v1 = (float(c) for c in padded_rect_uv)
    u_span = max(1e-6, u1 - u0)
    v_span = max(1e-6, v1 - v0)
    uc = 0.5 * (u0 + u1)
    vc = 0.5 * (v0 + v1)

    pw = max(1e-4, float(phys_size_m[0]))
    ph = max(1e-4, float(phys_size_m[1]))
    u_per_m = u_span / pw
    v_per_m = v_span / ph

    rot = int(rot_steps) % 4
    transformed = []
    for dx, dy in pts_2d:
        if rot == 1:
            rx, ry = -dy, dx
        elif rot == 2:
            rx, ry = -dx, -dy
        elif rot == 3:
            rx, ry = dy, -dx
        else:
            rx, ry = dx, dy
        if flip_u:
            rx = -rx
        if flip_v:
            ry = -ry
        transformed.append((rx, ry))

    max_du = max((abs(rx) * u_per_m for rx, _ry in transformed), default=0.0)
    max_dv = max((abs(ry) * v_per_m for _rx, ry in transformed), default=0.0)

    clamp_scale = 1.0
    if (not allow_u_wrap) and max_du > 0.5 * u_span + 1e-6:
        clamp_scale = min(clamp_scale, (0.5 * u_span) / max_du)
    if (not allow_v_wrap) and max_dv > 0.5 * v_span + 1e-6:
        clamp_scale = min(clamp_scale, (0.5 * v_span) / max_dv)

    clamped = clamp_scale < 1.0 - 1e-5
    uvs = [
        (uc + rx * u_per_m * clamp_scale, vc + ry * v_per_m * clamp_scale)
        for rx, ry in transformed
    ]
    max_fit_diam_m = min(
        pw if not allow_u_wrap else float("inf"),
        ph if not allow_v_wrap else float("inf"),
    )
    return {
        "uvs": uvs,
        "clamped": clamped,
        "clamp_scale": clamp_scale,
        "radius_m": float(radius_m),
        "diameter_m": 2.0 * float(radius_m),
        "max_fit_diam_m": max_fit_diam_m,
    }
