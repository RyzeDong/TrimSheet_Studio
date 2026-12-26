"""Private GUI session for the previous template's four panels."""

import os
from pathlib import Path
import sys
import traceback
import bpy
from mathutils import Quaternion, Vector

if bpy.app.background or bpy.data.filepath or not os.environ.get("TSS_TEST_OUTPUT"):
    raise RuntimeError("Launch with the dedicated test runner")
out = Path(os.environ["TSS_TEST_OUTPUT"])
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import trim_sheet_studio as plugin

plugin.register()
from trim_sheet_studio.ai_bridge import api
from trim_sheet_studio.core.layout_service import generate_blockout_image
from trim_sheet_studio.schema.presets import get_preset_layout
from trim_sheet_studio.viewport.overlay_picker_3d import get_dock_map_rects
from trim_sheet_studio.viewport.batch_cache import get_cached_health_report, mark_dirty

sc = bpy.context.scene
win = bpy.context.window
area = next(a for a in win.screen.areas if a.type == "VIEW_3D")
ui = next(r for r in area.regions if r.type == "UI")
space = area.spaces.active
space.show_region_ui = True
space.shading.color_type = "TEXTURE"
space.shading.light = "FLAT"
space.shading.show_object_outline = False
space.overlay.show_overlays = False
space.region_3d.view_rotation = Quaternion((1, 0, 0, 0))
space.region_3d.view_perspective = "ORTHO"
space.region_3d.view_distance = 8.9
space.region_3d.view_location = Vector((1.35, 0, 0))
for o in sc.objects:
    o.hide_set(True)
layout = get_preset_layout("ULTIMATE_TRIM")
layout["regions"][8].update(name="局部砖块 (1.0m)", tile_mode="TILE_UV")
image = generate_blockout_image(layout)["image"]
objects = []
assert sc.tss_settings.auto_resize_single is False and sc.tss_settings.auto_resize_continuous is False
for i, rid in enumerate((7, 8, 9, 10)):
    mesh = bpy.data.meshes.new("Panel")
    mesh.from_pydata([(-1, -1, 0), (1, -1, 0), (1, 1, 0), (-1, 1, 0)], [], [(0, 1, 2, 3)])
    obj = bpy.data.objects.new(f"Panel {rid:02d}", mesh)
    sc.collection.objects.link(obj)
    obj.location.x = (i - 1.5) * 2.13
    bpy.context.view_layer.update()
    assert api.assign_faces_region(obj.name, [0], rid, image_name=image.name)["ok"]
    assert api.apply_trim_sync(obj.name)["ok"]
    if rid != 9:
        assert abs(mesh.polygons[0].area - 4.0) < 1e-5, mesh.polygons[0].area
    objects.append(obj)
assert [len(o.data.polygons) for o in objects] == [1, 1, 4, 1]
bpy.context.view_layer.objects.active = objects[1]
objects[1].select_set(True)
sc.tss_settings.active_region_id = 8
sc.tss_settings.show_id_overlay = False
mark_dirty(immediate=True)
hits = []
step = 0


def capture(stem):
    with bpy.context.temp_override(window=win, area=area):
        bpy.ops.screen.screenshot(filepath=str(out / (stem + ".png")))


def log(msg):
    with (out / "gui.log").open("a", encoding="utf-8") as f:
        f.write(str(msg) + "\n")


def profile(frame, event, arg):
    if (
        frame.f_code.co_name == "invoke"
        and "rule_ops.py" in frame.f_code.co_filename
        and event == "return"
        and arg == {"RUNNING_MODAL"}
    ):
        op = frame.f_locals["self"]
        hits.append((op.rid, op.role))


def simulate(key, state, x=350, y=350):
    win.event_simulate(type=key, value=state, x=x, y=y)


def run():
    global step
    step += 1
    try:
        if step == 1:
            ui.active_panel_category = "Trim 贴图"
            area.tag_redraw()
        elif step == 2:
            h = get_cached_health_report()
            assert h and not h["healthy"] and h["density_errors"] == [0], h
            capture("Fit_before")
            x, y, X, Y = get_dock_map_rects(ui)["map"]
            mx, my = int(ui.x + x + 0.625 * (X - x)), int(ui.y + y + 0.875 * (Y - y))
            sys.setprofile(profile)
            for key, state in (
                ("MOUSEMOVE", "NOTHING"),
                ("RIGHTMOUSE", "PRESS"),
                ("RIGHTMOUSE", "RELEASE"),
            ):
                simulate(key, state, mx, my)
        elif step == 3:
            sys.setprofile(None)
            log(hits)
            assert hits == [(9, "TILE_UV")], hits
            capture("Mapping")
            simulate("ESC", "PRESS")
            simulate("ESC", "RELEASE")
        elif step == 4:
            assert sc.tss_settings.auto_resize_single is False and sc.tss_settings.auto_resize_continuous is False
            sc.tss_settings.auto_resize_single = True
            with bpy.context.temp_override(window=win, area=area, region=ui):
                for rid in (7, 8, 10):
                    r = bpy.ops.tss.region_rules(rid=rid, image_name=image.name, role="FIT_LOCKED")
                    assert r == {"FINISHED"}, r
            mark_dirty(immediate=True)
        else:
            assert [len(o.data.polygons) for o in objects] == [1, 1, 4, 1]
            for obj in objects:
                assert all(abs(p.area - 1) < 1e-5 for p in obj.data.polygons)
                h = api.check_trim_health(obj.name)
                assert h["healthy"] and set(h["density_px_per_m"].values()) == {(508.0, 508.0)}, h
            assert get_cached_health_report()["healthy"]
            capture("Fit_after")
            plugin.unregister()
            log("END")
            bpy.ops.wm.quit_blender()
            return None
        return 0.85
    except Exception:
        sys.setprofile(None)
        log(traceback.format_exc())
        os._exit(1)


bpy.app.timers.register(run, first_interval=1.3)
