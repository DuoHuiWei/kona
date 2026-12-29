"""Cross-check three cut-v3 execution paths from their component smoke evidence."""
import csv
import json
from pathlib import Path
import sys
from collections import defaultdict

root=Path(sys.argv[1])
baseline=Path(sys.argv[2])
counters=("sent_bytes","theoretical_rounds","exchange_rounds","transport_actions","dcf_evaluate_calls","items")


def rows(directory,name):
    with (directory/name).open(newline="") as f:
        return list(csv.DictReader(f))


def evidence(name):
    d=root/name
    status=json.loads((d/"status.json").read_text())
    assert status["status"]=="COMPLETED" and status["completed_pairs"]==status["planned_pairs"],name
    manifest=json.loads((d/"manifest.json").read_text())
    identities=[x.split()[0] for x in manifest["binary_and_material_sha256"]]
    return rows(d,"execution_trials.csv"),rows(d,"batch_trials.csv"),rows(d,"phase_trials.csv"),identities


def signature(batch):
    return [tuple(r[k] for k in ("layout","party","phase","layer","width","backend",*counters)) for r in batch]


def exact_content(studies, same_layer_order=True):
    scopes=["fixture_checksum","input_share_checksum","candidate_checksum","candidate_share_checksum",
            "mask_checksum","rank_checksum","rank_correctness","checked_block_pairs","layer_correctness"]
    if same_layer_order: scopes.append("layer_checksum")
    return [(r["layout"],*(r[f"P{p}_{k}"] for p in (0,1) for k in scopes)) for r in studies]


iso=evidence("reference-isolated-final")
fused=evidence("reference-fused")
serial=evidence("reference-parallel-1")
multi=evidence("reference-parallel-2")
assert iso[3]==fused[3]==serial[3]==multi[3]
assert exact_content(iso[0],False)==exact_content(fused[0],False)
assert exact_content(fused[0])==exact_content(serial[0])==exact_content(multi[0])
assert signature(fused[1])==signature(serial[1])==signature(multi[1])
for phase in ("block_compare","scs"):
    for p in ("0","1"):
        a=[r for r in iso[1] if r["phase"]==phase and r["party"]==p]
        b=[r for r in fused[1] if r["phase"]==phase and r["party"]==p]
        assert len(a)>len(b)
        for metric in ("sent_bytes","dcf_evaluate_calls","items"):
            assert sum(int(r[metric]) for r in a)==sum(int(r[metric]) for r in b)

for name in ("ties","tiny"):
    f=evidence(f"{name}-fused")
    p=evidence(f"{name}-parallel-2")
    assert f[3]==p[3]==fused[3]
    assert exact_content(f[0])==exact_content(p[0]),name
    assert signature(f[1])==signature(p[1]),name
    assert all(r["backend"]=="DCF" for r in p[1] if r["phase"]=="block_compare")

ties=evidence("ties-parallel-2")
assert any(int(r["width"])%2 for r in ties[1] if r["phase"]=="block_compare")
tiny=rows(root/"tiny-parallel-2","worker_trials.csv")
assert any(r["worker"]=="1" and int(r["items"])==0 for r in tiny)
assert {int(r["cpu"]) for r in rows(root/"ties-parallel-2","worker_trials.csv")}=={0,2,4,6}
assert all(float(r["cpu_ms"])>0 for r in rows(root/"ties-parallel-2","worker_trials.csv"))

legacy_off=root/"legacy-off"
legacy_on=root/"legacy-on"
assert signature(rows(baseline,"batch_trials.csv"))==signature(rows(legacy_off,"batch_trials.csv"))
assert signature(rows(legacy_off,"batch_trials.csv"))==signature(rows(legacy_on,"batch_trials.csv"))
assert {r["backend"] for r in rows(legacy_off,"batch_trials.csv")} >= {"PCR","DCF"}
for d in (baseline,legacy_off,legacy_on):
    status=json.loads((d/"status.json").read_text())
    assert status["status"]=="COMPLETED",d
    assert {r["scope"] for r in rows(d,"phase_trials.csv")}=={"topk","terminal"}
assert json.loads((root/"comparator-regression/status.json").read_text())["status"]=="COMPLETED"

output=[]
for name in ("reference-isolated-final","reference-fused","reference-parallel-1","reference-parallel-2"):
    for phase in rows(root/name,"phase_trials.csv"):
        if phase["phase"] in ("block_compare","scs","terminal","topk"):
            output.append(dict(run=name,phase=phase["phase"],**{field:phase[field] for field in counters}))
with (root/"communication-cross-check.csv").open("x",newline="") as f:
    w=csv.DictWriter(f,fieldnames=list(output[0]))
    w.writeheader()
    w.writerows(output)
print("PASS: oracle, modes, each layer and party communication, cached material identity, workers and legacy regression.")
