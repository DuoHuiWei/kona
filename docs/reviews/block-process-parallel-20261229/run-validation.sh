#!/usr/bin/env bash
set -euo pipefail
out=${1:?supply a new result directory}
mkdir "$out"
process=(python3 Scripts/run-block-process-bench.py)
isolated=(python3 Scripts/run-cut-v3-bench.py --scopes topk --block-execution isolated --block-backend dcf --chunking off --warmup 1)
for spec in 'n32 32 3 16,16 unique' 'n48 48 3 12,12,12,12 unique' \
            'n65 65 3 16,16,16,17 unique' 'n64 64 5 16,16,16,16 unique' \
            'ties 65 3 16,16,16,17 ties' 'k1 3 1 2,1 ties'; do
    read -r name n k layout fixture <<< "$spec"
    "${process[@]}" --k "$k" --layout "$layout" --fixture "$fixture" --profile super-dc \
        --output "$out/$name-process"
    "${isolated[@]}" --n "$n" --k "$k" --block-sizes "$layout" --fixture "$fixture" --profile super-dc \
        --output "$out/$name-isolated"
done
"${process[@]}" --k 3 --layout 16,16 --profile super-dc --inject-exit --output "$out/injected-exit"
python3 "${KONA_PROCESS_VERIFY:?provide path to verify-results.py}" "$out"
for network in super-dc wan; do
    "${process[@]}" --k 5 --layout 1024,1024,1024,1024 --profile "$network" \
        --measurement performance --output "$out/performance-$network"
done
python3 "$KONA_PROCESS_VERIFY" "$out" --include-performance
