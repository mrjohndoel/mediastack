#!/usr/bin/env python3
"""Offline consistency checks on the rendered manifests (no cluster needed).

Catches the mistakes that `kubectl apply` only reveals at runtime: dangling Service/PVC/Secret/middleware
references, selectors that match nothing, singletons with a drain-blocking PDB, HA workloads without spread.
"""
import glob
import pathlib
import re
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
objs = []
for f in sorted(glob.glob(str(ROOT / "manifests" / "*.yaml"))):
    if f.endswith("kustomization.yaml"):
        continue
    objs += [o for o in yaml.safe_load_all(open(f)) if o]

errors = []
def err(msg): errors.append(msg)

by = lambda kind: [o for o in objs if o["kind"] == kind]
key = lambda o: (o["metadata"].get("namespace"), o["metadata"]["name"])

seen = set()
for o in objs:
    k = (o["kind"],) + key(o)
    if k in seen: err(f"duplicate object {k}")
    seen.add(k)

deploys = {o["metadata"]["name"]: o for o in by("Deployment") + by("StatefulSet")}
svcs = {o["metadata"]["name"]: o for o in by("Service")}
pvcs = {o["metadata"]["name"] for o in by("PersistentVolumeClaim")}
mws = {o["metadata"]["name"] for o in by("Middleware")}
cms = {o["metadata"]["name"] for o in by("ConfigMap")}
prios = {o["metadata"]["name"] for o in by("PriorityClass")}
# secrets that create-secrets.sh produces
script = (ROOT / "platform/scripts/create-secrets.sh").read_text()
provided = set(re.findall(r"--from-literal=([A-Z_]+)=", script)) | set(re.findall(r"for v in ([A-Z_ \\\n]+); do", script)[0].split())
secrets_ok = {"mediastack-secrets": provided, "pg-authentik": {"username", "password"}, "pg-grafana": {"username", "password"}}

for name, d in deploys.items():
    spec = d["spec"]["template"]["spec"]
    labels = d["spec"]["template"]["metadata"]["labels"]
    if d["spec"]["selector"]["matchLabels"].items() > labels.items():
        err(f"{name}: selector not subset of pod labels")
    if spec.get("priorityClassName") not in prios:
        err(f"{name}: unknown PriorityClass {spec.get('priorityClassName')}")
    if not any(t["key"] == "node.kubernetes.io/unreachable" and t["tolerationSeconds"] <= 30 for t in spec.get("tolerations", [])):
        err(f"{name}: no fast not-ready/unreachable toleration")
    for v in spec.get("volumes", []):
        if "persistentVolumeClaim" in v and v["persistentVolumeClaim"]["claimName"] not in pvcs:
            err(f"{name}: volume {v['name']} -> missing PVC {v['persistentVolumeClaim']['claimName']}")
        if "configMap" in v and v["configMap"]["name"] not in cms:
            err(f"{name}: missing ConfigMap {v['configMap']['name']}")
    vnames = {v["name"] for v in spec.get("volumes", [])} | {c["metadata"]["name"] for c in d["spec"].get("volumeClaimTemplates", [])}
    for c in spec["containers"] + spec.get("initContainers", []):
        for m in c.get("volumeMounts", []):
            if m["name"] not in vnames: err(f"{name}/{c['name']}: mount {m['name']} has no volume")
        envnames = []
        for ev in c.get("env", []):
            ref = ev.get("valueFrom", {}).get("secretKeyRef")
            if ref and not ref.get("optional"):
                if ref["name"] not in secrets_ok or ref["key"] not in secrets_ok[ref["name"]]:
                    err(f"{name}/{c['name']}: required secret {ref['name']}/{ref['key']} is not created by create-secrets.sh")
            for x in re.findall(r"\$\((\w+)\)", ev.get("value", "")):
                if x not in envnames: err(f"{name}/{c['name']}: env {ev['name']} uses $({x}) before it is defined")
            envnames.append(ev["name"])
        names = [ev["name"] for ev in c.get("env", [])]
        if len(names) != len(set(names)): err(f"{name}/{c['name']}: duplicate env names")
        for p in ("startupProbe", "readinessProbe", "livenessProbe"):
            pr = c.get(p, {})
            if "tcpSocket" in pr and pr["tcpSocket"]["port"] is None: err(f"{name}/{c['name']}: {p} port is null")
            if "httpGet" in pr and pr["httpGet"]["port"] is None: err(f"{name}/{c['name']}: {p} port is null")
    # HA invariants
    replicas = d["spec"].get("replicas", 1)
    pdb = [p for p in by("PodDisruptionBudget") if p["metadata"]["name"] == name]
    if d["kind"] == "Deployment" and replicas > 1:
        if not pdb: err(f"{name}: {replicas} replicas but no PDB")
        if not spec.get("topologySpreadConstraints"): err(f"{name}: {replicas} replicas but no topology spread")
    if replicas == 1 and pdb: err(f"{name}: singleton with a PDB would block node drains")
    if any("persistentVolumeClaim" in v and v["persistentVolumeClaim"]["claimName"].endswith("-config") for v in spec.get("volumes", [])):
        if d["spec"]["strategy"]["type"] != "Recreate": err(f"{name}: RWO volume without Recreate strategy")
        if replicas != 1: err(f"{name}: RWO config volume with {replicas} replicas")

for s in svcs.values():
    sel = s["spec"]["selector"]
    if not any(sel.items() <= d["spec"]["template"]["metadata"]["labels"].items() for d in deploys.values()):
        err(f"Service {s['metadata']['name']} selects no workload")
    tgt = {p["targetPort"] for p in s["spec"]["ports"]}
    owners = [d for d in deploys.values() if sel.items() <= d["spec"]["template"]["metadata"]["labels"].items()]
    for d in owners:
        cports = {p["name"] for c in d["spec"]["template"]["spec"]["containers"] for p in c.get("ports", [])}
        if not tgt <= cports: err(f"Service {s['metadata']['name']} targetPort {tgt} not a named container port {cports}")

for r in by("IngressRoute"):
    for rt in r["spec"]["routes"]:
        for m in rt.get("middlewares", []):
            if m["name"] not in mws: err(f"IngressRoute {r['metadata']['name']}: missing Middleware {m['name']}")
        for sv in rt["services"]:
            s = svcs.get(sv["name"])
            if not s: err(f"IngressRoute {r['metadata']['name']}: missing Service {sv['name']}")
            elif sv["port"] not in {p["port"] for p in s["spec"]["ports"]}: err(f"IngressRoute {r['metadata']['name']}: port {sv['port']} not on Service")
hosts = [re.search(r"Host\(`(.+?)`\)", rt["match"]).group(1) for r in by("IngressRoute") for rt in r["spec"]["routes"]]
if len(hosts) != len(set(hosts)): err("duplicate ingress hostnames")

for o in objs:
    if o["kind"] == "PersistentVolumeClaim" and o["metadata"]["name"] == "media" and o["spec"]["accessModes"] != ["ReadWriteMany"]:
        err("media PVC must be RWX")

for e in errors: print("ERROR:", e)
print(f"{len(objs)} objects, {len(deploys)} workloads, {len(hosts)} routes: {'FAILED' if errors else 'OK'}")
sys.exit(1 if errors else 0)
