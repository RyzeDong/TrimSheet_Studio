# -*- coding: utf-8 -*-
"""Mesh attribute constants and BMesh layer helpers (single source of truth)."""

# Persistent Blender Mesh Attributes (prefix: tss_ = Trim Sheet Studio)
ATTR_FACE_SHEET_ID = "tss_sheet_id"        # INT: 0 = legacy/active fallback, >0 = specific Trim Sheet ID
ATTR_FACE_REGION_ID = "tss_region_id"      # INT: 0 = unassigned, 1..N = region id
ATTR_FACE_ORIENT = "tss_orient"            # INT: bitmask (bits 0-1 rot 0..3, bit 2 flip_u, bit 3 flip_v)
ATTR_FACE_FIT_MODE = "tss_fit_mode"        # INT: 0=none, 1=FIT_NEAREST, 2=STRICT_CROP, 3=FIT_CEIL, 4=FIT_FLOOR
ATTR_FACE_SYNCED_U = "tss_synced_len_u"    # FLOAT: last confirmed physical U length (meters)
ATTR_FACE_SYNCED_V = "tss_synced_len_v"    # FLOAT: last confirmed physical V length (meters)
ATTR_EDGE_AUTOCUT = "tss_autocut"          # INT (0/1) for 100% compatibility across Blender 4.0~5.3+

FIT_MODE_TO_INT = {
    "NONE": 0,
    "FIT_NEAREST": 1,
    "STRICT_CROP": 2,
    "FIT_CEIL": 3,
    "FIT_FLOOR": 4,
}
INT_TO_FIT_MODE = {v: k for k, v in FIT_MODE_TO_INT.items()}

ATTR_FACE_RIM = "tss_rim"             # INT: 0 ordinary, 1 outer, 2 inner, 3 legacy rim
ATTR_FACE_BEVEL = "tss_bevel"         # INT: 0 ordinary, 1 planar corner bevel, 2 3D edge bevel, 3 bevel cap, 4 path strip, 5 circular ring, 6 circular disc
ATTR_FACE_RING_PERIODS = "tss_ring_periods"  # Positive for closed rings snapped at creation.
BEVEL_KIND_RING = 5
BEVEL_KIND_DISC = 6
ATTR_FACE_PHASE_MODE = "tss_phase_mode"  # INT: 0 none, 1 relative nudge, 2 spatial phase lock
ATTR_FACE_PHASE_U = "tss_phase_u"     # FLOAT: persistent U phase shift in texture cycles
ATTR_FACE_PHASE_V = "tss_phase_v"     # FLOAT: persistent V phase shift in texture cycles
ATTR_FACE_ZONE = "tss_zone"
ATTR_FACE_WEIGHT = "tss_design_height"
ATTR_EDGE_LOCK = "tss_lock"
ATTR_EDGE_STRUCTURE = "tss_structure"
ATTR_FACE_UV = "tss_uv_key"
ALL_FACE_INT_ATTRS = (ATTR_FACE_RING_PERIODS, ATTR_FACE_RIM, ATTR_FACE_BEVEL, ATTR_FACE_PHASE_MODE, ATTR_FACE_UV, ATTR_FACE_ZONE, ATTR_FACE_SHEET_ID, ATTR_FACE_REGION_ID, ATTR_FACE_ORIENT, ATTR_FACE_FIT_MODE)
ALL_FACE_FLOAT_ATTRS = (ATTR_FACE_WEIGHT, ATTR_FACE_SYNCED_U, ATTR_FACE_SYNCED_V, ATTR_FACE_PHASE_U, ATTR_FACE_PHASE_V)
ALL_EDGE_INT_ATTRS = (ATTR_EDGE_AUTOCUT, ATTR_EDGE_LOCK, ATTR_EDGE_STRUCTURE)


def ensure_bmesh_layers(bm):
    """Ensure all TSS custom data layers exist on the BMesh and return a dict of handles."""
    layers = {}
    for name in ALL_FACE_INT_ATTRS:
        layer = bm.faces.layers.int.get(name)
        if layer is None:
            layer = bm.faces.layers.int.new(name)
        layers[name] = layer

    for name in ALL_FACE_FLOAT_ATTRS:
        layer = bm.faces.layers.float.get(name)
        if layer is None:
            layer = bm.faces.layers.float.new(name)
        layers[name] = layer

    for name in ALL_EDGE_INT_ATTRS:
        layer = bm.edges.layers.int.get(name)
        if layer is None:
            layer = bm.edges.layers.int.new(name)
        layers[name] = layer

    return layers


def get_bmesh_layers(bm):
    """Read-only lookup of TSS layers on a BMesh (entries may be None if never created)."""
    layers = {}
    for name in ALL_FACE_INT_ATTRS:
        layers[name] = bm.faces.layers.int.get(name)
    for name in ALL_FACE_FLOAT_ATTRS:
        layers[name] = bm.faces.layers.float.get(name)
    for name in ALL_EDGE_INT_ATTRS:
        layers[name] = bm.edges.layers.int.get(name)
    return layers


def decode_orient(orient_mask):
    """Decode bitmask -> (rot_steps_0_to_3, flip_u, flip_v)."""
    mask = int(orient_mask or 0)
    rot = mask & 3
    flip_u = bool(mask & 4)
    flip_v = bool(mask & 8)
    return rot, flip_u, flip_v


def encode_orient(rot=0, flip_u=False, flip_v=False):
    """Encode (rot_steps_0_to_3, flip_u, flip_v) -> bitmask."""
    mask = (int(rot) % 4) & 3
    if flip_u:
        mask |= 4
    if flip_v:
        mask |= 8
    return mask


def copy_face_tss_attrs(src_face, dst_face, layers):
    """Copy all TSS face attributes from src_face to dst_face."""
    for name in (*ALL_FACE_INT_ATTRS, *ALL_FACE_FLOAT_ATTRS):
        layer = layers.get(name)
        if layer is not None:
            dst_face[layer] = src_face[layer]
