"""knowledge-framework: one manifest per project -> generated graph + notebook.

Tools (toolset ``knowledge-framework``):
    kbf_projects, kbf_scan, kbf_graph, kbf_vault, kbf_query, kbf_check, kbf_plan, kbf_verify, kbf_sync

State lives next to this file: ``manifests/``, ``overlays/``, ``out/<project>/``.
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

_HERE = Path(__file__).resolve().parent


def _core():
    """Load kbf.py from the plugin directory (no package-relative import needed)."""
    spec = importlib.util.spec_from_file_location("kbf_core", _HERE / "kbf.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _home() -> Path:
    return Path(os.environ.get("KBF_HOME") or Path.home() / ".hermes" / "kbf")


def _manifest(name: str) -> Path:
    p = Path(name).expanduser()
    if p.exists():
        return p
    for cand in (_home() / "manifests" / f"{name}.json", _home() / "manifests" / name,
                 _HERE / "manifests" / f"{name}.json", _HERE / "manifests" / name):
        if cand.exists():
            return cand
    raise FileNotFoundError(f"no manifest {name!r} in {_HERE / 'manifests'}")


def _projects() -> list[str]:
    d = _home() / "manifests"
    return sorted(p.stem for p in d.glob("*.json")) if d.is_dir() else []


def kbf_projects(args: dict, **_):
    core = _core()
    base = core.MANIFESTS if os.path.isdir(core.MANIFESTS) else str(_HERE / "manifests")
    return json.dumps(core.projects(base), indent=1)


def kbf_scan(args: dict, **_):
    core = _core()
    mpath = _manifest(args.get("project") or args["manifest"])
    man = core.load_manifest(str(mpath))
    outdir = Path(core.outdir(man["project"]))
    data = core.scan(man, str(outdir))
    md = core.render_graph(data, str(outdir), man.get("title"))
    html = core.render_html(data, str(outdir), man.get("title"))
    return json.dumps({
        "project": data["project"], "units": len(data["units"]), "nodes": len(data["nodes"]),
        "edges": data["internal_edges"], "cycles": data["cycles"],
        "cross_unit_edges": len(data["cross_unit_edges"]),
        "graph_md": str(md), "graph_html": str(html), "deps_json": str(outdir / "deps.json"),
    }, indent=1)


def kbf_graph(args: dict, **_):
    core = _core()
    mpath = _manifest(args.get("project") or args["manifest"])
    man = core.load_manifest(str(mpath))
    outdir = Path(core.outdir(man["project"]))
    deps = outdir / "deps.json"
    if not deps.exists() or args.get("rescan"):
        return kbf_scan(args)
    data = json.loads(deps.read_text())
    html = core.render_html(data, str(outdir), man.get("title"))
    return json.dumps({"project": data["project"], "nodes": len(data["nodes"]),
                       "links": data["internal_edges"], "graph_html": str(html)}, indent=1)


def kbf_vault(args: dict, **_):
    core = _core()
    man = core.load_manifest(str(_manifest(args.get("project") or args["manifest"])))
    outdir = Path(core.outdir(man["project"]))
    deps = Path(outdir) / "deps.json"
    data = json.loads(deps.read_text()) if deps.exists() else core.scan(man, str(outdir))
    v = core.build_vault(data, str(outdir), man.get("title"))
    checked, broken = core.linkcheck(v)
    return json.dumps({"vault": str(v), "notes": len(data["nodes"]), "wikilinks": checked,
                       "broken": broken}, indent=1)


def kbf_query(args: dict, **_):
    core = _core()
    man = core.load_manifest(str(_manifest(args.get("project") or args["manifest"])))
    outdir = core.outdir(man["project"])
    if not (Path(outdir) / "vault" / "index.json").exists():
        core.build_vault(core.scan(man, outdir), outdir, man.get("title"))
    return json.dumps(core.query(outdir, args.get("op") or "stats", node=args.get("node"),
                                 target=args.get("target"), depth=args.get("depth") or 1,
                                 unit=args.get("unit")), indent=1)


def kbf_check(args: dict, **_):
    core = _core()
    man = core.load_manifest(str(_manifest(args.get("project") or args["manifest"])))
    return json.dumps(core.check(core.outdir(man["project"])), indent=1)


def kbf_plan(args: dict, **_):
    core = _core()
    mpath = _manifest(args.get("project") or args["manifest"])
    man = core.load_manifest(str(mpath))
    outdir = Path(core.outdir(man["project"]))
    data, items = core.plan(man, str(outdir))
    return json.dumps({
        "project": data["project"], "notebook": data["notebook"],
        "sources": [{"tier": i["tier"], "display": i["display"], "words": i["words"],
                     "path": i["path"]} for i in items],
        "total_words": data["total_words"], "budget": data["budget"], "problems": data["problems"],
    }, indent=1)


def kbf_verify(args: dict, **_):
    core = _core()
    man = core.load_manifest(str(_manifest(args.get("project") or args["manifest"])))
    outdir = Path(core.outdir(man["project"]))
    core.plan(man, str(outdir))
    core.bundle(man, str(outdir), core.plan(man, str(outdir))[1])
    try:
        return json.dumps(core.verify(str(outdir / "bundle")), indent=1)
    except Exception as e:  # token host missing, network, ...
        return json.dumps({"error": f"{type(e).__name__}: {e}",
                           "hint": "verify needs the Google token host (macOS) and a notebook id"})


def kbf_sync(args: dict, **_):
    if not args.get("confirm"):
        return json.dumps({"refused": True,
                           "reason": "kbf_sync uploads to a notebook; call again with confirm=true after explicit approval"})
    core = _core()
    man = core.load_manifest(str(_manifest(args.get("project") or args["manifest"])))
    outdir = Path(core.outdir(man["project"]))
    _, items = core.plan(man, str(outdir))
    core.bundle(man, str(outdir), items)
    try:
        rows = core.sync(str(outdir / "bundle"), apply=True)
        return json.dumps({"rows": rows}, indent=1)
    except Exception as e:
        return json.dumps({"error": f"{type(e).__name__}: {e}"})


_SCHEMAS = {
    "kbf_projects": ("Registry view across every project manifest: nodes, edges, cycles, backend, unresolved, check status.",
                     {}, []),
    "kbf_scan": ("Build the dependency graph for a project manifest (writes DEPENDENCY_GRAPH.md, deps.json, graph.html).",
                 {"project": {"type": "string", "description": "manifest name, e.g. nacfson_pipeline (or a path)"}},
                 []),
    "kbf_graph": ("Render the interactive Obsidian-style graph.html for a project (rescans if no deps.json).",
                  {"project": {"type": "string"}, "rescan": {"type": "boolean"}},
                  ["project"]),
    "kbf_vault": ("Build the Obsidian-compatible vault (one note per node, wikilinks as edges) + index.json.",
                  {"project": {"type": "string"}}, ["project"]),
    "kbf_query": ("Standardised graph read: stats|node|neighbors|backlinks|impact|path|hubs|cycles|orphans|unit|external.",
                  {"project": {"type": "string"}, "op": {"type": "string"}, "node": {"type": "string"},
                   "target": {"type": "string"}, "depth": {"type": "integer"}, "unit": {"type": "string"}},
                  ["project", "op"]),
    "kbf_check": ("Verify schema v1 invariants: link integrity, note/node parity, backlinks, cycles partition.",
                  {"project": {"type": "string"}}, ["project"]),
    "kbf_plan": ("Resolve a project's source list, tiers, word counts and budget problems. No network.",
                 {"project": {"type": "string"}}, ["project"]),
    "kbf_verify": ("Compare the notebook against the plan: missing / not-ACTIVE / unplanned sources.",
                   {"project": {"type": "string"}}, ["project"]),
    "kbf_sync": ("Upload missing sources into the project notebook (write; requires confirm=true).",
                 {"project": {"type": "string"}, "confirm": {"type": "boolean"}}, ["project", "confirm"]),
}


def register(ctx) -> None:
    for name, (desc, props, required) in _SCHEMAS.items():
        schema = {"name": name, "description": desc,
                  "parameters": {"type": "object", "properties": props,
                                 **({"required": required} if required else {})}}
        ctx.register_tool(name=name, toolset="knowledge-framework", schema=schema,
                          handler=globals()[name], description=desc, emoji="\U0001F5FA")
    skills = _HERE / "skills"
    for child in sorted(skills.iterdir()) if skills.is_dir() else []:
        skill_md = child / "SKILL.md"
        if child.is_dir() and skill_md.exists():
            ctx.register_skill(child.name, skill_md)
