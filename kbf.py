#!/usr/bin/env python3
"""kbf - Knowledge Framework builder.

Repeatedly turns a repository into a NotebookLM knowledge base:
    scan   -> generated dependency facts (never hand-written)
    plan   -> source manifest resolved against tier + size budget
    sync   -> idempotent upload of the plan into a notebook
    verify -> notebook state vs plan, drift report

Runs on python3 stdlib only (PyYAML optional, JSON manifests preferred).
scan/plan work anywhere; sync/verify need the Google token host.
"""
import argparse, glob, json, os, re, sys, subprocess, urllib.request, urllib.error
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import adapters  # noqa: E402  (language resolution backends, same directory)

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build",
             ".next", "target", ".terraform", ".mypy_cache", ".pytest_cache", "vendor"}
CODE_EXT = {".go", ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".rs", ".java", ".kt", ".rb"}
DOC_EXT = {".md", ".markdown", ".rst", ".txt"}
API = "https://notebook.googleapis.com/v1"


def load_manifest(path):
    with open(path) as f:
        if path.endswith((".yaml", ".yml")):
            import yaml
            return yaml.safe_load(f)
        return json.load(f)


def walk(root, pred=None):
    for dp, dn, fn in os.walk(root):
        dn[:] = [d for d in dn if d not in SKIP_DIRS and not d.startswith(".git")]
        for f in sorted(fn):
            p = os.path.join(dp, f)
            if pred is None or pred(p):
                yield p


# ---------------------------------------------------------------- unit discovery
def discover_units(root):
    """A unit is a deployable/compilable island: go module, js package, python project."""
    units = []
    for p in walk(root):
        b = os.path.basename(p)
        if b == "go.mod":
            mod = re.search(r"^module\s+(\S+)", open(p, encoding="utf-8", errors="replace").read(), re.M)
            units.append({"kind": "go", "dir": os.path.dirname(p), "name": mod.group(1) if mod else os.path.dirname(p)})
        elif b == "package.json":
            try:
                name = json.load(open(p)).get("name") or os.path.basename(os.path.dirname(p))
            except Exception:
                name = os.path.basename(os.path.dirname(p))
            units.append({"kind": "js", "dir": os.path.dirname(p), "name": name})
        elif b in ("pyproject.toml", "setup.py"):
            units.append({"kind": "py", "dir": os.path.dirname(p), "name": os.path.basename(os.path.dirname(p)) or "root"})
    if not units:  # fallback: top-level directories that contain code
        for d in sorted(os.listdir(root)):
            full = os.path.join(root, d)
            if os.path.isdir(full) and d not in SKIP_DIRS:
                units.append({"kind": "dir", "dir": full, "name": d})
    units.sort(key=lambda u: -len(u["dir"]))
    return units


def unit_of(units, path):
    for u in units:
        if path == u["dir"] or path.startswith(u["dir"] + os.sep):
            return u
    return None


GRAN = {"mode": "package"}


def node_of(units, path):
    """Graph node: go -> package dir per module; others -> dir, or file when granularity=file."""
    u = unit_of(units, path)
    if u and GRAN["mode"] == "file" and u["kind"] != "go":
        rel = os.path.relpath(path, u["dir"]).replace(os.sep, "/")
        return f"{u['name']}/{rel}"
    if not u:
        return None
    if u["kind"] == "go":
        rel = os.path.relpath(os.path.dirname(path), u["dir"]).replace(os.sep, "/")
        return u["name"] if rel == "." else f"{u['name']}/{rel}"
    rel = os.path.relpath(os.path.dirname(path), u["dir"]).replace(os.sep, "/")
    return u["name"] if rel == "." else f"{u['name']}/{rel}"


# ---------------------------------------------------------------- import parsing
GO_IMPORT = re.compile(r'^import\s+(?:\w+\s+)?"([^"]+)"', re.M)
GO_BLOCK = re.compile(r"import\s*\(([^)]*)\)", re.S)
PY_FROM = re.compile(r"^\s*from\s+(\.*)([\w.]*)\s+import\s+", re.M)
PY_IMP = re.compile(r"^\s*import\s+([\w.]+)", re.M)
JS_FROM = re.compile(r"""(?:from\s+|require\(\s*)['"]([^'"]+)['"]""")


def parse_go(path):
    src = open(path, encoding="utf-8", errors="replace").read()
    out = []
    for b in GO_BLOCK.findall(src):
        out += re.findall(r'"([^"]+)"', b)
    out += GO_IMPORT.findall(src)
    return out


def parse_py(path):
    src = open(path, encoding="utf-8", errors="replace").read()
    return [(d, m) for d, m in PY_FROM.findall(src)] + [("", m) for m in PY_IMP.findall(src)]


def parse_js(path):
    src = open(path, encoding="utf-8", errors="replace").read()
    return JS_FROM.findall(src)


def is_stdlib_py(m):
    return m.split(".")[0] in sys.stdlib_module_names


def external_of(spec, lang, root):
    if lang == "go":
        top = spec.split("/")[0]
        return None if "." not in top else spec
    if lang == "py":
        return None if is_stdlib_py(spec) else spec.split(".")[0]
    if lang in ("js", "ts", "tsx"):
        return spec if not spec.startswith(".") else None
    return spec


