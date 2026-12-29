# -*- coding: utf-8 -*-
"""
Spatial World-Space Phase Continuation & Persistent UV Phase Nudge (0.7.10).

Bridges broken/jagged cutouts, doorways, or disconnected multi-object trim segments by
projecting target faces onto a reference face's world-space texture phase field so motifs
(rivets, carvings, bricks, moldings) keep exact rhythmic spacing across missing gaps.
Supports rectangles, angled miters, jagged N-gon/triangle cutouts, REPEAT/MIRROR parity,
and persistent U/V phase nudging that survives subsequent '更新模型与UV' syncs.
"""

from contextlib import ExitStack
import math
from mathutils import Vector

from ..schema.layout_schema import compute_padded_rect_uv, get_region_by_id
from ..schema.mesh_attrs import (
    ATTR_EDGE_AUTOCUT,
    ATTR_FACE_BEVEL,
    ATTR_FACE_ORIENT,
    ATTR_FACE_PHASE_MODE,
    ATTR_FACE_PHASE_U,
    ATTR_FACE_PHASE_V,
    ATTR_FACE_REGION_ID,
    ATTR_FACE_RIM,
    ATTR_FACE_SHEET_ID,
    ATTR_FACE_UV,
    ATTR_FACE_ZONE,
    decode_orient,
    encode_orient,
    ensure_bmesh_layers,
)
from ..utils.uv_compat import bound_uv, channel_id, ensure_bmesh_uv_layer, uv_channels
from .layout_service import (
    build_sheet_layout_map,
    ensure_trim_material_for_image,
    find_image_by_sheet_id,
    resolve_layout_for_face,
)
from .period_math import (
    compute_spatial_phase_projection,
    get_face_cut_period,
    solve_linear_phase_from_samples,
    wrap_phase_cycles,
)
from .quad_slicer import (
    _expand_via_autocuts,
    dissolve_autocut_edges_in_bm,
    resolve_target_faces,
    stage_sync,
)
from .ring_topology import get_quad_frame
from .transaction import bmesh_view, commit_group, draft, material_slot, metric_matrix
from .uv_mapper import compute_polygon_planar_axes


def _face_world_frame_axes(face, mw, layers):
    """Return `(origin_w, axis_u, axis_v, normal, u_bounds, v_bounds)` in metric world space."""
    orient_mask = int(face[layers[ATTR_FACE_ORIENT]])
    if len(face.verts) == 4:
        fr = get_quad_frame(
            face,
            mw,
            orient_mask,
            rim_layer=layers[ATTR_FACE_RIM],
            bevel_layer=layers[ATTR_FACE_BEVEL],
            sheet_layer=layers[ATTR_FACE_SHEET_ID],
            region_layer=layers[ATTR_FACE_REGION_ID],
        )
        if fr is not None:
            v_bl, v_br, v_tr, v_tl = fr["corners"]
            p_bl = mw @ v_bl.co
            p_br = mw @ v_br.co
            p_tr = mw @ v_tr.co
            p_tl = mw @ v_tl.co
            miter = fr.get("miter")
            if miter is not None:
                axis_u = miter["axis_u"].normalized()
                axis_v = miter["axis_v"].normalized()
                n_w = axis_u.cross(axis_v)
                n_w = n_w.normalized() if n_w.length > 1e-8 else Vector((0.0, 0.0, 1.0))
            else:
                du = (p_br - p_bl) + (p_tr - p_tl)
                dv = (p_tl - p_bl) + (p_tr - p_br)
                if du.length > 1e-8 and dv.length > 1e-8:
                    axis_u = du.normalized()
                    dv_orth = dv - axis_u * dv.dot(axis_u)
                    axis_v = dv_orth.normalized() if dv_orth.length > 1e-8 else dv.normalized()
                    n_w = axis_u.cross(axis_v)
                    n_w = n_w.normalized() if n_w.length > 1e-8 else Vector((0.0, 0.0, 1.0))
                else:
                    axes = compute_polygon_planar_axes(face, mw, orient_mask)
                    if axes is None:
                        return None
                    axis_u, axis_v, n_w = axes
            origin_w = p_bl.copy()
            w_pts = [mw @ l.vert.co for l in face.loops]
            us = [(p - origin_w).dot(axis_u) for p in w_pts]
            vs = [(p - origin_w).dot(axis_v) for p in w_pts]
            return origin_w, axis_u, axis_v, n_w, (min(us), max(us)), (min(vs), max(vs))

    axes = compute_polygon_planar_axes(face, mw, orient_mask)
    if axes is None:
        return None
    axis_u, axis_v, n_w = axes
    w_pts = [mw @ l.vert.co for l in face.loops]
    origin_w = w_pts[0].copy()
    us = [(p - origin_w).dot(axis_u) for p in w_pts]
    vs = [(p - origin_w).dot(axis_v) for p in w_pts]
    return origin_w, axis_u, axis_v, n_w, (min(us), max(us)), (min(vs), max(vs))


