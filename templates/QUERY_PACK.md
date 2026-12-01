# Query Pack — the acceptance test for a project notebook

Ask these of every new notebook. A wrong or empty answer means a missing source, not a bad model. Same questions per project = comparable knowledge bases.

| # | Question | Must be answerable from |
| ---: | :--- | :--- |
| 1 | What are the deployable units of this system, and what does each one own? | L1 graph (units) + L2 standard §2 |
| 2 | Which unit can break another unit's build, and which can only break its contract? | L1 cross-unit edges (expected: none) |
| 3 | Which 3 packages carry the highest fan-in, and what change would hit the most code? | L1 hub table |
| 4 | Where are the import cycles, and which are type-only? | L1 cycles section |
| 5 | What is the dependency budget, and which modules are allowed to violate it? | L2 exception register + L3 DEPENDENCIES |
| 6 | Name the layers and the allowed edges between them. | L2 §1 |
| 7 | What is the interface/protocol at each boundary, and where is it enforced in CI? | L2 §3 + L3 contracts |
| 8 | Where do secrets live, and what is forbidden at rest? | L2 §4 + L3 contract |
| 9 | How does a change reach production, and what gates it? | L2 §5 + L3 ARCHITECTURE §2 |
| 10 | What must be updated in the same commit as a cross-layer change? | L2 §6 |
| 11 | What is currently non-conformant, and is it enforced or merely convention? | L2 §8 |
| 12 | What is the single cheapest next change that would improve the architecture? | L2 §8 gaps, ranked |

**Regression rule:** when a source is added or replaced, re-ask 1–4 only. They are the ones that go stale when code moves.
