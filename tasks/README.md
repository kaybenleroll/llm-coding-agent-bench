# Tasks

| Folder | Harness name | Task |
|---|---|---|
| `T1/` | `recurrence` | Linear recurrence modulo m |
| `T2/` | `aggregation` | Record aggregation with range queries |
| `T3/` | `orderbook` | Limit order book |
| `T4/` | `graph` | Shortest distances and shortest-path counts |

Each folder holds `SPEC.md`, the text a model receives, and `examples/`, one worked example for each level (`r<level>_example.in` and `.out`). In `SPEC.md` only the part between the markers is sent: a common block and one block for each level.

The hidden test files are not kept here. They are fetched into the git-ignored `tests/` folder at the repository root with `harness/tools/fetch_tests` (the archive is published as release `tests-v1`).

`trusted.json` says, for each task, level and language, whether the marking of that combination has been checked (`yes`) or not (`no`). The value is saved in every attempt record.
