# -*- coding: utf-8 -*-
"""
Circular ring and quad disc modeling, with bidirectional ring/disc matching.
"""

from contextlib import ExitStack
import math
import bpy
from mathutils import Quaternion, Vector

from ..schema.layout_schema import index_regions_by_id
from ..schema.mesh_attrs import (
    ATTR_EDGE_AUTOCUT,
    ATTR_FACE_BEVEL,
    ATTR_FACE_ORIENT,
    ATTR_FACE_REGION_ID,
    ATTR_FACE_RING_PERIODS,
    ATTR_FACE_SHEET_ID,
    ATTR_FACE_UV,
    ATTR_FACE_ZONE,
    BEVEL_KIND_DISC,
    BEVEL_KIND_RING,
    ensure_bmesh_layers,
)
from .circle_math import (
    build_ortho_basis,
    compute_circular_ring_recipe,
    compute_quad_disc_recipe,
    compute_ring_from_strip_params,
    fit_circle_from_loop_points,
)
from .layout_service import build_sheet_layout_map, resolve_layout_for_face
from .modeling_preflight import (
    analyze_island_planarity,
    analyze_strip_island_for_tube,
    check_non_singular_metric_matrix,
    count_non_manifold_edges,
    count_mesh_instances,
    detach_linked_mesh_if_requested,
    restore_linked_mesh_copy,
    extract_island_boundary_loops,
    metric_face_normal,
    split_face_islands,
    validate_faces_layouts,
    verify_post_build_integrity,
)
from .circle_uv import dissolve_ring_autocuts, ring_period
from .quad_slicer import stage_sync
from .transaction import commit_group, draft, material_slot, unit_scale
from .trim_modeling import (
    _commit_modeling,
    _extract_ordered_edge_chains,
    _planned_material_slot,
    _resolve_sheet_and_region,
    remove_replaced_island,
    select_modeling_result,
)
from .blockout_generator import ensure_trim_material_for_image


def _resolve_region_default_width(reg, fallback_width=0.25):
    if not reg:
        return max(0.01, float(fallback_width))
    pw, ph = reg.get("physical_size_m", [1.0, 0.25])
    tile_mode = reg.get("tile_mode", "TILE_U")
    if tile_mode == "TILE_U":
        return max(0.01, float(ph))
    if tile_mode == "TILE_V":
        return max(0.01, float(pw))
    return max(0.01, min(float(pw), float(ph)))


def _cursor_vertices(scene, recipe, metric_inverse=None):
    """Recipe offsets are metres. The cursor and raw object mesh use Blender units."""
    scale = unit_scale(scene)
    center_m = scene.cursor.location * scale
    points = (center_m + Vector((x, y, 0.0)) for x, y in recipe["verts_2d"])
    if metric_inverse is not None:
        return [metric_inverse @ point for point in points]
    return [point / scale for point in points]


def _create_mesh_object_from_recipe(
    context,
    name_prefix,
    verts_3d,
    recipe,
    bevel_kind,
    layout,
    rid,
    sid,
    img,
    *,
    uv_layer_name="",
    repeat_mode="REPEAT",
    anchor_mode="START",
    strip_scale_mode="KEEP_ASPECT",
    keep_uv_in_01=True,
    auto_assign_material=True,
):
    mesh = bpy.data.meshes.new(name_prefix)
    new_obj = bpy.data.objects.new(name_prefix, mesh)
    try:
        mesh.from_pydata(verts_3d, [], recipe["faces"])
        mesh.update()
        mat_idx = None
        mats_to_append = ()
        if auto_assign_material and img is not None and rid > 0:
            mat = ensure_trim_material_for_image(img, uv_name=uv_layer_name)
            if mat is not None:
                mat_idx, mats_to_append = material_slot(new_obj, mat)

        with draft(new_obj) as bm_new:
            bm_new.faces.ensure_lookup_table()
            if uv_layer_name and bm_new.loops.layers.uv.get(uv_layer_name) is None:
                bm_new.loops.layers.uv.new(uv_layer_name)
            layers = ensure_bmesh_layers(bm_new)
            for f in bm_new.faces:
                f[layers[ATTR_FACE_BEVEL]] = bevel_kind
                f[layers[ATTR_FACE_ZONE]] = 1
                f[layers[ATTR_FACE_RING_PERIODS]] = recipe.get("repeats", 0)
                if rid > 0:
                    f[layers[ATTR_FACE_SHEET_ID]] = sid
                    f[layers[ATTR_FACE_REGION_ID]] = rid
                    if mat_idx is not None:
                        f.material_index = mat_idx

            mapped = 0
            warnings = []
            if layout is not None and rid > 0:
                rep = stage_sync(
                    new_obj,
                    bm_new,
                    layout,
                    list(bm_new.faces),
                    remainder_mode="STRICT_CROP",
                    repeat_mode=repeat_mode,
                    anchor_mode=anchor_mode,
                    uv_layer_name=uv_layer_name,
                    strip_scale_mode=strip_scale_mode,
                    keep_uv_in_01=keep_uv_in_01,
                    dissolve=False,
                    allow_cuts=True,
                    resize_mode="NONE",
                )
                mapped = int(rep.get("mapped_faces", 0))
                warnings = list(rep.get("warnings", []))
            commit_group([(new_obj, bm_new, mats_to_append)])
    except (ValueError, RuntimeError):
        bpy.data.objects.remove(new_obj, do_unlink=True)
        bpy.data.meshes.remove(mesh)
        raise

    if context.active_object is not None and context.active_object.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    col = getattr(context, "collection", None) or context.scene.collection
    col.objects.link(new_obj)
    for other in list(context.selected_objects):
        try:
            other.select_set(False)
        except RuntimeError:
            pass
    new_obj.select_set(True)
    context.view_layer.objects.active = new_obj
    context.view_layer.update()
    return new_obj, mapped, warnings


