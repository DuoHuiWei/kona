#!/usr/bin/env python3
"""Run manual Cong/PCM layouts serially in kona-dev and compare adjacent layouts."""

import argparse
from collections import defaultdict
from contextlib import ExitStack
import csv
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import shlex
import signal
import statistics
import subprocess
import time

from kona_network_validation import NETWORK_CONFIG, STUDY_NETWORK_CONFIG, check_network, network_contract

ROOT = Path(__file__).resolve().parents[1]
REMOTE = "/usr/src/Garnet"
TARGET = "kona-cut-v3-bench.x"
DOCKER = ["docker", "exec", "kona-dev"]
BLOCK_STEPS = ("block_compare", "scs", "block_cong_other")
TERMINAL_STEPS = ("candidate_collect", "matrix_compare", "rank_local",
                  "rank_mask_prepare", "rank_mask", "terminal_other")
PHASES = (*BLOCK_STEPS, *TERMINAL_STEPS, "block_cong", "terminal", "topk_other", "topk")
DISPLAY = ("block_compare", "scs", "matrix_compare", "rank_mask", "rank_local", "topk")
COUNTERS = ("sent_bytes", "theoretical_rounds", "exchange_rounds", "transport_actions",
            "dcf_evaluate_calls", "items")


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--n", type=int, required=True)
    parser.add_argument("--k", type=int, required=True)
    parser.add_argument("--profile", choices=STUDY_NETWORK_CONFIG, default="wan")
    parser.add_argument("--pcm-profile", choices=NETWORK_CONFIG,
                        help="use an existing PCM policy independently of shaping")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--chunking", choices=("on", "off"), default="off")
    parser.add_argument("--blocks", action="append", default=[])
    parser.add_argument("--block-sizes", action="append", default=[])
    parser.add_argument("--scopes", nargs="+", choices=("topk",), default=["topk"])
    parser.add_argument("--block-execution", choices=("isolated", "fused", "parallel"))
    parser.add_argument("--block-backend", choices=("dcf",))
    parser.add_argument("--cores-per-party", type=int, choices=(1, 2, 4))
    parser.add_argument("--p0-cpus", help="Comma-separated CPU list starting with 0")
    parser.add_argument("--p1-cpus", help="Comma-separated CPU list starting with 2")
    parser.add_argument("--fixture", choices=("unique", "ties"))
    parser.add_argument("--measurement", choices=("validation", "performance"))
    parser.add_argument("--warmup", type=int, choices=(0, 1))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.k <= args.n <= 2147483647 or min(args.repeats, args.timeout) < 1:
        parser.error("require 1 <= k <= n and positive repeats/timeout")

    if len(set(args.scopes))!=len(args.scopes):parser.error("duplicate scope")
    study_options = (args.block_backend, args.cores_per_party, args.p0_cpus, args.p1_cpus, args.fixture,
                     args.measurement, args.warmup, args.pcm_profile)
    if args.block_execution:
        if args.scopes != ["topk"] or args.chunking != "off" or args.block_backend != "dcf":
            parser.error("block execution requires --scopes topk --chunking off --block-backend dcf")
    elif any(x is not None for x in study_options):
        parser.error("study options require --block-execution")
    if args.profile not in NETWORK_CONFIG and not args.pcm_profile:
        parser.error("experimental shaping requires an explicit --pcm-profile")
    args.cores_per_party = args.cores_per_party or 1
    cpu_flags = (args.p0_cpus, args.p1_cpus)
    if (bool(cpu_flags[0]) != bool(cpu_flags[1]) or
            (args.cores_per_party > 1 and not all(cpu_flags)) or
            (args.block_execution != "parallel" and (any(cpu_flags) or args.cores_per_party != 1))):
        parser.error("parallel multi-core execution requires explicit CPU lists for both parties")
    args.cpu_groups = [[0], [2]]
    if all(cpu_flags):
        for party, value in enumerate(cpu_flags):
            fields = value.split(",")
            if (not all(x.isascii() and x.isdecimal() for x in fields) or
                    len(fields) != args.cores_per_party):
                parser.error("CPU lists must contain one integer per assigned core")
            cpus = list(map(int, fields))
            if cpus[0] != 2 * party or len(cpus) != len(set(cpus)):
                parser.error("CPU lists must start with 0/2 and contain no duplicates")
            args.cpu_groups[party] = cpus
        if set(args.cpu_groups[0]) & set(args.cpu_groups[1]):
            parser.error("CPU lists must not overlap")
    cases = []
    for flag, values in (("--blocks", args.blocks), ("--block-sizes", args.block_sizes)):
        for value in values:
            try:
                parts = value.split(",")
                if any(not item.isascii() or not item.isdecimal() or
                       not 1 <= int(item) <= 2147483647 for item in parts):
                    raise ValueError("layout values must be positive 32-bit integers")
                parts = list(map(int, parts))
                if flag == "--blocks":
                    if len(parts) != 1 or parts[0] > args.n:
                        raise ValueError("--blocks takes one count in [1, n]")
                    count = parts[0]
                    target = (args.n + count - 1) // count
                    length = args.n if count == 1 else 1 << (target - 1).bit_length()
                    full, tail = divmod(args.n, length)
                    parts = [length] * full + ([tail] if tail else [])
                    if len(parts) != count:
                        raise ValueError(f"requested {count} blocks, generated {parts}; use --block-sizes")
                if sum(parts) != args.n:
                    raise ValueError("block sizes must sum to n")
            except ValueError as error:
                parser.error(str(error))
            cases.append(dict(option=flag, value=value, layout=",".join(map(str, parts))))
    if not cases or len({case["layout"] for case in cases}) != len(cases):
        parser.error("supply at least one layout, with no duplicate effective layouts")
    cases.sort(key=lambda case: case["layout"].count(","))
    for index, case in enumerate(cases, 1):
        case["case"] = f"layout-{index:02d}"
    return args, cases


