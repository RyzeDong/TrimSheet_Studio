"""Run pure-Python and Blender regression tests in isolated processes."""

import argparse
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import re

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests_tss"
parser = argparse.ArgumentParser()
parser.add_argument("blender", type=Path)
parser.add_argument(
    "--gui", action="store_true", help="Also simulate events in a temporary Blender window"
)
parser.add_argument("--install-only", action="store_true")
parser.add_argument("--views", action="store_true", help="Regenerate the seam renders")
parser.add_argument("--report", type=Path)
parser.add_argument(
    "--gpu-backend",
    choices=("opengl", "vulkan"),
    help="Optional Blender --gpu-backend override for GUI runs (e.g. opengl under Xvfb)",
)
parser.add_argument(
    "--strict-screenshots",
    action="store_true",
    help="Fail when saved GUI PNG screenshots in --report are blank/single-color or byte-identical duplicates",
)
args = parser.parse_args()
exe = args.blender.resolve(strict=True)
manifest = (ROOT / "trim_sheet_studio" / "blender_manifest.toml").read_text(encoding="utf-8")
version = re.search(r'^version\s*=\s*"([^"]+)"', manifest, re.MULTILINE).group(1)
package = (ROOT / "dist" / f"trim_sheet_studio-{version}.zip").resolve(strict=True)
if args.report:
    args.report.mkdir(parents=True, exist_ok=True)


