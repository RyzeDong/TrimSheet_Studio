"""Serialized, recoverable Studio -> Designer synchronization."""

import io
import os
import re
import shutil
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import numpy as np
from PIL import Image

from .core import decode, encode, process, require, sha, validate
from .designer.client import Designer
from .designer.graphs import INPUTS, build


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
            tmp = Path(f.name)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(7):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                # Windows may deny replacement while Designer or the UI polls.
                if attempt == 6:
                    raise
                time.sleep(0.01 * (2**attempt))
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


@contextmanager
def exclusive(path):
    """OS unlocks on process exit; never remove an active writer's lock."""
    with path.open("a+b") as f:
        f.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("Project busy") from exc
        yield


def backup(project, work, dest):
    dest.mkdir(parents=True, exist_ok=False)
    copy = dest / project.name
    shutil.copy2(project, copy)
    require(copy.read_bytes() == project.read_bytes(), "Backup mismatch")
    for ref in work.glob("TS_Process_*/state.json"):
        state = decode(ref.read_bytes())
        folder = dest / ".tss" / project.stem / ref.parent.name
        for key in INPUTS:
            name = ref.parent.name + "_" + key + ".png"
            raw = (ref.parent / "inputs" / name).read_bytes()
            require(sha(raw) == state["files"][key], "Backup source mismatch: " + key)
            atomic(folder / "inputs" / name, raw)
        state["project"] = str(copy)
        atomic(folder / "state.json", encode(state))


def images(package, state):
    manifest = decode((package / "manifest.json").read_bytes())
    result = {}
    for key in INPUTS:
        file = package / (key + ".png")
        if not file.is_file():
            require(key.startswith("dust_"), "Missing " + key)
            stream = io.BytesIO()
            Image.new("L", tuple(state["resolution"])).save(stream, "PNG")
            data = stream.getvalue()
        else:
            data = file.read_bytes()
            require(
                sha(data) == manifest["files_sha256"].get(file.name),
                "Package changed: " + key,
            )
        with Image.open(io.BytesIO(data)) as image:
            pixels = np.asarray(image, dtype="<u2" if key == "height16" else "u1")
            state["pixels"][key] = sha(pixels.tobytes())
        state["files"][key] = sha(data)
        result[state["graph"] + "_" + key + ".png"] = data
    return result


def target(client, path, create):
    pkg = client.package(path)
    if create:
        require(not pkg and not path.exists(), "New .sbs must not already exist")
        new = client.call("workspace.create_package")
        saved = client.call(
            "workspace.save_package",
            package_id=new["package_id"],
            mode="save_as",
            file_path=str(path),
            expected_revision=new["package_revision"],
        )
        pkg = client.package(path)
        require(
            pkg and saved["revision"] == pkg["revision"], "save_as verification failed"
        )
    elif not pkg:
        require(path.is_file(), "Existing .sbs not found")
        client.call("workspace.open_package", file_path=str(path))
        pkg = client.package(path)
    require(pkg and path.is_file() and path.stat().st_size > 0, "Package not found")
    return pkg


def verify(client, gid, state, structure=False):
    deadline = time.monotonic() + (0 if structure else 10)
    while True:
        try:
            result = client.call(
                "trim.check", graph_id=gid, candidate=state, structure_only=structure
            )
            if result["status"] == ("STRUCTURE_OK" if structure else "VERIFIED"):
                return result
            message = ", ".join(result["issues"])
            if any(not s.startswith("PIXELS:") for s in result["issues"]):
                raise ValueError(message)
        except Exception as exc:
            if "UNVERIFIED" not in str(exc):
                raise
            message = str(exc)
        if time.monotonic() >= deadline:
            raise ValueError("UNVERIFIED " + message)
        time.sleep(0.3)


