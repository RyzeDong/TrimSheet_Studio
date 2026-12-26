"""Stage mesh changes outside the live EditMesh. Publish only validated groups."""

from contextlib import contextmanager
import bpy
import bmesh
from mathutils import Matrix


def unit_scale():
    units = bpy.context.scene.unit_settings
    return units.scale_length if units.system != "NONE" else 1.0


def metric_matrix(obj):
    return Matrix.Scale(unit_scale(), 4) @ obj.matrix_world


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


def _write(obj, bm):
    mesh = obj.data
    if obj.mode != "EDIT":
        bm.to_mesh(mesh)
        mesh.update()
        return
    # Build all custom data first. Do not leave the user's edit mode to update.
    temp = bpy.data.meshes.new(".tss_stage")
    try:
        bm.to_mesh(temp)
        live = bmesh.from_edit_mesh(mesh)
        live.clear()
        live.from_mesh(temp)
        live.normal_update()
        bmesh.update_edit_mesh(mesh, loop_triangles=True, destructive=True)
    finally:
        bpy.data.meshes.remove(temp)


def commit_group(changes):
    """changes contains (object, staged bmesh, optional materials to append)."""
    backups = []
    try:
        for obj, bm, materials in changes:
            if obj.library or obj.data.library or obj.data.shape_keys:
                raise ValueError(f"{obj.name} 为只读或带形态键，已保留原网格")
            if obj.mode not in {"EDIT", "OBJECT"}:
                raise ValueError(f"{obj.name} 请退出当前模式后再更新")
            backups.append((obj, snapshot(obj), len(obj.data.materials)))
            for mat in materials:
                obj.data.materials.append(mat)
            _write(obj, bm)
    except Exception:
        for obj, backup, count in reversed(backups):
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
