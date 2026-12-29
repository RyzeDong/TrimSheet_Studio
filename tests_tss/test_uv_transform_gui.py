"""Run real UV transforms on a Quick Turn frame in a disposable Blender process."""
import os
from pathlib import Path
import sys
import traceback

import bpy

if bpy.app.background or bpy.data.filepath or not os.getenv("TSS_TEST_OUTPUT"):
    raise RuntimeError("Use a dedicated Blender test process")

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_v075_continuity import ContinuousMapping, batch_cache, turns

out = Path(os.environ["TSS_TEST_OUTPUT"])
ctx = bpy.context
ctx.preferences.view.show_splash = False
win = ctx.window
area = next(a for a in win.screen.areas if a.type == "VIEW_3D")


def key(name):
    for value in ("PRESS", "RELEASE"):
        win.event_simulate(type=name, value=value, x=500, y=450)


def scenario():
    key("ESC")
    yield .4
    turns.plugin.register()
    case = ContinuousMapping()
    case.fixture = turns.QuickTurn()
    image = bpy.data.images.new("ManualUV", width=2048, height=2048)
    layout = turns.get_preset_layout("ULTIMATE_TRIM", image_name=image.name)
    turns.layout_service.save_layout(layout, image=image)
    case.fixture.image = image
    case.props = ctx.scene.tss_settings
    case.props.active_image = image
    case.props.active_region_id = 4
    bpy.ops.object.select_all(action="DESELECT")
    case.frame()
    case.props.auto_resize_continuous = True
    case.sync()
    case.props.show_density_checker = True
    area.type = "IMAGE_EDITOR"
    area.ui_type = "UV"
    area.spaces.active.image = image
    yield .6
    bpy.ops.uv.select_all(action="SELECT")
    bpy.ops.image.view_all(fit_view=True)
    win.event_simulate(type="MOUSEMOVE", value="NOTHING", x=500, y=450)
    yield .4
    for transform in ("G", "S", "R"):
        before = turns.snapshot()
        key(transform)
        yield .3
        win.event_simulate(type="MOUSEMOVE", value="NOTHING", x=580, y=520)
        yield .3
        if hasattr(win, "modal_operators"):
            assert batch_cache._editing_uv_transform(ctx), transform
            assert batch_cache.get_draw_cache()["dirty"], transform
        key("RET" if transform == "G" else "ESC")
        yield .6
        assert not batch_cache.get_draw_cache()["dirty"], transform
        assert (before != turns.snapshot()) == (transform == "G"), transform
    turns.plugin.unregister()
    (out / "gui.log").write_text("UV translate, scale, rotate completed\nEND\n", encoding="utf8")
    bpy.ops.wm.quit_blender()


steps = scenario()


def run():
    try:
        region = next(r for r in area.regions if r.type == "WINDOW")
        with ctx.temp_override(window=win, area=area, region=region):
            return next(steps)
    except StopIteration:
        return None
    except Exception:
        traceback.print_exc()
        sys.stderr.flush()
        os._exit(1)


bpy.app.timers.register(run, first_interval=1.2)
