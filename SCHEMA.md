# Dependency model & access contract — `kbf` schema v1

The graph is a **data contract**, not a drawing. Everything downstream (the HTML view, the Obsidian vault, the query tool, a future MCP server) reads the same index; nothing re-derives its own truth.

## 1. Artifacts of one project build

| Artifact | Role | Authority |
| :--- | :--- | :--- |
| `index.json` | canonical machine graph | **source of truth for reads** |
| `backlinks.json` | reverse index, derived | derived from `index.json` |
| `vault/nodes/<slug>.md` | one note per node, Obsidian-native | rendered from `index.json` |
| `vault/units/unit.<slug>.md` | one hub note per unit | rendered |
| `vault/cycles/cycle-N.md` | one note per SCC | rendered |
| `vault/README.md` | MOC: units, hubs, cycles | rendered |
| `vault/.obsidian/graph.json` | colour groups per unit | rendered |
| `DEPENDENCY_GRAPH.md` | human-readable summary | rendered |
| `graph.html` | interactive force view | rendered |

Rule: **`index.json` is written once per scan; every other artifact is a pure function of it.** A hand edit to a rendered file is a defect and will be overwritten.

## 2. Nodes

```json
{ "id": "nacfson_pipeline/services/error-pipeline/internal/classify",
  "slug": "nacfson_pipeline.services.error-pipeline.internal.classify",
  "unit": "nacfson_pipeline/services/error-pipeline",
  "files": 4, "tests": 2, "fanin": 7,
  "imports": ["..."], "imported_by": ["..."], "external": ["github.com/twmb/franz-go/pkg/kgo"],
  "cycle": false }
```

- **`id`** — stable, human-derivable address. Go: `<module>/<relative package dir>`. Python/JS: `<project>/<relative file path>` under file granularity, or the unit name when a directory holds one compilable island. IDs never change unless the package moves — that is the point.
- **`slug`** — the note name: `id` with `/` → `.`, non-alphanumerics → `-`. Unit notes are prefixed `unit.`; on any residual collision a node slug is prefixed `node.`.
- **`unit`** — the deployable island the node belongs to (one `go.mod` / `package.json` / `pyproject`). Empty only for resolution artefacts, which are pruned.
- **`test files`** are counted, never used as edges (unless `include_test_edges`).
- `fanin` is the count of distinct nodes importing this one in production code.

## 3. Edges

```json
{ "source": "<importer id>", "target": "<imported id>", "kind": "imports", "cycle": false }
```

- Direction is **import direction**: `source` imports `target`. A backlink is the same edge read the other way.
- `kind` is `imports` in v1. Reserved for later: `deploys`, `calls`, `contracts`.
- `cycle: true` when both ends sit in the same strongly-connected component (Tarjan). Type-only TS imports count — they break builds, not runtime.
- The parser sees imports only: a dynamic import resolved at runtime, a DI container, or a config-driven route is **not** an edge. Absence of an edge is not proof of independence; it is absence of a static import.

## 4. Standardised access

Every read goes through one envelope, so callers never parse prose:

```json
{ "schema_version": "1", "project": "…", "op": "impact",
  "result": { "node": "…", "depth": 1, "dependents": ["…"], "count": 7 } }
```

Ops (CLI `kbf query`, tool `kbf_query`):

| op | args | returns |
| :--- | :--- | :--- |
| `stats` | — | counts + orphans |
| `node` | node | full node record |
| `neighbors` | node | what it imports |
| `backlinks` | node | what imports it |
| `impact` | node, depth | transitive dependents (blast radius) |
| `path` | node, target | shortest undirected path, or `null` |
| `hubs` | depth (=n) | top-n by fan-in |
| `cycles` | — | SCCs |
| `orphans` | — | no imports and no importers |
| `unit` | unit | members of a unit |
| `external` | — | third-party package → importing nodes |

Guarantees the caller may rely on: unknown node → hard error (never an empty result); `impact` is a set (no duplicates); `schema_version` is bumped on any breaking shape change; adding fields is not breaking.

