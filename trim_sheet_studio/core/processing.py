"""Image-scoped processing marks. Shared transactions for human and Agent edits."""

import hashlib
import json
import math
import tempfile
import uuid
from pathlib import Path

from ..schema import marks
from ..schema.layout_schema import IMAGE_PROP_KEY, layout_to_json

KEY = "tss_edge_marks_v2"
BINDING = "tss_sd_binding_v1"
STATUS = "tss_sd_status_v1"
LEGACY_ID = "tss_sheet_id"


def encode(obj):
    return json.dumps(obj, sort_keys=True, allow_nan=False, ensure_ascii=False, separators=(",", ":"))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def snapshot(layout):
    """Keep geometry and targeting semantics, never UI selection or transient handles."""
    fields = ("uuid", "rect_uv", "padding_px", "tile_mode", "physical_size_m",
              "full_span_u", "full_span_v", "geometry_processed")
    meta = ("bevel_edges", "bevel_width_px", "bevel_angle_deg", "geometry_processed",
            "semantic_role", "material_tag")
    regions = []
    for region in layout["regions"]:
        item = {k: region[k] for k in fields if k in region}
        item["ai_meta"] = {k: v for k, v in region.get("ai_meta", {}).items() if k in meta}
        regions.append(item)
    return dict(regions=regions, resolution=layout["resolution"],
                texel_density_px_per_m=layout["texel_density_px_per_m"])


def allocate(state, layout):
    ids = [r["uuid"] for r in layout["regions"]]
    marks.require(len(ids) == len(set(ids)) and all(ids), "区块 UUID 重复或缺失")
    codes = state["region_code"]
    for uid in sorted(set(codes) - set(ids)):
        state["retired"].append(codes.pop(uid))
    used = set(codes.values()) | set(state["retired"])
    for uid in ids:
        if uid not in codes:
            code = next((i for i in range(1, 256) if i not in used), None)
            marks.require(code is not None, "区块编码已耗尽，请分配新身份并重新绑定")
            codes[uid] = code
            used.add(code)


def _unique(pairs):
    obj = dict(pairs)
    marks.require(len(pairs) == len(obj), "加工记录包含重复键")
    return obj


def _read(image):
    try:
        st = json.loads(image[KEY], object_pairs_hook=_unique)
        marks.require(isinstance(st, dict) and st.get("version") == 2, "未知加工协议")
        marks.require(str(uuid.UUID(st["sheet_uuid"])) == st["sheet_uuid"], "图组 UUID 无效")
        codes = st["region_code"]
        present = [r["uuid"] for r in st["snapshot"]["regions"]]
        marks.require(len(codes) == len(present) and set(codes) == set(present), "区块编码与快照不符")
        values = list(codes.values()) + st["retired"]
        marks.require(all(type(v) is int and 1 <= v <= 255 for v in values)
                      and len(values) == len(set(values)), "区块编码重复或超出范围")
        ids = [p["id"] for p in st["paths"]] + [c["mark"]["id"] for c in st["conflicts"]]
        marks.require(len(ids) == len(set(ids)), "加工标记 ID 重复")
        marks.require(type(st["edit_revision"]) is int and st["edit_revision"] > 0
                      and isinstance(st["receipts"], dict), "加工修订或回执无效")
        return st
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"加工记录损坏，已保留原数据。{exc}") from exc


def initialize(image, layout, renew=False):
    """Opt in explicitly. A copied Image must receive a fresh identity and binding."""
    marks.require(image and image.library is None, "请先选择可写图组")
    if KEY in image:
        marks.require(renew, "已启用加工")
        st = _read(image)
        st.update(region_code={}, retired=[], receipts={})
        reconcile(st, layout)
    else:
        st = dict(version=2, region_code={}, paths=[], conflicts=[], retired=[],
                  snapshot=snapshot(layout), receipts={})
    st.update(sheet_uuid=str(uuid.uuid4()), edit_revision=1)
    allocate(st, layout)
    serialized = encode(st)
    # get_layout() may have supplied a temporary preset or migrated UUID-less regions.
    # Freeze those UUIDs at opt-in, before a cache eviction can regenerate them.
    raw = image.get(IMAGE_PROP_KEY)
    if not raw or any(not r.get("uuid") for r in json.loads(raw).get("regions", [])):
        image[IMAGE_PROP_KEY] = layout_to_json(layout, normalized=True)
    image[KEY] = serialized
    if renew:
        import bpy
        for key in (BINDING, STATUS):
            if key in image:
                del image[key]
        # Image.copy also duplicated the integer used by legacy mesh bindings.
        # Preserve the original owner's ID. The copy follows normal 1.3 allocation.
        if LEGACY_ID in image and any(
            i != image and i.get(LEGACY_ID) == image[LEGACY_ID] for i in bpy.data.images
        ):
            del image[LEGACY_ID]
    return st


