# -*- coding: utf-8 -*-
"""Build clean installable Blender addon zip for Trim Sheet Studio."""

import ast
import os
import re
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
PKG_DIR = os.path.join(ROOT, "trim_sheet_studio")
DIST_DIR = os.path.join(ROOT, "dist")
os.makedirs(DIST_DIR, exist_ok=True)

with open(os.path.join(PKG_DIR, "blender_manifest.toml"), encoding="utf-8") as f:
    version = re.search(r'^version\s*=\s*"([^"]+)"', f.read(), re.MULTILINE).group(1)
with open(os.path.join(PKG_DIR, "__init__.py"), encoding="utf-8") as f:
    module = ast.parse(f.read())
info = next(
    ast.literal_eval(n.value)
    for n in module.body
    if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", None) == "bl_info"
)
if version != ".".join(map(str, info["version"])):
    raise ValueError("源码与清单版本不一致")
log_dir = os.path.join(ROOT, "开发日志")
if [s for s in os.listdir(log_dir) if s.lower().endswith(".md")] != ["更新日志.md"]:
    raise ValueError("开发日志目录只应保留更新日志.md")
with open(os.path.join(log_dir, "更新日志.md"), encoding="utf-8") as log:
    if not re.search(r"^## [0-9.]+ → " + re.escape(version) + r"$", log.read(), re.MULTILINE):
        raise ValueError(f"请在统一更新日志中记录 {version}")
ZIP_PATH = os.path.join(DIST_DIR, f"trim_sheet_studio-{version}.zip")
# Keep all older release archives. Replace this version only after a complete build.
with zipfile.ZipFile(ZIP_PATH + ".tmp", "w", zipfile.ZIP_DEFLATED) as zf:
    for dirpath, dirnames, filenames in os.walk(PKG_DIR):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for fname in filenames:
            if fname.endswith((".pyc", ".pyo")):
                continue
            full_path = os.path.join(dirpath, fname)
            rel_path = os.path.relpath(full_path, ROOT)
            zf.write(full_path, rel_path)

os.replace(ZIP_PATH + ".tmp", ZIP_PATH)
print(f"Built {ZIP_PATH} ({os.path.getsize(ZIP_PATH) / 1024:.1f} KB)")
