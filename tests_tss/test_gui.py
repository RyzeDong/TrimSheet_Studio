"""Run with a fresh GUI Blender --factory-startup --enable-event-simulate."""

import bpy
import sys
import traceback
from pathlib import Path
import os

if bpy.app.background or bpy.data.filepath or not os.getenv("TSS_TEST_OUTPUT"):
    raise RuntimeError("Use a dedicated Blender test process")
root = Path(__file__).resolve().parents[1]
out = Path(os.environ["TSS_TEST_OUTPUT"])
sys.path.insert(0, str(root))
import trim_sheet_studio as plugin

plugin.register()
from trim_sheet_studio.core.layout_service import generate_blockout_image
from trim_sheet_studio.viewport.overlay_picker_3d import get_dock_map_rects, DOCK_STATE
from trim_sheet_studio.ai_bridge import api

win = bpy.context.window
area = next(a for a in win.screen.areas if a.type == "VIEW_3D")
ui = next(r for r in area.regions if r.type == "UI")
area.spaces.active.show_region_ui = True
sc = bpy.context.scene
image = generate_blockout_image(
    {
        "resolution": [512, 512],
        "texel_density_px_per_m": 128,
        "regions": [
            {"id": 1, "rect_uv": [0, 0, 1, 0.15], "rules": {"role": "PANEL"}},
            {"id": 2, "rect_uv": [0, 0.15, 1, 1], "rules": {"role": "WALL"}},
        ],
    }
)["image"]
obj = bpy.data.objects.new("GUICheck", bpy.data.meshes.new("GUICheck"))
sc.collection.objects.link(obj)
obj.data.from_pydata(
    [(x, 0, z) for z in (0, 0.6, 3.0) for x in (0, 1)], [], [(0, 1, 3, 2), (2, 3, 5, 4)]
)
assert api.assign_faces_region(obj.name, [0], 1)["ok"]
assert api.assign_faces_region(obj.name, [1], 2)["ok"]
steps = 0
invoked = []


def verify(height, locked):
    result = api.get_region_rules(1)
    assert abs(result["rules"]["height_m"] - height) < 1e-5, result
    assert result["locks"] == (["height_m"] if locked else []), result
    z = [v.co.z for v in bpy.data.objects["GUICheck"].data.vertices]
    assert abs(sorted(z)[2] - (height or 0.60)) < 1e-5, z
    log((result["rules"]["height_m"], result["locks"], sorted(z)[2]))


def screen(name):
    with bpy.context.temp_override(window=win, area=area):
        bpy.ops.screen.screenshot(filepath=str(out / (name + ".png")))


def log(msg):
    with (out / "gui.log").open("a", encoding="utf-8") as f:
        f.write(str(msg) + "\n")


def building_state():
    rows = {}
    for o in bpy.context.scene.objects:
        if o.type != "MESH" or not o.data.attributes.get("tss_sheet_id"):
            continue
        rows[o.name] = (
            tuple(tuple(v.co) for v in o.data.vertices),
            tuple(tuple(loop.uv) for uv in o.data.uv_layers for loop in uv.data),
        )
        assert all(len(p.vertices) == 4 for p in o.data.polygons)
    info = api.get_region_rules(2)
    assert info["ok"], info
    return rows, info


