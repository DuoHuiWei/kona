"""Read an archived cut-v3 layout grid, verify trial identities and generate tables."""
import argparse
import csv
import json
from collections import defaultdict
from pathlib import Path
from statistics import mean, median, stdev

REVISION = "c6967c061ac6ab0b83bc4d05352c15f71fac4ca7"
NETWORKS = {"super-dc": "Super-DC", "lan": "LAN", "mid-lan": "Mid-LAN",
            "mid-wan": "Mid-WAN", "wan": "WAN"}
MODES = {"A": ("isolated", 1), "B": ("fused", 1), "D": ("parallel", 2)}
LAYOUTS = (2, 4, 8)
COUNTERS = ("sent_bytes", "theoretical_rounds", "exchange_rounds", "transport_actions",
            "dcf_evaluate_calls", "items")
TIMINGS = ("online_ms", "communication_ms", "local_wall_ms", "dcf_eval_ms",
           "dcf_correction_ms", "dcf_local_ms", "phase_critical_ms")


def verify(condition, message):
    if not condition:
        raise ValueError(message)


def csv_rows(path):
    with path.open(newline="") as stream:
        return list(csv.DictReader(stream))


def write_rows(path, rows):
    fields = list(dict.fromkeys(field for row in rows for field in row))
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def load_json(path):
    return json.loads(path.read_text())


def stats(values):
    return dict(samples=len(values), mean=mean(values), median=median(values),
                sd=stdev(values), min=min(values), max=max(values))


def expected_order():
    return [(net, str(blocks), str(rep), mode) for net in NETWORKS for blocks in LAYOUTS
            for rep, order in enumerate(("ABD", "BDA", "DAB"), 1) for mode in order]


