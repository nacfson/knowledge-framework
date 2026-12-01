# Knowledge Framework (kbf) v1

Builds a **repeatable, verifiable project knowledge base** from a repository, the same way every time, for any project. One manifest per project; four commands; the notebook is a build artifact, not a hand-curated folder.

## The model — five layers, in priority order

| Layer | Content | Authored by | Why it exists |
| :--- | :--- | :--- | :--- |
| L0 Manifest | `manifests/<project>.json` — repo, notebook id, source entries with tier + role | human | the single declaration of *what this project's knowledge is* |
| L1 Generated facts | `DEPENDENCY_GRAPH.md` + `deps.json` from `kbf scan` | machine | never hand-written, never stale-by-editing |
| L2 Normative standard | `overlays/<project>/ARCHITECTURE_STANDARD.md` — layers, allowed edges, exception register, conformance gaps | human, reviewable | the rules the graph is judged against |
| L3 Project docs | ARCHITECTURE / INDEX / DEPENDENCIES / AGENTS / `contracts/*` — declared as source entries | repo authors | existing truth, not re-typed |
| L4 Query pack | `templates/QUERY_PACK.md` — the questions the notebook must answer | human, shared across projects | the acceptance test for coverage |

L1 and L2 are the layers most people skip, and they are the ones that make the knowledge base *stay* correct: the graph is regenerated, the standard is reviewed, and L3 is only referenced — so a doc refresh never requires re-curating the notebook.

## Lifecycle

```
scan  → plan → new (once) → sync --apply → verify
```

| Command | Does | Runs where |
| :--- | :--- | :--- |
| `kbf scan <manifest>` | parse imports of Go/Python/TS/JS, emit `out/<p>/DEPENDENCY_GRAPH.md` + `deps.json` (units, nodes, edges, fan-in, SCC cycles, cross-unit edges) | repo host |
| `kbf plan <manifest>` | resolve source entries (globs, `:graph`, `@overlay`), enforce budget (≤50 sources, ≤500k words / ≤1MB each), list missing sources | repo host |
| `kbf bundle <manifest>` | materialise a self-contained `bundle/` (numbered `.md` + `bundle.json` + `INDEX.md`) — no repo needed downstream | repo host |
| `kbf new <manifest>` | create the notebook, write its id back into the manifest | token host |
| `kbf sync <manifest> [--apply]` | upload only what is missing, matched by display name; dry-run by default | token host |
| `kbf verify <manifest>` | compare notebook state to the plan: missing, not-ACTIVE, unplanned. Exit 0 = in sync | token host |

`all` = scan → plan → bundle → sync → verify in one shot.

## Adding a project (the repeatable part)

1. `cp manifests/open-artifacts.json manifests/<project>.json`, set `repo`, `title`, `notebook: ""`, list sources with `tier` (1 generated/standard, 2 project docs, 3 subsystem docs).
2. `kbf scan` → `kbf plan` (fix `problems`, usually a missing glob).
3. Write `overlays/<project>/ARCHITECTURE_STANDARD.md` from `templates/ARCHITECTURE_STANDARD.template.md` — layers, allowed edges, exception register, conformance gaps.
4. `kbf new` → `kbf sync --apply` → `kbf verify` (must exit 0).
5. Ask the notebook the `QUERY_PACK` questions; every unanswerable one points at a missing source, not at the model.

## Guarantees this framework actually gives

- **Idempotent.** `sync` matches on display name; re-running adds nothing (verified: 13/13 `present`, `verify` exit 0).
- **Drift-detecting.** A source added by hand in the UI shows up as `unplanned`.
- **Budget-safe.** Plan fails loudly on >50 sources or a source over the API's word/byte limit.
- **Fact-fresh.** `scan` is deterministic; the graph in the notebook can be regenerated any time and re-synced by replacing the source, not the notebook.
- **Portable.** `bundle/` is the unit of transfer: build on the repo host, sync from the token host.

## Regeneration policy (put this in CI of the target repo)

Re-run `kbf scan` + `sync --apply` when any of these change: `go.mod`, `package.json`, `pyproject.toml`, or a directory is added under the units. `verify` in a scheduled job catches drift. One source per run is enough — the graph is a derived artifact.

## Known limits (measured, not guessed)

- TS/JS path aliases (`@/x`, tsconfig `paths`) are not resolved — relative and bare imports only. No alias in the two pilots, so not yet implemented.
- Cycles include type-only imports; TS `import type` is a compile-time edge, not a runtime one.
- Macro-generated or templated code (`.j2`, generated SDKs) is invisible to the parser.
- Upload path is `text_content` (markdown); the MCP tool `notebook_source_add_file` is broken upstream (`'Resource' object has no attribute 'upload'`; the API method is `media.upload` → `v1/{parent}/sources:upload`). `kbf sync` talks to the same API directly, so it is unaffected.
- `scan` is language-shallow: imports only, no call graph, no symbol resolution.

