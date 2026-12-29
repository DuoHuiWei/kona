# Cut-v3

Each trial uses the party with the slower complete online time for all phase times. Positive deltas are savings.

| Layout | Block compare ms | SCS ms | Matrix compare ms | Rank-mask ms | Rank-local ms | Top-k ms |
|---|---:|---:|---:|---:|---:|---:|
| 48 | 3.738323 | 0.922452 | 0.000000 | 0.000000 | 0.000000 | 4.682840 |
| 19,17,12 | 2.984401 | 1.090807 | 0.362297 | 0.240333 | 0.000239 | 4.697351 |

| Adjacent layouts | Block compare saved ms | SCS saved ms | Matrix compare saved ms | Rank-mask saved ms | Rank-local saved ms | Top-k saved ms |
|---|---:|---:|---:|---:|---:|---:|
| 48 → 19,17,12 | 0.753922 | -0.168355 | -0.362297 | -0.240333 | -0.000239 | -0.014511 |
