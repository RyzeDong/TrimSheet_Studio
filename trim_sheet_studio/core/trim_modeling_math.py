# -*- coding: utf-8 -*-
"""
Pure-Python parametric geometry recipes and transform helpers for Trim Sheet modeling tools.

Zero Blender (`bpy`, `bmesh`, `mathutils`) dependencies so recipes can be validated
directly in pure-Python unit tests and reused cleanly by future AI/MCP pipelines.
"""

import math

VALID_FRAME_TYPES = ("DOOR_3", "WINDOW_4")
VALID_CORNER_STYLES = ("BUTT_JOINT", "MITER_45")
VALID_PIVOT_MODES = ("BOTTOM_LEFT", "BOTTOM_CENTER")
VALID_TURN_STYLES = ("SQUARE_CORNER", "MITER_45", "FOLD_OUT")
VALID_TURN_DIRECTIONS = ("RIGHT", "LEFT")
VALID_CORNER_PLACEMENTS = ("EXTEND", "INSET")
VALID_TUBE_ROLL_AXES = ("WIDTH", "LENGTH")


def resolve_region_strip_width(region, fallback=0.25, max_width=None):
    """
    Return the natural cross-strip physical width (in meters) for a Trim region:
    - TILE_U -> physical_size_m[1] (horizontal strip height)
    - TILE_V -> physical_size_m[0] (vertical strip width)
    - TILE_UV / FIT_LOCKED -> min(width_m, height_m)
    """
    val = float(fallback)
    if isinstance(region, dict):
        phys = region.get("physical_size_m")
        if phys and len(phys) >= 2:
            w_m = max(0.01, float(phys[0]))
            h_m = max(0.01, float(phys[1]))
            mode = str(region.get("tile_mode") or "TILE_U")
            if mode == "TILE_U":
                val = h_m
            elif mode == "TILE_V":
                val = w_m
            else:
                val = min(w_m, h_m)
    val = max(0.01, val)
    if max_width is not None:
        val = min(val, max(0.01, float(max_width)))
    return round(val, 6)


def snap_angle_deg(current_deg, delta_deg, snap_step=15.0, snap_tol=1e-3):
    """
    Add `delta_deg` to `current_deg`, normalize to (-180, 180], and snap tiny
    floating-point drift back to exact multiples of `snap_step` degrees.
    """
    raw = (float(current_deg) + float(delta_deg)) % 360.0
    if raw > 180.0:
        raw -= 360.0
    if snap_step > 0.0:
        nearest = round(raw / snap_step) * snap_step
        if abs(raw - nearest) <= snap_tol:
            raw = nearest
    if abs(raw) <= snap_tol:
        return 0.0
    if abs(raw + 180.0) <= snap_tol:
        return 180.0
    return round(raw, 6)


def _orient_for_axis(axis_long, tile_mode):
    """
    Compute 90-degree rotation count (0 or 1) so the Trim strip runs lengthwise
    along `axis_long` ('H' = horizontal X, 'V' = vertical Z, 'CAP' = end cap).
    """
    if axis_long == "CAP":
        return 0
    is_v_strip = str(tile_mode or "TILE_U") == "TILE_V"
    if axis_long == "V":
        return 0 if is_v_strip else 1
    return 1 if is_v_strip else 0


