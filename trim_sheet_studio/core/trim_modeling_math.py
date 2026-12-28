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
