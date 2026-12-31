"""Re-evaluate a Quick Turn end after a confirmed native translation."""
import bmesh

from ..schema.mesh_attrs import (
    ATTR_EDGE_AUTOCUT, ATTR_EDGE_LOCK, ATTR_EDGE_STRUCTURE, ATTR_FACE_REGION_ID, ATTR_FACE_RIM,
    ATTR_FACE_SHEET_ID, ATTR_FACE_UV, ensure_bmesh_layers,
)
from .layout_service import build_sheet_layout_map
from .modeling_preflight import (
    check_non_singular_metric_matrix, count_non_manifold_edges, find_turn_closure,
    verify_post_build_integrity,
)
from .ring_topology import _find_opposite_edge_oriented
from .transaction import commit_group, draft, metric_matrix
from .trim_modeling import (
    _cut_inset_corner, _select_turn_boundary_edge, _sync_or_fallback_uv,
    prepare_turn_end, select_modeling_result,
)


def inspect_tip(obj):
    """Read only a selected end and its periodic fragments after translation."""
    if obj.data.total_edge_sel != 1:
        return None
    bm = bmesh.from_edit_mesh(obj.data)
    tip = bm.select_history.active
    if not isinstance(tip, bmesh.types.BMEdge) or not tip.is_boundary or not tip.select or tip.hide:
        tip = next((e for e in bm.edges if e.select and not e.hide and e.is_boundary), None)
        if tip is None:
            return None
    cut = bm.edges.layers.int.get(ATTR_EDGE_AUTOCUT)
    linear = metric_matrix(obj).to_3x3()
    a, b = tip.verts
    width = (linear @ (a.co - b.co)).length
    edge, face, seen = tip, tip.link_faces[0], set()
    c, d = a, b
    while face not in seen and len(face.verts) == 4:
        seen.add(face)
        edge, c, d = _find_opposite_edge_oriented(face, edge, c, d)
        if not edge.is_contiguous:
            return None
        face = next(f for f in edge.link_faces if f != face)
        if not cut or not edge[cut]:
            break
    else:
        return None
    # A join needs three earlier corners. Follow only this chain, without
    # allocating a mesh snapshot for translations of shorter open paths.
    length = (linear @ (a.co - c.co)).length + width
    corners = 0
    while face not in seen and len(face.verts) == 4:
        seen.add(face)
        exits = [e for e in face.edges if e != edge and e.is_contiguous]
        if len(exits) != 1:
            break
        if any(v in edge.verts for v in exits[0].verts):
            corners += 1
            if corners == 3:
                return length, True
        edge = exits[0]
        face = next(f for f in edge.link_faces if f != face)
    return length, False


def _terminal_run(bm, layers, linear):
    edge, face, error = _select_turn_boundary_edge(bm)
    if error:
        raise ValueError(error)
    if any(len(v.link_edges) != 2 for v in edge.verts) or face.hide or face[layers[ATTR_FACE_RIM]]:
        raise ValueError("请选择未焊接的平面条带端边")
    face = prepare_turn_end(bm, edge, layers)
    a, b = edge.verts
    base, c, d = _find_opposite_edge_oriented(face, edge, a, b)
    step = linear @ (a.co - c.co)
    span = linear @ (b.co - a.co)
    ortho_tol = max(1e-4, span.length * 1e-4)
    if (step.length < 1e-5 or span.length < 1e-5 or abs(step.normalized().dot(span)) > ortho_tol
            or (linear @ (b.co - d.co) - step).length > ortho_tol
            or any(not e.is_boundary for e in face.edges if e != base)):
        raise ValueError("末端已倾斜或退化，请沿条带轴向移动")
    return edge, face, base, step, span.length