def build_trim_frame_recipe(
    width_m=1.2,
    height_m=2.2,
    depth_m=0.25,
    bar_width_m=0.25,
    frame_type="DOOR_3",
    corner_style="BUTT_JOINT",
    mullion_v=0,
    mullion_h=0,
    mullion_width_m=None,
    pivot="BOTTOM_LEFT",
    tile_mode="TILE_U",
):
    """
    Generate a clean pure-quad 3D door/window frame recipe in XZ upright coordinates
    (front facing -Y, depth extending into +Y):

    Returns dict:
        verts: list[(x, y, z)]
        faces: list[(v0, v1, v2, v3)] (counter-clockwise outward normals)
        face_orients: list[int] (orient bitmask per face so Trim strips run lengthwise)
        face_roles: list[str] ('FRAME_H' | 'FRAME_V' | 'MULLION_V' | 'MULLION_H' | 'CAP')
        meta: dict of resolved dimensions & style
    """
    ft = str(frame_type or "DOOR_3").upper()
    if ft not in VALID_FRAME_TYPES:
        raise ValueError(f"不支持的框体类型: {frame_type}")
    cs = str(corner_style or "BUTT_JOINT").upper()
    if cs not in VALID_CORNER_STYLES:
        raise ValueError(f"不支持的转角样式: {corner_style}")
    pv = str(pivot or "BOTTOM_LEFT").upper()
    if pv not in VALID_PIVOT_MODES:
        raise ValueError(f"不支持的原点模式: {pivot}")

    w = max(0.10, float(width_m))
    h = max(0.10, float(height_m))
    d = max(0.01, float(depth_m))
    max_bw = min(w * 0.45, h * (0.45 if ft == "WINDOW_4" else 0.80))
    bw = max(0.01, min(float(bar_width_m), max_bw))
    mv = max(0, min(4, int(mullion_v)))
    mh = max(0, min(4, int(mullion_h)))

    ox = -0.5 * w if pv == "BOTTOM_CENTER" else 0.0
    verts = []
    faces = []
    face_orients = []
    face_roles = []
    face_surfaces = []
    face_cross_widths_m = []

    def _pt(x, y, z):
        idx = len(verts)
        verts.append((round(x + ox, 6), round(y, 6), round(z, 6)))
        return idx

    def _add_face(v_ids, axis_long, role, surface="FRONT_BACK", cross_w=None):
        faces.append(tuple(v_ids))
        face_orients.append(_orient_for_axis(axis_long, tile_mode))
        face_roles.append(role)
        face_surfaces.append(surface)
        face_cross_widths_m.append(round(float(bw if cross_w is None else cross_w), 6))

    def _add_box(x0, x1, y0, y1, z0, z1, axis_long, role):
        if x1 - x0 <= 1e-6 or y1 - y0 <= 1e-6 or z1 - z0 <= 1e-6:
            return
        v000 = _pt(x0, y0, z0)
        v100 = _pt(x1, y0, z0)
        v101 = _pt(x1, y0, z1)
        v001 = _pt(x0, y0, z1)
        v010 = _pt(x0, y1, z0)
        v110 = _pt(x1, y1, z0)
        v111 = _pt(x1, y1, z1)
        v011 = _pt(x0, y1, z1)

        bar_cross = (z1 - z0) if axis_long == "H" else (x1 - x0)
        depth_cross = y1 - y0

        # Front (-Y) and Back (+Y)
        _add_face((v000, v100, v101, v001), axis_long, role, "FRONT_BACK", bar_cross)
        _add_face((v110, v010, v011, v111), axis_long, role, "FRONT_BACK", bar_cross)
        # Top (+Z) and Bottom (-Z)
        cap_z = "CAP" if axis_long == "V" else axis_long
        role_z = "CAP" if axis_long == "V" else role
        surf_z = "END_CAP" if axis_long == "V" else "DEPTH_SIDE"
        cw_z = bar_cross if axis_long == "V" else depth_cross
        _add_face((v001, v101, v111, v011), cap_z, role_z, surf_z, cw_z)
        _add_face((v010, v110, v100, v000), cap_z, role_z, surf_z, cw_z)
        # Left (-X) and Right (+X)
        cap_x = "CAP" if axis_long == "H" else axis_long
        role_x = "CAP" if axis_long == "H" else role
        surf_x = "END_CAP" if axis_long == "H" else "DEPTH_SIDE"
        cw_x = bar_cross if axis_long == "H" else depth_cross
        _add_face((v010, v000, v001, v011), cap_x, role_x, surf_x, cw_x)
        _add_face((v100, v110, v111, v101), cap_x, role_x, surf_x, cw_x)

    z_inner_lo = bw if ft == "WINDOW_4" else 0.0
    z_inner_hi = h - bw
    x_inner_lo = bw
    x_inner_hi = w - bw

    if cs == "BUTT_JOINT":
        # Naughty-Dog style pure orthogonal rectangular bars (zero 45-degree trapezoids!)
        _add_box(0.0, w, 0.0, d, z_inner_hi, h, "H", "FRAME_H")
        if ft == "WINDOW_4":
            _add_box(0.0, w, 0.0, d, 0.0, bw, "H", "FRAME_H")
        _add_box(0.0, bw, 0.0, d, z_inner_lo, z_inner_hi, "V", "FRAME_V")
        _add_box(w - bw, w, 0.0, d, z_inner_lo, z_inner_hi, "V", "FRAME_V")
    else:
        # Watertight welded 45-degree mitered frame (front/back trapezoids + orthogonal reveals)
        of0 = _pt(0.0, 0.0, 0.0)
        of1 = _pt(w, 0.0, 0.0)
        of2 = _pt(w, 0.0, h)
        of3 = _pt(0.0, 0.0, h)

        if0 = _pt(bw, 0.0, z_inner_lo)
        if1 = _pt(w - bw, 0.0, z_inner_lo)
        if2 = _pt(w - bw, 0.0, z_inner_hi)
        if3 = _pt(bw, 0.0, z_inner_hi)

        ob0 = _pt(0.0, d, 0.0)
        ob1 = _pt(w, d, 0.0)
        ob2 = _pt(w, d, h)
        ob3 = _pt(0.0, d, h)

        ib0 = _pt(bw, d, z_inner_lo)
        ib1 = _pt(w - bw, d, z_inner_lo)
        ib2 = _pt(w - bw, d, z_inner_hi)
        ib3 = _pt(bw, d, z_inner_hi)

        # Front 45-degree miter faces (-Y)
        _add_face((of0, if0, if3, of3), "V", "FRAME_V", "FRONT_BACK", bw)
        _add_face((if3, if2, of2, of3), "H", "FRAME_H", "FRONT_BACK", bw)
        _add_face((if1, of1, of2, if2), "V", "FRAME_V", "FRONT_BACK", bw)
        if ft == "WINDOW_4":
            _add_face((of0, of1, if1, if0), "H", "FRAME_H", "FRONT_BACK", bw)

        # Back 45-degree miter faces (+Y)
        _add_face((ib0, ob0, ob3, ib3), "V", "FRAME_V", "FRONT_BACK", bw)
        _add_face((ib2, ib3, ob3, ob2), "H", "FRAME_H", "FRONT_BACK", bw)
        _add_face((ob1, ib1, ib2, ob2), "V", "FRAME_V", "FRONT_BACK", bw)
        if ft == "WINDOW_4":
            _add_face((ob1, ob0, ib0, ib1), "H", "FRAME_H", "FRONT_BACK", bw)

        # Outer side faces (-X, +Z, +X, and -Z for WINDOW_4)
        _add_face((ob0, of0, of3, ob3), "V", "FRAME_V", "DEPTH_SIDE", d)
        _add_face((of3, of2, ob2, ob3), "H", "FRAME_H", "DEPTH_SIDE", d)
        _add_face((of1, ob1, ob2, of2), "V", "FRAME_V", "DEPTH_SIDE", d)
        if ft == "WINDOW_4":
            _add_face((ob0, ob1, of1, of0), "H", "FRAME_H", "DEPTH_SIDE", d)
        else:
            # Bottom foot caps (-Z) for 3-sided U-shaped door frame
            _add_face((ob0, ib0, if0, of0), "CAP", "CAP", "END_CAP", bw)
            _add_face((ib1, ob1, of1, if1), "CAP", "CAP", "END_CAP", bw)

        # Inner opening reveal faces (+X, -Z, -X, and +Z for WINDOW_4)
        _add_face((if0, ib0, ib3, if3), "V", "FRAME_V", "DEPTH_SIDE", d)
        _add_face((ib3, ib2, if2, if3), "H", "FRAME_H", "DEPTH_SIDE", d)
        _add_face((ib1, if1, if2, ib2), "V", "FRAME_V", "DEPTH_SIDE", d)
        if ft == "WINDOW_4":
            _add_face((if0, if1, ib1, ib0), "H", "FRAME_H", "DEPTH_SIDE", d)

    # Optional orthogonal inner mullions (cleanly segmented so zero overlap / z-fighting)
    inner_w = x_inner_hi - x_inner_lo
    inner_h = z_inner_hi - z_inner_lo
    if (mv > 0 or mh > 0) and inner_w > 0.04 and inner_h > 0.04:
        max_mw_x = inner_w / (mv + 1.5) if mv > 0 else inner_w * 0.4
        max_mw_z = inner_h / (mh + 1.5) if mh > 0 else inner_h * 0.4
        raw_mw = bw if mullion_width_m is None else float(mullion_width_m)
        mw_eff = max(0.01, min(raw_mw, max_mw_x, max_mw_z))

        v_spans = []
        if mv > 0:
            step_x = inner_w / (mv + 1)
            for idx in range(1, mv + 1):
                cx = x_inner_lo + step_x * idx
                mx0, mx1 = cx - 0.5 * mw_eff, cx + 0.5 * mw_eff
                v_spans.append((mx0, mx1))
                _add_box(mx0, mx1, 0.0, d, z_inner_lo, z_inner_hi, "V", "MULLION_V")

        if mh > 0:
            # Segment horizontal transoms between vertical mullions cleanly
            x_gaps = []
            cur_x = x_inner_lo
            for vx0, vx1 in v_spans:
                if vx0 > cur_x + 1e-5:
                    x_gaps.append((cur_x, vx0))
                cur_x = max(cur_x, vx1)
            if x_inner_hi > cur_x + 1e-5:
                x_gaps.append((cur_x, x_inner_hi))

            step_z = inner_h / (mh + 1)
            for idx in range(1, mh + 1):
                cz = z_inner_lo + step_z * idx
                mz0, mz1 = cz - 0.5 * mw_eff, cz + 0.5 * mw_eff
                for gx0, gx1 in x_gaps:
                    _add_box(gx0, gx1, 0.0, d, mz0, mz1, "H", "MULLION_H")

    return {
        "verts": verts,
        "faces": faces,
        "face_orients": face_orients,
        "face_roles": face_roles,
        "face_surfaces": face_surfaces,
        "face_cross_widths_m": face_cross_widths_m,
        "meta": {
            "frame_type": ft,
            "corner_style": cs,
            "pivot": pv,
            "width_m": round(w, 6),
            "height_m": round(h, 6),
            "depth_m": round(d, 6),
            "bar_width_m": round(bw, 6),
            "mullion_v": mv,
            "mullion_h": mh,
        },
    }


