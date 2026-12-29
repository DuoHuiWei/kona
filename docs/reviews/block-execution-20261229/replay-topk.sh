#!/usr/bin/env bash
# Run from the review repository root, with the existing kona-dev container.
set -euo pipefail
out=${1:?supply a new output directory}
mkdir "$out"
common=(--profile super-dc --scopes topk --block-backend dcf)
dual=(--block-execution parallel --cores-per-party 2 --p0-cpus 0,4 --p1-cpus 2,6)
for mode in isolated fused parallel; do
    python3 Scripts/run-cut-v3-bench.py "${common[@]}" --n 48 --k 3 --block-sizes 19,17,12 \
        --block-execution "$mode" --output "$out/reference-${mode}-1"
done
python3 Scripts/run-cut-v3-bench.py "${common[@]}" "${dual[@]}" --n 48 --k 3 \
    --block-sizes 19,17,12 --output "$out/reference-parallel-2"
python3 Scripts/run-cut-v3-bench.py "${common[@]}" --block-execution fused --fixture ties --n 65 --k 3 \
    --block-sizes 65 --block-sizes 13,13,13,13,13 --block-sizes 32,32,1 --output "$out/ties-fused"
python3 Scripts/run-cut-v3-bench.py "${common[@]}" "${dual[@]}" --fixture ties --n 65 --k 3 \
    --block-sizes 65 --block-sizes 13,13,13,13,13 --block-sizes 32,32,1 --output "$out/ties-parallel-2"
python3 Scripts/run-cut-v3-bench.py "${common[@]}" --block-execution fused --fixture ties --n 3 --k 1 \
    --block-sizes 2,1 --output "$out/tiny-fused"
python3 Scripts/run-cut-v3-bench.py "${common[@]}" "${dual[@]}" --fixture ties --n 3 --k 1 \
    --block-sizes 2,1 --output "$out/tiny-parallel-2"
for chunking in off on; do
    python3 Scripts/run-cut-v3-bench.py --n 48 --k 3 --block-sizes 48 --block-sizes 19,17,12 \
        --profile super-dc --chunking "$chunking" --output "$out/legacy-$chunking"
done
python3 Scripts/run-comparator-crossover.py --smoke --tests compare1 --widths 8 32 \
    --repeats 1 --output "$out/comparator-regression"
