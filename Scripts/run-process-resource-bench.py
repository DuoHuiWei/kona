#!/usr/bin/env python3
"""Standalone local compute and shared serialized transport measurements."""
import argparse
from contextlib import ExitStack
import csv
import fcntl
import hashlib
import importlib.util
import itertools
import json
import os
from pathlib import Path
import random
import signal
import subprocess as sp
import sys
import time

import kona_network_validation as net

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "Scripts" / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


compute = load("run-primitive-thread-cost-bench.py")
transport = load("run-block-process-bench.py")
DOCKER, REMOTE, TARGET = compute.DOCKER, compute.REMOTE, "kona-process-resource-bench.x"
PROFILES = ("super-dc", "lan", "mid-lan", "mid-wan", "wan", "low-bw-low-delay", "high-bw-high-delay")
SHAPES = {"ppc": (16, 16, 8, 4, 4, 4, 2, 16), "dcf": (8,)}
FILES = sorted(set(compute.FILES + transport.SOURCE_FILES + (
    "Machines/kona-process-resource-bench.cpp", "Scripts/run-process-resource-bench.py",
    "Tools/octetStream.h", "Tools/octetStream.cpp")))
COMPUTE = ("operation", "mode", "width", "bits", "trial", "attempt", "repeats", "offset",
           "items", "release_ns", "start_ns", "stop_ns", "shortest_ns", "digest")
COMM = ("mode", "width", "setup_ns", "connected_ns", "warm_release_ns", "warm_start_ns",
        "warm_stop_ns", "release_ns", "start_ns", "stop_ns", "sent", "received", "exchanges", "check")
ROUND = ("stage", "round", "start_ns", "stop_ns", "sent", "received")