def output(command):
    return subprocess.check_output(command, text=True, timeout=30)


def save_json(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n")


def write_csv(path, rows):
    if rows:
        with path.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)


def source_hashes():
    files = list((ROOT / "Machines").glob("kona-*.hpp"))
    files += list((ROOT / "Networking").glob("*.cpp")) + list((ROOT / "Networking").glob("*.h"))
    files += [ROOT / name for name in (
        "Machines/kona-cut-v3-bench.cpp", "Makefile", "Tools/octetStream.cpp",
        "Tools/octetStream.h", "Scripts/run-cut-v3-bench.py", "Scripts/kona-bench-log.sh",
        "Scripts/codex-container-build.sh", "Scripts/kona_network_validation.py",
        "Scripts/container-network.sh")]
    return {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(files)}


def parse(text, expected):
    meta, phases, batches = {}, {}, []
    for line in text.splitlines():
        if line.startswith(("CUT_PHASE ", "CUT_BATCH ")):
            kind, *fields = line.split()
            row = dict(field.split("=", 1) for field in fields)
            for metric in COUNTERS:
                row[metric] = int(row[metric])
            for metric in ("online_ms", "ms_per_item"):
                row[metric] = float(row[metric])
                if not math.isfinite(row[metric]) or row[metric] < 0:
                    raise RuntimeError(f"invalid timing in {line}")
            if "communication_ms" in row:
                for metric in ("communication_ms", "local_wall_ms", "dcf_eval_ms",
                               "dcf_correction_ms", "dcf_local_ms"):
                    row[metric] = float(row[metric])
                if (any(not math.isfinite(row[k]) or row[k] < -1e-6 for k in ("communication_ms", "local_wall_ms")) or
                        abs(row["online_ms"] - row["communication_ms"] - row["local_wall_ms"]) > 1e-6):
                    raise RuntimeError(f"invalid local/communication split in {line}")
                if (any(not math.isfinite(row[k]) or row[k] < 0 for k in
                        ("dcf_eval_ms", "dcf_correction_ms", "dcf_local_ms")) or
                        abs(row["dcf_local_ms"] - row["dcf_eval_ms"] - row["dcf_correction_ms"]) > 1e-6 or
                        row["dcf_local_ms"] > row["local_wall_ms"] + 1e-6):
                    raise RuntimeError(f"invalid DCF local timing in {line}")
            if row["transport_actions"] != 2 * row["exchange_rounds"]:
                raise RuntimeError(f"transport action mismatch in {line}")
            if kind == "CUT_BATCH":
                batches.append(row)
            else:
                if row["phase"] in phases:
                    raise RuntimeError(f"duplicate phase {row['phase']}")
                phases[row["phase"]] = row
        elif "=" in line and " " not in line.split("=", 1)[0]:
            key, value = line.split("=", 1)
            meta[key] = value
    for name, value in expected.items():
        if meta.get(name) != str(value):
            raise RuntimeError(f"{name}: expected {value}, got {meta.get(name)}")
    if set(phases) != set(PHASES):
        raise RuntimeError("missing or unexpected phases")
    for total, children in (("block_cong", BLOCK_STEPS), ("terminal", TERMINAL_STEPS),
                            ("topk", ("block_cong", "terminal", "topk_other"))):
        for metric in ("online_ms", *COUNTERS[:-1]):
            if abs(phases[total][metric] - sum(phases[phase][metric] for phase in children)) > 1e-6:
                raise RuntimeError(f"{total}: phase closure failed for {metric}")
    if abs(float(meta["topk_online_ms"]) - phases["topk"]["online_ms"]) > 1e-6:
        raise RuntimeError("topk timer mismatch")
    for phase in ("block_compare", "scs", "matrix_compare", "rank_mask"):
        entries = [row for row in batches if row["phase"] == phase]
        for metric in ("online_ms", *COUNTERS):
            if abs(phases[phase][metric] - sum(row[metric] for row in entries)) > 1e-6:
                raise RuntimeError(f"batch closure failed for {phase}/{metric}")
        for row in entries:
            width = int(row["width"])
            backend = ("SCS" if phase == "scs" else
                       "DCF" if ((phase == "block_compare" and meta.get("block_backend") == "DCF")
                                 or width <= int(meta.get("study_front_threshold", meta["threshold"])
                                               if phase=="block_compare" else meta["threshold"])) else "PCR")
            if row["backend"] != backend or row["items"] != width:
                raise RuntimeError(f"unexpected backend or width in {phase}")
    return meta, phases, batches