def build_circular_ring(
    context,
    obj,
    layout,
    *,
    segments=32,
    angle_deg=360.0,
    snap_to_period=True,
    radius_m=None,
    width_m=None,
    extend_side="AUTO",
    flip_normal=False,
    region_id=0,
    image=None,
    uv_layer_name="",
    repeat_mode="REPEAT",
    anchor_mode="START",
    strip_scale_mode="KEEP_ASPECT",
    keep_uv_in_01=True,
    auto_assign_material=True,
):
    """
    Create or convert a circular Trim ring (`BEVEL_KIND_RING = 5`):
      1) Edit Mode + selected planar strip face(s) -> bend in-place into flat circular ring.
      2) Edit Mode + selected closed circular edge loop -> extend a flush concentric ring.
      3) Object Mode or Edit Mode with empty selection -> create a fresh circular ring at 3D cursor.
    """
    sheets = build_sheet_layout_map()
    img, sid, reg = _resolve_sheet_and_region(layout, region_id, image=image) if layout else (image, 0, None)
    rid = int(reg["id"]) if reg else 0
    default_width = _resolve_region_default_width(reg, 0.25)
    eff_width_fallback = float(width_m) if (width_m is not None and float(width_m) > 1e-4) else default_width

    is_edit = obj is not None and obj.type == "MESH" and obj.mode == "EDIT"

    def ring_recipe(region, width, length=None):
        period = ring_period(region, width, strip_scale_mode)
        repeat = ((region or {}).get("rules") or {}).get("repeat", repeat_mode)
        mirror = repeat == "MIRROR"
        # A full mirror cycle consists of a forward and a backward tile.
        snap_period = 2 * period if mirror and period else period
        options = dict(
            segments=segments, angle_deg=angle_deg, flip_normal=flip_normal,
            snap_to_period=snap_to_period and radius_m is None, period_m=snap_period,
        )
        if length is not None and radius_m is None:
            recipe = compute_ring_from_strip_params(length, width, **options)
        else:
            radius = radius_m or max(width * 1.5, period / math.tau if period else 0.75)
            recipe = compute_circular_ring_recipe(radius, width, **options)
        if mirror:
            recipe["repeats"] *= 2
        return recipe

    if not is_edit:
        rec = ring_recipe(reg, eff_width_fallback)
        verts_3d = _cursor_vertices(context.scene, rec)
        try:
            new_obj, mapped, warns = _create_mesh_object_from_recipe(
                context,
                "TSS_TrimRing",
                verts_3d,
                rec,
                BEVEL_KIND_RING,
                layout,
                rid,
                sid,
                img,
                uv_layer_name=uv_layer_name,
                repeat_mode=repeat_mode,
                anchor_mode=anchor_mode,
                strip_scale_mode=strip_scale_mode,
                keep_uv_in_01=keep_uv_in_01,
                auto_assign_material=auto_assign_material,
            )
        except (ValueError, RuntimeError) as exc:
            return {"ok": False, "error": str(exc)}
        return {
            "ok": True,
            "mode": "CREATE_OBJECT",
            "object_name": new_obj.name,
            "face_count": len(rec["faces"]),
            "inner_radius_m": round(rec["inner_radius_m"], 6),
            "mid_radius_m": round(rec["mid_radius_m"], 6),
            "outer_radius_m": round(rec["outer_radius_m"], 6),
            "width_m": round(rec["width_m"], 6),
            "segments": rec["segments"],
            "mapped_faces": mapped,
            "mapped_uv": bool(layout is not None and mapped > 0),
            "warnings": warns,
        }

    # Edit Mode on active mesh
    mw, mw_inv, mat_err = check_non_singular_metric_matrix(obj, "生成圆环")
    if mat_err:
        return {"ok": False, "error": mat_err}
    fallback_mat_idx = _planned_material_slot(obj, img, uv_layer_name, auto_assign_material and rid > 0)

    try:
        with draft(obj) as bm:
            layers = ensure_bmesh_layers(bm)
            prev_triple = count_non_manifold_edges(bm)
            sheet_layer = layers[ATTR_FACE_SHEET_ID]
            region_layer = layers[ATTR_FACE_REGION_ID]
            orient_layer = layers[ATTR_FACE_ORIENT]
            zone_layer = layers[ATTR_FACE_ZONE]
            bevel_layer = layers[ATTR_FACE_BEVEL]
            uv_key_layer = layers[ATTR_FACE_UV]

            sel_faces = [f for f in bm.faces if f.select and not f.hide]
            sel_edges = [e for e in bm.edges if e.select and not e.hide]
            next_zone = max((int(f[zone_layer]) for f in bm.faces), default=0) + 1
            start_zone = next_zone
            used_fallback_mat = False
            new_faces = []
            last_rec = None
            op_mode = "CREATE_IN_EDIT"

            if sel_faces:
                # Context 1: Convert selected planar strip face island(s) in-place into flat circular ring(s)
                lay_err = validate_faces_layouts(sel_faces, layers, layout, sheets)
                if lay_err:
                    return {"ok": False, "error": lay_err}
                islands = split_face_islands(sel_faces, by_verts=True)
                validated = []
                for island in islands:
                    info = analyze_strip_island_for_tube(island, layers, mw)
                    if not info.get("ok"):
                        return {"ok": False, "error": info["error"].replace("卷成圆管", "转为圆环")}
                    validated.append((island, info))

                op_mode = "STRIP_TO_RING"
                for island, info in validated:
                    src_f = info["src_face"]
                    src_sid = int(src_f[sheet_layer])
                    src_rid = int(src_f[region_layer])
                    src_orient = int(src_f[orient_layer])
                    src_uv_key = int(src_f[uv_key_layer])
                    src_mat = int(src_f.material_index)
                    src_smooth = bool(src_f.smooth)

                    if src_rid > 0 and layout is not None:
                        f_lay = resolve_layout_for_face(src_sid, layout, sheets)
                        f_reg = index_regions_by_id(f_lay).get(src_rid) if f_lay else None
                        eff_sid, eff_rid, eff_reg = src_sid, src_rid, f_reg
                        eff_mat = src_mat
                    else:
                        eff_sid, eff_rid, eff_reg = sid, rid, reg
                        eff_mat = fallback_mat_idx if (fallback_mat_idx is not None and rid > 0) else src_mat
                        if fallback_mat_idx is not None and rid > 0:
                            used_fallback_mat = True

                    # Determine strip length vs strip width from region tile_mode & span
                    span_u, span_v = info["span_u"], info["span_v"]
                    tile_mode = eff_reg.get("tile_mode", "TILE_U") if eff_reg else "TILE_U"
                    if tile_mode == "TILE_V":
                        strip_len, strip_w = span_v, span_u
                    elif tile_mode == "TILE_U":
                        strip_len, strip_w = span_u, span_v
                    else:
                        strip_len, strip_w = (span_u, span_v) if span_u >= span_v else (span_v, span_u)

                    use_w = float(width_m) if (width_m is not None and float(width_m) > 1e-4) else strip_w
                    rec = ring_recipe(eff_reg, use_w, strip_len)

                    # Place ring centered on the original strip's center and aligned to its plane
                    u_mid = 0.5 * (info["u_min"] + info["u_max"])
                    v_mid = 0.5 * (info["v_min"] + info["v_max"])
                    # Reconstruct world center on strip plane
                    ref_p = info["pts_w"][0]
                    n_vec = info["normal"]
                    au = info["axis_u_w"]
                    av = info["axis_v_w"]
                    plane_off = ref_p.dot(n_vec)
                    center = au * u_mid + av * v_mid + n_vec * plane_off
                    tu, tv, _n = build_ortho_basis(tuple(n_vec), hint_u=tuple(au))
                    tu_v, tv_v = Vector(tu), Vector(tv)

                    remove_replaced_island(bm, island)
                    bm_verts = [bm.verts.new(mw_inv @ (center + tu_v * x + tv_v * y)) for x, y in rec["verts_2d"]]
                    for f_ids in rec["faces"]:
                        nf = bm.faces.new([bm_verts[idx] for idx in f_ids])
                        nf[bevel_layer] = BEVEL_KIND_RING
                        nf[layers[ATTR_FACE_RING_PERIODS]] = rec["repeats"]
                        nf[zone_layer] = next_zone
                        nf.smooth = src_smooth
                        if eff_rid > 0:
                            nf[sheet_layer] = eff_sid
                            nf[region_layer] = eff_rid
                            nf[orient_layer] = src_orient & 12
                            if src_uv_key and not uv_layer_name:
                                nf[uv_key_layer] = src_uv_key
                            if eff_mat is not None:
                                nf.material_index = eff_mat
                        new_faces.append(nf)
                    next_zone += 1
                    last_rec = rec

            elif sel_edges:
                # Context 2: Selected closed circular edge loop -> concentric ring extension
                raw_chains, err = _extract_ordered_edge_chains(sel_edges)
                if err:
                    return {"ok": False, "error": err}
                closed_chains = [(vs, closed) for vs, closed in raw_chains if closed and len(vs) >= 6]
                if not closed_chains:
                    return {"ok": False, "error": "请选中平面条带面片，或选中一条闭合圆形边环来续接同心圆环"}

                op_mode = "CONCENTRIC_EXTEND"
                for verts, _is_closed in closed_chains:
                    pts = [tuple(mw @ v.co) for v in verts]
                    fit = fit_circle_from_loop_points(pts)
                    _check_circle_fit(fit)
                    # Determine natural plane normal from adjacent faces if any
                    vset = set(verts)
                    adj_faces = {
                        f for e in sel_edges
                        if e.verts[0] in vset and e.verts[1] in vset
                        for f in e.link_faces if f.is_valid
                    }
                    if adj_faces:
                        nsum = sum((metric_face_normal(af, mw) for af in adj_faces), Vector((0.0, 0.0, 0.0)))
                        plane_n = nsum.normalized() if nsum.length > 1e-6 else Vector(fit["normal"])
                    else:
                        plane_n = Vector(fit["normal"])

                    # Auto-detect whether this loop is an inner hole or outer rim of adjacent faces
                    side = str(extend_side or "AUTO").upper()
                    if side == "AUTO":
                        if adj_faces:
                            adj_other = [v for f in adj_faces for v in f.verts if v not in vset]
                            if adj_other:
                                c_vec = Vector(fit["center"])
                                avg_other_r = sum(((mw @ v.co) - c_vec).length for v in adj_other) / float(len(adj_other))
                                side = "INWARD" if avg_other_r > fit["radius_m"] else "OUTWARD"
                            else:
                                side = "OUTWARD"
                        else:
                            side = "OUTWARD"

                    r_mode = "OUTER" if side == "INWARD" else "INNER"
                    use_segs = max(6, int(fit.get("corner_count", len(verts))))
                    rec = compute_circular_ring_recipe(
                        fit["radius_m"],
                        eff_width_fallback,
                        segments=use_segs,
                        angle_deg=angle_deg,
                        radius_mode=r_mode,
                        snap_to_period=False,
                        flip_normal=flip_normal,
                    )
                    c_vec = Vector(fit["center"])
                    hint_u = Vector(fit["first_corner"]) - c_vec
                    tu, tv, _n = build_ortho_basis(tuple(plane_n), hint_u=tuple(hint_u))
                    tu_v, tv_v = Vector(tu), Vector(tv)

                    bm_verts = [bm.verts.new(mw_inv @ (c_vec + tu_v * x + tv_v * y)) for x, y in rec["verts_2d"]]
                    for f_ids in rec["faces"]:
                        nf = bm.faces.new([bm_verts[idx] for idx in f_ids])
                        nf[bevel_layer] = BEVEL_KIND_RING
                        nf[layers[ATTR_FACE_RING_PERIODS]] = rec["repeats"]
                        nf[zone_layer] = next_zone
                        if rid > 0:
                            nf[sheet_layer] = sid
                            nf[region_layer] = rid
                            if fallback_mat_idx is not None:
                                nf.material_index = fallback_mat_idx
                                used_fallback_mat = True
                        new_faces.append(nf)
                    next_zone += 1
                    last_rec = rec
            else:
                # Context 3: Edit Mode with empty selection -> create new ring at 3D cursor
                rec = ring_recipe(reg, eff_width_fallback)
                bm_verts = [bm.verts.new(p) for p in _cursor_vertices(context.scene, rec, mw_inv)]
                for f_ids in rec["faces"]:
                    nf = bm.faces.new([bm_verts[idx] for idx in f_ids])
                    nf[bevel_layer] = BEVEL_KIND_RING
                    nf[layers[ATTR_FACE_RING_PERIODS]] = rec["repeats"]
                    nf[zone_layer] = next_zone
                    if rid > 0:
                        nf[sheet_layer] = sid
                        nf[region_layer] = rid
                        if fallback_mat_idx is not None:
                            nf.material_index = fallback_mat_idx
                            used_fallback_mat = True
                    new_faces.append(nf)
                next_zone += 1
                last_rec = rec

            bm.normal_update()
            mapped = 0
            warnings = []
            assigned = [f for f in new_faces if f.is_valid and int(f[region_layer]) > 0]
            if layout is not None and assigned:
                rep = stage_sync(
                    obj,
                    bm,
                    layout,
                    assigned,
                    remainder_mode="STRICT_CROP",
                    repeat_mode=repeat_mode,
                    anchor_mode=anchor_mode,
                    uv_layer_name=uv_layer_name,
                    strip_scale_mode=strip_scale_mode,
                    keep_uv_in_01=keep_uv_in_01,
                    dissolve=False,
                    allow_cuts=True,
                    resize_mode="NONE",
                    sheet_layouts=sheets,
                )
                mapped = int(rep.get("mapped_faces", 0))
                warnings = list(rep.get("warnings", []))

            final_faces = [f for f in bm.faces if f.is_valid and start_zone <= int(f[zone_layer]) < next_zone]
            verify_post_build_integrity(bm, prev_triple, final_faces, layers, layout, uv_layer_name=uv_layer_name)
            select_modeling_result(bm, "FACE", final_faces or new_faces)
            _commit_modeling(obj, bm, img, uv_layer_name, fallback_mat_idx if used_fallback_mat else None)
            return {
                "ok": True,
                "mode": op_mode,
                "object_name": obj.name,
                "face_count": len(final_faces or new_faces),
                "inner_radius_m": round(last_rec["inner_radius_m"], 6),
                "mid_radius_m": round(last_rec["mid_radius_m"], 6),
                "outer_radius_m": round(last_rec["outer_radius_m"], 6),
                "width_m": round(last_rec["width_m"], 6),
                "segments": last_rec["segments"],
                "mapped_faces": mapped,
                "mapped_uv": bool(layout is not None and mapped > 0),
                "warnings": warnings,
            }
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