def _check_saved_screenshots(report_dir, strict=False):
    """Detect tiny/blank single-color PNGs or identical duplicate screenshots in --report."""
    import hashlib
    import struct
    import zlib

    pngs = sorted(report_dir.glob("*.png"))
    if not pngs:
        return
    issues = []
    seen_hashes = {}
    for p in pngs:
        raw = p.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if digest in seen_hashes:
            issues.append(f"duplicate PNG {p.name} == {seen_hashes[digest]}")
        else:
            seen_hashes[digest] = p.name
        # Decode PNG IDAT scanlines cleanly with pure stdlib to detect 1-color blank frames
        if len(raw) < 24 or raw[:8] != b"\x89PNG\r\n\x1a\n":
            issues.append(f"invalid PNG header: {p.name}")
            continue
        pos = 8
        width = height = 0
        idat = bytearray()
        while pos + 8 <= len(raw):
            clen = struct.unpack(">I", raw[pos : pos + 4])[0]
            ctype = raw[pos + 4 : pos + 8]
            cdata = raw[pos + 8 : pos + 8 + clen]
            if ctype == b"IHDR" and len(cdata) >= 8:
                width, height = struct.unpack(">II", cdata[:8])
            elif ctype == b"IDAT":
                idat.extend(cdata)
            pos += 12 + clen
        if width < 64 or height < 64:
            issues.append(f"tiny screenshot {p.name} ({width}x{height})")
            continue
        try:
            decomp = zlib.decompress(bytes(idat))
            # Check raw decompressed byte entropy (single-color PNG has tiny unique byte count per row)
            stride = len(decomp) // max(1, height)
            sample = set(decomp[1 : min(len(decomp), stride * 64) : max(1, stride // 32)])
            if len(sample) <= 2 and len(raw) < 16384:
                issues.append(f"blank/single-color screenshot {p.name} ({width}x{height}, {len(raw)}B)")
        except zlib.error:
            issues.append(f"corrupt PNG stream: {p.name}")
    if issues:
        msg = "Screenshot check: " + "; ".join(issues)
        print("[WARN]", msg, flush=True)
        if strict:
            raise RuntimeError(msg)


def run_pure_unit_tests():
    cmd = [sys.executable, "-m", "unittest", "tests_tss/test_unit_pure.py", "-v"]
    result = subprocess.run(
        cmd,
        cwd=ROOT,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1"},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=60,
    )
    output = result.stdout.decode("utf-8", errors="replace").replace("\r\n", "\n")
    if args.report:
        (args.report / "test_unit_pure.txt").write_text(output, encoding="utf-8")
    passed = result.returncode == 0
    print("[OK]" if passed else "[FAIL]", "test_unit_pure", flush=True)
    if not passed:
        raise RuntimeError(output[-6000:])


def run(folder, name, gui=False, restart=False, extra_args=(), **config):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "TEMP": str(folder),
        "TMP": str(folder),
        "BLENDER_USER_RESOURCES": str(folder),
        "BLENDER_USER_CONFIG": str(folder / "config"),
        "BLENDER_USER_SCRIPTS": str(folder / "scripts"),
        "BLENDER_USER_EXTENSIONS": str(folder / "extensions"),
        "TSS_TEST_OUTPUT": str(folder),
        "TSS_ZIP_PATH": str(package),
        "TSS_EXPECTED_VERSION": version,
        "TSS_RESTART": str(int(restart)),
        "TSS_SAVE_PREFS": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
        **config,
    }
    flags = [] if restart else ["--factory-startup"]
    if gui:
        if args.gpu_backend:
            flags += ["--gpu-backend", args.gpu_backend]
        flags += ["--enable-event-simulate", "-p", "100", "100", "1360", "920"]
    else:
        flags += ["--background"]
    cmd = [
        exe,
        *flags,
        "--disable-autoexec",
        "--python-exit-code",
        "1",
        "--python",
        TESTS / (name + ".py"),
    ]
    if extra_args:
        cmd += ["--", *extra_args]
    options = {}
    if os.name == "nt":
        info = subprocess.STARTUPINFO()
        info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        info.wShowWindow = subprocess.SW_HIDE
        options["startupinfo"] = info
    label = name + ("_restart" if restart else "")
    if gui:
        (folder / "gui.log").write_text("", encoding="utf-8")
    result = subprocess.run(
        cmd, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=180, **options
    )
    output = result.stdout.decode("utf-8", errors="replace").replace("\r\n", "\n")
    event_log = folder / "gui.log"
    if gui and event_log.exists():
        output += "\n" + event_log.read_text(encoding="utf-8")
    passed = result.returncode == 0 and (not gui or output.rstrip().endswith("END"))
    if args.report:
        (args.report / (label + ".txt")).write_text(
            output.replace(str(folder), "<profile>"), encoding="utf-8"
        )
        if gui and passed:
            if name == "test_quick_turn_gui":
                shutil.copy2(folder / "Quick_turn.png", args.report / "Quick_turn.png")
                shutil.copy2(folder / "Quick_close.png", args.report / "Quick_close.png")
            elif name == "test_mapping_gui":
                for stem in ("Fit_before", "Mapping", "Fit_after"):
                    shutil.copy2(folder / (stem + ".png"), args.report / (stem + ".png"))
            elif name == "test_gui":
                shutil.copy2(folder / "rules.png", args.report / "Rule_editor.png")
    print("[OK]" if passed else "[FAIL]", label, flush=True)
    if not passed:
        raise RuntimeError(output[-6000:])
    for line in output.splitlines():
        if line.startswith(("[METRIC]", "[ASSET]", "[ZIP REAL USE]", "Building undo", "Building redo")):
            print(line.replace(str(folder), "<profile>"), flush=True)


def _resolve_samples_dir(base_temp):
    env_samples = os.environ.get("TSS_SAMPLES_DIR")
    if env_samples and (Path(env_samples) / "Kit_08.blend").exists():
        return Path(env_samples)
    repo_samples = ROOT / "samples"
    if (repo_samples / "Kit_08.blend").exists() and (repo_samples / "Calibration.blend").exists():
        return repo_samples
    generated = base_temp / "_samples"
    run(
        base_temp / "build_kit",
        "build_kit",
        extra_args=("--fast",),
        TSS_SAMPLES_DIR=str(generated),
    )
    return generated


if not args.install_only:
    run_pure_unit_tests()
    with tempfile.TemporaryDirectory(prefix="tss-source-") as temp:
        path = Path(temp)
        samples_dir = _resolve_samples_dir(path)
        for name in (
            "test_in_blender",
            "test_rules",
            "test_mapping",
            "test_v063_regressions",
            "test_v071_modeling_safety",
            "test_v072_editmode_integrity",
            "test_v073_quick_turn",
            "test_v074_corner_overlay",
            "test_v075_continuity",
            "test_v076_solid_rim",
            "test_v077_quick_edit",
            "test_v079_bevel_and_path",
            "test_v0710_spatial_phase",
            "test_v0711_bevel_corner_guides",
            "test_v0712_concentric_arc_bevel",
            "test_v080_bevel_cache_resilience",
            "test_v081_mixed_region_bevel",
            "test_v084_circular_modeling",
            "test_v085_circle_safety",
            "test_v086_processing",
            "test_v086_processing_ui",
            "test_assets",
        ):
            run(path / name, name, TSS_SAMPLES_DIR=str(samples_dir))
        if args.views:
            run(path / "test_views", "test_views", TSS_SAMPLES_DIR=str(samples_dir))
        if args.gui:
            run(path / "test_uv_transform_gui", "test_uv_transform_gui", gui=True)
            run(path / "test_quick_turn_gui", "test_quick_turn_gui", gui=True)
            run(path / "test_quick_edit_gui", "test_quick_edit_gui", gui=True)
            run(path / "test_gui", "test_gui", gui=True, TSS_SAMPLES_DIR=str(samples_dir))
            run(
                path / "test_mapping_gui",
                "test_mapping_gui",
                gui=True,
                TSS_SAMPLES_DIR=str(samples_dir),
            )
            if args.report:
                _check_saved_screenshots(args.report, strict=args.strict_screenshots)
with tempfile.TemporaryDirectory(prefix="tss-install-") as temp:
    install_dir = Path(temp)
    run(install_dir, "test_zip_install", TSS_SAVE_PREFS="1")
    run(install_dir, "test_zip_install", restart=True)
