#!/usr/bin/env python3
"""Frozen A/B/C validation of dynamic comparison and block selection."""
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
import runpy
import select
import signal
import struct
import subprocess as sp
import sys
import time
from statistics import mean

sys.dont_write_bytecode=True
ROOT=Path(__file__).resolve().parents[1]


def imported(path):
    spec=importlib.util.spec_from_file_location(path,ROOT/"Scripts"/path)
    m=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


thread=imported("run-thread-joint-bench.py")
cut,process=thread.cut,thread.process
DOCKER,REMOTE=thread.DOCKER,thread.REMOTE
CUT=thread.TARGET
PROC="kona-block-dynamic-process-bench.x"
CPU=((0,4,8,12),(2,6,10,14))
FILES=set(thread.DEPENDENCIES)|{"Machines/kona-block-dynamic-process-bench.cpp",
                             "Scripts/run-joint-dynamic-validation.py"}
INTS={"job","group","N","k","blocks","cores","front","matrix","mask","W","W0","repeat","position",
      "front_cutoff","terminal_cutoff","layer","link","width","bytes","rounds","skipped_C"}
FLOATS={"theta_us"}


def need(condition,why):
    if not condition:
        raise RuntimeError(why)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save(path,value):
    path.write_text(json.dumps(value,indent=2)+"\n")


def table(path):
    with path.open() as f:
        return [{k:int(v) if k in INTS else float(v) if k in FLOATS else v for k,v in r.items()}
                for r in csv.DictReader(f)]


def write(path, data):
    if data:
        with path.open("x",newline="") as f:
            w=csv.DictWriter(f,list(data[0]))
            w.writeheader()
            w.writerows(data)


def checked_freeze(path):
    sums={n:h for h,n in (ln.split() for ln in (path/"SHA256SUMS").read_text().splitlines())}
    need(set(sums)=={"predictions.csv","comparator-schedule.csv","layouts.csv","schedule.csv",
                    "thresholds.csv","coefficients.json","manifest.json"} and
         all(sha(path/n)==h for n,h in sums.items()),"frozen manifest hash mismatch")
    meta=json.loads((path/"manifest.json").read_text())
    need(meta["matches"]==15 and meta["jobs"]==82 and meta["skip_C"]==4 and
         all(sha(path.parent/n)==h for n,h in meta["inputs"].items()),"frozen input mismatch")
    stages={}
    for r in table(path/"comparator-schedule.csv"):
        stages.setdefault((r["group"],r["variant"]),[]).append(r)
    jobs=[dict(**r,expected=stages[r["group"],r["variant"]]) for r in table(path/"schedule.csv")]
    return sums, jobs


def expected_keys(job):
    return {(r["step"],r["layer"],r["link"]):(r["width"],r["backend"],r["bytes"],r["rounds"])
            for r in job["expected"]}


