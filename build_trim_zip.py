# -*- coding: utf-8 -*-
"""Build clean, deterministic installable Blender addon zip for Trim Sheet Studio."""

import argparse
import ast
import hashlib
import os
import re
import zipfile

try:
    import tomllib
except ImportError:  # Python < 3.11 fallback
    tomllib = None

ROOT = os.path.dirname(os.path.abspath(__file__))
PKG_DIR = os.path.join(ROOT, "trim_sheet_studio")
DIST_DIR = os.path.join(ROOT, "dist")
_FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)
_EXCLUDED_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
_EXCLUDED_FILES = {".DS_Store", "Thumbs.db", "Desktop.ini"}
_EXCLUDED_SUFFIXES = (".pyc", ".pyo", ".swp", ".swo", "~", ".tmp")


def _read_manifest_version(pkg_dir):
    manifest_path = os.path.join(pkg_dir, "blender_manifest.toml")
    with open(manifest_path, "rb") as f:
        raw = f.read()
    if tomllib is not None:
        data = tomllib.loads(raw.decode("utf-8"))
        version = data.get("version")
        if not version:
            raise ValueError("blender_manifest.toml 缺少 version 字段")
        return str(version)
    match = re.search(r'^version\s*=\s*"([^"]+)"', raw.decode("utf-8"), re.MULTILINE)
    if not match:
        raise ValueError("blender_manifest.toml 缺少 version 字段")
    return match.group(1)


def _read_init_version(pkg_dir):
    init_path = os.path.join(pkg_dir, "__init__.py")
    with open(init_path, encoding="utf-8") as f:
        module = ast.parse(f.read(), filename=init_path)
    info = next(
        (
            ast.literal_eval(n.value)
            for n in module.body
            if isinstance(n, ast.Assign)
            and any(getattr(t, "id", None) == "bl_info" for t in n.targets)
        ),
        None,
    )
    if not isinstance(info, dict) or "version" not in info:
        raise ValueError("__init__.py 缺少有效的 bl_info['version']")
    return ".".join(map(str, info["version"]))


def _verify_changelog(root_dir, version):
    agents_path = os.path.join(root_dir, "AGENTS.md")
    if not os.path.isfile(agents_path):
        raise ValueError("仓库根目录缺少常青交接文档 AGENTS.md")
    log_dir = os.path.join(root_dir, "开发日志")
    md_files = sorted(
        s for s in os.listdir(log_dir) if s.lower().endswith(".md") and os.path.isfile(os.path.join(log_dir, s))
    )
    if md_files != ["更新日志.md"]:
        raise ValueError("开发日志根目录只应保留更新日志.md，版本详单请放入 开发日志/archive/")
    index_path = os.path.join(log_dir, "更新日志.md")
    with open(index_path, encoding="utf-8") as index_f:
        index_text = index_f.read()
    archive_rel = f"archive/{version}.md"
    if archive_rel not in index_text:
        raise ValueError(f"请在 开发日志/更新日志.md 索引表中登记 {archive_rel}")
    archive_path = os.path.join(log_dir, "archive", f"{version}.md")
    if not os.path.isfile(archive_path):
        raise ValueError(f"缺少版本详单文件：开发日志/{archive_rel}")
    with open(archive_path, encoding="utf-8") as log:
        if not re.search(r"^## [0-9.]+ → " + re.escape(version) + r"$", log.read(), re.MULTILINE):
            raise ValueError(f"请在 开发日志/{archive_rel} 中使用二级标题 '## <起始版本> → {version}'")


def _should_skip_file(fname):
    return fname in _EXCLUDED_FILES or fname.endswith(_EXCLUDED_SUFFIXES)


def build_zip(skip_changelog_check=False):
    os.makedirs(DIST_DIR, exist_ok=True)
    version = _read_manifest_version(PKG_DIR)
    if version != _read_init_version(PKG_DIR):
        raise ValueError("源码与清单版本不一致")
    if not skip_changelog_check:
        _verify_changelog(ROOT, version)

    zip_path = os.path.join(DIST_DIR, f"trim_sheet_studio-{version}.zip")
    tmp_path = zip_path + ".tmp"
    # Keep all older release archives. Replace this version only after a complete build.
    try:
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for dirpath, dirnames, filenames in os.walk(PKG_DIR):
                dirnames[:] = sorted(d for d in dirnames if d not in _EXCLUDED_DIRS)
                for fname in sorted(filenames):
                    if _should_skip_file(fname):
                        continue
                    full_path = os.path.join(dirpath, fname)
                    rel_path = os.path.relpath(full_path, ROOT).replace(os.sep, "/")
                    zinfo = zipfile.ZipInfo(rel_path, date_time=_FIXED_ZIP_TIME)
                    zinfo.compress_type = zipfile.ZIP_DEFLATED
                    zinfo.create_system = 3  # Fixed platform for reproducible Unix permissions.
                    zinfo.external_attr = 0o644 << 16
                    with open(full_path, "rb") as src:
                        data = src.read()
                    if fname.endswith((".py", ".toml", ".json", ".md")):
                        # Git for Windows may check out a mixture of LF and CRLF.
                        data = data.replace(b"\r\n", b"\n")
                    zf.writestr(zinfo, data)
        os.replace(tmp_path, zip_path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise

    sha256 = hashlib.sha256()
    with open(zip_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            sha256.update(chunk)
    digest = sha256.hexdigest().upper()
    print(f"Built {zip_path} ({os.path.getsize(zip_path) / 1024:.1f} KB) SHA-256: {digest}")
    return zip_path, digest


def main(argv=None):
    parser = argparse.ArgumentParser(description="Build deterministic Trim Sheet Studio zip package.")
    parser.add_argument(
        "--skip-changelog-check",
        action="store_true",
        help="Skip changelog presence check (useful for CI snapshot builds).",
    )
    args = parser.parse_args(argv)
    build_zip(skip_changelog_check=args.skip_changelog_check)


if __name__ == "__main__":
    main()
