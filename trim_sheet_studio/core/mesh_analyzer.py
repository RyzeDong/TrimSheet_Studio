# -*- coding: utf-8 -*-
"""
AI-Friendly Mesh Group Analyzer.

Clusters mesh faces by connectivity + normal orientation + height band into compact,
human & LLM-readable JSON summaries so an AI agent (e.g. via Blender MCP) can accurately
assign Trim Sheet regions without drowning in thousands of raw vertex coordinates.
"""

import math
import bmesh
from mathutils import Vector

from ..schema.mesh_attrs import ATTR_FACE_REGION_ID, get_bmesh_layers
from .ring_topology import get_quad_frame


def _classify_normal(n_w):
    if n_w.z > 0.75:
        return "TOP"
    if n_w.z < -0.75:
        return "BOTTOM"
    return "VERTICAL"


def analyze_mesh_groups(obj, angle_threshold_deg=35.0):
    """
    Cluster faces on `obj` into semantic groups and return a compact JSON-serializable summary.
    """
    if obj is None or obj.type != "MESH":
        return {"ok": False, "error": "目标不是网格物体"}

    is_edit = (obj.mode == "EDIT")
    if is_edit:
        bm = bmesh.from_edit_mesh(obj.data)
    else:
        bm = bmesh.new()
        bm.from_mesh(obj.data)

    try:
        bm.faces.ensure_lookup_table()
        layers = get_bmesh_layers(bm)
        region_layer = layers.get(ATTR_FACE_REGION_ID)
        mw = obj.matrix_world
        cos_thresh = math.cos(math.radians(angle_threshold_deg))

        # World Z bounding box for relative height band (BOTTOM / MIDDLE / TOP)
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
            n0 = (mw.to_3x3() @ f.normal)
            n0 = n0.normalized() if n0.length > 1e-8 else Vector((0, 0, 1))
            cls0 = _classify_normal(n0)
            rid0 = int(f[region_layer]) if region_layer is not None else 0

            # Flood-fill connected faces with same normal class & similar height/region
            comp = []
            queue = [f]
            visited.add(f)
            while queue:
                cur = queue.pop()
                comp.append(cur)
                cn = (mw.to_3x3() @ cur.normal)
                cn = cn.normalized() if cn.length > 1e-8 else Vector((0, 0, 1))
                for e in cur.edges:
                    if len(e.link_faces) != 2:
                        continue
                    nf = e.link_faces[0] if e.link_faces[1] == cur else e.link_faces[1]
                    if nf in visited:
                        continue
                    nn = (mw.to_3x3() @ nf.normal)
                    nn = nn.normalized() if nn.length > 1e-8 else Vector((0, 0, 1))
                    nrid = int(nf[region_layer]) if region_layer is not None else 0
                    if _classify_normal(nn) == cls0 and cn.dot(nn) >= cos_thresh and nrid == rid0:
                        visited.add(nf)
                        queue.append(nf)

            # Summarize component dimensions & elevation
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
    finally:
        if not is_edit:
            bm.free()