def _v_add(a, b):
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _v_sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _v_scale(a, s):
    return (a[0] * s, a[1] * s, a[2] * s)


def _v_dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _v_cross(a, b):
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _v_len(a):
    return math.sqrt(_v_dot(a, a))


def _v_norm(a, label="vector"):
    ln = _v_len(a)
    if ln <= 1e-12:
        raise ValueError(f"退化几何方向（{label} 长度为零）")
    return (a[0] / ln, a[1] / ln, a[2] / ln)


def compute_strip_turn_geometry(
    p0,
    p1,
    fwd,
    normal,
    length_m=None,
    turn_direction="RIGHT",
    turn_style="SQUARE_CORNER",
    corner_placement="INSET",
    fold_angle_deg=90.0,
    include_corner=True,
):
    """
    Pure-Python 3D geometry solver for turning a Trim strip from its selected end edge `(p0, p1)`.

    Inputs are in 1:1 metric world space:
      - `p0`, `p1`: end edge endpoints (distance W = strip width)
      - `fwd`: outward unit vector along the existing strip pointing away from the strip across `(p0, p1)`
      - `normal`: outward unit face normal of the existing strip
      - `length_m`: outside length for inset squares, straight extension for other styles
        or when `include_corner` is disabled

    Returns a manifold, counter-clockwise pure-quad recipe referencing vertex list `[v_p0_c, v_p1_c, *new_verts]`:
      - `swapped`: True if `(p0, p1)` were swapped to form canonical `(p0_c, p1_c)` where `fwd x side == +normal`
      - `width_m`: end edge width W
      - `new_verts`: list[(x, y, z)] for indices 2, 3, ...
      - `faces`: list[(i0, i1, i2, i3)] in manifold outward-normal CCW order
      - `face_kinds`: list['CORNER' | 'BAR']
      - `end_edge`: (idx_a, idx_b) of the far end edge of the new turned bar (for rapid chaining)
      - `move_verts`: dict {0 or 1: new_pos} for MITER_45 vertex shifts on the end edge
      - `bar_axis_long`: unit vector along the new bar's forward direction
      - `corner_axis_long`: unit vector along the corner quad's forward direction
      - `requires_inset_cut`: bool (True when corner_placement == 'INSET' on SQUARE_CORNER)
    """
    td = str(turn_direction or "RIGHT").upper()
    if td not in VALID_TURN_DIRECTIONS:
        raise ValueError(f"不支持的转折方向: {turn_direction}")
    ts = str(turn_style or "SQUARE_CORNER").upper()
    if ts not in VALID_TURN_STYLES:
        raise ValueError(f"不支持的转折样式: {turn_style}")
    cp = str(corner_placement or "INSET").upper()
    if cp not in VALID_CORNER_PLACEMENTS:
        raise ValueError(f"不支持的拐角定位: {corner_placement}")

    p0 = (float(p0[0]), float(p0[1]), float(p0[2]))
    p1 = (float(p1[0]), float(p1[1]), float(p1[2]))
    edge_vec = _v_sub(p1, p0)
    width_m = _v_len(edge_vec)
    if width_m <= 1e-6:
        raise ValueError("选中端边长度过短，无法生成等宽转折")
    ext_len = 1.0 if length_m is None else max(0.01, float(length_m))

    side_u = _v_scale(edge_vec, 1.0 / width_m)
    norm_u = _v_norm(normal, "normal")
    # Project fwd perpendicular to side_u and norm_u so the basis is strictly orthonormal
    fwd_raw = _v_norm(fwd, "fwd")
    fwd_orth = _v_sub(fwd_raw, _v_scale(norm_u, _v_dot(fwd_raw, norm_u)))
    fwd_orth = _v_sub(fwd_orth, _v_scale(side_u, _v_dot(fwd_orth, side_u)))
    fwd_u = _v_norm(fwd_orth, "fwd")

    swapped = False
    if _v_dot(_v_cross(fwd_u, side_u), norm_u) < 0.0:
        p0, p1 = p1, p0
        side_u = _v_scale(side_u, -1.0)
        swapped = True

    # Canonical basis: fwd_u x side_u == +norm_u; edge p0 -> p1 runs along +side_u
    turn_dir = _v_scale(side_u, -1.0) if td == "RIGHT" else side_u

    if ts == "FOLD_OUT":
        ang_rad = math.radians(max(-150.0, min(150.0, float(fold_angle_deg))))
        signed_ang = ang_rad if td == "RIGHT" else -ang_rad
        fold_dir = _v_norm(
            _v_add(_v_scale(fwd_u, math.cos(signed_ang)), _v_scale(norm_u, math.sin(signed_ang))),
            "fold_dir",
        )
        q0 = _v_add(p0, _v_scale(fold_dir, ext_len))
        q1 = _v_add(p1, _v_scale(fold_dir, ext_len))
        return {
            "swapped": swapped,
            "width_m": width_m,
            "turn_style": ts,
            "turn_direction": td,
            "corner_placement": "EXTEND",
            "new_verts": [q0, q1],
            "faces": [(0, 2, 3, 1)],
            "face_kinds": ["BAR"],
            "end_edge": (2, 3),
            "move_verts": {},
            "bar_axis_long": fold_dir,
            "corner_axis_long": fwd_u,
            "requires_inset_cut": False,
        }

    if ts == "MITER_45":
        # Shift one endpoint along fwd_u to create an exact 45-degree diagonal, then extrude the turned bar
        if td == "RIGHT":
            if cp == "INSET":
                # Pull inner corner (p0) back by W along -fwd_u, keeping outer p1 fixed
                m_in = _v_add(p0, _v_scale(fwd_u, -width_m))
                m_out = p1
                move_verts = {0: m_in}
            else:
                # Push outer corner (p1) forward by W along +fwd_u, keeping inner p0 fixed
                m_in = p0
                m_out = _v_add(p1, _v_scale(fwd_u, width_m))
                move_verts = {1: m_out}
            r0 = _v_add(m_in, _v_scale(turn_dir, ext_len))
            r1 = _v_add(m_out, _v_scale(turn_dir, ext_len + width_m))
            return {
                "swapped": swapped,
                "width_m": width_m,
                "turn_style": ts,
                "turn_direction": td,
                "corner_placement": cp,
                "new_verts": [r0, r1],
                "faces": [(2, 3, 1, 0)],
                "face_kinds": ["BAR"],
                "end_edge": (2, 3),
                "move_verts": move_verts,
                "bar_axis_long": turn_dir,
                "corner_axis_long": fwd_u,
                "requires_inset_cut": False,
            }
        # td == "LEFT": outer corner is p0, inner corner is p1
        if cp == "INSET":
            m_out = p0
            m_in = _v_add(p1, _v_scale(fwd_u, -width_m))
            move_verts = {1: m_in}
        else:
            m_out = _v_add(p0, _v_scale(fwd_u, width_m))
            m_in = p1
            move_verts = {0: m_out}
        r0 = _v_add(m_out, _v_scale(turn_dir, ext_len + width_m))
        r1 = _v_add(m_in, _v_scale(turn_dir, ext_len))
        return {
            "swapped": swapped,
            "width_m": width_m,
            "turn_style": ts,
            "turn_direction": td,
            "corner_placement": cp,
            "new_verts": [r0, r1],
            "faces": [(1, 0, 2, 3)],
            "face_kinds": ["BAR"],
            "end_edge": (2, 3),
            "move_verts": move_verts,
            "bar_axis_long": turn_dir,
            "corner_axis_long": fwd_u,
            "requires_inset_cut": False,
        }

    # ts == "SQUARE_CORNER": W x W corner quad + turned equal-width bar (matches Figure 2 & Figure 4)
    if cp == "INSET":
        # The existing square occupies W along the new outside edge. Keep an
        # untouched default usable even on the common 1 m wide starter plane.
        if include_corner:
            if length_m is None:
                ext_len = max(ext_len, 2.0 * width_m)
            ext_len -= width_m
            if ext_len <= 1e-5:
                raise ValueError("外沿总长必须大于带宽，请增加长度或取消“长度包含拐角”")
        c1 = p0 if td == "RIGHT" else p1
        c0 = _v_add(c1, _v_scale(fwd_u, -width_m))
        offset = _v_scale(turn_dir, ext_len)
        return {
            "swapped": swapped,
            "width_m": width_m,
            "turn_style": ts,
            "turn_direction": td,
            "corner_placement": cp,
            "straight_m": ext_len,
            "new_verts": [_v_add(c0, offset), _v_add(c1, offset)],
            "faces": [(2, 3, 1, 0) if td == "RIGHT" else (0, 1, 3, 2)],
            "face_kinds": ["BAR"],
            "end_edge": (2, 3),
            "move_verts": {},
            "bar_axis_long": turn_dir,
            "corner_axis_long": fwd_u,
            "requires_inset_cut": True,
            "inset_edge_points": (c0, c1),
        }

    # Default: SQUARE_CORNER + EXTEND
    q0 = _v_add(p0, _v_scale(fwd_u, width_m))
    q1 = _v_add(p1, _v_scale(fwd_u, width_m))
    if td == "RIGHT":
        r0 = _v_add(p0, _v_scale(turn_dir, ext_len))
        r1 = _v_add(q0, _v_scale(turn_dir, ext_len))
        return {
            "swapped": swapped,
            "width_m": width_m,
            "turn_style": ts,
            "turn_direction": td,
            "corner_placement": cp,
            "new_verts": [q0, q1, r0, r1],
            "faces": [(0, 2, 3, 1), (4, 5, 2, 0)],
            "face_kinds": ["CORNER", "BAR"],
            "end_edge": (4, 5),
            "move_verts": {},
            "bar_axis_long": turn_dir,
            "corner_axis_long": fwd_u,
            "requires_inset_cut": False,
        }
    r0 = _v_add(p1, _v_scale(turn_dir, ext_len))
    r1 = _v_add(q1, _v_scale(turn_dir, ext_len))
    return {
        "swapped": swapped,
        "width_m": width_m,
        "turn_style": ts,
        "turn_direction": td,
        "corner_placement": cp,
        "new_verts": [q0, q1, r0, r1],
        "faces": [(0, 2, 3, 1), (1, 3, 5, 4)],
        "face_kinds": ["CORNER", "BAR"],
        "end_edge": (4, 5),
        "move_verts": {},
        "bar_axis_long": turn_dir,
        "corner_axis_long": fwd_u,
        "requires_inset_cut": False,
    }