def execute_cut(path,job,allowed,timeout,smoke):
    c=job["cores"]
    active=job["mode"]=="thread"
    port=process.choose_ports(1)[0]
    front="fixed" if int(job["front_fixed_dcf"]) else str(job["front_cutoff"])
    cmd=[f"{REMOTE}/{CUT}","--n",str(job["N"]),"--k",str(job["k"]),"--block-sizes",job["layout"],
         "--profile",job["network"],"--chunking","off","--block-execution","parallel" if active else "fused",
         "--block-backend","dcf","--study-front-cutoff",front,"--study-terminal-cutoff",str(job["terminal_cutoff"]),
         "--cores-per-party",str(c),"--measurement","validation" if smoke else "performance",
         "--fixture","unique","--warmup","1","-h","127.0.0.1","-pn",str(port)]
    if active:
        cmd+=["--terminal-dcf","parallel"]
        if c>1:
            cmd+=[x for party in (0,1) for x in (f"--p{party}-cpus",",".join(map(str,CPU[party][:c])))]
    workers=[]
    with ExitStack() as stack:
        try:
            for party in (0,1):
                log=stack.enter_context((path/f"P{party}.log").open("xb"))
                workers.append(sp.Popen([*cmd,"-p",str(party)],stdout=log,stderr=sp.STDOUT))
            deadline=time.monotonic()+timeout
            while True:
                statuses=[p.poll() for p in workers]
                if statuses==[0,0]:
                    break
                need(all(s in (0,None) for s in statuses),"cut-v3 worker failure")
                need(time.monotonic()<deadline,"cut-v3 timed out")
                time.sleep(.025)
        finally:
            for p in workers:
                if p.poll() is None:
                    p.kill()
                p.wait()
            save(path/"execution.json",dict(pids=[p.pid for p in workers],exit=[p.returncode for p in workers],port=port))
    measurements, phases, evidence, worker_rows, checksums=[],[],[],[],[]
    for party in (0,1):
        name=f"P{party}.log"
        text=(path/name).read_text()
        meta,stage,batches=cut.parse(text,dict(n=job["N"],k=job["k"],party=party,profile=job["network"],
                   chunking="off",layout=job["layout"],correctness="PASS",accounting_check="PASS",
                   rank_correctness="PASS",block_backend="DCF" if front=="fixed" else "DYNAMIC"))
        need(f"BENCH_AFFINITY party={party} cpu={CPU[party][0]} " in text and "affinity_check=PASS" in text,"invalid affinity")
        need(all(stage[s]["items"]==job[k] for s,k in (("block_compare","front"),("scs","front"),
                 ("matrix_compare","matrix"),("rank_mask","mask"))),"structural counts differ")
        warm,=cut.tagged_rows(text,"CUT_WARMUP")
        need(warm["correctness"]==warm["accounting"]=="PASS" and
             all(int(warm[key])==stage["topk"][key] for key in cut.COUNTERS),"bad warmup")
        found={}
        for r in batches:
            phase=r["phase"]
            if phase=="scs":
                continue
            key=phase,int(r["layer"]),0
            found[key]=(int(r["width"]),"ppc" if r["backend"]=="PCR" else r["backend"].lower(),
                        r["sent_bytes"],r["theoretical_rounds"])
            evidence.append(dict(job=job["job"],party=party,link=0,raw_log=name,**r))
        need(found==expected_keys(job),f"{job['job']} unexpected actual {job['mode']} comparator schedule")
        assignments=cut.tagged_rows(text,"CUT_WORKER")
        if active:
            need([int(r["cpu"]) for r in assignments]==list(CPU[party][:c]) and
                 sum(int(r["items"]) for r in assignments)==2*sum(v[0] for v in found.values() if v[1]=="dcf"),
                 "DCF worker coverage or affinity mismatch")
        else:
            need(not assignments,"Fused unexpectedly dispatched workers")
        worker_rows.extend(dict(job=job["job"],party=party,raw_log=name,**r) for r in assignments)
        for r in stage.values():
            phases.append(dict(job=job["job"],party=party,raw_log=name,**r))
        measurements.append(stage["topk"])
        checksums.append({key:meta[key] for key in ("fixture_checksum","candidate_checksum","rank_checksum","mask_checksum")})
    need(checksums[0]==checksums[1],"opened output differs by party")
    for field in cut.COUNTERS:
        need(measurements[0][field]==measurements[1][field],"dual-endpoint counters differ")
    online=max(r["online_ms"] for r in measurements)
    return dict(online_ms=online,sent_bytes=measurements[0]["sent_bytes"],
                logical_rounds=measurements[0]["theoretical_rounds"],exchange_rounds=measurements[0]["exchange_rounds"],
                fixture_checksum=checksums[0]["fixture_checksum"]),phases,evidence,worker_rows


