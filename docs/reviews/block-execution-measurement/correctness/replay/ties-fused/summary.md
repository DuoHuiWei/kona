# Cut-v3

Each trial uses the party with the slower complete online time for all phase times. Positive deltas are savings.

| Layout | Block compare ms | SCS ms | Matrix compare ms | Rank-mask ms | Rank-local ms | Top-k ms |
|---|---:|---:|---:|---:|---:|---:|
| 65 | 4.409151 | 1.212955 | 0.000000 | 0.000000 | 0.000000 | 5.651264 |
| 32,32,1 | 4.064785 | 0.630828 | 0.321463 | 0.181237 | 0.000231 | 5.222359 |
| 13,13,13,13,13 | 4.180784 | 0.054084 | 0.692294 | 0.404253 | 0.000404 | 5.353200 |

| Adjacent layouts | Block compare saved ms | SCS saved ms | Matrix compare saved ms | Rank-mask saved ms | Rank-local saved ms | Top-k saved ms |
|---|---:|---:|---:|---:|---:|---:|
| 65 → 32,32,1 | 0.344366 | 0.582127 | -0.321463 | -0.181237 | -0.000231 | 0.428905 |
| 32,32,1 → 13,13,13,13,13 | -0.115999 | 0.576744 | -0.370831 | -0.223016 | -0.000173 | -0.130841 |
