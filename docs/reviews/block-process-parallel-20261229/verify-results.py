"""Check ProcessParallel output and counters against genuine Isolated runs."""
import argparse
import csv
import json
from pathlib import Path
from statistics import median

REPO = Path.cwd()
FIELDS = {"sent_bytes": "sent_bytes", "logical_rounds": "theoretical_rounds",
          "exchange_rounds": "exchange_rounds", "transport_actions": "transport_actions",
          "dcf_calls": "dcf_evaluate_calls"}


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


def load(path):
    return json.loads(path.read_text())


def rows(path):
    with path.open(newline="") as file:
        return list(csv.DictReader(file))


def evidence(path, prefix):
    return [dict(item.split("=", 1) for item in line.split()[1:])
            for line in path.read_text().splitlines() if line.startswith(prefix + " ")]


def compare(process, isolated, validation):
    check(load(process / "status.json")["status"] == "PASS", str(process))
    check(load(isolated / "status.json")["status"] == "COMPLETED", str(isolated))
    material = [item.split()[0] for item in load(process / "manifest.json")["binary_and_material_sha256"][1:]]
    reference = [item.split()[0] for item in load(isolated / "manifest.json")["binary_and_material_sha256"][1:]]
    check(material == reference, "cached material identities differ")
    results = load(process / "summary.json")
    formal, warm = (results[key] for key in ("formal", "warmup"))
    phase = {row["phase"]: row for row in rows(isolated / "phase_trials.csv")}
    expected = rows(isolated / "execution_trials.csv")[0]
    input_counts = len(expected["layout"].split(","))
    verify_rows = []
    for p, node in enumerate(formal["parties"]):
        expected_mask = {"candidate_checksum", "candidate_share_checksum", "mask_checksum", "rank_checksum"}
        for window in (formal, warm):
            for key in expected_mask:
                check(window["parties"][p]["pcm_check"][key] == expected[f"P{p}_{key}"],
                      f"{process.name} P{p}: {key} mismatch")
        for item in node["workers"]:
            log = process / "logs" / f"block-{item['block']}-P{p}.log"
            worker, = evidence(log, "PROCESS_WORKER")
            check(worker["fixture_checksum"] == expected[f"P{p}_fixture_checksum"] and
                  worker["input_share_checksum"] == expected[f"P{p}_input_share_checksum"],
                  "fixture or input shares differ")
            verified = evidence(log, "PROCESS_LAYER")
            check(sum(int(r["pairs"]) for r in verified) ==
                  (int(worker["plan_comparisons"]) if validation else 0),
                  "per-layer verification record mismatch")
        check(len(node["workers"]) == input_counts and
              node["total"]["comparisons"] == sum(int(phase[name]["items"]) for name in
                  ("block_compare", "matrix_compare", "rank_mask")), "comparator count mismatch")
        block_reference = rows(isolated / "isolated_block_trials.csv")
        for b, item in enumerate(node["block_counts"]):
            for metric, label in FIELDS.items():
                check(item[metric] == int(block_reference[b][label]),
                      f"{process.name} P{p} block-{b}: {metric} mismatch")
        for metric, label in FIELDS.items():
            check(node["total"][metric] == int(phase["topk"][label]) and
                  int(node["pcm"][metric]) == int(phase["terminal"][label]),
                  f"{process.name} P{p}: {metric} mismatch")
        verify_rows.append(dict(run=process.name, party=p, **node["total"],
                                critical_path_rounds=node["critical_path_logical_rounds"]))
    return verify_rows


def write_csv(path, entries):
    with path.open("w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(entries[0]))
        writer.writeheader()
        writer.writerows(entries)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--include-performance", action="store_true")
    args = parser.parse_args()
    out = args.root
    evidence_rows = []
    for name in ("n32", "n48", "n65", "n64", "ties", "k1"):
        evidence_rows += compare(out / f"{name}-process", out / f"{name}-isolated", True)
    failure = out / "injected-exit"
    exit_status = load(failure / "logs/exit-status.json")
    check(load(failure / "status.json")["status"] == "PASS" and
          exit_status["injected_exit"] and not exit_status["survivors"] and
          len(exit_status["supervisor_terminated"]) == 3 and
          "qdisc noqueue " in (failure / "network-cleanup.log").read_text(), "cleanup check failed")
    print("PASS: 6 paired functional cases, each block's layers and counts, PCM rank/mask/Top-k, injected exit cleanup")
    if args.include_performance:
        baseline = REPO / "docs/reviews/block-layout-grid-20261229/results"
        trials = rows(baseline / "trial-metrics.csv")
        performance = []
        for profile in ("super-dc", "wan"):
            process = out / f"performance-{profile}"
            refs = [r for r in trials if (r["network"], r["blocks"], r["configuration"]) == (profile, "4", "A")]
            check(len(refs) == 3, "missing archived Isolated reference")
            for row in refs:
                compare(process, baseline / "trials" / row["directory"], False)
            current = load(process / "summary.json")["formal"]
            workers = [w for p in current["parties"] for w in p["workers"]]
            overlap_ns = min(w["block_finished_ns"] for w in workers) - max(w["started_ns"] for w in workers)
            check(overlap_ns > 0, "no common overlap across all eight block workers")
            ideal = median(float(r["ideal_parallel_estimate_ms"]) for r in refs)
            performance.append(dict(profile=profile, actual_ms=current["online_ms"],
                isolated_archived_serial_median_ms=median(float(r["topk_online_ms"]) for r in refs),
                isolated_archived_ideal_median_ms=ideal, actual_minus_ideal_ms=current["online_ms"]-ideal,
                actual_over_ideal=current["online_ms"]/ideal, start_skew_ms=current["start_skew_ms"],
                all_workers_block_overlap_ms=overlap_ns/1e6,
                block_ms=current["block_phase_ms"], candidate_collection_tail_ms=current["collection_tail_ms"],
                coordinator_release_tail_ms=current["candidate_barrier_tail_ms"], pcm_wall_ms=current["pcm_wall_ms"],
                **{key: current["parties"][0]["total"][key] for key in ("sent_bytes", "exchange_rounds", "dcf_calls")},
                critical_path_rounds=current["parties"][0]["critical_path_logical_rounds"]))
        write_csv(out / "performance-smokes.csv", performance)
        print("PASS: two performance smoke runs match archived Isolated counts, synthetic inputs and PCM outputs.")
    write_csv(out / "correctness-comparison.csv", evidence_rows)


if __name__ == "__main__":
    main()
