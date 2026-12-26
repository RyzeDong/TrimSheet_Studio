# -*- coding: utf-8 -*-
"""
Trim Health Checker: detects 4 real production issues on assigned faces:
1. DEGENERATE_UV: zero-area UV face
2. OUT_OF_BOUNDS: UV escaped its assigned non-full-span trim rectangle
3. STRETCH_DRIFT: geometry was dragged/scaled after last sync (`synced_len_u/v` drifted > tolerance)
4. ASPECT_STRETCH: actual U vs V texel density mismatch exceeds aspect tolerance (catches 2:1 squashed/stretched panels!)
"""

import bmesh
from .transaction import metric_matrix
from ..utils.uv_compat import bound_uv, uv_channels

from ..schema.mesh_attrs import (
    ATTR_FACE_SHEET_ID,
    ATTR_FACE_REGION_ID,
    ATTR_FACE_ORIENT,
    ATTR_FACE_SYNCED_U,
    ATTR_FACE_SYNCED_V,
    get_bmesh_layers,
)
from ..schema.layout_schema import get_region_by_id, compute_padded_rect_uv
from .layout_service import resolve_layout_for_face
from .ring_topology import get_quad_frame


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


def check_object_trim_health(
    obj, layout, tolerance=0.10, uv_layer_name="", keep_uv_in_01=True, sheet_layouts=None
):
    """
    Inspect all assigned faces on `obj` and return a structured health report.
    `tolerance` is a fraction (e.g. 0.10 = 10%).
    """
    if obj is None or obj.type != "MESH":
        return {"ok": False, "error": "目标不是网格物体"}

    # Normalize tolerance defensively if passed in 0..100 percentage scale
    tol = float(tolerance)
    if tol > 1.0:
        tol = tol / 100.0
    tol = max(0.01, tol)
    # Aspect stretch allows mild intentional FIT_NEAREST closure (~18%), flags real distortion (e.g. 1.3x, 2.0x)
    aspect_tol = max(0.20, tol)

    is_edit = obj.mode == "EDIT"
    if is_edit:
        bm = bmesh.from_edit_mesh(obj.data)
    else:
        bm = bmesh.new()
        bm.from_mesh(obj.data)

    try:
        layers = get_bmesh_layers(bm)
        sheet_layer = layers.get(ATTR_FACE_SHEET_ID)
        region_layer = layers.get(ATTR_FACE_REGION_ID)
        orient_layer = layers.get(ATTR_FACE_ORIENT)
        sync_u_layer = layers.get(ATTR_FACE_SYNCED_U)
        sync_v_layer = layers.get(ATTR_FACE_SYNCED_V)

        uv_layer = bm.loops.layers.uv.get(uv_layer_name) if uv_layer_name else bm.loops.layers.uv.active

        channels = uv_channels(bm)
        fallback = uv_layer
        if uv_layer_name and uv_layer is None:
            return {
                "ok": False,
                "healthy": False,
                "error": f"缺少 UV 层 {uv_layer_name}",
                "issue_face_indices": list(range(len(bm.faces))),
            }
        if region_layer is None:
            return {
                "ok": True,
                "total_faces": len(bm.faces),
                "assigned_faces": 0,
                "density_errors": [],
                "density_advisories": [],
                "density_px_per_m": {},
                "incomplete_fit": [],
                "unassigned_faces": len(bm.faces),
                "issue_face_indices": [],
                "out_of_bounds": [],
                "degenerate_uv": [],
                "stretch_drift": [],
                "aspect_stretch": [],
                "max_aspect_ratio": 1.0,
                "healthy": True,
            }

        mw = metric_matrix(obj)
        res_w, res_h = float(layout["resolution"][0]), float(layout["resolution"][1])
        eps = 1e-3

        out_of_bounds = []
        degenerate_uv = []
        stretch_drift = []
        aspect_stretch = []
        max_aspect_ratio = 1.0
        density_errors = []
        density_advisories = []
        incomplete_fit = []
        fit_groups = {}
        zone_layer = layers.get("tss_zone")
        density = {}
        assigned = 0
        unassigned = 0

        for f_idx, f in enumerate(bm.faces):
            rid = int(f[region_layer])
            if rid <= 0:
                unassigned += 1
                continue
            assigned += 1
            sid = int(f[sheet_layer]) if sheet_layer is not None else 0
            f_lay = resolve_layout_for_face(sid, layout, sheet_layouts)
            res_w, res_h = float(f_lay["resolution"][0]), float(f_lay["resolution"][1])
            reg = get_region_by_id(f_lay, rid)
            if reg is None:
                out_of_bounds.append(f_idx)
                continue

            try:
                uv_layer = fallback if uv_layer_name else bound_uv(f, layers, channels, fallback)
            except ValueError as exc:
                return {"ok": False, "healthy": False, "error": str(exc), "issue_face_indices": [f_idx]}
            if uv_layer is None:
                degenerate_uv.append(f_idx)
                continue
            uvs = None
            if uv_layer is not None:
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
                frame = get_quad_frame(f, mw, orient)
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

                    # Check 2: Real 3D vs UV aspect-ratio distortion (catches 2:1 stretched faces immediately!)
                    if (
                        not drifted
                        and uv_layer is not None
                        and frame["len_u"] > 1e-5
                        and frame["len_v"] > 1e-5
                    ):
                        loops = list(f.loops)
                        bi = frame["base_idx"]
                        uv_bl = loops[bi][uv_layer].uv
                        uv_br = loops[(bi + 1) % 4][uv_layer].uv
                        uv_tr = loops[(bi + 2) % 4][uv_layer].uv
                        uv_tl = loops[(bi + 3) % 4][uv_layer].uv
                        uv_u_px = 0.5 * (abs(uv_br.x - uv_bl.x) + abs(uv_tr.x - uv_tl.x)) * res_w
                        uv_v_px = 0.5 * (abs(uv_tl.y - uv_bl.y) + abs(uv_tr.y - uv_br.y)) * res_h
                        td_u = uv_u_px / frame["len_u"]
                        td_v = uv_v_px / frame["len_v"]
                        target = f_lay["texel_density_px_per_m"]
                        density[f_idx] = (round(td_u, 3), round(td_v, 3))
                        off_target = max(abs(td_u / target - 1), abs(td_v / target - 1)) > tol
                        if tile_mode == "FIT_LOCKED":
                            # A welded neighbour may cut across this image. Judge coverage
                            # over the original design zone, not each fragment in isolation.
                            zone = f[zone_layer] if zone_layer is not None else 0
                            key = (sid, rid, zone or -1 - f_idx, uv_layer.name)
                            if key not in fit_groups:
                                rect = compute_padded_rect_uv(reg, f_lay["resolution"])
                                fit_groups[key] = (rect, res_w, res_h, [])
                            # Padding reduces usable pixels independently on each axis.
                            # Measure against that expected density without changing the model size.
                            x0, y0, x1, y1 = fit_groups[key][0]
                            w, h = reg["physical_size_m"]
                            td_u *= w * target / max((x1 - x0) * res_w, 1e-6)
                            td_v *= h * target / max((y1 - y0) * res_h, 1e-6)
                            off_target = max(abs(td_u / target - 1), abs(td_v / target - 1)) > tol
                            fit_groups[key][3].append((f_idx, uvs, off_target))
                        elif off_target:
                            density_errors.append(f_idx)
                        if td_u > 1e-4 and td_v > 1e-4:
                            ratio = max(td_u, td_v) / min(td_u, td_v)
                            max_aspect_ratio = max(max_aspect_ratio, ratio)
                            if (ratio - 1.0) > (tol if tile_mode == "FIT_LOCKED" else aspect_tol):
                                aspect_stretch.append(f_idx)
                        else:
                            degenerate_uv.append(f_idx)

        for (x0, y0, x1, y1), w, h, members in fit_groups.values():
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
            "density_advisories": sorted(density_advisories),
            "incomplete_fit": sorted(incomplete_fit),
            "density_errors": density_errors,
            "density_px_per_m": density,
            "total_faces": len(bm.faces),
            "assigned_faces": assigned,
            "unassigned_faces": unassigned,
            "issue_face_indices": issue_set,
            "out_of_bounds": out_of_bounds,
            "degenerate_uv": degenerate_uv,
            "stretch_drift": stretch_drift,
            "aspect_stretch": aspect_stretch,
            "max_aspect_ratio": round(max_aspect_ratio, 2),
            "healthy": (len(issue_set) == 0),
        }
    finally:
        if not is_edit:
            bm.free()
