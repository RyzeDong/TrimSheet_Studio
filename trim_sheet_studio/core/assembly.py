"""Vertical courses and explicitly linked trim runs. Distances in metres."""

import uuid
from collections import defaultdict, deque
from contextlib import ExitStack

import bpy
import numpy as np

from ..schema.mesh_attrs import (
    ATTR_FACE_SHEET_ID,
    ATTR_FACE_REGION_ID,
    ATTR_FACE_ORIENT,
    ATTR_FACE_ZONE,
    ATTR_FACE_WEIGHT,
    ATTR_EDGE_LOCK,
    ATTR_EDGE_STRUCTURE,
    ensure_bmesh_layers,
)
from ..schema.layout_schema import index_regions_by_id
from ..schema.rules import height, resize_mode_from_settings
from .ring_topology import get_quad_frame
from .transaction import (
    LINK_KEY,
    MEMBER_ID_KEY,
    identity,
    links,
    all_links,
    store_links,
    has_active_links,
    draft,
    commit_group,
    metric_matrix,
)
from .quad_slicer import (
    stage_sync,
    dissolve_autocut_edges_in_bm,
    check_quads,
    recover_fit_zones,
    non_quad_guard_map,
)
from .layout_service import build_sheet_layout_map

EPS = 0.0001


def zone_faces(bm, zone):
    layer = bm.faces.layers.int.get(ATTR_FACE_ZONE)
    if not zone or not layer:
        return []
    return [f for f in bm.faces if f[layer] == zone]


def member(obj, zone):
    if not identity(obj):
        obj[MEMBER_ID_KEY] = uuid.uuid4().hex
    return [identity(obj), zone]


def _cleanup_orphaned_member_ids(objects):
    """Remove `tss_member_id` from objects no longer referenced by any active link."""
    active_ids = {uid for row in all_links() for uid, _ in row.get("members", ())}
    for obj in objects:
        if obj is not None and identity(obj) and identity(obj) not in active_ids:
            try:
                del obj[MEMBER_ID_KEY]
            except KeyError:
                pass


def objects_for_links(link_rows):
    """Return all mesh objects currently referenced by the given link records."""
    ids = {uid for row in link_rows for uid, _ in row.get("members", ())}
    if not ids:
        return []
    return [o for o in bpy.data.objects if identity(o) in ids]


def link_regions(kind, entries, reverse=False):
    """entries are ordered (object, design zone) pairs, bottom-up or along U."""
    if kind not in ("HEIGHT", "RUN") or len(entries) < 2:
        raise ValueError("请选择至少两个设计区域")
    if reverse:
        entries = list(reversed(entries))
    rows = links()
    bounds, trims = [], set()
    # Validate all entries BEFORE mutating obj["tss_member_id"]
    provisional_keys = []
    for obj, zone in entries:
        with draft(obj) as bm:
            faces = zone_faces(bm, zone)
            if not faces:
                raise ValueError(f"{obj.name} 缺少有效设计区")
            layers = ensure_bmesh_layers(bm)
            m = metric_matrix(obj)
            z = [(m @ v.co).z for f in faces for v in f.verts]
            trims.update((f[layers[ATTR_FACE_SHEET_ID]], f[layers[ATTR_FACE_REGION_ID]]) for f in faces)
            bounds.append((min(z), max(z)))
            provisional_keys.append((obj.as_pointer(), zone))
    if len(set(provisional_keys)) != len(provisional_keys):
        raise ValueError("关联成员重复")
    if kind == "RUN":
        if len(trims) != 1 or next(iter(trims))[1] <= 0:
            raise ValueError("连续铺设需要同一图组的同一已分配区块")
    gaps = [b[0] - a[1] for a, b in zip(bounds, bounds[1:])]
    if kind == "HEIGHT" and any(b[0] <= a[0] or b[1] <= a[1] for a, b in zip(bounds, bounds[1:])):
        raise ValueError("请按从下到上的顺序指定几何关联")

    existing_endpoints = [
        [identity(obj), zone] for obj, zone in entries if identity(obj)
    ]
    if any(r["kind"] == kind and any(k in r["members"] for k in existing_endpoints) for r in rows):
        raise ValueError("区域已有同类关联，请先解除")

    # All validations passed — now safely assign stable member IDs and store link
    endpoints = [member(obj, zone) for obj, zone in entries]
    record = dict(kind=kind, members=endpoints, gaps=gaps)
    rows.append(record)
    store_links(rows)
    return record


def unlink_regions(kind, entries):
    ids = [[identity(o), zone] for o, zone in entries if identity(o)]
    rows = links()
    removed = [r for r in rows if r["kind"] == kind and any(x in r["members"] for x in ids)]
    if not removed:
        return []
    affected_objs = objects_for_links(removed)
    store_links([r for r in rows if r not in removed])
    _cleanup_orphaned_member_ids(affected_objs)
    return removed


