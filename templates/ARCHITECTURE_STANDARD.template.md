# [[PROJECT]] — Architecture Standard (v1, [[DATE]])

Normative reference that **normalizes** what the repository already does. Every claim is derived from the working tree ([[COUNTS]]) and from the project's own index/architecture docs. Rules marked **NEW** are proposals, not facts.

Precedence: constitution > contracts > this standard > ARCHITECTURE.md > INDEX.md > subsystem docs.

---

## 1. Layer model

| Layer | Name | Members | Owns |
| :--- | :--- | :--- | :--- |
| L0 | Edge | | |
| L1 | Identity | | |
| L2 | Trust boundary | | |
| L3 | Runtime | | |
| L4 | Platform services | | |
| L5 | State | | |
| L6 | Observability | | |
| L7 | Tooling | | |

**Allowed-edge matrix** (a call, an import or a manifest reference crossing into a cell not marked is a defect):

| from ↓ to → | L0 | L1 | L2 | L3 | L4 | L5 | L6 | L7 |
| :--- | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: |
| L0 | — | | | | | | | |
| L1 | | — | | | | | | |
| L2 | | | — | | | | | |
| L3 | | | | — | | | | |
| L4 | | | | | — | | | |
| L5 | | | | | | — | | |
| L6 | | | | | | | — | |
| L7 | | | | | | | | — |

## 2. Unit standard — one module per deployable

1. A deployable unit is exactly one module (go.mod / package.json / pyproject), `cmd/<binary>` entrypoints, `internal/<domain>` implementation.
2. No module imports another module. *(measured: [[CROSS_UNIT]] cross-unit edges)*
3. Dependency budget: stdlib-only unless listed in §7.
4. One containerfile per binary, pinned by digest.
5. Language split is a boundary: runtime language vs tooling language.

## 3. Interface standard

| Contract | Boundary | Enforced by |
| :--- | :--- | :--- |
| | | |

Port/probe convention: [[PORTS]].

## 4. State standard

1. Zero plaintext credentials at rest in manifests.
2. State is declared, reconciled, never mutated by hand.

## 5. Delivery standard

1. GitOps only; layer order fixed and documented.
2. Images pinned to immutable digests.
3. Environments lockstep; promotion requires the same render to pass.
4. [[POLICY]]

## 6. Change procedure

A change crossing a layer updates, in the same commit: the contract, the CI enforcement, ARCHITECTURE.md, the generated graph (re-run `kbf scan`), and DEPENDENCIES.md if a pin moved.

## 7. Exception register

| Exception | Where | Justification | Constraint |
| :--- | :--- | :--- | :--- |
| | | | |

Anything not listed needs a row here before merge.

## 8. Conformance status and the real gaps

Measured: [[CONFORMANCE]]

**Gap 1 —**
**Gap 2 —**
