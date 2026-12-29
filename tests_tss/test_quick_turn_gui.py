"""Real F9 redo for a second turn and a closing third turn in a fresh process."""

import os
from pathlib import Path
import sys
import traceback

import bmesh
import bpy

if bpy.app.background or bpy.data.filepath or not os.getenv("TSS_TEST_OUTPUT"):
    raise RuntimeError("Use a dedicated Blender test process")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import trim_sheet_studio as plugin
from trim_sheet_studio.ai_bridge import api
from trim_sheet_studio.core import layout_service
from trim_sheet_studio.schema.presets import get_preset_layout
from trim_sheet_studio.viewport.batch_cache import get_draw_cache

out = Path(os.environ["TSS_TEST_OUTPUT"])
ctx = bpy.context
ctx.preferences.view.show_splash = False
plugin.register()
win = ctx.window
area = next(a for a in win.screen.areas if a.type == "VIEW_3D")
region = next(r for r in area.regions if r.type == "WINDOW")


def event(key, x=540, y=414):
    win.event_simulate(type="MOUSEMOVE", value="NOTHING", x=x, y=y)
    for value in ("PRESS", "RELEASE"):
        win.event_simulate(type=key, value=value, x=x, y=y)


def log(message):
    with (out / "gui.log").open("a", encoding="utf8") as stream:
        print(message, file=stream)


def assert_turn(left):
    operators = ctx.window_manager.operators
    assert [op.bl_idname for op in list(operators)[-2:]] == ["TSS_OT_strip_turn"] * 2
    assert operators[-1].properties.turn_direction == ("LEFT" if left else "RIGHT")
    obj = ctx.object
    bm = bmesh.from_edit_mesh(obj.data)
    assert len(bm.faces) == 4 and len(bm.verts) == 10
    pts = [obj.matrix_world @ v.co for v in bm.verts]
    (edge,) = [e for e in bm.edges if e.select]
    assert edge == bm.select_history.active and bm.select_mode == {"EDGE"}
    assert all(abs((obj.matrix_world @ v.co).x - (4 if left else 1)) < 1e-5 for v in edge.verts)
    areas = sorted(round(f.calc_area() * 3, 5) for f in bm.faces)
    assert areas == [1, 1, 1, 2], areas
    for e in bm.edges:
        delta = obj.matrix_world.to_3x3() @ (e.verts[0].co - e.verts[1].co)
        assert min(abs(delta.x), abs(delta.y)) < 1e-5, "Diagonal bridge after redo"
    coords = {tuple(round(c, 4) for c in pt.xy) for pt in pts}
    cache = get_draw_cache()
    triangles = [pt for group in cache["region_tris"].values() for pt in group["coords"]]
    assert triangles and all(tuple(round(c, 4) for c in pt[:2]) in coords for pt in triangles)
    evaluated = obj.evaluated_get(ctx.evaluated_depsgraph_get())
    mesh = evaluated.to_mesh()
    try:
        assert sorted(v.co[:] for v in bm.verts) == sorted(v.co[:] for v in mesh.vertices)
    finally:
        evaluated.to_mesh_clear()
    log(("F9" if left else "before", sorted(coords)))


def check_closure(closed):
    bm = bmesh.from_edit_mesh(ctx.object.data)
    edge, = [e for e in bm.edges if e.select]
    assert bm.select_history.active == edge
    props = ctx.window_manager.operators[-1].properties
    assert props.turn_direction == ("RIGHT" if closed else "LEFT")
    assert props.closed_length_m == (3 if closed else 0)
    if closed:
        assert edge.is_contiguous and len(bm.faces) == 8
        assert {v.co[:] for v in edge.verts} == {(0, 0, 0), (.125, 0, 0)}
    else:
        assert edge.is_boundary and len(bm.faces) == 7
        assert all(v.co.y < -6 for v in edge.verts)
    log(("Closed" if closed else "Reopened", len(bm.faces)))


