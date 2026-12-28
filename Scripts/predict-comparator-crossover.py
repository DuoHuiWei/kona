#!/usr/bin/env python3
"""Freeze primitive-only predictions or report against completed compare1 runs."""

import argparse
import csv
import hashlib
import json
import math
from pathlib import Path
import shlex

from kona_network_validation import DEFAULT_PACING, NETWORK_CONFIG, network_contract

PROFILES = ("super-dc", "lan", "mid-lan", "mid-wan", "wan")


def rows(path):
    with path.open(newline="") as handle:
        return list(csv.DictReader(handle))


def save_csv(path, data):
    with path.open("x", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(data[0]))
        writer.writeheader()
        writer.writerows(data)


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def parse_quantity(value, scales):
    unit = next(unit for unit in sorted(scales, key=len, reverse=True) if value.endswith(unit))
    return float(value[:-len(unit)]) * scales[unit]


def positive(value):
    value = float(value)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("expected a finite positive value")
    return value


def per_profile(entries):
    result = {}
    for entry in entries:
        profile, sep, value = entry.partition("=")
        if not sep or profile not in PROFILES or profile in result:
            raise ValueError(f"Invalid or duplicate --tau-ms value {entry!r}")
        result[profile] = positive(value) * 1e6
    return result


def load_costs(summary, width, smoke):
    needed = {"xor1", "xor64", "and1", "and64", "add", "sub", "mul", "ext", "g", "conv", "seed_encode"}
    costs = [{}, {}]
    summary_rows = rows(summary)
    for row in summary_rows:
        if row["mode"] != "batch" or int(row["width"]) != width:
            continue
        party = int(row["party"])
        if party not in (0, 1) or int(row["cpu"]) != 2 * party or row["operation"] in costs[party]:
            raise ValueError("Invalid CPU mapping or duplicate summary row")
        if bool(int(row["smoke"])) != smoke:
            raise ValueError("Use --smoke-costs only for diagnostic smoke input")
        if not smoke and int(row["trials"]) < 20:
            raise ValueError("Formal costs require at least 20 trials per condition")
        costs[party][row["operation"]] = positive(row["median_ns_per_op"])
    if any(needed != set(c) for c in costs):
        raise ValueError("Incomplete cost summary for the requested batch size and both CPUs")
    return costs


def evaluate_stages(stages, costs):
    result = {}
    for stage, pair in stages.items():
        times = [sum(n * costs[j][op] for op, n in counts.items()) for j, counts in enumerate(pair)]
        result[stage] = dict(counts=pair, party_ns=times, critical_ns=max(times))
    return dict(stages=result, critical_ns=sum(stage["critical_ns"] for stage in result.values()),
                party_ns=[sum(stage["party_ns"][j] for stage in result.values()) for j in (0, 1)])


def theoretical(args, costs):
    lp, ld, ell, lam = args.ppc_bits, args.dcf_depth, args.ring_bits, args.seed_bits
    costs = [dict(c, addsub=(1 - args.sub_fraction) * c["add"] + args.sub_fraction * c["sub"])
             for c in costs]
    # The equations supply aggregate counts. Use phase-aligned maxima with
    # carry levels of common party ratio and group outer ring work with B2A.
    ppc = {
        "input_extract": [dict(xor1=2 * lp, ext=ell)] * 2,
        "carry_tree": [dict(xor1=(7 - j) * (3 * lp - 3), and1=(3 - j) * (3 * lp - 3))
                       for j in (0, 1)],
        "ring_work": [dict(addsub=10 + j, mul=2 + j) for j in (0, 1)],
    }
    dcf = {
        "outer_input": [dict(addsub=2)] * 2,
        "after_exchange": [
            dict(xor1=8 * ld * (lam + 1) + 4 * ld * ell,
                 and1=6 * ld * (lam + 1) + (4 * ld + 2) * ell,
                 addsub=4 * ld + 8 + eta, ext=2 * ld + 1, g=2 * ld, conv=4 * ld + 2)
            for eta in args.eta
        ],
    }
    effective_prg = [(2 * ld * c["g"] + (4 * ld + 2) * c["conv"]) / (6 * ld + 2)
                     for c in costs]
    return dict(ppc=evaluate_stages(ppc, costs), dcf=evaluate_stages(dcf, costs),
                ppc_bits_per_party=6 * lp - 6 + 2 * ell, dcf_bits_per_party=ell,
                ppc_rounds=(lp - 1).bit_length() + 2, dcf_rounds=1,
                prg_eff_ns_per_op=effective_prg)