def tagged_rows(text, tag):
    prefix = tag + " "
    return [dict(field.split("=", 1) for field in line.split()[1:])
            for line in text.splitlines() if line.startswith(prefix)]


def isolated_estimate(blocks, parties):
    if len(blocks[0]) != len(blocks[1]):
        raise RuntimeError("missing isolated blocks")
    rows = []
    for index, (p0, p1) in enumerate(zip(*blocks)):
        for field in ("block", "length", *COUNTERS):
            if p0[field] != p1[field]:
                raise RuntimeError("isolated block counter mismatch")
        if int(p0["block"]) != index:
            raise RuntimeError("isolated block order mismatch")
        timings = [float(p["online_ms"]) for p in (p0, p1)]
        if not all(math.isfinite(ms) and ms >= 0 for ms in timings):
            raise RuntimeError("invalid isolated block time")
        rows.append(dict(block=index, length=int(p0["length"]),
                         P0_online_ms=timings[0], P1_online_ms=timings[1],
                         block_critical_ms=max(timings), **{k: int(p0[k]) for k in COUNTERS}))
    for party in range(2):
        aggregate = parties[party]["block_cong"]
        if (any(sum(int(x[field]) for x in blocks[party]) != aggregate[field] for field in COUNTERS[:-1]) or
                sum(int(x["items"]) for x in blocks[party]) != parties[party]["block_compare"]["items"]):
            raise RuntimeError("isolated block aggregate counter mismatch")
    values = [r["block_critical_ms"] for r in rows]
    terminal = max(p["terminal"]["online_ms"] for p in parties)
    return rows, dict(serial_block_wall_ms=max(p["block_cong"]["online_ms"] for p in parties),
                      serial_topk_wall_ms=max(p["topk"]["online_ms"] for p in parties),
                      sum_block_critical_ms=sum(values), max_block_critical_ms=max(values),
                      terminal_critical_ms=terminal, ideal_parallel_estimate_ms=max(values) + terminal,
                      estimate_kind="simulated_ideal_parallel")