def selected_entries(objects, kind, *, is_edit_mode=False):
    """Collect sorted (sort_key, obj, zone, sheet_id, region_id) from selected mesh objects/faces."""
    entries = []
    for obj in objects:
        if obj.type != "MESH":
            continue
        with draft(obj) as bm:
            layers = ensure_bmesh_layers(bm)
            m = metric_matrix(obj)
            zones = {}
            for f in bm.faces:
                if (is_edit_mode or obj.mode == "EDIT") and not f.select:
                    continue
                rid = f[layers[ATTR_FACE_REGION_ID]]
                if not rid:
                    continue
                zone = f[layers[ATTR_FACE_ZONE]]
                if not zone:
                    raise ValueError("旧区域请重新分配后再建立关联")
                sid = f[layers[ATTR_FACE_SHEET_ID]]
                p = m @ f.calc_center_median()
                key = (p.z, p.x, p.y) if kind == "HEIGHT" else (p.x, p.y, p.z)
                zones[zone] = (key, obj, zone, sid, rid)
            entries.extend(zones.values())
    if not entries:
        raise ValueError("请选择已分配的面或物体")
    return sorted(entries, key=lambda x: x[0])


def apply_edge_lock_or_ratio(obj, action):
    """Lock/unlock selected edges or record current height ratio for selected design zones in Edit Mode."""
    if not obj or obj.type != "MESH" or obj.mode != "EDIT":
        raise ValueError("请进入编辑模式选边或面")
    with draft(obj) as bm:
        layers = ensure_bmesh_layers(bm)
        m = metric_matrix(obj)
        count = 0
        if action == "RATIO":
            zone_layer = layers[ATTR_FACE_ZONE]
            weight_layer = layers[ATTR_FACE_WEIGHT]
            zones = {f[zone_layer] for f in bm.faces if f.select and f[zone_layer]}
            by_zone = defaultdict(list)
            for f in bm.faces:
                z = f[zone_layer]
                if z and z in zones:
                    by_zone[z].append(f)
            for grp in by_zone.values():
                points = [(m @ v.co).z for f in grp for v in f.verts]
                span_z = max(points) - min(points)
                for f in grp:
                    f[weight_layer] = span_z
                count += 1
        else:
            lock_layer = layers[ATTR_EDGE_LOCK]
            struct_layer = layers[ATTR_EDGE_STRUCTURE]
            val = int(action == "LOCK")
            for e in bm.edges:
                if e.select:
                    e[lock_layer] = val
                    if action == "UNLOCK":
                        e[struct_layer] = 0
                    count += 1
        if not count:
            raise ValueError("没有有效选择")
        commit_group([(obj, bm, ())])
        return count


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


def _vertical(obj, f, m=None):
    if m is None:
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
    region_maps = {sid: index_regions_by_id(lay) for sid, lay in sheets.items()}
    matrices = {obj: metric_matrix(obj) for obj in group}

    for obj, bm in group.items():
        layers = ensure_bmesh_layers(bm)
        m = matrices[obj]
        lock_layer = layers[ATTR_EDGE_LOCK]
        sheet_layer = layers[ATTR_FACE_SHEET_ID]
        region_layer = layers[ATTR_FACE_REGION_ID]
        for e in bm.edges:
            if e[lock_layer]:
                locked.update(e.verts)
        for f in bm.faces:
            key = obj, f
            sid, rid = f[sheet_layer], f[region_layer]
            reg = region_maps.get(sid, {}).get(rid)
            if not reg or not reg.get("rules") or (
                reg["rules"]["role"] in ("FIT_LOCKED", "TILE_V", "TILE_U") and not height(reg)
            ):
                locked.update(f.verts)
                continue
            fr = _vertical(obj, f, m)
            if not fr:
                if f in selected[obj] and height(reg):
                    raise ValueError(f"{obj.name} 需要直立且上下水平的墙面")
                locked.update(f.verts)
                continue
            if fr[0] in bottoms:
                raise ValueError(f"{obj.name} 存在非流形共享水平边，无法自动调整高度")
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

    # A horizontal edge must remain level, including at a window return — O(K) BFS propagation.
    horiz_adj = defaultdict(set)
    for bottom, top, _, _ in bounds.values():
        for edge in (bottom, top):
            v0, v1 = edge.verts
            horiz_adj[v0].add(v1)
            horiz_adj[v1].add(v0)
    queue = deque(v for v in locked if v in horiz_adj)
    while queue:
        v = queue.popleft()
        for nb in horiz_adj[v]:
            if nb not in locked:
                locked.add(nb)
                queue.append(nb)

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
            nxt, _gap = following.get(cur, (None, 0.0))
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

    inv_matrices = {}
    for v, (obj, z) in positions.items():
        m = matrices[obj]
        p = m @ v.co
        if abs(z - p.z) < 1e-6:
            continue
        if v in locked:
            raise ValueError(f"{obj.name} 的边界受保护")
        m_inv = inv_matrices.get(obj)
        if m_inv is None:
            if abs(m.determinant()) < 1e-12:
                raise ValueError(f"{obj.name} 存在零缩放变换，无法写回顶点")
            m_inv = m.inverted()
            inv_matrices[obj] = m_inv
        p.z = z
        v.co = m_inv @ p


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
            layer = group[obj].faces.layers.float[ATTR_FACE_WEIGHT]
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
    matrices = {obj: metric_matrix(obj) for obj in group}
    for row in rows:
        if row["kind"] != "RUN":
            continue
        cursor = 0.0
        region = None
        for obj, f in _members(group, row):
            layers = ensure_bmesh_layers(group[obj])
            key = (f[layers[ATTR_FACE_SHEET_ID]], f[layers[ATTR_FACE_REGION_ID]])
            if not key[1] or (region and key != region):
                raise ValueError("连续铺设的成员已更换区块，请解除或重建关联")
            region = key
            offsets[obj][f[layers[ATTR_FACE_ZONE]]] = cursor
            selected[obj].add(f)
            fr = get_quad_frame(f, matrices[obj], f[layers[ATTR_FACE_ORIENT]])
            if fr is None:
                raise ValueError(f"{obj.name} 连续铺设需要有效的四边面")
            cursor += fr["len_u"]
    return offsets