# ---------------------------------------------------------------- scanning
def scan(manifest, outdir):
    root = os.path.expanduser(manifest["repo"])
    GRAN["mode"] = manifest.get("granularity", "package")
    backend_pref = manifest.get("backend", "auto")
    units = discover_units(root)
    nodes = defaultdict(lambda: {"files": 0, "tests": 0, "internal": set(), "external": set(), "unit": ""})
    files = [p for p in walk(root, lambda p: os.path.splitext(p)[1] in CODE_EXT and not p.endswith(".d.ts"))]
    resolution = {"requested": backend_pref, "used": {}, "errors": [], "unresolved": {},
                  "edges": {}, "external": {}}

    def note(lang, key, target):
        resolution.setdefault(key, {}).setdefault(lang, [])
        if target not in resolution[key][lang]:
            resolution[key][lang].append(target)

    # ---- level 1: Go, via the compiler's own resolver
    go_native = {}
    if backend_pref in ("auto", "native"):
        for u in units:
            if u["kind"] != "go":
                continue
            r = adapters.go_packages(u["dir"], u["name"])
            if r["ok"]:
                go_native[u["name"]] = r["packages"]
                resolution["used"].setdefault("go", "native")
            else:
                resolution["errors"].append(f"go native {u['name']}: {r['error']}")
                resolution["used"].setdefault("go", "regex")
    for modname, packages in go_native.items():
        for pkg, info in packages.items():
            rec = nodes[pkg]
            rec["unit"] = modname
            for f in os.listdir(info["dir"]):
                if not f.endswith(".go"):
                    continue
                if f.endswith("_test.go"):
                    rec["tests"] += 1
                else:
                    rec["files"] += 1
            for im in info["imports"]:
                if im != pkg:
                    rec["internal"].add(im)
            rec["external"].update(info["external"])

    lang_files = Counter()
    for p in files:
        e = os.path.splitext(p)[1]
        lang_files["go" if e == ".go" else "py" if e == ".py" else "js"] += 1

    # ---- ladder: native > tree-sitter > regex, decided per language
    ts_specs, ts_err = ({}, "")
    if backend_pref != "regex":
        ts_specs, ts_err = adapters.ts_batch(files)
        if ts_err:
            resolution["errors"].append(f"tree-sitter: {ts_err}")
    lang_of = {".go": "go", ".py": "py", ".ts": "js", ".tsx": "js", ".js": "js",
               ".mjs": "js", ".cjs": "js", ".jsx": "js"}
    lang_backend = {}
    for ext, lang in lang_of.items():
        if backend_pref == "regex":
            lang_backend[lang] = "regex"
        elif backend_pref == "tree-sitter":
            lang_backend[lang] = "tree-sitter" if ts_specs else "regex"
        else:  # auto | native
            if lang == "go":
                lang_backend[lang] = "native" if go_native else ("tree-sitter" if ts_specs else "regex")
            elif lang == "py":
                lang_backend[lang] = "native" if backend_pref != "tree-sitter" else "tree-sitter"
            else:
                lang_backend[lang] = "tree-sitter" if ts_specs else "regex"

    # ---- JS alias rules (tsconfig paths) resolve `@/x` that would otherwise look external
    alias_cache = {}
    if backend_pref in ("auto", "native"):
        for u in units:
            if u["kind"] != "js":
                continue
            rules, err = adapters.ts_aliases(u["dir"])
            alias_cache[u["name"]] = rules
            if rules:
                resolution["used"].setdefault("js", "native (tsconfig paths)")
            if err:
                resolution["errors"].append(f"tsconfig {u['name']}: {err}")

    for path in files:
        ext = os.path.splitext(path)[1]
        u = unit_of(units, path)
        if ext == ".go" and lang_backend.get("go") == "native" and u and u["name"] in go_native:
            continue  # already resolved by go list
        n = node_of(units, path)
        if not n:
            continue
        rec = nodes[n]
        rec["unit"] = u["name"] if u else ""
        is_test = ("_test." in os.path.basename(path) or "/test" in path or os.path.basename(path).startswith("test_"))
        rec["tests" if is_test else "files"] += 1
        if is_test and not manifest.get("include_test_edges"):
            continue

        # ---- level 1: Python, ast + repo-tree resolution
        if ext == ".py" and lang_backend.get("py") == "native":
            r = adapters.py_imports(path, root)
            if r["ok"]:
                resolution["used"].setdefault("py", "native (ast)")
                for d in r["internal"]:
                    tgt = node_of(units, d.rstrip("/"))
                    if tgt and tgt != n:
                        rec["internal"].add(tgt)
                    elif not tgt:
                        note("py", "unresolved", f"{os.path.relpath(d, root)} <- {os.path.relpath(path, root)}")
                rec["external"].update(r["external"])
                continue
            resolution["errors"].append(f"py {os.path.relpath(path, root)}: {r['error']}")
            resolution["used"].setdefault("py", "regex")

        lang = lang_of.get(ext, "js")
        try:
            if lang_backend.get(lang) == "tree-sitter" and ts_specs.get(path) is not None:
                specs = ts_specs[path]
                resolution["used"][lang] = "tree-sitter"
            elif ext == ".go":
                specs = parse_go(path)
            elif ext == ".py":
                specs = parse_py(path)
            else:
                specs = parse_js(path)
        except Exception:
            continue
        for spec in specs:
            if lang == "py":
                dots, mod = spec
                if dots:
                    base = os.path.dirname(path)
                    for _ in range(len(dots) - 1):
                        base = os.path.dirname(base)
                    target = os.path.join(base, mod.replace(".", os.sep)) if mod else base
                    tgt_node = node_of(units, target) if os.path.exists(target) else n
                    if tgt_node and tgt_node != n:
                        rec["internal"].add(tgt_node)
                    continue
                spec = mod
            if lang == "go":
                hit = next((x for x in units if x["kind"] == "go" and spec.startswith(x["name"])), None)
                if hit:
                    rel = spec[len(hit["name"]):].lstrip("/")
                    tgt = hit["name"] if not rel else f"{hit['name']}/{rel}"
                    if tgt != n:
                        rec["internal"].add(tgt)
                    continue
            elif lang == "js":
                if spec.startswith("."):
                    base = os.path.normpath(os.path.join(os.path.dirname(path), spec))
                    cand = base
                    if os.path.isdir(cand):
                        cand = next((os.path.join(cand, i) for i in ("index.ts", "index.tsx", "index.js")
                                     if os.path.exists(os.path.join(cand, i))), cand)
                    elif not os.path.exists(cand) and os.path.exists(cand + ".ts"):
                        cand += ".ts"
                    tgt_node = node_of(units, cand) if os.path.exists(cand) else None
                    if tgt_node and tgt_node != n:
                        rec["internal"].add(tgt_node)
                    elif not os.path.exists(cand):
                        note("js", "unresolved", f"{spec} <- {os.path.relpath(path, root)}")
                    continue
                alias = adapters.apply_ts_alias(spec, alias_cache.get(u["name"] if u else "", {}))
                if alias:
                    cand = alias
                    for c in (cand, cand + ".ts", cand + ".tsx", cand + ".js",
                              os.path.join(cand, "index.ts"), os.path.join(cand, "index.tsx")):
                        if os.path.isfile(c):
                            cand = c
                            break
                    tgt_node = node_of(units, cand) if os.path.exists(cand) else None
                    if tgt_node and tgt_node != n:
                        rec["internal"].add(tgt_node)
                    else:
                        note("js", "unresolved", f"{spec} <- {os.path.relpath(path, root)}")
                    continue
            if lang == "py" and not is_stdlib_py(spec):
                top = spec.split(".")[0]
                cand = os.path.join(root, top)
                if os.path.isdir(cand) and os.path.exists(os.path.join(cand, "__init__.py")):
                    tgt_node = node_of(units, cand)
                    if tgt_node and tgt_node != n:
                        rec["internal"].add(tgt_node)
                    continue
                if os.path.isdir(cand) or os.path.isfile(os.path.join(root, top + ".py")):
                    note("py", "unresolved", f"{spec} <- {os.path.relpath(path, root)}")
            e = external_of(spec, lang, root)
            if e:
                rec["external"].add(e)
    # drop resolution-only phantom nodes (directories that no file actually lives in)
    nodes = {k: v for k, v in nodes.items() if v["files"] or v["tests"]}
    # cycles (Tarjan SCC; a 2-cycle from a type-only import is still an edge)
    graph = {k: sorted(v["internal"]) for k, v in nodes.items()}
    index, low, on, stack, sccs, counter = {}, {}, set(), [], [], [0]
    sys.setrecursionlimit(10000)

    def strong(v):
        index[v] = low[v] = counter[0]; counter[0] += 1
        stack.append(v); on.add(v)
        for w in graph.get(v, []):
            if w not in graph:
                continue
            if w not in index:
                strong(w); low[v] = min(low[v], low[w])
            elif w in on:
                low[v] = min(low[v], index[w])
        if low[v] == index[v]:
            comp = []
            while True:
                w = stack.pop(); on.discard(w); comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                sccs.append(sorted(comp))

    for v in list(graph):
        if v not in index:
            strong(v)
    cycles = sccs
    fanin = Counter()
    for u, vs in graph.items():
        for v in vs:
            fanin[v] += 1
    # cross-unit edges
    cross = [(u, v) for u, vs in graph.items() for v in vs
             if nodes[u]["unit"] and nodes[v]["unit"] and nodes[u]["unit"] != nodes[v]["unit"]]
    data = {
        "project": manifest["project"], "repo": root, "generated": manifest.get("date", ""),
        "units": [{"kind": u["kind"], "name": u["name"], "dir": os.path.relpath(u["dir"], root)} for u in units],
        "nodes": {k: {"unit": v["unit"], "files": v["files"], "tests": v["tests"],
                      "internal": sorted(v["internal"]), "external": sorted(v["external"])} for k, v in sorted(nodes.items())},
        "fanin": dict(fanin.most_common()), "cycles": cycles, "cross_unit_edges": cross,
        "files_scanned": len(files),
        "internal_edges": sum(len(v["internal"]) for v in nodes.values()),
        "resolution": {
            "requested": resolution["requested"],
            "ladder": {k: v for k, v in lang_backend.items() if k in lang_files},
            "used": {**{lang: "regex" for lang in lang_files},
                     **resolution["used"]},
            "files": dict(lang_files),
            "errors": resolution["errors"],
            "unresolved": {k: v for k, v in resolution.get("unresolved", {}).items() if v},
            "unresolved_count": sum(len(v) for v in resolution.get("unresolved", {}).values()),
        },
    }
    os.makedirs(outdir, exist_ok=True)
    json.dump(data, open(os.path.join(outdir, "deps.json"), "w"), indent=1)
    return data