def summarize(out, cases, trials, batches):
    write_csv(out / "phase_trials.csv", trials)
    write_csv(out / "batch_trials.csv", batches)
    groups = defaultdict(list)
    for row in trials:
        groups[row["case"], row["phase"]].append(row)
    summary = []
    for (case, phase), rows in groups.items():
        values = [row["online_ms"] for row in rows]
        mean = statistics.mean(values)
        sd = statistics.stdev(values) if len(values) > 1 else None
        summary.append(dict(case=case, layout=rows[0]["layout"], phase=phase,
                            samples=len(values), mean_ms=mean, median_ms=statistics.median(values),
                            sd_ms=sd, cv=sd / mean if sd is not None and mean else None,
                            min_ms=min(values), max_ms=max(values),
                            mean_sent_bytes=statistics.mean(row["sent_bytes"] for row in rows),
                            mean_items=statistics.mean(row["items"] for row in rows)))
    write_csv(out / "phase_summary.csv", summary)
    indexed = {(row["case"], row["trial"], row["phase"]): row for row in trials}
    deltas = []
    for before, after in zip(cases, cases[1:]):
        for trial in sorted({row["trial"] for row in trials}):
            for phase in PHASES:
                old = indexed.get((before["case"], trial, phase))
                new = indexed.get((after["case"], trial, phase))
                if old is not None and new is not None:
                    deltas.append(dict(before=before["layout"], after=after["layout"],
                                       trial=trial, phase=phase,
                                       saved_ms=old["online_ms"] - new["online_ms"],
                                       saved_bytes=old["sent_bytes"] - new["sent_bytes"],
                                       saved_items=old["items"] - new["items"]))
    write_csv(out / "adjacent_trials.csv", deltas)
    lines = ["# Cut-v3", "", "Each trial uses the party with the slower complete online time "
             "for all phase times. Positive deltas are savings.", "",
             "| Layout | Block compare ms | SCS ms | Matrix compare ms | Rank-mask ms | Rank-local ms | Top-k ms |",
             "|---|---:|---:|---:|---:|---:|---:|"]
    means = {(row["case"], row["phase"]): row["mean_ms"] for row in summary}
    for case in cases:
        if (case["case"], "topk") in means:
            values = [means[case["case"], phase] for phase in DISPLAY]
            lines.append(f"| {case['layout']} | " + " | ".join(f"{v:.6f}" for v in values) + " |")
    lines += ["", "| Adjacent layouts | Block compare saved ms | SCS saved ms | Matrix compare saved ms | "
              "Rank-mask saved ms | Rank-local saved ms | Top-k saved ms |",
              "|---|---:|---:|---:|---:|---:|---:|"]
    for before, after in zip(cases, cases[1:]):
        paired = [row for row in deltas if (row["before"], row["after"]) ==
                  (before["layout"], after["layout"])]
        if paired:
            values = [statistics.mean(row["saved_ms"] for row in paired if row["phase"] == phase)
                      for phase in DISPLAY]
            lines.append(f"| {before['layout']} → {after['layout']} | " +
                         " | ".join(f"{v:.6f}" for v in values) + " |")
    (out / "summary.md").write_text("\n".join(lines) + "\n")


