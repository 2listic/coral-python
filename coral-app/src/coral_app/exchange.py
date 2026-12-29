"""One Coral v1 request per process. Persist terminal snapshots for status."""

import json
import os
import re
import sys
import tempfile
from contextlib import redirect_stdout
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from . import PRIMITIVES_MAP, build_class_map, build_function_map
from .executor import WorkflowExecutor
from .registry import generate_registry


def describe(plugins):
    native = generate_registry(
        build_function_map(include=plugins), list(PRIMITIVES_MAP), build_class_map(include=plugins)
    )
    nodes = {}
    for key, definition in native.items():
        node = {k: v for k, v in definition.items() if k not in ("type", "arguments")}
        for side in ("inputs", "outputs"):
            ports = {}
            for i in definition[side]:
                arg = definition["arguments"][i]
                ports[arg["port_id"]] = {
                    k: arg[k]
                    for k in ("name", "type", "min_connections", "max_connections")
                    if k in arg
                }
            node[side] = ports
        if key in PRIMITIVES_MAP:
            node["inputs"]["value"] = {
                "name": "value",
                "type": key,
                "configuration_path": ["value"],
            }
        nodes[key] = node
    data = json.dumps(
        nodes, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    nodes["__backend"] = {
        "id": "coral-python",
        "version": "1",
        "type_matching": "coral-python",
        "plugins": [{"id": name} for name in plugins],
        "operations": ["describe", "validate", "submit", "status"],
        "configuration_digest": "",
        "registry_digest": "sha256:" + sha256(data.encode()).hexdigest(),
    }
    return nodes


def lower(saved, registry):
    graph = saved["workflow"]
    if saved.get("version") != 1 or saved.get("required_features"):
        raise ValueError("Expected a supported v1 workflow")
    signatures = saved["registries"][saved["registry"]]
    nodes, edges, ids = {}, {}, {}
    for key, item in graph["nodes"].items():
        identity = item.get("id", key)
        if item["kind"] != "registered" or identity in ids or item["type"] not in signatures:
            raise ValueError(f"Invalid registered node {identity}")
        if item.get("run_when") or item.get("instance_ports"):
            raise ValueError("Conditional nodes and dynamic ports are unavailable")
        ids[identity] = key
        nodes[key] = {**item, "qualified_id": key}
        if item["type"] not in registry:
            raise ValueError(f"Unknown type {item['type']}")
        if item["type"] in PRIMITIVES_MAP:
            literal = item.get("configuration", {}).get("value", item.get("value"))
            if literal is not None:
                nodes[key]["value"] = literal if isinstance(literal, str) else json.dumps(literal)
            nodes[key].pop("configuration", None)
    providers = {}
    for key, edge in graph["edges"].items():
        target = ids[edge["target"]["node"]]
        source = ids[edge["source"]["node"]]
        if nodes[target]["type"] in PRIMITIVES_MAP:
            if (
                target in providers
                or nodes[target]["type"] != nodes[source]["type"]
                or edge["target"]["port"] != "value"
                or edge["source"]["port"] != "result"
            ):
                raise ValueError(f"Invalid primitive input in edge {key}")
            providers[target] = source
            continue
        record = {}
        for direction, side, index in (
            ("source", "outputs", "source_output"),
            ("target", "inputs", "target_input"),
        ):
            endpoint = edge[direction]
            node = ids[endpoint["node"]]
            ports = registry[nodes[node]["type"]][side]
            record[direction] = node
            record[index] = list(ports).index(endpoint["port"])
        edges[str(len(edges))] = record
    for target, source in providers.items():
        seen = {target}
        while source in providers:
            if source in seen:
                raise ValueError("Cyclic primitive inputs")
            seen.add(source)
            source = providers[source]
        nodes[target]["value"] = nodes[source]["value"]
    return {"workflow": {"nodes": nodes, "edges": edges}}


def dispatch(request, plugins):
    if request["version"] != 1:
        raise ValueError("Expected version 1")
    operation = request["operation"]
    store = (
        Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "coral-python/runs"
    )
    if operation == "status":
        run_id = request["run_id"]
        if not re.fullmatch(r"run-[0-9a-f]{32}", run_id):
            raise ValueError("Invalid run ID")
        return json.loads((store / run_id / "state.json").read_text())
    registry = describe(plugins)
    if operation == "describe":
        return registry
    if operation not in {"submit", "validate"}:
        raise ValueError("Unsupported operation")
    if (
        request["configuration_digest"]
        or request["registry_digest"] != registry["__backend"]["registry_digest"]
    ):
        raise ValueError("Refresh the active registry")
    network = lower(request["network"], registry)
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "network.json"
        path.write_text(json.dumps(network))
        executor = WorkflowExecutor(str(path), plugins=plugins)
    if operation == "validate":
        return {"valid": True, "nodes": {}}
    run_id = "run-" + uuid4().hex
    directory = store / run_id
    directory.mkdir(mode=0o700, parents=True)
    state = {"run_id": run_id, "revision": 1, "state": "succeeded", "nodes": {}}
    try:
        executor.execute()
        for key, node in network["workflow"]["nodes"].items():
            state["nodes"][key] = {
                "qualified_id": key,
                "node_path": [node.get("id", key)],
                "state": "succeeded",
            }
    except Exception as exc:
        state.update(
            state="failed",
            error={"code": "execution_error", "message": str(exc) or type(exc).__name__},
        )
    (directory / "state.json").write_text(json.dumps(state))
    return state


def exchange(plugins):
    response = {"version": 1}
    with redirect_stdout(sys.stderr):
        try:
            request = json.load(sys.stdin)
            response["operation"] = request["operation"]
            response["result"] = dispatch(request, plugins)
        except Exception as exc:
            response["error"] = {
                "code": "invalid_request",
                "message": str(exc) or type(exc).__name__,
            }
    print(json.dumps(response, allow_nan=False))
