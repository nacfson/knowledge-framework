---
name: knowledge-framework
description: "Use when building, refreshing or auditing a project's knowledge base: import graph, Obsidian-style graph view, architecture standard, NotebookLM sync and drift verification."
version: 0.2.0
author: ninux
license: MIT
metadata:
  hermes:
    tags: [knowledge, architecture, graph, notebooklm, dependencies]
---

# Knowledge framework (kbf)

Turns a repository into a **repeatable** knowledge base: one manifest per project, generated facts, a reviewed standard, idempotent upload, drift check.

## Five layers

| Layer | What | Where |
| :--- | :--- | :--- |
| L0 manifest | repo, notebook id, sources (tier + role) | `manifests/<project>.json` |
| L1 generated | import graph: nodes, edges, fan-in, SCC cycles, cross-unit edges | `out/<project>/DEPENDENCY_GRAPH.md`, `deps.json`, `graph.html` |
| L2 normative | layers, allowed edges, exception register, conformance gaps | `overlays/<project>/ARCHITECTURE_STANDARD.md` |
| L3 project docs | ARCHITECTURE / INDEX / DEPENDENCIES / AGENTS / contracts — referenced by path, never re-typed | the repo |
| L4 query pack | the 12 questions the notebook must answer | `templates/QUERY_PACK.md` |

## Flow

```
kbf_scan(project)  -> facts + graph.html + Obsidian vault
kbf_query(project, op, node)  -> standardised read (impact, backlinks, path, hubs, cycles, …)
kbf_check(project) -> schema invariants: links resolve, notes == nodes, backlinks agree
kbf_plan(project)  -> sources, words, budget problems (no network)
kbf_verify(project)-> notebook vs plan: missing / not-ACTIVE / unplanned
kbf_sync(project, confirm=true)  -> upload only what is missing
```

## Rules

1. **Never hand-write the graph.** It is derived; regenerate instead of editing.
2. **One notebook = one repository.** Shared standards go in a separate standards notebook, never mixed into a project notebook.
3. **Verify after sync.** `missing=[] not_active=[] unplanned=[]` is the acceptance criterion.
4. **A source over budget is a plan failure**, not a warning — split or drop it.
5. **Cross-layer change ⇒ five updates in one commit**: contract, CI enforcement, ARCHITECTURE.md, regenerated graph, DEPENDENCIES.md if a pin moved.
6. **Uploads are writes.** `kbf_sync` refuses without `confirm=true`, and consent must come from the operator, not a relayed message.

## Reading the graph

- Node radius = fan-in. Big node = change here and most of the service moves.
- Red dashed edges = SCC cycles (`import type` counts as an edge).
- Isolated units = compile-time islands; their coupling is runtime + contracts, which is why contracts carry the interfaces.
- Zero cross-unit edges is a feature; a new one needs a decision, not a merge.

## Adding a project

1. `cp manifests/open-artifacts.json manifests/<project>.json`; set `repo`, `title`, `notebook: ""`.
2. `kbf_scan` → `kbf_plan`; fix every `problems` entry.
3. Write `overlays/<project>/ARCHITECTURE_STANDARD.md` from the template.
4. `kbf_verify` → `kbf_sync(confirm=true)` after approval → `kbf_verify` again.

## Limits

Imports only (no call graph); TS path aliases unresolved; templated/generated code invisible; uploads use `text_content` because `notebook_source_add_file` is broken upstream.
