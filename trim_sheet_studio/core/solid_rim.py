"""Identify the walls of a solidified Trim without guessing from edge lengths."""

from ..schema.mesh_attrs import (
    ATTR_FACE_ORIENT, ATTR_FACE_REGION_ID, ATTR_FACE_RIM, ATTR_FACE_SHEET_ID,
    ATTR_FACE_ZONE, decode_orient, encode_orient,
)
from ..schema.layout_schema import index_regions_by_id
from .layout_service import resolve_layout_for_face
from .ring_topology import get_quad_frame


def legacy_rim_fronts(bm, layers):
    """0.7.5 closed planar solids had one rim zone and a consecutive back zone.

    Require a whole loop of quads between opposite caps. A short edge or a
    matching zone number alone cannot distinguish a wall from an end cap.
    """
    zone = layers.get(ATTR_FACE_ZONE)
    rim = layers.get(ATTR_FACE_RIM)
    if zone is None:
        return {}
    groups = {}
    for f in bm.faces:
        if f[zone] >= 2 and not (rim and f[rim]):
            groups.setdefault(f[zone], []).append(f)
    fronts = {}
    for z, faces in groups.items():
        if len(faces) < 4 or z + 1 not in groups:
            continue
        found = {}
        for f in faces:
            if len(f.verts) != 4 or not all(e.is_contiguous for e in f.edges):
                break
            edges = list(f.edges)
            adj = [next(n for n in e.link_faces if n != f) for e in edges]
            backs = [i for i, n in enumerate(adj) if n[zone] == z + 1]
            if len(backs) != 1:
                break
            i = backs[0]
            front = adj[(i + 2) % 4]
            if (not 0 < front[zone] < z or front.normal.dot(adj[i].normal) > -0.9999
                    or abs(front.normal.dot(f.normal)) > 1e-4
                    or adj[(i + 1) % 4][zone] != z or adj[i - 1][zone] != z):
                break
            found[f] = edges[(i + 2) % 4]
        else:
            fronts.update(found)
    return fronts


def adopt_legacy_rims(obj, bm, layers, mw, layout, sheets):
    """Recover old generated walls on a draft only. Leave manual edges alone."""
    if obj.data.attributes.get(ATTR_FACE_RIM) is not None:
        return
    maps = {}
    for f, front in legacy_rim_fronts(bm, layers).items():
        f[layers[ATTR_FACE_RIM]] = 3
        sid = f[layers[ATTR_FACE_SHEET_ID]]
        if sid not in maps:
            maps[sid] = index_regions_by_id(resolve_layout_for_face(sid, layout, sheets))
        reg = maps[sid].get(f[layers[ATTR_FACE_REGION_ID]])
        if not reg or reg["tile_mode"] not in ("TILE_U", "TILE_V"):
            continue
        # Front loop direction supplies a consistent tangent even on square
        # corners which the old Follow Strip could rotate into the back cap.
        frame = get_quad_frame(f, mw)
        axis = 3 if reg["tile_mode"] == "TILE_V" else 2
        rot = (frame["edges"].index(front) - axis) % 4
        _, fu, fv = decode_orient(f[layers[ATTR_FACE_ORIENT]])
        f[layers[ATTR_FACE_ORIENT]] = encode_orient(rot, fu, fv)
