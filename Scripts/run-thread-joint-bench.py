#!/usr/bin/env python3
"""Run the immutable initial ThreadParallel grid and bounded, recorded extensions."""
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
import signal
from statistics import mean
import subprocess as sp
import sys
import time

sys.dont_write_bytecode=True
ROOT=Path(__file__).resolve().parents[1]


def existing(name):
    spec=importlib.util.spec_from_file_location(name,ROOT/"Scripts"/name)
    mod=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cut=existing("run-cut-v3-bench.py")
process=existing("run-block-process-bench.py")
DOCKER,REMOTE,TARGET=cut.DOCKER,cut.REMOTE,cut.TARGET
NETWORKS=("super-dc","lan","mid-lan","mid-wan","wan")
CPU=((0,4,8,12),(2,6,10,14))
INTS={"job","N","k","cores","blocks","repeat","position","priority","bandwidth_Mbps","tau_us",
      "threshold","W","W0","front","matrix","mask","front_depth","planned","predicted_B","alternate_B"}
FLOATS={"theta_us","theoretical_J_us","theoretical_online_us"}
DEPENDENCIES=set(process.SOURCE_FILES)|{
    "Machines/kona-cut-v3-bench.cpp","Machines/kona-cut-v3.hpp","Machines/kona-reduced-depth-hybrid-adapter.hpp",
    "Machines/kona-bench-config.hpp","Machines/kona-local-executor.hpp","Machines/kona-pcr-compare.hpp",
    "Scripts/run-cut-v3-bench.py","Scripts/run-thread-joint-bench.py","Tools/random.cpp","Tools/random.h",
    "Tools/octetStream.h","Tools/octetStream.cpp"}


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


def csv_out(path,data):
    if data:
        with path.open("x",newline="") as f:
            writer=csv.DictWriter(f,list(data[0]))
            writer.writeheader()
            writer.writerows(data)


def load_freeze(path):
    checks={n:h for h,n in (s.split() for s in (path/"SHA256SUMS").read_text().splitlines())}
    need(set(checks)=={"manifest.json","predictions.csv","schedule.csv","alternate-audit.csv"}
         and all(sha(path/n)==h for n,h in checks.items()),"invalid frozen hashes")
    manifest=json.loads((path/"manifest.json").read_text())
    need(all(sha(path.parent/n)==h for n,h in manifest["primitive_sources"].items()) and
         manifest["config_sha256"]==sha(ROOT/"Machines/kona-bench-config.hpp"),"coefficient or threshold drift")
    jobs=table(path/"schedule.csv")
    need(len(jobs)==1152 and [r["job"] for r in jobs]==list(range(1,1153)),"unexpected initial grid")
    return manifest,checks,jobs


def materials():
    target=Path("Player-Data/2-fss")
    names=("k0","k1","r0","r1")
    bases=[Path(path)/sub for path in (REMOTE,"/tmp/kona-accounting-regression","/tmp/kona-reference-regression")
           for sub in ("Player-Data/2-fss","Player-Data")]
    source=next((b for b in bases if all((b/n).is_file() for n in names)),None)
    need(source is not None,"missing cached L2 fixture materials")
    target.mkdir(parents=True)
    result={}
    for n in names:
        path=(source/n).resolve()
        need(len(path.read_text().split())>=(254 if n.startswith("k") else 1),"truncated material")
        (target/n).symlink_to(path)
        result[n]=dict(path=str(path),sha256=sha(path),bytes=path.stat().st_size)
    save(Path("materials.json"),result)
    return result


def preflight(job):
    avail=int(next(s.split()[1] for s in Path("/proc/meminfo").read_text().splitlines() if
                   s.startswith("MemAvailable:")))*1024
    limit=Path("/sys/fs/cgroup/memory.max")
    if limit.is_file() and limit.read_text().strip()!="max":
        avail=min(avail,int(limit.read_text())-int(limit.with_name("memory.current").read_text()))
    bound=512*job["matrix"]+1024**2*512+192*job["N"]
    return dict(available_bytes=avail,envelope_bytes=bound,status="PASS" if avail>=bound else "BLOCKED_RESOURCE")