def verify_and_collect(root):
    planned = csv_rows(root / "planned-order.csv")
    execution = csv_rows(root / "execution-order.csv")
    fields = ("network", "blocks", "repeat", "configuration")
    verify([tuple(r[k] for k in fields) for r in planned] == expected_order(),
           "unexpected planned order")
    verify(len(execution) == len(planned), "incomplete execution order")
    identities, inputs = set(), set()
    result_signatures, shapes, counters = {}, {}, {}
    trials, phases, blocks, workers, locals_, warmups = [], [], [], [], [], []
    for index, (task, actual) in enumerate(zip(planned, execution), 1):
        directory = root / "trials" / task["directory"]
        context = directory.name
        verify(str(index) == task["position"] and all(actual[k] == v for k, v in task.items())
               and actual["exit_code"] == "0" and actual["started_utc"] < actual["finished_utc"],
               f"{context}: execution order or status mismatch")
        if index > 1:
            verify(execution[index - 2]["finished_utc"] <= actual["started_utc"],
                   f"{context}: overlapping trials")
        status = load_json(directory / "status.json")
        verify(status["status"] == "COMPLETED" and status["completed_pairs"] == 1
               and status["planned_pairs"] == 1 and status["cleanup"] == [0, 0],
               f"{context}: launcher or cleanup failure")
        manifest = load_json(directory / "manifest.json")
        mode, cores = MODES[task["configuration"]]
        network = task["network"]
        labels = int(task["blocks"])
        layout = ",".join([str(4096 // labels)] * labels)
        verify(manifest["source_revision"] == REVISION and not manifest["worktree_status"]
               and manifest["n"] == 4096 and manifest["k"] == 5
               and manifest["fixture"] == "unique" and manifest["chunking"] == "off"
               and manifest["measurement"] == "performance" and manifest["warmup"] == 1
               and manifest["block_backend"] == "DCF" and manifest["block_execution"] == mode
               and manifest["cores_per_party"] == cores
               and manifest["cpu_groups"] == ([[0, 4], [2, 6]] if cores == 2 else [[0], [2]])
               and manifest["jobs"][0]["layout"] == layout
               and manifest["profile"]["profile"] == network
               and manifest["profile"]["pacing"] == "serialized", f"{context}: manifest mismatch")
        verify(all(manifest["source_sha256"][k] == v
                   for k, v in manifest["verified_container_source_sha256"].items()),
               f"{context}: source provenance mismatch")
        identities.add((tuple(sorted(manifest["source_sha256"].items())),
                        tuple(x.split()[0] for x in manifest["binary_and_material_sha256"])))
        net_checks = load_json(directory / "network-validation.json")
        verify([r["boundary"] for r in net_checks] == ["before", "after"]
               and all(r["profile"] == network and r["pacing"] == "serialized" for r in net_checks),
               f"{context}: network boundary check failed")
        raw_logs = sorted((directory / "raw").glob("*-P[01].log"))
        verify(len(raw_logs) == 2, f"{context}: missing raw party log")
        for log in raw_logs:
            text = log.read_text()
            verify(all(f"\n{key}\n" in text for key in (
                "correctness=PASS", "accounting_check=PASS", "layer_correctness=SKIPPED",
                "checked_block_pairs=0", "rank_correctness=PASS", "warmup_runs=1")),
                f"{context}: missing raw correctness evidence")

        key = dict(task)
        p = csv_rows(directory / "phase_trials.csv")
        phase_index = {row["phase"]: row for row in p}
        top = phase_index["topk"]
        slow = max(range(2), key=lambda i: float(top[f"P{i}_online_ms"]))
        verify(all(int(row["critical_party"]) == slow for row in p)
               and float(top["online_ms"]) == float(top[f"P{slow}_online_ms"]),
               f"{context}: invalid critical party")
        phases.extend(dict(key, **row) for row in p)
        phase_signature = {
            name: tuple(row[field] for field in COUNTERS)
            for name, row in phase_index.items()
        }
        signature_key = (network, labels, "isolated" if mode == "isolated" else "fused")
        batch_fields = ("party", "phase", "layer", "width", "backend", *COUNTERS)
        batch = tuple(tuple(row[k] for k in batch_fields)
                      for row in csv_rows(directory / "batch_trials.csv"))
        signature = (phase_signature, batch)
        verify(shapes.setdefault(signature_key, signature) == signature,
               f"{context}: repeat or fused/parallel shape mismatch")
        same_payload = {k: tuple(row[f] for f in ("items", "sent_bytes", "dcf_evaluate_calls"))
                        for k, row in phase_index.items()}
        verify(counters.setdefault((network, labels), same_payload) == same_payload,
               f"{context}: Isolated and Fused payload or evaluation counts differ")
        one = csv_rows(directory / "execution_trials.csv")
        verify(len(one) == 1, f"{context}: missing fixture evidence")
        record = one[0]
        inputs.add(tuple(record[f"P{i}_{k}"] for i in (0, 1)
                         for k in ("fixture_checksum", "input_share_checksum")))
        checksum_fields = ("fixture_checksum", "input_share_checksum", "candidate_checksum",
                           "candidate_share_checksum", "mask_checksum", "rank_checksum")
        checksums = tuple(record[f"P{i}_{k}"] for i in (0, 1) for k in checksum_fields)
        verify(result_signatures.setdefault((network, labels), checksums) == checksums,
               f"{context}: result or fixture changed")
        warm = csv_rows(directory / "warmup_trials.csv")
        verify([r["party"] for r in warm] == ["0", "1"]
               and all(r["correctness"] == "PASS" and r["accounting"] == "PASS"
                       and all(r[counter] == top[counter] for counter in COUNTERS) for r in warm),
               f"{context}: warmup counts do not match the formal window")
        warmups.extend(dict(key, **row) for row in warm)
        if mode == "isolated":
            details = csv_rows(directory / "isolated_block_trials.csv")
            verify(len(details) == labels and all(int(r["length"]) == 4096 // labels for r in details),
                   f"{context}: missing isolated block records")
            verify(abs(max(float(r["block_critical_ms"]) for r in details)
                       + float(record["terminal_critical_ms"])
                       - float(record["ideal_parallel_estimate_ms"])) < 1e-6,
                   f"{context}: ideal parallel estimate failed closure")
            blocks.extend(dict(key, **row) for row in details)
        if cores == 2:
            workers.extend(dict(key, **row) for row in csv_rows(directory / "worker_trials.csv"))
            locals_.extend(dict(key, **row) for row in csv_rows(directory / "local_trials.csv"))
        trial = dict(key, layout=layout, critical_party=slow)
        for name in ("topk", "block_cong", "block_compare", "scs", "terminal"):
            row = phase_index[name]
            for field in (*TIMINGS, *COUNTERS, "P0_online_ms", "P1_online_ms"):
                trial[f"{name}_{field}"] = float(row[field]) if field.endswith("_ms") else int(row[field])
            trial[f"{name}_dcf_local_critical_ms"] = max(float(row[f"P{i}_dcf_local_ms"]) for i in (0, 1))
        for field in ("serial_block_wall_ms", "serial_topk_wall_ms", "sum_block_critical_ms",
                      "max_block_critical_ms", "terminal_critical_ms", "ideal_parallel_estimate_ms"):
            trial[field] = float(record[field]) if field in record else None
        trials.append(trial)

    verify(len(identities) == 1, "source, binary or cached-material hash changed across grid")
    verify(len(inputs) == 1, "public fixture or its input shares changed across the grid")
    verify(len(trials) == 135 and len(warmups) == 270, "unexpected trial or warmup totals")
    verify((root / "network-final.log").read_text().startswith("qdisc noqueue "),
           "final network shaping was not cleared")
    write_rows(root / "trial-metrics.csv", trials)
    write_rows(root / "phase-breakdown.csv", phases)
    write_rows(root / "isolated-blocks.csv", blocks)
    write_rows(root / "warmup-summary.csv", warmups)
    write_rows(root / "worker-summary.csv", workers)
    write_rows(root / "scheduler-summary.csv", locals_)
    return trials


def summarize(root, trials):
    timings = defaultdict(list)
    pairs = defaultdict(dict)
    key_fields = ("network", "blocks", "configuration")
    for row in trials:
        key = tuple(row[field] for field in key_fields)
        timings[key].append(row)
        pairs[(row["network"], row["blocks"], row["repeat"])][row["configuration"]] = row
    grouped = []
    for key, rows in timings.items():
        for field in rows[0]:
            if field.endswith("_ms") or any(field.endswith("_" + c) for c in COUNTERS):
                values = [r[field] for r in rows if r[field] is not None]
                if values:
                    grouped.append(dict(zip(key_fields, key), metric=field, **stats(values)))
    write_rows(root / "summary.csv", grouped)

    paired = []
    speedups = defaultdict(list)
    for (network, blocks, repeat), configs in pairs.items():
        a, b, d = (configs[mode] for mode in "ABD")
        metric = "topk_online_ms"
        ratios = dict(isolated_over_fused=a[metric] / b[metric],
                      fused_over_parallel2=b[metric] / d[metric],
                      isolated_over_parallel2=a[metric] / d[metric],
                      isolated_ideal_over_fused=a["ideal_parallel_estimate_ms"] / b[metric],
                      isolated_ideal_over_parallel2=a["ideal_parallel_estimate_ms"] / d[metric],
                      dcf_local_fused_over_parallel2=(
                          b["block_compare_dcf_local_critical_ms"] / d["block_compare_dcf_local_critical_ms"]))
        paired.append(dict(network=network, blocks=blocks, repeat=repeat,
                           A_directory=a["directory"], B_directory=b["directory"],
                           D_directory=d["directory"], **ratios))
        for name, value in ratios.items():
            speedups[network, blocks, name].append(value)
    write_rows(root / "paired-speedups.csv", paired)
    write_rows(root / "paired-speedup-summary.csv",
               [dict(network=n, blocks=b, ratio=r, **stats(values))
                for (n, b, r), values in speedups.items()])
    return timings, speedups


def write_overview(root, timings, speedups):
    lines = [
        "# Top-k 在线时间",
        "",
        "时间为双端较慢方的完整在线耗时中位数，单位 ms。加速比由同组试次配对后取中位数。",
        "",
        "| 网络 | 块数 | A 串行 | A 理想估计 | B | D | A / B | B / D | D 胜 B |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for net, label in NETWORKS.items():
        for blocks in map(str, LAYOUTS):
            a, b, d = (timings[(net, blocks, mode)] for mode in MODES)
            times = [median(r["topk_online_ms"] for r in rows) for rows in (a, b, d)]
            a_ideal = median(r["ideal_parallel_estimate_ms"] for r in a)
            ab = speedups[net, blocks, "isolated_over_fused"]
            bd = speedups[net, blocks, "fused_over_parallel2"]
            lines.append(f"| {label} | {blocks} | {times[0]:.2f} | {a_ideal:.2f} | "
                         f"{times[1]:.2f} | {times[2]:.2f} | {median(ab):.3f}× | "
                         f"{median(bd):.3f}× | {sum(ratio > 1 for ratio in bd)}/3 |")
    lines += [
        "",
        "## 通信与工作量",
        "",
        "字节数和交换数均为每方。下列计数在三个重复间一致，B 和 D 的分层形状一致。",
        "",
        "| 网络 | 块数 | 发送 B/方 | A 逻辑轮次 / 交换 | B/D 逻辑轮次 / 交换 | 块 DCF 求值/方 |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for net, label in NETWORKS.items():
        for blocks in map(str, LAYOUTS):
            a, b = (timings[(net, blocks, mode)][0] for mode in "AB")
            lines.append(f"| {label} | {blocks} | {b['topk_sent_bytes']} | "
                         f"{a['topk_theoretical_rounds']} / {a['topk_exchange_rounds']} | "
                         f"{b['topk_theoretical_rounds']} / {b['topk_exchange_rounds']} | "
                         f"{b['block_compare_dcf_evaluate_calls']} |")
    (root / "overview.md").write_text("\n".join(lines) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    trials = verify_and_collect(args.output)
    timings, speedups = summarize(args.output, trials)
    write_overview(args.output, timings, speedups)
    print("PASS: 135 serial pairs, 270 warmup records, source/build/material freeze, "
          "phase accounting and output identity.")


if __name__ == "__main__":
    main()