def extract_face_spatial_ref(
    face,
    mw,
    layout,
    sheets,
    layers,
    uv_layer,
    *,
    strip_scale_mode="KEEP_ASPECT",
    repeat_mode="REPEAT",
):
    """
    Extract a world-space texture phase reference from `face` (quad, miter, or N-gon).
    Prefers fitting exact world-to-UV slope & offset directly from the face's live UV
    coordinates so sliced/nudged/flipped/mirrored reference strips bridge seamlessly.
    """
    sheet_layer = layers[ATTR_FACE_SHEET_ID]
    region_layer = layers[ATTR_FACE_REGION_ID]
    orient_layer = layers[ATTR_FACE_ORIENT]
    phase_u_layer = layers[ATTR_FACE_PHASE_U]
    phase_v_layer = layers[ATTR_FACE_PHASE_V]

    rid = int(face[region_layer])
    if rid <= 0:
        raise ValueError("参考面尚未分配 Trim 区块")
    sid = int(face[sheet_layer])
    lay = resolve_layout_for_face(sid, layout, sheets)
    reg = get_region_by_id(lay, rid)
    if reg is None:
        raise ValueError(f"参考面区块 #{rid} 不存在")
    tile_mode = reg.get("tile_mode", "TILE_U")
    if tile_mode == "FIT_LOCKED":
        raise ValueError("单块整图（FIT_LOCKED）不支持跨缺口周期续接，请对平铺区块使用")

    frame_info = _face_world_frame_axes(face, mw, layers)
    if frame_info is None:
        raise ValueError("无法提取参考面的有效平面坐标系")
    origin_w, axis_u, axis_v, n_w, u_bounds, v_bounds = frame_info

    phys_w = max(1e-6, float(reg["physical_size_m"][0]))
    phys_h = max(1e-6, float(reg["physical_size_m"][1]))
    span_u_m = max(1e-6, u_bounds[1] - u_bounds[0])
    span_v_m = max(1e-6, v_bounds[1] - v_bounds[0])

    rules = reg.get("rules", {}) or {}
    eff_repeat = rules.get("repeat", repeat_mode)
    orient_mask = int(face[orient_layer])
    _rot, flip_u, flip_v = decode_orient(orient_mask)

    fallback_pu = get_face_cut_period(reg, "U", True, strip_scale_mode, span_u_m, span_v_m) or phys_w
    fallback_pv = get_face_cut_period(reg, "V", True, strip_scale_mode, span_u_m, span_v_m) or phys_h

    period_u = fallback_pu
    period_v = fallback_pv
    ref_phase_u = float(face[phase_u_layer]) - u_bounds[0] / period_u
    ref_phase_v = float(face[phase_v_layer]) - v_bounds[0] / period_v

    u_min, v_min, u_max, v_max = compute_padded_rect_uv(reg, lay["resolution"])
    u_span_uv = max(1e-8, u_max - u_min)
    v_span_uv = max(1e-8, v_max - v_min)
    full_u = bool(reg.get("full_span_u", False))
    full_v = bool(reg.get("full_span_v", False))

    if uv_layer is not None and len(face.loops) >= 3:
        loops = list(face.loops)
        pts_2d = [
            (((mw @ l.vert.co) - origin_w).dot(axis_u), ((mw @ l.vert.co) - origin_w).dot(axis_v))
            for l in loops
        ]
        raw_us = [float(l[uv_layer].uv.x) for l in loops]
        raw_vs = [float(l[uv_layer].uv.y) for l in loops]

        if tile_mode in ("TILE_U", "TILE_UV"):
            is_wrap_u = full_u and (min(raw_us) < u_min - 1e-3 or max(raw_us) > u_max + 1e-3)
            norm_us = raw_us if is_wrap_u else [(u - u_min) / u_span_uv for u in raw_us]
            fit_u = solve_linear_phase_from_samples(pts_2d, norm_us)
            if fit_u is not None:
                c0_u, gx_u, gy_u, err_u = fit_u
                if err_u < 2e-3 and abs(gx_u) > 1e-4 and abs(gy_u) < 0.25 * abs(gx_u):
                    measured_pu = 1.0 / abs(gx_u)
                    if abs(measured_pu - fallback_pu) <= 0.08 * fallback_pu:
                        period_u = fallback_pu
                        if not flip_u:
                            if gx_u > 0.0:
                                ref_phase_u = c0_u
                            elif eff_repeat == "MIRROR":
                                ref_phase_u = 2.0 - c0_u
                            else:
                                ref_phase_u = 1.0 - c0_u
                        else:
                            if gx_u < 0.0:
                                ref_phase_u = 1.0 - c0_u
                            elif eff_repeat == "MIRROR":
                                ref_phase_u = 1.0 + c0_u
                            else:
                                ref_phase_u = c0_u

        if tile_mode in ("TILE_V", "TILE_UV"):
            is_wrap_v = full_v and (min(raw_vs) < v_min - 1e-3 or max(raw_vs) > v_max + 1e-3)
            norm_vs = raw_vs if is_wrap_v else [(v - v_min) / v_span_uv for v in raw_vs]
            fit_v = solve_linear_phase_from_samples(pts_2d, norm_vs)
            if fit_v is not None:
                c0_v, gx_v, gy_v, err_v = fit_v
                if err_v < 2e-3 and abs(gy_v) > 1e-4 and abs(gx_v) < 0.25 * abs(gy_v):
                    measured_pv = 1.0 / abs(gy_v)
                    if abs(measured_pv - fallback_pv) <= 0.08 * fallback_pv:
                        period_v = fallback_pv
                        if not flip_v:
                            if gy_v > 0.0:
                                ref_phase_v = c0_v
                            elif eff_repeat == "MIRROR":
                                ref_phase_v = 2.0 - c0_v
                            else:
                                ref_phase_v = 1.0 - c0_v
                        else:
                            if gy_v < 0.0:
                                ref_phase_v = 1.0 - c0_v
                            elif eff_repeat == "MIRROR":
                                ref_phase_v = 1.0 + c0_v
                            else:
                                ref_phase_v = c0_v

    return {
        "sheet_id": sid,
        "region_id": rid,
        "layout": lay,
        "region": reg,
        "tile_mode": tile_mode,
        "origin_w": origin_w,
        "axis_u": axis_u,
        "axis_v": axis_v,
        "normal": n_w,
        "u_bounds": u_bounds,
        "v_bounds": v_bounds,
        "period_u": period_u,
        "period_v": period_v,
        "ref_phase_u": ref_phase_u,
        "ref_phase_v": ref_phase_v,
        "flip_u": flip_u,
        "flip_v": flip_v,
        "repeat_mode": eff_repeat,
        "material_index": int(face.material_index),
        "uv_layer_name": uv_layer.name if uv_layer is not None else "",
    }


