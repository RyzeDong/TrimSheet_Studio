"""Run in a clean Blender --background, or with --enable-event-simulate and TSS_TEST_OUTPUT."""
import json
import math
import os
from pathlib import Path
import sys
import traceback

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import trim_sheet_studio as plugin
from trim_sheet_studio.core import layout_service, processing
from trim_sheet_studio.schema import marks
from trim_sheet_studio.viewport import processing_overlay
from trim_sheet_studio.operators import processing_ops

ctx = bpy.context


def setup(name):
    image = bpy.data.images.new(name, width=1024, height=512)
    image.use_fake_user = True
    layout = layout_service.save_layout(dict(
        resolution=[1024, 512], texel_density_px_per_m=1000., default_padding_px=0,
        regions=[dict(id=1, rect_uv=[0, 0, .75, 1]), dict(id=2, rect_uv=[.75, .25, 1, .75])]),
        image=image)
    ctx.scene.tss_settings.active_image = image
    ctx.scene.tss_settings.active_region_id = 1
    commit("ENABLE")
    return image, layout


def edit(action, key="", *, index=-1, cancelled=False):
    result = bpy.ops.tss.processing_draft(action=action, key=key, index=index)
    assert result == ({"CANCELLED"} if cancelled else {"FINISHED"}), (result, action)
    return ctx.window_manager.tss_processing


def commit(action, key="", *, cancelled=False):
    result = bpy.ops.tss.processing_commit("EXEC_DEFAULT", True, action=action, key=key)
    assert result == ({"CANCELLED"} if cancelled else {"FINISHED"}), (result, action)


def run_background():
    plugin.register()
    image, layout = setup("Processing")
    for shape in marks.SHAPES:
        original = image[processing.KEY]
        draft = edit("ADD")
        draft.shape = shape
        processing_overlay.drag(layout, draft, "new", (.25, .4), (.375, .6))
        controls = processing_overlay.controls(layout, draft)
        if shape in ("CIRCLE", "ARC"):
            assert math.isclose(draft.radius_mm, math.hypot(128, 102.4), abs_tol=.001)
            processing_overlay.drag(layout, draft, "radius", (.25, .4), (.375, .4))
            assert abs(draft.radius_mm - 128) < .001
            if shape == "ARC":
                draft.start_deg, draft.sweep_deg = 350, 20
        elif shape in ("RECT", "ROUND_RECT"):
            assert abs(draft.width_mm - 128) < .001 and abs(draft.height_mm - 102.4) < .001
        else:
            assert "start" in controls and "end" in controls
        assert image[processing.KEY] == original
        draft.t0, draft.t1 = .125, .875
        commit("APPLY")
        mark, = processing.identify(image)["paths"]
        assert mark["shape"] == shape and mark["origin"] == "MANUAL"
        assert mark["t0"] == .125 and mark["t1"] == .875
        key = mark["id"]
        edit("EDIT", key).dust = "ONLY"
        commit("APPLY")
        assert processing.identify(image)["paths"][0]["dust"] == "ONLY"
        commit("LOCK", key)
        edit("EDIT", key, cancelled=True)
        commit("UNLOCK", key)
        commit("DELETE", key)
    draft = edit("ADD")
    draft.anchor, draft.side = "SHARED", "RIGHT"
    edit("PAIR", layout["regions"][1]["uuid"])
    assert (draft.t0, draft.t1) == (.25, .75)
    processing_overlay.drag(layout, draft, "new", (.75, .625), (.75, .375))
    commit("APPLY")
    shared, = processing.identify(image)["paths"]
    assert shared["shape"] == "V_LINE" and (shared["t0"], shared["t1"]) == (.375, .625)
    key = shared["id"]
    commit("LOCK", key)
    layout["regions"].pop()
    layout_service.save_layout(layout, image=image)
    assert processing.identify(image)["conflicts"][0]["mark"]["locked"]
    commit("UNLOCK", key)
    draft = edit("EDIT", key)
    draft.anchor = "BORDER"
    commit("APPLY")
    assert processing.identify(image)["paths"][0]["anchor"] == "BORDER"
    draft = edit("EDIT", key)
    other, _ = setup("Other")
    original = other[processing.KEY]
    commit("APPLY", cancelled=True)
    assert other[processing.KEY] == original
    ctx.scene.tss_settings.active_image = image
    original = image[processing.KEY]
    edit("CANCEL")
    assert image[processing.KEY] == original
    copy = image.copy()
    copy[processing.BINDING] = "old"
    ctx.scene.tss_settings.active_image = copy
    commit("RENEW")
    assert processing.BINDING not in copy and copy[processing.KEY] != original and image[processing.KEY] == original
    ctx.scene.tss_settings.active_image = image
    bpy.ops.object.mode_set(mode="EDIT")
    edit("EDIT", key).gap_mm = 8
    commit("APPLY")
    changed = image[processing.KEY]
    assert changed != original
    edit("UNDO")
    assert image[processing.KEY] == original
    edit("REDO")
    assert image[processing.KEY] == changed
    ctx.scene.tss_settings.active_image = copy
    edit("UNDO", cancelled=True)
    ctx.scene.tss_settings.active_image = image
    state = processing.identify(image)
    processing.patch(image, layout, state["edit_revision"], [dict(op="lock", id=key)], manual=True)
    edit("UNDO", cancelled=True)
    bpy.ops.object.mode_set(mode="OBJECT")
    edit("ADD")
    processing_ops.reset()
    assert not ctx.window_manager.tss_processing.operation
    assert not ctx.window_manager.tss_processing.undo_before
    plugin.unregister()
    assert not hasattr(bpy.types.WindowManager, "tss_processing")
    plugin.register()
    plugin.unregister()
    print("PROCESSING_UI_OK", len(marks.SHAPES))