def compute_tube_radius(wrap_width_m, segments=12, circumference_repeats=1.0):
    """
    Compute the exact polygon-chord radius R so that N flat facets around the cylinder
    have total polygon perimeter equal to `wrap_width_m * circumference_repeats`.
    Guarantees 100% exact 1:1 texel density even on low-poly 6-sided / 8-sided pipes.
    """
    n = max(6, min(64, int(segments)))
    w = max(1e-4, float(wrap_width_m))
    k = max(0.25, float(circumference_repeats))
    circ = w * k
    chord = circ / float(n)
    radius = chord / (2.0 * math.sin(math.pi / float(n)))
    return radius, chord, circ


def compute_strip_to_tube_geometry(
    origin,
    axis_len,
    axis_wrap,
    axial_positions,
    wrap_width_m,
    segments=12,
    circumference_repeats=1.0,
    invert_normals=False,
    cap_ends=False,
):
    """
    Pure-Python geometry solver that rolls a flat strip (single or multi-segment along `axis_len`)
    into a closed, welded, exact-texel-density cylinder/tube centered on the strip's centerline.

    Returns dict with:
      - `verts`: list[(x, y, z)] (len(stations) * segments)
      - `barrel_faces`: list[(v0, v1, v2, v3)] (CCW radially outward unless invert_normals=True)
      - `cap_faces`: list[tuple[int, ...]] (empty unless cap_ends=True)
      - `seam_edge_vert_pairs`: list[(v_a, v_b)] along ring index 0
      - `radius_m`, `chord_width_m`, `circumference_m`, `axial_length_m`, `segments`
      - `axis_len`, `e1`, `e2` (orthonormal basis where e1 x e2 == +axis_len)
    """
    n = max(6, min(64, int(segments)))
    stations = sorted(float(s) for s in axial_positions)
    if len(stations) < 2 or (stations[-1] - stations[0]) <= 1e-6:
        raise ValueError("条带轴向长度过短，无法卷成圆管")

    ox, oy, oz = float(origin[0]), float(origin[1]), float(origin[2])
    orig = (ox, oy, oz)
    ax_u = _v_norm(axis_len, "axis_len")
    wrap_raw = _v_norm(axis_wrap, "axis_wrap")
    e1_raw = _v_sub(wrap_raw, _v_scale(ax_u, _v_dot(wrap_raw, ax_u)))
    e1 = _v_norm(e1_raw, "axis_wrap")
    e2 = _v_norm(_v_cross(ax_u, e1), "e2")

    radius, chord, circ = compute_tube_radius(wrap_width_m, segments=n, circumference_repeats=circumference_repeats)

    verts = []
    for s in stations:
        center = _v_add(orig, _v_scale(ax_u, s))
        for i in range(n):
            theta = (2.0 * math.pi * i) / float(n)
            offset = _v_add(_v_scale(e1, radius * math.cos(theta)), _v_scale(e2, radius * math.sin(theta)))
            verts.append(_v_add(center, offset))

    barrel_faces = []
    seam_edge_vert_pairs = []
    m = len(stations)
    for k in range(m - 1):
        base0 = k * n
        base1 = (k + 1) * n
        seam_edge_vert_pairs.append((base0, base1))
        for i in range(n):
            j = (i + 1) % n
            v00 = base0 + i
            v01 = base0 + j
            v10 = base1 + i
            v11 = base1 + j
            if invert_normals:
                barrel_faces.append((v00, v10, v11, v01))
            else:
                barrel_faces.append((v00, v01, v11, v10))

    cap_faces = []
    if cap_ends:
        start_ring = list(range(n - 1, -1, -1))
        end_ring = list(range((m - 1) * n, m * n))
        if invert_normals:
            start_ring = list(reversed(start_ring))
            end_ring = list(reversed(end_ring))
        cap_faces.append(tuple(start_ring))
        cap_faces.append(tuple(end_ring))

    return {
        "verts": verts,
        "barrel_faces": barrel_faces,
        "cap_faces": cap_faces,
        "seam_edge_vert_pairs": seam_edge_vert_pairs,
        "radius_m": radius,
        "chord_width_m": chord,
        "circumference_m": circ,
        "axial_length_m": stations[-1] - stations[0],
        "segments": n,
        "stations": m,
        "axis_len": ax_u,
        "e1": e1,
        "e2": e2,
    }