def _align_target_quad_orient(face, mw, layers, ref):
    """Pick the quad 90-deg rotation matching reference axes best and match flip flags."""
    if len(face.verts) != 4:
        return
    orient_layer = layers[ATTR_FACE_ORIENT]
    best_rot = decode_orient(face[orient_layer])[0]
    best_score = -1e9
    ref_u = ref["axis_u"]
    ref_v = ref["axis_v"]
    ref_n = ref["normal"]

    for rot in (0, 1, 2, 3):
        mask = encode_orient(rot, ref["flip_u"], ref["flip_v"])
        fr = get_quad_frame(
            face,
            mw,
            mask,
            rim_layer=layers[ATTR_FACE_RIM],
            bevel_layer=layers[ATTR_FACE_BEVEL],
            sheet_layer=layers[ATTR_FACE_SHEET_ID],
            region_layer=layers[ATTR_FACE_REGION_ID],
        )
        if fr is None:
            continue
        v_bl, v_br, v_tr, v_tl = fr["corners"]
        p_bl, p_br, p_tr, p_tl = (mw @ v.co for v in (v_bl, v_br, v_tr, v_tl))
        du = (p_br - p_bl) + (p_tr - p_tl)
        dv = (p_tl - p_bl) + (p_tr - p_br)
        if du.length < 1e-8 or dv.length < 1e-8:
            continue
        du.normalize()
        dv.normalize()
        fn = du.cross(dv)
        if fn.length > 1e-8 and fn.normalized().dot(ref_n) > 0.5:
            score = du.dot(ref_u) + dv.dot(ref_v)
        else:
            # Corner-turned plane: prioritize matching vertical/shared axis alignment
            score = dv.dot(ref_v) * 1.2 + abs(du.dot(ref_u)) * 0.2
        if score > best_score:
            best_score = score
            best_rot = rot
    face[orient_layer] = encode_orient(best_rot, ref["flip_u"], ref["flip_v"])


