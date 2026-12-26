"""Pending structural cuts live outside .blend. Never apply them on rule save."""

import json
import bpy
from ..schema.mesh_attrs import (
    ATTR_FACE_SHEET_ID,
    ATTR_FACE_REGION_ID,
    ATTR_FACE_ORIENT,
    ATTR_FACE_ZONE,
    ATTR_FACE_WEIGHT,
    ATTR_FACE_SYNCED_U,
    ATTR_FACE_SYNCED_V,
    ATTR_FACE_UV,
    ATTR_EDGE_AUTOCUT,
    ATTR_EDGE_LOCK,
    ensure_bmesh_layers,
)
from ..schema.layout_schema import get_region_by_id
from ..schema.rules import height, effective_rules
from .transaction import draft, metric_matrix, commit_group, material_slot, unit_scale
from .layout_service import (
    get_image_sheet_id,
    get_layout,
    ensure_trim_material_for_image,
    build_sheet_layout_map,
)
from .ring_topology import get_quad_frame, trace_quad_ring
from .quad_slicer import split_ring, stage_sync, check_quads

_PENDING = {}


def pending(obj):
    return _PENDING.get(obj.as_pointer()) if obj else None


def cancel(obj):
    if obj is None:
        return False
    return _PENDING.pop(obj.as_pointer(), None) is not None


@bpy.app.handlers.persistent
def clear_pending(*args):
    _PENDING.clear()


def signature(obj, bm, layout):
    bm.verts.index_update()
    active = obj.data.uv_layers.active
    return (
        obj.data.as_pointer(),
        unit_scale(),
        active.name if active else "",
        tuple(tuple(row) for row in obj.matrix_world),
        tuple(tuple(v.co) for v in bm.verts),
        tuple(tuple(v.index for v in f.verts) for f in bm.faces),
        json.dumps(layout, sort_keys=True),
    )


def propose(
    obj,
    bm,
    faces,
    reg,
    layout,
    img,
    uv_name,
    material,
    *,
    orient=None,
    keep_uv_in_01=True,
    strip_scale_mode="KEEP_ASPECT",
):
    requested = height(reg)
    mw = metric_matrix(obj)
    if requested is None and not reg.get("rules") and reg.get("tile_mode") == "TILE_U":
        w, h = reg["physical_size_m"]
        if (
            w >= h * 10
            and h > 0
            and all(
                len(f.verts) == 4 and get_quad_frame(f, mw)["len_v"] > 2 * h
                for f in faces
            )
        ):
            requested = h
    if requested is None:
        return None
    if not img or any(len(f.verts) != 4 for f in faces):
        raise ValueError("请选择有效图组和四边面")
    bm.faces.index_update()
    lengths = [get_quad_frame(f, mw)["len_v"] for f in faces]
    if any(h < requested - 1e-5 for h in lengths):
        raise ValueError("选区低于固定高度，无法保护外轮廓")
    if all(abs(h - requested) <= 1e-5 for h in lengths):
        return None
    if any(h - requested <= 1e-5 for h in lengths):
        raise ValueError("请将已适配的面与待切分面分开选择")
    item = dict(
        indices=[f.index for f in faces],
        rid=reg["id"],
        image=img.name,
        key=signature(obj, bm, layout),
        image_ptr=img.as_pointer(),
        uv=uv_name,
        material=material,
        height=requested,
        orient=0 if orient is None else int(orient),
        keep_uv_in_01=bool(keep_uv_in_01),
        strip_scale_mode=str(strip_scale_mode or "KEEP_ASPECT"),
    )
    result = _evaluate(obj, item, False)
    if result["ok"]:
        _PENDING[obj.as_pointer()] = item
    result.pop("segments", None)
    return result


