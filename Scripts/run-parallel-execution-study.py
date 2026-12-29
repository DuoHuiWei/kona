#!/usr/bin/env python3
"""Schedule the component-only cut-v3 parallel execution study."""
import argparse
import csv
from datetime import datetime, timezone
import fcntl
import hashlib
import json
from pathlib import Path
import subprocess as sp
import sys

from kona_network_validation import STUDY_NETWORK_CONFIG

ROOT = Path(__file__).resolve().parents[1]
LAYOUT2 = "2048,2048"
LAYOUT3 = "1366,1365,1365"
LAYOUT4 = "1024,1024,1024,1024"
THREE = ("super-dc", "mid-lan", "wan")
FIVE = ("super-dc", "lan", "mid-lan", "mid-wan", "wan")
FACTORS = ("lan", "low-bw-low-delay", "high-bw-high-delay", "wan")
DESIGN = {
    "A": ((LAYOUT2, FIVE, ("process",)), (LAYOUT3, THREE, ("isolated", "process"))),
    "B": (("1536,1024,1024,512", THREE, ("isolated", "process")),
          ("2048,1024,512,512", THREE, ("isolated", "process"))),
    "C": ((LAYOUT2, THREE, ("parallel", "process")), (LAYOUT4, THREE, ("parallel", "process"))),
    "D": (("256,256,256,256", THREE, ("isolated", "process")),
          ("4096,4096,4096,4096", THREE, ("isolated", "process"))),
    "E": ((LAYOUT4, FACTORS, ("isolated", "fused", "process")),),
}
DIRECTORIES = dict(A="stage-A-block-count", B="stage-B-load-balance",
                   C="stage-C-equal-resources", D="stage-D-data-scale", E="stage-E-network-factors")
NAMES = dict(isolated="Isolated", fused="Fused", parallel="ThreadParallel", process="ProcessParallel")