def run_pair(out, job, runtime, bench_args, timeout, revision):
    processes = []
    marker = f"{out.name}/{job}"
    with ExitStack() as stack:
        try:
            for party in (0, 1):
                log = stack.enter_context((out / "raw" / f"{job}-P{party}.log").open("w"))
                args = ["env", f"KONA_RUN_ID={marker}", f"KONA_SOURCE_REVISION={revision}",
                        "KONA_SOURCE_DIRTY=True",
                        f"KONA_BENCH_SOURCE={REMOTE}/Machines/kona-cut-v3-bench.cpp",
                        f"KONA_BENCH_BINARY={REMOTE}/{TARGET}", "bash",
                        f"{REMOTE}/Scripts/kona-bench-log.sh", "timeout", "--kill-after=5",
                        str(timeout), f"{REMOTE}/{TARGET}", "-p", str(party), *bench_args]
                processes.append(subprocess.Popen(
                    [*DOCKER, "bash", "-lc", f"cd {shlex.quote(runtime)} && {shlex.join(args)}"],
                    stdout=log, stderr=subprocess.STDOUT))
            deadline = time.monotonic() + timeout + 15
            while True:
                codes = [process.poll() for process in processes]
                if codes == [0, 0]:
                    return
                if any(code not in (None, 0) for code in codes):
                    raise RuntimeError(f"{job}: party exits {codes}; see {out / 'raw'}")
                if time.monotonic() >= deadline:
                    raise TimeoutError(job)
                time.sleep(0.1)
        finally:
            if any(process.poll() is None for process in processes):
                kill = """
import os, pathlib, signal, sys
marker = ('KONA_RUN_ID=' + sys.argv[1]).encode()
for path in pathlib.Path('/proc').glob('[0-9]*/environ'):
    try:
        if marker in path.read_bytes().split(b'\\0'):
            os.kill(int(path.parent.name), signal.SIGKILL)
    except OSError:
        pass
"""
                subprocess.run([*DOCKER, "python3", "-c", kill, marker], check=False, timeout=15)
                for process in processes:
                    if process.poll() is None:
                        process.terminate()
                    process.wait(timeout=10)