def implementation(args, costs):
    # Fixed to compare1: low63 shifted by one, L2 B2A, two cached 63-level DCF evaluations.
    depth = 63
    distances = [1, 2, 4, 8, 16, 32]
    endpoint_bytes = [(64 // (2 * distance) + 7) // 8 for distance in distances]
    ppc_payload = [16] + [4 * n for n in endpoint_bytes[:-1]] + [2 * endpoint_bytes[-1], 16]
    ppc = {
        "before_generate_exchange": [dict(sub=1, and64=1, ext=1, xor64=1)] * 2,
        "generate_to_first_prefix": [dict(xor64=2, and64=5 - j) for j in (0, 1)],
        **{f"prefix_distance_{d}_to_next_exchange": [
            dict(xor64=5, and64=(5 if d == 16 else 6) + 2 * (1 - j)) for j in (0, 1)]
           for d in distances[:-1]},
        "root_to_b2a_exchange": [dict(xor64=3, and64=1 - j, ext=2, xor1=1) for j in (0, 1)],
        "after_b2a_exchange": [dict(add=3, sub=1, mul=j) for j in (0, 1)],
    }
    dcf = {
        "before_open_exchange": [dict(add=1, sub=1)] * 2,
        "after_open_exchange": [
            dict(xor64=4 * depth, xor1=4 * depth, ext=2 * depth + 1, g=2 * depth,
                 conv=4 * depth + 2, seed_encode=6 * depth,
                 add=2 + (2 - j) * (2 * depth + 2) + eta,
                 sub=2 + j * (2 * depth + 2)) for j, eta in enumerate(args.eta)
        ],
    }
    return dict(ppc=evaluate_stages(ppc, costs), dcf=evaluate_stages(dcf, costs),
                ppc_bits_per_party=8 * sum(ppc_payload), dcf_bits_per_party=64,
                ppc_rounds=len(ppc_payload), dcf_rounds=1, ppc_payload_bytes=ppc_payload,
                dcf_payload_bytes=[8], ppc_effective_carry_bits=63, ppc_word_bits=64,
                dcf_depth=depth, dcf_seed_significant_bits=64, dcf_seed_buffer_bits=128,
                material="PPC existing L2 zero triples; DCF existing cached file material",
                endpoint_compact_calls=[8, 8, 8, 8, 8, 4],
                endpoint_expand_calls=[2, 2, 2, 2, 2, 1],
                excluded="endpoint compact/expand, packing/unpacking, padding/shifts, selection, "
                         "constant doubling, buffer management, bigint conversion, transport framing")


def predict(model, beta, tau):
    denominator = (model["dcf"]["critical_ns"] - model["ppc"]["critical_ns"]
                   - (model["ppc_bits_per_party"] - model["dcf_bits_per_party"]) / beta)
    numerator = (model["ppc_rounds"] - model["dcf_rounds"]) * tau
    if denominator <= 0 or numerator <= 0:
        return denominator, None
    return denominator, numerator / denominator


def suggested_widths(threshold):
    if threshold is None or not 1 <= threshold <= 1_000_000:
        return []
    return sorted({min(1_000_000, max(1, round(threshold * f)))
                   for f in (0.6, 0.8, 0.9, 1, 1.1, 1.25, 1.5)})


def freeze(args):
    if not 1 <= args.ppc_bits <= args.ring_bits or not 1 <= args.dcf_depth <= args.ring_bits:
        raise ValueError("PPC bits and DCF depth must each be in [1, ring bits]")
    if not 1 <= args.ring_bits <= 64 or args.seed_bits < 1:
        raise ValueError("Ring bits must be in [1, 64], and seed bits must be positive")
    if args.ring_bits != 64 and not args.allow_ring_proxy:
        raise ValueError("A narrower ring requires explicit --allow-ring-proxy for Z2<64> costs")
    if not 0 <= args.sub_fraction <= 1:
        raise ValueError("--sub-fraction must be between 0 and 1")
    overrides = per_profile(args.tau_ms)
    costs = load_costs(args.summary, args.width, args.smoke_costs)
    theory, source = theoretical(args, costs), implementation(args, costs)
    predictions, contracts = [], {}
    for profile in PROFILES:
        config = NETWORK_CONFIG[profile]
        contracts[profile] = network_contract(profile, DEFAULT_PACING)
        beta = parse_quantity(config["rate"], {"gbit": 1, "mbit": 1e-3, "kbit": 1e-6, "bit": 1e-9})
        delay = parse_quantity(config["delay"], {"ms": 1e6, "us": 1e3, "s": 1e9})
        tau = overrides.get(profile, delay)
        d_theory, t_theory = predict(theory, beta, tau)
        d_source, t_source = predict(source, beta, tau)
        predictions.append(dict(network=profile, rate_bits_per_ns=beta, one_way_delay_ns=delay,
                                tau_ns=tau, tau_basis="explicit" if profile in overrides else "ideal_full_duplex_one_way",
                                theoretical_denominator_ns=d_theory, theoretical_threshold=t_theory,
                                theoretical_status="positive_crossing" if t_theory is not None else "no_positive_crossing",
                                implementation_partial_denominator_ns=d_source, implementation_partial_threshold=t_source,
                                implementation_partial_status="positive_crossing" if t_source is not None else "no_positive_crossing",
                                widths=suggested_widths(t_theory)))
    result = dict(summary_sha256=sha256(args.summary), model_script_sha256=sha256(Path(__file__)),
                  smoke_costs=args.smoke_costs, batch_width=args.width, primitive_medians_ns=costs,
                  parameters=dict(ppc_bits=args.ppc_bits, dcf_depth=args.dcf_depth, ring_bits=args.ring_bits,
                                  seed_bits=args.seed_bits, eta_p0=args.eta[0], eta_p1=args.eta[1],
                                  sub_fraction=args.sub_fraction, allow_ring_proxy=args.allow_ring_proxy),
                  network_contracts=contracts, theory=theory, implementation_partial=source,
                  predictions=predictions)
    args.output.mkdir(parents=True)
    with (args.output / "prediction.json").open("x") as handle:
        json.dump(result, handle, indent=2, allow_nan=False)
        handle.write("\n")
    save_csv(args.output / "prediction.csv", predictions)
    commands = []
    for prediction in predictions:
        if prediction["widths"] and not args.smoke_costs:
            words = ["python3", "Scripts/run-comparator-crossover.py", "--tests", "compare1",
                     "--profiles", prediction["network"], "--pacing", DEFAULT_PACING,
                     "--repeats", "5", "--widths", *map(str, prediction["widths"]),
                     "--output", str(args.output / f"compare1-{prediction['network']}")]
            commands.append(shlex.join(words))
    (args.output / "compare1-commands.txt").write_text("\n".join(commands) + "\n")


def stable_bracket(group, statistic):
    sequence = sorted((int(r["width"]), float(r[f"{statistic}_dcf_minus_pcr"])) for r in group)
    if any(not math.isfinite(delta) for _, delta in sequence):
        raise ValueError("Non-finite measured timing difference")
    negative = [w for w, delta in sequence if delta < 0]
    positive = [w for w, delta in sequence if delta > 0]
    if len(negative) >= 2 and len(positive) >= 2 and max(negative) < min(positive):
        return max(negative), min(positive)
    return None


def validate(args):
    frozen = json.loads(args.prediction.read_text())
    if frozen["smoke_costs"]:
        raise ValueError("Smoke predictions are ineligible for formal validation")
    by_profile = {}
    sources = []
    comparison_identity = None
    for directory in args.runs:
        manifest = json.loads((directory / "manifest.json").read_text())
        status = json.loads((directory / "status.json").read_text())
        if (manifest["tests"] != ["compare1"] or manifest["smoke"]
                or status["status"] != "COMPLETED"):
            raise ValueError(f"Expected a completed shaped compare1-only run: {directory}")
        if (directory / "manifest.json").stat().st_mtime_ns < args.prediction.stat().st_mtime_ns:
            raise ValueError(f"Expected run to postdate the frozen prediction: {directory}")
        identity = {key: manifest[key] for key in ("binary_sha256", "source_sha256", "key_source")}
        if comparison_identity is None:
            comparison_identity = identity
        elif identity != comparison_identity:
            raise ValueError("Compare1 runs must share the same source, binary and material directory")
        paired = directory / "paired_comparison.csv"
        sources.append(dict(run=str(directory), paired_sha256=sha256(paired)))
        for profile, contract in manifest["network_contracts"].items():
            if profile not in PROFILES or contract != frozen["network_contracts"][profile]:
                raise ValueError(f"Network contract mismatch for {profile} in {directory}")
            if profile in by_profile:
                raise ValueError(f"Expected one complete run per profile, found duplicate {profile}")
            by_profile[profile] = []
        independent_jobs = {}
        for job in manifest["jobs"]:
            key = (job["profile"], int(job["width"]))
            independent_jobs.setdefault(key, set()).add(job["trial"])
        for row in rows(paired):
            key = (row["profile"], int(row["width"]))
            if (row["test"] != "compare1" or int(row["samples"]) < 3
                    or len(independent_jobs.get(key, ())) < 3):
                raise ValueError("Expected compare1 and at least three independent samples per width")
            by_profile[row["profile"]].append(row)
    report = []
    for prediction in frozen["predictions"]:
        profile = prediction["network"]
        group = by_profile.get(profile, [])
        if len({row["width"] for row in group}) != len(group):
            raise ValueError(f"Duplicate paired width for {profile}")
        threshold = prediction["theoretical_threshold"]
        for statistic in ("mean_ms", "median_ms"):
            bracket = stable_bracket(group, statistic)
            interval = f"[{bracket[0]}, {bracket[1]}]" if bracket else ""
            relative_error = (f"[{threshold/bracket[1]-1:+.2%}, {threshold/bracket[0]-1:+.2%}]"
                              if bracket and threshold is not None else "")
            notes = ("stable sign bracket" if bracket else "no stable sign bracket" if group else "pending")
            report.append(dict(network=profile, predicted_threshold=threshold, statistic=statistic,
                               measured_interval=interval, relative_error=relative_error, notes=notes))
    args.output.mkdir(parents=True)
    save_csv(args.output / "validation.csv", report)
    lines = ["| Network | Predicted Threshold | Statistic | Measured Interval | Relative Error | Notes |",
             "|---|---:|---|---|---|---|"]
    for row in report:
        values = dict(row)
        values["predicted_threshold"] = (f"{row['predicted_threshold']:.2f}"
                                         if row["predicted_threshold"] is not None else "No positive crossing")
        lines.append("| " + " | ".join(map(str, values.values())) + " |")
    (args.output / "validation.md").write_text("\n".join(lines) + "\n")
    (args.output / "validation-inputs.json").write_text(json.dumps(
        dict(prediction_sha256=sha256(args.prediction), compare1_identity=comparison_identity,
             compare1_runs=sources), indent=2) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    pred = sub.add_parser("predict")
    pred.add_argument("--summary", required=True, type=Path)
    pred.add_argument("--output", required=True, type=Path)
    pred.add_argument("--width", required=True, type=int)
    pred.add_argument("--ppc-bits", required=True, type=int)
    pred.add_argument("--dcf-depth", required=True, type=int)
    pred.add_argument("--ring-bits", type=int, default=64)
    pred.add_argument("--seed-bits", type=int, default=128)
    pred.add_argument("--eta", type=int, nargs=2, choices=(0, 1), required=True, metavar=("P0", "P1"))
    pred.add_argument("--sub-fraction", type=float, default=0.5)
    pred.add_argument("--tau-ms", action="append", default=[], metavar="PROFILE=MS")
    pred.add_argument("--allow-ring-proxy", action="store_true")
    pred.add_argument("--smoke-costs", action="store_true")
    report = sub.add_parser("validate")
    report.add_argument("--prediction", required=True, type=Path)
    report.add_argument("--runs", nargs="+", required=True, type=Path)
    report.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        (freeze if args.command == "predict" else validate)(args)
    except (ValueError, argparse.ArgumentTypeError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