def make_plan(args):
    plan = []
    for stage in (DESIGN if args.stage == "all" else (args.stage,)):
        job_groups = DESIGN[stage]
        if args.layout:
            job_groups = [(args.layout, job_groups[0][1], job_groups[0][2])]
        for rep in range(1, args.repeats + 1):
            for original, profiles, schemes in job_groups:
                if args.n and not args.layout:
                    count = len(original.split(","))
                    if len(set(original.split(","))) != 1 or args.n % count:
                        raise ValueError("--n needs --layout for uneven blocks")
                    layout = ",".join([str(args.n // count)] * count)
                else:
                    layout = original
                lengths = tuple(map(int, layout.split(",")))
                if min(lengths) < 1 or not 2 <= len(lengths) <= 4 or args.k > sum(lengths):
                    raise ValueError("invalid study layout or k")
                if args.n and args.n != sum(lengths):
                    raise ValueError("--n differs from the supplied layout sum")
                profiles = tuple(args.networks or profiles)
                if len(profiles) != len(set(profiles)):
                    raise ValueError("duplicate profiles")
                if stage != "E" and any(n in FACTORS[1:3] for n in profiles):
                    raise ValueError("experimental network combinations belong to stage E")
                offset = (rep - 1) % len(profiles)
                ordering = profiles[offset:] + profiles[:offset]
                for network in ordering:
                    offset = (rep - 1) % len(schemes)
                    for mode in schemes[offset:] + schemes[:offset]:
                        case = f"{network}-layout-{layout.replace(',', '_')}-r{rep}-{mode}"
                        plan.append(dict(stage=stage, repeat=rep, network=network, mode=mode, layout=layout,
                                         n=sum(lengths), k=args.k, cores=len(lengths) if mode in ("parallel", "process") else 1,
                                         pcm_profile="wan" if stage=="E" else None,
                                         path=f"{DIRECTORIES[stage]}/{case}"))
    return plan


def command(job, path):
    mode = job["mode"]
    n, k, layout = (str(job[key]) for key in ("n", "k", "layout"))
    common = ["--k", k, "--profile", job["network"], "--fixture", "unique",
              "--measurement", "performance", "--output", str(path)]
    if job["pcm_profile"]:
        common += ["--pcm-profile", job["pcm_profile"]]
    if mode == "process":
        return [sys.executable, "Scripts/run-block-process-bench.py", "--layout", layout, *common]
    result = [sys.executable, "Scripts/run-cut-v3-bench.py", "--n", n, "--block-sizes", layout,
              "--scopes", "topk", "--chunking", "off", "--block-backend", "dcf", "--warmup", "1",
              "--repeats", "1", "--block-execution", mode, *common]
    if mode == "parallel":
        cores = job["cores"]
        p0 = ",".join(map(str, range(0, cores*4, 4)))
        p1 = ",".join(map(str, range(2, cores*4+2, 4)))
        result += ["--cores-per-party", str(cores), "--p0-cpus", p0, "--p1-cpus", p1]
    return result


def fingerprint():
    source_paths = ("Machines", "Scripts", "Networking", "Tools", "Math", "Makefile")
    files = sp.check_output(["git", "ls-files", "-z", "--", *source_paths]).decode().split("\0")
    files = sorted(set(filter(None, files)) | {"Scripts/run-parallel-execution-study.py"})
    return {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in files}


def load(path):
    return json.loads(path.read_text())


def save(path, value):
    temporary = path.with_suffix(".pending")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    temporary.replace(path)


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def validate_artifacts(job, trial, frozen):
    process = job["mode"] == "process"
    status = load(trial / "status.json")
    require(status["status"] == ("PASS" if process else "COMPLETED") and not any(status["cleanup"]),
            f"{trial}: failed status or cleanup")
    meta = load(trial / "manifest.json")
    hashes = meta["sources" if process else "source_sha256"]
    keys = [value.split()[0] for value in meta["binary_and_material_sha256"]]
    require(bool(hashes) and all(frozen.get(key) == value for key, value in hashes.items()),
            f"{trial}: source differs from freeze")
    require(meta["profile"]["profile"] == job["network"] and
            meta["profile"]["pacing"] == "serialized" and meta.get("pcm_profile") == job["pcm_profile"]
            and meta["k"] == job["k"] and meta["fixture"] == "unique" and meta["measurement"] == "performance"
            and meta["chunking"] == "off", f"{trial}: parameters mismatch")
    if process:
        check = load(trial / "logs/exit-status.json")
        require(check["codes"] == [0]*(2*job["cores"]) and not check["survivors"] and
                meta["layout"] == job["layout"] and meta["material_mode"] == "cached-l2",
                f"{trial}: worker accounting mismatch")
    else:
        require(meta["n"] == job["n"] and meta["jobs"][0]["layout"] == job["layout"] and meta["warmup"] == 1
                and meta["cores_per_party"] == job["cores"] and meta["block_execution"] == job["mode"],
                f"{trial}: cut-v3 status or work mismatch")
    return keys


def csv_rows(path):
    with path.open(newline="") as stream:
        return list(csv.DictReader(stream))


def comparison_evidence(job, trial):
    keys = ("candidate_checksum", "candidate_share_checksum", "rank_checksum", "mask_checksum")
    if job["mode"] == "process":
        parties = load(trial / "summary.json")["formal"]["parties"]
        fingerprints = [[p["pcm_check"][key] for key in keys] for p in parties]
        terminal = parties[0]["pcm"]
        payload = parties[0]["total"]
        return dict(output=fingerprints,
                    payload=[payload[k] for k in ("sent_bytes", "dcf_calls", "comparisons")],
                    pcm=[int(terminal[k]) for k in ("sent_bytes", "dcf_calls", "logical_rounds", "exchange_rounds")],
                    backends=None)
    row, = csv_rows(trial / "execution_trials.csv")
    phases = {r["phase"]: r for r in csv_rows(trial / "phase_trials.csv")}
    fingerprints = [[row[f"P{p}_{key}"] for key in keys] for p in (0, 1)]
    terminal, topk = phases["terminal"], phases["topk"]
    comparisons = sum(int(phases[name]["items"]) for name in ("block_compare", "matrix_compare", "rank_mask"))
    backends = [[r["phase"],r["backend"],r["width"]] for r in csv_rows(trial / "batch_trials.csv")
                if r["phase"] in ("matrix_compare", "rank_mask")]
    return dict(output=fingerprints, payload=[int(topk["sent_bytes"]), int(topk["dcf_evaluate_calls"]), comparisons],
                pcm=[int(terminal[k]) for k in ("sent_bytes", "dcf_evaluate_calls", "theoretical_rounds", "exchange_rounds")],
                backends=backends)


def check_comparison(state, job, trial):
    bucket = job["pcm_profile"] or job["network"]
    tag = f"{job['stage']}/{job['layout']}/{bucket}"
    current = comparison_evidence(job, trial)
    initial = state["comparison"].setdefault(tag, current)
    for key in ("output", "payload", "pcm"):
        require(initial[key] == current[key], f"{trial}: comparison {key} differs in {tag}")
    if current["backends"] is not None:
        if initial["backends"] is None:
            initial["backends"] = current["backends"]
        require(initial["backends"] == current["backends"], f"{trial}: PCM backend or width changed in {tag}")


def run(args, plan):
    output = args.output.resolve()
    if args.resume:
        require(output.is_dir(), "--resume requires an existing result directory")
    else:
        output.mkdir(parents=True, exist_ok=False)
    with (output / ".schedule.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state_path = output / "schedule-state.json"
        frozen = fingerprint()
        if state_path.exists():
            state = load(state_path)
            require(state["plan"] == plan and state["sources"] == frozen, "planned jobs or frozen source changed")
        else:
            require(not args.resume, "no saved plan to resume")
            state = dict(plan=plan, sources=frozen, runs={}, binary={}, materials=None, comparison={},
                         revision=sp.check_output(["git", "rev-parse", "HEAD"], text=True).strip())
            save(state_path, state)
        failed = set()
        for i, job in enumerate(plan, 1):
            if job["stage"] in failed:
                continue
            name = job["path"]
            recorded = state["runs"].setdefault(name, [])
            if recorded and recorded[-1]["status"] == "PASS":
                declared = output / recorded[-1]["attempt"]
                current = validate_artifacts(job, declared, frozen)
                require(current[1:] == state["materials"] and current[0] ==
                        state["binary"]["process" if job["mode"] == "process" else "cut"],
                        "previous run identity changed")
                check_comparison(state, job, declared)
                continue
            parent = (output / name).parent
            parent.mkdir(exist_ok=True)
            attempt = f"{name}-a{len(recorded)+1:02d}"
            trial = output / attempt
            invocation = command(job, trial)
            started = dict(attempt=attempt, status="RUNNING", command=invocation,
                           started_utc=datetime.now(timezone.utc).isoformat(), position=i)
            recorded.append(started)
            save(state_path, state)
            print(f"START {i}/{len(plan)} {attempt}", flush=True)
            try:
                require(fingerprint() == frozen, "source changed before start")
                with trial.with_name(trial.name + "-launcher.log").open("x") as log:
                    sp.run(invocation, stdout=log, stderr=sp.STDOUT, check=True, cwd=ROOT)
                require(fingerprint() == frozen, "source changed during trial")
                hashes = validate_artifacts(job, trial, frozen)
                old = state["binary"].setdefault("process" if job["mode"] == "process" else "cut", hashes[0])
                if state["materials"] is None:
                    state["materials"] = hashes[1:]
                require(old == hashes[0] and state["materials"] == hashes[1:], "binary or material changed")
                check_comparison(state, job, trial)
                started["status"] = "PASS"
                print(f"PASS {i}/{len(plan)} {attempt}", flush=True)
            except (OSError, ValueError, KeyError, RuntimeError, sp.SubprocessError) as error:
                failed.add(job["stage"])
                started.update(status="FAIL", reason=str(error))
                print(f"FAIL {attempt}: {error}. Stopping stage {job['stage']}.", flush=True)
            finally:
                started["finished_utc"] = datetime.now(timezone.utc).isoformat()
                save(state_path, state)
        if failed:
            raise SystemExit("Failed stages: " + ",".join(sorted(failed)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", choices=(*DESIGN, "all"), default="all")
    parser.add_argument("--layout")
    parser.add_argument("--n", type=int)
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--networks", nargs="+", choices=STUDY_NETWORK_CONFIG)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    if args.repeats < 1 or args.k < 1 or (args.stage == "all" and (args.layout or args.n or args.networks)):
        parser.error("positive repeats and k required; overrides require a single stage")
    try:
        plan = make_plan(args)
    except ValueError as error:
        parser.error(str(error))
    if args.dry_run:
        print(json.dumps(plan, indent=2))
    else:
        import os
        os.chdir(ROOT)
        run(args, plan)


if __name__ == "__main__":
    main()
