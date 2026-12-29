# -*- coding: utf-8 -*-
"""
UV Mapper: maps quad and fallback non-quad faces into Trim Sheet regions with:
- Pixel padding inset on non-full-span borders
- Sub-region folding (cross-period combined phase support)
- Repeat vs Ping-Pong Mirror support
- Orientation memory (rot 0/90/180/270 + flip U/V)
- Synced physical length snapshot recording for drift/stretch detection
"""

from mathutils import Vector

from ..schema.layout_schema import compute_padded_rect_uv
from ..schema.mesh_attrs import (
    ATTR_FACE_BEVEL,
    ATTR_FACE_ORIENT,
    ATTR_FACE_REGION_ID,
    ATTR_FACE_RIM,
    ATTR_FACE_SHEET_ID,
    ATTR_FACE_FIT_MODE,
    ATTR_FACE_SYNCED_U,
    ATTR_FACE_SYNCED_V,
    FIT_MODE_TO_INT,
    decode_orient,
)
from .transaction import normal_matrix
from .ring_topology import get_quad_frame


def _map_phase_to_uv_range(p0, p1, vmin, vmax, repeat_mode="REPEAT", cycle_idx=0, flip=False):
    """Map local phase [p0, p1] (in 0..1) into [vmin, vmax], applying mirror and flip."""
    a, b = float(p0), float(p1)
    if repeat_mode == "MIRROR" and (int(cycle_idx) % 2 == 1):
        a, b = 1.0 - a, 1.0 - b
    if flip:
        a, b = 1.0 - a, 1.0 - b
    span = vmax - vmin
    return vmin + a * span, vmin + b * span


def map_quad_face_uv(
    face,
    region,
    layout,
    matrix_world,
    uv_layer,
    layers,
    u_phase=(0.0, 1.0),
    v_phase=(0.0, 1.0),
    u_cycle=0,
    v_cycle=0,
    repeat_mode="REPEAT",
    fit_mode="FIT_NEAREST",
    strip_scale_mode="KEEP_ASPECT",
    keep_uv_in_01=True,
    u_wrap_span=None,
    v_wrap_span=None,
):
    """Write exact folded/tiled/miter-projected UV coordinates onto a single quad BMFace."""
    if len(face.loops) != 4 or region is None:
        return False

    orient_layer = layers.get(ATTR_FACE_ORIENT)
    orient_mask = int(face[orient_layer]) if orient_layer is not None else 0
    _rot, flip_u, flip_v = decode_orient(orient_mask)

    frame = get_quad_frame(
        face,
        matrix_world,
        orient_mask,
        rim_layer=layers.get(ATTR_FACE_RIM),
        bevel_layer=layers.get(ATTR_FACE_BEVEL),
        sheet_layer=layers.get(ATTR_FACE_SHEET_ID),
        region_layer=layers.get(ATTR_FACE_REGION_ID),
    )
    if frame is None:
        return False

    u_min, v_min, u_max, v_max = compute_padded_rect_uv(region, layout["resolution"])
    tile_mode = region.get("tile_mode", "TILE_U")
    full_u = bool(region.get("full_span_u", False))
    full_v = bool(region.get("full_span_v", False))
    phys_w, phys_h = region.get("physical_size_m", [1.0, 1.0])
    pw = max(0.01, float(phys_w))
    ph = max(0.01, float(phys_h))

    miter = frame.get("miter")
    u_fracs = (0.0, 1.0, 1.0, 0.0)
    v_fracs = (0.0, 0.0, 1.0, 1.0)
    eff_len_u = frame["len_u"]
    eff_len_v = frame["len_v"]
    if miter and miter.get("axis") == "U":
        u_fracs = miter["u_fracs"]
        eff_len_u = miter["span_u"]
        eff_len_v = miter["perp_v"]
    elif miter and miter.get("axis") == "V":
        v_fracs = miter["v_fracs"]
        eff_len_u = miter["perp_u"]
        eff_len_v = miter["span_v"]

    if region.get("rules", {}).get("fixed_height") and fit_mode == "STRICT_CROP" and v_phase != (0.0, 1.0):
        strip_scale_mode = "STRICT_TD"

    # Texture wrap alone repeats the same direction, so mirror each cycle explicitly.
    keep_uv_in_01 = keep_uv_in_01 or repeat_mode == "MIRROR"

    # Compute U bounds across the 4 corners (exact rectangle for standard quads, exact trapezoid for miters)
    if (not keep_uv_in_01) and tile_mode in ("TILE_U", "TILE_UV") and full_u:
        if u_wrap_span is not None:
            wa, wb = float(u_wrap_span[0]), float(u_wrap_span[1])
        else:
            if strip_scale_mode == "KEEP_ASPECT" and tile_mode == "TILE_U" and not full_v and eff_len_v > 1e-5:
                u_span_cycles = (eff_len_u / eff_len_v) * (ph / pw)
            else:
                u_span_cycles = eff_len_u / pw
            wa, wb = 0.0, u_span_cycles
        if flip_u:
            wa, wb = wb, wa
        u_corners = tuple(wa + (wb - wa) * f for f in u_fracs)
    else:
        u_corners = tuple(
            _map_phase_to_uv_range(
                u_phase[0] + (u_phase[1] - u_phase[0]) * f,
                u_phase[0] + (u_phase[1] - u_phase[0]) * f,
                u_min,
                u_max,
                repeat_mode=repeat_mode,
                cycle_idx=u_cycle,
                flip=flip_u,
            )[0]
            for f in u_fracs
        )

    # Compute V bounds across the 4 corners
    if (not keep_uv_in_01) and tile_mode in ("TILE_V", "TILE_UV") and full_v:
        if v_wrap_span is not None:
            wa, wb = float(v_wrap_span[0]), float(v_wrap_span[1])
        else:
            if strip_scale_mode == "KEEP_ASPECT" and tile_mode == "TILE_V" and not full_u and eff_len_u > 1e-5:
                v_span_cycles = (eff_len_v / eff_len_u) * (pw / ph)
            else:
                v_span_cycles = eff_len_v / ph
            wa, wb = 0.0, v_span_cycles
        if flip_v:
            wa, wb = wb, wa
        v_corners = tuple(wa + (wb - wa) * f for f in v_fracs)
    else:
        v_corners = tuple(
            _map_phase_to_uv_range(
                v_phase[0] + (v_phase[1] - v_phase[0]) * f,
                v_phase[0] + (v_phase[1] - v_phase[0]) * f,
                v_min,
                v_max,
                repeat_mode=repeat_mode,
                cycle_idx=v_cycle,
                flip=flip_v,
            )[0]
            for f in v_fracs
        )

    # Assign UVs to the 4 loops ordered from base_idx: (BL, BR, TR, TL)
    base_idx = frame["base_idx"]
    loops = list(face.loops)
    for k in range(4):
        loops[(base_idx + k) % 4][uv_layer].uv = Vector((u_corners[k], v_corners[k]))

    # Record snapshot for drift/stretch detection
    if layers.get(ATTR_FACE_SYNCED_U) is not None:
        face[layers[ATTR_FACE_SYNCED_U]] = float(frame["len_u"])
    if layers.get(ATTR_FACE_SYNCED_V) is not None:
        face[layers[ATTR_FACE_SYNCED_V]] = float(frame["len_v"])
    if layers.get(ATTR_FACE_FIT_MODE) is not None:
        face[layers[ATTR_FACE_FIT_MODE]] = int(FIT_MODE_TO_INT.get(fit_mode, 1))

    return True


