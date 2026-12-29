set -e
run=KNN-experiment-res/cut-v3-execution-validation-20261229/rank-verified
common=(--n 48 --k 3 --block-sizes 19,17,12 --profile super-dc --scopes topk --block-backend dcf)
python3 Scripts/run-cut-v3-bench.py "${common[@]}" --block-execution isolated --output "$run/reference-isolated-final"
python3 Scripts/run-cut-v3-bench.py "${common[@]}" --block-execution fused --output "$run/reference-fused"
python3 Scripts/run-cut-v3-bench.py "${common[@]}" --block-execution parallel --cores-per-party 1 --output "$run/reference-parallel-1"