def _run(client, args, work, project, layout, edges, key, op, progress):
    graph = "TS_Process_" + key
    material = "TS_Material_" + key
    folder = work / graph
    dest = folder / "inputs"
    pointer = folder / "state.json"
    old = decode(pointer.read_bytes()) if pointer.is_file() else None
    rec = work / "recovery" / op
    state = {
        "project": str(project),
        "graph": graph,
        "material": material,
        "sheet_uuid": edges["sheet_uuid"],
        "normal_format": args.normal_format,
        "resolution": layout["resolution"],
        "revision": edges["revision"],
        "files": {},
        "pixels": {},
        "intensity": args.intensity,
        "operation_id": op,
    }
    if old:
        for name in (
            "project",
            "graph",
            "material",
            "sheet_uuid",
            "resolution",
            "intensity",
            "normal_format",
        ):
            require(state[name] == old[name], "Binding conflict: " + name)
        require(state["revision"] >= old["revision"], "Stale revision")
    require(not pointer.is_symlink(), "Unexpected link in binding state")
    require(
        dest.resolve() == dest and not (dest.exists() and not old),
        "Unmanaged inputs or incomplete first sync",
    )
    require(
        shutil.disk_usage(work).free
        > max(64 * 1024**2, 4 * project.stat().st_size if project.exists() else 0)
        + layout["resolution"][0] * layout["resolution"][1] * 48,
        "Insufficient disk space",
    )
    progress("SAVE", recovery=str(rec))
    pkg = target(client, project, args.create)
    ids = {g["identifier"]: g["graph_id"] for g in pkg["graphs"]}
    if old:
        require(
            graph in ids and material in ids,
            "Missing bound graphs. Reopen the saved version or recover.",
        )
        gid, mid = ids[graph], ids[material]
        verify(client, gid, old, True)
    else:
        require(graph not in ids and material not in ids, "Target name already in use")
    require(os.access(project, os.W_OK), "Read-only project")
    if pkg["is_modified"]:
        backup(project, work, rec / "before")
        saved = client.call(
            "workspace.save_package",
            package_id=pkg["package_id"],
            mode="save",
            allow_overwrite=True,
            expected_revision=pkg["revision"],
        )
        pkg = client.package(project)
        require(
            pkg
            and pkg["revision"] == saved["revision"]
            and Path(saved["saved_path"]).resolve() == project,
            "Save target or revision changed",
        )
    require(not pkg["is_modified"] and project.stat().st_size, "Save did not complete")
    backup(project, work, rec / "saved")
    progress("BUILD", pre_saved=True)
    package, warnings = process(
        args.layout, args.edges, args.out / "packages" / state["sheet_uuid"]
    )
    require(
        decode((package / "edges.json").read_bytes()) == edges
        and decode((package / "layout.json").read_bytes()) == layout,
        "Snapshot changed during build",
    )
    state["manifest_sha256"] = sha((package / "manifest.json").read_bytes())
    if old and old["revision"] == state["revision"]:
        require(
            old["manifest_sha256"] == state["manifest_sha256"],
            "Revision reused for different content",
        )
    maps = images(package, state)
    revision = state["revision"]
    progress(
        "APPLY", built_revision=revision, package=str(package), warnings=warnings[:12]
    )
    current = client.package(project)
    require(
        current
        and current["revision"] == pkg["revision"]
        and not current["is_modified"]
        and (rec / "saved" / project.name).read_bytes() == project.read_bytes(),
        "Project changed during build",
    )
    if old:
        protected = client.summary(mid)["revision"]
        state.update(
            {k: old[k] for k in ("outputs", "sources", "instance_node", "topology")}
        )
        verify(client, gid, old, True)
    changed = []
    try:
        for name, data in maps.items():
            path = dest / name
            require(not path.is_symlink(), "Unexpected link in managed input")
            if not path.exists() or path.read_bytes() != data:
                atomic(path, data)
                changed.append(name)
                progress("APPLY", switched=changed)
        if not old:
            gid, mid = build(client, project, dest, state)
        progress("VERIFY", applied_revision=revision)
        verdict = verify(client, gid, state)
        if old:
            require(
                client.summary(mid)["revision"] == protected,
                "Material edited during sync",
            )
        state.update(topology=verdict.pop("topology"), hashes=verdict.pop("hashes"))
        atomic(pointer, encode(state))
    except Exception:
        if old and changed:
            progress("RECOVERY_REQUIRED", cancellable=False)
            # Restore only our own inputs. Never undo a concurrent material edit.
            current = client.package(project)
            if (
                current
                and current["revision"] == pkg["revision"]
                and all((dest / n).read_bytes() == maps[n] for n in changed)
            ):
                for name in changed:
                    atomic(
                        dest / name,
                        (
                            rec
                            / "saved"
                            / ".tss"
                            / project.stem
                            / graph
                            / "inputs"
                            / name
                        ).read_bytes(),
                    )
                restored = verify(client, gid, old)
                if restored["hashes"] == old["hashes"]:
                    progress("RESTORED", cancellable=False)
        raise
    progress(
        "VERIFIED",
        verified_revision=revision,
        **{k: v for k, v in verdict.items() if k != "status"},
        cancellable=False,
    )


