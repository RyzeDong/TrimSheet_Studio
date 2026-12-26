"""Build actual Trim test modules and a two-storey test building in a new background Blender."""

from pathlib import Path
from collections import defaultdict
import json
import math
import os
import sys
from time import perf_counter

import bpy
from mathutils import Vector, Matrix

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import trim_sheet_studio as tss
from trim_sheet_studio.ai_bridge import api
from trim_sheet_studio.core import layout_service as ls
from trim_sheet_studio.core.assembly import link_regions
from trim_sheet_studio.schema.rules import merge
from trim_sheet_studio.schema.layout_schema import normalize_layout

if not bpy.app.background or bpy.data.filepath:
    raise SystemExit("Use background --factory-startup in a fresh process.")
bpy.ops.wm.read_factory_settings(use_empty=True)
tss.register()
OUT = Path(os.environ.get("TSS_SAMPLES_DIR", str(ROOT / "samples")))
OUT.mkdir(parents=True, exist_ok=True)
sc = bpy.context.scene
sc.render.engine = "CYCLES"
sc.cycles.samples = 8
sc.cycles.use_denoising = True
sc.render.resolution_percentage = 100
sc.render.resolution_x, sc.render.resolution_y = 1440, 1000
sc.render.image_settings.file_format = "PNG"
sc.render.image_settings.color_mode = "RGB"
sc.render.use_file_extension = True
sc.tss_settings.remainder_mode = "STRICT_CROP"
sc.tss_settings.show_id_overlay = False
bpy.context.preferences.filepaths.save_version = 0
sc.view_settings.view_transform = "AgX"
world = bpy.data.worlds.new("Studio")
sc.world = world
world.use_nodes = True
bg = world.node_tree.nodes.get("Background")
bg.inputs[0].default_value = (0.76, 0.86, 1, 1)
bg.inputs[1].default_value = 0.72
stats = {}
SPEC = [
    ("Skirting", "SKIRT", (0, 0, 4, 0.15), (0.20, 0.28, 0.28)),
    ("Oak", "PANEL", (0, 0.15, 4, 0.75), (0.62, 0.37, 0.19)),
    ("Limewash", "WALL", (0, 0.75, 4, 3.25), (0.88, 0.815, 0.68)),
    ("Brass", "PANEL", (0, 3.25, 4, 3.35), (0.83, 0.57, 0.26)),
    ("Cornice", "PANEL", (0, 3.35, 4, 3.60), (0.27, 0.43, 0.43)),
    ("Upright", "JAMB", (0, 3.60, 0.12, 4), (0.21, 0.35, 0.35)),
    ("Cap", "PANEL", (0.12, 3.60, 3.12, 4), (0.70, 0.64, 0.51)),
    ("Inset", "LOCKED", (3.12, 3.60, 4, 4), (0.18, 0.29, 0.30)),
]
layout = normalize_layout(
    {
        "resolution": [2048, 2048],
        "texel_density_px_per_m": 512,
        "default_padding_px": 0,
        "regions": [
            dict(
                id=i + 1,
                uuid="architecture_" + n,
                name=n,
                rect_uv=[q / 4 for q in xy],
                color=[*color, 1],
            )
            for i, (n, role, xy, color) in enumerate(SPEC)
        ],
    }
)
for r, (_, role, _, _) in zip(layout["regions"], SPEC):
    merge(r, {"role": role})
start = perf_counter()
image = ls.generate_blockout_image(layout, "TSS_Metric_Architecture")["image"]
stats["generate_2048_ms"] = round(1000 * (perf_counter() - start), 2)
image.filepath_raw = str(OUT / "Architecture.png")
image.file_format = "PNG"
image.save()
image.pack()
image.filepath_raw = "//Architecture.png"
ls.export_layout_file(str(OUT / "Architecture.trim.json"), ls.get_layout(image))
sid = ls.get_image_sheet_id(image)
mats = {}


def mat(key, color, metal=0):
    m = bpy.data.materials.new(key)
    m.diffuse_color = (*color, 1.0)
    m.use_nodes = True
    shader = m.node_tree.nodes.get("Principled BSDF")
    shader.inputs["Base Color"].default_value = (*color, 1.0)
    shader.inputs["Metallic"].default_value = metal
    shader.inputs["Roughness"].default_value = 0.31 if metal else 0.64
    mats[key] = m