def normalized(path,job,expected_cpus):
    text=path.read_text()
    c=job["cores"]
    party=int(path.stem[-1])
    validation=job.get("measurement","performance")=="validation"
    opt=job.get("terminal_parallel",True)
    meta,stages,batches=cut.parse(text,dict(n=job["N"],k=job["k"],profile=job["network"],
                  chunking="off",party=party,layout=job["layout"],correctness="PASS",
                  accounting_check="PASS",block_execution="parallel",block_backend="DCF",
                  cores_per_party=c,rank_correctness="PASS",layer_correctness="PASS" if validation else "SKIPPED"))
    need((meta.get("terminal_dcf_execution")=="parallel")==opt,"terminal parallel marker mismatch")
    need(f"BENCH_AFFINITY party={party} cpu={expected_cpus[0]} " in text and "affinity_check=PASS" in text,
         "coordinator affinity not verified")
    for phase,count in (("block_compare",job["front"]),("scs",job["front"]),("matrix_compare",job["matrix"]),
                        ("rank_mask",job["mask"])):
        need(stages[phase]["items"]==count,f"wrong {phase} structural count")
    warm,=cut.tagged_rows(text,"CUT_WARMUP")
    need(warm["correctness"]==warm["accounting"]=="PASS" and all(
         int(warm[key])==stages["topk"][key] for key in cut.COUNTERS),"warmup correctness or structure mismatch")
    workers=cut.tagged_rows(text,"CUT_WORKER")
    need([int(w["worker"]) for w in workers]==list(range(c)) and
         [int(w["cpu"]) for w in workers]==list(expected_cpus),"worker affinity mismatch")
    traces=cut.tagged_rows(text,"CUT_PCM_WORKER")
    expected_work={}
    if opt:
        expected_work={b["phase"]:2*b["items"] for b in batches
                       if b["phase"] in ("matrix_compare","rank_mask") and b["backend"]=="DCF"}
    pcm={phase:[r for r in traces if r["phase"]==phase] for phase in {r["phase"] for r in traces}}
    need(set(pcm)==set(expected_work),"unexpected terminal worker stages")
    for phase,expected in expected_work.items():
        need([int(r["cpu"]) for r in pcm[phase]]==list(expected_cpus) and
             [int(r["worker"]) for r in pcm[phase]]==list(range(c)) and
             sum(int(r["items"]) for r in pcm[phase])==expected and
             sum(int(r["items"])>0 for r in pcm[phase])==min(c,expected//2),"terminal worker coverage mismatch")
    need(sum(int(r["items"]) for r in workers)==2*job["front"]+sum(expected_work.values()),"total worker count mismatch")
    return meta,stages,batches,workers,traces,warm


def one_trial(folder,job,timeout):
    c=job["cores"]
    port=process.choose_ports(1)[0]
    command=[f"{REMOTE}/{TARGET}","--n",str(job["N"]),"--k",str(job["k"]),"--profile",job["network"],
             "--chunking","off","--block-sizes",job["layout"],"--block-execution","parallel","--block-backend","dcf",
             "--cores-per-party",str(c),"--fixture",job.get("fixture","unique"),
             "--measurement",job.get("measurement","performance"),"--warmup","1","-h","127.0.0.1","-pn",str(port)]
    if job.get("terminal_parallel",True):
        command+=["--terminal-dcf","parallel"]
    if c>1:
        command += [a for party in (0,1) for a in (f"--p{party}-cpus",",".join(map(str,CPU[party][:c])))]
    procs=[]
    started=time.monotonic_ns()
    with ExitStack() as stack:
        try:
            for party in (0,1):
                log=stack.enter_context((folder/f"P{party}.log").open("xb"))
                procs.append(sp.Popen([*command,"-p",str(party)],stdout=log,stderr=sp.STDOUT))
            deadline=time.monotonic()+timeout
            while True:
                codes=[p.poll() for p in procs]
                if codes==[0,0]:
                    break
                need(all(code in (0,None) for code in codes),f"worker exits {codes}")
                need(time.monotonic()<deadline,"trial timeout")
                time.sleep(.025)
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                p.wait()
            save(folder/"execution.json",dict(exit=[p.returncode for p in procs],pids=[p.pid for p in procs],
                 port_pair=port,started_ns=started,finished_ns=time.monotonic_ns(),timeout_s=timeout))
    parties=[]
    phase_rows,batches,worker_rows,terminal_rows,warm_rows=[],[],[],[],[]
    for party in (0,1):
        log=folder/f"P{party}.log"
        meta,phases,bd,workers,terminal,warm=normalized(log,job,CPU[party][:c])
        parties.append((meta,phases))
        def tagged(rows):
            return [dict(job=job["job"],party=party,raw_log=log.name,**r) for r in rows]
        phase_rows.extend(tagged(phases.values()))
        batches.extend(tagged(bd))
        worker_rows.extend(tagged(workers))
        terminal_rows.extend(tagged(terminal))
        warm_rows.extend(tagged([warm]))
    for name in ("fixture_checksum","candidate_checksum","rank_checksum","mask_checksum"):
        need(parties[0][0][name]==parties[1][0][name],f"paired reconstructed {name} mismatch")
    for phase,a in parties[0][1].items():
        need(all(a[key]==parties[1][1][phase][key] for key in cut.COUNTERS),f"paired counters differ in {phase}")
    p0,p1=(p[1]["topk"] for p in parties)
    summary=dict(**job,P0_online_ms=p0["online_ms"],P1_online_ms=p1["online_ms"],
                 online_ms=max(p0["online_ms"],p1["online_ms"]),correctness="PASS",
                 sent_bytes=p0["sent_bytes"],rounds=p0["theoretical_rounds"],exchanges=p0["exchange_rounds"],
                 candidate_checksum=parties[0][0]["candidate_checksum"],mask_checksum=parties[0][0]["mask_checksum"],
                 rank_checksum=parties[0][0]["rank_checksum"])
    for name,rows in (("phases",phase_rows),("batches",batches),("workers",worker_rows),
                      ("terminal-workers",terminal_rows),("warmup",warm_rows),("trial",[summary])):
        csv_out(folder/(name+".csv"),rows)


def inside(args):
    jobs=json.loads(Path("jobs.json").read_text())
    topology,spare=process.topology(max(r["cores"] for r in jobs))
    save(Path("topology.json"),dict(guest=topology,host_mapping="UNKNOWN",exclusivity="NOT_VERIFIED",
                                   supervisor_spare_cpu=spare))
    keys=materials()
    for i,job in enumerate(jobs,1):
        path=Path(f"{job['job']:05d}")
        path.mkdir()
        resource=preflight(job)
        save(path/"preflight.json",resource)
        print(f"{job['network']} {i}/{len(jobs)} job={job['job']} N={job['N']} k={job['k']} "
              f"cores={job['cores']} B={job['blocks']}",flush=True)
        if resource["status"]!="PASS":
            save(path/"status.json",resource)
            continue
        for attempt in (1,2):
            folder=path/f"attempt-{attempt}"
            folder.mkdir()
            try:
                one_trial(folder,job,args.timeout)
            except Exception as e:
                save(folder/"failure.json",dict(reason=str(e)))
                print(f"failed {job['job']}/{attempt}: {e}",flush=True)
            else:
                save(path/"status.json",dict(status="PASS",attempt=attempt))
                break
        else:
            save(path/"status.json",dict(status="FAILED"))
        need(all(sha(Path(v["path"]))==v["sha256"] for v in keys.values()),"cached material changed")


def supplement_plan(root,predictions,results,round_,next_id):
    import runpy
    model=runpy.run_path(str(root/"archived-predictor.py"))
    frozen=json.loads((root/"frozen/manifest.json").read_text())
    calculator=runpy.run_path(str(root/"freeze.py"))["choice"]
    jobs,events=[],[]
    for pt in predictions:
        if not pt["planned"]:
            continue
        n,k,profile,c=(pt[x] for x in ("N","k","network","cores"))
        key=(n,k,profile,c)
        outcome=results.get(key,{})
        stages=sorted({int(r.get("expansion_round",0)) for rows in outcome.values() for r in rows.values()})
        if stages and stages[-1]!=round_-1:
            continue
        if round_==1:
            previous,candidate=pt["predicted_B"],pt["alternate_B"]
        else:
            used=[b for b,rs in outcome.items() if rs and int(next(iter(rs.values())).get("expansion_round",0))==round_-1]
            if len(used)!=1:
                continue
            candidate=used[0]
            previous=int(next(iter(outcome[candidate].values()))["comparison_anchor"])
        samples=[outcome.get(b,{}) for b in (previous,candidate)]
        if not all(set(r)=={1,2} for r in samples):
            events.append(dict(key=key,round=round_,anchor=previous,comparison=candidate,reason="missing_repeat"))
            continue
        Js=[[float(a[i]["online_ms"])+pt["theta_us"]*int(a[i]["W"])/1000 for i in (1,2)] for a in samples]
        gain=100*(1-mean(Js[1])/mean(Js[0]))
        wins=[b<a for a,b in zip(*Js)]
        delta=dict(key=key,round=round_,anchor=previous,comparison=candidate,paired_J_ms=Js,gain_percent=gain)
        if not all(wins) or gain<5:
            events.append(dict(**delta,reason="mixed_directions" if any(wins) and not all(wins) else "gain_below_trigger"))
            continue
        legal=sorted(model["layouts"](n))
        if candidate==1 and previous>legal[1]:
            pool=legal[1:]
        elif candidate>previous:
            pool=[b for b in legal if b>candidate]
        else:
            pool=[b for b in reversed(legal) if b<candidate]
        B=next((b for b in pool if b not in outcome),None)
        if B is None:
            events.append(dict(**delta,reason="no_untested_neighbor"))
            continue
        coeff=frozen["coefficients_us"][str(c)]
        _,_,_,_,_,_,_,_,estimate=calculator(n,k,pt["bandwidth_Mbps"],pt["tau_us"],coeff,pt["threshold"])
        for rep in (1,2):
            jobs.append(dict(job=next_id,N=n,k=k,network=profile,cores=c,priority=round_, repeat=rep,position=1,
                             theta_us=pt["theta_us"],threshold=pt["threshold"],W0=pt["W0"],role="supplement",
                             expansion_round=round_,comparison_anchor=candidate,**estimate(B)))
            next_id+=1
        events.append(dict(**delta,reason="five_percent_two_wins",next_layout=B))
    return jobs,events,next_id


def regression_jobs(frozen_root):
    import runpy
    model=runpy.run_path(str(frozen_root/"archived-predictor.py"))
    jobs=[]
    for n,k,net,layout,fixture in ((97,5,"wan",[64,33],"unique"),
                                  (129,11,"super-dc",[64,64,1],"ties"),
                                  (64,5,"wan",[64],"unique"),
                                  (65,3,"wan",[16,16,16,16,1],"ties")):
        f,q,m,depth=model["counts"](layout,k)
        for cores,opt in ((1,True),(2,True),(4,True),(4,False)):
            jobs.append(dict(job=len(jobs)+1,N=n,k=k,network=net,layout=",".join(map(str,layout)),
                         blocks=len(layout),cores=cores,terminal_parallel=opt,fixture=fixture,
                         measurement="validation",front=f,matrix=q,mask=m,W=f+q+m,front_depth=depth,repeat=1))
    return sorted(jobs,key=lambda j:(NETWORKS.index(j["network"]),j["job"]))


def take_trials(path,jobs):
    complete=[]
    for job in jobs:
        folder=path/f"{job['job']:05d}"
        status=folder/"status.json"
        if not status.is_file():
            continue
        state=json.loads(status.read_text())
        if state["status"]=="PASS":
            row,=table(folder/f"attempt-{state['attempt']}"/"trial.csv")
            complete.append((job,row))
    return complete


def verify_regression(root):
    checks={}
    for folder in root.glob("batch-*"):
        batch=json.loads((folder/"jobs.json").read_text())
        finished=take_trials(folder,batch)
        need(len(batch)==len(finished),"at least one correctness regression failed")
        for j,r in finished:
            key=(j["N"],j["k"],j["network"],j["layout"])
            checks.setdefault(key,[]).append(r)
    need(len(checks)==4,"regression fixture coverage")
    for key,rows in checks.items():
        need(len(rows)==4 and all(len({r[n] for r in rows})==1 for n in
             ("candidate_checksum","mask_checksum","rank_checksum","sent_bytes","rounds","exchanges")),
             f"parallel/serial output or on-wire mismatch {key}")
    save(root/"regression-verification.json",dict(cases=4,trials=16,status="PASS",
         identical_candidate_mask_rank=True,identical_on_wire_counters=True))


def outer(args):
    frozen=args.frozen.resolve()
    prediction,signatures,schedule=load_freeze(frozen)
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
        with (outputs/"build.log").open("w") as log:
            for cmd in (["bash","Scripts/codex-container-build.sh"],[*DOCKER,"bash","-lc",f"cd {REMOTE} && make -j4 {TARGET}"]):
                run(cmd,stdout=log,stderr=sp.STDOUT,timeout=300)
        host={n:sha(ROOT/n) for n in sorted(DEPENDENCIES)}
        def container_hash():
            listing=read([*DOCKER,"sha256sum",*(f"{REMOTE}/{n}" for n in (*host,TARGET))])
            return {Path(n).relative_to(REMOTE).as_posix():h for h,n in (s.split() for s in listing.splitlines())}
        baseline=container_hash()
        need(all(baseline[n]==h for n,h in host.items()),"source sync mismatch")
        save(outputs/"manifest.json",dict(revision=read(["git","rev-parse","HEAD"]).strip(),source_binary=baseline,
             frozen=signatures,regression=args.regression,timeout=args.timeout))
        (outputs/"environment.txt").write_text(read([*DOCKER,"bash","-lc",
            f"cd {REMOTE} && uname -a && lscpu && lscpu -e && g++ --version && make -Bn {TARGET} | tail -4"]))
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
                             "python3",f"{REMOTE}/Scripts/run-thread-joint-bench.py","--inside","--timeout",str(args.timeout)],
                            stdout=log,stderr=sp.STDOUT)
                    (path/"network-after.log").write_text(read([*DOCKER,"bash","-lc",
                         "tc -s qdisc show dev lo; tc -s class show dev lo; tc -s filter show dev lo"]))
                    need(container_hash()==baseline and load_freeze(frozen)[1]==signatures and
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
                finished=take_trials(path,group)
                for j,r in (() if args.regression else finished):
                    key=tuple(j[k] for k in ("N","k","network","cores"))
                    block=results.setdefault(key,{}).setdefault(j["blocks"],{})
                    need(j["repeat"] not in block,"duplicate measured repeat")
                    block[j["repeat"]]=dict(**r)
                (path/"PASS").touch()
                print(f"{path.name}: {len(finished)}/{len(group)} completed",flush=True)
        if args.regression:
            chunk(regression_jobs(frozen.parent),"regression")
            verify_regression(outputs)
            return
        smoke=json.loads((args.regression_evidence/"regression-verification.json").read_text())
        smoke_manifest=json.loads((args.regression_evidence/"manifest.json").read_text())
        need(smoke["status"]=="PASS" and smoke_manifest["source_binary"]==baseline and
             smoke_manifest["frozen"]==signatures,"formal execution requires same-binary regression")
        chunk(schedule,"initial")
        pts=table(frozen/"predictions.csv")
        adaptive=outputs/"supplement"
        adaptive.mkdir()
        last_id=1153
        for round_ in itertools.count(1):
            tasks,events,last_id=supplement_plan(frozen.parent,pts,results,round_,last_id)
            tasks.sort(key=lambda r:(NETWORKS.index(r["network"]),r["N"],r["k"],r["cores"],r["repeat"]))
            path=adaptive/f"round-{round_:02d}.json"
            save(path,dict(policy="two wins and at least 5 percent mean J gain",events=events,jobs=tasks))
            (path.with_suffix(".sha256")).write_text(f"{sha(path)}  {path.name}\n")
            if not tasks:
                break
            chunk(tasks,f"supplement-{round_:02d}")


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--frozen",type=Path)
    p.add_argument("--output",type=Path)
    p.add_argument("--regression",action="store_true")
    p.add_argument("--regression-evidence",type=Path)
    p.add_argument("--inside",action="store_true",help=argparse.SUPPRESS)
    p.add_argument("--timeout",type=int,default=1200)
    args=p.parse_args()
    if not args.inside and (args.frozen is None or args.output is None or
                           not(args.regression or args.regression_evidence)):
        p.error("--frozen, --output and --regression or --regression-evidence are required")
    signal.signal(signal.SIGTERM,process.interrupted)
    (inside if args.inside else outer)(args)


if __name__=="__main__":
    main()
