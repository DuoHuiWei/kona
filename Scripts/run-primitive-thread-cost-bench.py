#!/usr/bin/env python3
"""Synchronized local-only primitive measurements in the existing kona-dev."""
import argparse
import csv
import fcntl
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import select
import signal
import struct
import subprocess as sp
import sys
import time

SPEC = importlib.util.spec_from_file_location("legacy", Path(__file__).with_name("run-primitive-cost-bench.py"))
legacy = importlib.util.module_from_spec(SPEC)
sys.dont_write_bytecode = True
SPEC.loader.exec_module(legacy)
ROOT, REMOTE = legacy.ROOT, legacy.REMOTE
SOURCE = "Machines/kona-primitive-thread-cost-bench.cpp"
TARGET = "kona-primitive-thread-cost-bench.x"
STD_WIDTHS = [128, 1024, 8192, 32768, 65536]
FILES = (SOURCE, "Machines/kona-primitive-cost-bench.cpp", "Machines/kona-local-executor.hpp",
         "Machines/kona-bench-affinity.hpp", "Tools/random.h", "Tools/random.cpp", "Math/Z2k.h",
         "Math/Z2k.hpp", "CONFIG", "Makefile", "Scripts/codex-container-build.sh",
         "Scripts/run-primitive-cost-bench.py", "Scripts/run-primitive-thread-cost-bench.py")
DOCKER = ["docker", "exec", "kona-dev"]
WORDS = struct.Struct("=q")
WINDOW = ("operation","mode","width","trial","release_ns","start_ns","stop_ns","kernel_begin_ns",
          "kernel_end_ns","executor_dispatch_ns","executor_wait_ns","operations","active_threads")
SLICE = ("operation","mode","width","trial","worker","cpu","operations","start_ns","stop_ns")


def need(ok, message):
    if not ok:
        raise RuntimeError(message)


def settings(smoke):
    return (1, 2, 12) if smoke else (5, 20, 100)