def _compute_target_face_phases(face, mw, layers, ref, extra_u=0.0, extra_v=0.0):
    """Compute `(phase_u, phase_v)` for `face` relative to `ref`, handling coplanar & turned planes."""
    w_pts = [mw @ v.co for v in face.verts]
    f_info = _face_world_frame_axes(face, mw, layers)
    ref_n = ref["normal"]
    ref_u = ref["axis_u"]
    ref_v = ref["axis_v"]
    origin_w = ref["origin_w"]
    pu = ref["period_u"]
    pv = ref["period_v"]
    tile_mode = ref["tile_mode"]

    use_coplanar = f_info is None or f_info[3].dot(ref_n) > 0.7
    if use_coplanar:
        proj = compute_spatial_phase_projection(
            tuple(origin_w),
            tuple(ref_u),
            tuple(ref_v),
            ref["ref_phase_u"],
            ref["ref_phase_v"],
            pu,
            pv,
            [tuple(p) for p in w_pts],
            tile_mode=tile_mode,
            ref_u_bounds=ref["u_bounds"],
            ref_v_bounds=ref["v_bounds"],
        )
        ph_u = proj["phase_u"]
        ph_v = proj["phase_v"]
    else:
        # Turned corner plane (e.g. 90-deg adjacent wall across a gap): unfold via plane intersection
        _fo, f_u, f_v, f_n, _fub, _fvb = f_info
        us_t = [p.dot(f_u) for p in w_pts]
        vs_t = [p.dot(f_v) for p in w_pts]
        t_u_lo = min(us_t)
        t_v_lo = min(vs_t)

        # Intersect reference ray `(origin_w + s * ref_u)` with target plane `(p - w_pts[0]) · f_n = 0`
        denom_u = ref_u.dot(f_n)
        if abs(denom_u) > 1e-4:
            s_corner = (w_pts[0] - origin_w).dot(f_n) / denom_u
            corner_pt = origin_w + ref_u * s_corner
            unfold_u = s_corner + (t_u_lo - corner_pt.dot(f_u))
        else:
            unfold_u = (w_pts[0] - origin_w).dot(ref_u)

        denom_v = ref_v.dot(f_n)
        if abs(denom_v) > 1e-4:
            s_v_corner = (w_pts[0] - origin_w).dot(f_n) / denom_v
            v_corner_pt = origin_w + ref_v * s_v_corner
            unfold_v = s_v_corner + (t_v_lo - v_corner_pt.dot(f_v))
        else:
            unfold_v = min((p - origin_w).dot(ref_v) for p in w_pts)

        ph_u = wrap_phase_cycles(ref["ref_phase_u"] + unfold_u / pu, 2.0) if tile_mode in ("TILE_U", "TILE_UV") else 0.0
        ph_v = wrap_phase_cycles(ref["ref_phase_v"] + unfold_v / pv, 2.0) if tile_mode in ("TILE_V", "TILE_UV") else 0.0

    if tile_mode in ("TILE_U", "TILE_UV") and abs(extra_u) > 1e-7:
        ph_u = wrap_phase_cycles(ph_u + float(extra_u), 2.0)
    if tile_mode in ("TILE_V", "TILE_UV") and abs(extra_v) > 1e-7:
        ph_v = wrap_phase_cycles(ph_v + float(extra_v), 2.0)
    return ph_u, ph_v