def build_circular_disc(
    context,
    obj,
    layout,
    *,
    segments=32,
    radius_m=None,
    flip_normal=False,
    region_id=0,
    image=None,
    uv_layer_name="",
    repeat_mode="REPEAT",
    anchor_mode="START",
    strip_scale_mode="KEEP_ASPECT",
    keep_uv_in_01=True,
    auto_assign_material=True,
):
    """
    Create or convert a pure-quad circular disc (`BEVEL_KIND_DISC = 6`):
      1) Edit Mode + selected standalone face(s) -> convert in-place to inscribed pure-quad disc.
      2) Edit Mode + selected closed circular edge loop -> fill with flush pure-quad disc.
      3) Object Mode or Edit Mode with empty selection -> create a fresh disc at 3D cursor.
    """
    sheets = build_sheet_layout_map()
    img, sid, reg = _resolve_sheet_and_region(layout, region_id, image=image) if layout else (image, 0, None)
    rid = int(reg["id"]) if reg else 0
    if reg:
        pw, ph = reg.get("physical_size_m", [1.0, 1.0])
        default_radius = max(0.05, 0.5 * min(float(pw), float(ph)))
    else:
        default_radius = 0.5

    is_edit = obj is not None and obj.type == "MESH" and obj.mode == "EDIT"

    if not is_edit:
        use_r = float(radius_m) if (radius_m is not None and float(radius_m) > 1e-4) else default_radius
        rec = compute_quad_disc_recipe(use_r, segments=segments, flip_normal=flip_normal)
        verts_3d = _cursor_vertices(context.scene, rec)
        try:
            new_obj, mapped, warns = _create_mesh_object_from_recipe(
                context,
                "TSS_TrimDisc",
                verts_3d,
                rec,
                BEVEL_KIND_DISC,
                layout,
                rid,
                sid,
                img,
                uv_layer_name=uv_layer_name,
                repeat_mode=repeat_mode,
                anchor_mode=anchor_mode,
                strip_scale_mode=strip_scale_mode,
                keep_uv_in_01=keep_uv_in_01,
                auto_assign_material=auto_assign_material,
            )
        except (ValueError, RuntimeError) as exc:
            return {"ok": False, "error": str(exc)}
        return {
            "ok": True,
            "mode": "CREATE_OBJECT",
            "object_name": new_obj.name,
            "face_count": len(rec["faces"]),
            "radius_m": round(rec["radius_m"], 6),
            "diameter_m": round(rec["diameter_m"], 6),
            "segments": rec["segments"],
            "mapped_faces": mapped,
            "mapped_uv": bool(layout is not None and mapped > 0),
            "warnings": warns,
        }

    mw, mw_inv, mat_err = check_non_singular_metric_matrix(obj, "生成圆形面片")
    if mat_err:
        return {"ok": False, "error": mat_err}
    fallback_mat_idx = _planned_material_slot(obj, img, uv_layer_name, auto_assign_material and rid > 0)

    try:
        with draft(obj) as bm:
            layers = ensure_bmesh_layers(bm)
            prev_triple = count_non_manifold_edges(bm)
            sheet_layer = layers[ATTR_FACE_SHEET_ID]
            region_layer = layers[ATTR_FACE_REGION_ID]
            orient_layer = layers[ATTR_FACE_ORIENT]
            zone_layer = layers[ATTR_FACE_ZONE]
            bevel_layer = layers[ATTR_FACE_BEVEL]
            uv_key_layer = layers[ATTR_FACE_UV]

            sel_faces = [f for f in bm.faces if f.select and not f.hide]
            sel_edges = [e for e in bm.edges if e.select and not e.hide]
            next_zone = max((int(f[zone_layer]) for f in bm.faces), default=0) + 1
            start_zone = next_zone
            used_fallback_mat = False
            new_faces = []
            last_rec = None
            op_mode = "CREATE_IN_EDIT"

            if sel_faces:
                # Context 1: Convert selected standalone planar face island(s) into pure-quad circular disc(s)
                lay_err = validate_faces_layouts(sel_faces, layers, layout, sheets)
                if lay_err:
                    return {"ok": False, "error": lay_err}
                islands = split_face_islands(sel_faces, by_verts=True)
                op_mode = "FACE_TO_DISC"
                for island in islands:
                    # Reject if welded to unselected faces so we don't rip open surrounding topology
                    iset = set(island)
                    if any(any(lf not in iset for lf in e.link_faces) for f in island for e in f.edges):
                        return {
                            "ok": False,
                            "error": "选中面片与未选中面焊接在一起，请先分离为独立面片再转为圆形面片",
                        }
                    planarity = analyze_island_planarity(island, mw, normal_dot_tol=0.98, plane_dist_tol_m=1e-3)
                    if not planarity["is_planar"]:
                        return {"ok": False, "error": "仅支持将平坦独立面片转换为圆形面片"}

                    src_f = next((f for f in island if int(f[region_layer]) > 0), island[0])
                    src_sid = int(src_f[sheet_layer])
                    src_rid = int(src_f[region_layer])
                    src_orient = int(src_f[orient_layer])
                    src_uv_key = int(src_f[uv_key_layer])
                    src_mat = int(src_f.material_index)
                    src_smooth = bool(src_f.smooth)

                    if src_rid > 0 and layout is not None:
                        eff_sid, eff_rid, eff_mat = src_sid, src_rid, src_mat
                    else:
                        eff_sid, eff_rid = sid, rid
                        eff_mat = fallback_mat_idx if (fallback_mat_idx is not None and rid > 0) else src_mat
                        if fallback_mat_idx is not None and rid > 0:
                            used_fallback_mat = True

                    # Compute planar bounding box for inscribed radius and exact center
                    n_vec = planarity["normal"]
                    # Pick edge direction from first face as hint_u for clean alignment
                    e0 = src_f.edges[0]
                    hint_u = (mw @ e0.verts[1].co) - (mw @ e0.verts[0].co)
                    tu, tv, _n = build_ortho_basis(tuple(n_vec), hint_u=tuple(hint_u))
                    tu_v, tv_v = Vector(tu), Vector(tv)

                    all_verts = list({v for f in island for v in f.verts})
                    pts_w = [mw @ v.co for v in all_verts]
                    u_vals = [p.dot(tu_v) for p in pts_w]
                    v_vals = [p.dot(tv_v) for p in pts_w]
                    span_u = max(u_vals) - min(u_vals)
                    span_v = max(v_vals) - min(v_vals)
                    inscribed_r = 0.5 * min(span_u, span_v)
                    if inscribed_r < 1e-4:
                        return {"ok": False, "error": "选中面片尺寸退化，无法转为圆形面片"}

                    use_r = float(radius_m) if (radius_m is not None and float(radius_m) > 1e-4) else inscribed_r
                    rec = compute_quad_disc_recipe(use_r, segments=segments, flip_normal=flip_normal)

                    u_mid = 0.5 * (min(u_vals) + max(u_vals))
                    v_mid = 0.5 * (min(v_vals) + max(v_vals))
                    center = tu_v * u_mid + tv_v * v_mid + n_vec * planarity["plane_offset"]

                    remove_replaced_island(bm, island)
                    bm_verts = [bm.verts.new(mw_inv @ (center + tu_v * x + tv_v * y)) for x, y in rec["verts_2d"]]
                    for f_ids in rec["faces"]:
                        nf = bm.faces.new([bm_verts[idx] for idx in f_ids])
                        nf[bevel_layer] = BEVEL_KIND_DISC
                        nf[zone_layer] = next_zone
                        nf.smooth = src_smooth
                        if eff_rid > 0:
                            nf[sheet_layer] = eff_sid
                            nf[region_layer] = eff_rid
                            nf[orient_layer] = src_orient
                            if src_uv_key and not uv_layer_name:
                                nf[uv_key_layer] = src_uv_key
                            if eff_mat is not None:
                                nf.material_index = eff_mat
                        new_faces.append(nf)
                    next_zone += 1
                    last_rec = rec

            elif sel_edges:
                # Context 2: Selected closed circular edge loop -> fill with flush pure-quad disc
                raw_chains, err = _extract_ordered_edge_chains(sel_edges)
                if err:
                    return {"ok": False, "error": err}
                closed_chains = [(vs, closed) for vs, closed in raw_chains if closed and len(vs) >= 6]
                if not closed_chains:
                    return {"ok": False, "error": "请选中独立平面面片，或选中一条闭合圆形边环来生成圆形面片"}

                op_mode = "FILL_LOOP_DISC"
                for verts, _is_closed in closed_chains:
                    pts = [tuple(mw @ v.co) for v in verts]
                    fit = fit_circle_from_loop_points(pts)
                    _check_circle_fit(fit)
                    vset = set(verts)
                    adj_faces = {
                        f for e in sel_edges
                        if e.verts[0] in vset and e.verts[1] in vset
                        for f in e.link_faces if f.is_valid
                    }
                    if adj_faces:
                        nsum = sum((metric_face_normal(af, mw) for af in adj_faces), Vector((0.0, 0.0, 0.0)))
                        plane_n = nsum.normalized() if nsum.length > 1e-6 else Vector(fit["normal"])
                    else:
                        plane_n = Vector(fit["normal"])

                    use_r = float(radius_m) if (radius_m is not None and float(radius_m) > 1e-4) else fit["radius_m"]
                    use_segs = len(verts) if len(verts) % 2 == 0 and len(verts) >= 8 else segments
                    rec = compute_quad_disc_recipe(use_r, segments=use_segs, flip_normal=flip_normal)
                    c_vec = Vector(fit["center"])
                    hint_u = (mw @ verts[0].co) - c_vec
                    tu, tv, _n = build_ortho_basis(tuple(plane_n), hint_u=tuple(hint_u))
                    tu_v, tv_v = Vector(tu), Vector(tv)

                    bm_verts = [bm.verts.new(mw_inv @ (c_vec + tu_v * x + tv_v * y)) for x, y in rec["verts_2d"]]
                    for f_ids in rec["faces"]:
                        nf = bm.faces.new([bm_verts[idx] for idx in f_ids])
                        nf[bevel_layer] = BEVEL_KIND_DISC
                        nf[zone_layer] = next_zone
                        if rid > 0:
                            nf[sheet_layer] = sid
                            nf[region_layer] = rid
                            if fallback_mat_idx is not None:
                                nf.material_index = fallback_mat_idx
                                used_fallback_mat = True
                        new_faces.append(nf)
                    next_zone += 1
                    last_rec = rec
            else:
                # Context 3: Edit Mode with empty selection -> create new disc at 3D cursor
                use_r = float(radius_m) if (radius_m is not None and float(radius_m) > 1e-4) else default_radius
                rec = compute_quad_disc_recipe(use_r, segments=segments, flip_normal=flip_normal)
                bm_verts = [bm.verts.new(p) for p in _cursor_vertices(context.scene, rec, mw_inv)]
                for f_ids in rec["faces"]:
                    nf = bm.faces.new([bm_verts[idx] for idx in f_ids])
                    nf[bevel_layer] = BEVEL_KIND_DISC
                    nf[zone_layer] = next_zone
                    if rid > 0:
                        nf[sheet_layer] = sid
                        nf[region_layer] = rid
                        if fallback_mat_idx is not None:
                            nf.material_index = fallback_mat_idx
                            used_fallback_mat = True
                    new_faces.append(nf)
                next_zone += 1
                last_rec = rec

            bm.normal_update()
            mapped = 0
            warnings = []
            assigned = [f for f in new_faces if f.is_valid and int(f[region_layer]) > 0]
            if layout is not None and assigned:
                rep = stage_sync(
                    obj,
                    bm,
                    layout,
                    assigned,
                    remainder_mode="STRICT_CROP",
                    repeat_mode=repeat_mode,
                    anchor_mode=anchor_mode,
                    uv_layer_name=uv_layer_name,
                    strip_scale_mode=strip_scale_mode,
                    keep_uv_in_01=keep_uv_in_01,
                    dissolve=False,
                    allow_cuts=False,
                    resize_mode="NONE",
                    sheet_layouts=sheets,
                )
                mapped = int(rep.get("mapped_faces", 0))
                warnings = list(rep.get("warnings", []))

            final_faces = [f for f in bm.faces if f.is_valid and start_zone <= int(f[zone_layer]) < next_zone]
            verify_post_build_integrity(bm, prev_triple, final_faces, layers, layout, uv_layer_name=uv_layer_name)
            select_modeling_result(bm, "FACE", final_faces or new_faces)
            _commit_modeling(obj, bm, img, uv_layer_name, fallback_mat_idx if used_fallback_mat else None)
            return {
                "ok": True,
                "mode": op_mode,
                "object_name": obj.name,
                "face_count": len(final_faces or new_faces),
                "radius_m": round(last_rec["radius_m"], 6),
                "diameter_m": round(last_rec["diameter_m"], 6),
                "segments": last_rec["segments"],
                "mapped_faces": mapped,
                "mapped_uv": bool(layout is not None and mapped > 0),
                "warnings": warnings,
            }
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