def execute_process(path,job,allowed,timeout):
    p=job["blocks"]
    ports=process.choose_ports(p)
    children=[]
    owned=set()
    def pipe():
        ends=os.pipe()
        owned.update(ends)
        return ends
    def close(fd):
        os.close(fd)
        owned.remove(fd)
    with ExitStack() as logs:
        ready_r,ready_w=pipe()
        ipc={(s,j):pipe() for s in range(1,p) for j in (0,1)}
        gates=[pipe() for _ in range(2*p)]
        deadline=time.monotonic()+timeout
        def barrier():
            receives=set()
            while len(receives)<2*p:
                need(time.monotonic()<deadline,"process trial timed out")
                need(all(proc.poll() in (None,0) for proc in children),"process block worker failure")
                if not select.select([ready_r],[],[],.04)[0]:
                    continue
                events=os.read(ready_r,2*p-len(receives))
                need(events and len(set(events))==len(events) and not receives.intersection(events)
                     and max(events)<2*p,"unexpected worker barrier")
                receives.update(events)
        events=[]
        try:
            for i,(slot,party) in enumerate(itertools.product(range(p),(0,1))):
                ends=[ipc[slot,party][1]] if slot else [ipc[s,party][0] for s in range(1,p)]
                recv=gates[i][0]
                cmd=[f"{REMOTE}/{PROC}",os.getpid(),party,slot,CPU[party][slot],ports[slot],job["k"],
                     job["layout"],job["network"],ready_w,recv,
                     0 if int(job["front_fixed_dcf"]) else job["front_cutoff"],job["terminal_cutoff"],*(ends or ["none"])]
                log=logs.enter_context((path/f"block-{slot}-P{party}.log").open("xb"))
                children.append(sp.Popen(list(map(str,cmd)),stdout=log,stderr=sp.STDOUT,pass_fds=(ready_w,recv,*ends),
                                preexec_fn=lambda: os.sched_setaffinity(0,allowed)))
                for fd in (recv,*ends):
                    close(fd)
            close(ready_w)
            for phase in ("warmup","formal"):
                for step in ("front","terminal","end"):
                    barrier()
                    if phase=="warmup" and step=="front":
                        save(path/"connections.json",process.tcp_evidence(children,ports))
                    release=time.monotonic_ns()+(2_000_000 if step=="front" else 0)
                    for _,fd in gates:
                        os.write(fd,struct.pack("=q",release))
                    events.append(dict(phase=phase,step=step,release_ns=release))
                    save(path/"barriers.json",events)
            need(not any(c.wait(timeout=max(1,deadline-time.monotonic())) for c in children),"nonzero block exits")
        finally:
            for proc in children:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
            for fd in list(owned):
                close(fd)
            save(path/"execution.json",dict(pids=[c.pid for c in children],exit=[c.returncode for c in children]))
    phase_rows, evidence, assignments=[],[],[]
    start=events[3]["release_ns"]
    total_by_party=[]
    hashes=[]
    for party in (0,1):
        found,parts={},[]
        terminal=None
        for link in range(p):
            filename=f"block-{link}-P{party}.log"
            raw=(path/filename).read_text()
            id_,=cut.tagged_rows(raw,"WAVE_WORKER")
            need((int(id_["pid"]),int(id_["cpu"]))==(children[2*link+party].pid,CPU[party][link]),"bad process affinity")
            need(cut.tagged_rows(raw,"WAVE_EXIT")==[{"correctness":"PASS"}],"missing block correctness")
            assignments.append(dict(job=job["job"],party=party,link=link,raw_log=filename,**{
                k:v for k,v in id_.items() if k not in ("party",)}))
            for phase in ("warmup","formal"):
                windows=[r for r in cut.tagged_rows(raw,"PROCESS_WINDOW") if r["window"]==phase]
                window,=windows
                steps=[r for r in cut.tagged_rows(raw,"PROCESS_METRIC") if r["window"]==phase]
                if phase=="warmup":
                    continue
                parts.append(dict(block=link,**window))
                for r in steps:
                    if r["step"]=="pcm":
                        continue
                    phase_rows.append(dict(job=job["job"],party=party,link=link,raw_log=filename,**r))
                for r in cut.tagged_rows(raw,"WAVE_LAYER"):
                    if r["window"]!="formal":
                        continue
                    width=int(r["width"])
                    bc=r["backend"]
                    found["block_compare",int(r["layer"]),link]=(width,bc,width*(8 if bc=="dcf" else 70),
                                                                  1 if bc=="dcf" else 8)
                if link==0:
                    terminal,=[r for r in cut.tagged_rows(raw,"WAVE_TERMINAL") if r["window"]=="formal"]
                    verified,=[r for r in cut.tagged_rows(raw,"PROCESS_PCM") if r["window"]=="formal"]
                    need(verified["correctness"]=="PASS" and int(terminal["active"])==(p>1),"terminal did not pass")
                    hashes.append(tuple(verified[k] for k in ("candidate_checksum","rank_checksum","mask_checksum")))
                    by_phase={r["step"]:r["backend"] for r in cut.tagged_rows(raw,"WAVE_BACKEND") if r["window"]=="formal"}
                    for r in steps:
                        if r["step"] not in by_phase or not int(r["comparisons"]):
                            continue
                        is_mask=r["step"]=="mask"
                        found["rank_mask" if is_mask else "matrix_compare",int(is_mask),0]=(
                             int(r["comparisons"]),by_phase[r["step"]],int(r["sent_bytes"]),int(r["logical_rounds"]))
                    inbox={int(r["block"]):r["share_checksum"] for r in cut.tagged_rows(raw,"WAVE_INBOX") if r["window"]=="formal"}
        need(found==expected_keys(job),f"{job['job']} unexpected actual PPC/DCF process schedule")
        need(inbox=={r["block"]:r["candidate_share_checksum"] for r in parts},"candidate IPC mismatch")
        rows=[r for r in phase_rows if r["party"]==party]
        front_rows=[r for r in rows if r["step"]=="block"]
        pcm_rows=[r for r in rows if r["step"] in ("matrix","mask")]
        need(sum(int(r["comparisons"]) for r in front_rows)==job["front"] and
             sum(int(r["comparisons"]) for r in pcm_rows)==job["matrix"]+job["mask"],"process comparison counts differ")
        for (step,layer,link),(width,backend,bytes_,rounds) in sorted(found.items()):
            evidence.append(dict(job=job["job"],party=party,link=link,raw_log=f"block-{link}-P{party}.log",
                                 phase=step,layer=layer,width=width,backend=backend,sent_bytes=bytes_,
                                 theoretical_rounds=rounds))
        end=int(terminal["stop_ns"]) if p>1 else int(parts[0]["candidates_ready_ns"])
        need(end>start and int(terminal["start_ns"])>=max(int(r["candidates_ready_ns"]) for r in parts),
             "terminal overlapped an active block")
        total_by_party.append(dict(ms=(end-start)/1e6,bytes=sum(int(r["sent_bytes"]) for r in rows),
             exchanges=sum(int(r["exchange_rounds"]) for r in rows),logical=max(int(r["logical_rounds"]) for r in front_rows)
              +sum(int(r["logical_rounds"]) for r in pcm_rows)))
    need(hashes[0]==hashes[1] and all(total_by_party[0][k]==total_by_party[1][k] for k in ("bytes","exchanges","logical")),
         "process peer output or communication mismatch")
    x=total_by_party[0]
    return (dict(online_ms=max(r["ms"] for r in total_by_party),sent_bytes=x["bytes"],
             logical_rounds=x["logical"],exchange_rounds=x["exchanges"],fixture_checksum="locked_unique_rng"),
             phase_rows,evidence,assignments)


