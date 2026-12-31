# -*- coding: utf-8 -*-
"""
Trim Health Checker: detects real production issues on assigned faces:
1. DEGENERATE_UV: zero-area UV face
2. OUT_OF_BOUNDS: UV escaped its assigned non-full-span trim rectangle
3. STRETCH_DRIFT: geometry was dragged/scaled after last sync (`synced_len_u/v` drifted > tolerance)
4. ASPECT_STRETCH: actual U vs V texel density mismatch exceeds aspect tolerance
5. DENSITY_ERRORS: effective pixel density deviates from target (axis-compensated for padding)
6. INCOMPLETE_FIT: FIT_LOCKED design zone does not cover its padded artwork rectangle
"""

import math

from .modeling_preflight import side_band_hint
from .transaction import bmesh_view, metric_matrix
from ..utils.uv_compat import bound_uv, uv_channels
from ..schema.mesh_attrs import (
    ATTR_EDGE_AUTOCUT,
    ATTR_FACE_BEVEL,
    BEVEL_KIND_RING,
    BEVEL_KIND_DISC,
    ATTR_FACE_RIM,
    ATTR_FACE_SHEET_ID,
    ATTR_FACE_REGION_ID,
    ATTR_FACE_ORIENT,
    ATTR_FACE_SYNCED_U,
    ATTR_FACE_SYNCED_V,
    ATTR_FACE_ZONE,
    get_bmesh_layers,
)
from ..schema.layout_schema import index_regions_by_id, compute_padded_rect_uv
from .layout_service import resolve_layout_for_face
from .ring_topology import get_quad_frame, is_adjacent_same_region_planar_bevel


def _uv_polygon_area(uvs):
    n = len(uvs)
    if n < 3:
        return 0.0
    area = 0.0
    for i in range(n):
        x1, y1 = uvs[i]
        x2, y2 = uvs[(i + 1) % n]
        area += x1 * y2 - x2 * y1
    return 0.5 * area


def _empty_error_report(error, total_faces, issue_indices):
    return {
        "ok": False,
        "healthy": False,
        "error": error,
        "total_faces": total_faces,
        "assigned_faces": 0,
        "unassigned_faces": 0,
        "density_errors": [],
        "density_advisories": [],
        "density_px_per_m": {},
        "incomplete_fit": [],
        "issue_face_indices": sorted(set(issue_indices)),
        "out_of_bounds": [],
        "degenerate_uv": [],
        "stretch_drift": [],
        "aspect_stretch": [],
        "max_aspect_ratio": 1.0,
    }