def align_spatial_phase(
    objects,
    active_obj,
    layout,
    *,
    extra_offset_u=0.0,
    extra_offset_v=0.0,
    allow_cuts=True,
    remainder_mode="STRICT_CROP",
    repeat_mode="REPEAT",
    anchor_mode="START",
    uv_layer_name="",
    strip_scale_mode="KEEP_ASPECT",
    keep_uv_in_01=True,
    sheet_layouts=None,
    auto_assign_material=True,
):
    """
    Bridge gaps between broken/disconnected faces or separate objects using world-space phase
    continuation from the active face (Edit Mode) or active object (Object Mode).
    """
    if active_obj is None or active_obj.type != "MESH":
        return {"ok": False, "error": "请先选中一个网格模型"}

    sheets = sheet_layouts if sheet_layouts is not None else build_sheet_layout_map()
    is_edit = active_obj.mode == "EDIT"

    if is_edit:
        return _align_edit_mode(
            active_obj,
            layout,
            sheets,
            extra_offset_u=extra_offset_u,
            extra_offset_v=extra_offset_v,
            allow_cuts=allow_cuts,
            remainder_mode=remainder_mode,
            repeat_mode=repeat_mode,
            anchor_mode=anchor_mode,
            uv_layer_name=uv_layer_name,
            strip_scale_mode=strip_scale_mode,
            keep_uv_in_01=keep_uv_in_01,
            auto_assign_material=auto_assign_material,
        )

    other_objs = [o for o in (objects or ()) if o is not None and o.type == "MESH" and o != active_obj]
    if not other_objs:
        return {
            "ok": False,
            "error": "物体模式需选中至少两个物体（活动物体为参考基准），或进入编辑模式选中参考面与目标面",
        }
    return _align_object_mode(
        active_obj,
        other_objs,
        layout,
        sheets,
        extra_offset_u=extra_offset_u,
        extra_offset_v=extra_offset_v,
        allow_cuts=allow_cuts,
        remainder_mode=remainder_mode,
        repeat_mode=repeat_mode,
        anchor_mode=anchor_mode,
        uv_layer_name=uv_layer_name,
        strip_scale_mode=strip_scale_mode,
        keep_uv_in_01=keep_uv_in_01,
        auto_assign_material=auto_assign_material,
    )


def _pick_reference_face_edit(bm, sel_faces, mw, layers, layout, sheets):
    """Pick active selected assigned tiling face, or fallback to leading spatial assigned face."""
    region_layer = layers[ATTR_FACE_REGION_ID]
    sheet_layer = layers[ATTR_FACE_SHEET_ID]

    def _is_valid_ref(f):
        rid = int(f[region_layer])
        if rid <= 0:
            return False
        lay = resolve_layout_for_face(int(f[sheet_layer]), layout, sheets)
        reg = get_region_by_id(lay, rid)
        return reg is not None and reg.get("tile_mode", "TILE_U") != "FIT_LOCKED"

    act = bm.faces.active
    if act is not None and act in sel_faces and _is_valid_ref(act):
        return act, True

    candidates = [f for f in sel_faces if _is_valid_ref(f)]
    if not candidates:
        return None, False
    # Deterministic spatial leading face (left-most, then bottom-most)
    best = min(
        candidates,
        key=lambda f: tuple(round(c, 5) for c in (mw @ f.calc_center_median())),
    )
    return best, False


