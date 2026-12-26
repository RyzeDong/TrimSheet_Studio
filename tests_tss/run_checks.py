"""Run tests in new Blender processes, including a restart from isolated preferences."""

import argparse
from pathlib import Path
import os
import shutil
import subprocess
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
args = parser.parse_args()
exe = args.blender.resolve(strict=True)
manifest = (ROOT / "trim_sheet_studio" / "blender_manifest.toml").read_text(encoding="utf-8")
version = re.search(r'^version\s*=\s*"([^"]+)"', manifest, re.MULTILINE).group(1)
package = (ROOT / "dist" / f"trim_sheet_studio-{version}.zip").resolve(strict=True)
if args.report:
    args.report.mkdir(parents=True, exist_ok=True)


def run(folder, name, gui=False, restart=False, **config):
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
        "TSS_RESTART": str(int(restart)),
        "TSS_SAVE_PREFS": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
        **config,
    }
    flags = [] if restart else ["--factory-startup"]
    if gui:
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
            if name == "test_mapping_gui":
                for stem in ("Fit_before", "Mapping", "Fit_after"):
                    shutil.copy2(folder / (stem + ".png"), args.report / (stem + ".png"))
            else:
                shutil.copy2(folder / "rules.png", args.report / "Rule_editor.png")
    print("[OK]" if passed else "[FAIL]", label, flush=True)
    if not passed:
        raise RuntimeError(output[-2100:])
    for line in output.splitlines():
        if line.startswith(("[METRIC]", "[ASSET]", "[ZIP REAL USE]", "Building undo", "Building redo")):
            print(line.replace(str(folder), "<profile>"), flush=True)


if not args.install_only:
    with tempfile.TemporaryDirectory(prefix="tss-source-") as temp:
        path = Path(temp)
        for name in ("test_in_blender", "test_rules", "test_mapping", "test_assets"):
            run(path, name)
        if args.views:
            run(path, "test_views")
        if args.gui:
            run(path, "test_gui", gui=True)
            run(path, "test_mapping_gui", gui=True)
with tempfile.TemporaryDirectory(prefix="tss-install-") as temp:
    run(Path(temp), "test_zip_install", TSS_SAVE_PREFS="1")
    run(Path(temp), "test_zip_install", restart=True)
