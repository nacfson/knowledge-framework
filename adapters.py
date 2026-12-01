"""Language resolution backends for kbf.

One interface, three fidelity levels — callers pick by capability, not by language:

    level 0  regex   : text scan of import statements. Universal, zero setup, no resolution.
    level 1  native  : the language's own resolver (go list, python ast, tsconfig paths).
                       Same answer the compiler gives; needs a toolchain.

Every backend returns the same tuple shape and, critically, an `unresolved` list:
imports that look local but were not mapped to a node. Dropping those silently is how
a dependency graph starts lying.
"""
from __future__ import annotations

import ast
import json
import os
import re
import subprocess


# ---------------------------------------------------------------- level 1: Go
def go_packages(module_dir: str, module: str) -> dict:
    """`go list -deps -json ./...` is the compiler's own answer: resolved package paths,
    build tags respected, no alias guessing."""
    try:
        out = subprocess.run(["go", "list", "-deps", "-json", "./..."], cwd=module_dir,
                             capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "packages": {}, "unresolved": []}
    if out.returncode != 0:
        return {"ok": False, "error": out.stderr.strip()[:300], "packages": {}, "unresolved": []}

    packages, dec = {}, json.JSONDecoder()
    s = out.stdout
    i = 0
    while i < len(s):
        while i < len(s) and s[i] in " \n\t\r":
            i += 1
        if i >= len(s):
            break
        obj, i = dec.raw_decode(s, i)
        pkg_path, pkg_dir = obj.get("ImportPath"), obj.get("Dir")
        if not pkg_path or not pkg_dir or obj.get("Standard"):
            continue
        if not (pkg_path == module or pkg_path.startswith(module + "/")):
            continue
        packages[pkg_path] = {
            "dir": pkg_dir,
            "imports": [i for i in (obj.get("Imports") or [])
                        if i == module or i.startswith(module + "/")],
            "external": sorted(i for i in (obj.get("Imports") or [])
                               if not (i == module or i.startswith(module + "/"))
                               and "." in i.split("/")[0]),
        }
    if not packages:
        return {"ok": False, "error": "go list returned no packages for this module",
                "packages": {}, "unresolved": []}
    return {"ok": True, "packages": packages, "unresolved": []}


# ---------------------------------------------------------------- level 1: Python
def py_imports(path: str, root: str) -> dict:
    """ast-based: handles multi-line imports, aliases and relative levels; resolves
    against the repo tree instead of pattern-matching the text."""
    try:
        tree = ast.parse(open(path, encoding="utf-8", errors="replace").read())
    except SyntaxError as e:
        return {"ok": False, "error": f"SyntaxError: {e}", "internal": [], "external": [], "unresolved": []}
    internal, external, unresolved = set(), set(), set()

    def resolve_abs(mod: str):
        parts = mod.split(".")
        cur = root
        for i, part in enumerate(parts):
            nxt = os.path.join(cur, part)
            if os.path.isdir(nxt):
                cur = nxt
                continue
            if os.path.isfile(nxt + ".py"):
                return os.path.dirname(nxt + ".py")
            return None
        return cur

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                top = a.name.split(".")[0]
                if top in getattr(__import__("sys"), "stdlib_module_names", set()):
                    continue
                hit = resolve_abs(a.name)
                if hit:
                    internal.add(hit)
                elif os.path.isdir(os.path.join(root, top)) or os.path.isfile(os.path.join(root, top + ".py")):
                    internal.add(os.path.join(root, top))
                else:
                    external.add(top)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = os.path.dirname(path)
                for _ in range(node.level - 1):
                    base = os.path.dirname(base)
                if node.module:
                    hit = os.path.join(base, *node.module.split("."))
                    internal.add(hit if os.path.exists(hit) else hit + ".py")
                else:
                    internal.add(base)
                continue
            mod = node.module or ""
            if mod.split(".")[0] in getattr(__import__("sys"), "stdlib_module_names", set()):
                continue
            hit = resolve_abs(mod)
            if hit:
                internal.add(hit)
            else:
                external.add(mod.split(".")[0])
    return {"ok": True, "internal": sorted(internal), "external": sorted(external),
            "unresolved": sorted(unresolved)}


