"""Installed next to sd_mcp_bridge.__init__. All SDK access stays on its main thread."""

import hashlib
import json
import re
from pathlib import Path

from .handlers.workspace import WorkspaceHandlers
from .revisions import compute_graph_revision, verify_expected_revision
from .sd_env import check_compute_budget
from .sd_value_codec import SDValueCodec
from .texture_io import (
    _extract_sd_texture,
    _find_output_property,
    copy_texture_pixels_to_npy_bytes,
)

VERSION = "0.8.6"


def _authorized(env, path):
    path = Path(path).resolve()
    if not any(
        path.is_relative_to(Path(root).resolve()) for root in env.get_allowed_roots()
    ):
        raise ValueError("Outside Designer SD_MCP_ALLOWED_ROOTS")
    return path


def _read(graph, nodes, env, codec):
    check_compute_budget(graph, 4096, env, codec)
    graph.compute()
    samples = {}
    if len(nodes) > 24:
        raise ValueError("Too many samples")
    for key, item in nodes.items():
        node = graph.getNodeFromId(str(item["node_id"]))
        if not node:
            raise ValueError("Missing node " + key)
        prop = _find_output_property(node, item.get("pin"), env.get_property_category())
        tex = _extract_sd_texture(node, prop)
        if tex is None:
            raise ValueError("UNVERIFIED " + key)
        data, info = copy_texture_pixels_to_npy_bytes(tex)
        size = int(info["dtype"][-1])
        for dim in info["shape"]:
            size *= dim
        samples[key] = dict(
            info, sha256=hashlib.sha256(memoryview(data)[-size:]).hexdigest()
        )
        del data
    return samples


def _shape(summary):
    nodes = sorted(
        (
            n["node_id"],
            n["definition_id"],
            n.get("referenced_resource", "").partition("?")[0],
            n.get("output_identifier", ""),
        )
        for n in summary["nodes"]
    )
    edges = sorted(
        (c["from_node"], c["from_pin"], c["to_node"], c["to_pin"])
        for c in summary["connections"]
    )
    return hashlib.sha256(json.dumps([nodes, edges]).encode()).hexdigest()


def _check(ws, gid, graph, params):
    pkg = graph.getPackage()
    project = _authorized(ws.env, pkg.getFilePath())
    if (
        sum(
            p.getUID() == pkg.getUID()
            for p in ws.handles.iter_packages(include_system=False)
        )
        != 1
    ):
        raise ValueError(
            "Duplicate package UID. Open the original and backup separately."
        )
    name = graph.getIdentifier()
    if not re.fullmatch(r"TS_Process_[a-zA-Z0-9_]{1,48}", name):
        raise ValueError("Select a TS_Process_* graph")
    folder = _authorized(ws.env, project.parent / ".tss" / project.stem / name)
    state = params.get("candidate")
    if state is None:
        path = _authorized(ws.env, folder / "state.json")
        if path.stat().st_size > 1024 * 1024:
            raise ValueError("Invalid state")
        state = json.loads(path.read_bytes())
    if state["graph"] != name or state["project"] != str(project):
        raise ValueError("Project binding mismatch")
    issues = []
    summary = ws.get_graph_summary({"graph_id": gid})
    signature = _shape(summary)
    if state.get("topology", signature) != signature:
        issues.append("PROCESS_TOPOLOGY")
    for key, item in state["sources"].items():
        node = graph.getNodeFromId(item["node_id"])
        res = node.getReferencedResource() if node else None
        file = Path(res.getFilePath()) if res else None
        if file and not file.is_absolute():
            file = project.parent / file
        expected = folder / "inputs" / (name + "_" + key + ".png")
        if (
            not file
            or file.resolve() != expected
            or res.getEmbedMethod().name != "Linked"
            or not expected.is_file()
            or hashlib.sha256(expected.read_bytes()).hexdigest() != state["files"][key]
        ):
            issues.append("RESOURCE:" + key)
    material = next(
        (
            g
            for g in ws.handles.iter_package_graphs(pkg)
            if g.getIdentifier() == state["material"]
        ),
        None,
    )
    mid = None
    if material:
        mid = ws.handles.get_graph_id(material)
        mat = ws.get_graph_summary({"graph_id": mid})
        target = state["instance_node"]
        if not any(
            n["node_id"] == target
            and n.get("referenced_resource", "").partition("?")[0] == "pkg:///" + name
            for n in mat["nodes"]
        ):
            issues.append("MATERIAL_INSTANCE")
        if not any(c["from_node"] == target for c in mat["connections"]):
            issues.append("MATERIAL_DISCONNECTED")
        inputs = {
            c["to_node"] for c in mat["connections"] if c["to_pin"] == "inputNodeOutput"
        }
        active = {n["identifier"] for n in mat["outputs"] if n["node_id"] in inputs}
        for key in ("height", "normal", "ambientOcclusion"):
            if key not in active:
                issues.append("MATERIAL_OUTPUT:" + key)
    else:
        issues.append("MISSING_MATERIAL")
    hashes = {}
    if not issues and not params.get("structure_only"):
        nodes = {"input." + k: v for k, v in state["sources"].items()}
        nodes.update(state["outputs"])
        samples = _read(graph, nodes, ws.env, ws.codec)
        for key, sample in samples.items():
            source = (
                key.partition(".")[2]
                if key.startswith("input.")
                else ("height16" if key == "height" else key)
            )
            if sample["shape"][:2] != state["resolution"][::-1]:
                issues.append("SIZE:" + key)
            if source in state["pixels"]:
                if sample["sha256"] != state["pixels"][source]:
                    issues.append("PIXELS:" + key)
                if (
                    sample["dtype"] != ("<u2" if source == "height16" else "<u1")
                    or sample["shape"][2] != 1
                ):
                    issues.append("FORMAT:" + key)
            if not key.startswith("input."):
                hashes[key] = sample["sha256"]
        used = {
            link["from_pin"]
            for link in mat["connections"]
            if link["from_node"] == target
        }
        linked = {pin: {"node_id": target, "pin": pin} for pin in used if pin in hashes}
        for pin, value in _read(material, linked, ws.env, ws.codec).items():
            if value["sha256"] != hashes[pin]:
                issues.append("PIXELS:material." + pin)
        if not params.get("candidate") and state.get("hashes") != hashes:
            issues.append("OUTPUT_DRIFT")
    result = {
        "status": "MISMATCH"
        if issues
        else ("STRUCTURE_OK" if not hashes else "VERIFIED"),
        "issues": issues,
        "graph_id": gid,
        "material_graph_id": mid,
        "graph": name,
        "material": state["material"],
        "sheet_uuid": state["sheet_uuid"],
        "revision": state["revision"],
        "needs_save": pkg.isModified(),
        "inputs": len(state["sources"]),
        "outputs": len(hashes),
        "normal_format": state["normal_format"],
    }
    if params.get("candidate"):
        result.update(topology=signature, hashes=hashes)
    return result