def classify_boundary_loops_2d(loops_2d):
    """
    Classify planar boundary vertex loops of a single connected face island into
    'OUTER' (the largest enclosed area loop) and 'INNER' (interior hole loops).

    Each item in `loops_2d` is a list of `(x, y)` tuples in loop traversal order.
    Returns list of dicts `{"role": "OUTER" | "INNER", "area": float, "signed_area": float}`
    aligned 1:1 with `loops_2d`.
    """
    if not loops_2d:
        return []
    stats = []
    for pts in loops_2d:
        n = len(pts)
        signed = 0.0
        if n >= 3:
            for i in range(n):
                x0, y0 = float(pts[i][0]), float(pts[i][1])
                x1, y1 = float(pts[(i + 1) % n][0]), float(pts[(i + 1) % n][1])
                signed += x0 * y1 - x1 * y0
            signed *= 0.5
        stats.append({"role": "INNER", "area": abs(signed), "signed_area": signed})
    outer_idx = max(range(len(stats)), key=lambda idx: stats[idx]["area"])
    stats[outer_idx]["role"] = "OUTER"
    return stats


VALID_PATH_ALIGNS = ("CENTER", "LEFT", "RIGHT")


def _rotate_vec_around_axis(vec, axis, cos_a, sin_a):
    """Rodrigues rotation of `vec` around unit `axis` by angle `(cos_a, sin_a)`."""
    k_dot_v = _v_dot(axis, vec)
    k_cross_v = _v_cross(axis, vec)
    return _v_add(
        _v_add(_v_scale(vec, cos_a), _v_scale(k_cross_v, sin_a)),
        _v_scale(axis, k_dot_v * (1.0 - cos_a)),
    )