def inside(args):
    jobs=json.loads(Path("jobs.json").read_text())
    allowed=os.sched_getaffinity(0)
    topology,spare=process.topology(max(j["blocks"] if j["mode"]=="process" else j["cores"] for j in jobs))
    save(Path("topology.json"),dict(cpus=topology,unused_guest_cpu=spare,host_mapping="UNKNOWN"))
    material=thread.materials()
    for index,job in enumerate(jobs,1):
        path=Path(f"{job['job']:03d}")
        path.mkdir()
        print(f"{job['network']} {index}/{len(jobs)} job={job['job']} {job['mode']} {job['variant']} "
              f"N={job['N']} k={job['k']} B={job['blocks']}",flush=True)
        memory=thread.preflight(job)
        save(path/"preflight.json",memory)
        if memory["status"]!="PASS":
            save(path/"status.json",memory)
            continue
        for attempt in (1,2):
            folder=path/f"attempt-{attempt}"
            folder.mkdir()
            try:
                (folder/"network-before.log").write_text(process.output(["tc","-s","qdisc","show","dev","lo"]))
                if job["mode"]=="process":
                    trial,phases,batches,workers=execute_process(folder,job,allowed,args.timeout)
                else:
                    trial,phases,batches,workers=execute_cut(folder,job,allowed,args.timeout,args.smoke)
                (folder/"network-after.log").write_text(process.output(["tc","-s","qdisc","show","dev","lo"]))
                record={k:v for k,v in job.items() if k!="expected"}
                write(folder/"trial.csv",[dict(**record,**trial,correctness="PASS")])
                write(folder/"phases.csv",phases)
                write(folder/"comparator-stages.csv",batches)
                write(folder/"participants.csv",workers)
            except Exception as error:
                save(folder/"failure.json",dict(reason=str(error)))
                print(f"failed {job['job']}/{attempt}: {error}",flush=True)
            else:
                save(path/"status.json",dict(status="PASS",attempt=attempt))
                break
        else:
            save(path/"status.json",dict(status="FAILED"))
        need(all(sha(Path(v["path"]))==v["sha256"] for v in material.values()),"cached L2 material changed")


