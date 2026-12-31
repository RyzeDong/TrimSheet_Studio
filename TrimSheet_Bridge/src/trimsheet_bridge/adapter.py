"""Build a reversible integration from an unmodified MIT-licensed sd_mcp_bridge tree."""

import argparse
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


def package(upstream, dest):
    source = upstream / "packages" / "sd-mcp-plugin" / "sd_mcp_bridge"
    plugin = source / "sd_mcp_bridge"
    info = (source / "pluginInfo.json").read_bytes()
    if json.loads(info)["version"] != "0.5.3":
        raise ValueError("Expected sd_mcp_bridge 0.5.3")
    files = {"pluginInfo.json": info, "LICENSE": (upstream / "LICENSE").read_bytes()}
    for file in sorted(plugin.rglob("*.py")):
        files[file.relative_to(source).as_posix()] = file.read_bytes()
    entry = "sd_mcp_bridge/__init__.py"
    text = files[entry].decode("utf8").replace("\r\n", "\n")
    for marker, replacement in (
        (
            "    dispatcher = MainThreadDispatcher(",
            "    from . import trim_host\n    trim_host.install_handlers(handlers, sd_env, handles, instance_id)\n",
        ),
        (
            '                state["dock_panel"] = dock',
            "                from . import trim_host\n                trim_host.attach(dock, state)\n",
        ),
    ):
        if text.count(marker) != 1:
            raise ValueError("Unexpected plugin entry point")
        text = text.replace(marker, replacement + marker)
    compile(text, entry, "exec")
    files[entry] = text.encode()
    files["sd_mcp_bridge/trim_host.py"] = (
        Path(__file__).parent / "designer" / "trim_host.py"
    ).read_bytes()
    dest.mkdir(parents=True, exist_ok=True)
    target = dest / "sd_mcp_bridge.sdplugin"
    with ZipFile(target, "w") as archive:
        for name, data in sorted(files.items()):
            archive.writestr(
                ZipInfo("sd_mcp_bridge/" + name), data, compress_type=ZIP_DEFLATED
            )
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("upstream", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    print(package(args.upstream, args.out))
