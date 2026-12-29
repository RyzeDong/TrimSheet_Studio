"""Viewport-only density checker. Coordinates are in source texels, not world units."""

from ..core.layout_service import resolve_layout_for_face
from ..schema.mesh_attrs import ATTR_FACE_SHEET_ID, ATTR_FACE_REGION_ID, get_bmesh_layers
from ..utils.uv_compat import bound_uv, uv_channels


def checker_triangles(bm, layout, sheets, target, world, normals, flip_sign):
    """Read the same per-face UV binding as the health check, including UV seams."""
    layers = get_bmesh_layers(bm)
    region = layers[ATTR_FACE_REGION_ID]
    sheet = layers[ATTR_FACE_SHEET_ID]
    fallback = bm.loops.layers.uv.get(target) if target else bm.loops.layers.uv.active
    if region is None or (target and fallback is None):
        return None
    channels = uv_channels(bm)
    coords, pixels = [], []
    # Blender's tessellation preserves the actual UV loop at each triangle corner.
    for tri in bm.calc_loop_triangles():
        face = tri[0].face
        if face.hide or face[region] <= 0:
            continue
        try:
            uv = fallback if target else bound_uv(face, layers, channels, fallback)
        except ValueError:
            # Missing channels are reported by the health checker.
            continue
        if uv is None:
            continue
        sid = face[sheet] if sheet is not None else 0
        width, height = resolve_layout_for_face(sid, layout, sheets)["resolution"]
        normal = (normals @ face.normal).normalized()
        offset = normal * (-0.002 if flip_sign else 0.002)
        for loop in tri:
            u, v = loop[uv].uv
            coords.append(world @ loop.vert.co + offset)
            pixels.append((u * width, v * height))
    return {"pos": coords, "texel": pixels} if coords else None


def create_shader():
    """Compile only inside a live GPU context. Fade sub-pixel checks to avoid moiré."""
    import gpu

    interface = gpu.types.GPUStageInterfaceInfo("tss_checker_iface")
    interface.smooth("VEC2", "cell")
    info = gpu.types.GPUShaderCreateInfo()
    info.push_constant("MAT4", "viewProjection")
    info.push_constant("FLOAT", "cellSize")
    info.push_constant("FLOAT", "opacity")
    info.vertex_in(0, "VEC3", "pos")
    info.vertex_in(1, "VEC2", "texel")
    info.vertex_out(interface)
    info.fragment_out(0, "VEC4", "fragColor")
    info.vertex_source("""
        void main() {
            gl_Position = viewProjection * vec4(pos, 1.0);
            cell = texel / cellSize;
        }
    """)
    info.fragment_source("""
        void main() {
            vec2 footprint = max(fwidth(cell), vec2(0.00001));
            vec2 wave = abs(fract(cell * 0.5) - 0.5) * 2.0 - 0.5;
            vec2 signXY = clamp(2.0 * wave / footprint, -1.0, 1.0);
            float fade = 1.0 - smoothstep(0.35, 1.0, max(footprint.x, footprint.y));
            fragColor = vec4(vec3(0.5 + 0.5 * signXY.x * signXY.y), opacity * fade);
        }
    """)
    return gpu.shader.create_from_info(info)
