# Comparator crossover calibration

Time/bytes: max(P0,P1) per trial. Round arrays retain P0/P1 separately.
Theoretical rounds exclude chunks; actual rounds are exchange_rounds. Compare/swap layer details are in phase_trials.csv.

| Profile | Width | Test | Backend | Trials | Total mean ms | Local mean ms | Communication mean ms | Median ms | SD ms | Bytes/party | Theory P0/P1 | Actual P0/P1 |
|---|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| native | 8 | compare1 | dcf | 1 | 0.485819 | 0.454573 | 0.031246 | 0.485819 | None | 64 | [1]/[1] | [1]/[1] |
| native | 8 | compare1 | pcr | 1 | 0.260119 | 0.019278 | 0.240841 | 0.260119 | None | 560 | [8]/[8] | [8]/[8] |
| native | 32 | compare1 | dcf | 1 | 0.791236 | 0.77025 | 0.020986 | 0.791236 | None | 256 | [1]/[1] | [1]/[1] |
| native | 32 | compare1 | pcr | 1 | 0.171305 | 0.042535 | 0.12877 | 0.171305 | None | 2240 | [8]/[8] | [8]/[8] |
