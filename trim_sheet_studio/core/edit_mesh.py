"""Publish staged topology without replacing Blender's live EditMesh or its Mesh ID."""

import bmesh
import bpy


def _layer_pairs(source, live):
    # Available layer kinds vary between Blender versions. Pair by domain
    # and type, never by the order in which custom attributes were added.
    for name in ("verts", "edges", "faces", "loops"):
        src = getattr(source, name).layers
        dst = getattr(live, name).layers
        for kind in dir(src):
            if kind.startswith("_"):
                continue
            layers = getattr(src, kind)
            if hasattr(layers, "keys"):
                yield layers, getattr(dst, kind)


def _sync_layers(source, live):
    # Allocate layers before creating elements: adding a layer can invalidate
    # every wrapper in its domain. Native copy_from handles anonymous layers
    # and existing types missing from the Python API (e.g. INT8).
    for layers, output in _layer_pairs(source, live):
        for name in layers.keys():
            if not name:
                if output.active is None:
                    output.verify()
            elif output.get(name) is None:
                output.new(name)


def remove_staged_layers(mesh, backup):
    """Drop only layers added since this transaction's snapshot, on rollback."""
    live = bmesh.from_edit_mesh(mesh)
    for original, current in _layer_pairs(backup, live):
        added = set(current.keys()) - set(original.keys())
        for name in added:
            current.remove(current[name] if name else current.active)


def _rebuild_geometry(source, live):
    live.select_history.clear()
    live.faces.active = None
    if live.verts:
        bmesh.ops.delete(live, geom=list(live.verts), context="VERTS")

    # Freed BMesh pool slots are not handed back in iteration order. Preserve
    # indices for API face sets, active elements and rollback across a group.
    source.verts.index_update()
    source.edges.index_update()
    source.faces.index_update()
    verts = []
    for v in source.verts:
        vert = live.verts.new(v.co)
        vert.index = v.index
        verts.append(vert)
    for e in source.edges:
        a, b = e.verts
        live.edges.new((verts[a.index], verts[b.index])).index = e.index
    for f in source.faces:
        live.faces.new([verts[v.index] for v in f.verts]).index = f.index

    for domain in (live.verts, live.edges, live.faces):
        domain.sort()
        domain.index_update()
        domain.ensure_lookup_table()


def _copy_attributes(source, live):
    # copy_from copies CustomData and flags except selection. It invalidates
    # the destination Python wrapper, so never retain it between passes.
    for src, dst in zip(source.verts, live.verts):
        dst.copy_from(src)
    for src, dst in zip(source.edges, live.edges):
        dst.copy_from(src)
    for src, dst in zip(source.faces, live.faces):
        for a, b in zip(src.loops, dst.loops):
            b.copy_from(a)
        dst.copy_from(src)


def _restore_selection(source, live):
    modes = ("VERT", "EDGE", "FACE")
    live.select_mode = source.select_mode or {
        name for name, enabled in zip(modes, bpy.context.tool_settings.mesh_select_mode) if enabled
    }
    domains = {
        bmesh.types.BMVert: live.verts,
        bmesh.types.BMEdge: live.edges,
        bmesh.types.BMFace: live.faces,
    }
    for name in ("verts", "edges", "faces"):
        for src, dst in zip(getattr(source, name), getattr(live, name)):
            if src.select:
                dst.select_set(True)
    # Blender 5.x keeps UV selection in element flags outside CustomData.
    if hasattr(bmesh.types.BMLoop, "uv_select_vert"):
        for a, b in zip(source.faces, live.faces):
            b.uv_select = a.uv_select
            for src_loop, dst_loop in zip(a.loops, b.loops):
                dst_loop.uv_select_vert = src_loop.uv_select_vert
                dst_loop.uv_select_edge = src_loop.uv_select_edge
    if source.faces.active is not None:
        live.faces.active = live.faces[source.faces.active.index]
    for elem in source.select_history:
        if elem.select:
            live.select_history.add(domains[type(elem)][elem.index])
    if live.select_history.active is None:
        _activate_survivor(live)


def _activate_survivor(live):
    """After a split/dissolve, activate a survivor without expanding selection."""
    for mode, domain in (("FACE", live.faces), ("EDGE", live.edges), ("VERT", live.verts)):
        if mode not in live.select_mode:
            continue
        active = live.faces.active if mode == "FACE" else None
        if active is None or not active.select:
            active = next((e for e in domain if e.select and not e.hide), None)
        if active is not None:
            live.select_history.add(active)
            if mode == "FACE":
                live.faces.active = active
            break


def write_edit_mesh(mesh, source):
    live = bmesh.from_edit_mesh(mesh)
    _sync_layers(source, live)
    _rebuild_geometry(source, live)
    _copy_attributes(source, live)
    _restore_selection(source, live)
    live.normal_update()
    bmesh.update_edit_mesh(mesh, loop_triangles=True, destructive=True)