mat("Ivory", (0.68, 0.59, 0.43))
mat("Metal", (0.033, 0.092, 0.092), 0.36)
mat("Glass", (0.035, 0.104, 0.16), 0.53)
mat("Brass", (0.56, 0.28, 0.065), 0.64)
mat("Walnut", (0.26, 0.092, 0.036))
mat("Stone", (0.33, 0.37, 0.36))
mat("Slate", (0.085, 0.137, 0.155))
mat("Backdrop", (0.51, 0.57, 0.57))
mat("White", (0.8, 0.8, 0.8))
root = sc.collection
collection = root
M = Matrix.Identity(4)
modules = defaultdict(list)
part = 0


def place(obj):
    collection.objects.link(obj)
    obj.matrix_world = M.copy()
    if part:
        obj["kit_id"] = part
        modules[part].append(obj)
    return obj


def surface(name, verts, faces, material=None):
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(verts, [], faces)
    mesh.update()
    obj = place(bpy.data.objects.new(name, mesh))
    if material:
        mesh.materials.append(mats[material])
    return obj


def box(name, location, size, material, angle=0.0):
    x, y, z = location
    w, d, h = size
    points = [
        (a * w / 2, b * d / 2, c * h / 2)
        for c in (-1, 1)
        for a, b in [(-1, -1), (1, -1), (1, 1), (-1, 1)]
    ]
    rot = Matrix.Rotation(angle, 3, "Y")
    return surface(
        name,
        [Vector((x, y, z)) + rot @ Vector(q) for q in points],
        [(0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4), (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7)],
        material,
    )


def texture(obj, regions):
    for rid in sorted(set(regions)):
        ids = [i for i, k in enumerate(regions) if k == rid]
        r = api.assign_faces_region(obj.name, ids, rid, image_name=image.name)
        if not r["ok"] or r.get("pending"):
            raise RuntimeError((obj.name, r))
    sync = api.apply_trim_sync(
        obj.name, list(range(len(regions))), image_name=image.name, remainder_mode="STRICT_CROP"
    )
    if not sync["ok"]:
        raise RuntimeError((obj.name, sync))
    return obj


def strip(name, width, z, h, region, y=0, x=0):
    return texture(
        surface(
            name, [(x, y, z), (x + width, y, z), (x + width, y, z + h), (x, y, z + h)], [(0, 1, 2, 3)]
        ),
        [region],
    )


def opening(w, door, wide):
    x = w / 2
    a = (1.9 if wide else 1.1) if door else (2.4 if wide else 1.6)
    b = 0 if door else 1.02
    top = 2.56
    for side in (-1, 1):
        xx = x + side * (a / 2 + 0.06)
        strip("Reveal", 0.12, b, top - b, 6, -0.066, xx - 0.06)
        box("Timber", (xx, -0.016, (b + top) * 0.5), (0.12, 0.09, top - b), "Metal")
    box("Lintel", (x, -0.05, top + 0.08), (a + 0.34, 0.20, 0.16), "Metal")
    box("Header detail", (x, -0.076, top + 0.175), (a + 0.48, 0.25, 0.035), "Brass")
    if not door:
        box("Sill", (x, -0.06, b - 0.055), (a + 0.39, 0.32, 0.11), "Ivory")
    count = (2 if wide else 1) if door else (4 if wide else 3)
    for i in range(count):
        cx = x - a / 2 + a * (i + 0.5) / count
        pane = a / count
        box("Glass", (cx, 0.015, (top + b) / 2), (pane, 0.065, top - b), "Glass")
        for side in (-1, 1):
            box(
                "Mullion",
                (cx + side * (pane / 2 - 0.018), -0.032, (b + top) / 2),
                (0.036, 0.065, top - b),
                "Metal",
            )
        if door:
            box("Kick", (cx, -0.032, 0.36), (pane - 0.07, 0.08, 0.72), "Walnut")
            box("Panel", (cx, -0.078, 0.36), (pane - 0.20, 0.03, 0.51), "Metal")
            box(
                "Handle", (cx + (0.27 if i == 0 else -0.27), -0.103, 1.11), (0.034, 0.058, 0.39), "Brass"
            )
        for h in (b + 0.018, top - 0.42, top - 0.018):
            box("Transom", (cx, -0.032, h), (pane, 0.06, 0.042), "Metal")