def store(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n")


def read_signal(fd):
    if not select.select([fd], [], [], 90)[0]:
        raise TimeoutError("local synchronization deadline")
    data = os.read(fd, WORDS.size)
    if not data:
        return None
    need(len(data) == WORDS.size, "partial local control message")
    return WORDS.unpack(data)[0]


def topo(cpu, name):
    path = Path(f"/sys/devices/system/cpu/cpu{cpu}/topology/{name}")
    return path.read_text().strip() if path.is_file() else "UNKNOWN"


def inside(args):
    allowed = os.sched_getaffinity(0)
    budget = [2 * party + 4 * i for party in (0, 1) for i in range(args.cores[0])]
    topology = [dict(cpu=cpu, package=topo(cpu,"physical_package_id"), core=topo(cpu,"core_id"),
                     siblings=topo(cpu,"thread_siblings_list"), core_type=topo(cpu,"core_type")) for cpu in budget]
    used = {(r["package"], r["core"]) for r in topology}
    need(set(budget) <= allowed and len(used) == len(budget)
         and all("UNKNOWN" not in (r["package"], r["core"], r["siblings"]) for r in topology), "guest topology unavailable")
    need(len({r["core_type"] for r in topology} - {"UNKNOWN"}) <= 1, "mixed known core types")
    supervisor = next((c for c in sorted(allowed)
                       if (topo(c,"physical_package_id"),topo(c,"core_id")) not in used), None)
    if supervisor is not None:
        os.sched_setaffinity(0, {supervisor})
    store(Path("topology.json"), dict(workers=topology, supervisor_cpu=supervisor,
                                     host_physical_mapping="UNKNOWN", core_exclusivity="NOT_VERIFIED"))
    if args.serial_control:
        for party in (0, 1):
            drive(args, allowed, (party,), f"gate-events-P{party}.csv")
    else:
        drive(args, allowed, (0, 1), "gate-events.csv")


def drive(args, allowed, parties, event_path):
    warmups, trials, target = settings(args.smoke)
    sends, receives, children = [], [], []
    try:
        for p in parties:
            go, send = os.pipe()
            receive, report = os.pipe()
            params = [os.getpid(), go, report, p, args.cores[0], warmups, trials, target, *args.widths]
            with Path(f"P{p}.raw.log").open("xb") as log:
                children.append(sp.Popen([f"{REMOTE}/{TARGET}", *map(str,params)],
                    stdout=log, stderr=sp.STDOUT, pass_fds=(go,report),
                    preexec_fn=lambda: os.sched_setaffinity(0, allowed)))
            os.close(go)
            os.close(report)
            sends.append(send)
            receives.append(receive)
        with Path(event_path).open("x", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(("index","release_ns",*(f"p{p}_elapsed_ns" for p in parties),"common_shorter_ns"))
            count = 0
            while True:
                signals = [read_signal(fd) for fd in receives]
                if signals == [None] * len(parties):
                    break
                need(signals == [-1] * len(parties), f"unmatched sample readiness: {signals}")
                release = time.monotonic_ns() + 2_000_000
                for fd in sends:
                    os.write(fd, WORDS.pack(release))
                times = [read_signal(fd) for fd in receives]
                need(all(t is not None and t > 0 for t in times), "missing local completion")
                shorter = min(times)
                for fd in sends:
                    os.write(fd, WORDS.pack(shorter))
                count += 1
                writer.writerow((count,release,*times,shorter))
                if count % 200 == 0:
                    stream.flush()
                    print(f"controller cores={args.cores[0]} synchronized windows={count}", flush=True)
        need([proc.wait(timeout=10) for proc in children] == [0] * len(parties), "measurement worker failed")
    finally:
        for proc in children:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
        for fd in (*sends,*receives):
            os.close(fd)


def read_csv(path):
    with path.open(newline="") as handle:
        return list(csv.DictReader(handle))


def records(text, tag, fields):
    return [dict(zip(fields, next(csv.reader([line[len(tag)+1:]])), strict=True))
            for line in text.splitlines() if line.startswith(tag+" ")]


def key(r):
    return tuple(r[k] for k in ("operation","mode","width","trial"))


def check_batch(d, cores, widths, smoke, sequential, serial=False):
    _, trials, target = settings(smoke)
    logs = [(d/f"P{p}.raw.log").read_text() for p in (0,1)]
    shots, windows, slices = [], [], []

    old = {}
    if sequential:
        for row in read_csv(sequential/"raw.csv"):
            if row["mode"] == "batch":
                group = (row["party"],row["operation"],row["width"])
                need(old.setdefault(group,row["checksum"]) == row["checksum"], "unstable legacy batch checksum")
    for party,text in enumerate(logs):
        events = {row["release_ns"]: row for row in read_csv(
            d/(f"gate-events-P{party}.csv" if serial else "gate-events.csv"))}
        rows,aes = legacy.read_rows(text,party,widths,trials,target)
        need(aes == 1,"native AES build expected for comparison with the frozen run")
        associated = {key(w):w for w in records(text,"WINDOW",WINDOW)}
        slices_by = {}
        for s in records(text,"SLICE",SLICE):
            slices_by.setdefault(key(s),[]).append(s)
        need(len(associated)==len(rows) and len(slices_by)==len(rows), "invalid instrumentation count")
        for r in rows:
            timing = associated[key(r)]
            parts = slices_by[key(r)]
            repeats,width = int(r["repeats"]),int(r["width"])
            active = 1 if r["mode"]=="chain" else min(width,cores)
            ops = repeats*width
            start,stop,low,high = (int(timing[k]) for k in ("start_ns","stop_ns","kernel_begin_ns","kernel_end_ns"))
            for i,slice_ in enumerate(parts):
                nominal = width if r["mode"]=="chain" else width//cores + int(i<width%cores)
                need(int(slice_["worker"])==i and int(slice_["cpu"])==2*party+4*i
                     and int(slice_["operations"])==repeats*nominal
                     and low<=int(slice_["start_ns"])<=int(slice_["stop_ns"])<=high,
                     "wrong CPU, partition, or timing slice")
            need(len(parts)==active and int(timing["active_threads"])==active
                 and sum(int(s["operations"]) for s in parts)==int(timing["operations"])==ops,
                 "total operation count differs from requested total batch")
            gate = events[timing["release_ns"]]
            need(int(gate[f"p{party}_elapsed_ns"])==stop-start and
                 int(timing["release_ns"])<=start, "recorded window differs from its synchronization event")
            need(start<=low<=high<=stop and float(r["elapsed_ns"])==stop-start
                 and math.isclose(float(r["ns_per_op"]),(stop-start)/ops,rel_tol=1e-12), "invalid elapsed window")
            if r["mode"]=="batch" and old:
                need(old[str(party),r["operation"],r["width"]]==r["checksum"], "legacy batch result mismatch")
            slices.extend(dict(cores=cores,party=party,**s) for s in parts)
            windows.append(dict(cores=cores,party=party,**timing))
            shots.append(dict(cores=cores,**r,kernel_span_ns=high-low,outside_kernel_span_ns=(stop-start)-(high-low),
                              kernel_ns_per_op=(high-low)/ops,operations=ops,
                              executor_dispatch_ns=timing["executor_dispatch_ns"],
                              executor_wait_ns=timing["executor_wait_ns"]))
    paired = []
    if not serial:
        for a,b,wa,wb in zip(shots[:len(shots)//2],shots[len(shots)//2:],windows[:len(windows)//2],
                             windows[len(windows)//2:],strict=True):
            need(key(a)==key(b) and a["checksum"]==b["checksum"] and a["repeats"]==b["repeats"]
                 and wa["release_ns"]==wb["release_ns"],
                 "synchronized parties produced different operations or outputs")
            start0,end0,start1,end1 = (int(w[k]) for w,k in ((wa,"start_ns"),(wa,"stop_ns"),
                                                            (wb,"start_ns"),(wb,"stop_ns")))
            overlap = min(end0,end1)-max(start0,start1)
            need(overlap > 0, "paired intervals did not overlap")
            paired.append(dict(cores=cores,**{k:a[k] for k in ("operation","mode","width","trial","repeats")},
                               start_skew_ns=abs(start0-start1), overlap_ns=overlap,
                               overlap_of_shorter=overlap/min(end0-start0,end1-start1),
                               overlap_of_longer=overlap/max(end0-start0,end1-start1),
                               p1_over_p0_cost=float(b["ns_per_op"])/float(a["ns_per_op"])))
        legacy.save_csv(d/"paired.csv",paired)
    for filename,rows in (("raw.csv",shots),("windows.csv",windows),("slices.csv",slices)):
        legacy.save_csv(d/filename,rows)
    legacy.save_csv(d/"summary.csv",list(legacy.summarize(shots,smoke)))
    return len(shots)


def outer(args):
    warmups, trials, target = settings(args.smoke)
    out = args.output.resolve()
    with open("/tmp/kona-bench-experiment.lock","a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        legacy.ensure_idle()
        out.mkdir(parents=True, exist_ok=False)
        hashes = {p:hashlib.sha256((ROOT/p).read_bytes()).hexdigest() for p in FILES}
        with (out/"build.log").open("x") as log:
            for command in (["bash","Scripts/codex-container-build.sh"],[*DOCKER,"bash","-lc",
                             f"cd {REMOTE} && make -j4 -W {SOURCE} {TARGET}"]):
                sp.run(command,cwd=ROOT,stdout=log,stderr=sp.STDOUT,check=True)
        def remote_hashes():
            return {path:sha for sha,path in (line.split()
                for line in legacy.docker("sha256sum "+" ".join((*FILES,TARGET))).splitlines())}
        remote = remote_hashes()
        need(all(remote[p]==v for p,v in hashes.items()),"WSL/container source mismatch")
        compiler = next(line for line in (out/"build.log").read_text().splitlines()
                        if SOURCE in line.split() and "-c" in line.split())
        store(out/"manifest.json",dict(git_commit=legacy.output("git","rev-parse","HEAD").strip(),
            source_sha256=hashes,binary_sha256=remote[TARGET],compile_command=compiler,
            compiler=legacy.docker("g++ --version").splitlines()[0],
            widths=args.widths,cores=args.cores,warmups=warmups,trials=trials,floor_ms=target,smoke=args.smoke,serial_control=args.serial_control))
        (out/"environment-before.txt").write_text(legacy.docker("lscpu; lscpu -e=CPU,CORE,SOCKET,ONLINE; "
            "grep -m1 '^flags' /proc/cpuinfo; grep -E '^(processor|cpu MHz)' /proc/cpuinfo; tc qdisc show dev lo"))
        results = []
        for cores in args.cores:
            sub = out/f"cores-{cores}"
            sub.mkdir()
            runtime = legacy.docker("mktemp -d /tmp/kona-primitive-local.XXXXXX").strip()
            command = ["docker","exec","-w",runtime,"kona-dev","python3",
                       f"{REMOTE}/Scripts/run-primitive-thread-cost-bench.py","--inside","--cores",str(cores),
                       "--widths",*map(str,args.widths),*(["--smoke"] if args.smoke else []),
                       *(["--serial-control"] if args.serial_control else [])]
            print(f"{'Matched serial control' if args.serial_control else 'Concurrent local processes'}: "
                  f"cores per party={cores}",flush=True)
            with (sub/"controller.log").open("x") as log:
                try:
                    run = sp.Popen(command,stdout=sp.PIPE,stderr=sp.STDOUT,text=True)
                    for line in run.stdout:
                        print(line,end="",flush=True)
                        log.write(line)
                    status = run.wait()
                finally:
                    sp.run(["docker","cp",f"kona-dev:{runtime}/.",str(sub)],check=True)
            need(status==0,f"local controller failed for {cores}; see preserved logs")
            count = check_batch(sub,cores,args.widths,args.smoke,args.sequential,args.serial_control)
            results.append(dict(cores=cores,rows=count,status="PASS"))
            store(out/"status.json",results)
            need(remote_hashes()==remote and
                 all(hashlib.sha256((ROOT/p).read_bytes()).hexdigest()==v for p,v in hashes.items()),
                 "source or binary changed")
        (out/"environment-after.txt").write_text(legacy.docker("lscpu; lscpu -e=CPU,CORE,SOCKET,ONLINE; "
            "grep -E '^(processor|cpu MHz)' /proc/cpuinfo; tc qdisc show dev lo"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",type=Path)
    parser.add_argument("--sequential",type=Path,help="compare final batch digests with original sequential measurements")
    parser.add_argument("--cores",nargs="+",choices=(1,2,4),type=int,default=[1,2,4])
    parser.add_argument("--widths",nargs="+",type=int)
    parser.add_argument("--smoke",action="store_true")
    parser.add_argument("--serial-control",action="store_true",
                        help="run the new kernel serially per party at width 8192 with a single core")
    parser.add_argument("--inside",action="store_true",help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.widths = args.widths or ([8192] if args.serial_control else [128,8192] if args.smoke else STD_WIDTHS)
    if (len(set(args.widths))!=len(args.widths) or any(not 1<=w<=1000000 for w in args.widths)
            or len(set(args.cores))!=len(args.cores) or (args.inside and len(args.cores)!=1)
            or (args.serial_control and (args.cores != [1] or args.widths != [8192]))
            or (not args.inside and args.output is None)):
        parser.error("invalid widths, CPU budgets, or output path")
    if args.inside:
        inside(args)
    else:
        outer(args)


if __name__ == "__main__":
    main()