def compute_path_strip_geometry(
    points,
    width_m=0.25,
    *,
    closed=False,
    ref_normal=None,
    align="CENTER",
    flip_normal=False,
    miter_limit=2.5,
):
    """
    Pure-Python geometry solver that sweeps an equal-width pure-quad Trim strip along an
    open polyline or closed 2D/3D path (arches, S-curves, cornices, edge loops).

    Uses Newell plane detection for planar paths and Rotation-Minimizing (Parallel Transport)
    frames for 3D space curves so S-curves never suffer Frenet twist flips.
    """
    al = str(align or "CENTER").upper()
    if al not in VALID_PATH_ALIGNS:
        raise ValueError(f"不支持的路径对齐方式: {align}")
    w = float(width_m)
    if w <= 1e-4:
        raise ValueError("条带宽度必须大于 0")
    mlim = max(1.0, float(miter_limit))

    # Deduplicate consecutive coincident points
    pts = []
    for raw in points or ():
        p = (float(raw[0]), float(raw[1]), float(raw[2]))
        if not pts or _v_len(_v_sub(p, pts[-1])) > 1e-6:
            pts.append(p)
    if closed and len(pts) > 1 and _v_len(_v_sub(pts[-1], pts[0])) <= 1e-6:
        pts.pop()
    min_pts = 3 if closed else 2
    if len(pts) < min_pts:
        raise ValueError("路径有效顶点数不足，无法生成条带")

    m = len(pts)
    seg_count = m if closed else (m - 1)
    seg_dirs = []
    seg_lens = []
    for i in range(seg_count):
        j = (i + 1) % m
        dv = _v_sub(pts[j], pts[i])
        ln = _v_len(dv)
        if ln <= 1e-6:
            raise ValueError("路径包含零长度线段，无法生成条带")
        seg_lens.append(ln)
        seg_dirs.append(_v_scale(dv, 1.0 / ln))
    total_len = sum(seg_lens)

    # Detect best-fit plane normal via Newell / cross products
    plane_n = None
    if ref_normal is not None:
        rn = (float(ref_normal[0]), float(ref_normal[1]), float(ref_normal[2]))
        if _v_len(rn) > 1e-8:
            plane_n = _v_norm(rn, "ref_normal")

    newell = (0.0, 0.0, 0.0)
    if m >= 3:
        nx = ny = nz = 0.0
        for i in range(m):
            a = pts[i]
            b = pts[(i + 1) % m]
            nx += (a[1] - b[1]) * (a[2] + b[2])
            ny += (a[2] - b[2]) * (a[0] + b[0])
            nz += (a[0] - b[0]) * (a[1] + b[1])
        if _v_len((nx, ny, nz)) > 1e-8:
            newell = _v_norm((nx, ny, nz), "newell")
        else:
            # Open 2-segment / near-collinear curve fallback
            p0 = pts[0]
            for i in range(1, m - 1):
                c = _v_cross(_v_sub(pts[i], p0), _v_sub(pts[i + 1], pts[i]))
                if _v_len(c) > 1e-8:
                    newell = _v_norm(c, "plane")
                    break

    is_planar = False
    cand_n = None
    if _v_len(newell) > 0.5:
        cand_n = newell
    elif plane_n is not None:
        cand_n = plane_n
    if cand_n is not None:
        p0 = pts[0]
        tol = max(1e-3, 1e-3 * total_len)
        max_dev = max(abs(_v_dot(_v_sub(p, p0), cand_n)) for p in pts)
        if max_dev <= tol:
            is_planar = True
            if plane_n is not None and abs(_v_dot(plane_n, cand_n)) > 0.9:
                cand_n = plane_n if _v_dot(plane_n, cand_n) >= 0.0 else _v_scale(plane_n, -1.0)
            plane_n = cand_n

    # Build per-segment unit normals using constant plane normal or Parallel Transport (RMF)
    seg_normals = []
    if is_planar and plane_n is not None:
        # Ensure normal is strictly perpendicular to every segment
        for t in seg_dirs:
            n_orth = _v_sub(plane_n, _v_scale(t, _v_dot(plane_n, t)))
            seg_normals.append(_v_norm(n_orth, "seg_normal") if _v_len(n_orth) > 1e-6 else plane_n)
    else:
        t0 = seg_dirs[0]
        seed_n = plane_n
        if seed_n is None or abs(_v_dot(seed_n, t0)) > 0.98:
            seed_n = (0.0, 0.0, 1.0) if abs(t0[2]) < 0.9 else (0.0, 1.0, 0.0)
        n0 = _v_sub(seed_n, _v_scale(t0, _v_dot(seed_n, t0)))
        cur_n = _v_norm(n0, "init_normal")
        seg_normals.append(cur_n)
        for i in range(1, seg_count):
            t_prev = seg_dirs[i - 1]
            t_cur = seg_dirs[i]
            axis = _v_cross(t_prev, t_cur)
            sin_a = _v_len(axis)
            cos_a = max(-1.0, min(1.0, _v_dot(t_prev, t_cur)))
            if sin_a > 1e-7:
                ax_u = _v_scale(axis, 1.0 / sin_a)
                cur_n = _rotate_vec_around_axis(cur_n, ax_u, cos_a, sin_a)
            elif cos_a < -0.999:
                cur_n = _v_scale(cur_n, -1.0)
            # Re-orthogonalize against t_cur to prevent drift
            cur_n = _v_sub(cur_n, _v_scale(t_cur, _v_dot(cur_n, t_cur)))
            cur_n = _v_norm(cur_n, "transport_normal")
            seg_normals.append(cur_n)

    # Transverse left vector per segment: side = N x T (so T x side == +N for CCW quads)
    seg_sides = [_v_norm(_v_cross(n, t), "side") for n, t in zip(seg_normals, seg_dirs)]

    if al == "CENTER":
        d_right, d_left = -0.5 * w, 0.5 * w
    elif al == "LEFT":
        d_right, d_left = 0.0, w
    else:
        d_right, d_left = -w, 0.0

    verts = []
    for i in range(m):
        if not closed and i == 0:
            side_v = seg_sides[0]
            scale = 1.0
        elif not closed and i == m - 1:
            side_v = seg_sides[-1]
            scale = 1.0
        else:
            s_prev = seg_sides[(i - 1) % seg_count]
            s_next = seg_sides[i % seg_count]
            bis = _v_add(s_prev, s_next)
            blen = _v_len(bis)
            if blen <= 1e-6:
                side_v = s_next
                scale = 1.0
            else:
                side_v = _v_scale(bis, 1.0 / blen)
                cos_half = max(1.0 / mlim, abs(_v_dot(side_v, s_next)))
                scale = min(mlim, 1.0 / cos_half)
        p = pts[i]
        v_r = _v_add(p, _v_scale(side_v, d_right * scale))
        v_l = _v_add(p, _v_scale(side_v, d_left * scale))
        verts.append(v_r)
        verts.append(v_l)

    faces = []
    for i in range(seg_count):
        j = (i + 1) % m
        vr0, vl0 = 2 * i, 2 * i + 1
        vr1, vl1 = 2 * j, 2 * j + 1
        if flip_normal:
            faces.append((vr0, vl0, vl1, vr1))
        else:
            faces.append((vr0, vr1, vl1, vl0))

    return {
        "verts": verts,
        "faces": faces,
        "segment_lengths": seg_lens,
        "total_length_m": total_len,
        "strip_width_m": w,
        "is_closed": bool(closed),
        "is_planar": bool(is_planar),
    }