def _evaluate(obj, item, commit):
    if item is None:
        raise ValueError("当前物体没有待确认的条带预览")
    img = bpy.data.images.get(item["image"])
    if not img or img.as_pointer() != item["image_ptr"]:
        raise ValueError("原图组已失效，请重新选择")
    layout = get_layout(img)
    with draft(obj) as bm:
        if item["key"] != signature(obj, bm, layout):
            raise ValueError("模型或规则已变化，请重新选择区块以刷新预览")
        layers = ensure_bmesh_layers(bm)
        reg = get_region_by_id(layout, item["rid"])
        if reg is None:
            raise ValueError("目标区块已删除，请重新选择")
        requested = item["height"]
        mw = metric_matrix(obj)
        sid = get_image_sheet_id(img, persist=commit)
        bm.faces.ensure_lookup_table()
        chosen = {bm.faces[i] for i in item["indices"]}
        previous = {f: set(f.verts) for f in bm.faces if len(f.verts) != 4}
        autocut_layer = layers[ATTR_EDGE_AUTOCUT]
        lock_layer = layers[ATTR_EDGE_LOCK]
        sheet_layer = layers[ATTR_FACE_SHEET_ID]
        region_layer = layers[ATTR_FACE_REGION_ID]
        orient_layer = layers[ATTR_FACE_ORIENT]
        zone_layer = layers[ATTR_FACE_ZONE]
        weight_layer = layers[ATTR_FACE_WEIGHT]
        sync_u_layer = layers[ATTR_FACE_SYNCED_U]
        sync_v_layer = layers[ATTR_FACE_SYNCED_V]
        uv_key_layer = layers[ATTR_FACE_UV]

        if any(e[autocut_layer] for f in chosen for e in f.edges):
            raise ValueError("请先撤回所选面上的自动切线，再生成结构条带")

        sheets = build_sheet_layout_map()
        lower = []
        segments = []
        new_zone = max((f[zone_layer] for f in bm.faces), default=0) + 1
        while chosen:
            f = next(iter(chosen))
            ring = trace_quad_ring(f, "V", mw)
            if ring is None:
                raise ValueError("无法识别四边面环带")
            t = requested / get_quad_frame(f, mw)["len_v"]
            for e, a, b in ring["edges"]:
                if abs(((mw @ b.co) - (mw @ a.co)).length * t - requested) > 0.0001:
                    raise ValueError("相邻边高度不一致，无法安全生成等高条带")
            if any(e[lock_layer] for e, _, _ in ring["edges"]):
                raise ValueError("结构切线需要穿过锁边，请先核对选择范围")
            if any(e[autocut_layer] for face in ring["faces"] for e in face.edges):
                raise ValueError("请先撤回相邻面上的自动切线，再生成结构条带")
            for face in ring["faces"]:
                old = get_region_by_id(sheets.get(face[sheet_layer]), face[region_layer])
                if old and effective_rules(old)["role"] != "TILE_UV":
                    raise ValueError("结构切线会穿过已有的固定装饰或图案，请在墙面上分配")
            for parent, (bottom, top) in split_ring(ring, [t], layers, structural=True).items():
                edge = next(e for e in bottom.edges if top in e.link_faces)
                segments.append(tuple(obj.matrix_world @ v.co for v in edge.verts))
                # The upper wall retains its interpolated UVs, but its old size snapshot
                # no longer describes the shortened face. Keep the two design zones distinct.
                for child, fraction in ((bottom, t), (top, 1.0 - t)):
                    if child[region_layer]:
                        fr = get_quad_frame(child, mw, child[orient_layer])
                        child[sync_u_layer] = fr["len_u"]
                        child[sync_v_layer] = fr["len_v"]
                        child[weight_layer] *= fraction
                if parent in chosen or bottom[region_layer]:
                    bottom[zone_layer] = new_zone
                    new_zone += 1
                if parent in chosen:
                    chosen.remove(parent)
                    bottom[region_layer] = reg["id"]
                    bottom[sheet_layer] = sid
                    bottom[uv_key_layer] = 0
                    bottom[orient_layer] = item.get("orient", 0)
                    bottom[weight_layer] = 0.0
                    lower.append(bottom)
        check_quads(bm, previous)
        materials = ()
        mat_name = ""
        if commit and item["material"]:
            mat = ensure_trim_material_for_image(img, item["uv"])
            slot, materials = material_slot(obj, mat)
            mat_name = mat.name if mat else ""
            for f in lower:
                f.material_index = slot
        sheets[sid] = layout
        res = stage_sync(
            obj,
            bm,
            layout,
            lower,
            uv_layer_name=item["uv"],
            sheet_layouts=sheets,
            dissolve=False,
            remainder_mode="STRICT_CROP",
            keep_uv_in_01=item.get("keep_uv_in_01", True),
            strip_scale_mode=item.get("strip_scale_mode", "KEEP_ASPECT"),
        )
        res["segments"].extend(segments)
        res["new_cut_edges"] += len(segments)
        res.update(
            pending=not commit,
            assigned_faces=len(lower),
            height_m=requested,
            planned_cut_segments=len(res["segments"]),
            material_assigned=mat_name,
        )
        if commit:
            commit_group([(obj, bm, materials)])
            res.pop("segments")
            cancel(obj)
        return res


def evaluate(obj, commit=False):
    if obj is None:
        return {"ok": False, "error": "目标物体无效"}
    try:
        return _evaluate(obj, pending(obj), commit)
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}