## Dependency model (schema v1)

The graph is a contract, not a picture — `SCHEMA.md` is normative:

- **One canonical index** (`vault/index.json`): nodes with stable ids (`go module/package dir`, `project/relative/file`), typed edges (`kind: imports`, direction = importer → imported), SCC flags, fan-in.
- **One access envelope** for every read: `{schema_version, project, op, result}` across `stats|node|neighbors|backlinks|impact|path|hubs|cycles|orphans|unit|external`. Unknown node = hard error, never an empty result.
- **One rendered surface**: the same index is projected into Obsidian notes, `DEPENDENCY_GRAPH.md` and `graph.html`. Rendered files are never edited; `scan` rewrites them.
- **Checked invariants** (`kbf check`): every wikilink resolves, notes == nodes, backlinks agree with edges, cycles partition, no dangling edge endpoints.

### Obsidian vault

`vault/` opens directly as an Obsidian vault, no plugins:

| Obsidian | kbf |
| :--- | :--- |
| note | one node / unit / cycle |
| `[[link]]` | an import edge |
| backlinks pane | precomputed `## Imported by` |
| graph view | import graph, coloured per unit via `.obsidian/graph.json` |
| unresolved link | a broken link — `kbf check` fails the build |

Note names are slugs (`a.b.c` for `a/b/c`) because Obsidian resolves links by name, and unit notes are prefixed `unit.` so a unit hub can never shadow a package of the same name.

## As a Hermes plugin

This directory is a plugin package (`plugin.yaml` + `__init__.py`). It registers five tools in the `knowledge-framework` toolset and one skill:

| Tool | Effect |
| :--- | :--- |
| `kbf_scan(project)` | graph + `graph.html` + `deps.json` |
| `kbf_graph(project, rescan?)` | re-render the interactive graph |
| `kbf_vault(project)` | rebuild the Obsidian vault + `index.json`, report broken links |
| `kbf_query(project, op, node?, target?, depth?, unit?)` | standardised graph read (11 ops) |
| `kbf_check(project)` | schema-invariant check, exit-style `ok` flag |
| `kbf_plan(project)` | sources, words, budget problems — no network |
| `kbf_verify(project)` | notebook vs plan drift (`missing` / `not_active` / `unplanned`) |
| `kbf_sync(project, confirm=true)` | upload only missing sources; refuses without `confirm` |

Install from this directory, then enable per profile:

```sh
hermes plugins install file://$PWD --enable
hermes plugins doctor .        # runtime-registration check, no enable needed
```

Gates passed: `hermes plugins validate .` → `Validation passed` (security scan: safe, no overrides), `hermes plugins doctor .` → `5 tool(s), 0 hook(s)`.

## Graph view

`out/<project>/graph.html` is a single self-contained file: canvas force layout, no CDN, no build step. Node radius ∝ fan-in, colour = unit, red dashed edges = SCC cycles, hover = neighbourhood + counts, drag pins, wheel zooms, `double-click` a node isolates its neighbourhood, `double-click` background recentres, the box filters by path. Smoke-tested headlessly (30 frames + drag/zoom/filter/pin sequences, positions finite) on both pilots.

## State location

One machine-wide root, shared by every profile that installs the plugin:

| Env | Default | Holds |
| :--- | :--- | :--- |
| `KBF_HOME` | `~/.hermes/kbf` | `manifests/`, `overlays/`, `out/` |
| `KBF_OUT` | `$KBF_HOME/out` | generated graph, vault, bundles |

Install in three profiles, point them at one `KBF_HOME`, and they read the same manifests and the same cache instead of forking a copy each.

## What is *not* in this repo

`manifests/*.json` and `overlays/*/` are gitignored on purpose: a manifest names your repositories and a notebook id, and an overlay carries one project's architecture. Copy `examples/manifest.example.json` and `templates/ARCHITECTURE_STANDARD.template.md` to start; your copies stay local.

## Install note

A community-source install runs a security scan. Two findings are expected and permanent: `adapters.py` calls `subprocess.run` to reach `go list` and the tree-sitter extractor. Install with `--force` after reading that line, or configure `plugins.scan_on_install`.

## Layout

```
kbf.py                     # the whole tool, stdlib only
plugin.yaml, __init__.py   # Hermes plugin surface (5 tools, 1 skill)
manifests/<project>.json   # one per project
overlays/<project>/        # L2 normative docs, per project
assets/graph_template.html # the graph renderer (edit here, not the output)
skills/knowledge-framework/# agent skill
SCHEMA.md                  # the dependency model + access contract (normative)
templates/                 # QUERY_PACK.md, ARCHITECTURE_STANDARD.template.md
$KBF_OUT (default ~/.hermes/kbf/out)/<project>/
                           # generated: deps.json, DEPENDENCY_GRAPH.md, graph.html, plan.json, bundle/
```