def closing_turn(km):
    bpy.ops.object.mode_set(mode="OBJECT")
    bpy.ops.object.select_all(action="SELECT")
    bpy.ops.object.delete()
    img = layout_service.generate_blockout_image(get_preset_layout("ULTIMATE_TRIM"))["image"]
    settings = ctx.scene.tss_settings
    settings.active_image = img
    settings.active_region_id = 6
    settings.show_id_overlay = False
    mesh = bpy.data.meshes.new("Trim")
    mesh.from_pydata([(0, 0, 0), (4, 0, 0), (4, .125, 0), (0, .125, 0)], [], [(0, 1, 2, 3)])
    obj = bpy.data.objects.new("4 m × 3 m", mesh)
    ctx.collection.objects.link(obj)
    ctx.view_layer.objects.active = obj
    obj.select_set(True)
    ctx.view_layer.update()
    assert api.assign_faces_region(obj.name, [0], 6, image_name=img.name)["ok"]
    assert api.apply_trim_sync(obj.name, image_name=img.name)["ok"]
    bpy.ops.object.mode_set(mode="EDIT")
    bpy.ops.mesh.select_mode(type="EDGE")
    bpy.ops.mesh.select_all(action="DESELECT")
    bm = bmesh.from_edit_mesh(mesh)
    end = next(e for e in bm.edges if all(v.co.x == 4 for v in e.verts))
    end.select_set(True)
    bm.select_history.add(end)
    bmesh.update_edit_mesh(mesh)
    space = area.spaces.active
    space.shading.color_type = "TEXTURE"
    space.shading.light = "FLAT"
    space.overlay.show_cursor = False
    space.region_3d.view_location = (2, -1.375, 0)
    space.region_3d.view_distance = 4.5
    bpy.ops.ed.undo_push(message="Strip")
    for key, length in (("F5", 3), ("F7", 4)):
        item = km.keymap_items.new("tss.strip_turn", type=key, value="PRESS")
        item.properties.length_m = length
        item.properties.turn_direction = "RIGHT"
    yield
    for key in ("F5", "F7", "F7"):
        event(key)
        yield
    check_closure(True)
    bpy.ops.screen.screenshot(filepath=str(out / "Quick_close.png"))
    event("F9")
    yield
    event("LEFTMOUSE", 760, 345)
    yield
    event("ESC")
    yield
    check_closure(False)


def scenario():
    event("ESC")
    yield
    bpy.ops.object.select_all(action="SELECT")
    bpy.ops.object.delete()
    img = bpy.data.images.new("F9", width=2048, height=2048)
    layout_service.save_layout(get_preset_layout("MIXED_TEST_BLOCKS", image_name=img.name), image=img)
    settings = ctx.scene.tss_settings
    settings.active_image = img
    settings.active_region_id = 3
    settings.show_id_overlay = True
    settings.keep_uv_in_01 = True
    settings.auto_assign_material = True
    bpy.ops.mesh.primitive_plane_add(size=1, location=(1.5, .5, 0))
    obj = ctx.object
    obj.scale = (3, 1, 1)
    ctx.view_layer.update()
    bpy.ops.object.mode_set(mode="EDIT")
    bpy.ops.mesh.select_mode(type="EDGE")
    bpy.ops.mesh.select_all(action="DESELECT")
    bm = bmesh.from_edit_mesh(obj.data)
    end = next(e for e in bm.edges if all(v.co.x > 0 for v in e.verts))
    end.select_set(True)
    bm.select_history.add(end)
    bmesh.update_edit_mesh(obj.data)
    bpy.ops.view3d.view_axis(type="TOP")
    area.spaces.active.region_3d.view_location = (1.5, 0., 0.)
    area.spaces.active.region_3d.view_distance = 5.6
    bpy.ops.ed.undo_push(message="Base")
    # Dispatch actual UI operations: invoking bpy.ops twice from Python and then
    # undoing can accidentally evaluate matrix_world before the redo callback.
    km = ctx.window_manager.keyconfigs.addon.keymaps.new(name="Mesh", space_type="EMPTY")
    km.keymap_items.new("tss.strip_turn", type="F6", value="PRESS")
    yield
    event("F6")
    yield
    assert len(ctx.object.data.materials) == 1
    event("F6")
    yield
    assert_turn(False)
    event("F9")
    yield
    # Expanded direction row in the F9 popup at factory UI scale.
    event("LEFTMOUSE", 760, 345)
    yield
    event("ESC")
    yield
    bpy.ops.screen.screenshot(filepath=str(out / "Quick_turn.png"))
    assert_turn(True)
    yield from closing_turn(km)
    plugin.unregister()
    log("END")
    bpy.ops.wm.quit_blender()


steps = scenario()


def run():
    try:
        with ctx.temp_override(window=win, area=area, region=region):
            next(steps)
        return .55
    except StopIteration:
        return None
    except Exception:
        log(traceback.format_exc())
        os._exit(1)


bpy.app.timers.register(run, first_interval=1.4, persistent=True)