def _check_circle_fit(fit):
    """Validate the live metric boundary even for previously tagged circles."""
    radius = fit["radius_m"]
    if fit["max_plane_dev_m"] > max(1e-5, radius * 1e-4) or fit["max_rel_dev"] > 0.005:
        raise ValueError("边界已失圆或不共面，请检查非均匀缩放与顶点位置")


def _classify_circular_island(island, mw, bevel_layer):
    """
    Analyze a face island and classify it as either:
      - `kind == "RING"`: planar circular annulus (2 concentric boundary loops -> inner & outer radius)
      - `kind == "DISC"`: planar circular disc (1 circular boundary loop -> outer radius)
      - `None`: not a recognizable circular ring or disc.
    """
    if not island:
        return None
    iset = set(island)
    loops = extract_island_boundary_loops(iset)
    if not loops:
        return None

    bevel_vals = {int(f[bevel_layer]) for f in island} if bevel_layer is not None else set()
    nsum = sum((metric_face_normal(f, mw) for f in island), Vector((0.0, 0.0, 0.0)))
    face_n = nsum.normalized() if nsum.length > 1e-6 else Vector((0.0, 0.0, 1.0))

    if len(loops) == 2:
        fits = []
        for l_verts, _l_edges in loops:
            if len(l_verts) < 6:
                return None
            try:
                fits.append(fit_circle_from_loop_points([tuple(mw @ v.co) for v in l_verts]))
            except ValueError:
                return None
        fits.sort(key=lambda d: d["radius_m"])
        inner_fit, outer_fit = fits[0], fits[1]
        if outer_fit["radius_m"] - inner_fit["radius_m"] <= 1e-4:
            return None
        c_in = Vector(inner_fit["center"])
        c_out = Vector(outer_fit["center"])
        if (c_out - c_in).length > max(1e-5, 0.001 * inner_fit["radius_m"]):
            return None
        try:
            _check_circle_fit(inner_fit)
            _check_circle_fit(outer_fit)
        except ValueError:
            if BEVEL_KIND_RING in bevel_vals:
                raise
            return None
        if not analyze_island_planarity(island, mw)["is_planar"]:
            return None
        return {
            "kind": "RING",
            "faces": list(island),
            "verts": list({v for f in island for v in f.verts}),
            "center": 0.5 * (c_in + c_out),
            "normal": face_n,
            "inner_radius_m": inner_fit["radius_m"],
            "outer_radius_m": outer_fit["radius_m"],
            "width_m": outer_fit["radius_m"] - inner_fit["radius_m"],
        }

    if len(loops) == 1:
        l_verts, _l_edges = loops[0]
        if len(l_verts) < 6:
            return None
        try:
            fit = fit_circle_from_loop_points([tuple(mw @ v.co) for v in l_verts])
        except ValueError:
            return None
        if BEVEL_KIND_RING in bevel_vals:
            return None  # open arc
        try:
            _check_circle_fit(fit)
        except ValueError:
            if BEVEL_KIND_DISC in bevel_vals:
                raise
            return None
        if not analyze_island_planarity(island, mw)["is_planar"]:
            return None
        return {
            "kind": "DISC",
            "faces": list(island),
            "verts": list({v for f in island for v in f.verts}),
            "center": Vector(fit["center"]),
            "normal": face_n,
            "radius_m": fit["radius_m"],
        }

    return None