def images_for(sheet_uuid):
    """A corrupt unrelated Image must not disable other sheets."""
    import bpy
    marks.require(isinstance(sheet_uuid, str) and sheet_uuid, "需要明确指定图组 UUID")
    for image in bpy.data.images:
        raw = image.get(KEY)
        if isinstance(raw, str) and sheet_uuid in raw:
            try:
                state = json.loads(raw)
            except ValueError:
                continue
            if isinstance(state, dict) and state.get("sheet_uuid") == sheet_uuid:
                yield image


def identify(image):
    marks.require(image and KEY in image, "请先启用图组加工")
    state = _read(image)
    if any(other != image for other in images_for(state["sheet_uuid"])):
        raise ValueError("图组身份重复，请在副本上选择「分配新身份」")
    return state


def state_for(image, layout):
    """Only save_layout may reconcile changes. Never silently publish a stale snapshot."""
    state = identify(image)
    marks.require(state["snapshot"] == snapshot(layout), "加工快照已过期，请重新读取并保存布局")
    return state


def _pieces(uid, before, after):
    if uid not in after:
        raise ValueError("原区块已删除")
    box = before[uid]["rect_uv"]
    current = after[uid]["rect_uv"]
    if current != box:
        for axis in (0, 1):
            left, right = box[:], box[:]
            left[axis + 2] = right[axis] = round((box[axis] + box[axis + 2]) / 2, 6)
            if left == current:
                children = [k for k in after if k not in before and after[k]["rect_uv"] == right]
                marks.require(len(children) <= 1, "新子块归属不明确")
                if children:
                    return [uid, children[0]]
    return [uid]