def render_graph(data, outdir, title=None):
    L = []
    A = L.append
    A(f"# {title or data['project']} — Dependency Graph (generated)\n")
    A("Generated by `kbf scan`. Every edge below came from parsed imports; hand-editing this file is a defect.\n")
    A("## Corpus\n")
    A("| Metric | Value |\n| :--- | ---: |")
    A(f"| Units (module/package islands) | {len(data['units'])} |")
    A(f"| Graph nodes | {len(data['nodes'])} |")
    A(f"| Code files scanned | {data['files_scanned']} |")
    A(f"| Internal edges | {data['internal_edges']} |")
    A(f"| Cross-unit edges | {len(data['cross_unit_edges'])} |")
    A(f"| Import cycles | {len(data['cycles'])} |\n")
    A("## Units\n")
    A("| Unit | Kind | Directory | Nodes | Files |\n| :--- | :--- | :--- | ---: | ---: |")
    agg = defaultdict(lambda: [0, 0])
    for k, v in data["nodes"].items():
        agg[v["unit"]][0] += 1
        agg[v["unit"]][1] += v["files"] + v["tests"]
    for u in data["units"]:
        a = agg.get(u["name"], [0, 0])
        A(f"| `{u['name']}` | {u['kind']} | `{u['dir']}` | {a[0]} | {a[1]} |")
    A("")
    if data["cross_unit_edges"]:
        A("## Cross-unit edges (the coupling to watch)\n")
        for u, v in data["cross_unit_edges"][:40]:
            A(f"- `{u}` → `{v}`")
        A("")
    else:
        A("## Cross-unit edges\n\nNone. Units are compile-time islands; all coupling is runtime + contract.\n")
    if data.get("cycles"):
        A("## Import cycles\n")
        for c in data["cycles"]:
            A("- " + " ↔ ".join(f"`{x}`" for x in c))
        A("\nType-only imports count as edges; break the cycle with an interface, not a re-export.\n")
    else:
        A("## Import cycles\n\nNone.\n")
    A("## Graph\n")
    A("```mermaid")
    A("flowchart TD")
    ids = {k: f"n{i}" for i, k in enumerate(data["nodes"])}
    limit = int(data.get("mermaid_limit", 60))
    for k, nid in list(ids.items())[:limit]:
        label = k.replace('"', "")
        A(f'  {nid}["{label}"]')
    shown = set(list(ids)[:limit])
    for k, v in data["nodes"].items():
        if k not in shown:
            continue
        for t in v["internal"]:
            if t in ids and t in shown:
                A(f"  {ids[k]} --> {ids[t]}")
    A("```")
    if len(ids) > limit:
        A(f"\n_Graph truncated to {limit} nodes; see `deps.json` for the full edge list._\n")
    A("## Appendix — packages with third-party imports\n")
    ext = [(k, v["external"]) for k, v in data["nodes"].items() if v["external"]]
    if not ext:
        A("None: every parsed import resolves inside the repository or the standard library.\n")
    else:
        A("| Node | Third-party imports |\n| :--- | :--- |")
        for k, es in ext[:60]:
            A(f"| `{k}` | {', '.join(f'`{e}`' for e in es[:6])}{' …' if len(es) > 6 else ''} |")
        A("")
    path = os.path.join(outdir, "DEPENDENCY_GRAPH.md")
    open(path, "w").write("\n".join(L))
    return path


