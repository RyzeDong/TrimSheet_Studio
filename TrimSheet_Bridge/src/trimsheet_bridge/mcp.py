"""Use the upstream MCP server plus a read-only, compact per-sheet check."""

from mcp.types import CallToolResult
from sd_mcp_server.server import create_server
from sd_mcp_server.tools.common import run_bridge_tool


def create():
    mcp, client = create_server()

    def sd_check_trim_sheet(
        graph_id: str, instance_id: str | None = None
    ) -> CallToolResult:
        """Check a TS_Process_* graph in the original package. Stop authoring unless status=VERIFIED."""
        return run_bridge_tool(
            lambda: client.call(
                "trim.check",
                {"graph_id": graph_id},
                instance_id=instance_id,
                timeout_sec=60,
            )
        )

    if "inspect" in client.config.toolsets:
        mcp.tool()(sd_check_trim_sheet)
    return mcp, client


if __name__ == "__main__":
    server, connection = create()
    try:
        server.run(transport="stdio")
    finally:
        connection.close_all()