def _components(objects, rows):
    """Group linked objects by mesh or explicit relation, also catching duplicate member IDs."""
    by_id, by_mesh, by_link = defaultdict(set), defaultdict(set), defaultdict(set)
    for obj in objects:
        uid = identity(obj)
        if uid:
            by_id[uid].add(obj)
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


def _component_may_match_object_mode(component, sid, changed):
    """Fast Object-Mode numpy pre-filter to skip constructing BMesh copies for unaffected objects."""
    changed_arr = np.fromiter(changed, dtype=np.int32)
    for obj in component:
        if obj.mode == "EDIT":
            return True
        mesh = obj.data
        n_polys = len(mesh.polygons)
        if n_polys == 0:
            continue
        r_attr = mesh.attributes.get(ATTR_FACE_REGION_ID)
        if r_attr is None:
            continue
        r_vals = np.empty(n_polys, dtype=np.int32)
        r_attr.data.foreach_get("value", r_vals)
        hit = np.isin(r_vals, changed_arr)
        if not np.any(hit):
            continue
        s_attr = mesh.attributes.get(ATTR_FACE_SHEET_ID)
        if s_attr is None:
            if sid == 0:
                return True
            continue
        s_vals = np.empty(n_polys, dtype=np.int32)
        s_attr.data.foreach_get("value", s_vals)
        if np.any(s_vals[hit] == sid):
            return True
    return False


def sync_groups(sid, layout, changed, preview=False, restrict=None, *, local=None, settings=None):
    """Preflight and publish independent groups separately."""
    settings = settings or {}
    sheets = build_sheet_layout_map()
    if sheets.get(sid, {}).get("ambiguous"):
        raise ValueError("图组标识重复，请先修正复制的图组")
    sheets[sid] = layout
    props = bpy.context.scene.tss_settings
    report = {"updated": [], "skipped": [], "preview": preview, "cuts": {}, "plans": {}}
    if not changed:
        return report
    objects = [
        o
        for o in bpy.data.objects
        if o.type == "MESH"
        and o.users_scene
        and (
            o.data.attributes.get(ATTR_FACE_SHEET_ID)
            or o.data.attributes.get(ATTR_FACE_REGION_ID)
            or o.mode == "EDIT"
            or identity(o)
        )
    ]
    rows_all = all_links()
    for component, rows in _components(objects, rows_all):
        if restrict is not None and not component.intersection(restrict):
            continue
        if local is None and not _component_may_match_object_mode(component, sid, changed):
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
                        if f[layers[ATTR_FACE_SHEET_ID]] == sid
                        and f[layers[ATTR_FACE_REGION_ID]] in changed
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
                    layers = ensure_bmesh_layers(bm)
                    m_obj = metric_matrix(obj)
                    for r in rows:
                        for uid, zone in r["members"]:
                            if uid == identity(obj):
                                selected[obj].update(zone_faces(bm, zone))
                    # Include the connected vertical neighbors before calculating heights.
                    queue = list(selected[obj])
                    region_layer = layers[ATTR_FACE_REGION_ID]
                    while queue:
                        f = queue.pop()
                        fr = _vertical(obj, f, m_obj)
                        if fr:
                            for e in fr[:2]:
                                for adj in e.link_faces:
                                    if adj not in selected[obj] and adj[region_layer]:
                                        selected[obj].add(adj)
                                        queue.append(adj)
                    recover_fit_zones(obj, bm, layers, selected[obj], sheets)
                    before = non_quad_guard_map(bm, layers, allow_autocut_tris=True, target_faces=selected[obj])
                    _, scope = dissolve_autocut_edges_in_bm(bm, layers, selected[obj])
                    selected[obj] = {f for f in scope if f[region_layer]}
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
                            resize_mode=settings.get(
                                "resize_mode",
                                resize_mode_from_settings(props),
                            ),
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
        except (ValueError, RuntimeError) as exc:
            report["skipped"].append({"objects": names, "reason": str(exc)})
    return report