SCHEMA_VERSION = "1"
PALETTE = [0x58A6FF, 0x3FB950, 0xD29922, 0xBC8CFF, 0xF778BA, 0x39C5CF, 0xFF7B72, 0xA5D6FF,
           0x7EE787, 0xFFA657, 0x8B949E, 0xFFDF5D]


def slug(node_id):
    """Stable, filename-safe, collision-free note name: a/b/c -> a.b.c"""
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", node_id.replace("/", "."))


def unit_slug(unit):
    return "unit." + slug(unit)


def _frontmatter(kv):
    out = ["---"]
    for k, v in kv.items():
        if isinstance(v, list):
            out.append(f"{k}: [{', '.join(str(x) for x in v)}]")
        elif isinstance(v, bool):
            out.append(f"{k}: {'true' if v else 'false'}")
        else:
            out.append(f"{k}: {v}")
    out.append("---")
    return "\n".join(out)


def build_vault(data, outdir, title=None):
    """Obsidian-compatible vault: one note per graph node, wikilinks as typed edges.

    Layout: vault/nodes/<slug>.md, vault/units/<unit>.md, vault/cycles/<n>.md,
            vault/{index.json,backlinks.json,README.md}, vault/.obsidian/graph.json
    The markdown is the human surface; index.json is the machine contract (SCHEMA.md).
    """
    import shutil
    vdir = os.path.join(outdir, "vault")
    if os.path.isdir(vdir):
        shutil.rmtree(vdir)
    for sub in ("nodes", "units", "cycles"):
        os.makedirs(os.path.join(vdir, sub), exist_ok=True)

    nodes = data["nodes"]
    scc_of = {}
    for i, comp in enumerate(data.get("cycles", [])):
        for n in comp:
            scc_of[n] = i
    imported_by = defaultdict(set)
    for k, v in nodes.items():
        for t in v["internal"]:
            if t in nodes:
                imported_by[t].add(k)

    unit_set = {unit_slug(u) for u in {v["unit"] for v in nodes.values() if v["unit"]}}
    index_nodes, edges = [], []
    for k, v in sorted(nodes.items()):
        s = slug(k)
        if s in unit_set:
            s = "node." + s
        out_links = sorted({slug(t) for t in v["internal"] if t in nodes})
        in_links = sorted({slug(t) for t in imported_by.get(k, set())})
        index_nodes.append({
            "id": k, "slug": s, "unit": v["unit"],
            "files": v["files"], "tests": v["tests"],
            "fanin": data["fanin"].get(k, 0),
            "imports": sorted(v["internal"]), "imported_by": sorted(imported_by.get(k, set())),
            "external": v["external"], "cycle": k in scc_of,
        })
        for t in v["internal"]:
            if t in nodes:
                edges.append({"source": k, "target": t, "kind": "imports",
                              "cycle": k in scc_of and scc_of[k] == scc_of.get(t)})
        body = [_frontmatter({
            "id": k, "slug": s, "type": "code-node", "unit": v["unit"],
            "files": v["files"], "tests": v["tests"],
            "fanin": data["fanin"].get(k, 0),
            "in_cycle": k in scc_of,
            "external": v["external"],
            "schema_version": SCHEMA_VERSION,
        }), "", f"# {k}", "",
            f"`{v['unit']}` · {v['files']} source file(s), {v['tests']} test file(s) · "
            f"imported by {data['fanin'].get(k, 0)}"]
        if k in scc_of:
            body.append(f"\n> [!warning] Import cycle\n> Part of cycle #{scc_of[k] + 1} — "
                        f"see [[cycle-{scc_of[k] + 1}]].")
        body += ["", "## Imports", ""]
        body += [f"- [[{x}]]" for x in out_links] or ["- _none_"]
        body += ["", "## Imported by", ""]
        body += [f"- [[{x}]]" for x in in_links] or ["- _none_"]
        if v["external"]:
            body += ["", "## External packages", ""] + [f"- `{e}`" for e in v["external"]]
        body += ["", f"Up: [[{unit_slug(v['unit'])}]] · [[README]]"]
        open(os.path.join(vdir, "nodes", s + ".md"), "w", encoding="utf-8").write("\n".join(body) + "\n")

    for unit in sorted({v["unit"] for v in nodes.values() if v["unit"]}):
        members = sorted(k for k, v in nodes.items() if v["unit"] == unit)
        body = [_frontmatter({"id": unit, "type": "unit", "members": len(members),
                              "schema_version": SCHEMA_VERSION}), "", f"# {unit}", "",
                f"{len(members)} node(s), {sum(len(nodes[m]['internal']) for m in members)} outgoing import edge(s).",
                "", "## Nodes", ""]
        body += [f"- [[{slug(m)}]]" for m in members]
        body += ["", "Up: [[README]]"]
        open(os.path.join(vdir, "units", unit_slug(unit) + ".md"), "w", encoding="utf-8").write("\n".join(body) + "\n")

    for i, comp in enumerate(data.get("cycles", [])):
        body = [_frontmatter({"type": "cycle", "index": i + 1, "nodes": len(comp),
                              "schema_version": SCHEMA_VERSION}), "", f"# Import cycle {i + 1}", "",
                "Each node below reaches the others by imports. Break it with an interface, not a re-export.",
                "", "## Members", ""] + [f"- [[{slug(c)}]]" for c in sorted(comp)]
        open(os.path.join(vdir, "cycles", f"cycle-{i + 1}.md"), "w", encoding="utf-8").write("\n".join(body) + "\n")

    index = {"schema_version": SCHEMA_VERSION, "project": data["project"],
             "generated_by": "kbf scan", "nodes": index_nodes, "edges": edges,
             "cycles": [sorted(c) for c in data.get("cycles", [])],
             "units": sorted({n["unit"] for n in index_nodes if n["unit"]})}
    json.dump(index, open(os.path.join(vdir, "index.json"), "w"), indent=1)
    backlinks = {n["id"]: n["imported_by"] for n in index_nodes if n["imported_by"]}
    json.dump({"schema_version": SCHEMA_VERSION, "project": data["project"], "backlinks": backlinks},
              open(os.path.join(vdir, "backlinks.json"), "w"), indent=1)

    # Obsidian graph colour groups, one per unit (opens pre-coloured)
    units = index["units"]
    cg = []
    for i, u in enumerate(units):
        cg.append({"query": f"path:nodes/{slug(u)}", "color": {"a": 1, "rgb": PALETTE[i % len(PALETTE)]}})
    for c in index["cycles"]:
        cg.append({"query": "tag:#cycle", "color": {"a": 1, "rgb": 0xF85149}})
    os.makedirs(os.path.join(vdir, ".obsidian"), exist_ok=True)
    json.dump({"colorGroups": cg, "showTags": False, "showAttachments": False,
               "hideUnresolved": True, "showOrphans": True, "showArrow": True},
              open(os.path.join(vdir, ".obsidian", "graph.json"), "w"), indent=1)

    readme = [f"# {title or data['project']} — dependency vault", "",
              f"Generated by `kbf vault` from imported source files. **Do not edit** — regenerate instead.", "",
              f"- {len(index_nodes)} node notes · {len(edges)} import edges · {len(index['cycles'])} cycle(s) · {len(units)} unit(s)",
              "- Open this folder as an Obsidian vault to get the link graph; `index.json` is the machine contract.", "",
              "## Units", ""] + [f"- [[{unit_slug(u)}]]" for u in units] + \
             ["", "## Hubs (highest fan-in)", ""] + \
             [f"- [[{n['slug']}]] — {n['fanin']}" for n in sorted(index_nodes, key=lambda x: -x["fanin"])[:8]]
    if index["cycles"]:
        readme += ["", "## Cycles", ""] + [f"- [[cycle-{i+1}]]" for i in range(len(index["cycles"]))]
    open(os.path.join(vdir, "README.md"), "w", encoding="utf-8").write("\n".join(readme) + "\n")
    return vdir