def resolve_concentric_inner_radius(offset, offset_type, sweep_rad, max_r_in, clamp_overlap=True):
    """
    Convert user bevel parameters (`offset`, `offset_type`) into an inner concentric arc radius `r_in` (meters).
    Supports OFFSET, WIDTH (inner chord), DEPTH (apex-to-arc depth), and PERCENT (of `max_r_in`).
    Returns `(r_in, clamped)`.
    """
    off = max(0.0, float(offset))
    sweep = max(0.05, min(math.pi - 0.05, float(sweep_rad)))
    phi = 0.5 * (math.pi - sweep)
    otype = str(offset_type or "OFFSET").upper()
    if otype == "WIDTH":
        r_in = off / max(1e-6, 2.0 * math.sin(0.5 * sweep))
    elif otype == "DEPTH":
        denom = max(1e-6, (1.0 / max(1e-6, math.sin(phi))) - 1.0)
        r_in = off / denom
    elif otype == "PERCENT":
        pct = max(0.001, min(0.99, off / 100.0))
        r_in = pct * max(0.0, float(max_r_in))
    else:
        r_in = off

    clamped = False
    if clamp_overlap and max_r_in is not None and r_in > float(max_r_in):
        r_in = max(0.0, float(max_r_in))
        clamped = True
    return r_in, clamped


