# Cut-v3

Each trial uses the party with the slower complete online time for all phase times. Positive deltas are savings.

| Layout | Block compare ms | SCS ms | Matrix compare ms | Rank-mask ms | Rank-local ms | Top-k ms |
|---|---:|---:|---:|---:|---:|---:|
| topk 65 | 4.304381 | 1.601347 | 0.000000 | 0.000000 | 0.000000 | 5.934045 |
| topk 32,32,1 | 3.046669 | 1.842852 | 0.228016 | 0.379453 | 0.000308 | 5.523243 |
| topk 13,13,13,13,13 | 3.736086 | 0.373125 | 0.570398 | 0.339091 | 0.000342 | 5.039372 |

| Adjacent layouts | Block compare saved ms | SCS saved ms | Matrix compare saved ms | Rank-mask saved ms | Rank-local saved ms | Top-k saved ms |
|---|---:|---:|---:|---:|---:|---:|
| 65 → 32,32,1 | 1.257712 | -0.241505 | -0.228016 | -0.379453 | -0.000308 | 0.410802 |
| 32,32,1 → 13,13,13,13,13 | -0.689417 | 1.469727 | -0.342382 | 0.040362 | -0.000034 | 0.483871 |