def sync(args):
    project = args.project.resolve()
    require(
        project.suffix.lower() == ".sbs" and project.stem not in (".", ".."),
        "Specify a .sbs file",
    )
    require(project.parent.is_dir(), "Create the project folder first")
    raw = args.layout.read_bytes()
    layout, edges = decode(raw), decode(args.edges.read_bytes())
    require(sha(raw) == edges["layout_sha256"], "Stale layout")
    validate(layout, edges)
    require(
        str(uuid.UUID(edges["sheet_uuid"])) == edges["sheet_uuid"], "Invalid sheet UUID"
    )
    require(
        all(1 <= i <= 4096 and not i & (i - 1) for i in layout["resolution"]),
        "Designer needs power-of-two axes <=4096",
    )
    key = args.key or uuid.UUID(edges["sheet_uuid"]).hex[:16]
    require(re.fullmatch(r"[A-Za-z0-9_]{1,48}", key), "Invalid graph key")
    require(0 < args.intensity <= 100, "Invalid normal intensity")
    op = uuid.UUID(args.operation_id).hex if args.operation_id else uuid.uuid4().hex
    request = sha(
        encode(
            [
                str(project),
                edges,
                key,
                args.intensity,
                args.normal_format,
                args.create,
                args.instance,
            ]
        )
    )
    client = Designer(args.instance, op, project)
    try:
        work = project.parent / ".tss" / project.stem
        for path in (
            work,
            work / "jobs",
            work / "recovery",
            work / ("TS_Process_" + key),
        ):
            require(path.resolve() == path, "Unexpected link in binding directory")
        work.mkdir(parents=True, exist_ok=True)
        with exclusive(work / "sync.lock"):
            receipt = work / "jobs" / (op + ".json")
            report = {
                "operation_id": op,
                "request": request,
                "instance": client.instance,
            }
            if receipt.exists():
                previous = decode(receipt.read_bytes())
                require(previous["request"] == request, "Operation ID reused")
                return previous

            def progress(stage, cancellable=True, **values):
                report.update(values, status=stage)
                atomic(receipt, encode(report))
                if args.progress:
                    try:
                        atomic(args.progress, encode(report))
                    except OSError:
                        pass  # The job receipt is authoritative, UI progress is optional.
                if cancellable and args.cancel and args.cancel.exists():
                    raise InterruptedError("Cancelled at " + stage)

            try:
                progress("PREFLIGHT")
                _run(client, args, work, project, layout, edges, key, op, progress)
            except Exception as exc:  # noqa: BLE001 - persist failures across the subprocess boundary
                stage = report.get("status")
                status = "CANCELLED" if isinstance(exc, InterruptedError) else "FAILED"
                if stage in ("RESTORED", "RECOVERY_REQUIRED"):
                    status = stage
                elif stage in ("APPLY", "VERIFY") and report.get("switched"):
                    status = "RECOVERY_REQUIRED"
                progress(
                    status, failed_at=stage, error=str(exc)[:600], cancellable=False
                )
            return report
    finally:
        client.cm.close_all()
