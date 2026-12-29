# Comparator crossover calibration

Time/bytes: max(P0,P1) per trial. Round arrays retain P0/P1 separately.
Theoretical rounds exclude chunks; actual rounds are exchange_rounds. Compare/swap layer details are in phase_trials.csv.

| Profile | Width | Test | Backend | Trials | Total mean ms | Local mean ms | Communication mean ms | Median ms | SD ms | Bytes/party | Theory P0/P1 | Actual P0/P1 |
|---|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| native | 8 | compare1 | dcf | 1 | 0.450987 | 0.433902 | 0.017085 | 0.450987 | None | 64 | [1]/[1] | [1]/[1] |
| native | 8 | compare1 | pcr | 1 | 0.285104 | 0.035834 | 0.24927 | 0.285104 | None | 560 | [8]/[8] | [8]/[8] |
| native | 32 | compare1 | dcf | 1 | 0.781882 | 0.748885 | 0.032997 | 0.781882 | None | 256 | [1]/[1] | [1]/[1] |
| native | 32 | compare1 | pcr | 1 | 0.216684 | 0.036063 | 0.180621 | 0.216684 | None | 2240 | [8]/[8] | [8]/[8] |
