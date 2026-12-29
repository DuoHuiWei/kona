"""Verify component evidence and summarize the predeclared balanced pilot."""
import argparse
import csv
import json
import statistics
from collections import defaultdict
from pathlib import Path

COUNTERS = ("sent_bytes", "theoretical_rounds", "exchange_rounds", "transport_actions",
            "dcf_evaluate_calls", "items")
RESULTS = ("fixture_checksum", "input_share_checksum", "candidate_checksum",
           "candidate_share_checksum", "mask_checksum", "rank_checksum", "rank_correctness")
CONFIGS = dict(A="isolated-1", B="fused-1", C="parallel-1", D="parallel-2")


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def rows(directory, name):
    with (directory / name).open(newline="") as stream:
        return list(csv.DictReader(stream))


def write_rows(directory, name, data):
    with (directory / name).open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(data[0]))
        writer.writeheader()
        writer.writerows(data)


def read_json(path):
    return json.loads(path.read_text())


def completed(directory, expected):
    status = read_json(directory / "status.json")
    count = status.get("completed_pairs", status.get("completed"))
    require(status["status"] == "COMPLETED" and count == expected and not any(status["cleanup"]),
            f"incomplete run {directory}")
    require(len(list((directory / "raw").glob("*-P[01].log"))) == 2 * expected,
            f"missing raw logs in {directory}")


def signature(table, fields):
    return [tuple(row[field] for field in fields) for row in table]


def result(directory, extra=()):
    fields = ("layout", *(f"P{party}_{field}" for party in (0, 1) for field in (*RESULTS, *extra)))
    return signature(rows(directory, "execution_trials.csv"), fields)


def batches(directory):
    return signature(rows(directory, "batch_trials.csv"),
                     ("layout", "trial", "party", "phase", "layer", "width", "backend", *COUNTERS))


def phases(directory):
    return signature(rows(directory, "phase_trials.csv"), ("layout", "trial", "phase", *COUNTERS))


def identity(directory):
    manifest = read_json(directory / "manifest.json")
    return ([item.split()[0] for item in manifest["binary_and_material_sha256"]],
            manifest["verified_container_source_sha256"], manifest["source_revision"])


def correctness(root):
    replay = root / "replay"
    references = dict(A="reference-isolated-1", B="reference-fused-1",
                      C="reference-parallel-1", D="reference-parallel-2")
    expected = {**dict.fromkeys(references.values(), 1), "ties-fused": 3, "ties-parallel-2": 3,
                "tiny-fused": 1, "tiny-parallel-2": 1, "legacy-off": 2, "legacy-on": 2,
                "comparator-regression": 2}
    for name, count in expected.items():
        completed(replay / name, count)
    smoke = (root / "executor-smoke.log").read_text()
    require("PASS: range split, worker exception, zero/underfilled range, reuse and shutdown" in smoke,
            "executor regression failed")
    baseline = replay / references["B"]
    for config, name in references.items():
        reference = replay / name
        require(result(reference) == result(baseline), f"{config} reference result mismatch")
        require(identity(reference) == identity(baseline), f"{config} reference identity mismatch")
        if config != "A":
            require(batches(reference) == batches(baseline), f"{config} fused batch mismatch")
            require(result(reference, ("layer_checksum",)) == result(baseline, ("layer_checksum",)),
                    f"{config} layer snapshot mismatch")
        for warmup in (0, 1):
            run = root / f"mode-{config}-warmup-{warmup}"
            completed(run, 1)
            require(result(run) == result(reference), f"{run} output mismatch")
            require(batches(run) == batches(reference) and phases(run) == phases(reference),
                    f"{run} communication or evaluation mismatch")
            require(identity(run) == identity(reference), f"{run} materials or source mismatch")
            evidence = rows(run, "execution_trials.csv")[0]
            for party in (0, 1):
                require(evidence[f"P{party}_layer_correctness"] == "SKIPPED" and
                        evidence[f"P{party}_checked_block_pairs"] == "0", f"{run} has validation snapshots")
    for prefix in ("ties", "tiny"):
        fused, parallel = (replay / f"{prefix}-{mode}" for mode in ("fused", "parallel-2"))
        require(result(fused, ("layer_checksum",)) == result(parallel, ("layer_checksum",)) and
                batches(fused) == batches(parallel) and identity(fused) == identity(parallel),
                f"{prefix}: fused/parallel mismatch")
    for iso, reference, layout in (("isolated-short-tail", "ties-fused", "32,32,1"),
                                   ("isolated-k1", "tiny-fused", "2,1")):
        run = root / iso
        completed(run, 1)
        require(result(run) == [row for row in result(replay / reference) if row[0] == layout],
                f"{iso}: mismatched candidate, rank or mask")
        require(identity(run) == identity(baseline), f"{iso}: source or materials mismatch")
    odd = rows(replay / "ties-parallel-2", "batch_trials.csv")
    tiny = rows(replay / "tiny-parallel-2", "worker_trials.csv")
    require(any(row["phase"] == "block_compare" and int(row["width"]) % 2 for row in odd),
            "missing uneven worker range")
    require(any(row["worker"] == "1" and row["items"] == "0" for row in tiny),
            "missing underfilled worker range")
    legacy = replay / "legacy-off"
    require(batches(legacy) == batches(replay / "legacy-on") and
            {row["backend"] for row in rows(legacy, "batch_trials.csv")} >= {"PCR", "DCF"},
            "legacy automatic comparator selection or chunking changed")
    print("PASS: 18 original pairs, 2 Isolated edge pairs, 8 mode/warmup pairs and executor smoke")
    print("PASS: exact candidates, ranks and masks, per-layer accounting, material/build identities,")
    print("      Fused/Parallel batch equivalence, affinity, legacy automatic selection and compare1")
    print("EXCLUDED: four terminal-only historical pairs rely on changes outside this branch")


