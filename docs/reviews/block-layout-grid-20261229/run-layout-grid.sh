#!/usr/bin/env bash
# Run serially from the frozen review worktree with the existing kona-dev.
set -euo pipefail

out=${1:?supply a new output directory}
expected=c6967c061ac6ab0b83bc4d05352c15f71fac4ca7
check_source() {
    test "$(git rev-parse HEAD)" = "$expected"
    git diff --quiet "$expected" --
}
check_source
mkdir "$out"
trials="$out/trials"
mkdir "$trials"
orders=(ABD BDA DAB)
nets=(super-dc lan mid-lan mid-wan wan)
configs=(2 4 8)

{
    git rev-parse HEAD
    git status --short
    lscpu
    for cpu in 0 2 4 6 8 10 12 14; do
        for field in physical_package_id core_id thread_siblings_list core_type; do
            path=/sys/devices/system/cpu/cpu$cpu/topology/$field
            printf '%s=%s\n' "$path" "$([[ -r $path ]] && cat "$path" || printf UNKNOWN)"
        done
    done
    docker exec kona-dev bash -lc 'taskset -pc $$; lscpu -e=CPU,CORE,SOCKET,ONLINE; cat /sys/devices/system/cpu/isolated'
    docker exec kona-dev ps -eo pid,comm,args
    docker exec kona-dev tc qdisc show dev lo
    printf '%s\n' 'FOUR_CORE=SKIPPED: host P/E core mapping and vCPU-to-host-core affinity cannot be verified.'
} > "$out/environment.txt"
qdiscs=$(docker exec kona-dev tc qdisc show dev lo)
if [[ "$qdiscs" != 'qdisc noqueue '* ]]; then
    printf 'Existing shaping on lo: %s\n' "$qdiscs" >&2
    exit 1
fi

schedule="$out/planned-order.csv"
printf 'position,network,blocks,repeat,configuration,directory\n' > "$schedule"
position=0
for network in "${nets[@]}"; do
    for blocks in "${configs[@]}"; do
        for repeat in 1 2 3; do
            order=${orders[repeat-1]}
            for ((i=0; i<3; ++i)); do
                id=${order:i:1}
                position=$((position + 1))
                dir=$(printf '%03d-%s-b%d-r%d-%s' "$position" "$network" "$blocks" "$repeat" "$id")
                printf '%s,%s,%s,%s,%s,%s\n' "$position" "$network" "$blocks" "$repeat" "$id" "$dir" >> "$schedule"
            done
        done
    done
done

printf 'position,network,blocks,repeat,configuration,directory,started_utc,finished_utc,exit_code\n' > "$out/execution-order.csv"
while IFS=, read -r position network blocks repeat id dir; do
    [[ "$position" != position ]] || continue
    check_source
    case "$id" in
        A) config=(--block-execution isolated) ;;
        B) config=(--block-execution fused) ;;
        D) config=(--block-execution parallel --cores-per-party 2 --p0-cpus 0,4 --p1-cpus 2,6) ;;
    esac
    width=$((4096 / blocks))
    layout=$width
    for ((i=1; i<blocks; ++i)); do layout+=,$width; done
    started=$(date -u +%FT%T.%NZ)
    printf '\nTRIAL %s / 135 %s\n' "$position" "$dir" | tee -a "$out/launcher.log"
    rc=0
    python3 Scripts/run-cut-v3-bench.py --n 4096 --k 5 --scopes topk --block-sizes "$layout" \
        --profile "$network" --chunking off --block-backend dcf "${config[@]}" \
        --measurement performance --warmup 1 --output "$trials/$dir" \
        2>&1 | tee -a "$out/launcher.log" || rc=$?
    finished=$(date -u +%FT%T.%NZ)
    printf '%s,%s,%s,%s,%s,%s,%s,%s,%s\n' "$position" "$network" "$blocks" "$repeat" "$id" \
        "$dir" "$started" "$finished" "$rc" >> "$out/execution-order.csv"
    ((rc == 0)) || exit "$rc"
done < "$schedule"
check_source
docker exec kona-dev tc qdisc show dev lo > "$out/network-final.log"
