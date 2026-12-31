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
    # Undo back to pre-close tip and overshoot well past the start strip (delta >> width): must clamp & weld
    assert bpy.ops.ed.undo() == {"FINISHED"}
    assert bpy.ops.ed.undo() == {"FINISHED"}
    yield
    for key in ("G", "Y", "THREE", "RET"):
        event(key)
    yield
    status()
    bm = bmesh.from_edit_mesh(mesh)
    assert len(bm.faces) == 8 and bm.select_history.active.is_contiguous, "Overshoot drag must auto-weld"
    assert abs(ctx.window_manager.tss_end_length - 3.0) < 1e-4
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

    # 0.7.11 Bevel mode: clickable blue corner guide (Plan B) + E-key pass-through + Ctrl+B blue wireframe preview
    # + fixed parameter update + ESC exits preview cleanly + confirm commits UV-straightened bevel + cancel_bevel restores
    from trim_sheet_studio.operators.quick_edit import bevel_preview_active
    from trim_sheet_studio.viewport import bevel_overlay

    bpy.ops.object.mode_set(mode="OBJECT")
    bpy.ops.object.select_all(action="SELECT")
    bpy.ops.object.delete()
    l_mesh = bpy.data.meshes.new("SolidL")
    l_mesh.from_pydata([(0, 0, 0), (2.0, 0, 0), (2.0, .25, 0), (0, .25, 0)], [], [(0, 1, 2, 3)])
    l_obj = bpy.data.objects.new("SolidL", l_mesh)
    ctx.collection.objects.link(l_obj)
    ctx.view_layer.objects.active = l_obj
    l_obj.select_set(True)
    ctx.view_layer.update()
    assert api.assign_faces_region(l_obj.name, [0], 4, image_name=img.name)["ok"]
    bpy.ops.object.mode_set(mode="EDIT")
    bpy.ops.mesh.select_mode(type="EDGE")
    bpy.ops.mesh.select_all(action="DESELECT")
    bm = bmesh.from_edit_mesh(l_obj.data)
    tip_e = next(e for e in bm.edges if all(abs(v.co.x - 2.0) < 1e-5 for v in e.verts))
    tip_e.select_set(True)
    bm.select_history.add(tip_e)
    bmesh.update_edit_mesh(l_obj.data)
    assert bpy.ops.tss.strip_turn(turn_style="SQUARE_CORNER", corner_placement="INSET", length_m=1.5) == {"FINISHED"}
    bpy.ops.mesh.select_mode(type="FACE")
    bpy.ops.mesh.select_all(action="SELECT")
    assert bpy.ops.tss.trim_solidify(thickness_m=0.2, fill_back=True) == {"FINISHED"}
    bpy.ops.mesh.select_all(action="DESELECT")
    orig_l_faces = len(bmesh.from_edit_mesh(l_obj.data).faces)

    # Frame the L-corner clearly in top view and enter Bevel mode
    view = area.spaces.active.region_3d
    view.view_location = (1.875, 0.125, 0.1)
    view.view_distance = 3.5
    bpy.ops.tss.quick_mode(tool="trim_bevel")
    yield
    guides = bevel_overlay.get_cached_guides()
    sq3d = [g for g in guides if g["kind"] == "SQUARE_3D"]
    assert len(sq3d) == 1, guides

    # Press E in trim_bevel -> must PASS_THROUGH (never enter preview or run bevel)
    event("E")
    yield
    assert not bevel_preview_active(ctx), "E key must not trigger bevel"
    event("ESC")
    yield
    # Wait: if E triggered native extrude modal, ESC cancelled it while staying in trim_bevel; re-enter if needed
    if active_tool(ctx) != "trim_bevel":
        bpy.ops.tss.quick_mode(tool="trim_bevel")
        yield
        guides = bevel_overlay.get_cached_guides()
        sq3d = [g for g in guides if g["kind"] == "SQUARE_3D"]
        assert len(sq3d) == 1

    # Click directly on the projected blue dashed guide (top diagonal midpoint)
    p0, p1 = sq3d[0]["segments_world"][0]
    g2d = location_3d_to_region_2d(region, view, 0.5 * (p0 + p1))
    assert g2d is not None
    gx, gy = int(g2d.x + region.x), int(g2d.y + region.y)
    win.event_simulate(type="MOUSEMOVE", value="NOTHING", x=gx, y=gy)
    yield
    win.event_simulate(type="LEFTMOUSE", value="PRESS", x=gx, y=gy)
    win.event_simulate(type="LEFTMOUSE", value="RELEASE", x=gx, y=gy)
    yield
    assert sq3d[0]["id"] in bevel_overlay.get_selected_guide_ids(), "Clicking blue guide must select ring"
    assert len(bmesh.from_edit_mesh(l_obj.data).faces) == orig_l_faces, "Plan B click must not mutate mesh"

    # Ctrl+B enters non-destructive blue wireframe preview without modifying mesh
    win.event_simulate(type="B", value="PRESS", x=gx, y=gy, ctrl=True)
    win.event_simulate(type="B", value="RELEASE", x=gx, y=gy, ctrl=True)
    yield
    assert bevel_preview_active(ctx), "Ctrl+B must enter bevel preview"
    assert len(bmesh.from_edit_mesh(l_obj.data).faces) == orig_l_faces, "Preview must not mutate mesh"

    # Live parameter adjustment updates preview face count without modifying mesh
    ctx.window_manager.tss_bevel_offset = 0.06
    ctx.window_manager.tss_bevel_segments = 4
    yield
    assert bevel_overlay._STATE["preview_face_count"] == 16
    assert len(bmesh.from_edit_mesh(l_obj.data).faces) == orig_l_faces

    # ESC exits preview cleanly while staying in Bevel mode
    event("ESC")
    yield
    assert not bevel_preview_active(ctx)
    assert active_tool(ctx) == "trim_bevel"

    # Re-enter preview and click <执行> (confirm_bevel)
    assert bpy.ops.tss.start_bevel() == {"FINISHED"}
    yield
    assert bevel_preview_active(ctx)
    assert bpy.ops.tss.confirm_bevel() == {"FINISHED"}
    yield
    status()
    assert not bevel_preview_active(ctx)
    bm = bmesh.from_edit_mesh(l_obj.data)
    assert sum(1 for f in bm.faces if f[bm.faces.layers.int["tss_bevel"]] == 1) == 16
    assert bpy.ops.tss.cancel_bevel() == {"FINISHED"}
    yield
    assert len(bmesh.from_edit_mesh(l_obj.data).faces) == orig_l_faces
    event("ESC")
    yield
    assert not active_tool(ctx)
    assert not bevel_overlay.get_cached_guides()

    # 0.8.4 Circle quick mode: enter trim_circle, create ring + disc, match DISC_TO_RING, and exit cleanly
    bpy.ops.object.mode_set(mode="OBJECT")
    bpy.ops.object.select_all(action="SELECT")
    bpy.ops.object.delete()
    settings.active_region_id = 3
    assert bpy.ops.tss.circular_ring(segments=24, override_radius=True, radius_m=0.65, override_width=True, width_m=0.5) == {"FINISHED"}
    ring_gui = ctx.active_object
    ctx.scene.cursor.location = (2.5, 0.0, 0.0)
    settings.active_region_id = 9
    assert bpy.ops.tss.circular_disc(segments=24, override_radius=True, radius_m=0.25) == {"FINISHED"}
    disc_gui = ctx.active_object
    ring_gui.select_set(True)
    disc_gui.select_set(True)
    ctx.view_layer.objects.active = disc_gui
    assert bpy.ops.tss.quick_mode(tool="trim_circle") == {"FINISHED"}
    yield
    assert active_tool(ctx) == "trim_circle"
    assert bpy.ops.tss.match_ring_disc(direction="DISC_TO_RING") == {"FINISHED"}
    yield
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
