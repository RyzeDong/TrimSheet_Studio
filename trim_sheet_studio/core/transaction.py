"""Stage mesh changes outside the live EditMesh. Publish only validated groups."""

from contextlib import contextmanager
import json
import bpy
import bmesh
from mathutils import Matrix

from .edit_mesh import remove_staged_layers, write_edit_mesh

LINK_KEY = "tss_assembly_links"
MEMBER_ID_KEY = "tss_member_id"


def identity(obj):
    return obj.get(MEMBER_ID_KEY, "") if obj is not None else ""


def links(scene=None):
    sc = scene or getattr(bpy.context, "scene", None)
    if sc is None:
        return []
    raw = sc.get(LINK_KEY, "[]")
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return data if isinstance(data, list) else []
    except (ValueError, TypeError):
        return []


def all_links():
    rows = []
    for scene in bpy.data.scenes:
        for row in links(scene):
            if row not in rows:
                rows.append(row)
    return rows


def store_links(rows, scene=None):
    sc = scene or getattr(bpy.context, "scene", None)
    if sc is not None:
        sc[LINK_KEY] = json.dumps(rows)


def has_active_links(obj):
    """Return True iff `obj` actually participates in at least one active assembly link."""
    uid = identity(obj)
    if not uid:
        return False
    return any(k[0] == uid for row in all_links() for k in row.get("members", ()))


def unit_scale(scene=None):
    sc = scene or getattr(bpy.context, "scene", None)
    if sc is None:
        return 1.0
    units = sc.unit_settings
    return units.scale_length if units.system != "NONE" else 1.0


def metric_matrix(obj, scene=None):
    return Matrix.Scale(unit_scale(scene), 4) @ obj.matrix_world


def normal_matrix(matrix):
    """Inverse-transpose 3x3 normal matrix that stays exact under non-uniform scale."""
    return matrix.to_3x3().inverted_safe().transposed()


def snapshot(obj):
    if obj.mode == "EDIT":
        return bmesh.from_edit_mesh(obj.data).copy()
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    return bm


@contextmanager
def draft(obj):
    bm = snapshot(obj)
    try:
        yield bm
    finally:
        bm.free()


@contextmanager
def bmesh_view(obj):
    """Read-only BMesh context manager (borrows EditMesh in EDIT mode, frees temporary BMesh otherwise)."""
    is_edit = (obj.mode == "EDIT")
    if is_edit:
        bm = bmesh.from_edit_mesh(obj.data)
    else:
        bm = bmesh.new()
        bm.from_mesh(obj.data)
    try:
        yield bm, is_edit
    finally:
        if not is_edit:
            bm.free()


def _write(obj, bm):
    mesh = obj.data
    if obj.mode != "EDIT":
        bm.to_mesh(mesh)
        mesh.update()
        return
    write_edit_mesh(mesh, bm)


def commit_group(changes):
    """changes contains (object, staged bmesh, optional materials to append)."""
    # Pre-validate all entries before mutating any object or material slot.
    for obj, _bm, _materials in changes:
        if obj.library or obj.data.library or obj.data.shape_keys:
            raise ValueError(f"{obj.name} 为只读或带形态键，已保留原网格")
        if obj.mode not in {"EDIT", "OBJECT"}:
            raise ValueError(f"{obj.name} 请退出当前模式后再更新")

    backups = []
    try:
        for obj, bm, materials in changes:
            backups.append((obj, snapshot(obj), len(obj.data.materials)))
            for mat in materials:
                obj.data.materials.append(mat)
            _write(obj, bm)
    except Exception:
        for obj, backup, count in reversed(backups):
            if obj.mode == "EDIT":
                remove_staged_layers(obj.data, backup)
            _write(obj, backup)
            while len(obj.data.materials) > count:
                obj.data.materials.pop(index=len(obj.data.materials) - 1)
        raise
    finally:
        for _, backup, _ in backups:
            backup.free()


def material_slot(obj, mat):
    for i, existing in enumerate(obj.data.materials):
        if existing == mat:
            return i, ()
    return len(obj.data.materials), (mat,)
