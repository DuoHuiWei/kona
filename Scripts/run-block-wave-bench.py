#!/usr/bin/env python3
"""Measure frozen layouts with up to ten persistent block workers per party."""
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
import select
import shutil
import signal
import struct
import subprocess as sp
import sys
import time

sys.dont_write_bytecode=True
ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location("process",ROOT/"Scripts/run-block-process-bench.py")
old=importlib.util.module_from_spec(spec)
spec.loader.exec_module(old)
DOCKER, REMOTE=old.DOCKER,old.REMOTE
TARGET="kona-block-wave-bench.x"
CAP=10
CPU=((0,4,8,12,16,1,5,9,13,17),(2,6,10,14,18,3,7,11,15,19))
FILES=sorted(set(old.SOURCE_FILES+("Machines/kona-block-wave-bench.cpp","Scripts/run-block-wave-bench.py",
             "Machines/kona-cut-v3-selector.hpp","Machines/kona-pcr-compare.hpp")))
PROFILES=("super-dc","lan","mid-lan","mid-wan","wan")
INTEGER=("job","N","k","blocks","front","matrix","mask","W","W0","front_depth","repeat","priority","position")


def require(cond,msg):
    if not cond:
        raise RuntimeError(msg)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def table(path):
    with path.open() as f:
        return [{k:int(v) if k in INTEGER else v for k,v in r.items()} for r in csv.DictReader(f)]


def dump_csv(path, rows):
    if rows:
        with path.open("x",newline="") as f:
            w=csv.DictWriter(f,list(rows[0]))
            w.writeheader()
            w.writerows(rows)


def labels(path):
    result=[]
    for line in path.read_text().splitlines():
        if line.startswith(("WAVE_","PROCESS_")):
            kind,*fields=line.split()
            result.append((kind,dict(s.split("=",1) for s in fields)))
    return result


def select_records(records, kind, phase=None, **kwargs):
    return [r for tag,r in records if tag==kind and (phase is None or r.get("window")==phase)
            and all(r.get(k)==v for k,v in kwargs.items())]


def topology():
    allowed=os.sched_getaffinity(0)
    assignment=[dict(party=p,slot=s,cpu=cpu,package=old.topo(cpu,"physical_package_id"),
                     core=old.topo(cpu,"core_id"),siblings=old.topo(cpu,"thread_siblings_list"),
                     core_type=old.topo(cpu,"core_type")) for p,cpus in enumerate(CPU) for s,cpu in enumerate(cpus)]
    require({r["cpu"] for r in assignment}<=allowed,"requested logical CPUs are unavailable")
    require(all("UNKNOWN" not in (r["package"],r["core"],r["siblings"]) for r in assignment),"unknown guest topology")
    physical=[{(r["package"],r["core"]) for r in assignment if r["party"]==p} for p in (0,1)]
    require(not physical[0]&physical[1] and all(len(a)==5 for a in physical),"invalid guest CPU/SMT allocation")
    old.save(Path("topology.json"),dict(guest=assignment,host_mapping="UNKNOWN",physical_exclusivity="NOT_VERIFIED",
                                     available=sorted(allowed)))
    return allowed


def install_material():
    names=("k0","k1","r0","r1")
    candidates=[Path(base)/sub for base in (REMOTE,"/tmp/kona-accounting-regression","/tmp/kona-reference-regression")
                for sub in ("Player-Data/2-fss","Player-Data")]
    source=next((p for p in candidates if all((p/n).is_file() and (p/n).stat().st_size for n in names)),None)
    require(source is not None,"missing read-only cached L2 materials")
    dest=Path("Player-Data/2-fss")
    dest.mkdir(parents=True)
    data={}
    for name in names:
        f=(source/name).resolve()
        require(len(f.read_text().split())>=(254 if name.startswith("k") else 1),"truncated cached material")
        (dest/name).symlink_to(f)
        data[name]=dict(path=str(f),sha256=sha(f),bytes=f.stat().st_size)
    old.save(Path("materials.json"),data)
    return data


