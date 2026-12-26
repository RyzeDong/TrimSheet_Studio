import bpy, os, sys

zip_path = os.environ["TSS_ZIP_PATH"]
if not os.environ.get("BLENDER_USER_CONFIG") or not bpy.app.background or bpy.data.filepath:
    raise RuntimeError("Run in a fresh background process with a dedicated Blender test profile")
ver = bpy.app.version
print(f"Installing {zip_path} in Blender {bpy.app.version_string}...")
if os.environ.get("TSS_RESTART") == "1":
    print("[ZIP RESTART] checking enabled addon from saved preferences")
elif ver >= (4, 2, 0):
    bpy.ops.extensions.package_install_files(
        filepath=zip_path, repo="user_default", enable_on_install=True
    )
else:
    bpy.ops.preferences.addon_install(filepath=zip_path, overwrite=True)
    bpy.ops.preferences.addon_enable(module="trim_sheet_studio")

if os.environ.get("TSS_SAVE_PREFS") == "1":
    assert os.environ.get("BLENDER_USER_CONFIG"), "Use a dedicated test profile"
    bpy.ops.wm.save_userpref()
assert hasattr(bpy.context.scene, "tss_settings"), "tss_settings missing after zip install!"
assert hasattr(bpy.ops.tss, "apply_trim_sync"), "tss.apply_trim_sync missing after zip install!"
assert hasattr(bpy.ops.tss, "generate_blockout"), "tss.generate_blockout missing after zip install!"
assert "TSS_PT_main_3d" in dir(bpy.types), "3D panel missing!"
assert "TSS_PT_layout_uv" in dir(bpy.types), "UV panel missing!"
print(
    f"[ZIP INSTALL PASS] Blender {bpy.app.version_string}: addon + panels + operators loaded from zip cleanly!"
)

from importlib import import_module
from pathlib import Path
import re

package = bpy.types.TSS_PT_main_3d.__module__.split(".ui.")[0]
addon = sys.modules[package]
installed = Path(addon.__file__).resolve()
manifest = installed.parent / "blender_manifest.toml"
manifest_text = manifest.read_text(encoding="utf-8")
expected_version = os.environ.get("TSS_EXPECTED_VERSION")
if not expected_version:
    src_manifest = (Path(__file__).resolve().parents[1] / "trim_sheet_studio" / "blender_manifest.toml").read_text(encoding="utf-8")
    expected_version = re.search(r'^version\s*=\s*"([^"]+)"', src_manifest, re.MULTILINE).group(1)
assert f'version = "{expected_version}"' in manifest_text, (expected_version, installed)
expected_tuple = tuple(int(p) for p in expected_version.split("."))
if hasattr(addon, "bl_info"):
    assert addon.bl_info["version"] == expected_tuple, (addon.bl_info["version"], expected_tuple)
assert not installed.is_relative_to(Path(__file__).resolve().parents[1]), installed
assert hasattr(bpy.ops.tss, "region_rules")
assert hasattr(bpy.ops.tss, "assembly")
api = import_module(package + ".ai_bridge.api")
service = import_module(package + ".core.layout_service")
demo = service.generate_blockout_image(
    {
        "resolution": [256, 256],
        "texel_density_px_per_m": 64,
        "default_padding_px": 0,
        "regions": [{"id": 1, "rect_uv": [0, 0, 1, 0.0375]}],
    }
)["image"]
assert api.set_region_rules(1, {"role": "SKIRT"}, demo.name)["ok"]
mesh = bpy.data.meshes.new("InstallWall")
mesh.from_pydata([(0, 0, 0), (1, 0, 0), (1, 0, 1), (0, 0, 1)], [], [(0, 1, 2, 3)])
obj = bpy.data.objects.new("InstallWall", mesh)
bpy.context.collection.objects.link(obj)
assert api.assign_faces_region(obj.name, [0], 1, image_name=demo.name)["pending"]
assert api.apply_trim_sync(obj.name)["ok"]
assert len(obj.data.polygons) == 2
assert api.check_trim_health(obj.name)["healthy"]
print("[ZIP REAL USE]", bpy.app.version_string, package, addon.__file__)

# The shipped JSON tool descriptors must match api.py bidirectionally.
import inspect
import json

schema = json.loads((installed.parent / "ai_bridge" / "mcp_tools.json").read_text(encoding="utf-8"))
schema_names = {entry["name"] for entry in schema["tools"]}
api_names = {
    name
    for name, fn in inspect.getmembers(api, inspect.isfunction)
    if not name.startswith("_") and fn.__module__ == api.__name__
}
assert schema_names == api_names, (schema_names - api_names, api_names - schema_names)
for entry in schema["tools"]:
    params = set(inspect.signature(getattr(api, entry["name"])).parameters)
    props = set(entry["input_schema"]["properties"])
    assert props == params, (entry["name"], props ^ params)
report = api.set_region_rules(1, {"repeat": "MIRROR"}, demo.name, preview=True)
assert report["ok"] and report["updated"] == [obj.name] and not report["skipped"], report
json.dumps(report)
assert api.get_region_rules(1, demo.name)["rules"]["repeat"] == "REPEAT"
print("[ZIP API] descriptors, preview and JSON verified")