def run_gui():
    if bpy.data.filepath or not os.getenv("TSS_TEST_OUTPUT"):
        raise RuntimeError("Use a dedicated Blender test process")
    out = Path(os.environ["TSS_TEST_OUTPUT"])
    out.mkdir(exist_ok=True, parents=True)
    ctx.preferences.view.show_splash = False
    # Put the normally collapsed processing panel first for the screenshot.
    processing_ops.TSS_PT_processing_uv.bl_options = set()
    processing_ops.TSS_PT_processing_uv.bl_order = -1
    plugin.register()
    win = ctx.window
    area = next(a for a in win.screen.areas if a.type == "VIEW_3D")
    area.type = "IMAGE_EDITOR"
    area.spaces.active.show_region_ui = True
    sidebar = next(r for r in area.regions if r.type == "UI")
    region = next(r for r in area.regions if r.type == "WINDOW")

    def event(key, value, uv):
        x, y = region.view2d.view_to_region(*uv, clip=False)
        win.event_simulate(type=key, value=value, x=region.x+x, y=region.y+y)

    def gesture(start, end, fresh, abort=False):
        assert bpy.ops.tss.processing_drag("INVOKE_DEFAULT", fresh=fresh) == {"RUNNING_MODAL"}
        event("MOUSEMOVE", "NOTHING", start)
        event("LEFTMOUSE", "PRESS", start)
        yield
        event("MOUSEMOVE", "NOTHING", end)
        yield
        if abort:
            event("ESC", "PRESS", end)
            event("ESC", "RELEASE", end)
        event("LEFTMOUSE", "RELEASE", end)
        yield
        assert processing_ops._DRAG is None

    def scenario():
        image, layout = setup("Processing")
        if os.getenv("TSS_PROCESS_EDIT_TEST"):
            bpy.ops.object.mode_set(mode="EDIT")
            area.ui_type = "UV"
        area.spaces.active.image = image
        yield
        sidebar.active_panel_category = "Trim 贴图"
        area.tag_redraw()
        bpy.ops.image.view_all(fit_view=True)
        bpy.ops.ed.undo_push(message="Processing base")
        yield
        before = image[processing.KEY]
        draft = edit("ADD")
        draft.shape = "LINE"
        yield from gesture((.15, .25), (.45, .65), True)
        assert abs(draft.end[0] - .6) < .01, tuple(draft.end)
        old_endpoint = tuple(draft.end)
        yield from gesture((.45, .65), (.52, .4), False, abort=True)
        assert tuple(draft.end) == old_endpoint
        yield from gesture((.45, .65), (.5, .72), False)
        assert abs(draft.end[0] - 2/3) < .01 and image[processing.KEY] == before
        draft.gap_mm = 6.5
        draft.dust = "ADD"
        yield
        bpy.ops.screen.screenshot(filepath=str(out / "preview.png"))
        commit("APPLY")
        yield
        after = image[processing.KEY]
        assert json.loads(after)["paths"][0]["gap_mm"] == 6.5
        (out / "before.json").write_text(before, encoding="utf8")
        (out / "after.json").write_text(after, encoding="utf8")
        bpy.ops.screen.screenshot(filepath=str(out / "applied.png"))
        mesh_edit = bool(os.getenv("TSS_PROCESS_EDIT_TEST"))
        if mesh_edit:
            assert ctx.mode == "EDIT_MESH"
            edit("UNDO")
        else:
            bpy.ops.ed.undo()
        yield
        assert bpy.data.images["Processing"][processing.KEY] == before
        if mesh_edit:
            edit("REDO")
        else:
            bpy.ops.ed.redo()
        yield
        assert bpy.data.images["Processing"][processing.KEY] == after
        plugin.unregister()
        (out / "result.log").write_text("PROCESSING_GUI_OK", encoding="utf8")
        bpy.ops.wm.quit_blender()

    steps = scenario()

    def run():
        try:
            with ctx.temp_override(window=win, area=area, region=region):
                next(steps)
            return .35
        except StopIteration:
            return None
        except Exception:
            (out / "result.log").write_text(traceback.format_exc(), encoding="utf8")
            os._exit(1)

    bpy.app.timers.register(run, first_interval=1.5)


if __name__ == "__main__":
    if bpy.app.background:
        run_background()
    else:
        run_gui()
