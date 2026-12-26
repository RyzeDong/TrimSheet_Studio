"""Pending structural cuts live outside .blend. Never apply them on rule save."""

import json
import bpy
from ..schema.mesh_attrs import ensure_bmesh_layers
from ..schema.layout_schema import get_region_by_id
from ..schema.rules import height
from .transaction import draft, metric_matrix, commit_group, material_slot, unit_scale
from .layout_service import (
    get_image_sheet_id,
    get_layout,
    ensure_trim_material_for_image,
    build_sheet_layout_map,
)
from .ring_topology import get_quad_frame, trace_quad_ring
from .slice_engine import split_ring, stage_sync, check_quads

_PENDING = {}


def pending(obj):
    return _PENDING.get(obj.as_pointer()) if obj else None


def cancel(obj):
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


def propose(obj, bm, faces, reg, layout, img, uv_name, material):
    requested = height(reg)
    if requested is None and not reg.get("rules") and reg.get("tile_mode") == "TILE_U":
        w, h = reg["physical_size_m"]
        if (
            w >= h * 10
            and h > 0
            and all(
                len(f.verts) == 4 and get_quad_frame(f, metric_matrix(obj))["len_v"] > 2 * h
                for f in faces
            )
        ):
            requested = h
    if requested is None:
        return None
    mw = metric_matrix(obj)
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
    )
    result = _evaluate(obj, item, False)
    if result["ok"]:
        _PENDING[obj.as_pointer()] = item
    result.pop("segments", None)
    return result


def _evaluate(obj, item, commit):
    img = bpy.data.images.get(item["image"])
    if not img or img.as_pointer() != item["image_ptr"]:
        raise ValueError("原图组已失效，请重新选择")
    layout = get_layout(img)
    with draft(obj) as bm:
        if item["key"] != signature(obj, bm, layout):
            raise ValueError("模型或规则已变化，请重新选择区块以刷新预览")
        layers = ensure_bmesh_layers(bm)
        reg = get_region_by_id(layout, item["rid"])
        requested = item["height"]
        mw = metric_matrix(obj)
        sid = get_image_sheet_id(img, persist=commit)
        bm.faces.ensure_lookup_table()
        chosen = {bm.faces[i] for i in item["indices"]}
        previous = {f: set(f.verts) for f in bm.faces if len(f.verts) != 4}
        if any(e[layers["tss_autocut"]] for f in chosen for e in f.edges):
            raise ValueError("请先撤回所选面上的自动切线，再生成结构条带")
        lower = []
        segments = []
        zone = layers["tss_zone"]
        new_zone = max((f[zone] for f in bm.faces), default=0) + 1
        while chosen:
            f = next(iter(chosen))
            ring = trace_quad_ring(f, "V", mw)
            t = requested / get_quad_frame(f, mw)["len_v"]
            for e, a, b in ring["edges"]:
                if abs(((mw @ b.co) - (mw @ a.co)).length * t - requested) > 0.0001:
                    raise ValueError("相邻边高度不一致，无法安全生成等高条带")
            if any(e[layers["tss_lock"]] for e, _, _ in ring["edges"]):
                raise ValueError("结构切线需要穿过锁边，请先核对选择范围")
            if any(e[layers["tss_autocut"]] for face in ring["faces"] for e in face.edges):
                raise ValueError("请先撤回相邻面上的自动切线，再生成结构条带")
            sheets = build_sheet_layout_map()
            for face in ring["faces"]:
                old = get_region_by_id(
                    sheets.get(face[layers["tss_sheet_id"]]), face[layers["tss_region_id"]]
                )
                if old and old.get("rules") and old["rules"]["role"] != "TILE_UV":
                    raise ValueError("结构切线会穿过已有的固定装饰或图案，请在墙面上分配")
            for parent, (bottom, top) in split_ring(ring, [t], layers, structural=True).items():
                edge = next(e for e in bottom.edges if top in e.link_faces)
                segments.append(tuple(obj.matrix_world @ v.co for v in edge.verts))
                # The upper wall retains its interpolated UVs, but its old size snapshot
                # no longer describes the shortened face. Keep the two design zones distinct.
                for child, fraction in ((bottom, t), (top, 1 - t)):
                    if child[layers["tss_region_id"]]:
                        fr = get_quad_frame(child, mw, child[layers["tss_orient"]])
                        child[layers["tss_synced_len_u"]] = fr["len_u"]
                        child[layers["tss_synced_len_v"]] = fr["len_v"]
                        child[layers["tss_design_height"]] *= fraction
                if parent in chosen or bottom[layers["tss_region_id"]]:
                    bottom[zone] = new_zone
                    new_zone += 1
                if parent in chosen:
                    chosen.remove(parent)
                    bottom[layers["tss_region_id"]] = reg["id"]
                    bottom[layers["tss_sheet_id"]] = sid
                    bottom[layers["tss_uv_key"]] = 0
                    bottom[layers["tss_orient"]] = 0
                    bottom[layers["tss_design_height"]] = 0
                    lower.append(bottom)
        check_quads(bm, previous)
        materials = ()
        if commit and item["material"]:
            slot, materials = material_slot(obj, ensure_trim_material_for_image(img, item["uv"]))
            for f in lower:
                f.material_index = slot
        res = stage_sync(
            obj,
            bm,
            layout,
            lower,
            uv_layer_name=item["uv"],
            sheet_layouts=build_sheet_layout_map(),
            dissolve=False,
            remainder_mode="STRICT_CROP",
        )
        res["segments"].extend(segments)
        res["new_cut_edges"] += len(segments)
        res.update(
            pending=not commit,
            assigned_faces=len(lower),
            height_m=requested,
            planned_cut_segments=len(res["segments"]),
            material_assigned="",
        )
        if commit:
            commit_group([(obj, bm, materials)])
            res.pop("segments")
            cancel(obj)
        return res


def evaluate(obj, commit=False):
    try:
        return _evaluate(obj, pending(obj), commit)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
