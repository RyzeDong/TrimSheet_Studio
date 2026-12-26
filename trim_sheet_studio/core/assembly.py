"""Vertical courses and explicitly linked trim runs. Distances in metres."""

import json
import uuid
from collections import defaultdict
from contextlib import ExitStack

import bpy
from ..schema.mesh_attrs import ensure_bmesh_layers
from ..schema.layout_schema import get_region_by_id
from ..schema.rules import height
from .ring_topology import get_quad_frame
from .transaction import draft, commit_group, metric_matrix
from .slice_engine import stage_sync, dissolve_autocut_edges_in_bm, check_quads, recover_fit_zones
from .layout_service import build_sheet_layout_map

LINK_KEY = "tss_assembly_links"
EPS = 0.0001


def links():
    return json.loads(bpy.context.scene.get(LINK_KEY, "[]"))


def store_links(rows):
    bpy.context.scene[LINK_KEY] = json.dumps(rows)


def identity(obj):
    return obj.get("tss_member_id", "")


def zone_faces(bm, zone):
    layer = bm.faces.layers.int.get("tss_zone")
    if not zone or not layer:
        return []
    return [f for f in bm.faces if f[layer] == zone]


def member(obj, zone):
    if not identity(obj):
        obj["tss_member_id"] = uuid.uuid4().hex
    return [identity(obj), zone]


def link_regions(kind, entries, reverse=False):
    """entries are ordered (object, design zone) pairs, bottom-up or along U."""
    if kind not in ("HEIGHT", "RUN") or len(entries) < 2:
        raise ValueError("请选择至少两个设计区域")
    if reverse:
        entries = list(reversed(entries))
    rows = links()
    endpoints, bounds, trims = [], [], set()
    for obj, zone in entries:
        with draft(obj) as bm:
            faces = zone_faces(bm, zone)
            if not faces:
                raise ValueError(f"{obj.name} 缺少有效设计区")
            layers = ensure_bmesh_layers(bm)
            z = [(metric_matrix(obj) @ v.co).z for f in faces for v in f.verts]
            trims.update((f[layers["tss_sheet_id"]], f[layers["tss_region_id"]]) for f in faces)
            bounds.append((min(z), max(z)))
            endpoints.append(member(obj, zone))
    if len(set(map(tuple, endpoints))) != len(endpoints):
        raise ValueError("关联成员重复")
    if kind == "RUN" and len(trims) != 1:
        raise ValueError("连续铺设需要同一图组的同一区块")
    if any(r["kind"] == kind and any(k in r["members"] for k in endpoints) for r in rows):
        raise ValueError("区域已有同类关联，请先解除")
    gaps = [b[0] - a[1] for a, b in zip(bounds, bounds[1:])]
    if kind == "HEIGHT" and any(b[0] <= a[0] or b[1] <= a[1] for a, b in zip(bounds, bounds[1:])):
        raise ValueError("请按从下到上的顺序指定几何关联")
    record = dict(kind=kind, members=endpoints, gaps=gaps)
    rows.append(record)
    store_links(rows)
    return record


def unlink_regions(kind, entries):
    ids = [[identity(o), zone] for o, zone in entries]
    rows = links()
    removed = [r for r in rows if r["kind"] == kind and any(x in r["members"] for x in ids)]
    store_links([r for r in rows if r not in removed])
    return removed


def _members(group, row):
    result = []
    for uid, zone in row["members"]:
        objs = [o for o in group if identity(o) == uid]
        if len(objs) != 1:
            raise ValueError("关联物体已删除或标识重复，请重新关联")
        obj = objs[0]
        faces = zone_faces(group[obj], zone)
        if len(faces) != 1:
            raise ValueError(f"{obj.name} 的分区已改变，请重建关联")
        result.append((obj, faces[0]))
    return result


def _vertical(obj, f):
    m = metric_matrix(obj)
    fr = get_quad_frame(f, m)
    if not fr:
        return None
    z = [(m @ v.co).z for v in fr["corners"]]
    if abs(z[0] - z[1]) > EPS or abs(z[2] - z[3]) > EPS or z[3] - z[0] < EPS:
        return None
    if abs(z[3] - z[0] - fr["len_v"]) > EPS:
        return None
    return fr["edges"][0], fr["edges"][2], z[0], z[3]