def outer(args):
    frozen=args.frozen.resolve()
    signatures,schedule=checked_freeze(frozen)
    outputs=args.output.resolve()
    network=["bash",str(ROOT/"Scripts/container-network.sh")]
    env=dict(os.environ,KONA_CONTAINER="kona-dev",KONA_NETWORK_PRIVILEGED="1")
    def run(cmd,**kw):
        return sp.run(cmd,cwd=ROOT,env=env,text=True,check=True,**kw)
    def read(cmd):
        return run(cmd,stdout=sp.PIPE).stdout
    def idle():
        need(read([*DOCKER,"ps","-eo","comm="]).split()==["bash","ps"],"kona-dev is occupied")
        need(all(s.startswith("qdisc noqueue ") for s in
                  read([*DOCKER,"tc","qdisc","show","dev","lo"]).splitlines()),"pre-existing qdisc")
    with open("/tmp/kona-bench-experiment.lock","a+") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        outputs.mkdir(exist_ok=False,parents=True)
        idle()
        if args.build:
          with (outputs/"build.log").open("w") as log:
            for cmd in (["bash","Scripts/codex-container-build.sh"],[*DOCKER,"bash","-lc",f"cd {REMOTE} && make -j4 {CUT} {PROC}"]):
                run(cmd,stdout=log,stderr=sp.STDOUT,timeout=300)
        host={n:sha(ROOT/n) for n in sorted(FILES)}
        def container_hash():
            listing=read([*DOCKER,"sha256sum",*(f"{REMOTE}/{n}" for n in (*host,CUT,PROC))])
            return {Path(n).relative_to(REMOTE).as_posix():h for h,n in (s.split() for s in listing.splitlines())}
        baseline=container_hash()
        need(all(baseline[n]==h for n,h in host.items()),"source sync mismatch")
        save(outputs/"manifest.json",dict(revision=read(["git","rev-parse","HEAD"]).strip(),source_binary=baseline,
             frozen=signatures,smoke=args.smoke,timeout=args.timeout))
        (outputs/"environment.txt").write_text(read([*DOCKER,"bash","-lc",
            f"cd {REMOTE} && uname -a && lscpu && lscpu -e && g++ --version && make -Bn {CUT} {PROC} | tail -4"]))
        flags={"tso":"tcp-segmentation-offload","gso":"generic-segmentation-offload","gro":"generic-receive-offload"}
        def offloads():
            lines=read([*DOCKER,"ethtool","-k","lo"]).splitlines()
            return {short:next(s.split()[1] for s in lines if s.startswith(long+":")) for short,long in flags.items()}
        before=offloads()
        fingerprints=[]
        results={}
        def chunk(jobs,label):
            for (_,profile),group in itertools.groupby(jobs,key=lambda r:(r.get("priority",0),r["network"])):
                group=list(group)
                path=outputs/f"batch-{label}-{profile}-{group[0]['job']:05d}"
                path.mkdir()
                runtime=read([*DOCKER,"mktemp","-d","/tmp/kona-thread-joint.XXXXXXXX"]).strip()
                try:
                    run(["docker","exec","-i","-w",runtime,"kona-dev","tee","jobs.json"],
                        input=json.dumps(group),stdout=sp.DEVNULL)
                    applied=read([*network,profile,"lo","--pacing","serialized"])
                    (path/"network-apply.log").write_text(applied)
                    state=read([*DOCKER,"bash","-lc",
                        "tc -s qdisc show dev lo; tc -s class show dev lo; tc -s filter show dev lo; ethtool -k lo"])
                    process.check_network(state,profile,"serialized",applied,
                        process.network_contract(profile,"serialized",container="kona-dev"))
                    (path/"network-before.log").write_text(state)
                    with (path/"supervisor.log").open("w") as log:
                        run(["docker","exec","-w",runtime,"-e",f"KONA_PROCESS_RUNTIME={runtime}","kona-dev",
                             "python3",f"{REMOTE}/Scripts/run-joint-dynamic-validation.py","--inside","--timeout",str(args.timeout)]+(["--smoke"] if args.smoke else []),
                            stdout=log,stderr=sp.STDOUT)
                    (path/"network-after.log").write_text(read([*DOCKER,"bash","-lc",
                         "tc -s qdisc show dev lo; tc -s class show dev lo; tc -s filter show dev lo"]))
                    need(container_hash()==baseline and checked_freeze(frozen)[0]==signatures and
                         all(sha(ROOT/n)==h for n,h in host.items()),"build or frozen prediction drift")
                finally:
                    try:
                        process.stop_runtime(runtime)
                    finally:
                        try:
                            try:
                                run([*network,"--clear","--dev","lo"],stdout=sp.DEVNULL)
                            finally:
                                run(["docker","exec","--privileged","kona-dev","ethtool","-K","lo",
                                     *(a for pair in before.items() for a in pair)])
                            need(offloads()==before,"offload restore mismatch")
                            idle()
                        finally:
                            run(["docker","cp",f"kona-dev:{runtime}/.",str(path)])
                recorded=json.loads((path/"materials.json").read_text())
                if fingerprints:
                    need(fingerprints[0]==recorded,"material mismatch across batches")
                fingerprints.append(recorded)
                passed=0
                for job in group:
                    candidates=list(path.rglob(f"{job['job']:03d}/status.json"))
                    need(len(candidates)==1,f"missing status for job {job['job']}")
                    status=json.loads(candidates[0].read_text())
                    if status["status"]=="PASS":
                        p=candidates[0].parent/f"attempt-{status['attempt']}"
                        records=list(p.glob("trial.csv"))
                        need(len(records)==1,f"missing trial log in {p}")
                        results[job["job"]]=table(records[0])[0]
                        passed+=1
                print(f"{path.name}: {passed}/{len(group)} passed",flush=True)
                if passed==len(group):
                    (path/"PASS").touch()
        if args.smoke:
            smoke=[j for j in schedule if j["group"] in (1,2,3) and j["repeat"]==1 and j["variant"] in ("A","C")]
            chunk(smoke,"smoke")
            need(len(results)==len(smoke),"regression failed")
            save(outputs/"smoke.json",dict(status="PASS",jobs=sorted(results)))
            return
        smoke=json.loads((args.smoke_evidence/"smoke.json").read_text())
        smoke_meta=json.loads((args.smoke_evidence/"manifest.json").read_text())
        need(smoke["status"]=="PASS" and smoke_meta["source_binary"]==baseline and
             smoke_meta["frozen"]==signatures,"formal execution requires same-binary smoke")
        print(f"Formal trials started at {time.strftime('%Y-%m-%d %H:%M:%S %z')}",flush=True)
        chunk(schedule,"initial")
        adaptive=runpy.run_path(str(frozen.parent/"supplement.py"))["plan"]
        extra,events=adaptive(frozen,schedule,results)
        save(outputs/"supplement.json",dict(jobs=extra,decisions=events))
        (outputs/"supplement.sha256").write_text(f"{sha(outputs/'supplement.json')}  supplement.json\n")
        if extra:
            chunk(extra,"supplement")
        save(outputs/"completion.json",dict(initial=len(schedule),supplement=len(extra),passed=len(results),
            missing=[j["job"] for j in schedule+extra if j["job"] not in results]))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inside",action="store_true",help=argparse.SUPPRESS)
    parser.add_argument("--frozen",type=Path)
    parser.add_argument("--output",type=Path)
    parser.add_argument("--smoke",action="store_true")
    parser.add_argument("--smoke-evidence",type=Path)
    parser.add_argument("--build",action="store_true")
    parser.add_argument("--timeout",type=int,default=480)
    args=parser.parse_args()
    if not args.inside and not (args.output and args.frozen and (args.smoke or args.smoke_evidence)):
        parser.error("--frozen, --output and --smoke or --smoke-evidence are required")
    signal.signal(signal.SIGTERM,process.interrupted)
    (inside if args.inside else outer)(args)


if __name__=="__main__":
    main()