def _align_normal_quat(src_normal, dst_normal):
    """Return minimal rotation Quaternion aligning `src_normal` to `dst_normal`."""
    sn = src_normal.normalized()
    dn = dst_normal.normalized()
    dot = max(-1.0, min(1.0, sn.dot(dn)))
    if dot > 1.0 - 1e-6:
        return Quaternion((1.0, 0.0, 0.0, 0.0))
    if dot < -1.0 + 1e-6:
        # 180-degree flip around an arbitrary orthogonal in-plane axis
        axis = Vector((1.0, 0.0, 0.0)) if abs(sn.x) < 0.9 else Vector((0.0, 1.0, 0.0))
        axis = (axis - sn * axis.dot(sn)).normalized()
        return Quaternion(axis, math.pi)
    return sn.rotation_difference(dn)


def _commit_match(changes, make_single_user, warnings):
    """Detach only meshes that will actually change, after all geometry checks."""
    with ExitStack() as rollback:
        for obj, _, _ in changes:
            if obj.data.users <= 1:
                continue
            if make_single_user:
                detached, _, original = detach_linked_mesh_if_requested(obj, True)
                if detached:
                    rollback.callback(restore_linked_mesh_copy, obj, original)
            else:
                count, _ = count_mesh_instances(obj)
                warnings.append(f"{obj.name} 的修改影响 {count} 个共享实例")
        commit_group(changes)
        rollback.pop_all()