def wall(width, hole="", wide=False):
    door = hole == "door"
    aperture = (1.9 if wide else 1.1) if door else (2.4 if wide else 1.6)
    xs = [0, (width - aperture) / 2, (width + aperture) / 2, width] if hole else [0, width]
    zs = [0, 0.15, 0.75] + (([2.56] if door else [1.02, 2.56]) if hole else []) + [3.0]
    verts = [(x, 0, z) for z in zs for x in xs]
    faces, regions = [], []
    n = len(xs)
    for i in range(len(zs) - 1):
        for j in range(n - 1):
            if j == 1 and (0 if door else 1.02) <= zs[i] < 2.56:
                continue
            k = i * n + j
            faces.append((k, k + 1, k + 1 + n, k + n))
            regions.append(min(i + 1, 3))
    obj = texture(surface(hole or "Wall", verts, faces), regions)
    # Explicitly carry the UV phase across the three columns below a window.
    if hole == "window":
        for first in (1, 4):
            link_regions("RUN", [(obj, zone) for zone in range(first, first + 3)])
    # Short return faces and window frames are separate trim modules.
    if hole:
        opening(width, door, wide)
    return obj


def corner(angle=90, curve=False):
    points = [(0, 0), (1, 0), (1 + math.cos(math.radians(angle)), math.sin(math.radians(angle)))]
    if curve:
        points = [(math.sin(i * math.pi / 16), 1 - math.cos(i * math.pi / 16)) for i in range(9)]
    vs = [(x, y, z) for z in [0, 0.15, 0.75, 3] for x, y in points]
    n = len(points)
    faces = [(i, i + 1, i + 1 + n, i + n) for i in range(n * 3) if i % n < n - 1]
    return texture(surface("Return", vs, faces), [1 + i // (n - 1) for i in range(len(faces))])


def pillar():
    box("Column", (0.2, 0.1, 1.5), (0.32, 0.26, 3.0), "Ivory")
    strip("Inset", 0.12, 0.25, 2.5, 6, -0.039, 0.14)
    for z in (0.125, 2.875):
        box("Capital", (0.2, 0.1, z), (0.42, 0.35, 0.25), "Metal")
        box("Inlay", (0.2, 0.1, z), (0.44, 0.37, 0.038), "Brass")


def component(k):
    if k in (1, 2, 3, 4, 9, 10):
        return wall({1: 1, 2: 2, 3: 4, 4: 6, 9: 0.5, 10: 8}[k])
    if k in (5, 6, 11, 12):
        return wall(4 if k > 8 else 3, "door" if k in (5, 11) else "window", k > 8)
    if k == 7:
        base = strip("Loose base", 2, 0, 0.15, 1, -0.022)
        upper = strip("Loose wall", 2, 0.145, 2.855, 3)
        link_regions("HEIGHT", [(base, 1), (upper, 1)])
        return base
    if k in (8, 13, 14, 15):
        return corner({8: 90, 13: -90, 14: 45, 15: 90}[k], k == 15)
    if k in (16, 17):
        pillar()
        if k == 17:
            box("Corner post", (0.2, 0.33, 1.5), (0.39, 0.33, 3), "Metal")
        return
    if k in (18, 19, 20, 24):
        w, h, rid = {18: (4, 0.1, 4), 19: (4, 0.25, 5), 20: (0.34, 0.10, 4), 24: (3, 0.40, 7)}[k]
        box("Profile", (w / 2, 0.077, h / 2), (w, 0.15, h), "Metal")
        return strip("Trim", w, 0, h, rid)
    if k == 21:
        length = 1.28
        box("Brace", (0.59, 0.08, 0.35), (length, 0.15, 0.10), "Walnut", -0.46)
        v = [
            (
                x * math.cos(0.46) - z * math.sin(0.46) + 0.04,
                0,
                x * math.sin(0.46) + z * math.cos(0.46) + 0.025,
            )
            for x, z in [(0, 0), (length, 0), (length, 0.1), (0, 0.1)]
        ]
        return texture(surface("Brace face", v, [(0, 1, 2, 3)]), [4])
    if k == 22:
        strip("Vent", 0.88, 0, 0.40, 8)
        for i in range(5):
            box("Louver", (0.44, -0.03, 0.044 + i * 0.078), (0.8, 0.06, 0.022), "Brass")
        return
    if k == 23:
        strip("Crown", 1, 0, 0.25, 5)
        return texture(
            surface("Crown return", [(1, 0, 0), (1, 1, 0), (1, 1, 0.25), (1, 0, 0.25)], [(0, 1, 2, 3)]),
            [5],
        )


NAMES = [
    "Wall 1m",
    "Wall 2m",
    "Wall 4m",
    "Welded 6m",
    "Door",
    "Window",
    "Overlap",
    "External",
    "Half",
    "Long 8m",
    "Double door",
    "Wide window",
    "Internal",
    "Chamfer",
    "Radius",
    "Column",
    "Corner post",
    "String course",
    "Cornice",
    "Return cap",
    "Brace",
    "Vent",
    "Eaves",
    "Parapet",
]


def setup_camera(center, direction, scale):
    camera = bpy.data.objects.get("Inspection")
    if not camera:
        camera = bpy.data.objects.new("Inspection", bpy.data.cameras.new("Inspection"))
        root.objects.link(camera)
        sc.camera = camera
        sun = bpy.data.lights.new("Sun", "SUN")
        sun.energy = 2.8
        sun.angle = 0.15
        lamp = bpy.data.objects.new("Sun", sun)
        root.objects.link(lamp)
        lamp.rotation_euler = Vector((0.55, 0.6, -1.0)).to_track_quat("-Z", "Y").to_euler()
    camera.location = Vector(center) + Vector(direction)
    camera.rotation_euler = (-Vector(direction)).to_track_quat("-Z", "Y").to_euler()
    camera.data.type = "ORTHO"
    camera.data.ortho_scale = scale
    for screen in bpy.data.screens:
        for area in screen.areas:
            if area.type == "VIEW_3D":
                space = area.spaces.active
                space.region_3d.view_perspective = "CAMERA"
                space.overlay.show_overlays = False
                space.shading.color_type = "TEXTURE"
                space.shading.light = "STUDIO"
                space.shading.show_cavity = True
                space.shading.show_object_outline = False


def save(stem, render=True):
    bpy.context.view_layer.update()
    sc.render.filepath = "//" + stem + ".png"
    bpy.ops.wm.save_as_mainfile(
        filepath=str(OUT / (stem + ".blend")), compress=True, relative_remap=False
    )
    if render and "--fast" not in sys.argv:
        bpy.ops.render.render(write_still=True)


def check(stem):
    records = {}
    bpy.context.view_layer.update()
    for k, objects in sorted(modules.items()):
        issues, faces, mapped = [], 0, 0
        for o in objects:
            if o.type != "MESH":
                continue
            assert all(len(p.vertices) == 4 and p.area > 1e-10 for p in o.data.polygons), o.name
            faces += len(o.data.polygons)
            if o.data.attributes.get("tss_region_id"):
                health = api.check_trim_health(o.name, tolerance=0.05, image_name=image.name)
                mapped += health["assigned_faces"]
                if not health["healthy"]:
                    print(
                        "ANOMALY",
                        o.name,
                        str(health)[:550],
                        [
                            (
                                p.index,
                                o.data.attributes["tss_region_id"].data[p.index].value,
                                tuple(p.center),
                                [tuple(o.data.uv_layers.active.data[i].uv) for i in p.loop_indices],
                            )
                            for p in o.data.polygons
                            if p.index in health["issue_face_indices"]
                        ][:2],
                    )
                    issues.append([o.name, health["issue_face_indices"]])
        records[k] = dict(name=NAMES[k - 1], quads=faces, mapped=mapped, issues=issues)
    stats[stem] = records
    print(
        "KIT CHECK",
        stem,
        len(records),
        [(k, r["issues"][:2]) for k, r in records.items() if r["issues"]],
        flush=True,
    )


def update(h):
    start = perf_counter()
    r = api.set_region_rules(2, {"height_m": h}, image.name)
    print("UPDATE", h, len(r.get("updated", [])), r.get("skipped"), flush=True)
    stats["last_panel_update_count"] = len(r.get("updated", []))
    assert r["ok"] and not r["skipped"], r
    return round((perf_counter() - start) * 1000, 2)


def build_library():
    global collection, M, part
    x, z = 0, 0
    widths = [1, 2, 4, 6, 3, 3, 2, 2, 0.5, 8, 4, 4, 1, 1.8, 1, 0.4, 0.45, 4, 4, 0.34, 2, 0.88, 1, 3]
    for k in range(1, 25):
        if k in (5, 9, 13, 19):
            x = 0
            z -= 3.65
        part = k
        collection = bpy.data.collections.new("%02d  %s" % (k, NAMES[k - 1]))
        root.children.link(collection)
        M = Matrix.Translation((x, 0, z))
        component(k)
        x += widths[k - 1] + 0.5
        if k in (8, 24):
            setup_camera(
                (7.3 if k == 8 else 9.0, 0, -0.30 if k == 8 else -5.95),
                (3, -40, 3),
                17.3 if k == 8 else 28.0,
            )
            check(f"kit_{k}")
            stats[f"batch_{k}_ms"] = update(0.5)
            update(0.60)
            save(f"Kit_{k:02d}")
    part = 0
    M = Matrix.Identity(4)


build_library()


def at(x, y, z, angle=0, tag=0):
    global M, part
    part = tag
    M = Matrix.Translation((x, y, z)) @ Matrix.Rotation(math.radians(angle), 4, "Z")


def use(k, x, y, z, angle=0):
    at(x, y, z, angle, k)
    return component(k)


def detail(state):
    if "--fast" not in sys.argv:
        setup_camera((1.2, 0, 0.56), (0, -6, 0), 1.8)
        sc.render.filepath = str(OUT / f"Detail_{state}.png")
        bpy.ops.render.render(write_still=True)


def building():
    global collection
    from trim_sheet_studio.core.assembly import store_links

    for objects in modules.values():
        for o in objects:
            bpy.data.objects.remove(o, do_unlink=True)
    for c in list(root.children):
        bpy.data.collections.remove(c)
    modules.clear()
    store_links([])
    at(0, 0, 0)
    collection = bpy.data.collections.new("00  Site")
    root.children.link(collection)
    box("Studio ground", (6, 4, -0.44), (200, 200, 0.12), "Backdrop")
    box("Plinth", (6, 4, -0.21), (14.4, 10.4, 0.34), "Stone")
    box("Paving", (6, 4, -0.04), (14.1, 10.1, 0.08), "Ivory")
    for i in range(3):
        box(
            "Entry steps",
            (6, -1.18 - 0.30 * i, -0.075 - 0.11 * i),
            (3.9 + 0.36 * i, 0.38, 0.13),
            "Stone",
        )
    for level in range(2):
        z = level * 3
        collection = bpy.data.collections.new(f"0{level + 1}  Facade")
        root.children.link(collection)
        if level == 0:
            for x, k in [(0, 12), (4, 11), (8, 12)]:
                use(k, x, 0, z)
            use(6, 12, 0, z, 90)
            use(5, 12, 3, z, 90)
            use(2, 12, 6, z, 90)
            use(10, 12, 8, z, 180)
            use(3, 4, 8, z, 180)
            use(4, 0, 8, z, -90)
            use(7, 0, 2, z, -90)
        else:
            for x in (0, 3, 6, 9):
                use(6, x, 0, z)
            use(12, 12, 0, z, 90)
            runs = [use(1, 12, 4 + i, z, 90) for i in range(4)]
            link_regions("RUN", [(o, 1) for o in runs])
            use(10, 12, 8, z, 180)
            use(9, 4, 8, z, 180)
            use(6, 3.5, 8, z, 180)
            use(9, 0.5, 8, z, 180)
            use(10, 0, 8, z, -90)
        for x in (0, 4, 8, 12) if not level else (0, 3, 6, 9, 12):
            use(17 if x == 0 else 16, x - 0.2, -0.24, z)
        for y in (0, 3, 6, 8) if not level else (0, 4, 8):
            use(16, 12.24, y - 0.2, z, 90)
        at(0, 0, 0)
        box("Floor", (6, 4, z + 2.95), (12.38, 8.38, 0.14), "Metal")
        for x in (0, 4, 8):
            use(18, x, -0.248, z + 2.93)
            use(19, x, -0.215, z + 2.68)
        for y in (0, 4):
            use(18, 12.248, y, z + 2.93, 90)
            use(19, 12.215, y, z + 2.68, 90)
        use(20, -0.16, -0.26, z + 2.94)
    collection = bpy.data.collections.new("03  Canopy and roof")
    root.children.link(collection)
    at(0, 0, 0)
    box("Canopy", (6, -0.71, 2.62), (4.38, 1.65, 0.15), "Metal")
    box("Canopy lip", (6, -1.51, 2.64), (4.39, 0.075, 0.072), "Brass")
    for x in (4.06, 7.94):
        use(21, x, -1.3, 1.96, 90)
    at(0, 0, 0)
    box("Roof", (6, 4, 6.07), (12.82, 8.82, 0.14), "Slate")
    box("Roofline", (6, 4, 6.16), (12.6, 8.6, 0.09), "Brass")
    for x in (0, 3, 6, 9):
        use(24, x, -0.10, 6.18)
        use(24, 12 - x, 8.1, 6.18, 180)
    at(0, 0, 0)
    for x in (0, 12):
        box("Parapet side", (x, 4, 6.38), (0.22, 8.2, 0.4), "Ivory")
    box("Coping", (6, 4, 6.61), (12.48, 8.48, 0.10), "Metal")
    use(23, 11.24, -0.24, 5.69)
    for x in (1.5, 9.6):
        use(22, x, -0.12, 6.18)
    # Rooftop pavilion with rounded corner, chamfer and recessed access.
    use(8, 7.1, 3.3, 6.66)
    use(13, 5.1, 4.3, 6.66)
    use(14, 6.1, 3.3, 6.66)
    use(15, 3.8, 4.3, 6.66, 180)
    at(0, 0, 0)
    box("Roof plant", (5.45, 5.47, 8.14), (4.65, 2.68, 2.94), "Stone")
    box("Plant screen", (5.0, 3.55, 8.14), (4.17, 0.36, 2.94), "Metal")
    for i in range(25):
        box("Screen fin", (3.05 + i * 0.16, 3.344, 8.14), (0.055, 0.12, 2.91), "Walnut")
    box("Roof awning", (5.45, 5, 9.71), (5.82, 3.92, 0.16), "Metal")
    for x in (3.05, 4.32, 5.59):
        use(22, x, 3.27, 8.52)
    at(0, 0, 0)
    bpy.context.view_layer.update()
    setup_camera((6, 3.4, 4.1), (15, -25, 11), 22.0)
    start = perf_counter()
    r = api.set_region_rules(1, {}, image.name)
    print("SKIRT", len(r.get("updated", [])), r.get("skipped"))
    assert r["ok"] and not r["skipped"], r
    stats["whole_ms"] = round(1000 * (perf_counter() - start), 2)
    check("building_before")
    assert len(modules) == 24, sorted(modules)
    save("Building_before")
    detail("Before")
    setup_camera((6, 3.4, 4.1), (15, -25, 11), 22.0)
    stats["whole_change_ms"] = update(0.45)
    check("building_after")
    save("Building_after")
    detail("After")
    update(0.6)
    check("building_restore")
    (OUT / "measurements.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    assert not any(
        rec["issues"]
        for key in ("kit_8", "kit_24", "building_before", "building_after", "building_restore")
        for rec in stats[key].values()
    )


building()


def calibration():
    """Leave the left square untouched for artists to try the first assignment."""
    global collection
    from trim_sheet_studio.core.assembly import store_links

    for obj in list(sc.objects):
        if obj.type == "MESH":
            bpy.data.objects.remove(obj, do_unlink=True)
    for child in list(root.children):
        bpy.data.collections.remove(child)
    store_links([])
    collection = root
    at(0, 0, 0)
    a = strip("01  Try here - 1 m", 1, 0, 1, 3)
    b = strip("02  Reference - 15 cm", 1, 0, 1, 3, x=1.10)
    proposal = api.assign_faces_region(b.name, [0], 1, image_name=image.name)
    assert proposal.get("pending") and len(b.data.polygons) == 1, proposal
    result = api.apply_trim_sync(b.name)
    assert result["ok"] and len(b.data.polygons) == 2, result
    health = api.check_trim_health(b.name)
    assert health["healthy"] and all(
        abs(d - 512) < 0.01 for row in health["density_px_per_m"].values() for d in row
    ), health
    a.select_set(True)
    bpy.context.view_layer.objects.active = a
    sc.tss_settings.active_region_id = 1
    sc.tss_settings.show_cut_preview = True
    setup_camera((1.05, 0, 0.5), (0, -3, 0), 2.32)
    save("Calibration")
    print("CALIBRATION", health["density_px_per_m"])


calibration()
