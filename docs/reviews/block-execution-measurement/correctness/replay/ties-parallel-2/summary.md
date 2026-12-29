# Cut-v3

Each trial uses the party with the slower complete online time for all phase times. Positive deltas are savings.

| Layout | Block compare ms | SCS ms | Matrix compare ms | Rank-mask ms | Rank-local ms | Top-k ms |
|---|---:|---:|---:|---:|---:|---:|
| 65 | 4.218299 | 1.542318 | 0.000000 | 0.000000 | 0.000000 | 5.808348 |
| 32,32,1 | 3.268285 | 0.785300 | 0.280282 | 0.188004 | 0.000176 | 4.550891 |
| 13,13,13,13,13 | 2.889527 | 0.077830 | 0.609821 | 0.390108 | 0.000252 | 3.994028 |

| Adjacent layouts | Block compare saved ms | SCS saved ms | Matrix compare saved ms | Rank-mask saved ms | Rank-local saved ms | Top-k saved ms |
|---|---:|---:|---:|---:|---:|---:|
| 65 → 32,32,1 | 0.950014 | 0.757018 | -0.280282 | -0.188004 | -0.000176 | 1.257457 |
| 32,32,1 → 13,13,13,13,13 | 0.378758 | 0.707470 | -0.329539 | -0.202104 | -0.000076 | 0.556863 |