def main():
    args, cases = cli()
    os.chdir(ROOT)
    env = dict(os.environ, KONA_CONTAINER="kona-dev", KONA_NETWORK_PRIVILEGED="1")
    jobs = [(trial, case) for trial in range(1, args.repeats + 1)
            for case in (cases if trial % 2 else reversed(cases))]
    contract = network_contract(args.profile, "serialized", container="kona-dev")
    manifest = dict(n=args.n, k=args.k, profile=contract, chunking=args.chunking,
                    repeats=args.repeats, cpu=[0, 2], core_exclusivity="NOT_VERIFIED",
                    jobs=[dict(trial=trial, **case) for trial, case in jobs])
    protocol_profile = args.pcm_profile or args.profile
    if args.pcm_profile:
        manifest["pcm_profile"] = protocol_profile
    measurement = args.measurement or "validation"
    warmup = args.warmup or 0
    if args.block_execution:
        manifest.update(block_execution=args.block_execution, block_backend="DCF",
                        cores_per_party=args.cores_per_party, cpu_groups=args.cpu_groups,
                        fixture=args.fixture or "unique", measurement=measurement, warmup=warmup,
                        measurement_kind=("component_performance" if measurement == "performance"
                                          else "component_correctness"))
    if args.dry_run:
        print(json.dumps(manifest, indent=2))
        return

    def interrupted(signum, _frame):
        raise KeyboardInterrupt(f"signal {signum}")

    signal.signal(signal.SIGTERM, interrupted)
    with open("/tmp/kona-bench-experiment.lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out = (args.output or ROOT / "KNN-experiment-res" / f"cut-v3-{stamp}-{os.getpid()}").resolve()
        out.mkdir(parents=True, exist_ok=False)
        (out / "raw").mkdir()
        print(f"RESULT_DIRECTORY={out}", flush=True)
        hashes = source_hashes()
        revision = output(["git", "rev-parse", "HEAD"]).strip()
        manifest.update(source_revision=revision, source_sha256=hashes,
                        worktree_status=output(["git", "status", "--porcelain=v1"]).splitlines())
        save_json(out / "manifest.json", manifest)
        touched = False
        completed = 0
        error = None
        cleanup = []
        try:
            with (out / "build.log").open("w") as log:
                for command in (["bash", "Scripts/codex-container-build.sh"],
                                [*DOCKER, "bash", "-lc", f"cd {REMOTE} && make -j4 {TARGET}"]):
                    subprocess.run(command, env=env, stdout=log, stderr=subprocess.STDOUT, check=True)
            if args.block_execution:
                paths = [name for name in hashes if name.startswith(("Machines/", "Networking/", "Tools/"))]
                def container_sources():
                    rows = output([*DOCKER, "bash", "-lc", f"cd {REMOTE} && sha256sum " + " ".join(paths)])
                    return {path: sha for sha, path in (line.split(maxsplit=1) for line in rows.splitlines())}

                remote_hashes = container_sources()
                if remote_hashes != {path: hashes[path] for path in paths}:
                    raise RuntimeError("container source SHA-256 differs from independent worktree")
                manifest["verified_container_source_sha256"] = remote_hashes
            qdisc = output([*DOCKER, "tc", "qdisc", "show", "dev", "lo"])
            if any(not line.startswith("qdisc noqueue ") for line in qdisc.splitlines()):
                raise RuntimeError("existing network shaping on lo")
            offloads = output([*DOCKER, "ethtool", "-k", "lo"])
            features = {"tso": "tcp-segmentation-offload", "gso": "generic-segmentation-offload",
                        "gro": "generic-receive-offload"}
            flags = [item for key, feature in features.items() for item in
                     (key, next(line.split()[1] for line in offloads.splitlines()
                                if line.startswith(feature + ":")))]
            setup = """
from pathlib import Path
import tempfile
runtime = Path(tempfile.mkdtemp(prefix='kona-cut-v3-'))
names = ('k0', 'k1', 'r0', 'r1')
keys = next((Path(base) / sub for base in
             ('/usr/src/Garnet', '/tmp/kona-accounting-regression', '/tmp/kona-reference-regression')
             for sub in ('Player-Data/2-fss', 'Player-Data')
             if all((Path(base) / sub / f).is_file() and (Path(base) / sub / f).stat().st_size
                    for f in names)), None)
if keys is None:
    raise RuntimeError('existing DCF material k0/k1/r0/r1 not found')
destination = runtime / 'Player-Data/2-fss'
destination.mkdir(parents=True)
for f in names:
    (destination / f).symlink_to(keys / f)
print(runtime)
"""
            runtime = output([*DOCKER, "python3", "-c", setup]).strip()
            identity_cmd = [*DOCKER, "sha256sum", f"{REMOTE}/{TARGET}",
                            *(f"{runtime}/Player-Data/2-fss/{key}" for key in ("k0", "k1", "r0", "r1"))]
            identity = output(identity_cmd)
            manifest.update(runtime=runtime, binary_and_material_sha256=identity.splitlines())
            save_json(out / "manifest.json", manifest)
            network_cmd = ["bash", "Scripts/container-network.sh"]
            touched = True
            shaping = subprocess.run([*network_cmd, args.profile, "lo", "--pacing", "serialized"],
                                     text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
            (out / "network-apply.log").write_text(shaping.stdout)
            shaping.check_returncode()

            def snapshot(label):
                state = output([*DOCKER, "bash", "-lc", "set -e; tc -s qdisc show dev lo; "
                                "tc -s class show dev lo; ethtool -k lo; ps -eo pid,psr,comm,stat; "
                                "cat /sys/devices/system/cpu/isolated"])
                (out / f"{label}-network.log").write_text(state)
                return check_network(state, args.profile, "serialized", shaping.stdout, contract)

            trials, batches, order, checks = [], [], [], []
            study_trials, worker_trials, local_trials, isolated_trials = [], [], [], []
            warmup_trials = []
            fixture = None
            for trial, case in jobs:
                name = f"t{trial:03d}-{case['case']}"
                print(f"START {name} {case['layout']}", flush=True)
                if source_hashes() != hashes or output(identity_cmd) != identity:
                    raise RuntimeError("source, build or material changed")
                order.append(dict(trial=trial, **case))
                save_json(out / "execution-order.json", order)
                checks.append(dict(job=name, boundary="before", **snapshot(f"{name}-before")))
                save_json(out / "network-validation.json", checks)
                bench = ["--n", str(args.n), "--k", str(args.k), "--profile", protocol_profile,
                         "--chunking", args.chunking, case["option"], case["value"]]
                if args.block_execution:
                    bench += ["--block-execution", args.block_execution, "--block-backend", args.block_backend,
                              "--cores-per-party", str(args.cores_per_party), "--fixture", args.fixture or "unique",
                              "--measurement", measurement, "--warmup", str(warmup)]
                    if args.p0_cpus:
                        bench += ["--p0-cpus", args.p0_cpus, "--p1-cpus", args.p1_cpus]
                run_pair(out, name, runtime, bench, args.timeout, revision)
                checks.append(dict(job=name, boundary="after", **snapshot(f"{name}-after")))
                save_json(out / "network-validation.json", checks)
                parties = []
                study_parties, isolated_parties = [], []
                trial_key = dict(case=case["case"], layout=case["layout"], trial=trial)
                for party in (0, 1):
                    log = (out / "raw" / f"{name}-P{party}.log").read_text()
                    cpu = (0, 2)[party]
                    if f"BENCH_AFFINITY party={party} cpu={cpu} " not in log or "affinity_check=PASS" not in log:
                        raise RuntimeError("missing CPU affinity evidence")
                    meta, phases, layers = parse(log, dict(
                        n=args.n, k=args.k, profile=protocol_profile, chunking=args.chunking, party=party,
                        layout=case["layout"], correctness="PASS", accounting_check="PASS"))
                    if args.block_execution:
                        expected = dict(block_execution=args.block_execution, block_backend="DCF",
                                        cores_per_party=str(args.cores_per_party),
                                        fixture=args.fixture or "unique", material_mode="cached-l2",
                                        measurement=measurement, warmup_runs=str(warmup),
                                        layer_correctness=("SKIPPED" if measurement == "performance" else "PASS"),
                                        rank_correctness="PASS")
                        if any(meta.get(k) != v for k, v in expected.items()):
                            raise RuntimeError("study mode or layer check mismatch")
                        checked = phases["block_compare"]["items"] if measurement == "validation" else 0
                        if int(meta["checked_block_pairs"]) != checked:
                            raise RuntimeError("comparison verification count mismatch")
                        study_parties.append({k: meta[k] for k in
                            ("fixture_checksum", "input_share_checksum", "layer_checksum",
                             "candidate_checksum", "candidate_share_checksum", "mask_checksum",
                             "rank_checksum", "checked_block_pairs", "layer_correctness", "rank_correctness",
                             "setup_ms")})
                        warm = tagged_rows(log, "CUT_WARMUP")
                        if len(warm) != warmup:
                            raise RuntimeError("unexpected warmup record count")
                        for row in warm:
                            if (row["correctness"] != "PASS" or row["accounting"] != "PASS" or
                                    any(int(row[key]) != phases["topk"][key] for key in COUNTERS)):
                                raise RuntimeError("warmup correctness or accounting mismatch")
                            warmup_trials.append(dict(trial_key, party=party, **row))
                        workers = tagged_rows(log, "CUT_WORKER")
                        local = tagged_rows(log, "CUT_LOCAL")
                        if args.block_execution == "parallel":
                            if ([int(r["worker"]) for r in workers] != list(range(args.cores_per_party)) or
                                    [int(r["cpu"]) for r in workers] != args.cpu_groups[party] or len(local) != 1 or
                                    sum(int(r["items"]) for r in workers) != 2 * phases["block_compare"]["items"]):
                                raise RuntimeError("worker assignment or task coverage mismatch")
                            worker_trials.extend(dict(trial_key, party=party, **r) for r in workers)
                            local_trials.append(dict(trial_key, party=party, **local[0]))
                        elif workers or local:
                            raise RuntimeError("unexpected parallel workers")
                        blocks = tagged_rows(log, "CUT_ISOLATED_BLOCK")
                        if len(blocks) != ((case["layout"].count(",") + 1)
                                           if args.block_execution == "isolated" else 0):
                            raise RuntimeError("wrong number of isolated blocks")
                        isolated_parties.append(blocks)
                    if fixture is None:
                        fixture = meta["fixture_checksum"]
                    if meta["fixture_checksum"] != fixture:
                        raise RuntimeError("fixture changed across layouts or parties")
                    parties.append(phases)
                    batches.extend(dict(case=case["case"], layout=case["layout"], trial=trial,
                                        party=party, **layer) for layer in layers)
                if (source_hashes() != hashes or output(identity_cmd) != identity or
                        (args.block_execution and container_sources() != remote_hashes)):
                    raise RuntimeError("source, build or material changed during trial")
                slower = max(range(2), key=lambda index: parties[index]["topk"]["online_ms"])
                for phase in PHASES:
                    rows = [party[phase] for party in parties]
                    if any(rows[0][metric] != rows[1][metric] for metric in COUNTERS):
                        raise RuntimeError(f"party counter mismatch for {phase}")
                    timings = dict(P0_online_ms=rows[0]["online_ms"], P1_online_ms=rows[1]["online_ms"])
                    if args.block_execution:
                        stage_party = max(range(2), key=lambda i: rows[i]["online_ms"])
                        timings.update(phase_critical_party=stage_party,
                                       phase_critical_ms=rows[stage_party]["online_ms"])
                        for field in ("communication_ms", "local_wall_ms", "dcf_eval_ms",
                                      "dcf_correction_ms", "dcf_local_ms"):
                            timings.update({f"P{i}_{field}": row[field] for i, row in enumerate(rows)})
                    trials.append(dict(case=case["case"], layout=case["layout"], trial=trial,
                                       critical_party=slower, **rows[slower], **timings))
                if args.block_execution:
                    for field in ("fixture_checksum", "layer_checksum", "candidate_checksum", "mask_checksum", "rank_checksum"):
                        if study_parties[0][field] != study_parties[1][field]:
                            raise RuntimeError(f"party study evidence mismatch: {field}")
                    record = dict(trial_key, mode=args.block_execution, **{
                        f"P{party}_{field}": value for party, m in enumerate(study_parties)
                        for field, value in m.items()})
                    if args.block_execution == "isolated":
                        per_block, estimate = isolated_estimate(isolated_parties, parties)
                        record.update(estimate)
                        isolated_trials.extend(dict(trial_key, **row) for row in per_block)
                    study_trials.append(record)
                    write_csv(out / "execution_trials.csv", study_trials)
                    write_csv(out / "worker_trials.csv", worker_trials)
                    write_csv(out / "local_trials.csv", local_trials)
                    write_csv(out / "warmup_trials.csv", warmup_trials)
                    write_csv(out / "isolated_block_trials.csv", isolated_trials)
                summarize(out, cases, trials, batches)
                completed += 1
        except BaseException as exc:
            error = str(exc) or type(exc).__name__
            raise
        finally:
            if touched:
                with (out / "network-cleanup.log").open("w") as log:
                    for command in (["bash", "Scripts/container-network.sh", "--clear", "--dev", "lo"],
                                    ["docker", "exec", "--privileged", "kona-dev",
                                     "ethtool", "-K", "lo", *flags]):
                        cleanup.append(subprocess.run(command, env=env, stdout=log,
                                                      stderr=subprocess.STDOUT).returncode)
            save_json(out / "status.json", dict(
                status="FAILED" if error or any(cleanup) else "COMPLETED", error=error,
                completed_pairs=completed, planned_pairs=len(jobs), cleanup=cleanup))
            if not error and any(cleanup):
                raise RuntimeError("network cleanup failed")
    print(f"COMPLETED={out}", flush=True)


if __name__ == "__main__":
    main()