## 5. Obsidian mapping (why the vault is the human surface)

| Obsidian concept | kbf artefact |
| :--- | :--- |
| note | one node / unit / cycle |
| `[[wikilink]]` | an edge (`[[target]]` under `## Imports`) |
| backlinks pane | `## Imported by` — precomputed, so it does not depend on Obsidian's cache |
| graph view | the import graph, coloured by unit via `.obsidian/graph.json` |
| unresolved link | a **broken link**, and `linkcheck` fails the build on it |
| unique note name | `slug` — required because Obsidian resolves links by name |

Open `vault/` as an Obsidian vault: the graph, backlinks and search work with zero plugins. The same folder stays machine-readable because `index.json` lives beside the notes.

## 6. Invariants (checked, not asserted)

1. Every `[[link]]` in every note resolves to an existing note — `linkcheck` reports `0 broken` on both pilots.
2. `len(index.nodes)` equals the number of `vault/nodes/*.md`.
3. `backlinks.json[x] == [n.id for n in nodes if x in n.imports]`.
4. Re-running `scan` on unchanged source produces identical `index.json` (byte-stable).
5. `cycles` is a partition of nodes that are in cycles; a node is in at most one SCC.

## 7. Versioning

`schema_version` lives in `index.json`, `backlinks.json`, the query envelope and every note's frontmatter. v1 = this document. A breaking change (renamed field, changed direction, dropped op) bumps it and is called out in `CHANGELOG`; new optional fields and new ops do not.

## 8. Resolution backends — how dependencies are *obtained*

The node/edge contract above is language-neutral; only the **resolver** is per language. That is the seam to standardise, not each parser's output.

### A backend is a function, not a tool

```
resolve(root, unit) -> {internal: [node ids], external: [package names], unresolved: [specs]}
```

Every backend must return all three. `unresolved` is mandatory: an import that looks local but maps to no node is reported in `deps.json.resolution.unresolved` and counted, never silently dropped. A resolver without an `unresolved` channel is not admissible.

### Two admissible levels

| Level | Name | Mechanism | Setup | Fidelity |
| ---: | :--- | :--- | :--- | :--- |
| 0 | `regex` | scan import statements as text | none | good for imports, blind to aliases/macros/dynamic |
| 1 | `native` | the language's own resolver | toolchain in CI | compiler-exact for imports |

Per-language level-1 implementations in `adapters.py`:

| Language | Level 1 | Why it is authoritative |
| :--- | :--- | :--- |
| Go | `go list -deps -json ./...` per module | the build system already resolved build tags, vendor and module paths |
| Python | `ast` + repo-tree resolution | handles relative levels, aliases, multi-line imports; `import` statements only |
| TS/JS | `tsconfig` `compilerOptions.paths` + relative resolution | `@/x` aliases stop looking like external packages |

`backend: auto` in a manifest = native where the toolchain answers, regex as the recorded fallback. The choice is written into `deps.json.resolution.used`, so a graph always states how it was obtained.

### Why not LSP

LSP answers "where are the references to this symbol", which is a **different graph** from "which packages does this package import":

- LSP needs a running server per language, a warm workspace, and correct project config — expensive and flaky in CI, where the graph must be reproducible.
- It gives symbol references (call sites, hover hits), which are the input for a call graph, not for an import graph. Using it here would produce a denser, noisier graph with a different meaning.
- The build system already knows the import answer exactly, and it is the same answer the compiler will act on.

LSP is the right backend only for a future `kind: calls` edge, on an interactive machine, as an opt-in level 2 — and never as the default for CI.

### Adding a language

1. Add a level-1 resolver in `adapters.py` (30–60 lines) returning the tuple shape.
2. Register the extension in `CODE_EXT`; `scan` dispatches by extension.
3. Declare the unit kind in `discover_units` (a `go.mod`, `package.json`, `pyproject.toml`-like marker).
4. Prove equivalence: run `backend: regex` and `backend: native`, compare edge counts, and put the numbers in the PR. A backend that changes the graph must explain the delta.
