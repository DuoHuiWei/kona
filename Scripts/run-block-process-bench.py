#!/usr/bin/env python3
"""Run the ProcessParallel cut-v3 component in the existing kona-dev container."""
import argparse
import fcntl
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import secrets
import select
import signal
import socket
import struct
import subprocess as sp
import sys
import time

from kona_network_validation import NETWORK_CONFIG, STUDY_NETWORK_CONFIG, check_network, network_contract

ROOT = Path(__file__).resolve().parents[1]
DOCKER = ["docker", "exec", "kona-dev"]
REMOTE = "/usr/src/Garnet"
TARGET = "kona-block-process-bench.x"
CPU_GROUPS = ((0, 4, 8, 12), (2, 6, 10, 14))
TOPOLOGY = Path("/sys/devices/system/cpu")
SOURCE_FILES = (
    "Machines/kona-block-process-bench.cpp", "Machines/kona-block-process-executor.hpp",
    "Machines/kona-cut-v3.hpp", "Machines/kona-reduced-depth-cong-topk.hpp",
    "Machines/kona-dcf-compare.hpp", "Machines/kona-bench-affinity.hpp",
    "Networking/Player.cpp", "Networking/Player.h", "Networking/sockets.cpp", "Networking/Server.cpp",
    "Scripts/run-block-process-bench.py", "Scripts/container-network.sh",
    "Scripts/kona_network_validation.py", "Scripts/codex-container-build.sh", "Makefile",
)


