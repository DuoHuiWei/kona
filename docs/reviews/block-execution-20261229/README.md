# cut-v3 block execution review

Base commit `4fa82311e57c3d386dbf9ddbc97741c1dcbec9f7`.

## Changes in the review branch

The three explicit modes use cached L2 DCF in the block stage with chunking off. Isolated runs the original Cong network block by block on one peer connection. Fused uses the original cross-block batch. Parallel keeps the Fused messages and uses a local range executor for the 63-layer DCF evaluation and result correction after the batched opening. SCS, PCM, vote, distance, transport, thresholds and layout rules use their existing implementations.

Before this task, the benchmark and launcher already had local additions for terminal-only execution and candidate snapshots. Those additions are absent from the base commit. The review branch ports the task-owned hunks, keeps topk as its component scope, accepts `--scopes topk` in the launcher, and emits candidate digests only in the explicit study mode. It leaves out the earlier terminal-only path, share-file I/O and terminal entry timestamps.

## Evidence and reproduction

- `组件验证结论.md` and `reproduction.md` describe the original measurements and scope limits.
- `rank-verified/` retains the original worktree evidence byte for byte, including 22 paired trials, all 44 peer logs, phase and batch accounting, correctness checks, network configuration, and material fingerprints. Those measured source and binary hashes identify the original worktree.
- `rank-verified/reference-isolated-final/isolated_block_trials.csv` and `execution_trials.csv` retain per-block and PCM timing and the idealized estimate. `rank-verified/communication-cross-check.csv` records the cross-mode comparison. The parallel directories contain affinity, task distribution and local CPU/wall-time CSVs.
- `verification.txt` records the original cross-check. The archived commands and verifier in `rank-verified/` cover the original directory layout and terminal-only regression. Repeating the terminal-only/candidate-snapshot commands requires the earlier local feature, outside this submission. PCM within topk is self-contained on this branch.
- `replay-topk.sh` provides the small topk and comparator commands supported on the review branch. They require existing `kona-dev` and locally provisioned cached test keys. This branch contains no key files or datasets. `review-build.log` and `review-dry-run.json` record compilation and a plan-only check of the isolated branch. No new benchmark runs were performed for the submission.
- `component-only-changes.diff` is the original task diff against the pre-task working tree. Its context can show prior code. `FILE_INDEX.tsv` lists the actual review branch changes with line counts against the stated base.
- `executor-smoke.cpp` is the recorded executor test source. The log and `invalid-*.log` preserve exception propagation, reuse, shutdown and rejection evidence.
- The visible CPU groups were P0 0,4 and P1 2,6. The worker records include CPU, core ID and SMT siblings. Host core exclusivity and P/E type were unverified. Four-core measurements and parallel fresh-key DCF are outside this evidence.