def save(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n")


def rows(path, tag, fields, strings=()):
    with path.open() as raw:
        for line in raw:
            if line.startswith(tag + " "):
                values = next(csv.reader([line[len(tag)+1:]]))
                yield {key: val if key in strings else int(val)
                       for key, val in zip(fields, values, strict=True)}


def write_csv(path, data):
    with path.open("x", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(data[0]))
        writer.writeheader()
        writer.writerows(data)


def state():
    return "\n".join(sp.check_output(["tc", "-s", section, "show", "dev", "lo"], text=True)
                     for section in ("qdisc", "class", "filter"))


def worker_group(path, count, kind, arguments, allowed, ports=()):
    path.mkdir()
    with ExitStack() as stack:
        workers, sends, receives = [], [], []
        def terminate(proc):
            if proc.poll() is None:
                proc.kill()
            proc.wait()
        for slot, party in itertools.product(range(count), range(2)):
            go, send = os.pipe()
            receive, report = os.pipe()
            sends.append(send)
            receives.append(receive)
            stack.callback(os.close, send)
            stack.callback(os.close, receive)
            tail = ([ports[slot], *arguments] if ports else arguments)
            command = [f"{REMOTE}/{TARGET}", *map(str, (os.getpid(), go, report, party, slot, count, kind, *tail))]
            with (path / f"P{party}-{slot}.raw.log").open("xb") as log:
                try:
                    proc = sp.Popen(command, stdout=log, stderr=sp.STDOUT, pass_fds=(go, report),
                                    preexec_fn=lambda: os.sched_setaffinity(0, allowed))
                finally:
                    os.close(go)
                    os.close(report)
            stack.callback(terminate, proc)
            workers.append(proc)
        with (path / "gate.csv").open("x", newline="") as out:
            writer = csv.writer(out)
            writer.writerow(["window", "release_ns", *(f"P{p}-{s}_elapsed_ns" for s in range(count) for p in range(2))])
            for i in itertools.count():
                signals = [compute.read_signal(fd) for fd in receives]
                if signals == [None] * len(workers):
                    break
                if signals != [-1] * len(workers) or (ports and i >= 2):
                    raise RuntimeError(f"unmatched readiness: {signals}")
                if ports and i == 0:
                    save(path / "connections.json", transport.tcp_evidence(workers, ports))
                release = time.monotonic_ns() + 2_000_000
                for fd in sends:
                    os.write(fd, compute.WORDS.pack(release))
                elapsed = []
                if not ports:
                    elapsed = [compute.read_signal(fd) for fd in receives]
                    if any(t is None or t <= 0 for t in elapsed):
                        raise RuntimeError("missing compute duration")
                    for fd in sends:
                        os.write(fd, compute.WORDS.pack(min(elapsed)))
                writer.writerow([i, release, *elapsed])
                if i and i % 250 == 0:
                    out.flush()
                    print(f"{path} windows={i}", flush=True)
        if ports and i != 2:
            raise RuntimeError("expected warm and formal releases")
        statuses = [proc.wait(timeout=10) for proc in workers]
        save(path / "exit.json", statuses)
        if any(statuses):
            raise RuntimeError(f"worker failure: {statuses}")
        for slot, party in itertools.product(range(count), range(2)):
            worker = workers[2*slot+party]
            affinity, = rows(path / f"P{party}-{slot}.raw.log", "AFFINITY", ("pid", "party", "slot", "cpu"))
            if tuple(affinity.values()) != (worker.pid, party, slot, transport.CPU_GROUPS[party][slot]):
                raise RuntimeError("wrong observed process affinity")


def check_comm(path, p, width, mode, rep, order, profile, position):
    workers, rounds = [], []
    for slot, party in itertools.product(range(p), range(2)):
        log = path / f"P{party}-{slot}.raw.log"
        identity = dict(profile=profile, processes=p, total_width=p*width, repeat=rep, order=order,
                        position=position, party=party, slot=slot, raw_log=str(log))
        result, = rows(log, "COMM", COMM, ("mode", "check"))
        expected = sum(SHAPES[mode])*width
        if (result["mode"], result["width"], result["sent"], result["received"], result["exchanges"],
            result["check"]) != (mode, width, expected, expected, len(SHAPES[mode]), "PASS"):
            raise RuntimeError("unexpected sequence accounting")
        if not (result["setup_ns"] <= result["connected_ns"] <= result["warm_release_ns"] <=
                result["warm_start_ns"] < result["warm_stop_ns"] <= result["release_ns"] <=
                result["start_ns"] < result["stop_ns"]):
            raise RuntimeError("warmup/formal boundary failed")
        worker_rounds = list(rows(log, "ROUND", ROUND, ("stage",)))
        expected_rounds = [("warmup", i+1, 1 << 20) for i in range(2)] + [
            ("formal", i+1, factor*width) for i, factor in enumerate(SHAPES[mode])]
        previous = 0
        for row, (stage, number, size) in zip(worker_rounds, expected_rounds, strict=True):
            low, high = (result["start_ns"], result["stop_ns"]) if stage == "formal" else (
                result["warm_start_ns"], result["warm_stop_ns"])
            if ((row["stage"], row["round"], row["sent"], row["received"]) != (stage, number, size, size)
                    or not max(previous, low) <= row["start_ns"] < row["stop_ns"] <= high):
                raise RuntimeError("per-round accounting failed")
            previous = row["stop_ns"]
            rounds.append(dict(**identity, mode=mode, **row))
        workers.append(dict(**identity, **result))
    if len({row["release_ns"] for row in workers}) != 1:
        raise RuntimeError("different formal release times")
    write_csv(path / "workers.csv", workers)
    write_csv(path / "rounds.csv", rounds)


def inside(args):
    allowed = os.sched_getaffinity(0)
    topology, spare = transport.topology(max(args.processes))
    save(Path("topology.json"), dict(guest_cpus=topology, supervisor_cpu=spare,
                                    host_physical_mapping="UNKNOWN", core_exclusivity="NOT_VERIFIED"))
    if spare is not None:
        os.sched_setaffinity(0, {spare})
    if args.kind == "compute":
        for p in args.processes:
            worker_group(Path(f"p{p}"), p, "compute",
                         [*( (1, 2, 12) if args.smoke else (5, 20, 100) ), *args.widths], allowed)
        return
    rng = random.Random(20261230)
    schedule = []
    for p, width in itertools.product(args.processes, args.widths):
        order = ["ppc-dcf", "dcf-ppc"] * (1 if args.smoke else 3)
        rng.shuffle(order)
        schedule.extend((p, width, rep, modes) for rep, modes in enumerate(order, 1))
    rng.shuffle(schedule)
    write_csv(Path("schedule.csv"), [dict(index=i, processes=p, total_width=w, repeat=r, order=o)
                    for i, (p, w, r, o) in enumerate(schedule, 1)])
    for index, (p, width, rep, order) in enumerate(schedule, 1):
        print(f"{args.profile} pair {index}/{len(schedule)} p={p} width={width} {order}", flush=True)
        for pos, mode in enumerate(order.split("-"), 1):
            path = Path(f"{index:03d}-{pos}-{mode}")
            before = state()
            worker_group(path, p, "comm", [width//p, mode], allowed, transport.choose_ports(p))
            (path / "network-before.txt").write_text(before)
            (path / "network-after.txt").write_text(state())
            check_comm(path, p, width//p, mode, rep, order, args.profile, pos)


def outer(args):
    out = args.output.resolve()
    env = dict(os.environ, KONA_CONTAINER="kona-dev", KONA_NETWORK_PRIVILEGED="1")
    network = ["bash", str(ROOT / "Scripts/container-network.sh")]
    def run(cmd, **kwargs):
        return sp.run(cmd, cwd=ROOT, env=env, check=True, text=True, **kwargs)
    def read(cmd):
        return run(cmd, stdout=sp.PIPE).stdout
    with open("/tmp/kona-bench-experiment.lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        out.mkdir(parents=True, exist_ok=False)
        if read([*DOCKER, "ps", "-eo", "comm="]).split() != ["bash", "ps"]:
            raise RuntimeError("expected idle container")
        if any(not line.startswith("qdisc noqueue ") for line in
               read([*DOCKER, "tc", "qdisc", "show", "dev", "lo"]).splitlines()):
            raise RuntimeError("unexpected pre-existing shaping")
        with (out / "build.log").open("w") as log:
            for command in (["bash", "Scripts/codex-container-build.sh"],
                            [*DOCKER, "bash", "-lc", f"cd {REMOTE} && make -j4 {TARGET}"]):
                run(command, stdout=log, stderr=sp.STDOUT, timeout=300)
        hashes = {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in FILES}
        def fingerprint():
            entries = read([*DOCKER, "sha256sum", *(f"{REMOTE}/{name}" for name in (*FILES, TARGET))])
            return dict((path.removeprefix(REMOTE+"/"), sha)
                        for sha, path in (line.split() for line in entries.splitlines()))
        identity = fingerprint()
        if any(identity[name] != sha for name, sha in hashes.items()):
            raise RuntimeError("container source mismatch")
        save(out / "manifest.json", dict(revision=read(["git", "rev-parse", "HEAD"]).strip(),
                identity=identity, settings={k: str(v) if isinstance(v, Path) else v for k,v in vars(args).items()}))
        environment = read([*DOCKER, "bash", "-lc",
                f"cd {REMOTE} && uname -a && lscpu && lscpu -e && g++ --version && make -Bn {TARGET} | tail -4"])
        (out / "environment.txt").write_text(environment)
        features = read([*DOCKER, "ethtool", "-k", "lo"])
        label_map = {"tso": "tcp-segmentation-offload", "gso": "generic-segmentation-offload",
                     "gro": "generic-receive-offload"}
        flags = [item for short, long in label_map.items() for item in
                 (short, next(line.split()[1] for line in features.splitlines() if line.startswith(long+":")))]
        for profile in (args.profiles if args.kind == "comm" else ["local"]):
            sub = out / profile
            sub.mkdir()
            runtime = read([*DOCKER, "mktemp", "-d", "/tmp/kona-process-resource.XXXXXXXX"]).strip()
            try:
                if profile != "local":
                    contract = net.network_contract(profile, "serialized", container="kona-dev")
                    applied = read([*network, profile, "lo", "--pacing", "serialized"])
                    (sub/"network-apply.log").write_text(applied)
                    current = read([*DOCKER, "bash", "-lc",
                                    "tc -s qdisc show dev lo; tc -s class show dev lo; tc -s filter show dev lo; ethtool -k lo"])
                    net.check_network(current, profile, "serialized", applied, contract)
                    if not all(f"flowid 1:{lane}" in current for lane in (10,20)):
                        raise RuntimeError("direction lanes missing")
                    (sub/"network-config.txt").write_text(current)
                command = ["docker", "exec", "-w", runtime, "-e", f"KONA_PROCESS_RUNTIME={runtime}", "kona-dev", "python3",
                           f"{REMOTE}/Scripts/run-process-resource-bench.py", args.kind, "--inside",
                           "--processes", *map(str,args.processes), "--widths", *map(str,args.widths),
                           "--profile", profile]
                if args.smoke:
                    command.append("--smoke")
                with (sub/"supervisor.log").open("w") as log:
                    run(command, stdout=log, stderr=sp.STDOUT)
                if (fingerprint() != identity or any(hashlib.sha256((ROOT / name).read_bytes()).hexdigest() != sha
                                                      for name, sha in hashes.items())):
                    raise RuntimeError("source or binary drift")
                (sub/"PASS").touch()
            finally:
                try:
                    transport.stop_runtime(runtime)
                finally:
                    restore_network(out=sub, profile=profile, network=network,
                                    flags=flags, label_map=label_map, run=run, read=read,
                                    runtime=runtime)
            print(f"completed {profile}", flush=True)


def restore_network(out, profile, network, flags, label_map, run, read, runtime):
    try:
        if profile != "local":
            try:
                run([*network, "--clear", "--dev", "lo"], stdout=sp.DEVNULL)
            finally:
                run(["docker", "exec", "--privileged", "kona-dev", "ethtool", "-K", "lo", *flags])
        after = read([*DOCKER, "ethtool", "-k", "lo"])
        (out/"offload-after.txt").write_text(after)
        if any(next(line.split()[1] for line in after.splitlines() if line.startswith(label_map[short]+":"))
               != value for short,value in zip(flags[::2],flags[1::2])):
            raise RuntimeError("offload restore failed")
        qdisc = read([*DOCKER,"tc","qdisc","show","dev","lo"])
        (out/"qdisc-after.txt").write_text(qdisc)
        if any(not line.startswith("qdisc noqueue ") for line in qdisc.splitlines()):
            raise RuntimeError("qdisc restore failed")
    finally:
        run(["docker","cp",f"kona-dev:{runtime}/.",str(out)])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("comm", "compute"))
    parser.add_argument("--inside", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--profile", default="local", help=argparse.SUPPRESS)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--profiles", choices=PROFILES, nargs="+", default=PROFILES)
    parser.add_argument("--processes", type=int, choices=(1,2,4), nargs="+", default=(1,2,4))
    parser.add_argument("--widths", type=int, nargs="+")
    args = parser.parse_args()
    if args.widths is None:
        args.widths = compute.STD_WIDTHS if args.kind == "compute" else [16,32,128,1024,8192,32768,65536]
    if (not args.inside and args.output is None or
        any(len(seq)!=len(set(seq)) for seq in (args.widths,args.processes,args.profiles)) or
        any(not 1 <= width <= 65536 or width % max(args.processes) for width in args.widths)):
        parser.error("invalid output or widths/process budgets")
    signal.signal(signal.SIGTERM, transport.interrupted)
    (inside if args.inside else outer)(args)


if __name__ == "__main__":
    main()
