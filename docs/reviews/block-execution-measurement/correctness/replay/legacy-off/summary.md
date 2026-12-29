# Cut-v3

Each trial uses the party with the slower complete online time for all phase times. Positive deltas are savings.

| Layout | Block compare ms | SCS ms | Matrix compare ms | Rank-mask ms | Rank-local ms | Top-k ms |
|---|---:|---:|---:|---:|---:|---:|
| 48 | 2.609314 | 1.937920 | 0.000000 | 0.000000 | 0.000000 | 4.569187 |
| 19,17,12 | 3.980780 | 0.217970 | 0.511901 | 0.268703 | 0.000281 | 5.004815 |

| Adjacent layouts | Block compare saved ms | SCS saved ms | Matrix compare saved ms | Rank-mask saved ms | Rank-local saved ms | Top-k saved ms |
|---|---:|---:|---:|---:|---:|---:|
| 48 → 19,17,12 | -1.371466 | 1.719950 | -0.511901 | -0.268703 | -0.000281 | -0.435628 |