def linkcheck(vdir):
    """Every wikilink must resolve to a note file. Returns (checked, broken)."""
    notes = {}
    for dp, _, fn in os.walk(vdir):
        for f in fn:
            if f.endswith(".md"):
                notes[os.path.splitext(f)[0]] = os.path.join(dp, f)
    broken, checked = [], 0
    for name, path in notes.items():
        for target in re.findall(r"\[\[([^\]|#]+)", open(path, encoding="utf-8").read()):
            checked += 1
            if target not in notes:
                broken.append({"from": name, "to": target})
    return checked, broken


def projects(manifests_dir):
    """Registry view across every project manifest — the multi-project scope."""
    rows = []
    for p in sorted(glob.glob(os.path.join(manifests_dir, "*.json"))):
        try:
            man = json.load(open(p))
        except Exception as e:
            rows.append({"manifest": os.path.basename(p), "error": str(e)})
            continue
        od = outdir(man.get("project", ""))
        row = {"manifest": os.path.basename(p), "project": man.get("project"),
               "repo": man.get("repo"), "notebook": man.get("notebook") or None,
               "repo_present": os.path.isdir(os.path.expanduser(man.get("repo", ""))),
               "sources": len(man.get("sources") or [])}
        deps = os.path.join(od, "deps.json")
        if os.path.exists(deps):
            d = json.load(open(deps))
            row.update({"nodes": len(d["nodes"]), "edges": d["internal_edges"],
                        "cycles": len(d["cycles"]), "units": len(d["units"]),
                        "backend": d.get("resolution", {}).get("used", {}),
                        "unresolved": d.get("resolution", {}).get("unresolved_count", 0)})
            if os.path.exists(os.path.join(od, "vault", "index.json")):
                c = check(od)
                row["check"] = "ok" if c["ok"] else "FAIL"
        else:
            row["check"] = "not scanned"
        rows.append(row)
    return rows