def compute_concentric_arc_stations(
    p_in,
    u_a,
    u_b,
    strip_width_m,
    r_in,
    segments=3,
    profile=0.5,
    strip_width_b_m=None,
):
    """
    Pure-Python 3D solver for a concentric corner arc connecting two straight strips
    (equal-width or unequal-width when adjacent bars use different Trim regions)
    leaving inner corner apex `p_in` along outgoing unit tangents `u_a` and `u_b`.

    Guarantees:
    - Exact 90-degree perpendicular start & end tangent cross-sections on BOTH bars (`(P_out - P_in) . u = 0`)
    - Exact constant strip width `|P_out(k) - P_in(k)| == strip_width_m` when `w_a == w_b`, or smooth C1
      cosine transition from `w_a` to `w_b` (zero kink at both tangent joints) when `w_a != w_b`
    - Exact concentric circular arc at `profile == 0.5` for arbitrary turn angles `sweep in (15 deg, 165 deg)`
    - Smooth superellipse profile support (`profile in [0.0, 1.0]`) preserving 90-deg ends.
    """
    w_a = float(strip_width_m)
    w_b = float(strip_width_b_m) if strip_width_b_m is not None else w_a
    rad = float(r_in)
    n = max(1, min(64, int(segments)))
    prof = max(0.0, min(1.0, float(profile)))
    if w_a <= 1e-6 or w_b <= 1e-6:
        raise ValueError("strip_width_m must be positive")
    if rad <= 1e-6:
        raise ValueError("r_in must be positive")
    equal_w = abs(w_a - w_b) <= 1e-6
    w_max = max(w_a, w_b)

    pa = (float(p_in[0]), float(p_in[1]), float(p_in[2]))
    ua = _v_norm(u_a, "u_a")
    ub = _v_norm(u_b, "u_b")

    bis_raw = _v_add(ua, ub)
    if _v_len(bis_raw) < 1e-6:
        raise ValueError("u_a and u_b are collinear")
    bis = _v_norm(bis_raw, "bis")

    cos_phi = max(-1.0, min(1.0, _v_dot(ua, bis)))
    if cos_phi <= 0.12 or cos_phi >= 0.99:
        raise ValueError("Corner angle out of supported range")
    sin_phi = math.sqrt(max(1e-12, 1.0 - cos_phi * cos_phi))
    cot_phi = cos_phi / sin_phi
    phi = math.acos(cos_phi)
    sweep = math.pi - 2.0 * phi
    sin_sweep = math.sin(sweep)
    if abs(sin_sweep) < 1e-6:
        raise ValueError("Degenerate corner sweep angle")

    # Exact outward radial unit vectors perpendicular to bar A (r0) and bar B (r1)
    r0 = _v_norm(_v_sub(_v_scale(ua, cos_phi), bis), "r0")
    r1 = _v_norm(_v_sub(_v_scale(ub, cos_phi), bis), "r1")
    center = _v_add(pa, _v_scale(bis, rad / sin_phi))

    t_in = rad * cot_phi
    t_out = (rad + w_max) * cot_phi
    a_in = _v_add(center, _v_scale(r0, rad))
    b_in = _v_add(center, _v_scale(r1, rad))

    def _width_at(t):
        if equal_w:
            return w_a
        s = 0.5 * (1.0 - math.cos(math.pi * t))
        return w_a + (w_b - w_a) * s

    inner_pts = []
    outer_pts = []

    if abs(prof - 0.5) < 1e-4 or n == 1:
        for k in range(n + 1):
            t = float(k) / float(n)
            if k == 0:
                rk = r0
            elif k == n:
                rk = r1
            else:
                c0 = math.sin((1.0 - t) * sweep) / sin_sweep
                c1 = math.sin(t * sweep) / sin_sweep
                rk = _v_norm(_v_add(_v_scale(r0, c0), _v_scale(r1, c1)), "rk")
            wk = _width_at(t)
            inner_pts.append(_v_add(center, _v_scale(rk, rad)))
            outer_pts.append(_v_add(center, _v_scale(rk, rad + wk)))
    else:
        # Smooth superellipse on the tangent parallelogram (a_in, pa, b_in) preserving exact 90-deg end tangents
        half_sqrt2 = 0.7071067811865476
        if prof <= 0.25:
            m = 0.05 + (prof / 0.25) * 0.45
        elif prof <= 0.50:
            m = 0.50 + ((prof - 0.25) / 0.25) * (half_sqrt2 - 0.50)
        else:
            m = half_sqrt2 + ((prof - 0.50) / 0.50) * (0.98 - half_sqrt2)
        p_exp = -math.log(2.0) / math.log(max(0.02, min(0.99, m)))
        exp_inv = 2.0 / max(1e-4, p_exp)

        origin_p = _v_sub(_v_add(a_in, b_in), pa)
        va_axis = _v_sub(a_in, origin_p)
        vb_axis = _v_sub(b_in, origin_p)
        for k in range(n + 1):
            if k == 0:
                inner_pts.append(a_in)
            elif k == n:
                inner_pts.append(b_in)
            else:
                ang = (0.5 * math.pi) * (float(k) / float(n))
                cx = math.cos(ang) ** exp_inv
                sy = math.sin(ang) ** exp_inv
                pt = _v_add(origin_p, _v_add(_v_scale(va_axis, cx), _v_scale(vb_axis, sy)))
                inner_pts.append(pt)

        n_plane = _v_norm(_v_cross(r0, r1), "n_plane")
        out_ref = _v_scale(bis, -1.0)
        for k in range(n + 1):
            t = float(k) / float(n)
            if k == 0:
                nk = r0
            elif k == n:
                nk = r1
            else:
                tang = _v_sub(inner_pts[k + 1], inner_pts[k - 1])
                if _v_len(tang) < 1e-8:
                    nk = out_ref
                else:
                    nk = _v_norm(_v_cross(_v_norm(tang, "tang"), n_plane), "nk")
                    if _v_dot(nk, out_ref) < 0.0:
                        nk = _v_scale(nk, -1.0)
            outer_pts.append(_v_add(inner_pts[k], _v_scale(nk, _width_at(t))))

    return {
        "inner_pts": inner_pts,
        "outer_pts": outer_pts,
        "center": center,
        "r_in": rad,
        "r_out": rad + w_max,
        "strip_width_m": 0.5 * (w_a + w_b),
        "strip_width_a_m": w_a,
        "strip_width_b_m": w_b,
        "sweep_rad": sweep,
        "t_in": t_in,
        "t_out": t_out,
        "stretch_ratio": (rad + w_max) / max(1e-6, rad),
    }