def _align_edit_mode(
    obj,
    layout,
    sheets,
    *,
    extra_offset_u,
    extra_offset_v,
    allow_cuts,
    remainder_mode,
    repeat_mode,
    anchor_mode,
    uv_layer_name,
    strip_scale_mode,
    keep_uv_in_01,
    auto_assign_material,
):
    try:
        with draft(obj) as bm:
            layers = ensure_bmesh_layers(bm)
            mw = metric_matrix(obj)
            sel_faces = [f for f in bm.faces if f.select]
            if len(sel_faces) < 2:
                return {"ok": False, "error": "请在编辑模式下至少选中 2 个面（活动面作为参考基准，其余面跨缺口续接）"}

            ref_face, used_active = _pick_reference_face_edit(bm, sel_faces, mw, layers, layout, sheets)
            if ref_face is None:
                return {"ok": False, "error": "所选面中没有已分配平铺区块的参考面（单块整图不支持周期续接）"}

            channels = uv_channels(bm)
            uv_fallback = ensure_bmesh_uv_layer(bm, uv_layer_name)
            ref_uv = uv_fallback if uv_layer_name else bound_uv(ref_face, layers, channels, uv_fallback)
            ref = extract_face_spatial_ref(
                ref_face,
                mw,
                layout,
                sheets,
                layers,
                ref_uv,
                strip_scale_mode=strip_scale_mode,
                repeat_mode=repeat_mode,
            )

            autocut_layer = layers[ATTR_EDGE_AUTOCUT]
            ref_group = _expand_via_autocuts({ref_face}, autocut_layer)
            target_faces = [f for f in sel_faces if f not in ref_group]
            # Dissolve old autocuts inside target fragments first so each broken piece realigns cleanly as a whole
            _dissolved, merged_targets = dissolve_autocut_edges_in_bm(bm, layers, target_faces, mw=mw)
            target_faces = [f for f in merged_targets if f.is_valid and f not in ref_group]
            if not target_faces:
                return {"ok": False, "error": "没有需要续接的目标面"}

            sheet_layer = layers[ATTR_FACE_SHEET_ID]
            region_layer = layers[ATTR_FACE_REGION_ID]
            zone_layer = layers[ATTR_FACE_ZONE]
            uv_key_layer = layers[ATTR_FACE_UV]
            pmode_layer = layers[ATTR_FACE_PHASE_MODE]
            pu_layer = layers[ATTR_FACE_PHASE_U]
            pv_layer = layers[ATTR_FACE_PHASE_V]
            next_zone = max((f[zone_layer] for f in bm.faces), default=0) + 1

            for tf in target_faces:
                if int(tf[region_layer]) <= 0:
                    tf[sheet_layer] = int(ref["sheet_id"])
                    tf[region_layer] = int(ref["region_id"])
                    tf[zone_layer] = next_zone
                    next_zone += 1
                    tf.material_index = ref["material_index"]
                    if ref["uv_layer_name"]:
                        tf[uv_key_layer] = channel_id(ref["uv_layer_name"])
                _align_target_quad_orient(tf, mw, layers, ref)
                ph_u, ph_v = _compute_target_face_phases(
                    tf,
                    mw,
                    layers,
                    ref,
                    extra_u=extra_offset_u,
                    extra_v=extra_offset_v,
                )
                tf[pu_layer] = float(ph_u)
                tf[pv_layer] = float(ph_v)
                tf[pmode_layer] = 2

            sync_targets = list(target_faces)
            # If the reference face itself is a broken N-gon not yet marked spatial-phase, record its phase too
            if ref_face.is_valid and len(ref_face.verts) != 4 and int(ref_face[pmode_layer]) != 2:
                r_pu, r_pv = _compute_target_face_phases(ref_face, mw, layers, ref, extra_u=0.0, extra_v=0.0)
                ref_face[pu_layer] = float(r_pu)
                ref_face[pv_layer] = float(r_pv)
                ref_face[pmode_layer] = 2
                sync_targets.append(ref_face)

            res = stage_sync(
                obj,
                bm,
                layout,
                sync_targets,
                remainder_mode="STRICT_CROP",
                repeat_mode=ref["repeat_mode"],
                anchor_mode=anchor_mode,
                uv_layer_name=uv_layer_name,
                strip_scale_mode=strip_scale_mode,
                keep_uv_in_01=keep_uv_in_01,
                sheet_layouts=sheets,
                dissolve=False,
                resize_mode="NONE",
                allow_cuts=allow_cuts,
            )
            commit_group([(obj, bm, ())])
            res["used_active_ref"] = used_active
            res["aligned_targets"] = len(target_faces)
            return res
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