def check(outdir):
    """Verify schema v1 invariants (SCHEMA.md §6). Returns a report; ok=False means a real defect."""
    vdir = os.path.join(outdir, "vault")
    index = json.load(open(os.path.join(vdir, "index.json")))
    backlinks = json.load(open(os.path.join(vdir, "backlinks.json")))["backlinks"]
    nodes = index["nodes"]
    failures = []
    checked, broken = linkcheck(vdir)
    if broken:
        failures.append({"invariant": "1 links resolve", "broken": broken[:10], "count": len(broken)})
    note_files = len([f for f in os.listdir(os.path.join(vdir, "nodes")) if f.endswith(".md")])
    if note_files != len(nodes):
        failures.append({"invariant": "2 notes == nodes", "notes": note_files, "nodes": len(nodes)})
    derived = {n["id"]: sorted(m["id"] for m in nodes if n["id"] in m["imports"]) for n in nodes}
    derived = {k: v for k, v in derived.items() if v}
    if derived != {k: sorted(v) for k, v in backlinks.items()}:
        diffs = [k for k in set(derived) | set(backlinks) if sorted(derived.get(k, [])) != sorted(backlinks.get(k, []))]
        failures.append({"invariant": "3 backlinks consistent", "diff": diffs[:10]})
    seen, dup = set(), []
    for comp in index["cycles"]:
        for n in comp:
            if n in seen:
                dup.append(n)
            seen.add(n)
    if dup:
        failures.append({"invariant": "5 cycles partition", "duplicated": dup})
    node_ids = {n["id"] for n in nodes}
    dangling = [e for e in index["edges"] if e["source"] not in node_ids or e["target"] not in node_ids]
    if dangling:
        failures.append({"invariant": "edges reference real nodes", "dangling": dangling[:10]})
    return {"ok": not failures, "wikilinks": checked, "nodes": len(nodes), "edges": len(index["edges"]),
            "failures": failures}


QUERY_OPS = ("stats", "node", "neighbors", "backlinks", "impact", "path", "hubs", "cycles", "orphans", "unit", "external")


def query(outdir, op, node=None, target=None, depth=1, unit=None):
    """Standardised read access over the generated index (see SCHEMA.md)."""
    vdir = os.path.join(outdir, "vault")
    index = json.load(open(os.path.join(vdir, "index.json")))
    by_id = {n["id"]: n for n in index["nodes"]}
    by_slug = {n["slug"]: n for n in index["nodes"]}
    resolve = lambda x: by_id.get(x) or by_slug.get(slug(x)) if x else None
    env = {"schema_version": index["schema_version"], "project": index["project"], "op": op}
    if op == "stats":
        env["result"] = {"nodes": len(index["nodes"]), "edges": len(index["edges"]),
                         "units": len(index["units"]), "cycles": len(index["cycles"]),
                         "orphans": [n["id"] for n in index["nodes"] if not n["imports"] and not n["imported_by"]]}
        return env
    if op == "node":
        n = resolve(node)
        if not n:
            raise SystemExit(f"unknown node {node!r}")
        env["result"] = n
        return env
    if op in ("neighbors", "backlinks"):
        n = resolve(node)
        if not n:
            raise SystemExit(f"unknown node {node!r}")
        env["result"] = n["imports"] if op == "neighbors" else n["imported_by"]
        return env
    if op == "impact":
        n = resolve(node)
        if not n:
            raise SystemExit(f"unknown node {node!r}")
        seen, frontier = {n["id"]}, [n["id"]]
        for _ in range(int(depth)):
            nxt = []
            for cur in frontier:
                for b in by_id[cur]["imported_by"]:
                    if b not in seen:
                        seen.add(b); nxt.append(b)
            frontier = nxt
        env["result"] = {"node": n["id"], "depth": depth, "dependents": sorted(seen - {n["id"]}),
                         "count": len(seen) - 1}
        return env
    if op == "path":
        a, b = resolve(node), resolve(target)
        if not a or not b:
            raise SystemExit("path needs two known nodes: node, target")
        prev, q, seen = {}, [a["id"]], {a["id"]}
        while q:
            cur = q.pop(0)
            if cur == b["id"]:
                break
            for nxt in by_id[cur]["imports"] + by_id[cur]["imported_by"]:
                if nxt not in seen:
                    seen.add(nxt); prev[nxt] = cur; q.append(nxt)
        if b["id"] not in prev and b["id"] != a["id"]:
            env["result"] = {"from": a["id"], "to": b["id"], "path": None}
            return env
        path, cur = [b["id"]], b["id"]
        while cur != a["id"]:
            cur = prev[cur]; path.append(cur)
        env["result"] = {"from": a["id"], "to": b["id"], "path": list(reversed(path))}
        return env
    if op == "hubs":
        env["result"] = sorted(({"id": n["id"], "fanin": n["fanin"]} for n in index["nodes"]),
                               key=lambda x: -x["fanin"])[:int(depth) if depth else 10]
        return env
    if op == "cycles":
        env["result"] = index["cycles"]
        return env
    if op == "orphans":
        env["result"] = [n["id"] for n in index["nodes"] if not n["imports"] and not n["imported_by"]]
        return env
    if op == "unit":
        env["result"] = [n["id"] for n in index["nodes"] if n["unit"] == unit]
        return env
    if op == "external":
        agg = defaultdict(list)
        for n in index["nodes"]:
            for e in n["external"]:
                agg[e].append(n["id"])
        env["result"] = {k: sorted(v) for k, v in sorted(agg.items())}
        return env
    raise SystemExit(f"unknown op {op!r}; one of {', '.join(QUERY_OPS)}")


def render_html(data, outdir, title=None):
    """Obsidian-style interactive force graph, single file, no network deps."""
    scc_of = {}
    for i, comp in enumerate(data.get("cycles", [])):
        for n in comp:
            scc_of[n] = i
    nodes = []
    for k, v in data["nodes"].items():
        nodes.append({"id": k, "unit": v["unit"], "files": v["files"], "tests": v["tests"],
                      "fanin": data["fanin"].get(k, 0), "ext": v["external"][:8],
                      "internal": v["internal"]})
    links = []
    for k, v in data["nodes"].items():
        for t in v["internal"]:
            if t in data["nodes"]:
                links.append({"s": k, "t": t,
                              "cycle": k in scc_of and scc_of.get(k) == scc_of.get(t)})
    raw_units = sorted({n["unit"] for n in nodes if n["unit"]})
    short = {u: u.split("/")[-1] for u in raw_units}
    dupes = {v for v in short.values() if list(short.values()).count(v) > 1}
    label = {u: (u if short[u] in dupes else short[u]) for u in raw_units}
    for n in nodes:
        n["unit"] = label.get(n["unit"], n["unit"])
    units = sorted(set(label.values()))
    payload = {"project": data["project"], "nodes": nodes, "links": links, "units": units,
               "cycles": data.get("cycles", [])}
    tpl = open(os.path.join(FW, "assets", "graph_template.html"), encoding="utf-8").read()
    html = (tpl.replace("__DATA__", json.dumps(payload, separators=(",", ":")))
               .replace("__TITLE__", (title or data["project"])))
    path = os.path.join(outdir, "graph.html")
    open(path, "w", encoding="utf-8").write(html)
    return path