def dispatch(method, params, env, handles, instance_id):
    if method == "trim.inspect":
        if params.get("project"):
            _authorized(env, params["project"])
        return {
            "version": VERSION,
            "instance": instance_id,
            "features": ["linked", "save", "check", "live_pixels"],
        }
    if not params.get("graph_id"):
        raise ValueError("Explicit graph_id required")
    gid, graph = handles.resolve_graph(params["graph_id"])
    codec = SDValueCodec(env)

    def revision():
        return compute_graph_revision(instance_id, gid, graph, env, codec)

    if method == "trim.bind":
        pkg = graph.getPackage()
        _authorized(env, pkg.getFilePath())
        resource = pkg.findResourceFromUrl(params["resource_url"].partition("?")[0])
        if (
            not resource
            or resource.getPackage().getUID() != pkg.getUID()
            or resource.getUrl() == graph.getUrl()
        ):
            raise ValueError("Invalid local resource")
        verify_expected_revision(revision(), params.get("expected_revision"))
        with env.undo_group("Trim Sheet: bind input"):
            node = graph.newInstanceNode(resource)
            node.setPosition(env.make_float2(*params.get("position", [0, 0])))
        return {
            "node_id": str(node.getIdentifier()),
            "pins": [
                p.getId()
                for p in node.getProperties(env.get_property_category().Output)
            ],
            "revision": revision(),
        }
    if method == "trim.check":
        if "nodes" in params:
            return {
                "samples": _read(graph, params["nodes"], env, codec),
                "revision": revision(),
            }
        ws = WorkspaceHandlers(
            instance_id=instance_id, env=env, handles=handles, codec=codec
        )
        return _check(ws, gid, graph, params)
    raise ValueError("Unknown method")


def install_handlers(handlers, env, handles, instance_id):
    from .rpc_server import WRITE_METHODS

    WRITE_METHODS.add("trim.bind")
    for method in ("trim.inspect", "trim.bind", "trim.check"):
        handlers[method] = lambda params, key=method: dispatch(
            key, params, env, handles, instance_id
        )


def attach(dock, state):
    from .qt_compat import QtWidgets

    env = state["env"]
    handles = state["handles"]
    layout = dock["widget"].layout()
    choices = QtWidgets.QComboBox()
    info = QtWidgets.QLabel("Trim Sheet " + VERSION)
    info.setWordWrap(True)

    def refresh():
        choices.clear()
        for pkg in handles.iter_packages(include_system=False):
            for graph in handles.iter_package_graphs(pkg):
                if graph.getIdentifier().startswith("TS_Process_"):
                    choices.addItem(
                        f"{graph.getIdentifier()}  {pkg.getFilePath()}",
                        handles.get_graph_id(graph),
                    )

    def check():
        result = dispatch(
            "trim.check",
            {"graph_id": choices.currentData()},
            env,
            handles,
            state["instance_id"],
        )
        info.setText(
            f"{result['status']}  r{result['revision']}  {result['sheet_uuid']}\n"
            f"{result['inputs']} inputs / {result['outputs']} outputs  "
            + ("待保存" if result["needs_save"] else "已保存")
            + "\n"
            + ", ".join(result["issues"])
        )

    def locate():
        _, graph = handles.resolve_graph(choices.currentData())
        env.get_app().getUIMgr().openResourceInEditor(graph)

    def run(action):
        try:
            if action != refresh and not choices.currentData():
                raise ValueError("请刷新并选择加工图")
            action()
        except Exception as exc:  # noqa: BLE001 - contain SDK errors in the Qt callback
            info.setText("UNVERIFIED " + str(exc)[:250])

    layout.addWidget(info)
    layout.addWidget(choices)
    row = QtWidgets.QHBoxLayout()
    for label, action in (("刷新图组", refresh), ("定位", locate), ("复查", check)):
        button = QtWidgets.QPushButton(label)
        button.clicked.connect(lambda checked=False, fn=action: run(fn))
        row.addWidget(button)
    layout.addLayout(row)
    run(refresh)
