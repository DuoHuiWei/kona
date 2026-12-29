# Cut-v3

Each trial uses the party with the slower complete online time for all phase times. Positive deltas are savings.

| Layout | Block compare ms | SCS ms | Matrix compare ms | Rank-mask ms | Rank-local ms | Top-k ms |
|---|---:|---:|---:|---:|---:|---:|
| topk 65 | 4.837355 | 0.415529 | 0.000000 | 0.000000 | 0.000000 | 5.287692 |
| topk 32,32,1 | 3.618166 | 0.177007 | 0.318859 | 0.184949 | 0.000207 | 4.320146 |
| topk 13,13,13,13,13 | 3.657615 | 0.085338 | 0.886806 | 0.520468 | 0.000497 | 5.181939 |

| Adjacent layouts | Block compare saved ms | SCS saved ms | Matrix compare saved ms | Rank-mask saved ms | Rank-local saved ms | Top-k saved ms |
|---|---:|---:|---:|---:|---:|---:|
| 65 → 32,32,1 | 1.219189 | 0.238522 | -0.318859 | -0.184949 | -0.000207 | 0.967546 |
| 32,32,1 → 13,13,13,13,13 | -0.039449 | 0.091669 | -0.567947 | -0.335519 | -0.000290 | -0.861793 |