def phase_metrics(directory):
    metric = {}
    for row in rows(directory, "phase_trials.csv"):
        name = row["phase"]
        if name not in ("topk", "block_cong", "block_compare", "scs", "terminal"):
            continue
        for field in ("online_ms", "P0_online_ms", "P1_online_ms", "phase_critical_ms",
                      "dcf_eval_ms", "dcf_correction_ms", "dcf_local_ms", "communication_ms",
                      "local_wall_ms", *COUNTERS):
            metric[f"{name}_{field}"] = float(row[field])
        metric[f"{name}_dcf_local_critical_ms"] = max(float(row[f"P{p}_dcf_local_ms"]) for p in (0, 1))
    for item in rows(directory, "warmup_trials.csv"):
        metric[f"warmup_P{item['party']}_ms"] = float(item["online_ms"])
    execution = rows(directory, "execution_trials.csv")[0]
    for p in (0, 1):
        metric[f"setup_P{p}_ms"] = float(execution[f"P{p}_setup_ms"])
    for field in ("serial_block_wall_ms", "sum_block_critical_ms", "max_block_critical_ms",
                  "terminal_critical_ms", "ideal_parallel_estimate_ms"):
        metric[field] = float(execution[field]) if field in execution else None
    for p in (0, 1):
        for field in ("stages", "dispatch_ms", "wait_ms", "wall_ms"):
            metric[f"scheduler_P{p}_{field}"] = None
    local = rows(directory, "local_trials.csv") if (directory / "local_trials.csv").exists() else []
    for row in local:
        for field in ("stages", "dispatch_ms", "wait_ms", "wall_ms"):
            metric[f"scheduler_P{row['party']}_{field}"] = float(row[field])
    return metric


def performance(root):
    schedule = rows(root, "schedule.csv")
    orders = ("ABDC", "BCAD", "CDBA", "DACB")
    expected = [(net, str(n), str(rep), config) for net in ("super-dc", "wan")
                for n in (1024, 4096) for rep, order in enumerate(orders, 1) for config in order]
    require(signature(schedule, ("network", "n", "repeat", "configuration")) == expected,
            "schedule does not match the declared 64-trial balanced design")
    raw, groups, paired, reference = [], defaultdict(list), defaultdict(dict), {}
    build = None
    for index, trial in enumerate(schedule, 1):
        net, n, rep, config = (trial[k] for k in ("network", "n", "repeat", "configuration"))
        directory = root / trial["directory"]
        completed(directory, 1)
        require(int(trial["position"]) == index, "schedule positions are out of order")
        current = identity(directory)
        if build is None:
            build = current
        require(current == build, f"build/material mismatch in {directory}")
        manifest = read_json(directory / "manifest.json")
        require(manifest["measurement"] == "performance" and manifest["warmup"] == 1 and
                manifest["fixture"] == "unique" and manifest["chunking"] == "off" and
                manifest["n"] == int(n) and manifest["k"] == 5 and
                manifest["profile"]["profile"] == net and manifest["profile"]["pacing"] == "serialized" and
                f"{manifest['block_execution']}-{manifest['cores_per_party']}" == CONFIGS[config],
                f"wrong experiment settings in {directory}")
        require(manifest["jobs"][0]["layout"] == ",".join([str(int(n) // 4)] * 4),
                f"wrong layout in {directory}")
        shape = phases(directory)
        sig = (result(directory), shape, batches(directory))
        grouping = (net, n, "A" if config == "A" else "fused")
        require(reference.setdefault(grouping, sig) == sig, f"repeat/result/shape mismatch in {directory}")
        metric = phase_metrics(directory)
        groups[(net, n, config)].append(metric)
        paired[(net, n, rep)][config] = metric
        raw.append(dict(trial, **metric))
    for net in ("super-dc", "wan"):
        for n in ("1024", "4096"):
            require(reference[(net, n, "A")][0] == reference[(net, n, "fused")][0],
                    f"isolated/fused result mismatch for {net}/{n}")
    write_rows(root, "pilot-trials.csv", raw)
    summary = []
    for (network, n, config), trials in groups.items():
        for metric in trials[0]:
            values = [trial[metric] for trial in trials if trial[metric] is not None]
            if values:
                summary.append(dict(network=network, n=n, configuration=config, metric=metric,
                                    samples=len(values), mean=statistics.mean(values),
                                    median=statistics.median(values), sd=statistics.stdev(values),
                                    min=min(values), max=max(values)))
    write_rows(root, "pilot-summary.csv", summary)

    ratios = []
    for (network, n, repeat), configs in paired.items():
        a, b, c, d = (configs[key] for key in "ABCD")
        topk = "topk_online_ms"
        dcf = "block_compare_dcf_local_critical_ms"
        ratios.append(dict(network=network, n=n, repeat=repeat, fused_vs_isolated=a[topk]/b[topk],
                           ideal_estimate_over_fused=a["ideal_parallel_estimate_ms"]/b[topk],
                           parallel2_vs_fused=b[topk]/d[topk], parallel2_vs_parallel1=c[topk]/d[topk],
                           parallel1_over_fused_pct=100*(c[topk]/b[topk]-1),
                           dcf_local_parallel2_vs_parallel1=c[dcf]/d[dcf],
                           dcf_local_efficiency=c[dcf]/(2*d[dcf])))
    write_rows(root, "pilot-paired-ratios.csv", ratios)
    print("PASS: 64 balanced trials with equal build/material identities and matching exact outputs")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("correctness", "performance"))
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    {"correctness": correctness, "performance": performance}[args.stage](args.root)


if __name__ == "__main__":
    main()