# ---------------------------------------------------------------- plan / budget
LIMITS = {"words_per_source": 500_000, "bytes_per_source": 1_000_000, "sources": 50}
FW = os.path.dirname(os.path.abspath(__file__))
# One machine-wide state root, so N profiles can share manifests/overlays/out.
KBF_HOME = os.environ.get("KBF_HOME") or os.path.expanduser("~/.hermes/kbf")
MANIFESTS = os.path.join(KBF_HOME, "manifests")
OVERLAYS = os.path.join(KBF_HOME, "overlays")
OUT_ROOT = os.environ.get("KBF_OUT") or os.path.join(KBF_HOME, "out")


def outdir(project):
    """Generated artefacts live outside the plugin package (keeps installs clean)."""
    return os.path.join(OUT_ROOT, project.replace("/", "_"))


def resolve(root, pattern, project=None):
    """Resolve a source path. Prefixes: ':graph' = generated graph, '@x' = overlay file."""
    import glob
    if pattern == ":graph":
        return [os.path.join(outdir(project), "DEPENDENCY_GRAPH.md")]
    if pattern.startswith("@"):
        cand = os.path.join(OVERLAYS, project, pattern[1:])
        return [cand] if os.path.exists(cand) else [os.path.join(FW, "overlays", project, pattern[1:])]
    p = os.path.join(root, pattern)
    if any(c in pattern for c in "*?["):
        return sorted(glob.glob(p, recursive=True))
    return [p] if os.path.exists(p) else []


def plan(manifest, outdir):
    root = os.path.expanduser(manifest["repo"])
    items, seen, missing = [], set(), []
    for spec in manifest["sources"]:
        paths = resolve(root, spec["path"], manifest["project"])
        if not paths:
            missing.append(spec["path"])
            continue
        for path in paths:
            if path in seen or not os.path.isfile(path):
                continue
            seen.add(path)
            txt = open(path, encoding="utf-8", errors="replace").read()
            items.append({"path": os.path.relpath(path, root) if not path.startswith(FW) else os.path.relpath(path, FW),
                          "display": spec.get("display") or os.path.basename(path),
                          "tier": spec.get("tier", 3), "role": spec.get("role", ""),
                          "words": len(txt.split()), "bytes": len(txt.encode()), "src": path, "text": txt})
    budget = dict(LIMITS); budget.update(manifest.get("budget", {}))
    problems = [f"missing source: {m}" for m in missing]
    if len(items) > budget["sources"]:
        problems.append(f"{len(items)} sources > budget {budget['sources']}")
    for it in items:
        if it["words"] > budget["words_per_source"]:
            problems.append(f"{it['path']}: {it['words']} words > {budget['words_per_source']}")
        if it["bytes"] > budget["bytes_per_source"]:
            problems.append(f"{it['path']}: {it['bytes']}B > {budget['bytes_per_source']}B")
    data = {"project": manifest["project"], "notebook": manifest.get("notebook", ""),
            "items": [{k: v for k, v in i.items() if k != "text"} for i in items],
            "total_words": sum(i["words"] for i in items), "budget": budget, "problems": problems}
    os.makedirs(outdir, exist_ok=True)
    json.dump(data, open(os.path.join(outdir, "plan.json"), "w"), indent=1)
    return data, items


def bundle(manifest, outdir, items):
    """Materialise a portable, self-contained upload bundle (no repo needed downstream)."""
    bdir = os.path.join(outdir, "bundle")
    if os.path.isdir(bdir):
        import shutil
        shutil.rmtree(bdir)
    os.makedirs(bdir)
    rows = []
    for i, it in enumerate(items, 1):
        slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", it["display"])[:60]
        fn = f"{i:02d}-{slug}.md"
        open(os.path.join(bdir, fn), "w", encoding="utf-8").write(it["text"])
        rows.append({"display": it["display"], "tier": it["tier"], "path": it["path"],
                     "words": it["words"], "file": fn})
    json.dump({"project": manifest["project"], "notebook": manifest.get("notebook", ""),
               "generated": manifest.get("date", ""), "items": rows},
              open(os.path.join(bdir, "bundle.json"), "w"), indent=1)
    index = ["# Upload bundle — " + manifest["project"], "",
             "| # | Tier | Words | File | Display name |", "| ---: | ---: | ---: | --- | --- |"]
    for i, r in enumerate(rows, 1):
        index.append(f"| {i} | {r['tier']} | {r['words']} | `{r['file']}` | {r['display']} |")
    open(os.path.join(bdir, "INDEX.md"), "w").write("\n".join(index) + "\n")
    return bdir, rows


def load_bundle(bdir):
    d = json.load(open(os.path.join(bdir, "bundle.json")))
    for it in d["items"]:
        it["text"] = open(os.path.join(bdir, it["file"]), encoding="utf-8").read()
    return d


# ---------------------------------------------------------------- notebook io
def token():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    creds = Credentials.from_authorized_user_file(os.path.expanduser("~/.hermes/google_token.json"))
    if not creds.valid:
        creds.refresh(Request())
    return creds.token


def api(method, path, body=None, tok=None):
    url = "https://notebook.googleapis.com/v1" + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{method} {path} -> {e.code}: {e.read().decode()[:300]}")