def save(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n")


def output(command):
    return sp.check_output(command, text=True)


def topo(cpu, field):
    file = TOPOLOGY / f"cpu{cpu}" / "topology" / field
    return file.read_text().strip() if file.exists() else "UNKNOWN"


def topology(count):
    cpus = [CPU_GROUPS[p][b] for b in range(count) for p in range(2)]
    allowed = os.sched_getaffinity(0)
    rows = []
    cores = set()
    for cpu in cpus:
        package, core, siblings, kind = (topo(cpu, field) for field in (
            "physical_package_id", "core_id", "thread_siblings_list", "core_type"))
        if (cpu not in allowed or "UNKNOWN" in (package, core, siblings) or
                (package, core) in cores or any(
                    r["thread_siblings_list"] == siblings for r in rows)):
            raise RuntimeError(f"CPU {cpu} is unavailable or shares a visible core")
        cores.add((package, core))
        rows.append(dict(cpu=cpu, package=package, core=core,
                         thread_siblings_list=siblings, core_type=kind))
    if len({r["core_type"] for r in rows} - {"UNKNOWN"}) > 1:
        raise RuntimeError("mixed known core types")
    spare = next((cpu for cpu in sorted(allowed)
                  if (topo(cpu, "physical_package_id"), topo(cpu, "core_id")) not in cores), None)
    return rows, spare


def choose_ports(count):
    # Use a contiguous even/odd listener range below the ordinary ephemeral
    # range, probed as one set. The experiment lock covers all Kona launchers.
    ephemeral_min = int(Path("/proc/sys/net/ipv4/ip_local_port_range").read_text().split()[0])
    slots = (min(ephemeral_min, 32000) - 20000 - 8) // 2
    if slots <= 0:
        raise RuntimeError("no configured port range below ephemeral ports")
    for _ in range(128):
        base = 20000 + 2 * secrets.randbelow(slots)
        with ExitStack() as stack:
            sockets = [stack.enter_context(socket.socket()) for _ in range(2 * count)]
            try:
                for i, sock in enumerate(sockets):
                    sock.bind(("127.0.0.1", base+i))
            except OSError:
                continue
            return [base+2*i for i in range(count)]
    raise RuntimeError("no free listener port range")


def tcp_evidence(processes, ports):
    owners = {}
    for i, process in enumerate(processes):
        for path in Path(f"/proc/{process.pid}/fd").iterdir():
            try:
                link = os.readlink(path)
            except FileNotFoundError:
                continue
            if link.startswith("socket:["):
                owners[link[8:-1]] = i
    established = []
    for line in Path("/proc/net/tcp").read_text().splitlines()[1:]:
        words = line.split()
        if words[3] == "01" and words[9] in owners:
            local, remote = (int(words[index].split(":")[1], 16) for index in (1, 2))
            established.append((owners[words[9]], local, remote))
    pairs = []
    for block, base in enumerate(ports):
        listener = base+1
        links = [(sport, dport) for owner, sport, dport in established
                 if owner == 2*block and dport == listener]
        if len(links) != 1:
            raise RuntimeError(f"expected one block {block} peer socket, got {links}")
        sport, dport = links[0]
        if (2*block+1, dport, sport) not in established or sport % 2 or dport % 2 != 1:
            raise RuntimeError(f"block {block}: peer sockets do not use opposite tc lanes: {links}")
        pairs.append(dict(block=block, p0_pid=processes[2*block].pid, p1_pid=processes[2*block+1].pid,
                          p0_local=sport, p1_local=dport, p0_to_p1_class="1:20", p1_to_p0_class="1:10"))
    return pairs


def interrupted(signum, _frame):
    raise InterruptedError(f"received signal {signum}")


def inside(args):
    layout = parse_layout(args.layout)
    logs = Path.cwd() / "logs"
    logs.mkdir()
    allowed = os.sched_getaffinity(0)
    topo_rows, spare = topology(len(layout))
    if spare is not None:
        os.sched_setaffinity(0, {spare})
        # Children restore the inherited full available set before binding.
    ports = choose_ports(len(layout))
    children = []
    failure_injected = False
    save(logs / "topology.json", dict(workers=topo_rows, supervisor_cpu=spare,
                                     host_physical_mapping="UNKNOWN", ports=ports))

    with ExitStack() as files:
        owned = set()

        def pipe():
            endpoints = os.pipe()
            owned.update(endpoints)
            return endpoints

        def close(fd):
            owned.remove(fd)
            os.close(fd)

        ready_read, ready_write = pipe()
        candidates = {(b, p): pipe() for b in range(1, len(layout)) for p in range(2)}
        gates = [pipe() for _ in topo_rows]
        deadline = time.monotonic() + args.timeout

        def live():
            for i, process in enumerate(children):
                code = process.poll()
                if code is not None and code != 0:
                    raise RuntimeError(f"worker {i} exit {code}")
            if time.monotonic() >= deadline:
                raise TimeoutError("process component deadline")

        def barrier(label):
            workers = set()
            while len(workers) < len(topo_rows):
                live()
                if not select.select([ready_read], [], [], 0.05)[0]:
                    continue
                events = os.read(ready_read, len(topo_rows) - len(workers))
                if not events:
                    raise RuntimeError(f"{label}: worker control pipe closed")
                for worker in events:
                    if worker >= len(topo_rows) or worker in workers:
                        raise RuntimeError(f"{label}: invalid worker barrier event {worker}")
                    workers.add(worker)

        def release(stamp):
            for _, fd in gates:
                os.write(fd, struct.pack("=q", stamp))

        try:
            # The supervisor sits on its own core where available. A new
            # subprocess gets only its intended pipe endpoints and CPU.
            for i, row in enumerate(topo_rows):
                b, p = divmod(i, 2)
                ipc = ([candidates[b, p][1]] if b else
                       [candidates[j, p][0] for j in range(1, len(layout))])
                gate = gates[i][0]
                args_worker = [os.getpid(), p, b, row["cpu"], ports[b], args.k, args.layout,
                               args.pcm_profile or args.profile, args.fixture, args.measurement, ready_write, gate, *ipc]
                log = files.enter_context((logs / f"block-{b}-P{p}.log").open("wb"))
                children.append(sp.Popen(
                    [f"{REMOTE}/{TARGET}", *map(str, args_worker)],
                    stdout=log, stderr=sp.STDOUT, pass_fds=(ready_write, gate, *ipc),
                    preexec_fn=lambda: os.sched_setaffinity(0, allowed)))
                close(gate)
                for fd in ipc:
                    close(fd)
            close(ready_write)
            barriers = []
            for window in ("warmup", "formal"):
                barrier(window + ":ready")
                if window == "warmup":
                    save(logs / "tcp.json", tcp_evidence(children, ports))
                    if args.inject_exit:
                        children[-1].kill()
                        failure_injected = True
                        children[-1].wait()
                        live()
                start = time.monotonic_ns() + 20_000_000
                release(start)
                barrier(window + ":candidates")
                pcm_release = time.monotonic_ns()
                release(pcm_release)
                barrier(window + ":finished")
                finished_barrier = time.monotonic_ns()
                release(finished_barrier)
                barriers.append(dict(window=window, start_ns=start, pcm_release_ns=pcm_release,
                                     finished_barrier_ns=finished_barrier))
            save(logs / "barriers.json", barriers)
            while any(process.poll() is None for process in children):
                live()
                time.sleep(0.01)
            live()
        finally:
            stopped = [i for i, process in enumerate(children) if process.poll() is None]
            for i in stopped:
                children[i].kill()
            for process in children:
                process.wait()
            save(logs / "exit-status.json", dict(codes=[p.returncode for p in children],
                 supervisor_terminated=stopped, injected_exit=failure_injected,
                 survivors=[p.pid for p in children if Path(f"/proc/{p.pid}").exists()]))
            for fd in list(owned):
                close(fd)


def parse_layout(value):
    try:
        result = [int(x) for x in value.split(",") if x.isascii() and x.isdecimal()]
    except ValueError as error:
        raise ValueError("layout must contain positive decimal sizes") from error
    if not 2 <= len(result) <= 4 or len(result) != len(value.split(",")) or min(result) < 1:
        raise ValueError("require two to four positive decimal block sizes")
    return result


def tagged(text, label):
    return [dict(token.split("=", 1) for token in line.split()[1:])
            for line in text.splitlines() if line.startswith(label + " ")]


def summarize(out, args):
    layout = parse_layout(args.layout)
    logs = out / "logs"
    job = json.loads((logs / "exit-status.json").read_text())
    if job["codes"] != [0] * (len(layout)*2) or job["survivors"]:
        raise RuntimeError("worker exit check failed")
    blocks = {}
    for b in range(len(layout)):
        for p in range(2):
            text = (logs / f"block-{b}-P{p}.log").read_text()
            worker, = tagged(text, "PROCESS_WORKER")
            verified, = tagged(text, "PROCESS_CHECK")
            if (int(worker["cpu"]) != CPU_GROUPS[p][b] or int(worker["party"]) != p or
                    int(worker["block"]) != b or verified["correctness"] != "PASS" or
                    verified["local_candidates"] != "PASS"):
                raise RuntimeError("identity or verification failed")
            check_layers = args.measurement == "validation"
            expected_pairs = int(worker["plan_comparisons"]) if check_layers else 0
            if (verified["layer_correctness"] != ("PASS" if check_layers else "SKIPPED") or
                    int(verified["checked_pairs"]) != expected_pairs):
                raise RuntimeError("layer snapshot accounting failed")
            blocks[b, p] = dict(worker=worker, verified=verified,
                windows={r["window"]: r for r in tagged(text, "PROCESS_WINDOW")},
                metrics={(r["window"], r["step"]): r for r in tagged(text, "PROCESS_METRIC")},
                inbox={(r["window"], int(r["block"])): r["share_checksum"]
                       for r in tagged(text, "PROCESS_INBOX")},
                pcm_checks={r["window"]: r for r in tagged(text, "PROCESS_PCM")})
    counts = ("sent_bytes", "exchange_rounds", "logical_rounds", "transport_actions", "dcf_calls", "comparisons")
    windows = {}
    barriers = {r["window"]: r for r in json.loads((logs / "barriers.json").read_text())}
    for window in ("warmup", "formal"):
        totals = []
        timings = []
        for p in range(2):
            coordinator = blocks[0, p]
            block_counts = []
            output_rows = []
            for b in range(len(layout)):
                row = blocks[b, p]
                timing = {k: int(v) for k, v in row["windows"][window].items() if k != "window"}
                if timing["candidate_share_checksum"] != int(coordinator["inbox"][window, b]):
                    raise RuntimeError("IPC candidate shares changed or were routed incorrectly")
                peer = blocks[b, 1-p]["metrics"]
                for step in ("block", "pcm"):
                    m = row["metrics"][window, step]
                    if any(m[k] != peer[window, step][k] or m[k] != row["metrics"]["warmup", step][k]
                           for k in counts):
                        raise RuntimeError("party or warmup/formal count mismatch")
                block_metric = row["metrics"][window, "block"]
                if block_metric["comparisons"] != row["worker"]["plan_comparisons"]:
                    raise RuntimeError("block schedule comparator count mismatch")
                block_counts.append({k: int(block_metric[k]) for k in counts})
                pcm_metric = row["metrics"][window, "pcm"]
                connection = {k: int(block_metric[k]) + int(pcm_metric[k]) for k in counts}
                connection["communication_ms"] = (float(block_metric["communication_ms"])
                                                  + float(pcm_metric["communication_ms"]))
                output_rows.append(dict(block=b, **timing, block_metric=block_metric,
                                        connection_total=connection,
                                        block_wall_ns=timing["block_finished_ns"]-timing["started_ns"]))
            pcm = coordinator["metrics"][window, "pcm"]
            check = coordinator["pcm_checks"][window]
            if check["correctness"] != "PASS":
                raise RuntimeError("PCM verification failed")
            if any(check[k] != blocks[0, 1-p]["pcm_checks"][window][k] for k in
                   ("candidate_checksum", "rank_checksum", "mask_checksum")):
                raise RuntimeError("party PCM verification digests disagree")
            totals.append(dict(party=p, block_counts=block_counts, pcm=pcm, pcm_check=check,
                               workers=output_rows,
                               total={k: sum(c[k] for c in block_counts) + int(pcm[k]) for k in counts},
                               block_critical_path_logical_rounds=max(c["logical_rounds"] for c in block_counts),
                               pcm_logical_rounds=int(pcm["logical_rounds"]),
                               critical_path_logical_rounds=max(c["logical_rounds"] for c in block_counts)
                                   + int(pcm["logical_rounds"])))
            timings += output_rows
        start = barriers[window]["start_ns"]
        starts = [r["started_ns"] for r in timings]
        end_block = max(r["block_finished_ns"] for r in timings)
        ends = [party["workers"][0]["finished_ns"] for party in totals]
        for party in totals:
            leader = party["workers"][0]
            party.update(online_ns=leader["finished_ns"]-start,
                         pcm_ns=leader["finished_ns"]-leader["pcm_started_ns"],
                         pcm_gate_wait_ns=leader["pcm_started_ns"]-leader["candidates_ready_ns"])
        if any(r["release_ns"] != start for r in timings) or min(starts) < start:
            raise RuntimeError("inconsistent common start")
        earliest_pcm = min(p["workers"][0]["pcm_started_ns"] for p in totals)
        last_candidates = max(r["candidates_ready_ns"] for r in timings)
        if not start <= end_block <= last_candidates <= barriers[window]["pcm_release_ns"] <= earliest_pcm:
            raise RuntimeError("PCM was not gated after all candidates")
        windows[window] = dict(parties=totals, online_ms=(max(ends)-start)/1e6,
            start_skew_ms=(max(starts)-min(starts))/1e6, block_phase_ms=(end_block-start)/1e6,
            collection_tail_ms=(last_candidates-end_block)/1e6, candidate_barrier_tail_ms=(earliest_pcm-last_candidates)/1e6,
            pcm_wall_ms=(max(ends)-earliest_pcm)/1e6,
            critical_party=max(range(2), key=lambda p: ends[p]),
            max_individual_block_ms=max(r["block_wall_ns"] for r in timings)/1e6)
    save(out / "summary.json", windows)
    return windows


def stop_runtime(runtime):
    # Bound cleanup to the identifier allocated by this launcher.
    script = """
from pathlib import Path
import os, signal, sys, time
marker = ('KONA_PROCESS_RUNTIME=' + sys.argv[1]).encode()
limit = time.monotonic() + 5
while True:
    found = []
    for p in Path('/proc').glob('[0-9]*/environ'):
        try:
            if marker in p.read_bytes().split(b'\\0'):
                found.append(int(p.parent.name))
        except OSError:
            continue
    if not found:
        break
    for pid in found:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if time.monotonic() >= limit:
        raise SystemExit('runtime processes survived cleanup')
    time.sleep(0.02)
"""
    sp.run([*DOCKER, "python3", "-c", script, runtime], check=True, timeout=10)


def outer(args):
    env = dict(os.environ, KONA_CONTAINER="kona-dev", KONA_NETWORK_PRIVILEGED="1")
    contract = network_contract(args.profile, "serialized", container="kona-dev")
    out = args.output.resolve()
    with open("/tmp/kona-bench-experiment.lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        out.mkdir(parents=True, exist_ok=False)
        revision = output(["git", "rev-parse", "HEAD"]).strip()
        hashes = {path: hashlib.sha256((ROOT / path).read_bytes()).hexdigest() for path in SOURCE_FILES}
        manifest = dict(revision=revision, sources=hashes, layout=args.layout, k=args.k, profile=contract,
                        fixture=args.fixture, measurement=args.measurement, material_mode="cached-l2",
                        chunking="off", cpu_groups=[group[:len(parse_layout(args.layout))] for group in CPU_GROUPS])
        if args.pcm_profile:
            manifest["pcm_profile"] = args.pcm_profile
        save(out / "manifest.json", manifest)
        runtime = None
        touched = False
        failed = None
        cleanup = []
        network = ["bash", str(ROOT / "Scripts/container-network.sh")]
        try:
            if any(not line.startswith("qdisc noqueue ") for line in
                   output([*DOCKER, "tc", "qdisc", "show", "dev", "lo"]).splitlines()):
                raise RuntimeError("existing network shaping on lo")
            if tuple(output([*DOCKER, "ps", "-eo", "comm="]).split()) != ("bash", "ps"):
                raise RuntimeError("expected idle kona-dev")
            with (out / "build.log").open("w") as log:
                for cmd in (["bash", "Scripts/codex-container-build.sh"],
                            [*DOCKER, "bash", "-lc", f"cd {REMOTE} && make -j4 {TARGET}"]):
                    sp.run(cmd, check=True, stdout=log, stderr=sp.STDOUT, env=env, timeout=300)
            digests = output([*DOCKER, "sha256sum", *(f"{REMOTE}/{p}" for p in SOURCE_FILES)])
            actual = {p.removeprefix(REMOTE + "/"): sha for sha, p in
                      (line.split(maxsplit=1) for line in digests.splitlines())}
            if actual != hashes:
                raise RuntimeError("container/source SHA mismatch")
            setup = """
from pathlib import Path
import tempfile
names = ('k0', 'k1', 'r0', 'r1')
sources = [Path(base) / sub for base in
           ('/usr/src/Garnet', '/tmp/kona-accounting-regression', '/tmp/kona-reference-regression')
           for sub in ('Player-Data/2-fss', 'Player-Data')]
keys = next((d for d in sources if all((d / f).is_file() and (d / f).stat().st_size for f in names)), None)
if keys is None:
    raise SystemExit('cached L2 component material missing')
runtime = Path(tempfile.mkdtemp(prefix='kona-block-process-'))
dest = runtime / 'Player-Data/2-fss'
dest.mkdir(parents=True)
for f in names:
    (dest / f).symlink_to(keys / f)
print(runtime)
"""
            runtime = output([*DOCKER, "python3", "-c", setup]).strip()
            identity_cmd = [*DOCKER, "sha256sum", f"{REMOTE}/{TARGET}",
                            *(f"{runtime}/Player-Data/2-fss/{k}" for k in ("k0", "k1", "r0", "r1"))]
            identity = output(identity_cmd)
            manifest.update(binary_and_material_sha256=identity.splitlines())
            save(out / "manifest.json", manifest)
            features = output([*DOCKER, "ethtool", "-k", "lo"])
            feature_names = {"tso": "tcp-segmentation-offload", "gso": "generic-segmentation-offload",
                             "gro": "generic-receive-offload"}
            flags = [item for short, full in feature_names.items() for item in
                     (short, next(line.split()[1] for line in features.splitlines() if line.startswith(full + ":")))]
            touched = True
            result = sp.run([*network, args.profile, "lo", "--pacing", "serialized"], text=True,
                            stdout=sp.PIPE, stderr=sp.STDOUT, env=env)
            (out / "network-apply.log").write_text(result.stdout)
            result.check_returncode()

            def network_state(label):
                state = output([*DOCKER, "bash", "-lc",
                    "tc -s qdisc show dev lo; tc -s class show dev lo; tc -s filter show dev lo; ethtool -k lo"])
                (out / f"network-{label}.log").write_text(state)
                check_network(state, args.profile, "serialized", result.stdout, contract)
                if not all(f"flowid 1:{lane}" in state for lane in (10, 20)):
                    raise RuntimeError("missing shared tc filters")

            network_state("before")
            cmd = ["docker", "exec", "-w", runtime, "-e", f"KONA_PROCESS_RUNTIME={runtime}", "kona-dev",
                   "python3", f"{REMOTE}/Scripts/run-block-process-bench.py", "--inside",
                   "--layout", args.layout, "--k", str(args.k), "--profile", args.profile,
                   "--fixture", args.fixture, "--measurement", args.measurement, "--timeout", str(args.timeout)]
            if args.pcm_profile:
                cmd += ["--pcm-profile", args.pcm_profile]
            if args.inject_exit:
                cmd.append("--inject-exit")
            with (out / "supervisor.log").open("w") as log:
                run = sp.run(cmd, stdout=log, stderr=sp.STDOUT, timeout=args.timeout+15)
            sp.run(["docker", "cp", f"kona-dev:{runtime}/logs", str(out / "logs")], check=True)
            network_state("after")
            if (output(identity_cmd) != identity or
                    any(hashlib.sha256((ROOT / path).read_bytes()).hexdigest() != sha for path, sha in hashes.items())):
                raise RuntimeError("source, binary or cached key changed")
            if args.inject_exit:
                status = json.loads((out / "logs/exit-status.json").read_text())
                if not run.returncode or not status["injected_exit"] or status["survivors"]:
                    raise RuntimeError("injected exit cleanup check failed")
            else:
                run.check_returncode()
                windows = summarize(out, args)
                print(f"online_ms={windows['formal']['online_ms']:.6f}", flush=True)
        except BaseException as exc:
            failed = str(exc) or type(exc).__name__
            raise
        finally:
            try:
                if runtime:
                    stop_runtime(runtime)
                    if not (out / "logs").exists():
                        sp.run(["docker", "cp", f"kona-dev:{runtime}/logs", str(out / "logs")],
                               check=False, timeout=10)
            except Exception as error:
                cleanup.append(str(error))
            finally:
                if touched:
                    with (out / "network-cleanup.log").open("w") as log:
                        for cmd in ([*network, "--clear", "--dev", "lo"],
                                    ["docker", "exec", "--privileged", "kona-dev", "ethtool", "-K", "lo", *flags]):
                            if sp.run(cmd, stdout=log, stderr=sp.STDOUT, env=env).returncode:
                                cleanup.append("network restore failed")
                    if any(not line.startswith("qdisc noqueue ") for line in
                           output([*DOCKER, "tc", "qdisc", "show", "dev", "lo"]).splitlines()):
                        cleanup.append("network qdisc still active")
                    restored = output([*DOCKER, "ethtool", "-k", "lo"])
                    for short, state in zip(flags[::2], flags[1::2]):
                        line = next(s for s in restored.splitlines() if s.startswith(feature_names[short] + ":"))
                        if line.split()[1] != state:
                            cleanup.append(f"{short} offload restore failed")
                save(out / "status.json", dict(status="FAILED" if failed or cleanup else "PASS",
                                               error=failed, cleanup=cleanup, injected=args.inject_exit))
            if cleanup and not failed:
                raise RuntimeError(cleanup)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--layout", required=True)
    parser.add_argument("--k", required=True, type=int)
    parser.add_argument("--profile", choices=STUDY_NETWORK_CONFIG, required=True)
    parser.add_argument("--pcm-profile", choices=NETWORK_CONFIG,
                        help="use an existing PCM policy independently of shaping")
    parser.add_argument("--fixture", choices=("unique", "ties"), default="unique")
    parser.add_argument("--measurement", choices=("validation", "performance"), default="validation")
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--inside", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--inject-exit", action="store_true", help="verify failure cleanup before timing")
    args = parser.parse_args()
    if (args.timeout <= 0 or not 1 <= args.k <= sum(parse_layout(args.layout)) or
            (not args.inside and args.output is None)):
        parser.error("invalid size, timeout or output directory")
    if args.profile not in NETWORK_CONFIG and not args.pcm_profile:
        parser.error("experimental shaping requires an explicit --pcm-profile")
    signal.signal(signal.SIGTERM, interrupted)
    if args.inside:
        inside(args)
    else:
        os.chdir(ROOT)
        outer(args)


if __name__ == "__main__":
    main()