def _join_if_reached(bm, layers, mw, edge, face, base, step, width):
    # The attachment is the free side of the last square. Trace the same U
    # as the original turn, ignoring only this already-created last bar.
    if not base.is_contiguous or edge.seam or not edge.smooth or any(
        edge[layers[key]] for key in (ATTR_EDGE_LOCK, ATTR_EDGE_STRUCTURE)
    ):
        return None
    corner = next(f for f in base.link_faces if f != face)
    if len(corner.verts) != 4 or corner.hide:
        return None
    incoming = [e for e in corner.edges if e != base and not e.is_boundary]
    if len(incoming) != 1 or not incoming[0].is_contiguous:
        return None
    inner = next((v for v in base.verts if v in incoming[0].verts), None)
    if inner is None:
        return None
    outer = base.other_vert(inner)
    rail = next(e for e in corner.edges if e != base and outer in e.verts)
    if not rail.is_boundary:
        return None
    linear = mw.to_3x3()
    axis = (linear @ (outer.co - inner.co)).normalized()
    direction = step.normalized()
    offset = linear @ (outer.co - rail.verts[0].co)
    plan = dict(width_m=width, corner_axis_long=axis, bar_axis_long=direction,
                inset_edge_points=(None, offset))
    closure = find_turn_closure(corner, rail, plan, mw, layers, attached=base)
    if not closure:
        return None
    tolerance = min(.001, width * .01)
    delta = step.length - closure["gap"]
    # Match F9 AUTO closure: once the dragged end reaches or crosses past the
    # starting strip, clamp back to the inset corner and weld seamlessly.
    if delta < -tolerance:
        return None
    path = closure["path"]
    if any(f.material_index != face.material_index or any(f[layers[key]] != face[layers[key]]
           for key in (ATTR_FACE_SHEET_ID, ATTR_FACE_REGION_ID, ATTR_FACE_UV, ATTR_FACE_RIM)) for f in path):
        return None
    near, far, depth = closure["near"], closure["far"], closure["depth"]
    sides = [next(e for e in v.link_edges if other not in e.verts)
             for v, other in ((near, far), (far, near))]
    if any(e[layers[ATTR_EDGE_LOCK]] or e[layers[ATTR_EDGE_STRUCTURE]] or e.seam or not e.smooth
           for e in closure["face"].edges if near in e.verts or far in e.verts):
        return None
    pair, split = _cut_inset_corner(closure["face"], near, far, sides, (depth, depth), width, layers)
    tips = sorted(edge.verts, key=lambda v: (linear @ (v.co - inner.co)).dot(axis))
    # Deliberately weld just these two pairs, never a spatial neighbourhood.
    bmesh.ops.weld_verts(bm, targetmap=dict(zip(tips, pair)))
    bm.normal_update()
    seam = bm.edges.get(pair)
    if seam is None or not seam.is_contiguous:
        raise ValueError("无法建立双面共享接缝，已取消收口")
    return pair, set(split) | path | set(seam.link_faces), closure["gap"] + 2 * width


def edit_turn_tip(obj, layout, *, length=None, close=True, **options):
    """Use a private draft. A missed snap must not write or create an undo step."""
    mw, inverse, error = check_non_singular_metric_matrix(obj, "调节端边")
    if error:
        raise ValueError(error)
    with draft(obj) as bm:
        layers = ensure_bmesh_layers(bm)
        previous = count_non_manifold_edges(bm)
        edge, face, base, step, width = _terminal_run(bm, layers, mw.to_3x3())
        if length is not None:
            if length <= width + 1e-5:
                raise ValueError("外沿总长必须大于带宽")
            target = step.normalized() * (length - width)
            shift = inverse.to_3x3() @ (target - step)
            for v in edge.verts:
                v.co += shift
            step = target
            bm.normal_update()
        joined = _join_if_reached(bm, layers, mw, edge, face, base, step, width) if close else None
        if not joined and length is None:
            return False
        pair, faces, actual = joined or (tuple(edge.verts), {face}, length)
        mapped = [f for f in faces if f.is_valid and f[layers[ATTR_FACE_REGION_ID]]]
        if layout and mapped:
            _sync_or_fallback_uv(obj, bm, layers, layout, mapped, [], remainder_mode="STRICT_CROP",
                                 sheet_layouts=build_sheet_layout_map(), **options)
        verify_post_build_integrity(bm, previous, mapped, layers, layout, options.get("uv_layer_name", ""))
        end = bm.edges.get(pair)
        if not end or (not end.is_contiguous if joined else not end.is_boundary):
            raise ValueError("无法保留端边，已取消")
        select_modeling_result(bm, "EDGE", [end])
        commit_group([(obj, bm, ())])
        return actual