def map_miter_tri_face_uv(
    face,
    region,
    layout,
    matrix_world,
    uv_layer,
    layers,
    axis_u,
    axis_v,
    u_phase=(0.0, 1.0),
    v_phase=(0.0, 1.0),
    u_cycle=0,
    v_cycle=0,
    repeat_mode="REPEAT",
    fit_mode="FIT_NEAREST",
    keep_uv_in_01=True,
    u_wrap_span=None,
    v_wrap_span=None,
):
    """Write exact distortion-free projected UVs on a 3-vert miter corner cap split at the inner corner."""
    if len(face.loops) != 3 or region is None:
        return False

    orient_layer = layers.get(ATTR_FACE_ORIENT)
    orient_mask = int(face[orient_layer]) if orient_layer is not None else 0
    _rot, flip_u, flip_v = decode_orient(orient_mask)

    u_min, v_min, u_max, v_max = compute_padded_rect_uv(region, layout["resolution"])
    tile_mode = region.get("tile_mode", "TILE_U")
    full_u = bool(region.get("full_span_u", False))
    full_v = bool(region.get("full_span_v", False))
    keep_uv_in_01 = keep_uv_in_01 or repeat_mode == "MIRROR"

    linear = matrix_world.to_3x3()
    loops = list(face.loops)
    p0 = loops[0].vert.co
    pts = [linear @ (l.vert.co - p0) for l in loops]
    us = [p.dot(axis_u) for p in pts]
    vs = [p.dot(axis_v) for p in pts]
    u_lo, u_hi = min(us), max(us)
    v_lo, v_hi = min(vs), max(vs)
    du = max(1e-6, u_hi - u_lo)
    dv = max(1e-6, v_hi - v_lo)
    u_fracs = [(val - u_lo) / du for val in us]
    v_fracs = [(val - v_lo) / dv for val in vs]

    if (not keep_uv_in_01) and tile_mode in ("TILE_U", "TILE_UV") and full_u and u_wrap_span is not None:
        wa, wb = float(u_wrap_span[0]), float(u_wrap_span[1])
        if flip_u:
            wa, wb = wb, wa
        u_vals = [wa + (wb - wa) * f for f in u_fracs]
    else:
        u_vals = [
            _map_phase_to_uv_range(
                u_phase[0] + (u_phase[1] - u_phase[0]) * f,
                u_phase[0] + (u_phase[1] - u_phase[0]) * f,
                u_min,
                u_max,
                repeat_mode=repeat_mode,
                cycle_idx=u_cycle,
                flip=flip_u,
            )[0]
            for f in u_fracs
        ]

    if (not keep_uv_in_01) and tile_mode in ("TILE_V", "TILE_UV") and full_v and v_wrap_span is not None:
        wa, wb = float(v_wrap_span[0]), float(v_wrap_span[1])
        if flip_v:
            wa, wb = wb, wa
        v_vals = [wa + (wb - wa) * f for f in v_fracs]
    else:
        v_vals = [
            _map_phase_to_uv_range(
                v_phase[0] + (v_phase[1] - v_phase[0]) * f,
                v_phase[0] + (v_phase[1] - v_phase[0]) * f,
                v_min,
                v_max,
                repeat_mode=repeat_mode,
                cycle_idx=v_cycle,
                flip=flip_v,
            )[0]
            for f in v_fracs
        ]

    for loop, uu, vv in zip(loops, u_vals, v_vals):
        loop[uv_layer].uv = Vector((uu, vv))

    if layers.get(ATTR_FACE_SYNCED_U) is not None:
        face[layers[ATTR_FACE_SYNCED_U]] = float(du)
    if layers.get(ATTR_FACE_SYNCED_V) is not None:
        face[layers[ATTR_FACE_SYNCED_V]] = float(dv)
    if layers.get(ATTR_FACE_FIT_MODE) is not None:
        face[layers[ATTR_FACE_FIT_MODE]] = int(FIT_MODE_TO_INT.get(fit_mode, 1))
    return True