def check_object_trim_health(
    obj, layout, tolerance=0.10, uv_layer_name="", keep_uv_in_01=True, sheet_layouts=None
):
    """
    Inspect all assigned faces on `obj` and return a structured health report.
    `tolerance` is a fraction (e.g. 0.10 = 10%).
    """
    if obj is None or obj.type != "MESH":
        return {"ok": False, "healthy": False, "error": "目标不是网格物体"}

    # Normalize tolerance defensively if passed in 0..100 percentage scale
    tol = float(tolerance)
    if tol > 1.0:
        tol = tol / 100.0
    tol = max(0.01, tol)
    # Aspect stretch allows mild intentional FIT_NEAREST closure (~18%), flags real distortion
    aspect_tol = max(0.20, tol)

    with bmesh_view(obj) as (bm, _is_edit):
        layers = get_bmesh_layers(bm)
        sheet_layer = layers.get(ATTR_FACE_SHEET_ID)
        region_layer = layers.get(ATTR_FACE_REGION_ID)
        orient_layer = layers.get(ATTR_FACE_ORIENT)
        sync_u_layer = layers.get(ATTR_FACE_SYNCED_U)
        sync_v_layer = layers.get(ATTR_FACE_SYNCED_V)
        zone_layer = layers.get(ATTR_FACE_ZONE)

        fallback = bm.loops.layers.uv.get(uv_layer_name) if uv_layer_name else bm.loops.layers.uv.active
        channels = uv_channels(bm)
        total_faces = len(bm.faces)

        if uv_layer_name and fallback is None:
            return _empty_error_report(f"缺少 UV 层 {uv_layer_name}", total_faces, range(total_faces))

        if region_layer is None:
            return {
                "ok": True,
                "total_faces": total_faces,
                "assigned_faces": 0,
                "density_errors": [],
                "density_advisories": [],
                "density_px_per_m": {},
                "incomplete_fit": [],
                "unassigned_faces": total_faces,
                "issue_face_indices": [],
                "out_of_bounds": [],
                "degenerate_uv": [],
                "stretch_drift": [],
                "aspect_stretch": [],
                "max_aspect_ratio": 1.0,
                "healthy": True,
            }

        mw = metric_matrix(obj)
        eps = 1e-3

        out_of_bounds = []
        degenerate_uv = []
        stretch_drift = []
        aspect_stretch = []
        max_aspect_ratio = 1.0
        density_errors = []
        rim_layer = layers.get(ATTR_FACE_RIM)
        bevel_layer = layers.get(ATTR_FACE_BEVEL)
        autocut_layer = layers.get(ATTR_EDGE_AUTOCUT)
        rim_hints = {}
        rim_width_only = []
        density_advisories = []
        incomplete_fit = []
        fit_groups = {}
        density = {}
        missing_uv_faces = []
        missing_uv_error = ""
        assigned = 0
        unassigned = 0

        region_maps = {}
        padded_cache = {}

        for f_idx, f in enumerate(bm.faces):
            rid = int(f[region_layer])
            if rid <= 0:
                unassigned += 1
                continue
            assigned += 1
            sid = int(f[sheet_layer]) if sheet_layer is not None else 0
            f_lay = resolve_layout_for_face(sid, layout, sheet_layouts)
            res_w, res_h = float(f_lay["resolution"][0]), float(f_lay["resolution"][1])
            rmap = region_maps.get(id(f_lay))
            if rmap is None:
                rmap = index_regions_by_id(f_lay)
                region_maps[id(f_lay)] = rmap
            reg = rmap.get(rid)
            if reg is None:
                out_of_bounds.append(f_idx)
                continue

            try:
                uv_layer = fallback if uv_layer_name else bound_uv(f, layers, channels, fallback)
            except ValueError as exc:
                missing_uv_faces.append(f_idx)
                if not missing_uv_error:
                    missing_uv_error = str(exc)
                continue

            if uv_layer is None:
                degenerate_uv.append(f_idx)
                continue

            uvs = [(l[uv_layer].uv.x, l[uv_layer].uv.y) for l in f.loops]
            if abs(_uv_polygon_area(uvs)) < 1e-7:
                degenerate_uv.append(f_idx)
                continue

            u0, v0, u1, v1 = reg["rect_uv"]
            tile_mode = reg.get("tile_mode", "TILE_U")
            allow_u_wrap = (
                (not keep_uv_in_01)
                and bool(reg.get("full_span_u", False))
                and tile_mode in ("TILE_U", "TILE_UV")
            )
            allow_v_wrap = (
                (not keep_uv_in_01)
                and bool(reg.get("full_span_v", False))
                and tile_mode in ("TILE_V", "TILE_UV")
            )

            oob = False
            for ux, vy in uvs:
                if not allow_u_wrap and (ux < u0 - eps or ux > u1 + eps):
                    oob = True
                    break
                if not allow_v_wrap and (vy < v0 - eps or vy > v1 + eps):
                    oob = True
                    break
            if oob:
                out_of_bounds.append(f_idx)
                continue

            if len(f.verts) == 4:
                orient = int(f[orient_layer]) if orient_layer is not None else 0
                frame = get_quad_frame(
                    f,
                    mw,
                    orient,
                    rim_layer=rim_layer,
                    bevel_layer=bevel_layer,
                    sheet_layer=sheet_layer,
                    region_layer=region_layer,
                    autocut_layer=autocut_layer,
                )
                if frame is not None:
                    # Check 1: Snapshot stretch drift (after vertex drag)
                    drifted = False
                    if sync_u_layer is not None and sync_v_layer is not None:
                        su = float(f[sync_u_layer])
                        sv = float(f[sync_v_layer])
                        if su > 1e-4 and sv > 1e-4:
                            du_ratio = abs(frame["len_u"] - su) / su
                            dv_ratio = abs(frame["len_v"] - sv) / sv
                            if du_ratio > tol or dv_ratio > tol:
                                stretch_drift.append(f_idx)
                                drifted = True

                    pad_key = (id(f_lay), rid)
                    pad_rect = padded_cache.get(pad_key)
                    if pad_rect is None:
                        pad_rect = compute_padded_rect_uv(reg, f_lay["resolution"])
                        padded_cache[pad_key] = pad_rect
                    x0, y0, x1, y1 = pad_rect

                    # Register FIT_LOCKED fragment even if drifted so siblings are not falsely marked incomplete.
                    # Circular discs (bevel == 6) scale UV strictly by physical diameter/pixel density,
                    # so a smaller circle centered inside a 1:1 single block is not an incomplete_fit error.
                    bevel_val_pre = int(f[bevel_layer]) if bevel_layer is not None else 0
                    fit_key = None
                    if tile_mode == "FIT_LOCKED" and bevel_val_pre != BEVEL_KIND_DISC:
                        zone = f[zone_layer] if zone_layer is not None else 0
                        fit_key = (sid, rid, zone or -1 - f_idx, uv_layer.name)
                        if fit_key not in fit_groups:
                            fit_groups[fit_key] = (pad_rect, res_w, res_h, [])

                    # Check 2: Real 3D vs UV texel density & aspect-ratio distortion
                    if not drifted and frame["len_u"] > 1e-5 and frame["len_v"] > 1e-5:
                        loops = list(f.loops)
                        bi = frame["base_idx"]
                        uv_bl = loops[bi][uv_layer].uv
                        uv_br = loops[(bi + 1) % 4][uv_layer].uv
                        uv_tr = loops[(bi + 2) % 4][uv_layer].uv
                        uv_tl = loops[(bi + 3) % 4][uv_layer].uv
                        # Euclidean UV edge lengths in pixel space (invariant to 90 deg UV rotation!)
                        du_bot = math.hypot((uv_br.x - uv_bl.x) * res_w, (uv_br.y - uv_bl.y) * res_h)
                        du_top = math.hypot((uv_tr.x - uv_tl.x) * res_w, (uv_tr.y - uv_tl.y) * res_h)
                        dv_lft = math.hypot((uv_tl.x - uv_bl.x) * res_w, (uv_tl.y - uv_bl.y) * res_h)
                        dv_rgt = math.hypot((uv_tr.x - uv_br.x) * res_w, (uv_tr.y - uv_br.y) * res_h)
                        uv_u_px = 0.5 * (du_bot + du_top)
                        uv_v_px = 0.5 * (dv_lft + dv_rgt)
                        miter = frame.get("miter")
                        if miter and miter.get("axis") == "U":
                            # Perpendicular strip height in UV pixel space (invariant to 90 deg UV rot & miter angle)
                            ub_dx, ub_dy = (uv_br.x - uv_bl.x) * res_w, (uv_br.y - uv_bl.y) * res_h
                            ul_dx, ul_dy = (uv_tl.x - uv_bl.x) * res_w, (uv_tl.y - uv_bl.y) * res_h
                            ur_dx, ur_dy = (uv_tr.x - uv_br.x) * res_w, (uv_tr.y - uv_br.y) * res_h
                            ub_len = max(math.hypot(ub_dx, ub_dy), 1e-6)
                            uv_v_perp = 0.5 * (
                                abs(ub_dx * ul_dy - ub_dy * ul_dx) + abs(ub_dx * ur_dy - ub_dy * ur_dx)
                            ) / ub_len
                            td_u = uv_u_px / frame["len_u"]
                            td_v = uv_v_perp / miter["perp_v"]
                        elif miter and miter.get("axis") == "V":
                            vl_dx, vl_dy = (uv_tl.x - uv_bl.x) * res_w, (uv_tl.y - uv_bl.y) * res_h
                            vb_dx, vb_dy = (uv_br.x - uv_bl.x) * res_w, (uv_br.y - uv_bl.y) * res_h
                            vt_dx, vt_dy = (uv_tr.x - uv_tl.x) * res_w, (uv_tr.y - uv_tl.y) * res_h
                            vl_len = max(math.hypot(vl_dx, vl_dy), 1e-6)
                            uv_u_perp = 0.5 * (
                                abs(vl_dx * vb_dy - vl_dy * vb_dx) + abs(vl_dx * vt_dy - vl_dy * vt_dx)
                            ) / vl_len
                            td_u = uv_u_perp / miter["perp_u"]
                            td_v = uv_v_px / frame["len_v"]
                        else:
                            td_u = uv_u_px / frame["len_u"]
                            td_v = uv_v_px / frame["len_v"]
                        target = f_lay["texel_density_px_per_m"]
                        # Record true effective (post-padding) measured pixel density
                        density[f_idx] = (round(td_u, 3), round(td_v, 3))

                        # Compensate for intentional pixel padding on each axis before judging error
                        w_m, h_m = reg["physical_size_m"]
                        adj_td_u = td_u * (w_m * target / max((x1 - x0) * res_w, 1e-6))
                        adj_td_v = td_v * (h_m * target / max((y1 - y0) * res_h, 1e-6))
                        bevel_val = int(f[bevel_layer]) if bevel_layer is not None else 0
                        adj_planar_bevel = is_adjacent_same_region_planar_bevel(
                            f, bevel_layer, sheet_layer, region_layer, autocut_layer=autocut_layer
                        )
                        is_planar_miter_bevel = (
                            tile_mode in ("TILE_U", "TILE_V")
                            and (bevel_val in (1, 4, BEVEL_KIND_RING) or adj_planar_bevel)
                        )
                        if is_planar_miter_bevel:
                            along, across = (adj_td_u, adj_td_v) if tile_mode == "TILE_U" else (adj_td_v, adj_td_u)
                            split_bevel_ribbon = False
                            if bevel_val == 1 and autocut_layer is not None:
                                split_bevel_ribbon = any(
                                    int(ed[autocut_layer]) == 1
                                    and any(
                                        nb != f
                                        and int(nb[bevel_layer]) == 1
                                        and nb.normal.dot(f.normal) > 0.999
                                        for nb in ed.link_faces
                                    )
                                    for ed in f.edges
                                )
                            # Equal-offset 45-deg bevels widen up to sqrt(2)*W across the diagonal;
                            # longitudinally split concentric arc ribbons sit at R_in..R_out vs R_mid.
                            along_ok = (
                                (target * 0.50 <= along <= target * 1.60)
                                if split_bevel_ribbon
                                else (abs(along / target - 1.0) <= tol)
                            )
                            off_target = (
                                (not along_ok)
                                or across < target * 0.55
                                or across > target * 1.55
                            )
                        else:
                            off_target = max(abs(adj_td_u / target - 1.0), abs(adj_td_v / target - 1.0)) > tol

                        if fit_key is not None:
                            fit_groups[fit_key][3].append((f_idx, uvs, off_target))
                        elif off_target:
                            density_errors.append(f_idx)
                            if rim_layer and f[rim_layer] and tile_mode in ("TILE_U", "TILE_V"):
                                depth = frame["len_v" if tile_mode == "TILE_U" else "len_u"]
                                width = h_m if tile_mode == "TILE_U" else w_m
                                if abs(width / depth - 1) > tol:
                                    along, across = (adj_td_u, adj_td_v) if tile_mode == "TILE_U" else (adj_td_v, adj_td_u)
                                    if (abs(along / target - 1.0) <= tol
                                            and abs(across / target - width / depth) < 1e-4):
                                        rim_width_only.append(f_idx)
                                    key = (sid, rid, round(depth, 5))
                                    if key not in rim_hints:
                                        hint = side_band_hint(f_lay, key[2], tol)
                                        rim_hints[key] = f"侧壁 {key[2] * 100:g} cm，{hint}"
                            elif bevel_val == 2 and tile_mode in ("TILE_U", "TILE_V"):
                                along, across = (adj_td_u, adj_td_v) if tile_mode == "TILE_U" else (adj_td_v, adj_td_u)
                                width = h_m if tile_mode == "TILE_U" else w_m
                                if across > 1e-4 and abs(along / target - 1.0) <= tol:
                                    bevel_w = width * target / across
                                    key = ("bevel", sid, rid, round(bevel_w, 5))
                                    if key not in rim_hints:
                                        hint = side_band_hint(f_lay, key[3], tol)
                                        rim_hints[key] = f"倒角宽 {key[3] * 100:g} cm，{hint}"

                        if adj_td_u > 1e-4 and adj_td_v > 1e-4:
                            ratio = max(adj_td_u, adj_td_v) / min(adj_td_u, adj_td_v)
                            max_aspect_ratio = max(max_aspect_ratio, ratio)
                            eff_aspect_tol = 0.55 if is_planar_miter_bevel else (tol if tile_mode == "FIT_LOCKED" else aspect_tol)
                            if (ratio - 1.0) > eff_aspect_tol:
                                aspect_stretch.append(f_idx)
                        else:
                            degenerate_uv.append(f_idx)
                    elif fit_key is not None:
                        fit_groups[fit_key][3].append((f_idx, uvs, False))
            elif len(f.verts) == 3:
                loops = list(f.loops)
                p0 = mw @ loops[0].vert.co
                p1 = mw @ loops[1].vert.co
                p2 = mw @ loops[2].vert.co
                e1 = p1 - p0
                e2 = p2 - p0
                len1 = e1.length
                if len1 > 1e-6:
                    t1 = e1 / len1
                    e2_proj = e2.dot(t1)
                    len2_perp = (e2 - t1 * e2_proj).length
                    if len2_perp > 1e-6:
                        uv0 = loops[0][uv_layer].uv
                        uv1 = loops[1][uv_layer].uv
                        uv2 = loops[2][uv_layer].uv
                        dq1_x = (uv1.x - uv0.x) * res_w
                        dq1_y = (uv1.y - uv0.y) * res_h
                        dq2_x = (uv2.x - uv0.x) * res_w
                        dq2_y = (uv2.y - uv0.y) * res_h

                        du_ds = dq1_x / len1
                        dv_ds = dq1_y / len1
                        du_dt = (dq2_x - e2_proj * du_ds) / len2_perp
                        dv_dt = (dq2_y - e2_proj * dv_ds) / len2_perp

                        td_u = math.hypot(du_ds, du_dt)
                        td_v = math.hypot(dv_ds, dv_dt)
                        target = f_lay["texel_density_px_per_m"]
                        density[f_idx] = (round(td_u, 3), round(td_v, 3))

                        pad_key = (id(f_lay), rid)
                        pad_rect = padded_cache.get(pad_key)
                        if pad_rect is None:
                            pad_rect = compute_padded_rect_uv(reg, f_lay["resolution"])
                            padded_cache[pad_key] = pad_rect
                        x0, y0, x1, y1 = pad_rect
                        w_m, h_m = reg["physical_size_m"]
                        scale_u = w_m * target / max((x1 - x0) * res_w, 1e-6)
                        scale_v = h_m * target / max((y1 - y0) * res_h, 1e-6)

                        # Singular values of padding-compensated 2x2 UV Jacobian catch both scale & shear
                        a, b = du_ds * scale_u, du_dt * scale_u
                        c, d = dv_ds * scale_v, dv_dt * scale_v
                        tr = a * a + b * b + c * c + d * d
                        det = abs(a * d - b * c)
                        disc = math.sqrt(max(0.0, tr * tr - 4.0 * det * det))
                        sig_max = math.sqrt(max(0.0, 0.5 * (tr + disc)))
                        sig_min = math.sqrt(max(0.0, 0.5 * (tr - disc)))

                        adj_td_u = td_u * scale_u
                        adj_td_v = td_v * scale_v
                        off_target = max(abs(adj_td_u / target - 1.0), abs(adj_td_v / target - 1.0)) > tol

                        if tile_mode == "FIT_LOCKED":
                            zone = f[zone_layer] if zone_layer is not None else 0
                            fit_key = (sid, rid, zone or -1 - f_idx, uv_layer.name)
                            if fit_key not in fit_groups:
                                fit_groups[fit_key] = (pad_rect, res_w, res_h, [])
                            fit_groups[fit_key][3].append((f_idx, uvs, off_target))
                        elif off_target:
                            density_errors.append(f_idx)

                        if sig_min > 1e-4 and sig_max > 1e-4:
                            ratio = sig_max / sig_min
                            max_aspect_ratio = max(max_aspect_ratio, ratio)
                            if (ratio - 1.0) > (tol if tile_mode == "FIT_LOCKED" else aspect_tol):
                                aspect_stretch.append(f_idx)
                        else:
                            degenerate_uv.append(f_idx)

        if missing_uv_faces:
            return _empty_error_report(missing_uv_error, total_faces, missing_uv_faces)

        for (x0, y0, x1, y1), w, h, members in fit_groups.values():
            if not members:
                continue
            us, vs = zip(*(p for _, points, _ in members for p in points))
            area = sum(abs(_uv_polygon_area(points)) for _, points, _ in members)
            covered = (
                max(abs(min(us) - x0), abs(max(us) - x1)) * w <= 0.5
                and max(abs(min(vs) - y0), abs(max(vs) - y1)) * h <= 0.5
                and abs(area - (x1 - x0) * (y1 - y0)) * w * h <= 0.5 * ((x1 - x0) * w + (y1 - y0) * h)
            )
            for idx, _, off_target in members:
                if not covered:
                    incomplete_fit.append(idx)
                if off_target:
                    density_errors.append(idx)

        density_errors = sorted(set(density_errors))
        incomplete_fit = sorted(set(incomplete_fit))
        issue_set = sorted(
            set(out_of_bounds)
            | set(degenerate_uv)
            | set(stretch_drift)
            | set(aspect_stretch)
            | set(density_errors)
            | set(incomplete_fit)
        )
        return {
            "ok": True,
            "total_faces": total_faces,
            "assigned_faces": assigned,
            "unassigned_faces": unassigned,
            "density_errors": density_errors,
            "rim_hints": list(rim_hints.values()),
            "rim_width_only": rim_width_only,
            "density_advisories": sorted(density_advisories),
            "density_px_per_m": density,
            "incomplete_fit": incomplete_fit,
            "issue_face_indices": issue_set,
            "out_of_bounds": out_of_bounds,
            "degenerate_uv": degenerate_uv,
            "stretch_drift": stretch_drift,
            "aspect_stretch": aspect_stretch,
            "max_aspect_ratio": round(max_aspect_ratio, 3),
            "healthy": len(issue_set) == 0,
        }