def _align_object_mode(
    ref_obj,
    target_objs,
    layout,
    sheets,
    *,
    extra_offset_u,
    extra_offset_v,
    allow_cuts,
    remainder_mode,
    repeat_mode,
    anchor_mode,
    uv_layer_name,
    strip_scale_mode,
    keep_uv_in_01,
    auto_assign_material,
):
    try:
        # Read reference spatial frame from active object
        with bmesh_view(ref_obj) as (ref_bm, _):
            ref_layers = ensure_bmesh_layers(ref_bm)
            ref_mw = metric_matrix(ref_obj)
            ref_face, _ = _pick_reference_face_edit(
                ref_bm,
                list(ref_bm.faces),
                ref_mw,
                ref_layers,
                layout,
                sheets,
            )
            if ref_face is None:
                return {"ok": False, "error": f"参考物体 {ref_obj.name} 没有已分配平铺区块的面"}
            ref_channels = uv_channels(ref_bm)
            ref_uv_fallback = ref_bm.loops.layers.uv.get(uv_layer_name) if uv_layer_name else ref_bm.loops.layers.uv.active
            ref_uv = ref_uv_fallback if uv_layer_name else bound_uv(ref_face, ref_layers, ref_channels, ref_uv_fallback)
            ref = extract_face_spatial_ref(
                ref_face,
                ref_mw,
                layout,
                sheets,
                ref_layers,
                ref_uv,
                strip_scale_mode=strip_scale_mode,
                repeat_mode=repeat_mode,
            )

        ref_img = find_image_by_sheet_id(ref["sheet_id"]) if ref["sheet_id"] else None
        mat = ensure_trim_material_for_image(ref_img, uv_layer_name) if (auto_assign_material and ref_img) else None

        changes = []
        total_mapped = 0
        total_cuts = 0
        warnings = []
        with ExitStack() as stack:
            for obj in target_objs:
                bm = stack.enter_context(draft(obj))
                layers = ensure_bmesh_layers(bm)
                mw = metric_matrix(obj)
                all_faces = list(bm.faces)
                if not all_faces:
                    continue
                _diss, merged = dissolve_autocut_edges_in_bm(bm, layers, all_faces, mw=mw)
                target_faces = [f for f in merged if f.is_valid]
                if not target_faces:
                    continue

                sheet_layer = layers[ATTR_FACE_SHEET_ID]
                region_layer = layers[ATTR_FACE_REGION_ID]
                zone_layer = layers[ATTR_FACE_ZONE]
                pmode_layer = layers[ATTR_FACE_PHASE_MODE]
                pu_layer = layers[ATTR_FACE_PHASE_U]
                pv_layer = layers[ATTR_FACE_PHASE_V]
                next_zone = max((f[zone_layer] for f in bm.faces), default=0) + 1

                mat_slot_idx, materials = (-1, ())
                needs_mat = any(int(f[region_layer]) <= 0 for f in target_faces)
                if needs_mat and mat is not None:
                    mat_slot_idx, materials = material_slot(obj, mat)

                for tf in target_faces:
                    if int(tf[region_layer]) <= 0:
                        tf[sheet_layer] = int(ref["sheet_id"])
                        tf[region_layer] = int(ref["region_id"])
                        tf[zone_layer] = next_zone
                        next_zone += 1
                        if mat_slot_idx >= 0:
                            tf.material_index = mat_slot_idx
                    _align_target_quad_orient(tf, mw, layers, ref)
                    ph_u, ph_v = _compute_target_face_phases(
                        tf,
                        mw,
                        layers,
                        ref,
                        extra_u=extra_offset_u,
                        extra_v=extra_offset_v,
                    )
                    tf[pu_layer] = float(ph_u)
                    tf[pv_layer] = float(ph_v)
                    tf[pmode_layer] = 2

                res = stage_sync(
                    obj,
                    bm,
                    layout,
                    target_faces,
                    remainder_mode="STRICT_CROP",
                    repeat_mode=ref["repeat_mode"],
                    anchor_mode=anchor_mode,
                    uv_layer_name=uv_layer_name,
                    strip_scale_mode=strip_scale_mode,
                    keep_uv_in_01=keep_uv_in_01,
                    sheet_layouts=sheets,
                    dissolve=False,
                    resize_mode="NONE",
                    allow_cuts=allow_cuts,
                )
                total_mapped += res.get("mapped_faces", 0)
                total_cuts += res.get("new_cut_edges", 0)
                for w in res.get("warnings", ()):
                    if w not in warnings:
                        warnings.append(w)
                changes.append((obj, bm, materials))
            if not changes:
                return {"ok": False, "error": "没有可续接的目标物体"}
            commit_group(changes)

        return {
            "ok": True,
            "aligned_objects": len(changes),
            "mapped_faces": total_mapped,
            "new_cut_edges": total_cuts,
            "warnings": warnings,
        }
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


