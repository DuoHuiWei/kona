#!/usr/bin/env python3
"""Build and run the local primitive benchmark in the existing kona-dev container."""

import argparse
import csv
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import statistics as stats
import subprocess as sp

ROOT = Path(__file__).resolve().parents[1]
REMOTE = "/usr/src/Garnet"
TARGET = "kona-primitive-cost-bench.x"
SOURCE = "Machines/kona-primitive-cost-bench.cpp"
OPS = {"xor1": 1, "xor64": 64, "and1": 1, "and64": 64, "add": 64,
       "sub": 64, "mul": 64, "ext": 1, "g": 258, "conv": 64, "seed_encode": 128}
FIELDS = ("operation", "mode", "width", "logical_bits", "trial", "repeats",
          "elapsed_ns", "ns_per_op", "ns_per_bit", "checksum")


def output(*args):
    return sp.check_output(args, cwd=ROOT, text=True)


def docker(command):
    return output("docker", "exec", "kona-dev", "bash", "-lc", f"cd {REMOTE} && {command}")


def ensure_idle():
    state = output("docker", "inspect", "-f", "{{.State.Status}}", "kona-dev").strip()
    if state in {"exited", "created"}:
        return
    if state != "running":
        raise RuntimeError(f"Cannot verify benchmark activity in kona-dev ({state})")
    processes = output("docker", "top", "kona-dev", "-eo", "pid,comm,args")
    active = [line for line in processes.splitlines()[1:]
              if re.search(r"(?:^|[/\s])\S+\.x(?=\s|$)", line)]
    if active:
        raise RuntimeError("Active kona-dev binaries: " + ", ".join(active))