def list_sources(nb, tok):
    out, page = [], None
    while True:
        q = f"/notebooks/{nb}/sources?pageSize=100" + (f"&pageToken={page}" if page else "")
        r = api("GET", q, tok=tok)
        out += r.get("sources", [])
        page = r.get("nextPageToken")
        if not page:
            return out


def sync(bundle_dir, apply=False):
    d = load_bundle(bundle_dir)
    nb = d["notebook"]
    if not nb:
        raise SystemExit("bundle has no notebook id; create a notebook and record it in the manifest")
    tok = token()
    existing = {s.get("displayName") for s in list_sources(nb, tok)}
    rows = []
    for it in d["items"]:
        if it["display"] in existing:
            rows.append((it["display"], "present", "-"))
        elif not apply:
            rows.append((it["display"], "would-add", "-"))
        else:
            api("POST", f"/notebooks/{nb}/sources",
                {"display_name": it["display"], "mime_type": "text/markdown",
                 "text_content": {"content": it["text"]}}, tok=tok)
            rows.append((it["display"], "added", "PROCESSING"))
    return rows


def verify(bundle_dir):
    d = load_bundle(bundle_dir)
    tok = token()
    live = {s.get("displayName"): s.get("state") for s in list_sources(d["notebook"], tok)}
    planned = [i["display"] for i in d["items"]]
    return {"planned": len(planned), "live": len(live),
            "missing": [p for p in planned if p not in live],
            "not_active": [p for p in planned if live.get(p) not in (None, "ACTIVE")],
            "unplanned": [k for k in live if k not in set(planned)]}


# ---------------------------------------------------------------- cli
def main():
    ap = argparse.ArgumentParser(prog="kbf", description="Knowledge Framework builder")
    ap.add_argument("command", choices=["projects", "scan", "graph", "vault", "query", "check", "plan", "bundle", "new", "sync", "verify", "all"])
    ap.add_argument("manifest", nargs="?")
    ap.add_argument("--apply", action="store_true", help="sync: actually upload (default dry run)")
    ap.add_argument("--op", default="stats", help=f"query: {'|'.join(QUERY_OPS)}")
    ap.add_argument("--node"), ap.add_argument("--target"), ap.add_argument("--unit")
    ap.add_argument("--depth", type=int, default=1)
    a = ap.parse_args()
    if a.manifest and not os.path.exists(os.path.expanduser(a.manifest)):
        for cand in (os.path.join(MANIFESTS, a.manifest + ".json"), os.path.join(MANIFESTS, a.manifest),
                     os.path.join(FW, "manifests", a.manifest + ".json")):
            if os.path.exists(cand):
                a.manifest = cand
                break
    if a.command == "projects":
        print(json.dumps(projects(MANIFESTS if os.path.isdir(MANIFESTS) else os.path.join(FW, "manifests")), indent=1))
        return
    man = load_manifest(a.manifest)
    od = outdir(man["project"])
    if a.command in ("scan", "all"):
        d = scan(man, od)
        p = render_graph(d, od, man.get("title"))
        h = render_html(d, od, man.get("title"))
        v = build_vault(d, od, man.get("title"))
        checked, broken = linkcheck(v)
        print(f"scan: {len(d['units'])} units, {len(d['nodes'])} nodes, {d['internal_edges']} edges, "
              f"{len(d['cycles'])} cycles, {len(d['cross_unit_edges'])} cross-unit -> "
              f"{p}, {h}")
        print(f"vault: {len(d['nodes'])} notes, {checked} wikilinks, {len(broken)} broken -> {v}")
        for b in broken[:5]:
            print(f"  ! broken link {b['from']} -> {b['to']}")
    if a.command == "vault":
        d = json.load(open(os.path.join(od, "deps.json")))
        v = build_vault(d, od, man.get("title"))
        checked, broken = linkcheck(v)
        print(json.dumps({"vault": v, "notes": len(d["nodes"]), "wikilinks": checked,
                          "broken": broken}, indent=1))
        return
    if a.command == "check":
        r = check(od)
        print(json.dumps({**r, "project": man["project"]}, indent=1))
        sys.exit(0 if r["ok"] else 1)
    if a.command == "query":
        print(json.dumps(query(od, a.op, node=a.node, target=a.target, depth=a.depth, unit=a.unit), indent=1))
        return
    if a.command == "graph":
        d = json.load(open(os.path.join(od, "deps.json")))
        print(render_html(d, od, man.get("title")))
    if a.command in ("plan", "all"):
        data, items = plan(man, od)
        print(f"plan: {len(items)} sources, {data['total_words']} words, problems={len(data['problems'])}")
        for it in items:
            print(f"  [{it['tier']}] {it['path'][:52]:52s} {it['words']:>6}w  {it['display']}")
        for pr in data["problems"]:
            print("  ! " + pr)
        if a.command == "plan":
            return
    if a.command in ("bundle", "all"):
        _, items = plan(man, od)
        bdir, rows = bundle(man, od, items)
        print(f"bundle: {len(rows)} files -> {bdir}")
        if a.command == "bundle":
            return
    if a.command == "new":
        tok = token()
        nb = api("POST", "/notebooks", {"display_name": man.get("title") or man["project"]}, tok=tok)["name"]
        man["notebook"] = nb.split("/")[-1]
        json.dump(man, open(a.manifest, "w"), indent=2)
        print(f"created {nb} -> written to {a.manifest}")
        return
    if a.command in ("sync", "all"):
        bdir = os.path.join(od, "bundle")
        for nm, st, state in sync(bdir, apply=a.apply):
            print(f"  {st:10s} {state:12s} {nm}")
    if a.command in ("verify", "all"):
        r = verify(os.path.join(od, "bundle"))
        print(f"verify: planned={r['planned']} live={r['live']} missing={r['missing']} "
              f"not_active={r['not_active']} unplanned={r['unplanned']}")
        sys.exit(0 if not (r["missing"] or r["not_active"] or r["unplanned"]) else 1)


if __name__ == "__main__":
    main()