def nudge_face_phase(
    obj,
    layout,
    *,
    delta_u=0.0,
    delta_v=0.0,
    reset=False,
    remainder_mode="FIT_NEAREST",
    repeat_mode="REPEAT",
    anchor_mode="START",
    uv_layer_name="",
    strip_scale_mode="KEEP_ASPECT",
    keep_uv_in_01=True,
    sheet_layouts=None,
    allow_cuts=True,
):
    """
    Persistently nudge U/V texture phase (in cycle fractions) or reset phase to 0 on selected
    assigned faces, expanding cleanly across sibling autocut fragments before resyncing.
    """
    if obj is None or obj.type != "MESH":
        return {"ok": False, "error": "请先选中一个网格模型"}

    sheets = sheet_layouts if sheet_layouts is not None else build_sheet_layout_map()
    is_edit = obj.mode == "EDIT"
    du = float(delta_u or 0.0)
    dv = float(delta_v or 0.0)
    if (not reset) and abs(du) < 1e-7 and abs(dv) < 1e-7:
        return {"ok": True, "mapped_faces": 0, "new_cut_edges": 0, "warnings": []}

    try:
        with draft(obj) as bm:
            layers = ensure_bmesh_layers(bm)
            sheet_layer = layers[ATTR_FACE_SHEET_ID]
            region_layer = layers[ATTR_FACE_REGION_ID]
            zone_layer = layers[ATTR_FACE_ZONE]
            pmode_layer = layers[ATTR_FACE_PHASE_MODE]
            pu_layer = layers[ATTR_FACE_PHASE_U]
            pv_layer = layers[ATTR_FACE_PHASE_V]
            autocut_layer = layers[ATTR_EDGE_AUTOCUT]

            seeds = resolve_target_faces(bm, region_layer, face_indices=None, selected_only=is_edit)
            if not seeds:
                return {"ok": False, "error": "请先选中已分配 Trim 区块的面"}

            # Expand across sibling autocut faces of the same zone & region so sliced strips move as one piece
            seed_keys = {(int(f[sheet_layer]), int(f[region_layer]), int(f[zone_layer])) for f in seeds}
            expanded = _expand_via_autocuts(set(seeds), autocut_layer)
            targets = [
                f
                for f in expanded
                if f.is_valid
                and (int(f[sheet_layer]), int(f[region_layer]), int(f[zone_layer])) in seed_keys
            ]

            mw = metric_matrix(obj)
            # Dissolve old autocuts BEFORE nudging so sliced broken polygons nudge smoothly as whole pieces
            _diss, merged = dissolve_autocut_edges_in_bm(bm, layers, targets, mw=mw)
            targets = [f for f in merged if f.is_valid and int(f[region_layer]) > 0]
            if not targets:
                return {"ok": False, "error": "没有可微调相位的有效面"}

            changed_faces = []
            skipped_axis_msg = ""
            for f in targets:
                sid = int(f[sheet_layer])
                rid = int(f[region_layer])
                lay = resolve_layout_for_face(sid, layout, sheets)
                reg = get_region_by_id(lay, rid)
                if reg is None:
                    continue
                tile_mode = reg.get("tile_mode", "TILE_U")

                if reset:
                    f[pu_layer] = 0.0
                    f[pv_layer] = 0.0
                    # Keep phase_mode == 2 on non-quad broken polygons so stage_sync keeps projecting them cleanly
                    f[pmode_layer] = 2 if (len(f.verts) != 4 and int(f[pmode_layer]) == 2) else 0
                    changed_faces.append(f)
                    continue

                if tile_mode == "FIT_LOCKED":
                    skipped_axis_msg = "单块整图（FIT_LOCKED）不支持相位微调"
                    continue

                applied = False
                if abs(du) >= 1e-7:
                    if tile_mode in ("TILE_U", "TILE_UV"):
                        f[pu_layer] = wrap_phase_cycles(float(f[pu_layer]) + du, 2.0)
                        applied = True
                    elif not skipped_axis_msg:
                        skipped_axis_msg = "当前纵向条带区块仅支持沿 V 轴微调相位"
                if abs(dv) >= 1e-7:
                    if tile_mode in ("TILE_V", "TILE_UV"):
                        f[pv_layer] = wrap_phase_cycles(float(f[pv_layer]) + dv, 2.0)
                        applied = True
                    elif not skipped_axis_msg:
                        skipped_axis_msg = "当前横向条带区块仅支持沿 U 轴微调相位"

                if applied:
                    if int(f[pmode_layer]) == 0:
                        f[pmode_layer] = 1
                    changed_faces.append(f)

            if not changed_faces:
                return {"ok": False, "error": skipped_axis_msg or "没有支持该方向微调的平铺面"}

            res = stage_sync(
                obj,
                bm,
                layout,
                changed_faces,
                remainder_mode=remainder_mode,
                repeat_mode=repeat_mode,
                anchor_mode=anchor_mode,
                uv_layer_name=uv_layer_name,
                strip_scale_mode=strip_scale_mode,
                keep_uv_in_01=keep_uv_in_01,
                sheet_layouts=sheets,
                dissolve=False,
                resize_mode="NONE",
                allow_cuts=allow_cuts,
            )
            commit_group([(obj, bm, ())])
            if skipped_axis_msg and skipped_axis_msg not in res["warnings"]:
                res["warnings"].append(skipped_axis_msg)
            return res
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}