def solve_heights(group, selected, sheets, relations):
    """Walk columns between protected boundaries. Share one displacement per vertex."""
    bounds, regions, bottoms, following, prior = {}, {}, {}, {}, {}
    locked = set()
    for obj, bm in group.items():
        layers = ensure_bmesh_layers(bm)
        for e in bm.edges:
            if e[layers["tss_lock"]]:
                locked.update(e.verts)
        for f in bm.faces:
            key = obj, f
            sid, rid = f[layers["tss_sheet_id"]], f[layers["tss_region_id"]]
            reg = get_region_by_id(sheets.get(sid), rid)
            if not reg or not reg.get("rules") or (reg["rules"]["role"] in ("FIT_LOCKED", "TILE_V", "TILE_U") and not height(reg)):
                locked.update(f.verts)
                continue
            fr = _vertical(obj, f)
            if not fr:
                if f in selected[obj] and height(reg):
                    raise ValueError(f"{obj.name} 需要直立且上下水平的墙面")
                locked.update(f.verts)
                continue
            bounds[key], regions[key] = fr, reg
            bottoms[fr[0]] = key
    for key, (_, top, _, _) in bounds.items():
        if top in bottoms:
            nxt = bottoms[top]
            following[key] = (nxt, 0.0)
            prior[nxt] = key
    for row in relations:
        if row["kind"] != "HEIGHT":
            continue
        members = _members(group, row)
        for a, b, gap in zip(members, members[1:], row["gaps"]):
            if a not in bounds or b not in bounds or a in following or b in prior:
                raise ValueError("几何关联边界与现有连接冲突")
            following[a] = (b, gap)
            prior[b] = a

    for key, (bottom, top, _, _) in bounds.items():
        if key not in following:
            locked.update(top.verts)
        if key not in prior:
            locked.update(bottom.verts)
    # A horizontal edge must remain level, including at a window return.
    changed = True
    while changed:
        changed = False
        for bottom, top, _, _ in bounds.values():
            for edge in (bottom, top):
                if any(v in locked for v in edge.verts) and not all(v in locked for v in edge.verts):
                    locked.update(edge.verts)
                    changed = True
    positions = {}
    visited = set()
    for start in bounds:
        if start in prior:
            continue
        part = []
        cur = start
        while cur:
            if cur in visited:
                raise ValueError("几何关联形成循环")
            visited.add(cur)
            part.append(cur)
            nxt, gap = following.get(cur, (None, 0.0))
            if (
                nxt is None
                or any(v in locked for v in bounds[cur][1].verts)
                or any(v in locked for v in bounds[nxt][0].verts)
            ):
                if any(f in selected[o] for o, f in part):
                    _solve_part(part, bounds, regions, following, group, positions, selected)
                part = []
            cur = nxt
    if len(visited) != len(bounds):
        raise ValueError("关联不是单向的墙体层次")
    for v, (obj, z) in positions.items():
        m = metric_matrix(obj)
        p = m @ v.co
        if abs(z - p.z) < 1e-6:
            continue
        if v in locked:
            raise ValueError(f"{obj.name} 的边界受保护")
        p.z = z
        v.co = m.inverted() @ p


def _solve_part(part, bounds, regions, following, group, positions, selected):
    lo = bounds[part[0]][2]
    hi = bounds[part[-1]][3]
    remaining = hi - lo - sum(following[k][1] for k in part[:-1])
    fixed, weights = {}, {}
    for k in part:
        obj, f = k
        reg = regions[k]
        current = bounds[k][3] - bounds[k][2]
        selected[obj].add(f)
        if reg["rules"]["stretch"]:
            layer = group[obj].faces.layers.float["tss_design_height"]
            if f[layer] <= 0:
                f[layer] = current
            weights[k] = f[layer]
        else:
            fixed[k] = height(reg) or current
            remaining -= fixed[k]
    total = sum(weights.values())
    if (not total and abs(remaining) > EPS) or (total and remaining <= EPS):
        raise ValueError(f"固定边界或门窗冲突，相差 {abs(remaining) * 100:.3g} cm")
    cursor = lo
    for key in part:
        h = fixed[key] if key in fixed else remaining * weights[key] / total
        for edge, z in zip(bounds[key][:2], (cursor, cursor + h)):
            for v in edge.verts:
                if v in positions and abs(positions[v][1] - z) > EPS:
                    raise ValueError("焊接边两侧的目标高度冲突")
                positions[v] = key[0], z
        cursor += h + following.get(key, (None, 0.0))[1]


def run_offsets(group, rows, selected):
    offsets = defaultdict(dict)
    for row in rows:
        if row["kind"] != "RUN":
            continue
        cursor = 0.0
        region = None
        for obj, f in _members(group, row):
            layers = ensure_bmesh_layers(group[obj])
            key = (f[layers["tss_sheet_id"]], f[layers["tss_region_id"]])
            if not key[1] or (region and key != region):
                raise ValueError("连续铺设的成员已更换区块，请解除或重建关联")
            region = key
            offsets[obj][f[layers["tss_zone"]]] = cursor
            selected[obj].add(f)
            cursor += get_quad_frame(f, metric_matrix(obj), f[layers["tss_orient"]])["len_u"]
    return offsets


def _components(objects, rows):
    """Group linked objects by mesh or explicit relation, also catching duplicate member IDs."""
    by_id, by_mesh, by_link = defaultdict(set), defaultdict(set), defaultdict(set)
    for obj in objects:
        if identity(obj):
            by_id[identity(obj)].add(obj)
        by_mesh[obj.data].add(obj)
    for i, row in enumerate(rows):
        for uid, _ in row["members"]:
            by_link[uid].add(i)
    remaining = set(objects)
    while remaining:
        queue = [remaining.pop()]
        component = set(queue)
        indices = set()
        while queue:
            obj = queue.pop()
            neighbors = by_mesh[obj.data].intersection(remaining)
            for i in by_link[identity(obj)] - indices:
                indices.add(i)
                for uid, _ in rows[i]["members"]:
                    neighbors.update(by_id[uid].intersection(remaining))
            queue.extend(neighbors)
            component.update(neighbors)
            remaining.difference_update(neighbors)
        yield component, [rows[i] for i in sorted(indices)]


