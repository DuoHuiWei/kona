# Cut-v3

Each trial uses the party with the slower complete online time for all phase times. Positive deltas are savings.

| Layout | Block compare ms | SCS ms | Matrix compare ms | Rank-mask ms | Rank-local ms | Top-k ms |
|---|---:|---:|---:|---:|---:|---:|
| topk 48 | 3.361434 | 1.730772 | 0.000000 | 0.000000 | 0.000000 | 5.116757 |
| terminal 48 | 0.000000 | 0.000000 | 0.000000 | 0.000000 | 0.000000 | 0.003947 |
| topk 19,17,12 | 3.333464 | 1.558841 | 0.333632 | 0.301943 | 0.000242 | 5.552812 |
| terminal 19,17,12 | 0.000000 | 0.000000 | 0.491071 | 0.564938 | 0.000200 | 1.062280 |

| Adjacent layouts | Block compare saved ms | SCS saved ms | Matrix compare saved ms | Rank-mask saved ms | Rank-local saved ms | Top-k saved ms |
|---|---:|---:|---:|---:|---:|---:|
| 48 → 19,17,12 | 0.027970 | 0.171931 | -0.333632 | -0.301943 | -0.000242 | -0.436055 |
| 48 → 19,17,12 | 0.000000 | 0.000000 | -0.491071 | -0.564938 | -0.000200 | -1.058333 |
