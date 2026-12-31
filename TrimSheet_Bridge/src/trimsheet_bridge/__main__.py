import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .core import convert, process, require


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument(
        "action",
        choices=["convert", "validate", "build", "probe", "sync", "check", "status"],
    )
    for key in ("layout", "edges", "out", "project", "progress", "cancel"):
        parser.add_argument("--" + key, type=Path)
    parser.add_argument("--instance")
    parser.add_argument("--operation-id")
    parser.add_argument("--create", action="store_true")
    parser.add_argument("--key")
    parser.add_argument(
        "--normal-format", choices=["DirectX", "OpenGL"], default="DirectX"
    )
    parser.add_argument("--intensity", type=float, default=3.0)
    args = parser.parse_args()
    online = args.action in ("probe", "sync", "check", "status")
    try:
        if args.action in ("convert", "validate", "build", "sync"):
            require(args.layout and args.edges, "--layout and --edges required")
            require(args.action == "validate" or args.out, "--out required")
        if args.action in ("sync", "check", "status"):
            require(args.project, "--project required")
        if args.action == "probe":
            from .designer.client import probe

            result = probe(args.instance)
        elif args.action == "status":
            import uuid

            project = args.project.resolve()
            op = uuid.UUID(args.operation_id).hex
            result = json.loads(
                (
                    project.parent / ".tss" / project.stem / "jobs" / (op + ".json")
                ).read_bytes()
            )
        elif args.action == "sync":
            from .sync import sync

            result = sync(args)
        elif args.action == "check":
            from .designer.client import Designer

            project = args.project.resolve()
            client = Designer(args.instance, project=project)
            try:
                pkg = client.package(project)
                require(pkg and args.key, "Open the project and specify --key")
                gid = next(
                    (
                        g["graph_id"]
                        for g in pkg["graphs"]
                        if g["identifier"] == "TS_Process_" + args.key
                    ),
                    None,
                )
                require(gid, "Processing graph not found")
                result = client.call("trim.check", graph_id=gid)
            finally:
                client.cm.close_all()
        elif args.action == "convert":
            convert(args.layout, args.edges, args.out)
            print("0.1-draft -> 1.0", args.out)
            return 0
        else:
            path, warnings = process(
                args.layout, args.edges, args.out if args.action == "build" else None
            )
            for message in warnings:
                print("warning:", message, file=sys.stderr)
            print(path or "valid")
            return 0
    except Exception as exc:  # noqa: BLE001 - CLI errors must have a parseable receipt
        if not online:
            parser.exit(1, f"{args.layout} / {args.edges}: {exc}\n")
        result = {
            "status": "FAILED",
            "error": str(exc)[:600],
            "operation_id": args.operation_id,
        }
    print(json.dumps(result, ensure_ascii=True))
    return 0 if result["status"] in ("VERIFIED", "READY") else 1


if __name__ == "__main__":
    sys.exit(main())
