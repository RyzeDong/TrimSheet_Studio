# -*- coding: utf-8 -*-
"""
AI-Friendly Mesh Group Analyzer.

Clusters mesh faces by connectivity + normal orientation + sheet/region into compact,
human & LLM-readable JSON summaries so an AI agent (e.g. via Blender MCP) can accurately
assign Trim Sheet regions without drowning in thousands of raw vertex coordinates.
"""

import math
from mathutils import Vector

from ..schema.mesh_attrs import ATTR_FACE_REGION_ID, ATTR_FACE_SHEET_ID, get_bmesh_layers
from .ring_topology import get_quad_frame
from .transaction import bmesh_view, metric_matrix, normal_matrix


def _classify_normal(n_w):
    if n_w.z > 0.75:
        return "TOP"
    if n_w.z < -0.75:
        return "BOTTOM"
    return "VERTICAL"


def _world_normal(n_mat, normal, flip_sign=False):
    n_w = n_mat @ normal
    if flip_sign:
        n_w = -n_w
    return n_w.normalized() if n_w.length > 1e-8 else Vector((0.0, 0.0, 1.0))


def analyze_mesh_groups(obj, angle_threshold_deg=35.0):
    """
    Cluster faces on `obj` into semantic groups and return a compact JSON-serializable summary.
    Uses scene metric units, inverse-transpose normals, fresh Edit Mode face indices,
    and isolates faces belonging to different Trim Sheets.
    """
    if obj is None or obj.type != "MESH":
        return {"ok": False, "error": "目标不是网格物体"}

    with bmesh_view(obj) as (bm, _is_edit):
        bm.faces.index_update()
        bm.faces.ensure_lookup_table()
        layers = get_bmesh_layers(bm)
        region_layer = layers.get(ATTR_FACE_REGION_ID)
        sheet_layer = layers.get(ATTR_FACE_SHEET_ID)
        mw = metric_matrix(obj)
        n_mat = normal_matrix(mw)
        flip_sign = mw.to_3x3().determinant() < 0.0
        cos_thresh = math.cos(math.radians(angle_threshold_deg))

        all_z = [(mw @ v.co).z for v in bm.verts]
        z_min = min(all_z) if all_z else 0.0
        z_max = max(all_z) if all_z else 1.0
        z_span = max(1e-4, z_max - z_min)

        visited = set()
        groups = []
        gid = 0

        for f in bm.faces:
            if f in visited:
                continue
            n0 = _world_normal(n_mat, f.normal, flip_sign)
            cls0 = _classify_normal(n0)
            rid0 = int(f[region_layer]) if region_layer is not None else 0
            sid0 = int(f[sheet_layer]) if sheet_layer is not None else 0

            comp = []
            queue = [f]
            visited.add(f)
            while queue:
                cur = queue.pop()
                comp.append(cur)
                cn = _world_normal(n_mat, cur.normal, flip_sign)
                for e in cur.edges:
                    if len(e.link_faces) != 2:
                        continue
                    nf = e.link_faces[0] if e.link_faces[1] == cur else e.link_faces[1]
                    if nf in visited:
                        continue
                    nn = _world_normal(n_mat, nf.normal, flip_sign)
                    nrid = int(nf[region_layer]) if region_layer is not None else 0
                    nsid = int(nf[sheet_layer]) if sheet_layer is not None else 0
                    if (
                        _classify_normal(nn) == cls0
                        and cn.dot(nn) >= cos_thresh
                        and nrid == rid0
                        and nsid == sid0
                    ):
                        visited.add(nf)
                        queue.append(nf)

            quad_count = sum(1 for cf in comp if len(cf.verts) == 4)
            centers = [mw @ cf.calc_center_median() for cf in comp]
            avg_z = sum(c.z for c in centers) / len(centers)
            rel_z = (avg_z - z_min) / z_span
            height_band = "BOTTOM" if rel_z < 0.30 else ("TOP" if rel_z > 0.70 else "MIDDLE")

            total_u = 0.0
            avg_v = 0.0
            v_samples = 0
            for cf in comp:
                if len(cf.verts) == 4:
                    fr = get_quad_frame(cf, mw, 0)
                    if fr:
                        total_u += fr["len_u"]
                        avg_v += fr["len_v"]
                        v_samples += 1

            groups.append({
                "group_id": gid,
                "normal_class": cls0,
                "height_band": height_band,
                "avg_z_m": round(avg_z, 3),
                "face_count": len(comp),
                "quad_ratio": round(quad_count / max(1, len(comp)), 2),
                "approx_total_width_m": round(total_u, 3),
                "approx_strip_height_m": round(avg_v / max(1, v_samples), 3),
                "current_sheet_id": sid0,
                "current_region_id": rid0,
                "face_indices": [cf.index for cf in comp],
            })
            gid += 1

        return {
            "ok": True,
            "object_name": obj.name,
            "total_faces": len(bm.faces),
            "bbox_height_m": round(z_span, 3),
            "group_count": len(groups),
            "groups": groups,
        }