def map_non_quad_face_uv(face, region, layout, matrix_world, uv_layer, layers):
    """Fallback planar projection into region bounds for triangles / N-gons (no slicing)."""
    if len(face.loops) < 3 or region is None:
        return False

    orient_layer = layers.get(ATTR_FACE_ORIENT)
    orient_mask = int(face[orient_layer]) if orient_layer is not None else 0
    rot, flip_u, flip_v = decode_orient(orient_mask)

    u_min, v_min, u_max, v_max = compute_padded_rect_uv(region, layout["resolution"])
    w_pts = [matrix_world @ l.vert.co for l in face.loops]
    n_w = normal_matrix(matrix_world) @ face.normal
    if matrix_world.to_3x3().determinant() < 0.0:
        n_w = -n_w
    if n_w.length < 1e-8:
        n_w = Vector((0.0, 0.0, 1.0))
    else:
        n_w.normalize()

    world_up = Vector((0.0, 0.0, 1.0)) if abs(n_w.z) < 0.85 else Vector((0.0, 1.0, 0.0))
    ref_up = (world_up - n_w * world_up.dot(n_w)).normalized()
    ref_right = ref_up.cross(n_w).normalized()

    us = [p.dot(ref_right) for p in w_pts]
    vs = [p.dot(ref_up) for p in w_pts]
    u0, u1 = min(us), max(us)
    v0, v1 = min(vs), max(vs)
    du = max(1e-6, u1 - u0)
    dv = max(1e-6, v1 - v0)

    for loop, u_val, v_val in zip(face.loops, us, vs):
        nu = (u_val - u0) / du
        nv = (v_val - v0) / dv
        for _ in range(rot):
            nu, nv = 1.0 - nv, nu
        if flip_u:
            nu = 1.0 - nu
        if flip_v:
            nv = 1.0 - nv
        loop[uv_layer].uv = Vector((u_min + nu * (u_max - u_min), v_min + nv * (v_max - v_min)))

    if layers.get(ATTR_FACE_SYNCED_U) is not None:
        face[layers[ATTR_FACE_SYNCED_U]] = float(du)
    if layers.get(ATTR_FACE_SYNCED_V) is not None:
        face[layers[ATTR_FACE_SYNCED_V]] = float(dv)
    if layers.get(ATTR_FACE_FIT_MODE) is not None:
        face[layers[ATTR_FACE_FIT_MODE]] = int(FIT_MODE_TO_INT.get("FIT_NEAREST", 1))
    return True