def _split_border(m, after, base, owners, others):
    """Clip an existing interval to child edges. Never create a mark on the cut."""
    j = marks.SIDES.index(m["side"])
    axis = 1 - j % 2
    length = base[axis + 2] - base[axis]
    start = base[axis] + length * m.get("t0", 0)
    end = base[axis] + length * m.get("t1", 1)
    pieces = []
    for owner in owners:
        b = after[owner]["rect_uv"]
        if b[j] != base[j]:
            continue
        for other in others:
            c = after[other]["rect_uv"] if other else b
            lo = max(b[axis], c[axis], start)
            hi = min(b[axis + 2], c[axis + 2], end)
            if hi - lo <= 1e-12 or other and c[(j + 2) % 4] != b[j]:
                continue
            span = b[axis + 2] - b[axis]
            item = dict(m, region=owner, t0=(lo - b[axis]) / span, t1=(hi - b[axis]) / span)
            if other:
                item["other"] = other
            pieces.append((lo, hi, item))
    cursor = start
    result = []
    for lo, hi, item in sorted(pieces, key=lambda row: row[0]):
        marks.require(math.isclose(lo, cursor, abs_tol=1e-9), "拆分后共边有缺口或重叠")
        cursor = hi
        if len(pieces) > 1:
            item["source_id"] = m.get("source_id", m["id"])
            key = encode([m["id"], item["region"], item.get("other")])
            item["id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, key))
        result.append(item)
    marks.require(result and math.isclose(cursor, end, abs_tol=1e-9), "原共边已失效")
    return result


def _transfer(m, before, after, old, new):
    uid = m["region"]
    owners = _pieces(uid, before, after)
    others = _pieces(m["other"], before, after) if m.get("anchor") == "SHARED" else [None]
    previous = marks.describe(old, m)
    if len(owners) == len(others) == 1:
        current = marks.describe(new, m)
        if m.get("locked") and previous["points"] != current["points"]:
            raise ValueError("已锁定的轮廓位置发生变化")
        if m.get("anchor", "REGION") == "REGION" and m["shape"] in marks.SHAPES[:3]:
            def vector(job):
                a, b = job["points"][0], job["points"][-1]
                return [b[i] - a[i] for i in range(2)]
            if any(abs(a - b) > 1e-6 for a, b in zip(vector(previous), vector(current))):
                raise ValueError("区块缩放改变了线段长度或方向")
        return [m]
    marks.require(not m.get("locked"), "拆分涉及人工锁定")
    base = before[uid]["rect_uv"]
    if m.get("anchor", "REGION") != "REGION":
        pieces = _split_border(m, after, base, owners, others)
        cursor = previous["points"][0]
        for part in pieces:
            start, end = marks.describe(new, part)["points"]
            marks.require(math.dist(start, cursor) < 1e-6, "拆分改变了有效边界")
            cursor = end
        marks.require(math.dist(cursor, previous["points"][-1]) < 1e-6, "拆分改变了有效边界")
        return pieces
    choices = []
    for owner in owners:
        box = after[owner]["rect_uv"]
        item = dict(m, region=owner)
        for field in ("start", "end", "center"):
            if field in m:
                item[field] = marks.local(box, marks.atlas(base, m[field]))
        try:
            marks.describe(new, item)
        except ValueError:
            continue
        choices.append(item)
    marks.require(len(choices) == 1, "轮廓或加工宽度跨过新切口")
    return choices


def _candidates(conflict, layout, kept):
    """Suggest only valid rebindings on surviving or overlapping regions."""
    mark = conflict["mark"]
    original = next(r["rect_uv"] for r in conflict["regions"] if r["uuid"] == mark["region"])
    for region in layout["regions"]:
        box = region["rect_uv"]
        if region["uuid"] != mark["region"] and not marks.overlaps(box, original):
            continue
        item = dict(mark, region=region["uuid"])
        try:
            marks.prepare(layout, kept + [item])
        except ValueError:
            continue
        yield item


def reconcile(state, layout):
    new = snapshot(layout)
    old = state["snapshot"]
    if old == new:
        return state
    allocate(state, new)
    before = {r["uuid"]: r for r in old["regions"]}
    after = {r["uuid"]: r for r in new["regions"]}

    def review(mark, reason):
        regions = [before[k] for k in (mark["region"], mark.get("other")) if k in before]
        state["conflicts"].append(dict(mark=mark, reason=str(reason), regions=regions,
                                       resolution=old["resolution"],
                                       texel_density_px_per_m=old["texel_density_px_per_m"]))

    groups = []
    for m in state["paths"]:
        try:
            groups.append((m, _transfer(m, before, after, old, new)))
        except (ValueError, KeyError, TypeError) as exc:
            review(m, exc)
    kept = [item for _, items in groups for item in items]
    try:
        marks.prepare(layout, kept)
    except ValueError:
        # Isolate newly overlapping or subpixel marks only on a failed validation.
        # Preserve the entire source when just one of its split segments fails.
        kept = []
        for source, items in groups:
            try:
                marks.prepare(layout, kept + items)
                kept.extend(items)
            except ValueError as exc:
                review(source, exc)
    for conflict in state["conflicts"]:
        conflict["candidates"] = list(_candidates(conflict, layout, kept))
    state.update(snapshot=new, paths=kept, edit_revision=state["edit_revision"] + 1)
    return state


def _stage(state, operations, manual):
    """Work entirely on the deserialized copy. Leave the Image untouched on any error."""
    paths = {p["id"]: p for p in state["paths"]}
    conflicts = {c["mark"]["id"]: c for c in state["conflicts"]}
    touched, skipped = [], []
    for op in operations:
        marks.require(isinstance(op, dict), "操作必须是对象")
        action, key = op.get("op"), op.get("id")
        marks.require(isinstance(key, str) and key.strip(), "操作缺少标记 ID")
        marks.require(key not in touched and key not in skipped, "同一标记不能重复提交")
        marks.require(action in ("add", "update", "delete", "resolve", "disable", "lock", "unlock"), "未知操作")
        writes = action in ("add", "update", "resolve")
        allowed = {"op", "id", "skip_locked"} | ({"values", "replace"} if writes else set())
        marks.require(not set(op) - allowed, f"{key} 操作字段无效")
        marks.require(all(type(op.get(k, False)) is bool for k in ("replace", "skip_locked")), "需要布尔值")
        old = paths.get(key) or conflicts.get(key, {}).get("mark")
        if action == "add":
            marks.require(not old, "重复标记 " + key)
        else:
            marks.require(old is not None, "找不到标记 " + key)
        if action in ("lock", "unlock"):
            marks.require(manual, "AI 不能解除或添加人工锁")
            old["locked"] = action == "lock"
        elif old and (old.get("locked") or not manual and old.get("origin") == "MANUAL"):
            marks.require(not manual and op.get("skip_locked"), "人工锁定或手工修改 " + key)
            skipped.append(key)
            continue
        elif action in ("delete", "disable"):
            table = conflicts if action == "disable" else paths
            marks.require(key in table, "标记状态已变")
            del table[key]
        else:
            marks.require((action == "resolve") == (key in conflicts), "请明确使用 resolve 处理冲突")
            updates = op.get("values")
            marks.require(isinstance(updates, dict) and updates, f"{key} 需要非空的 values")
            marks.require(not set(updates) & {"id", "source_id", "locked", "origin"}, "禁止修改身份与锁")
            m = {} if action == "add" or op.get("replace") else dict(old)
            m.update(updates, id=key, origin="MANUAL" if manual else "AI")
            if old and old.get("source_id"):
                m["source_id"] = old["source_id"]
            paths[key] = m
            conflicts.pop(key, None)
        touched.append(key)
    state.update(paths=list(paths.values()), conflicts=list(conflicts.values()))
    return touched, skipped


def patch(image, layout, revision, operations, *, manual=False, preview=None, operation_id=None):
    """Preflight and commit use the same validation. Receipts precede revision checks."""
    marks.require(image.library is None, "只读图组")
    state = state_for(image, layout)
    marks.require(type(revision) is int and revision > 0, "修订必须是正整数")
    marks.require(isinstance(operations, list) and operations, "空操作")
    stamp = digest(encode([state["sheet_uuid"], revision, operations]).encode())
    receipts = state["receipts"]
    commit = preview is not None or operation_id is not None
    if commit:
        marks.require(not manual and isinstance(operation_id, str) and operation_id.strip()
                      and isinstance(preview, str) and preview, "缺少操作 ID 或预检摘要")
        if operation_id in receipts:
            receipt = receipts[operation_id]
            marks.require(receipt["request"] == stamp and receipt["result"]["preview_hash"] == preview,
                          "操作 ID 已用于其他请求")
            return dict(receipt["result"], replayed=True)
    marks.require(state["edit_revision"] == revision, "修订过期，请重新读取")
    # Include the pre-edit data too: an undo followed by an alternate edit can reuse
    # the same revision, even when a replacement would yield the same final marks.
    token = digest(encode([stamp, state["snapshot"], state["paths"], state["conflicts"]]).encode())
    touched, skipped = _stage(state, operations, manual)
    if state["paths"]:
        marks.validate_layout(layout)
    marks.prepare(layout, state["paths"])
    result = dict(ok=True, preview_hash=token, changed=touched, skipped=skipped, edit_revision=revision,
                  conflicts=[c["mark"]["id"] for c in state["conflicts"]])
    if not manual and not commit:
        return result
    if commit:
        marks.require(preview == token, "预检不匹配")
        receipts[operation_id] = dict(request=stamp, result=result)
    result["edit_revision"] = state["edit_revision"] = revision + int(bool(touched))
    image[KEY] = encode(state)
    return result


def export_pair(image, layout, directory):
    """Atomically publish a matching layout and edge file. Never replace an old pair."""
    state = state_for(image, layout)
    marks.require(not state["conflicts"], "仍有加工线待复核")
    marks.validate_layout(layout)
    jobs = marks.prepare(layout, state["paths"])
    depth = max([3.] + [job["options"]["depth_mm"] for _, job in jobs])
    data = layout_to_json(layout, normalized=True).encode("utf8")
    edges = dict(contract_version="2.0", sheet_uuid=state["sheet_uuid"], layout_sha256=digest(data),
                 default="NONE", paths=state["paths"], height_mm={"white": 0, "black": -depth},
                 region_code=state["region_code"])
    root = Path(directory) / "exports" / state["sheet_uuid"]
    root.mkdir(parents=True, exist_ok=True)
    key = digest(encode(edges).encode())[:20]
    versions = [f.name.split("-")[0][1:] for f in root.glob("r*-*")]
    version = max((int(v) for v in versions if v.isdigit()), default=0)
    dest = root / f"r{version}-{key}"
    if not dest.exists():
        version += 1
        dest = root / f"r{version}-{key}"
    edges["revision"] = version
    files = {"layout.json": data, "edges.json": encode(edges).encode()}
    if not dest.exists():
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            folder = Path(tmp) / "pair"
            folder.mkdir()
            for name, value in files.items():
                (folder / name).write_bytes(value)
                marks.require((folder / name).read_bytes() == value, "导出回读失败")
            folder.rename(dest)
    for name, value in files.items():
        marks.require((dest / name).read_bytes() == value, "版本包已被修改")
    return dest
