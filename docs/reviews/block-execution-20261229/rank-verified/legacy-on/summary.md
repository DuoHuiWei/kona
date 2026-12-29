# Cut-v3

Each trial uses the party with the slower complete online time for all phase times. Positive deltas are savings.

| Layout | Block compare ms | SCS ms | Matrix compare ms | Rank-mask ms | Rank-local ms | Top-k ms |
|---|---:|---:|---:|---:|---:|---:|
| topk 48 | 4.087637 | 1.009446 | 0.000000 | 0.000000 | 0.000000 | 5.121664 |
| terminal 48 | 0.000000 | 0.000000 | 0.000000 | 0.000000 | 0.000000 | 0.003864 |
| topk 19,17,12 | 3.877795 | 0.704481 | 0.332172 | 0.286717 | 0.000219 | 5.223741 |
| terminal 19,17,12 | 0.000000 | 0.000000 | 0.604407 | 0.211372 | 0.000267 | 0.822629 |

| Adjacent layouts | Block compare saved ms | SCS saved ms | Matrix compare saved ms | Rank-mask saved ms | Rank-local saved ms | Top-k saved ms |
|---|---:|---:|---:|---:|---:|---:|
| 48 → 19,17,12 | 0.209842 | 0.304965 | -0.332172 | -0.286717 | -0.000219 | -0.102077 |
| 48 → 19,17,12 | 0.000000 | 0.000000 | -0.604407 | -0.211372 | -0.000267 | -0.818765 |