def _check_match_result(faces, mw, bevel_layer, target_radius, target_center, expected_kind):
    """Validate the staged world-space result before synchronizing or committing it."""
    result = _classify_circular_island(faces, mw, bevel_layer)
    if not result or result["kind"] != expected_kind:
        raise ValueError("匹配后无法识别完整的圆形边界，已取消操作")
    key = "inner_radius_m" if expected_kind == "RING" else "radius_m"
    tol = max(1e-5, target_radius * 1e-4)
    if abs(result[key] - target_radius) > tol or (result["center"] - target_center).length > tol:
        raise ValueError("匹配后的圆心或半径偏差过大，已取消操作")


def match_ring_and_disc(
    context,
    objs,
    layout,
    *,
    direction="DISC_TO_RING",
    align_plane=True,
    make_single_user=False,
    uv_layer_name="",
    repeat_mode="REPEAT",
    anchor_mode="START",
    strip_scale_mode="KEEP_ASPECT",
    keep_uv_in_01=True,
):
    """
    Bidirectionally match a circular Trim ring A and a circular disc B:
      - `direction == "DISC_TO_RING"` (圆片 B -> 圆环 A):
          Keep Ring A and its 2-way tiling UV 100% untouched. Move & scale Disc B to match
          Ring A's exact inner diameter, then re-sync Disc B's UV to exact pixel density.
      - `direction == "RING_TO_DISC"` (圆环 A -> 圆片 B):
          Keep Disc B's geometry untouched. Move Ring A to Disc B's center and adjust Ring A's
          inner radius to Disc B's exact outer radius while preserving Ring A's physical width,
          then re-sync Ring A's 2-way tiling UV and confirm Disc B's pixel-density UV.

    Supports BOTH:
      - Single mesh object containing Ring A + Disc B islands (Edit Mode or Object Mode)
      - Two separate mesh objects (Ring A object + Disc B object, Object Mode or Multi-Edit Mode).
    """
    dir_mode = str(direction or "DISC_TO_RING").upper()
    if dir_mode not in ("DISC_TO_RING", "RING_TO_DISC"):
        return {"ok": False, "error": f"不支持的匹配方向: {direction}"}

    mesh_objs = [ob for ob in (objs or ()) if ob is not None and ob.type == "MESH"]
    if not mesh_objs:
        return {"ok": False, "error": "请先选中包含圆环与圆形面片的网格物体"}
    if len(mesh_objs) > 2:
        return {"ok": False, "error": "一次仅支持匹配 1 个圆环与 1 个圆形面片（请最多选中 2 个网格物体）"}

    sheets = build_sheet_layout_map()
    matrices = {}
    for ob in mesh_objs:
        mw, mw_inv, mat_err = check_non_singular_metric_matrix(ob, "匹配环圆")
        if mat_err:
            return {"ok": False, "error": mat_err}
        matrices[ob] = (mw, mw_inv)

    # Open drafts for the 1 or 2 participating objects
    try:
        with ExitStack() as drafts:
            bm_by_obj = {}
            layers_by_obj = {}
            prev_triple_by_obj = {}
            for ob in mesh_objs:
                bm = drafts.enter_context(draft(ob))
                bm_by_obj[ob] = bm
                layers_by_obj[ob] = ensure_bmesh_layers(bm)
                prev_triple_by_obj[ob] = count_non_manifold_edges(bm)

            # Collect candidate rings and discs across all participating objects
            rings = []
            discs = []
            for ob in mesh_objs:
                bm = bm_by_obj[ob]
                layers = layers_by_obj[ob]
                mw = matrices[ob][0]
                all_islands = split_face_islands(list(bm.faces), by_verts=False)
                if ob.mode == "EDIT":
                    selected_islands = [isl for isl in all_islands if any(f.select for f in isl)]
                    # If user selected nothing in single-object mode, or selected nothing in one of 2 objects,
                    # inspect all islands in that object for frictionless 1-click matching.
                    candidate_islands = selected_islands if selected_islands else all_islands
                else:
                    candidate_islands = all_islands

                for isl in candidate_islands:
                    info = _classify_circular_island(isl, mw, layers[ATTR_FACE_BEVEL])
                    if info is None:
                        continue
                    info["obj"] = ob
                    if info["kind"] == "RING":
                        rings.append(info)
                    else:
                        discs.append(info)

            if len(rings) != 1 or len(discs) != 1:
                return {
                    "ok": False,
                    "error": (
                        f"需要恰好 1 个圆环与 1 个圆形面片（当前识别到圆环 {len(rings)} 个、圆形面片 {len(discs)} 个），"
                        "请同时选中两者后重试"
                    ),
                }

            ring = rings[0]
            disc = discs[0]
            ring_obj = ring["obj"]
            disc_obj = disc["obj"]
            ring_mw, ring_inv = matrices[ring_obj]
            disc_mw, disc_inv = matrices[disc_obj]

            warnings = []
            modified_objs = []
            mapped_faces = 0

            def sync_matched(obj, faces, *, ring=False):
                layers = layers_by_obj[obj]
                assigned = [f for f in faces if f.is_valid and int(f[layers[ATTR_FACE_REGION_ID]]) > 0]
                if not assigned:
                    return 0
                error = validate_faces_layouts(assigned, layers, layout, sheets)
                if error:
                    raise ValueError(error)
                report = stage_sync(
                    obj, bm_by_obj[obj], layout, assigned, remainder_mode="STRICT_CROP",
                    repeat_mode=repeat_mode, anchor_mode=anchor_mode, uv_layer_name=uv_layer_name,
                    strip_scale_mode=strip_scale_mode, keep_uv_in_01=keep_uv_in_01,
                    dissolve=False, allow_cuts=ring, resize_mode="NONE", sheet_layouts=sheets,
                )
                for message in report["warnings"]:
                    if message not in warnings:
                        warnings.append(message)
                return report["mapped_faces"]

            if dir_mode == "DISC_TO_RING":
                # Move & scale Disc B to match Ring A's exact inner diameter; Ring A stays 100% untouched!
                target_r = ring["inner_radius_m"]
                scale_factor = target_r / max(disc["radius_m"], 1e-6)
                rot_q = _align_normal_quat(disc["normal"], ring["normal"]) if align_plane else Quaternion((1, 0, 0, 0))
                target_n = ring["normal"] if align_plane else disc["normal"]
                target_c = ring["center"] if align_plane else disc["center"]

                for v in disc["verts"]:
                    p_w = disc_mw @ v.co
                    rel = rot_q @ (p_w - disc["center"])
                    rel_n = target_n * rel.dot(target_n)
                    rel_plane = rel - rel_n
                    new_p_w = target_c + rel_plane * scale_factor + rel_n
                    v.co = disc_inv @ new_p_w

                final_radius = target_r
            else:
                # RING_TO_DISC: Dissolve old collinear radial autocuts first so radial resizing moves only
                # true circle vertices cleanly without kinking mid-chord split points.
                ring_bm = bm_by_obj[ring_obj]
                ring_layers = layers_by_obj[ring_obj]
                _rem_r, merged_r = dissolve_ring_autocuts(
                    ring_bm, set(ring["faces"]), ring_layers[ATTR_EDGE_AUTOCUT], ring_mw
                )
                ring_faces_live = [f for f in ring["faces"] if f.is_valid]
                r_seen = set(ring_faces_live)
                for mf in merged_r:
                    if mf not in r_seen:
                        mf[ring_layers[ATTR_FACE_BEVEL]] = BEVEL_KIND_RING
                        ring_faces_live.append(mf)
                        r_seen.add(mf)
                ring_verts_live = list({v for f in ring_faces_live for v in f.verts})

                target_inner_r = disc["radius_m"]
                orig_inner_r = ring["inner_radius_m"]
                rot_q = _align_normal_quat(ring["normal"], disc["normal"]) if align_plane else Quaternion((1, 0, 0, 0))
                target_n = disc["normal"] if align_plane else ring["normal"]
                target_c = disc["center"] if align_plane else ring["center"]

                for v in ring_verts_live:
                    p_w = ring_mw @ v.co
                    rel = rot_q @ (p_w - ring["center"])
                    rel_n = target_n * rel.dot(target_n)
                    radial = rel - rel_n
                    r_old = radial.length
                    if r_old < 1e-7:
                        continue
                    r_new = max(1e-4, target_inner_r + (r_old - orig_inner_r))
                    new_p_w = target_c + radial.normalized() * r_new + rel_n
                    v.co = ring_inv @ new_p_w

                for f in ring_faces_live:
                    f[ring_layers[ATTR_FACE_BEVEL]] = BEVEL_KIND_RING
                ring_bm.normal_update()

                _check_match_result(
                    ring_faces_live, ring_mw, ring_layers[ATTR_FACE_BEVEL], target_inner_r, target_c, "RING"
                )
                mapped_faces += sync_matched(ring_obj, ring_faces_live, ring=True)
                final_radius = target_inner_r

            # The disc is remapped in either direction, even when only the ring moved.
            disc_bm = bm_by_obj[disc_obj]
            disc_layers = layers_by_obj[disc_obj]
            for f in disc["faces"]:
                f[disc_layers[ATTR_FACE_BEVEL]] = BEVEL_KIND_DISC
            disc_bm.normal_update()
            if dir_mode == "DISC_TO_RING":
                _check_match_result(
                    disc["faces"], disc_mw, disc_layers[ATTR_FACE_BEVEL], target_r, target_c, "DISC"
                )
            disc_mapped = sync_matched(disc_obj, disc["faces"])
            mapped_faces += disc_mapped

            if dir_mode == "RING_TO_DISC":
                check_faces = [
                    f for f in ring_bm.faces if f[ring_layers[ATTR_FACE_BEVEL]] == BEVEL_KIND_RING
                ]
                verify_post_build_integrity(
                    ring_bm, prev_triple_by_obj[ring_obj], check_faces, ring_layers,
                    layout, uv_layer_name=uv_layer_name,
                )
                modified_objs.append((ring_obj, ring_bm, ()))
            if dir_mode == "DISC_TO_RING" or disc_mapped:
                verify_post_build_integrity(
                    disc_bm, prev_triple_by_obj[disc_obj], disc["faces"], disc_layers,
                    layout, uv_layer_name=uv_layer_name,
                )
                if dir_mode == "DISC_TO_RING" or disc_obj != ring_obj:
                    modified_objs.append((disc_obj, disc_bm, ()))

            _commit_match(modified_objs, make_single_user, warnings)
            return {
                "ok": True,
                "direction": dir_mode,
                "ring_object": ring_obj.name,
                "disc_object": disc_obj.name,
                "matched_radius_m": round(final_radius, 6),
                "matched_diameter_m": round(2.0 * final_radius, 6),
                "ring_width_m": round(ring["width_m"], 6),
                "mapped_faces": mapped_faces,
                "mapped_uv": bool(layout is not None and mapped_faces > 0),
                "warnings": warnings,
            }
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}