def preflight(job):
    host=int(next(s.split()[1] for s in Path("/proc/meminfo").read_text().splitlines()
                  if s.startswith("MemAvailable:")))*1024
    limit=Path("/sys/fs/cgroup/memory.max")
    if limit.is_file() and limit.read_text().strip()!="max":
        host=min(host,int(limit.read_text())-int(limit.with_name("memory.current").read_text()))
    # Two full PCM endpoints. The front runs first and allocates no matrix
    # data on non-coordinators. Keep a budget for sockets and the host.
    peak=512*job["matrix"]+32*1024**2*min(job["blocks"],CAP)*2+256*1024**2
    disk=shutil.disk_usage(".").free
    return dict(memory_available_bytes=host,estimated_peak_envelope_bytes=peak,disk_free_bytes=disk,
                status="PASS" if host>=peak and disk>=256*1024**2 else "BLOCKED_RESOURCE_PREFLIGHT")


def observe_state():
    return "\n".join(sp.check_output(["tc","-s",x,"show","dev","lo"],text=True)
                     for x in ("qdisc","class","filter"))


def summarize(path,job,children):
    p=min(job["blocks"],CAP)
    raw={}
    for slot,party in itertools.product(range(p),range(2)):
        name=f"slot-{slot}-P{party}.log"
        rec=labels(path/name)
        info,=select_records(rec,"WAVE_WORKER")
        require((int(info["pid"]),int(info["party"]),int(info["slot"]),int(info["cpu"]))==(
            children[2*slot+party].pid,party,slot,CPU[party][slot]),"worker identity mismatch")
        require(select_records(rec,"WAVE_EXIT")==[{"correctness":"PASS"}],"worker did not pass final verification")
        raw[party,slot]=(name,rec,info)
    barriers=json.loads((path/"barriers.json").read_text())
    all_blocks,all_pcm,all_waves,whole=[],[],[],[]
    for phase in ("warmup","formal"):
        blocks,pcm=[],[]
        wave_barriers=[r["release_ns"] for r in barriers if r["window"]==phase and r["step"]=="front"]
        pcm_release,=[r["release_ns"] for r in barriers if r["window"]==phase and r["step"]=="terminal"]
        for (party,slot),(name,rec,identity) in raw.items():
            info=select_records(rec,"WAVE_BLOCK",phase)
            windows=select_records(rec,"PROCESS_WINDOW",phase)
            metrics=select_records(rec,"PROCESS_METRIC",phase,step="block")
            checked={int(r["block"]) for r in select_records(rec,"WAVE_CHECK") if r["local_candidates"]=="PASS"}
            expect=list(range(slot,job["blocks"],CAP))
            require([int(r["block"]) for r in info]==expect and checked==set(expect),"incomplete waves")
            for header,window,metric in zip(info,windows,metrics,strict=True):
                block=int(header["block"])
                wave=block//CAP
                close=wave_barriers[wave+1] if wave+1<len(wave_barriers) else pcm_release
                require(int(window["release_ns"])==wave_barriers[wave]<=int(window["started_ns"])<=int(
                    window["block_finished_ns"])<=int(window["candidates_ready_ns"])<=close,"overlapping waves")
                c=int(metric["comparisons"])
                require(int(metric["dcf_calls"])==2*c and int(metric["sent_bytes"])==72*c,"wrong front DCF/SCS accounting")
                fields={k:v for k,v in metric.items() if k not in ("window","step")}
                safe_window={k:v for k,v in window.items() if k!="window"}
                blocks.append(dict(job=job["job"],window=phase,party=party,slot=slot,block=block,wave=wave,
                    backend="dcf",pid=identity["pid"],cpu=identity["cpu"],raw_log=name,**safe_window,**fields))
            if slot:
                require(not select_records(rec,"WAVE_TERMINAL",phase),"PCM ran on a nonleader")
                continue
            terminal,=select_records(rec,"WAVE_TERMINAL",phase)
            reference,=select_records(rec,"PROCESS_PCM",phase)
            require(reference["correctness"]=="PASS" and int(terminal["active"])==(job["blocks"]>1)
                    and int(terminal["release_ns"])==pcm_release<=int(terminal["start_ns"])<=int(terminal["stop_ns"]),
                    "invalid terminal interval or correctness")
            require(len(select_records(rec,"WAVE_INBOX",phase))==job["blocks"],"terminal lost candidate blocks")
            for step in ("matrix","mask"):
                data,=select_records(rec,"PROCESS_METRIC",phase,step=step)
                kind,=select_records(rec,"WAVE_BACKEND",phase,step=step)
                require(int(data["comparisons"])==job[step],"PCM structural count mismatch")
                pcm.append(dict(job=job["job"],party=party,raw_log=name,backend=kind["backend"],
                    **terminal,**{k:v for k,v in data.items() if k!="window"}))
        for party in (0,1):
            b=[r for r in blocks if r["party"]==party]
            require(sum(int(r["comparisons"]) for r in b)==job["front"],"front count mismatch")
            leader=raw[party,0][1]
            require({int(r["block"]):r["share_checksum"] for r in select_records(leader,"WAVE_INBOX",phase)}==
                    {r["block"]:r["candidate_share_checksum"] for r in b},"same-party IPC digest mismatch")
        for wave,release in enumerate(wave_barriers):
            b=[r for r in blocks if r["wave"]==wave]
            last_block=max(int(r["block_finished_ns"]) for r in b)
            collected=max(int(r["candidates_ready_ns"]) for r in b)
            next_release=wave_barriers[wave+1] if wave+1<len(wave_barriers) else pcm_release
            all_waves.append(dict(job=job["job"],window=phase,wave=wave,blocks=len(b)//2,
                                  release_ns=release,last_block_ns=last_block,collected_ns=collected,
                                  next_release_ns=next_release,front_ms=(last_block-release)/1e6,
                                  collection_tail_ms=(collected-last_block)/1e6,
                                  boundary_wait_ms=(next_release-collected)/1e6,
                                  key_rounds=max(int(r["logical_rounds"]) for r in b)))
        max_stop=max(int(r["stop_ns"]) for r in pcm) if job["blocks"]>1 else max(
            int(r["candidates_ready_ns"]) for r in blocks)
        summed={}
        for party in (0,1):
            selected=[r for r in blocks+pcm if r["party"]==party]
            for key in ("sent_bytes","exchange_rounds","dcf_calls"):
                summed[f"P{party}_{key}"]=sum(int(r[key]) for r in selected)
        whole.append(dict(**job,window=phase,release_ns=wave_barriers[0],last_stop_ns=max_stop,
                     online_ms=(max_stop-wave_barriers[0])/1e6,
                     terminal_ms=(max_stop-pcm_release)/1e6 if job["blocks"]>1 else 0,
                     key_rounds=sum(r["key_rounds"] for r in all_waves if r["window"]==phase)+
                        sum(int(r["logical_rounds"]) for r in pcm if r["party"]==0), **summed, correctness="PASS"))
        all_blocks.extend(blocks)
        all_pcm.extend(pcm)
    for name,rows in (("blocks",all_blocks),("pcm",all_pcm),("waves",all_waves),("trials",whole)):
        dump_csv(path/(name+".csv"),rows)


