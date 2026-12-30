#!/usr/bin/env python3
"""Say what differs between two versions of an agent. Usage: compare_versions.py <from.json> <to.json>"""
import json
import re
import sys

# Every version gets new ids and dates, so these always differ and mean nothing to a reader.
KEEP_IDS = {"integrationProviderId", "testIntegrationProviderId"}
SKIP = re.compile(r"(^id|Id|^createdAt|^updatedAt|Coordinate|^originalTool|^parentEdges|^linkOutputParam)$")


def steps(answer):
    graph = answer.get("graph") or answer
    return graph.get("id"), graph.get("nodes") or []


def name(node):
    return node.get("objective") or ("Entry" if node.get("isEntryNode") else node.get("id"))


def flatten(value, names, path=""):
    if isinstance(value, dict):
        out = {}
        for key, inner in value.items():
            if key == "childEdges":
                for edge in inner or []:
                    target = names.get(edge.get("targetAgentGraphNodeId"), "a removed step")
                    out[f"next: {target}"] = edge.get("condition") or edge.get("name") or "always"
            elif key == "linkOutputParam" and inner:
                out[f"{path}{key}"] = inner.get("paramName")
            elif key in KEEP_IDS or not SKIP.search(key):
                out.update(flatten(inner, names, f"{path}{key}."))
        return out
    if isinstance(value, list):
        out = {}
        for index, inner in enumerate(value):
            label = index
            if isinstance(inner, dict):
                label = inner.get("paramName") or inner.get("toolFunctionName") or index
            out.update(flatten(inner, names, f"{path}{label}."))
        return out
    return {} if value is None or value == "" else {path[:-1]: value}


def compare(before, after):
    (from_id, old), (to_id, new) = steps(before), steps(after)
    old_names, new_names = ({n.get("id"): name(n) for n in nodes} for nodes in (old, new))
    old_by, new_by = ({n.get("customId") or name(n): n for n in nodes} for nodes in (old, new))
    changed = []
    for key in [k for k in new_by if k in old_by]:
        was, now = flatten(old_by[key], old_names), flatten(new_by[key], new_names)
        fields = [{"field": f, "from": was.get(f), "to": now.get(f)}
                  for f in sorted(was.keys() | now.keys()) if was.get(f) != now.get(f)]
        if fields:
            changed.append({"step": name(new_by[key]), "fromNodeId": old_by[key].get("id"),
                            "toNodeId": new_by[key].get("id"), "fields": fields})
    return {"fromGraphId": from_id, "toGraphId": to_id,
            "added": [{"step": name(n), "nodeId": n.get("id")} for k, n in new_by.items() if k not in old_by],
            "removed": [{"step": name(n), "nodeId": n.get("id")} for k, n in old_by.items() if k not in new_by],
            "changed": changed, "same": len(old_by.keys() & new_by.keys()) - len(changed)}


if __name__ == "__main__":
    print(json.dumps(compare(*(json.load(open(path, encoding="utf-8")) for path in sys.argv[1:3])), ensure_ascii=False))
