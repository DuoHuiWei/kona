#!/usr/bin/env bash
# Run from the independent review worktree with the existing kona-dev container.
set -euo pipefail

stage=${1:?use correctness or performance}
out=${2:?supply a new study output root}
review=docs/reviews/block-execution-measurement
launcher=(python3 Scripts/run-cut-v3-bench.py --scopes topk --chunking off --block-backend dcf)

config_flags() {
    case $1 in
        A) config=(--block-execution isolated) ;;
        B) config=(--block-execution fused) ;;
        C) config=(--block-execution parallel) ;;
        D) config=(--block-execution parallel --cores-per-party 2 --p0-cpus 0,4 --p1-cpus 2,6) ;;
    esac
}

case "$stage" in
    correctness)
        mkdir "$out"
        {
            git rev-parse HEAD
            git status --short
            lscpu
            lscpu -e=CPU,CORE,SOCKET,ONLINE
            for cpu in 0 2 4 6; do
                for field in physical_package_id core_id thread_siblings_list core_type; do
                    path=/sys/devices/system/cpu/cpu$cpu/topology/$field
                    if [[ -r $path ]]; then printf '%s=%s\n' "$path" "$(cat "$path")"; else printf '%s=UNKNOWN\n' "$path"; fi
                done
            done
            docker exec kona-dev bash -lc 'lscpu; taskset -pc $$; cat /sys/devices/system/cpu/isolated; g++ --version'
        } > "$out/environment.txt"
        bash docs/reviews/block-execution-20261229/replay-topk.sh "$out/replay"
        docker exec kona-dev bash -lc 'cd /usr/src/Garnet && target=$(mktemp) &&
            g++ -std=c++17 -O2 -pthread -I. docs/reviews/block-execution-20261229/executor-smoke.cpp -o "$target" &&
            "$target" && rm "$target"' > "$out/executor-smoke.log" 2>&1
        "${launcher[@]}" --profile super-dc --block-execution isolated --fixture ties --n 65 --k 3 \
            --block-sizes 32,32,1 --output "$out/isolated-short-tail"
        "${launcher[@]}" --profile super-dc --block-execution isolated --fixture ties --n 3 --k 1 \
            --block-sizes 2,1 --output "$out/isolated-k1"
        for id in A B C D; do
            config_flags "$id"
            for warmup in 0 1; do
                "${launcher[@]}" --profile super-dc --n 48 --k 3 --block-sizes 19,17,12 \
                    "${config[@]}" --measurement performance --warmup "$warmup" \
                    --output "$out/mode-$id-warmup-$warmup"
            done
        done
        python3 "$review/study-report.py" correctness "$out" | tee "$out/verification.txt"
        ;;
    performance)
        : "${3:?supply the completed correctness output root}"
        python3 "$review/study-report.py" correctness "$3"
        mkdir "$out"
        printf 'position,network,n,repeat,configuration,directory\n' > "$out/schedule.csv"
        position=0
        orders=(ABDC BCAD CDBA DACB)
        for network in super-dc wan; do
            for n in 1024 4096; do
                width=$((n / 4))
                for repeat in 1 2 3 4; do
                    order=${orders[repeat-1]}
                    for ((i=0; i<4; ++i)); do
                        id=${order:i:1}
                        config_flags "$id"
                        position=$((position + 1))
                        dir=$(printf '%03d-%s-n%d-r%d-%s' "$position" "$network" "$n" "$repeat" "$id")
                        printf '%s,%s,%s,%s,%s,%s\n' "$position" "$network" "$n" "$repeat" "$id" "$dir" >> "$out/schedule.csv"
                        "${launcher[@]}" --profile "$network" --n "$n" --k 5 \
                            --block-sizes "$width,$width,$width,$width" "${config[@]}" \
                            --measurement performance --warmup 1 --output "$out/$dir"
                    done
                done
            done
        done
        python3 "$review/study-report.py" performance "$out"
        ;;
    *) printf 'Unknown stage %s\n' "$stage" >&2; exit 2 ;;
esac