def go():
    global steps, area, ui, win, baseline, modified
    steps += 1
    if steps == 1:
        log((ui.width, ui.height))
        ui.active_panel_category = "Trim 贴图"
        area.tag_redraw()
    elif steps == 2:

        def profile(frame, event, arg):
            if (
                "rule_ops.py" in frame.f_code.co_filename
                and event in ("call", "return")
                and frame.f_code.co_name in ("invoke", "draw")
            ):
                if frame.f_code.co_name == "invoke" and event == "return" and arg == {"RUNNING_MODAL"}:
                    invoked.append(frame.f_locals.get("rid"))
                log((frame.f_code.co_name, event, arg, frame.f_locals.get("part")))

        log(
            [
                (
                    km.name,
                    [
                        (k.idname, k.type, k.value)
                        for k in km.keymap_items
                        if k.idname.startswith("tss.")
                    ],
                )
                for km in bpy.context.window_manager.keyconfigs.user.keymaps
                if km.name == "3D View Generic"
            ]
        )
        sys.setprofile(profile)
        log((ui.active_panel_category, DOCK_STATE["tab_active"], ui.as_pointer()))
        assert hasattr(bpy.types, "TSS_PT_modeling_3d"), "Missing independent Quick Modeling sub-panel"
        assert getattr(bpy.types.TSS_PT_modeling_3d, "bl_label", "") == "快速建模"
        assert getattr(bpy.types.TSS_PT_modeling_3d, "bl_order", 0) > getattr(bpy.types.TSS_PT_main_3d, "bl_order", 0)
        assert "DEFAULT_CLOSED" in getattr(bpy.types.TSS_PT_modeling_3d, "bl_options", set())
        for op_name in ("TSS_OT_strip_turn", "TSS_OT_strip_to_tube", "TSS_OT_trim_solidify", "TSS_OT_trim_bevel"):
            assert hasattr(bpy.types, op_name), f"Missing operator {op_name}"
        screen("panel")
        x, y, X, Y = get_dock_map_rects(ui)["map"]
        mx = int(ui.x + (x + X) / 2)
        my = int(ui.y + y + 0.08 * (Y - y))
        log((mx, my))
        for key, val in [("MOUSEMOVE", "NOTHING"), ("RIGHTMOUSE", "PRESS"), ("RIGHTMOUSE", "RELEASE")]:
            win.event_simulate(type=key, value=val, x=mx, y=my)
    elif steps == 3:
        sys.setprofile(None)
        screen("rules")
        assert invoked == [1], invoked
        for val in ["PRESS", "RELEASE"]:
            win.event_simulate(type="ESC", value=val, x=400, y=400)
    elif steps == 4:
        with bpy.context.temp_override(window=win, area=area, region=ui):
            bpy.ops.ed.undo_push(message="Base")
            r = bpy.ops.tss.region_rules(rid=1, image_name=image.name, role="TILE_U",fixed_height=True, height_m=0.45)
            log((r, api.get_region_rules(1, image.name)))
            assert r == {"FINISHED"}
            verify(0.45, True)
            bpy.ops.ed.undo_push(message="Rules")
    elif steps == 5:
        with bpy.context.temp_override(window=win, area=area, region=ui):
            log(bpy.ops.ed.undo())
    elif steps == 6:
        verify(0.0, False)
        with bpy.context.temp_override(window=win, area=area, region=ui):
            log(bpy.ops.ed.redo())
    elif steps == 7:
        verify(0.45, True)
        # Verify B5 + 0.6.6: left-clicking the docked Trim Map in Edit Mode assigns immediately with material & Undo!
        dock_mesh = bpy.data.meshes.new("DockUndoQuad")
        dock_mesh.from_pydata([(0, 0, 0), (1, 0, 0), (1, 0, 1), (0, 0, 1)], [], [(0, 1, 2, 3)])
        dock_obj = bpy.data.objects.new("DockUndoQuad", dock_mesh)
        bpy.context.scene.collection.objects.link(dock_obj)
        bpy.ops.object.select_all(action="DESELECT")
        dock_obj.select_set(True)
        bpy.context.view_layer.objects.active = dock_obj
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_all(action="SELECT")
        with bpy.context.temp_override(window=win, area=area, region=ui):
            bpy.ops.ed.undo_push(message="Dock click base")
        x, y, X, Y = get_dock_map_rects(ui)["map"]
        mx = int(ui.x + (x + X) / 2)
        my = int(ui.y + y + 0.55 * (Y - y))  # Region #2 (WALL: v in [0.15, 1.0])
        for key, val in [("MOUSEMOVE", "NOTHING"), ("LEFTMOUSE", "PRESS"), ("LEFTMOUSE", "RELEASE")]:
            win.event_simulate(type=key, value=val, x=mx, y=my)
    elif steps == 8:
        import bmesh as _bm

        dock_obj = bpy.data.objects["DockUndoQuad"]
        bm = _bm.from_edit_mesh(dock_obj.data)
        reg_l = bm.faces.layers.int.get("tss_region_id")
        bm.faces.ensure_lookup_table()
        assert reg_l is not None and bm.faces[0][reg_l] == 2, f"Dock click failed to assign #2: {reg_l}"
        assert len(dock_obj.data.materials) == 1, f"Expected immediate material on dock click: {dock_obj.data.materials}"
        with bpy.context.temp_override(window=win, area=area, region=ui):
            assert bpy.ops.ed.undo() == {"FINISHED"}
    elif steps == 9:
        import bmesh as _bm

        dock_obj = bpy.data.objects["DockUndoQuad"]
        bm = _bm.from_edit_mesh(dock_obj.data)
        reg_l = bm.faces.layers.int.get("tss_region_id")
        bm.faces.ensure_lookup_table()
        assert reg_l is None or bm.faces[0][reg_l] == 0, "Dock click Undo failed"
        log("Dock map click undo verified")
        with bpy.context.temp_override(window=win, area=area, region=ui):
            assert bpy.ops.ed.redo() == {"FINISHED"}
    elif steps == 10:
        import bmesh as _bm

        dock_obj = bpy.data.objects["DockUndoQuad"]
        bm = _bm.from_edit_mesh(dock_obj.data)
        reg_l = bm.faces.layers.int.get("tss_region_id")
        bm.faces.ensure_lookup_table()
        assert reg_l is not None and bm.faces[0][reg_l] == 2, "Dock click Redo failed"
        bpy.ops.object.mode_set(mode="OBJECT")
        log("Dock map click redo verified")
        samples_dir = Path(os.environ.get("TSS_SAMPLES_DIR", str(root / "samples")))
        bpy.ops.wm.open_mainfile(filepath=str(samples_dir / "Building_before.blend"), load_ui=False)
    elif steps == 11:
        win = bpy.context.window_manager.windows[0]
        area = next(a for a in win.screen.areas if a.type == "VIEW_3D")
        ui = next(r for r in area.regions if r.type == "UI")
        baseline = building_state()
        with bpy.context.temp_override(window=win, area=area, region=ui):
            bpy.ops.ed.undo_push(message="Building base")
            image_name = bpy.context.scene.tss_settings.active_image.name
            r = bpy.ops.tss.region_rules(rid=2, image_name=image_name, role="TILE_U",fixed_height=True, height_m=0.45)
            assert r == {"FINISHED"}, r
            modified = building_state()
            assert modified[1]["locks"] == ["height_m"], modified[1]
            changed = sum(modified[0][k] != v for k, v in baseline[0].items())
            assert changed >= 20, changed
            log(("Building modified", changed, len(baseline[0])))
            bpy.ops.ed.undo_push(message="Building rule")
    elif steps == 12:
        with bpy.context.temp_override(window=win, area=area, region=ui):
            assert bpy.ops.ed.undo() == {"FINISHED"}
    elif steps == 13:
        assert building_state() == baseline, "Building undo differs"
        log("Building undo verified")
        with bpy.context.temp_override(window=win, area=area, region=ui):
            assert bpy.ops.ed.redo() == {"FINISHED"}
    else:
        assert building_state() == modified, "Building redo differs"
        log("Building redo verified")
        plugin.unregister()
        log("END")
        bpy.ops.wm.quit_blender()
        return None
    return 0.9


def run():
    try:
        return go()
    except Exception:
        sys.setprofile(None)
        log(traceback.format_exc())
        os._exit(1)


bpy.app.timers.register(run, first_interval=1.4, persistent=True)