def save_csv(path, rows):
    with path.open("x", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def read_rows(log, party, widths, trials, target_ms):
    affinity = re.findall(r"^BENCH_AFFINITY party=(\d) cpu=(\d+) .*affinity_check=PASS", log, re.M)
    if affinity != [(str(party), str(2 * party))]:
        raise RuntimeError("Incorrect fixed CPU affinity")
    aes = re.findall(r"^PRIMITIVE_CONFIG native_prng_use_aes=([01])$", log, re.M)
    if len(aes) != 1:
        raise RuntimeError("Missing PRNG build evidence")
    expected = {(op, mode, width, trial) for op in OPS for mode in ("batch", "chain")
                for width in widths for trial in range(1, trials + 1)}
    rows = []
    for line in log.splitlines():
        if not line.startswith("PRIMITIVE "):
            continue
        row = dict(zip(FIELDS, next(csv.reader([line.removeprefix("PRIMITIVE ")])), strict=True))
        key = (row["operation"], row["mode"], int(row["width"]), int(row["trial"]))
        if key not in expected or int(row["logical_bits"]) != OPS[key[0]]:
            raise RuntimeError(f"Unexpected or duplicate measurement {key}")
        expected.remove(key)
        if float(row["elapsed_ns"]) < target_ms * 1e6 or not float(row["ns_per_op"]) > 0:
            raise RuntimeError(f"Invalid measurement duration {key}")
        rows.append(dict(party=party, cpu=2 * party, **row))
    if expected:
        raise RuntimeError(f"Missing {len(expected)} measurements for P{party}")
    return rows, int(aes[0])


def summarize(rows, smoke):
    groups = {}
    for row in rows:
        keys = {k: row[k] for k in ("party", "cpu", "operation", "mode", "width", "logical_bits")}
        groups.setdefault(tuple(keys.values()), (keys, []))[1].append(float(row["ns_per_op"]))
    for keys, values in groups.values():
        mean = stats.mean(values)
        sd = stats.stdev(values) if len(values) > 1 else None
        fields = {"mean": mean, "median": stats.median(values), "sd": sd,
                  "min": min(values), "max": max(values)}
        yield dict(**keys, smoke=int(smoke), trials=len(values), cv=sd / mean if sd is not None else None,
                   **{f"{k}_ns_per_op": v for k, v in fields.items()},
                   **{f"{k}_ns_per_bit": v / int(keys["logical_bits"]) if v is not None else None
                      for k, v in fields.items()})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--widths", nargs="+", type=int)
    parser.add_argument("--smoke", action="store_true", help="Use 1 warmup, 2 trials and a 2 ms timing floor")
    args = parser.parse_args()
    widths = args.widths or ([128] if args.smoke else [128, 1024, 8192, 32768, 65536])
    if len(set(widths)) != len(widths) or any(not 1 <= w <= 1000000 for w in widths):
        parser.error("widths must be unique and in [1, 1000000]")
    warmups, trials, target_ms = (1, 2, 2) if args.smoke else (5, 20, 100)

    if os.environ.get("KONA_CONTAINER", "kona-dev") != "kona-dev":
        parser.error("KONA_CONTAINER must refer to kona-dev")

    with open("/tmp/kona-bench-experiment.lock", "a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("another Kona experiment holds the lock")
        ensure_idle()
        out = args.output.resolve()
        out.mkdir(parents=True)
        paths = (SOURCE, "Machines/kona-bench-affinity.hpp", "Tools/random.h",
                 "Tools/random.cpp", "Math/Z2k.h", "Math/Z2k.hpp", "CONFIG", "Makefile",
                 "Scripts/codex-container-build.sh", "Scripts/run-primitive-cost-bench.py")
        digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
        hashes = {p: digest(ROOT / p) for p in paths}
        build = f"make -j4 -W {SOURCE} {TARGET}"
        with (out / "build.log").open("x") as log:
            sp.run(["bash", "Scripts/codex-container-build.sh"], cwd=ROOT,
                   stdout=log, stderr=sp.STDOUT, check=True)
            sp.run(["docker", "exec", "kona-dev", "bash", "-lc", f"cd {REMOTE} && {build}"],
                   stdout=log, stderr=sp.STDOUT, check=True)
        remote_hashes = {path: value for value, path in
                         (line.split() for line in docker("sha256sum " + " ".join((*paths, TARGET))).splitlines())}
        if any(remote_hashes[p] != value for p, value in hashes.items()):
            raise RuntimeError("Container and WSL source digests differ")
        compiler_line = next(
            (line for line in (out / "build.log").read_text().splitlines()
             if SOURCE in line.split() and "-c" in line.split()), None)
        if compiler_line is None:
            raise RuntimeError("Build log lacks the benchmark compile command")
        compiler = compiler_line.split()[0]
        if not re.fullmatch(r"[a-zA-Z0-9_+./-]+", compiler):
            raise RuntimeError(f"Unrecognized compiler command: {compiler_line}")
        manifest = dict(git_commit=output("git", "rev-parse", "HEAD").strip(),
                        tracked_status=output("git", "status", "--porcelain", "--untracked-files=no"),
                        source_sha256=hashes, binary_sha256=remote_hashes[TARGET],
                        compiler=docker(f"{compiler} --version").splitlines()[0],
                        compile_command=compiler_line, widths=widths, smoke=args.smoke,
                        warmups=warmups, trials=trials, timing_floor_ms=target_ms,
                        cpu_affinity=[0, 2], core_exclusivity="NOT_VERIFIED")
        rows = []
        for party in (0, 1):
            cpu = 2 * party
            env_cmd = (
                "lscpu; lscpu -e=CPU,CORE,SOCKET; "
                "grep -m1 '^flags' /proc/cpuinfo; "
                f"grep -E '^(processor|cpu MHz)' /proc/cpuinfo; "
                f"grep -H . /sys/devices/system/cpu/cpu{cpu}/cpufreq/"
                "{scaling_cur_freq,scaling_governor} "
                "/sys/devices/system/cpu/{isolated,nohz_full} 2>/dev/null || true"
            )
            (out / f"cpu{cpu}.before.log").write_text(docker(env_cmd))
            print(f"Measuring CPU {cpu}", flush=True)
            cmd = f"./{TARGET} {party} {warmups} {trials} {target_ms} " + " ".join(map(str, widths))
            raw = out / f"cpu{cpu}.raw.log"
            with raw.open("x") as log:
                sp.run(["docker", "exec", "kona-dev", "bash", "-lc", f"cd {REMOTE} && {cmd}"],
                       stdout=log, stderr=sp.STDOUT, check=True)
            samples, aes = read_rows(raw.read_text(), party, widths, trials, target_ms)
            rows.extend(samples)
            manifest[f"cpu{cpu}_prng_use_aes"] = aes
            (out / f"cpu{cpu}.after.log").write_text(docker(env_cmd))
        if hashes != {p: digest(ROOT / p) for p in paths} or remote_hashes[TARGET] != docker(
                f"sha256sum {TARGET}").split()[0]:
            raise RuntimeError("Benchmark source or binary changed during measurement")
        save_csv(out / "raw.csv", rows)
        save_csv(out / "summary.csv", list(summarize(rows, args.smoke)))
        (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")


if __name__ == "__main__":
    main()
