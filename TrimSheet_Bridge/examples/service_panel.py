"""Author a worn painted metal panel via MCP. Requires a fresh paired material graph."""

import argparse
import asyncio
import base64
import json
import uuid
from pathlib import Path

from trimsheet_bridge.mcp import create


def coating(summary, name):
    outputs = {n["identifier"]: n["node_id"] for n in summary["outputs"]}
    instances = [
        n
        for n in summary["nodes"]
        if n.get("referenced_resource", "").partition("?")[0] == "pkg:///" + name
    ]
    if len(instances) != 1:
        raise ValueError("Expected exactly one process instance")
    process = "existing:" + instances[0]["node_id"] + "."
    nodes = []
    links = []

    def link(a, b):
        links.append({"from": a, "to": b})

    def node(ref, kind, **params):
        nodes.append(
            {"ref": ref, "type": "sbs::compositing::" + kind, "params": params}
        )
        return ref + ".unique_filter_output"

    def uniform(ref, *rgb):
        values = list(rgb) if len(rgb) == 3 else [rgb[0]] * 3
        return node(
            ref, "uniform", colorswitch=len(rgb) == 3, outputcolor=values + [1.0]
        )

    def blend(ref, front, back, mask=None, mode=0):
        out = node(ref, "blend", blendingmode=mode)
        link(front, ref + ".source")
        link(back, ref + ".destination")
        if mask:
            link(mask, ref + ".opacity")
        return out

    nodes.append(
        {
            "ref": "grit",
            "type": "library://builtin/noise_clouds_2_v2.sbs#clouds_2",
            "params": {"scale": 4},
        }
    )
    noise = node("flake", "levels", levelinlow=[0.32] * 4, levelinhigh=[0.62] * 4)
    link("grit.output", "flake.input1")
    rim = blend("edge", process + "bevel", process + "convexity", mode=1)
    wear = blend("wear", noise, rim, mode=3)
    dirt = blend("dirt", "grit.output", process + "dust_mask", mode=3)
    paint = uniform("enamel", 0.028, 0.119, 0.158)
    uneven = blend("variation", uniform("fade", 0.06, 0.20, 0.20), paint, noise)
    chipped = blend("chipped", uniform("steel", 0.46, 0.48, 0.47), uneven, wear)
    color = blend("patina", uniform("silt", 0.105, 0.072, 0.038), chipped, dirt)
    rough = blend("satin", uniform("rough", 0.83), uniform("polish", 0.38), dirt)
    metal = blend("metal", uniform("dielectric", 0.0), wear, dirt)
    for pin, src in (("baseColor", color), ("roughness", rough), ("metallic", metal)):
        link(src, "existing:" + outputs[pin] + ".inputNodeOutput")
    return {
        "graph_id": summary["graph_id"],
        "expected_revision": summary["revision"],
        "nodes": nodes,
        "connections": links,
        "undo_label": "Trim Sheet: service panel",
    }


async def run(args):
    mcp, client = create()

    async def call(name, **params):
        response = await mcp.call_tool(
            "sd_" + name, dict(instance_id=args.instance, **params)
        )
        blocks = response.content
        data = json.loads(blocks[-1].text)
        if getattr(response, "is_error", False) or data.get("ok") is False:
            raise ValueError(str(data)[:1500])
        if name == "render_material":
            args.render.write_bytes(base64.b64decode(blocks[0].data))
        return data

    try:
        check = await call("check_trim_sheet", graph_id=args.graph)
        print(check)
        if check["status"] != "VERIFIED":
            raise ValueError("Repair processing graph first")
        gid = check["material_graph_id"]
        if not args.preview_only:
            summary = await call("get_graph_summary", graph_id=gid)
            plan = coating(summary, check["graph"])
            await call("refresh_node_catalog")
            preview = await call("build_graph_batch", **plan, dry_run=True)
            if not preview["valid"] or preview["unverified_items"]:
                raise ValueError(str(preview)[:1500])
            print(
                "preflight",
                len(plan["nodes"]),
                "nodes",
                len(plan["connections"]),
                "connections",
            )
            if args.commit:
                result = await call(
                    "build_graph_batch",
                    **plan,
                    dry_run=False,
                    operation_id=uuid.uuid4().hex,
                )
                print("commit", result["revision"])
        if args.render:
            await call(
                "render_material",
                graph_id=gid,
                mesh="plane",
                size=512,
                preset="front",
                lighting="studio",
                cache=False,
                supersampling=2,
            )
    finally:
        client.close_all()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--graph", required=True)
    parser.add_argument("--instance")
    parser.add_argument("--render", type=Path)
    parser.add_argument("--commit", action="store_true")
    parser.add_argument("--preview-only", action="store_true")
    asyncio.run(run(parser.parse_args()))
