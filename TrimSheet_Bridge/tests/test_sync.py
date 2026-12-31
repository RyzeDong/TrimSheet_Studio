"""Failure injection at the Designer transport boundary, without Designer installed."""

from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from trimsheet_bridge import sync
from trimsheet_bridge.core import convert, decode, encode
from trimsheet_bridge.designer.client import Designer, locate


class LocalSession:
    """Models the package save handshake. Pixel verification has separate live tests."""

    def __init__(self, project):
        self.project = project
        self.instance = "test"
        self.cm = SimpleNamespace(close_all=lambda: None)
        self.saved = False
        self.created = False
        self.broken = False
        self.fail_save = False
        self.hand_edits = False
        self.writes = 0

    def package(self, path):
        assert path == self.project
        graphs = (
            [
                {"graph_id": gid, "identifier": name}
                for gid, name in (("g", "TS_Process_Test"), ("m", "TS_Material_Test"))
            ]
            if self.created
            else []
        )
        return {
            "revision": "conflict" if self.hand_edits else "r1",
            "graphs": graphs,
            "package_id": "pkg",
            "is_modified": not self.saved,
        }

    def summary(self, gid):
        assert gid == "m"
        return {"revision": "protected"}

    def build(self, client, project, dest, state):
        assert (
            self.saved
            and not self.created
            and (dest / "TS_Process_Test_gap.png").is_file()
        )
        self.created = True
        self.writes += 1
        state.update(outputs={}, sources={}, instance_node="node")
        return "g", "m"

    def call(self, method, **params):
        if method == "workspace.save_package":
            assert params["expected_revision"] == "r1"
            self.writes += 1
            if self.fail_save:
                raise PermissionError("Save denied")
            self.project.write_bytes(b"manual change")
            self.saved = True
            return {"revision": "r1", "saved_path": str(self.project)}
        assert method == "trim.check"
        state = params["candidate"]
        if self.broken and state["revision"] == 2:
            if self.broken == "concurrent":
                self.hand_edits = True
            return {"status": "MISMATCH", "issues": ["PROCESS_TOPOLOGY"]}
        return {
            "status": "STRUCTURE_OK" if params["structure_only"] else "VERIFIED",
            "hashes": state["pixels"],
            "topology": "v1",
            "issues": [],
        }


@pytest.fixture
def session(tmp_path, monkeypatch):
    seed = Path("seed/bridge")
    project = tmp_path / "panel.sbs"
    project.write_bytes(b"disk version")
    args = SimpleNamespace(
        layout=seed / "layout.json",
        edges=tmp_path / "edges.json",
        project=project,
        out=tmp_path,
        operation_id=uuid4().hex,
        cancel=tmp_path / "cancel",
        progress=tmp_path / "report",
        key="Test",
        normal_format="DirectX",
        intensity=3.0,
        create=False,
        instance=None,
    )
    convert(args.layout, seed / "edges.json", args.edges)
    client = LocalSession(project)
    monkeypatch.setattr(sync, "Designer", lambda *_: client)
    monkeypatch.setattr(sync, "build", client.build)
    return client, args, tmp_path / ".tss" / project.stem / "TS_Process_Test"


def advance(args):
    data = decode(args.edges.read_bytes())
    data["revision"] += 1
    data["boundaries"][0]["segments"][1]["gap_width_mm"] = 8
    args.edges.write_bytes(encode(data))
    args.operation_id = uuid4().hex


def test_save_precedes_build_and_replay(session):
    client, args, folder = session
    result = sync.sync(args)
    assert result["status"] == "VERIFIED"
    root = Path(result["recovery"])
    assert (root / "before" / args.project.name).read_bytes() == b"disk version"
    assert (root / "saved" / args.project.name).read_bytes() == b"manual change"
    assert sync.sync(args) == result and client.writes == 2
    args.key = "Other"
    with pytest.raises(ValueError, match="reused"):
        sync.sync(args)
    assert (folder / "state.json").exists()


@pytest.mark.parametrize("cause", ["save", "space", "readonly", "cancel"])
def test_block_before_apply(session, monkeypatch, cause):
    client, args, folder = session
    if cause == "save":
        client.fail_save = True
    elif cause == "space":
        monkeypatch.setattr(
            sync.shutil, "disk_usage", lambda _: SimpleNamespace(free=0)
        )
    elif cause == "readonly":
        monkeypatch.setattr(sync.os, "access", lambda *_: False)
    else:
        args.cancel.touch()
    result = sync.sync(args)
    assert result["status"] in ("CANCELLED", "FAILED")
    assert not folder.exists() and args.project.read_bytes() == b"disk version"


@pytest.mark.parametrize("failure", ["mismatch", "concurrent"])
def test_recovery_requires_confirmation(session, failure):
    client, args, folder = session
    assert sync.sync(args)["status"] == "VERIFIED"
    pointer = folder / "state.json"
    old = pointer.read_bytes()
    gap = folder / "inputs" / "TS_Process_Test_gap.png"
    prior = gap.read_bytes()
    advance(args)
    client.broken = failure
    result = sync.sync(args)
    assert pointer.read_bytes() == old
    if failure == "concurrent":
        assert result["status"] == "RECOVERY_REQUIRED" and gap.read_bytes() != prior
    else:
        assert result["status"] == "RESTORED" and gap.read_bytes() == prior


def test_progress_lock_does_not_invalidate_sync(session, monkeypatch):
    _, args, _ = session
    original = sync.os.replace

    def held(src, dst):
        if dst == args.progress:
            raise PermissionError("Reader holds file")
        return original(src, dst)

    monkeypatch.setattr(sync.os, "replace", held)
    monkeypatch.setattr(sync.time, "sleep", lambda _: None)
    assert sync.sync(args)["status"] == "VERIFIED"


def test_exclusive_and_duplicate_package_uid(session):
    _, args, _ = session
    with (
        sync.exclusive(args.out / "test.lock"),
        pytest.raises(ValueError, match="busy"),
        sync.exclusive(args.out / "test.lock"),
    ):
        pytest.fail("second writer entered")
    with pytest.raises(ValueError, match="Duplicate package UID"):
        locate(
            [
                {"package_id": "id", "file_path": str(p)}
                for p in (args.project, args.out / "copy.sbs")
            ],
            args.project,
        )


def test_timeout_only_queries_status():
    client = object.__new__(Designer)
    calls = []

    def transport(method, params, **kwargs):
        calls.append((method, params["operation_id"]))
        if method == "operation.status":
            return {"status": "in_progress"}
        raise TimeoutError

    client.cm = SimpleNamespace(call=transport)
    client.instance, client.operation, client.step, client.writes = (
        "sd",
        "abc",
        0,
        {"trim.bind"},
    )
    with pytest.raises(RuntimeError, match="in_progress"):
        client.call("trim.bind")
    assert calls == [("trim.bind", calls[0][1]), ("operation.status", calls[0][1])]