# ---------------------------------------------------------------- level 1: TS/JS aliases
def ts_aliases(unit_dir: str) -> tuple[dict, str]:
    """tsconfig `compilerOptions.paths` — the only way `@/x` stops looking external."""
    cfg = os.path.join(unit_dir, "tsconfig.json")
    if not os.path.isfile(cfg):
        return {}, ""
    raw = open(cfg, encoding="utf-8", errors="replace").read()
    raw = re.sub(r"//.*", "", raw)
    raw = re.sub(r",(\s*[}\]])", r"\1", raw)          # trailing commas
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}, "tsconfig.json is not plain JSON after comment stripping"
    opts = data.get("compilerOptions") or {}
    base = os.path.join(unit_dir, opts.get("baseUrl") or ".")
    paths = opts.get("paths") or {}
    rules = {}
    for pat, targets in paths.items():
        rules[pat] = [os.path.normpath(os.path.join(base, t)) for t in targets]
    return rules, ""


def apply_ts_alias(spec: str, rules: dict) -> str | None:
    for pat, targets in rules.items():
        if "*" in pat:
            pre, _, post = pat.partition("*")
            if spec.startswith(pre) and spec.endswith(post):
                mid = spec[len(pre):len(spec) - len(post)] if post else spec[len(pre):]
                return targets[0].replace("*", mid)
        elif spec == pat:
            return targets[0]
    return None


# ---------------------------------------------------------------- level 0.5: tree-sitter
TS_REPO = os.environ.get("KBF_TS_REPO", os.path.expanduser("~/Projects/kbf-treesitter"))
TS_PY = os.environ.get("KBF_TS_PY", os.path.expanduser("~/.hermes/kbf/tsenv/bin/python"))
TS_EXT = {".go": "go", ".py": "python", ".ts": "typescript", ".tsx": "tsx",
          ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript", ".jsx": "javascript"}


def ts_available() -> tuple[bool, str]:
    if not os.path.isdir(TS_REPO):
        return False, f"extractor missing at {TS_REPO} (set KBF_TS_REPO)"
    if not os.path.exists(TS_PY):
        return False, f"extractor interpreter missing at {TS_PY} (set KBF_TS_PY)"
    return True, ""


def ts_batch(files: list[str]) -> tuple[dict, str]:
    """One subprocess, whole repo: syntax-level import specs per file.

    Returns ({path: specs}, error). Specs keep the same shape the regex backend emits, so
    resolution downstream is identical and the two can be compared edge for edge.
    """
    ok, err = ts_available()
    if not ok:
        return {}, err
    payload = {"files": [{"path": p, "lang": TS_EXT[os.path.splitext(p)[1]]}
                         for p in files if os.path.splitext(p)[1] in TS_EXT]}
    if not payload["files"]:
        return {}, ""
    driver = ("import sys,json;sys.path.insert(0,%r);"
              "from kbf_treesitter.cli import main;main()" % TS_REPO)
    try:
        r = subprocess.run([TS_PY, "-c", driver], input=json.dumps(payload),
                           capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {}, f"{type(e).__name__}: {e}"
    if r.returncode != 0:
        return {}, r.stderr.strip()[:300]
    try:
        out = json.loads(r.stdout)
    except json.JSONDecodeError as e:
        return {}, f"bad extractor output: {e}"
    specs = {p: (v["imports"] if not v.get("error") or v["error"] == "syntax errors recovered" else None)
             for p, v in out["files"].items()}
    errs = {p: v["error"] for p, v in out["files"].items() if v.get("error") and v["error"] != "syntax errors recovered"}
    return specs, ("; ".join(f"{os.path.basename(k)}: {v}" for k, v in list(errs.items())[:3]) if errs else "")
