"""Build the owned processing graph once. Subsequent updates only touch linked inputs."""

from ..core import require

INPUTS = ("region_id", "gap", "bevel", "height16", "dust_add", "dust_exclude")
OUTPUTS = (
    "region_id",
    "gap",
    "bevel",
    "height",
    "normal",
    "ao",
    "curvature",
    "convexity",
    "concavity",
    "dust_mask",
)
BUILTIN = "sbs::compositing::"
OUTPUT = "unique_filter_output"


class Graph:
    def __init__(self, client, path, name, size, template="empty"):
        self.client = client
        pkg = client.package(path)
        result = client.call(
            "workspace.create_graph",
            package_id=pkg["package_id"],
            expected_revision=pkg["revision"],
            name=name,
            template=template,
            output_size=size[0],
        )
        self.gid = result["graph_id"]
        self.revision = result["revision"]
        self.links = []
        if size[0] != size[1]:
            self.edit("workspace.set_graph_properties", default_parent_size=size)

    def edit(self, method, **fields):
        result = self.client.call(
            method, graph_id=self.gid, expected_revision=self.revision, **fields
        )
        self.revision = result["revision"]
        return result

    def node(self, kind, x, y, params=None, identifier=None):
        result = self.edit(
            "graph.create_node",
            type_uri=kind if "://" in kind else BUILTIN + kind,
            params=params or {},
            position=[x * 192, y * 192],
            annotations={"identifier": identifier} if identifier else {},
        )
        return result["node_id"]

    def bind(self, url, x, y):
        return self.edit("trim.bind", resource_url=url, position=[x * 192, y * 192])

    def link(self, src, dest, pin="input1", out=OUTPUT):
        self.links.append(
            {"from_node": src, "from_pin": out, "to_node": dest, "to_pin": pin}
        )

    def blend(self, x, y, source, background, mode):
        node = self.node("blend", x, y, {"blendingmode": mode})
        for (src, out), pin in zip((source, background), ("source", "destination")):
            self.link(src, node, pin, out)
        return node, OUTPUT

    def connect(self):
        self.edit("graph.connect_nodes", connections=self.links)


def build(client, project, folder, state):
    size = state["resolution"]
    graph = Graph(client, project, state["graph"], size)
    sources = {}
    for i, key in enumerate(INPUTS):
        pkg = client.package(project)
        resource = client.call(
            "workspace.import_resource",
            package_id=pkg["package_id"],
            expected_revision=pkg["revision"],
            file_path=str(folder / (state["graph"] + "_" + key + ".png")),
            kind="bitmap",
            embed_method="linked",
        )
        node = graph.bind(resource["resource_url"], 0, i * 1.5)
        sources[key] = (node["node_id"], OUTPUT)
    normal = graph.node(
        "normal",
        1.5,
        4,
        {
            "intensity": state["intensity"],
            "inversedy": state["normal_format"] == "OpenGL",
        },
    )
    graph.link(sources["height16"][0], normal)
    ao = graph.node("library://builtin/hbao_2.sbs#hbao", 1.5, 5)
    graph.link(sources["height16"][0], ao, "input")
    curvature = graph.node(
        "library://builtin/curvature_smooth_v2.sbs#curvature_smooth_v2", 3, 4
    )
    # The stock curvature graph expects a DirectX normal even when the exported
    # tangent map is OpenGL. Keep the curvature/dirt convention invariant.
    directx = normal
    if state["normal_format"] == "OpenGL":
        directx = graph.node(
            "normal", 1.5, 3, {"intensity": state["intensity"], "inversedy": False}
        )
        graph.link(sources["height16"][0], directx)
    graph.link(directx, curvature, "input")
    outputs = {k: sources[k] for k in INPUTS[:3]}
    outputs.update(
        height=sources["height16"], normal=(normal, OUTPUT), ao=(ao, "output")
    )
    outputs.update({k: (curvature, k) for k in OUTPUTS[6:9]})
    # Invert AO, accumulate creases and paint, subtract exclusion last.
    white = graph.node(
        "uniform", 2.5, 6, {"colorswitch": False, "outputcolor": [1.0, 1.0, 1.0, 1.0]}
    )
    inv = graph.blend(3.5, 6, outputs["ao"], (white, OUTPUT), 2)
    dust = graph.blend(4.5, 6, outputs["concavity"], inv, 1)
    dust = graph.blend(5.5, 6, sources["gap"], dust, 1)
    dust = graph.blend(6.5, 6, sources["dust_add"], dust, 1)
    outputs["dust_mask"] = graph.blend(7.5, 6, sources["dust_exclude"], dust, 2)
    state["sources"] = {key: {"node_id": pair[0]} for key, pair in sources.items()}
    state["outputs"] = {}
    for i, key in enumerate(OUTPUTS):
        node = graph.node("output", 9, i, identifier=key)
        state["outputs"][key] = {"node_id": node}
        src, pin = outputs[key]
        graph.link(src, node, "inputNodeOutput", pin)
    graph.connect()
    material = Graph(client, project, state["material"], size, "pbr_metallic_roughness")
    instance = material.bind("pkg:///" + state["graph"], -3, 2)
    require(
        set(OUTPUTS) <= set(instance["pins"]),
        f"Unexpected instance pins: {instance['pins']}",
    )
    state["instance_node"] = instance["node_id"]
    pins = {"normal": "normal", "height": "height", "ambientOcclusion": "ao"}
    for output in client.summary(material.gid)["outputs"]:
        key = output["identifier"]
        if key in pins:
            material.link(
                instance["node_id"], output["node_id"], "inputNodeOutput", pins[key]
            )
    material.connect()
    return graph.gid, material.gid