def sync_groups(sid, layout, changed, preview=False, restrict=None, *, local=None, settings=None):
    """Preflight and publish independent groups separately."""
    settings = settings or {}
    sheets = build_sheet_layout_map()
    if sheets.get(sid, {}).get("ambiguous"):
        raise ValueError("图组标识重复，请先修正复制的图组")
    sheets[sid] = layout
    props = bpy.context.scene.tss_settings
    report = {"updated": [], "skipped": [], "preview": preview, "cuts": {}}
    report["plans"] = {}
    if not changed:
        return report
    objects = [
        o
        for o in bpy.data.objects
        if o.type == "MESH"
        and o.users_scene
        and (o.data.attributes.get("tss_sheet_id") or o.mode == "EDIT" or identity(o))
    ]
    all_links = []
    for scene in bpy.data.scenes:
        for row in json.loads(scene.get(LINK_KEY, "[]")):
            if row not in all_links:
                all_links.append(row)
    for component, rows in _components(objects, all_links):
        if restrict is not None and not component.intersection(restrict):
            continue
        names = sorted(o.name for o in component)
        try:
            with ExitStack() as stack:
                group = {}
                selected = {}
                for obj in component:
                    bm = stack.enter_context(draft(obj))
                    layers = ensure_bmesh_layers(bm)
                    selected[obj] = {
                        f
                        for f in bm.faces
                        if f[layers["tss_sheet_id"]] == sid and f[layers["tss_region_id"]] in changed
                    }
                    if local:
                        origin, indices = local
                        selected[obj] = {
                            f for i, f in enumerate(bm.faces) if obj == origin and i in indices
                        }
                    group[obj] = bm
                if not any(selected.values()):
                    continue
                seen = {}
                for obj in list(group):
                    if obj.library or obj.data.library or obj.data.shape_keys:
                        raise ValueError(f"{obj.name} 只读或带形态键")
                    if obj.data in seen:
                        other = seen[obj.data]
                        if rows or local or obj.matrix_world.to_3x3() != other.matrix_world.to_3x3():
                            raise ValueError("共享网格需要不同的几何或 UV，请先建立独立副本")
                        del group[obj], selected[obj]
                        continue
                    seen[obj.data] = obj
                    bm = group[obj]
                    before = {f: set(f.verts) for f in bm.faces if len(f.verts) != 4}
                    layers = ensure_bmesh_layers(bm)
                    for r in rows:
                        for uid, zone in r["members"]:
                            if uid == identity(obj):
                                selected[obj].update(zone_faces(bm, zone))
                    # Include the connected vertical neighbors before calculating heights.
                    queue = list(selected[obj])
                    while queue:
                        f = queue.pop()
                        fr = _vertical(obj, f)
                        if fr:
                            for e in fr[:2]:
                                for adj in e.link_faces:
                                    if adj not in selected[obj] and adj[layers["tss_region_id"]]:
                                        selected[obj].add(adj)
                                        queue.append(adj)
                    recover_fit_zones(obj,bm,layers,selected[obj],sheets)
                    _, scope = dissolve_autocut_edges_in_bm(bm, layers, selected[obj])
                    selected[obj] = {f for f in scope if f[layers["tss_region_id"]]}
                    check_quads(bm, before)
                # A UV-only link never requests that the neighbor follow a size edit.
                solve_heights(group, selected, sheets, rows)
                offsets = run_offsets(group, rows, selected)
                changes = []
                counts, plans = {}, {}
                for obj, bm in group.items():
                    if selected[obj]:
                        r = stage_sync(
                            obj,
                            bm,
                            layout,
                            selected[obj],
                            sheet_layouts=sheets,
                            uv_layer_name=settings.get("uv_layer_name", props.target_uv_layer),
                            prefer_bindings=local is None or obj != local[0],
                            offsets=offsets[obj],
                            dissolve=False,
                            keep_uv_in_01=settings.get("keep_uv_in_01", props.keep_uv_in_01),
                            strip_scale_mode=settings.get("strip_scale_mode", props.strip_scale_mode),
                            remainder_mode=settings.get("remainder_mode", props.remainder_mode),
                            repeat_mode=settings.get("repeat_mode", props.repeat_mode),
                            anchor_mode=settings.get("anchor_mode", props.anchor_mode),
                        )
                        changes.append((obj, bm, ()))
                        counts[obj.name] = r["new_cut_edges"]
                        if preview or local:
                            r["segments"] = [[list(p) for p in pair] for pair in r["segments"]]
                            plans[obj.name] = r
                if not preview:
                    commit_group(changes)
                report["plans"].update(plans)
                report["cuts"].update(counts)
                report["updated"].extend(names)
        except Exception as exc:
            report["skipped"].append({"objects": names, "reason": str(exc)})
    return report
