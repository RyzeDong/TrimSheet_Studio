"""A single authenticated Designer session. Never infer a target from UI focus."""

import uuid
from pathlib import Path

from .. import __version__
from ..core import require


class Designer:
    def __init__(self, instance=None, operation=None, project=None):
        try:
            from sd_mcp_server import rpc_client
            from sd_mcp_server.config import ServerConfig
        except ImportError as exc:
            raise ValueError(
                "Install sd-mcp-server 0.4.0 in the Bridge interpreter"
            ) from exc

        rpc_client.WRITE_RPC_METHODS |= {"trim.bind"}
        self.writes = rpc_client.WRITE_RPC_METHODS
        self.cm = rpc_client.BridgeClientManager(ServerConfig.from_env())
        self.operation = operation or uuid.uuid4().hex
        self.step = 0
        self.instance = self.cm.resolve_instance(instance or None).instance_id
        self.info = self.call("trim.inspect", project=str(project) if project else None)
        require(self.info["version"] == __version__, "SD adapter version mismatch")
        if project:
            roots = self.cm.config.allowed_roots
            require(
                not roots or any(project.is_relative_to(p.resolve()) for p in roots),
                "Outside SD_MCP_ALLOWED_ROOTS",
            )
            for row in self.cm.list_instances():
                other = row["instance_id"]
                if row["reachable"] and other != self.instance:
                    packages = self.cm.call(
                        "workspace.list_packages", {}, instance_id=other
                    )["packages"]
                    require(
                        not locate(packages, project),
                        "Project also open in another Designer instance",
                    )

    def call(self, method, **params):
        if method in self.writes:
            self.step += 1
            params["operation_id"] = uuid.uuid5(
                uuid.NAMESPACE_URL, f"{self.operation}/{self.step}/{method}"
            ).hex
        try:
            return self.cm.call(
                method, params, instance_id=self.instance, timeout_sec=60
            )
        except Exception as exc:
            op = params.get("operation_id")
            if op and (
                getattr(exc, "error_type", "")
                in ("OUTCOME_UNKNOWN", "MAIN_THREAD_TIMEOUT")
                or "TIMEOUT" in str(exc).upper()
                or "TIMED OUT" in str(exc).upper()
                or isinstance(exc, OSError)
            ):
                try:
                    status = self.cm.call(
                        "operation.status",
                        {"operation_id": op},
                        instance_id=self.instance,
                    )
                    status = status.get("status", status.get("state", "unknown"))
                except Exception:  # noqa: BLE001 - connection failure must preserve original write error
                    status = "unknown"
                raise RuntimeError(
                    f"Check operation {op} ({status}) before retrying"
                ) from exc
            raise

    def package(self, path):
        return locate(self.call("workspace.list_packages")["packages"], path)

    def summary(self, gid):
        return self.call("workspace.get_graph_summary", graph_id=gid)


def locate(packages, project):
    matches = [
        pkg
        for pkg in packages
        if pkg["file_path"] and Path(pkg["file_path"]).resolve() == project
    ]
    require(len(matches) <= 1, "Ambiguous project")
    if matches:
        require(
            sum(p["package_id"] == matches[0]["package_id"] for p in packages) == 1,
            "Duplicate package UID. Close the original or the backup and restart Designer.",
        )
    return matches[0] if matches else None


def probe(instance):
    try:
        client = Designer(instance)
    except Exception as exc:
        candidates = getattr(exc, "data", {}).get("candidates", [])
        if candidates:
            ids = ", ".join(c["instance_id"] for c in candidates)
            raise ValueError("Specify a Designer instance: " + ids) from exc
        raise
    try:
        return dict(status="READY", **client.info)
    finally:
        client.cm.close_all()
