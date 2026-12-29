"""Window events: E, native move gizmo, F9, G, snap, history and exit."""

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
        char = {"MINUS":"-", "TWO":"2", "THREE":"3", "ONE":"1", "PERIOD":".", "SEVEN":"7", "FIVE":"5"}.get(key, "")
        win.event_simulate(type=key, value=value, x=x, y=y, **({"unicode": char} if value == "PRESS" and char else {}))


def log(message):
    with (out / "gui.log").open("a", encoding="utf8") as stream:
        print(message, file=stream)


def status():
    from trim_sheet_studio.operators import quick_edit
    bm = bmesh.from_edit_mesh(ctx.object.data)
    log((quick_edit.active_tool(ctx), len(bm.faces), len(bm.verts)-len(bm.edges)+len(bm.faces)))


def scenario():
    event("ESC")
    yield
    bpy.ops.object.select_all(action="SELECT")
    bpy.ops.object.delete()
    img = bpy.data.images.new("End", width=2048, height=2048)
    layout_service.save_layout(get_preset_layout("ULTIMATE_TRIM", image_name=img.name), image=img)
    settings = ctx.scene.tss_settings
    settings.active_image = img
    settings.active_region_id = 4
    mesh = bpy.data.meshes.new("Trim")
    mesh.from_pydata([(0, 0, 0), (4, 0, 0), (4, .25, 0), (0, .25, 0)], [], [(0, 1, 2, 3)])
    obj = bpy.data.objects.new("Trim", mesh)
    ctx.collection.objects.link(obj)
    ctx.view_layer.objects.active = obj
    obj.select_set(True)
    ctx.view_layer.update()
    assert api.assign_faces_region(obj.name, [0], 4, image_name=img.name)["ok"]
    bpy.ops.view3d.view_axis(type="TOP")
    assert bpy.ops.tss.quick_mode(tool="strip_turn") == {"FINISHED"}
    assert ctx.mode == "EDIT_MESH"
    bpy.ops.mesh.select_all(action="DESELECT")
    bm = bmesh.from_edit_mesh(mesh)
    end = next(e for e in bm.edges if all(v.co.x == 4 for v in e.verts))
    end.select_set(True)
    bm.select_history.add(end)
    bmesh.update_edit_mesh(mesh)
    bpy.ops.ed.undo_push(message="Base")
    yield
    from trim_sheet_studio.operators.quick_edit import active_tool
    from bpy_extras.view3d_utils import location_3d_to_region_2d
    from mathutils import Vector
    assert active_tool(ctx) == "strip_turn"
    assert ctx.workspace.tools.from_space_view3d_mode("EDIT_MESH").idname == "builtin.move"
    event("E")
    yield
    assert ctx.window_manager.operators[-1].bl_idname == "TSS_OT_strip_turn"
    event("F9")
    yield
    event("ESC")
    yield
    assert active_tool(ctx) == "strip_turn"
    view = area.spaces.active.region_3d
    view.view_location = (2, -1, 0)
    view.view_distance = 5
    yield
    pos = location_3d_to_region_2d(region, view, Vector((3.875, -.75, 0)))
    x, y = int(pos.x + region.x), int(pos.y + region.y) + 58
    win.event_simulate(type="MOUSEMOVE", value="NOTHING", x=x, y=y)
    yield
    win.event_simulate(type="LEFTMOUSE", value="PRESS", x=x, y=y)
    yield
    win.event_simulate(type="MOUSEMOVE", value="NOTHING", x=x, y=y-35)
    yield
    win.event_simulate(type="MOUSEMOVE", value="NOTHING", x=x, y=y-85)
    yield
    win.event_simulate(type="LEFTMOUSE", value="RELEASE", x=x, y=y-85)
    yield
    status()
    assert min(v.co.y for v in bmesh.from_edit_mesh(mesh).verts) < -.8, "Move arrow"
    assert ctx.window_manager.tss_end_length > 1.05
    assert bpy.ops.tss.set_turn_length(length=3) == {"FINISHED"}
    yield
    assert min(v.co.y for v in bmesh.from_edit_mesh(mesh).verts) == -2.75
    for keys in (("E",), ("G","X","MINUS","THREE","RET"), ("E",),
                 ("G","Y","ONE","PERIOD","SEVEN","FIVE","RET")):
        for key in keys:
            event(key)
        yield
        status()
    bm = bmesh.from_edit_mesh(mesh)
    assert len(bm.faces) == 8 and bm.select_history.active.is_contiguous
    assert ctx.window_manager.tss_end_length == 3
    assert bpy.ops.ed.undo() == {"FINISHED"}
    yield
    assert len(bmesh.from_edit_mesh(ctx.object.data).faces) == 7
    assert bpy.ops.ed.redo() == {"FINISHED"}
    yield
    assert len(bmesh.from_edit_mesh(ctx.object.data).faces) == 8
    event("ESC")
    yield
    assert not active_tool(ctx)
    event("E")
    yield
    status()
    event("ESC")
    yield
    assert len(bmesh.from_edit_mesh(ctx.object.data).faces) > 8
    for tool, primitive in (("strip_to_tube", "plane"), ("trim_solidify", "plane")):
        bpy.ops.object.mode_set(mode="OBJECT")
        bpy.ops.mesh.primitive_plane_add(size=1)
        ctx.object.scale.x = 4
        ctx.object.scale.y = .25
        target = ctx.object
        ctx.view_layer.update()
        assert api.assign_faces_region(target.name, list(range(len(target.data.polygons))), 4, image_name=img.name)["ok"]
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.tss.quick_mode(tool=tool)
        bpy.ops.mesh.select_all(action="SELECT")
        yield
        event("E")
        yield
        status()
        assert ctx.window_manager.operators[-1].bl_idname == "TSS_OT_" + tool
        assert len(bmesh.from_edit_mesh(target.data).faces) > 1
        event("ESC")
        yield
        assert not active_tool(ctx)

    # Native interactive Bevel mode: Ctrl+B drag -> confirm -> native MESH_OT_bevel stays in F9 -> cancel_bevel restores cube
    bpy.ops.object.mode_set(mode="OBJECT")
    bpy.ops.mesh.primitive_cube_add()
    cube = ctx.object
    ctx.view_layer.update()
    assert api.assign_faces_region(cube.name, list(range(len(cube.data.polygons))), 4, image_name=img.name)["ok"]
    bpy.ops.object.mode_set(mode="EDIT")
    bpy.ops.tss.quick_mode(tool="trim_bevel")
    bpy.ops.mesh.select_all(action="DESELECT")
    bm = bmesh.from_edit_mesh(cube.data)
    edge = next(iter(bm.edges))
    edge.select_set(True)
    bm.select_history.add(edge)
    bmesh.update_edit_mesh(cube.data)
    yield
    win.event_simulate(type="MOUSEMOVE", value="NOTHING", x=540, y=414)
    win.event_simulate(type="B", value="PRESS", x=540, y=414, ctrl=True)
    win.event_simulate(type="B", value="RELEASE", x=540, y=414, ctrl=True)
    yield
    win.event_simulate(type="MOUSEMOVE", value="NOTHING", x=620, y=414)
    yield
    win.event_simulate(type="LEFTMOUSE", value="PRESS", x=620, y=414)
    win.event_simulate(type="LEFTMOUSE", value="RELEASE", x=620, y=414)
    yield
    status()
    assert ctx.window_manager.operators[-1].bl_idname == "MESH_OT_bevel", ctx.window_manager.operators[-1].bl_idname
    bm = bmesh.from_edit_mesh(cube.data)
    assert len(bm.faces) > 6
    assert any(f[bm.faces.layers.int["tss_bevel"]] == 2 for f in bm.faces)
    assert bpy.ops.tss.cancel_bevel() == {"FINISHED"}
    yield
    assert len(bmesh.from_edit_mesh(cube.data).faces) == 6
    event("ESC")
    yield
    assert not active_tool(ctx)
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