def trial(path,job,allowed,timeout):
    p=min(job["blocks"],CAP)
    layout=list(map(int,job["layout"].split(",")))
    ports=old.choose_ports(p)
    (path/"network-before.log").write_text(observe_state())
    children=[]
    owned=set()
    def pipe():
        r,w=os.pipe()
        owned.update((r,w))
        return r,w
    def close(fd):
        os.close(fd)
        owned.remove(fd)
    with ExitStack() as logs:
        ready_r,ready_w=pipe()
        ipc={(s,j):pipe() for s in range(1,p) for j in range(2)}
        gates=[pipe() for _ in range(2*p)]
        deadline=time.monotonic()+timeout
        def barrier():
            received=set()
            while len(received)<2*p:
                require(time.monotonic()<deadline,"wave trial timed out")
                for i,proc in enumerate(children):
                    require(proc.poll() is None or proc.returncode==0,f"process {i} exited {proc.returncode}")
                if not select.select([ready_r],[],[],.05)[0]:
                    continue
                batch=os.read(ready_r,2*p-len(received))
                require(batch and len(set(batch))==len(batch) and not received.intersection(batch)
                        and max(batch)<2*p,"bad worker readiness")
                received.update(batch)
        events=[]
        try:
            for i,(slot,party) in enumerate(itertools.product(range(p),range(2))):
                ends=[ipc[slot,party][1]] if slot else [ipc[s,party][0] for s in range(1,p)]
                recv=gates[i][0]
                arg=[os.getpid(),party,slot,CPU[party][slot],ports[slot],job["k"], job["layout"],job["network"],
                     ready_w,recv,*(ends or ["none"])]
                stdout=logs.enter_context((path/f"slot-{slot}-P{party}.log").open("xb"))
                children.append(sp.Popen([f"{REMOTE}/{TARGET}",*map(str,arg)],stdout=stdout,stderr=sp.STDOUT,
                    pass_fds=(ready_w,recv,*ends),preexec_fn=lambda: os.sched_setaffinity(0,allowed)))
                for fd in [recv,*ends]:
                    close(fd)
            close(ready_w)
            for phase in ("warmup","formal"):
                steps=["front"]*((len(layout)+CAP-1)//CAP)+["terminal","end"]
                for step_index,step in enumerate(steps):
                    barrier()
                    if phase=="warmup" and step_index==0:
                        old.save(path/"connections.json",old.tcp_evidence(children,ports))
                    release=time.monotonic_ns()+(2_000_000 if step_index==0 else 0)
                    for _,fd in gates:
                        os.write(fd,struct.pack("=q",release))
                    events.append(dict(window=phase,step=step,index=step_index,release_ns=release))
                    old.save(path/"barriers.json",events)
            statuses=[proc.wait(timeout=max(1,deadline-time.monotonic())) for proc in children]
            require(not any(statuses),"worker exit failure")
        finally:
            for proc in children:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
            for fd in list(owned):
                close(fd)
            old.save(path/"exit-status.json",dict(codes=[proc.returncode for proc in children],
                pids=[proc.pid for proc in children],survivors=[proc.pid for proc in children
                      if Path(f"/proc/{proc.pid}").exists()]))
    (path/"network-after.log").write_text(observe_state())
    summarize(path,job,children)


def inside(args):
    jobs=json.loads(Path("jobs.json").read_text())
    allowed=topology()
    material=install_material()
    for n,job in enumerate(jobs,1):
        directory=Path(f"{job['job']:04d}")
        directory.mkdir()
        memory=preflight(job)
        old.save(directory/"preflight.json",memory)
        if memory["status"]!="PASS":
            old.save(directory/"status.json",memory)
            print(f"job {job['job']} {memory['status']}",flush=True)
            continue
        print(f"{job['network']} {n}/{len(jobs)} job={job['job']} N={job['N']} k={job['k']} B={job['blocks']}",flush=True)
        for attempt in (1,2):
            path=directory/f"attempt-{attempt}"
            path.mkdir()
            try:
                trial(path,job,allowed,args.timeout)
            except Exception as e:
                old.save(path/"failure.json",dict(error=str(e)))
                print(f"job {job['job']} attempt {attempt} failed: {e}",flush=True)
            else:
                old.save(directory/"status.json",dict(status="PASS",attempt=attempt))
                break
        else:
            old.save(directory/"status.json",dict(status="FAILED",attempts=2))
        require(all(sha(Path(r["path"]))==r["sha256"] for r in material.values()),"cached material fingerprint changed")


def freeze(path):
    manifest=json.loads((path/"manifest.json").read_text())
    signatures={name:checksum for checksum,name in
                (s.split() for s in (path/"SHA256SUMS").read_text().splitlines())}
    require(set(signatures)=={"predictions.csv","layouts.csv","schedule.csv","manifest.json"} and
            all(sha(path/n)==v for n,v in signatures.items()),"invalid frozen prediction files")
    for key,name in (("reference_sha256","reference.csv"),("archived_predictor_sha256","archived-predictor.py"),
                     ("adapter_sha256","freeze.py")):
        require(sha(path.parent/name)==manifest[key],"forecast provenance changed")
    jobs=table(path/"schedule.csv")
    require(len(jobs)==1100 and [r["job"] for r in jobs]==list(range(1,1101)),"unexpected frozen matrix")
    return jobs,signatures


def outer(args):
    out=args.output.resolve()
    args.frozen=args.frozen.resolve()
    jobs,signatures=freeze(args.frozen)
    if args.smoke:
        keys=[(199,5,"super-dc",1),(768,5,"super-dc",12),(199,31,"super-dc",13),
              (513,2,"super-dc",5),(512,2,"lan",16)]
        smoke={(r["N"],r["k"],r["network"],r["blocks"]):r for r in jobs if r["repeat"]==1}
        jobs=[dict(**smoke[key]) for key in keys]
    network=["bash",str(ROOT/"Scripts/container-network.sh")]
    env=dict(os.environ,KONA_CONTAINER="kona-dev",KONA_NETWORK_PRIVILEGED="1")
    def run(cmd,**kw):
        return sp.run(cmd,cwd=ROOT,env=env,check=True,text=True,**kw)
    def read(cmd):
        return run(cmd,stdout=sp.PIPE).stdout
    with open("/tmp/kona-bench-experiment.lock","a+") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        out.mkdir(parents=True,exist_ok=False)
        require(read([*DOCKER,"ps","-eo","comm="]).split()==["bash","ps"],"expected idle container")
        require(all(s.startswith("qdisc noqueue ") for s in read([*DOCKER,"tc","qdisc","show","dev","lo"]).splitlines()),
                "unexpected pre-existing shaping")
        with (out/"build.log").open("w") as log:
            for cmd in (["bash","Scripts/codex-container-build.sh"],[*DOCKER,"bash","-lc",f"cd {REMOTE} && make -j4 {TARGET}"]):
                run(cmd,stdout=log,stderr=sp.STDOUT,timeout=300)
        source={name:sha(ROOT/name) for name in FILES}
        def identifier():
            return {Path(name).relative_to(REMOTE).as_posix():s for s,name in
                    (r.split() for r in read([*DOCKER,"sha256sum",*(f"{REMOTE}/{f}" for f in (*FILES,TARGET))]).splitlines())}
        identity=identifier()
        require(all(identity[f]==s for f,s in source.items()),"container source mismatch")
        old.save(out/"manifest.json",dict(revision=read(["git","rev-parse","HEAD"]).strip(),
                 sources=identity,frozen=signatures,smoke=args.smoke,n=len(jobs),timeout=args.timeout))
        (out/"environment.txt").write_text(read([*DOCKER,"bash","-lc",
                    f"cd {REMOTE} && uname -a && lscpu && lscpu -e && g++ --version && make -Bn {TARGET} | tail -4"]))
        labels={"tso":"tcp-segmentation-offload","gso":"generic-segmentation-offload","gro":"generic-receive-offload"}
        def features():
            lines=read([*DOCKER,"ethtool","-k","lo"]).splitlines()
            return {k:next(s.split()[1] for s in lines if s.startswith(v+":")) for k,v in labels.items()}
        flags=features()
        for (priority,profile),batch in itertools.groupby(jobs,key=lambda r:(r["priority"],r["network"])):
            selected=list(batch)
            folder=out/f"stage-{priority}-{profile}-{selected[0]['job']:04d}"
            folder.mkdir()
            runtime=read([*DOCKER,"mktemp","-d","/tmp/kona-block-waves.XXXXXXXX"]).strip()
            try:
                run(["docker","exec","-i","-w",runtime,"kona-dev","tee","jobs.json"],input=json.dumps(selected),stdout=sp.DEVNULL)
                applied=read([*network,profile,"lo","--pacing","serialized"])
                (folder/"network-apply.log").write_text(applied)
                state=read([*DOCKER,"bash","-lc","tc -s qdisc show dev lo; tc -s class show dev lo; tc -s filter show dev lo; ethtool -k lo"])
                old.check_network(state,profile,"serialized",applied,old.network_contract(profile,"serialized",container="kona-dev"))
                (folder/"network-config.txt").write_text(state)
                with (folder/"supervisor.log").open("w") as log:
                    run(["docker","exec","-w",runtime,"-e",f"KONA_PROCESS_RUNTIME={runtime}","kona-dev",
                         "python3",f"{REMOTE}/Scripts/run-block-wave-bench.py","--inside","--timeout",str(args.timeout)],
                        stdout=log,stderr=sp.STDOUT)
                require(identifier()==identity and freeze(args.frozen)[1]==signatures and
                        all(sha(ROOT/f)==s for f,s in source.items()),"build or prediction drift")
            finally:
                try:
                    old.stop_runtime(runtime)
                finally:
                    try:
                        try:
                            run([*network,"--clear","--dev","lo"],stdout=sp.DEVNULL)
                        finally:
                            run(["docker","exec","--privileged","kona-dev","ethtool","-K","lo",
                                 *(v for item in flags.items() for v in item)])
                        require(features()==flags and all(l.startswith("qdisc noqueue ") for l in
                                read([*DOCKER,"tc","qdisc","show","dev","lo"]).splitlines()),"network restore failed")
                    finally:
                        run(["docker","cp",f"kona-dev:{runtime}/.",str(folder)])
            (folder/"PASS").touch()
            print(f"completed {folder.name}",flush=True)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--frozen",type=Path)
    p.add_argument("--output",type=Path)
    p.add_argument("--smoke",action="store_true")
    p.add_argument("--inside",action="store_true",help=argparse.SUPPRESS)
    p.add_argument("--timeout",type=int,default=2400)
    args=p.parse_args()
    if not args.inside and (args.frozen is None or args.output is None):
        p.error("--frozen and --output required")
    signal.signal(signal.SIGTERM,old.interrupted)
    (inside if args.inside else outer)(args)


if __name__=="__main__":
    main()
