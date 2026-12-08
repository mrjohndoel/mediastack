#!/usr/bin/env python3
"""Render the MediaStack HA Kubernetes manifests from kubernetes/config.yaml.

    python3 tools/gen.py            # writes manifests/ and platform/rendered/

Only needs PyYAML. Output is plain YAML (apply with `kubectl apply -k manifests/`).
"""
import pathlib
import shutil
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
import os
C = yaml.safe_load(pathlib.Path(os.environ.get("MEDIASTACK_CONFIG", ROOT / "config.yaml")).read_text())
NS = "mediastack"
DOMAIN = C["domain"]
ST = C["storage"]
SECRET = "mediastack-secrets"
PG_RW = f"mediastack-pg-rw.{NS}.svc"


# --------------------------------------------------------------------------- helpers
def dump(objs):
    if isinstance(objs, dict):
        objs = [objs]
    return "---\n".join(yaml.safe_dump(o, sort_keys=False, default_flow_style=False, width=120) for o in objs)


def meta(name, ns=NS, labels=None, **extra):
    m = {"name": name}
    if ns:
        m["namespace"] = ns
    if labels:
        m["labels"] = labels
    m.update(extra)
    return m


def e(name, value):
    return {"name": name, "value": str(value)}


def se(name, key=None, secret=SECRET, optional=False):
    ref = {"name": secret, "key": key or name}
    if optional:
        ref["optional"] = True
    return {"name": name, "valueFrom": {"secretKeyRef": ref}}


def image(app, default):
    return C.get("images", {}).get(app, default)


def enabled(app):
    return bool(C["apps"].get(app))


def lsio_env():
    return [e("PUID", C["puid"]), e("PGID", C["pgid"]), e("TZ", C["timezone"]), e("UMASK", C["umask"])]


def res(cpu_req, mem_req, cpu_lim, mem_lim):
    return {"requests": {"cpu": cpu_req, "memory": mem_req}, "limits": {"cpu": cpu_lim, "memory": mem_lim}}


# fast failover: evict pods from dead nodes after 30s instead of the 300s default
FAST_TOLERATIONS = [
    {"key": "node.kubernetes.io/unreachable", "operator": "Exists", "effect": "NoExecute", "tolerationSeconds": 30},
    {"key": "node.kubernetes.io/not-ready", "operator": "Exists", "effect": "NoExecute", "tolerationSeconds": 30},
]


# --------------------------------------------------------------------------- generic app builder
class App:
    def __init__(self, name, image_default, port, **kw):
        self.name = name
        self.image = image(name, image_default)
        self.port = port
        self.replicas = kw.get("replicas", 1)
        self.config = kw.get("config")  # PVC size for /config
        self.config_class = kw.get("config_class", ST["configClass"])
        self.config_path = kw.get("config_path", "/config")
        self.config_mounts = kw.get("config_mounts")  # [(subPath, mountPath)]
        self.media = kw.get("media")  # mountPath of the shared media PVC
        self.media_subpath = kw.get("media_subpath")
        self.media_ro = kw.get("media_ro", False)
        self.env = kw.get("env", [])
        self.probe = kw.get("probe")  # (kind, ready[, live])
        self.res = kw.get("res", res("100m", "256Mi", "1", "1Gi"))
        self.sub = kw.get("sub")  # ingress subdomain
        self.auth = kw.get("auth", False)  # authentik forward-auth in front
        self.prio = kw.get("prio", "mediastack-standard")
        self.command = kw.get("command")
        self.args = kw.get("args")
        self.empty_dirs = kw.get("empty_dirs", [])  # [(name, mountPath, sizeLimit)]
        self.extra_volumes = kw.get("extra_volumes", [])
        self.extra_mounts = kw.get("extra_mounts", [])
        self.init_containers = kw.get("init_containers", [])
        self.extra_containers = kw.get("extra_containers", [])
        self.pod_extra = kw.get("pod_extra", {})
        self.pod_sc = kw.get("pod_sc")
        self.container_extra = kw.get("container_extra", {})
        self.service_port_name = kw.get("service_port_name", "http")
        self.shared_claims = kw.get("shared_claims", [])  # [(volName, claim, mountPath)]
        self.extra_ports = kw.get("extra_ports", [])
        self.node_selector = kw.get("node_selector")

    # ---- objects
    def labels(self):
        return {"app.kubernetes.io/name": self.name, "app.kubernetes.io/part-of": "mediastack"}

    def selector(self):
        return {"app.kubernetes.io/name": self.name}

    def pvc(self):
        if not self.config:
            return None
        return {
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "metadata": meta(f"{self.name}-config", labels=self.labels()),
            "spec": {
                "accessModes": ["ReadWriteOnce"],
                "storageClassName": self.config_class,
                "resources": {"requests": {"storage": self.config}},
            },
        }

    def container_probes(self):
        p = {}
        if not self.probe:
            return p
        kind, ready, *rest = self.probe
        live = rest[0] if rest else ready

        def handler(arg):
            if kind == "http":
                return {"httpGet": {"path": arg, "port": self.port}}
            if kind == "tcp":
                return {"tcpSocket": {"port": self.port}}
            return {"exec": {"command": arg}}

        p["startupProbe"] = {**handler(ready), "periodSeconds": 5, "failureThreshold": 60}
        p["readinessProbe"] = {**handler(ready), "periodSeconds": 10, "timeoutSeconds": 5, "failureThreshold": 3}
        p["livenessProbe"] = {**handler(live), "periodSeconds": 20, "timeoutSeconds": 5, "failureThreshold": 5}
        return p

    def deployment(self):
        volumes, mounts = [], []
        if self.config:
            volumes.append({"name": "config", "persistentVolumeClaim": {"claimName": f"{self.name}-config"}})
            if self.config_mounts:
                for i, (sub, path) in enumerate(self.config_mounts):
                    mounts.append({"name": "config", "mountPath": path, "subPath": sub})
            else:
                mounts.append({"name": "config", "mountPath": self.config_path})
        if self.media:
            volumes.append({"name": "media", "persistentVolumeClaim": {"claimName": "media"}})
            m = {"name": "media", "mountPath": self.media}
            if self.media_subpath:
                m["subPath"] = self.media_subpath
            if self.media_ro:
                m["readOnly"] = True
            mounts.append(m)
        for vol, claim, path in self.shared_claims:
            volumes.append({"name": vol, "persistentVolumeClaim": {"claimName": claim}})
            mounts.append({"name": vol, "mountPath": path})
        for vol, path, size in self.empty_dirs:
            ed = {"sizeLimit": size} if size else {}
            volumes.append({"name": vol, "emptyDir": ed})
            mounts.append({"name": vol, "mountPath": path})
        volumes += self.extra_volumes
        mounts += self.extra_mounts

        main = {
            "name": self.name,
            "image": self.image,
            "imagePullPolicy": C["imagePullPolicy"],
        }
        if self.command:
            main["command"] = self.command
        if self.args:
            main["args"] = self.args
        if self.port:
            main["ports"] = [{"name": self.service_port_name, "containerPort": self.port}] + self.extra_ports
        if self.env:
            main["env"] = self.env
        main["resources"] = self.res
        main.update(self.container_probes())
        if mounts:
            main["volumeMounts"] = mounts
        main.update(self.container_extra)

        pod = {
            "priorityClassName": self.prio,
            "terminationGracePeriodSeconds": 30,
            "tolerations": FAST_TOLERATIONS,
            "containers": [main] + self.extra_containers,
        }
        if self.init_containers:
            pod["initContainers"] = self.init_containers
        if self.replicas > 1:
            pod["topologySpreadConstraints"] = [
                {
                    "maxSkew": 1,
                    "topologyKey": "kubernetes.io/hostname",
                    "whenUnsatisfiable": "DoNotSchedule",
                    "labelSelector": {"matchLabels": self.selector()},
                }
            ]
        if self.pod_sc:
            pod["securityContext"] = self.pod_sc
        if self.node_selector:
            pod["nodeSelector"] = self.node_selector
        pod.update(self.pod_extra)
        if volumes:
            pod["volumes"] = volumes

        # RWO volume => the old pod must release it before the new one starts
        strategy = {"type": "Recreate"} if self.config else {
            "type": "RollingUpdate", "rollingUpdate": {"maxSurge": 1, "maxUnavailable": 0}}
        if self.replicas > 1 and not self.config:
            strategy["rollingUpdate"] = {"maxSurge": 1, "maxUnavailable": 0}

        return {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": meta(self.name, labels=self.labels()),
            "spec": {
                "replicas": self.replicas,
                "revisionHistoryLimit": 3,
                "strategy": strategy,
                "selector": {"matchLabels": self.selector()},
                "template": {"metadata": {"labels": self.labels()}, "spec": pod},
            },
        }

    def service(self):
        if not self.port:
            return None
        return {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": meta(self.name, labels=self.labels()),
            "spec": {
                "selector": self.selector(),
                "ports": [{"name": self.service_port_name, "port": self.port, "targetPort": self.service_port_name}],
            },
        }

    def pdb(self):
        if self.replicas < 2:
            return None  # a PDB on a singleton would block every node drain
        return {
            "apiVersion": "policy/v1",
            "kind": "PodDisruptionBudget",
            "metadata": meta(self.name, labels=self.labels()),
            "spec": {"maxUnavailable": 1, "selector": {"matchLabels": self.selector()}},
        }

    def route(self):
        if not self.sub or not self.port:
            return None
        mw = [{"name": "security-headers"}]
        if self.auth:
            mw.append({"name": "authentik-forwardauth"})
        return {
            "apiVersion": "traefik.io/v1alpha1",
            "kind": "IngressRoute",
            "metadata": meta(self.name, labels=self.labels()),
            "spec": {
                "entryPoints": ["websecure"],
                "routes": [{
                    "match": f"Host(`{self.sub}.{DOMAIN}`)",
                    "kind": "Rule",
                    "middlewares": mw,
                    "services": [{"name": self.name, "port": self.port}],
                }],
                "tls": {"options": {"name": "modern"}},
            },
        }

    def objects(self):
        out = [self.pvc(), self.deployment(), self.service(), self.pdb(), self.route()]
        return [o for o in out if o]


# --------------------------------------------------------------------------- catalog
def arr(name, img, port, size, token_env=None, token_key=None, sub=None, auth=True, extra_env=None, res_=None, enabled_=True):
    env = lsio_env() + (extra_env or [])
    if token_env:
        env.append(se(token_env, token_key))
    return App(
        name, img, port,
        config=size, media="/data", env=env, probe=("http", "/ping"),
        res=res_ or res("250m", "512Mi", "2", "2Gi"), sub=sub or name, auth=auth,
    )


def catalog():
    apps = []
    on = enabled

    # ---- identity ---------------------------------------------------------
    if on("authentik"):
        a_img = image("authentik", "ghcr.io/goauthentik/server:2025.4.1")
        a_env = [
            e("TZ", C["timezone"]),
            e("AUTHENTIK_LOG_LEVEL", "info"),
            se("AUTHENTIK_SECRET_KEY"),
            e("AUTHENTIK_REDIS__HOST", "valkey"),
            e("AUTHENTIK_POSTGRESQL__HOST", PG_RW),
            e("AUTHENTIK_POSTGRESQL__NAME", "authentik"),
            e("AUTHENTIK_POSTGRESQL__USER", "authentik"),
            {"name": "AUTHENTIK_POSTGRESQL__PASSWORD",
             "valueFrom": {"secretKeyRef": {"name": "pg-authentik", "key": "password"}}},
            e("AUTHENTIK_ERROR_REPORTING__ENABLED", "false"),
            se("AUTHENTIK_EMAIL__HOST", "EMAIL_SERVER_HOST", optional=True),
            se("AUTHENTIK_EMAIL__PORT", "EMAIL_SERVER_PORT", optional=True),
            se("AUTHENTIK_EMAIL__USERNAME", "EMAIL_ADDRESS", optional=True),
            se("AUTHENTIK_EMAIL__PASSWORD", "EMAIL_PASSWORD", optional=True),
            se("AUTHENTIK_EMAIL__FROM", "EMAIL_SENDER", optional=True),
        ]
        sc = {"runAsUser": C["puid"], "runAsGroup": C["pgid"], "fsGroup": C["pgid"], "runAsNonRoot": True}
        shared = [("media", "authentik-media", "/media")]
        apps.append(App(
            "authentik", a_img, 9000, replicas=3, args=["server"],
            env=a_env, probe=("http", "/-/health/ready/", "/-/health/live/"),
            res=res("500m", "1Gi", "2", "2Gi"), sub="auth", auth=False, prio="mediastack-critical",
            shared_claims=shared, pod_sc=sc, service_port_name="http",
            extra_ports=[{"name": "https", "containerPort": 9443}],
        ))
        apps.append(App(
            "authentik-worker", a_img, None, replicas=2, args=["worker"],
            env=a_env, probe=("exec", ["ak", "healthcheck"]),
            res=res("250m", "512Mi", "1", "1Gi"), prio="mediastack-critical",
            shared_claims=shared, pod_sc=sc,
        ))

    # ---- media servers ----------------------------------------------------
    if on("jellyfin"):
        gpu = C.get("jellyfinGpu", "none")
        kw = {}
        mounts, vols, cenv = [], [], []
        r = res("2", "4Gi", "8", "8Gi")
        if gpu == "intel":
            vols = [{"name": "dri", "hostPath": {"path": "/dev/dri"}}]
            mounts = [{"name": "dri", "mountPath": "/dev/dri"}]
            kw["pod_sc"] = {"supplementalGroups": [44, 105]}  # video, render - adjust to your host
            kw["container_extra"] = {"securityContext": {"privileged": True}}
            kw["node_selector"] = {"mediastack/gpu": "true"}
        elif gpu == "nvidia":
            r["limits"]["nvidia.com/gpu"] = 1
            cenv = [e("NVIDIA_DRIVER_CAPABILITIES", "all"), e("NVIDIA_VISIBLE_DEVICES", "all")]
            kw["pod_extra"] = {"runtimeClassName": "nvidia"}
            kw["node_selector"] = {"mediastack/gpu": "true"}
        apps.append(App(
            "jellyfin", image("jellyfin", "lscr.io/linuxserver/jellyfin:latest"), 8096,
            config="50Gi", media="/data/media", media_subpath="media", media_ro=True,
            env=lsio_env() + cenv + [e("JELLYFIN_PublishedServerUrl", f"https://jellyfin.{DOMAIN}")],
            probe=("http", "/health"), res=r, sub="jellyfin", auth=False, prio="mediastack-high",
            # transcodes/cache are throwaway: keep them off the replicated volume
            empty_dirs=[("cache", "/config/cache", "20Gi")],
            extra_volumes=vols, extra_mounts=mounts, **kw,
        ))
    if on("plex"):
        apps.append(App(
            "plex", image("plex", "lscr.io/linuxserver/plex:latest"), 32400,
            config="30Gi", media="/data/media", media_subpath="media", media_ro=True,
            env=lsio_env() + [e("VERSION", "docker"), se("PLEX_CLAIM", optional=True),
                              e("ADVERTISE_IP", f"https://plex.{DOMAIN}:443/")],
            probe=("tcp", None), res=res("2", "4Gi", "8", "8Gi"), sub="plex", auth=False, prio="mediastack-high",
            empty_dirs=[("transcode", "/transcode", "20Gi")],
        ))
    if on("seerr"):
        apps.append(App(
            "seerr", image("seerr", "ghcr.io/seerr-team/seerr:latest"), 5055,
            config="5Gi", config_path="/app/config", env=[e("TZ", C["timezone"]), e("LOG_LEVEL", "info")],
            probe=("http", "/api/v1/status"), res=res("250m", "512Mi", "2", "1Gi"),
            sub="seerr", auth=False, prio="mediastack-high",
        ))

    # ---- *arr -------------------------------------------------------------
    if on("sonarr"):
        apps.append(arr("sonarr", "lscr.io/linuxserver/sonarr:latest", 8989, "5Gi", "SONARR__AUTH__APIKEY", "SONARR_API_TOKEN"))
    if on("radarr"):
        apps.append(arr("radarr", "lscr.io/linuxserver/radarr:latest", 7878, "5Gi", "RADARR__AUTH__APIKEY", "RADARR_API_TOKEN"))
    if on("lidarr"):
        apps.append(arr("lidarr", "lscr.io/linuxserver/lidarr:latest", 8686, "10Gi", "LIDARR__AUTH__APIKEY", "LIDARR_API_TOKEN"))
    if on("readarr"):
        apps.append(arr("readarr", "lscr.io/linuxserver/readarr:0.4.18-develop", 8787, "5Gi", "READARR__AUTH__APIKEY", "READARR_API_TOKEN"))
    if on("whisparr"):
        apps.append(arr("whisparr", "ghcr.io/hotio/whisparr:nightly", 6969, "5Gi", "WHISPARR__AUTH__APIKEY", "WHISPARR_API_TOKEN"))
    if on("prowlarr"):
        a = arr("prowlarr", "lscr.io/linuxserver/prowlarr:develop", 9696, "2Gi", res_=res("100m", "256Mi", "1", "1Gi"))
        a.media = None  # indexer manager needs no library access
        apps.append(a)
    if on("bazarr"):
        apps.append(App(
            "bazarr", image("bazarr", "lscr.io/linuxserver/bazarr:latest"), 6767, config="2Gi", media="/data",
            env=lsio_env(), probe=("tcp", None), res=res("100m", "256Mi", "1", "1Gi"), sub="bazarr", auth=True))
    if on("mylar"):
        apps.append(App(
            "mylar", image("mylar", "lscr.io/linuxserver/mylar3:latest"), 8090, config="5Gi", media="/data",
            env=lsio_env(), probe=("tcp", None), res=res("100m", "256Mi", "1", "1Gi"), sub="mylar", auth=True))

    # ---- downloaders ------------------------------------------------------
    if on("qbittorrent"):
        subnets = f"{C['podCIDR']},{C['serviceCIDR']}"
        v = C["vpn"]
        gl_env = [
            e("VPN_SERVICE_PROVIDER", v["provider"]), e("VPN_TYPE", v["type"]), e("TZ", C["timezone"]),
            e("SERVER_REGIONS", v.get("regions", "")),
            se("OPENVPN_USER", "VPN_USERNAME", optional=True), se("OPENVPN_PASSWORD", "VPN_PASSWORD", optional=True),
            se("WIREGUARD_PRIVATE_KEY", optional=True), se("WIREGUARD_ADDRESSES", optional=True),
            e("FIREWALL_OUTBOUND_SUBNETS", subnets),  # lets Sonarr/Radarr/Traefik reach the web UI
            e("FIREWALL_INPUT_PORTS", "8200"),
        ]
        # Native sidecar (k8s >= 1.29): starts, and must be healthy, BEFORE qbittorrent starts -> no leak window.
        gluetun = {
            "name": "gluetun", "image": image("gluetun", "qmcgaw/gluetun:latest"), "imagePullPolicy": C["imagePullPolicy"],
            "restartPolicy": "Always",
            "securityContext": {"privileged": True},  # needs NET_ADMIN + /dev/net/tun
            "env": gl_env,
            "resources": res("100m", "128Mi", "500m", "256Mi"),
            "startupProbe": {"exec": {"command": ["/gluetun-entrypoint", "healthcheck"]},
                             "periodSeconds": 5, "failureThreshold": 60},
            "volumeMounts": [{"name": "tun", "mountPath": "/dev/net/tun"},
                             {"name": "gluetun-data", "mountPath": "/gluetun"}],
        }
        apps.append(App(
            "qbittorrent", image("qbittorrent", "lscr.io/linuxserver/qbittorrent:latest"), 8200,
            config="5Gi", media="/data", env=lsio_env() + [e("WEBUI_PORT", "8200")],
            probe=("tcp", None), res=res("500m", "1Gi", "4", "4Gi"), sub="qbittorrent", auth=True,
            init_containers=[gluetun],
            extra_volumes=[{"name": "tun", "hostPath": {"path": "/dev/net/tun", "type": "CharDevice"}},
                           {"name": "gluetun-data", "emptyDir": {}}],
        ))
    if on("sabnzbd"):
        apps.append(App(
            "sabnzbd", image("sabnzbd", "lscr.io/linuxserver/sabnzbd:latest"), 8080, config="5Gi", media="/data",
            env=lsio_env(), probe=("tcp", None), res=res("250m", "512Mi", "4", "2Gi"), sub="sabnzbd", auth=True))
    if on("flaresolverr"):
        apps.append(App(
            "flaresolverr", image("flaresolverr", "ghcr.io/flaresolverr/flaresolverr:latest"), 8191, replicas=2,
            env=[e("TZ", C["timezone"]), e("LOG_LEVEL", "info")], probe=("http", "/health"),
            res=res("250m", "512Mi", "2", "2Gi")))
    if on("unpackerr"):
        env = [e("UMASK", C["umask"]), e("TZ", C["timezone"]), e("UN_WEBSERVER_METRICS", "true"),
               e("UN_WEBSERVER_LISTEN_ADDR", "0.0.0.0:5656"), e("UN_INTERVAL", "2m"), e("UN_START_DELAY", "1m"),
               e("UN_RETRY_DELAY", "5m"), e("UN_MAX_RETRIES", "3"), e("UN_PARALLEL", "1"),
               e("UN_FILE_MODE", "0644"), e("UN_DIR_MODE", "2755")]
        targets = [  # app, port, [paths]
            ("sonarr", 8989, ["/data/torrents/anime", "/data/torrents/tv"]),
            ("radarr", 7878, ["/data/torrents/movies"]),
            ("lidarr", 8686, ["/data/torrents/music"]),
            ("readarr", 8787, ["/data/torrents/books"]),
            ("whisparr", 6969, ["/data/torrents/xxx"]),
            ("mylar", 8090, ["/data/torrents/comics"]),
        ]
        for name, port, paths in targets:
            if not on(name):
                continue
            u = name.upper()
            env += [e(f"UN_{u}_0_URL", f"http://{name}:{port}"), se(f"UN_{u}_0_API_KEY", f"{u}_API_TOKEN", optional=True)]
            env += [e(f"UN_{u}_0_PATHS_{i}", p) for i, p in enumerate(paths)]
            env += [e(f"UN_{u}_0_PROTOCOLS", "torrent"), e(f"UN_{u}_0_TIMEOUT", "10s"),
                    e(f"UN_{u}_0_DELETE_DELAY", "5m"), e(f"UN_{u}_0_DELETE_ORIG", "false")]
        apps.append(App(
            "unpackerr", image("unpackerr", "golift/unpackerr:latest"), 5656, media="/data", env=env,
            probe=("tcp", None), res=res("50m", "64Mi", "1", "512Mi"), service_port_name="metrics",
            pod_sc={"runAsUser": C["puid"], "runAsGroup": C["pgid"]}))  # singleton: two copies would double-extract

    if on("tdarr"):
        apps.append(App(
            "tdarr", image("tdarr", "ghcr.io/haveagitgat/tdarr:latest"), 8265, config="10Gi",
            config_mounts=[("server", "/app/server"), ("configs", "/app/configs"), ("logs", "/app/logs")],
            media="/data", media_subpath="media",
            env=lsio_env() + [e("serverIP", "0.0.0.0"), e("serverPort", "8266"), e("webUIPort", "8265"),
                              e("internalNode", "false")],
            extra_ports=[{"name": "server", "containerPort": 8266}], probe=("tcp", None),
            res=res("500m", "1Gi", "2", "2Gi"), sub="tdarr", auth=True))
        apps.append(App(
            "tdarr-node", image("tdarr-node", "ghcr.io/haveagitgat/tdarr_node:latest"), None, replicas=2,
            media="/data", media_subpath="media",
            env=lsio_env() + [e("nodeID", "$(POD_NAME)"), e("serverIP", "tdarr"), e("serverPort", "8266")],
            empty_dirs=[("temp", "/temp", "50Gi"), ("configs", "/app/configs", None), ("logs", "/app/logs", None)],
            res=res("1", "1Gi", "8", "8Gi")))
        # nodeID from the pod name so replicas register as distinct workers
        apps[-1].env.insert(0, {"name": "POD_NAME", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}})

    if on("homepage"):
        apps.append(App(
            "homepage", image("homepage", "ghcr.io/gethomepage/homepage:latest"), 3000, replicas=2,
            env=[e("TZ", C["timezone"]), e("HOMEPAGE_ALLOWED_HOSTS", f"home.{DOMAIN}")],
            probe=("tcp", None), res=res("50m", "128Mi", "500m", "512Mi"), sub="home", auth=True,
            extra_volumes=[{"name": "hp-config", "configMap": {"name": "homepage-config"}}],
            extra_mounts=[{"name": "hp-config", "mountPath": "/app/config"}],
            empty_dirs=[("hp-logs", "/app/config/logs", None)]))
    return apps


# --------------------------------------------------------------------------- one-off objects
def namespace_and_priority():
    objs = [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {
            "name": NS, "labels": {
                # gluetun (NET_ADMIN, /dev/net/tun) and linuxserver images (start as root) need 'privileged'
                "pod-security.kubernetes.io/enforce": "privileged", "pod-security.kubernetes.io/warn": "baseline"}}},
    ]
    for n, v, d in [("mediastack-critical", 1000000, "identity, ingress, database"),
                    ("mediastack-high", 100000, "user-facing: media servers, requests"),
                    ("mediastack-standard", 1000, "automation and admin tools")]:
        objs.append({"apiVersion": "scheduling.k8s.io/v1", "kind": "PriorityClass", "metadata": {"name": n},
                     "value": v, "globalDefault": False, "description": d})
    return objs


def media_storage():
    m = ST["media"]
    if m["type"] == "existingClaim":
        # Thin alias is impossible for PVCs; apps reference claim "media", so the existing claim must be named "media".
        return []
    pv = {"apiVersion": "v1", "kind": "PersistentVolume", "metadata": {"name": "mediastack-media"},
          "spec": {"capacity": {"storage": m["size"]}, "accessModes": ["ReadWriteMany"],
                   "persistentVolumeReclaimPolicy": "Retain", "storageClassName": "",
                   "mountOptions": ["nfsvers=4.1", "hard", "noatime"],
                   "nfs": {"server": m["server"], "path": m["path"]},
                   "claimRef": {"namespace": NS, "name": "media"}}}
    pvc = {"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": meta("media"),
           "spec": {"accessModes": ["ReadWriteMany"], "storageClassName": "", "volumeName": "mediastack-media",
                    "resources": {"requests": {"storage": m["size"]}}}}
    return [pv, pvc]


def authentik_media_pvc():
    if not enabled("authentik"):
        return []
    return [{"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": meta("authentik-media"),
             "spec": {"accessModes": ["ReadWriteMany"], "storageClassName": ST["rwxClass"],
                      "resources": {"requests": {"storage": "2Gi"}}}}]


def postgres():
    p = C["postgres"]
    cluster = {
        "apiVersion": "postgresql.cnpg.io/v1", "kind": "Cluster", "metadata": meta("mediastack-pg"),
        "spec": {
            "instances": p["instances"],
            "imageName": "ghcr.io/cloudnative-pg/postgresql:17",
            "priorityClassName": "mediastack-critical",
            "primaryUpdateStrategy": "unsupervised",
            "enableSuperuserAccess": False,
            "startDelay": 120, "stopDelay": 60, "switchoverDelay": 60,
            "failoverDelay": 0,
            "postgresql": {
                # one synchronous standby => no data loss on failover, but writes keep flowing if both standbys are gone
                "synchronous": {"method": "any", "number": 1, "dataDurability": "preferred"},
                "parameters": {"max_connections": "200", "shared_buffers": "512MB", "effective_cache_size": "1536MB",
                               "wal_compression": "on", "log_min_duration_statement": "1000"},
            },
            "bootstrap": {"initdb": {"database": "authentik", "owner": "authentik",
                                     "secret": {"name": "pg-authentik"}}},
            "managed": {"roles": [{"name": "grafana", "ensure": "present", "login": True,
                                   "passwordSecret": {"name": "pg-grafana"}}]},
            "storage": {"size": p["storage"], "storageClass": ST["dbClass"]},
            "resources": res("500m", "1Gi", "2", "2Gi"),
            # never two instances on one node
            "affinity": {"enablePodAntiAffinity": True, "topologyKey": "kubernetes.io/hostname",
                         "podAntiAffinityType": "required"},
            "topologySpreadConstraints": [],
            "monitoring": {"enablePodMonitor": True},
            "nodeMaintenanceWindow": {"inProgress": False, "reusePVC": True},
        },
    }
    del cluster["spec"]["topologySpreadConstraints"]
    objs = []
    if p["backup"]["enabled"]:
        cluster["spec"]["plugins"] = [{"name": "barman-cloud.cloudnative-pg.io", "isWALArchiver": True,
                                       "parameters": {"barmanObjectName": "mediastack-pg-s3"}}]
        objs.append({"apiVersion": "barmancloud.cnpg.io/v1", "kind": "ObjectStore", "metadata": meta("mediastack-pg-s3"),
                     "spec": {"retentionPolicy": "30d", "configuration": {
                         "destinationPath": p["backup"]["destinationPath"], "endpointURL": p["backup"]["endpointURL"],
                         "s3Credentials": {"accessKeyId": {"name": "pg-backup-s3", "key": "ACCESS_KEY_ID"},
                                           "secretAccessKey": {"name": "pg-backup-s3", "key": "ACCESS_SECRET_KEY"}},
                         "wal": {"compression": "gzip"}}}})
        objs.append({"apiVersion": "postgresql.cnpg.io/v1", "kind": "ScheduledBackup", "metadata": meta("mediastack-pg-daily"),
                     "spec": {"schedule": "0 0 2 * * *", "backupOwnerReference": "self", "method": "plugin",
                              "pluginConfiguration": {"name": "barman-cloud.cloudnative-pg.io"},
                              "cluster": {"name": "mediastack-pg"}}})
    objs.insert(0, cluster)
    objs.append({"apiVersion": "postgresql.cnpg.io/v1", "kind": "Database", "metadata": meta("grafana"),
                 "spec": {"name": "grafana", "owner": "grafana", "cluster": {"name": "mediastack-pg"}}})
    objs.append({"apiVersion": "policy/v1", "kind": "PodDisruptionBudget", "metadata": meta("mediastack-pg"),
                 "spec": {"maxUnavailable": 1,
                          "selector": {"matchLabels": {"cnpg.io/cluster": "mediastack-pg"}}}})
    return objs


def valkey():
    if not enabled("authentik"):
        return []
    lab = {"app.kubernetes.io/name": "valkey", "app.kubernetes.io/part-of": "mediastack"}
    sel = {"app.kubernetes.io/name": "valkey"}
    ss = {
        "apiVersion": "apps/v1", "kind": "StatefulSet", "metadata": meta("valkey", labels=lab),
        "spec": {
            "serviceName": "valkey", "replicas": 1, "selector": {"matchLabels": sel},
            "template": {"metadata": {"labels": lab}, "spec": {
                "priorityClassName": "mediastack-critical", "tolerations": FAST_TOLERATIONS,
                "securityContext": {"runAsUser": 999, "runAsGroup": 999, "fsGroup": 999},
                "containers": [{
                    "name": "valkey", "image": image("valkey", "valkey/valkey:8-alpine"),
                    "imagePullPolicy": C["imagePullPolicy"],
                    "args": ["--appendonly", "yes", "--save", ""],
                    "ports": [{"name": "redis", "containerPort": 6379}],
                    "resources": res("100m", "128Mi", "1", "512Mi"),
                    "readinessProbe": {"exec": {"command": ["valkey-cli", "ping"]}, "periodSeconds": 5},
                    "livenessProbe": {"exec": {"command": ["valkey-cli", "ping"]}, "periodSeconds": 10, "failureThreshold": 6},
                    "volumeMounts": [{"name": "data", "mountPath": "/data"}]}]}},
            "volumeClaimTemplates": [{"metadata": {"name": "data"}, "spec": {
                "accessModes": ["ReadWriteOnce"], "storageClassName": ST["configClass"],
                "resources": {"requests": {"storage": "2Gi"}}}}],
        }}
    svc = {"apiVersion": "v1", "kind": "Service", "metadata": meta("valkey", labels=lab),
           "spec": {"selector": sel, "ports": [{"name": "redis", "port": 6379, "targetPort": "redis"}]}}
    return [ss, svc]


def traefik_config():
    objs = []
    objs.append({"apiVersion": "traefik.io/v1alpha1", "kind": "TLSOption", "metadata": meta("modern"),
                 "spec": {"minVersion": "VersionTLS12", "sniStrict": True,
                          "curvePreferences": ["CurveP521", "CurveP384"],
                          "cipherSuites": [
                              "TLS_AES_256_GCM_SHA384", "TLS_CHACHA20_POLY1305_SHA256", "TLS_AES_128_GCM_SHA256",
                              "TLS_ECDHE_ECDSA_WITH_AES_256_GCM_SHA384", "TLS_ECDHE_RSA_WITH_AES_256_GCM_SHA384",
                              "TLS_ECDHE_ECDSA_WITH_CHACHA20_POLY1305_SHA256", "TLS_ECDHE_RSA_WITH_CHACHA20_POLY1305_SHA256",
                              "TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256", "TLS_ECDHE_RSA_WITH_AES_128_GCM_SHA256"]}})
    objs.append({"apiVersion": "traefik.io/v1alpha1", "kind": "Middleware", "metadata": meta("security-headers"),
                 "spec": {"headers": {
                     "accessControlAllowCredentials": True, "accessControlAllowHeaders": ["*"],
                     "accessControlAllowMethods": ["GET", "OPTIONS", "PUT"],
                     "accessControlAllowOriginList": [f"https://{DOMAIN}", f"https://*.{DOMAIN}"],
                     "accessControlMaxAge": 100, "addVaryHeader": True, "browserXssFilter": True,
                     "stsSeconds": 63072000, "stsIncludeSubdomains": True, "stsPreload": True, "forceSTSHeader": True,
                     "frameDeny": True, "customFrameOptionsValue": "SAMEORIGIN", "contentTypeNosniff": True,
                     "referrerPolicy": "strict-origin-when-cross-origin",
                     "permissionsPolicy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()"}}})
    if enabled("authentik"):
        objs.append({"apiVersion": "traefik.io/v1alpha1", "kind": "Middleware", "metadata": meta("authentik-forwardauth"),
                     "spec": {"forwardAuth": {
                         "address": f"http://authentik.{NS}.svc:9000/outpost.goauthentik.io/auth/traefik",
                         "trustForwardHeader": True,
                         "authResponseHeaders": [
                             "X-authentik-username", "X-authentik-groups", "X-authentik-email", "X-authentik-name",
                             "X-authentik-uid", "X-authentik-jwt", "X-authentik-meta-jwks", "X-authentik-meta-outpost",
                             "X-authentik-meta-provider", "X-authentik-meta-app", "X-authentik-meta-version"]}}})
    return objs


def homepage_config(apps):
    if not enabled("homepage"):
        return []
    groups = {
        "Media": [("jellyfin", "Jellyfin", "Watch"), ("plex", "Plex", "Watch"), ("seerr", "Seerr", "Request movies and shows")],
        "Library managers": [("sonarr", "Sonarr", "TV"), ("radarr", "Radarr", "Movies"), ("lidarr", "Lidarr", "Music"),
                             ("readarr", "Readarr", "Books"), ("whisparr", "Whisparr", ""), ("mylar", "Mylar", "Comics"),
                             ("bazarr", "Bazarr", "Subtitles"), ("prowlarr", "Prowlarr", "Indexers")],
        "Downloads": [("qbittorrent", "qBittorrent", "Torrents (via VPN)"), ("sabnzbd", "SABnzbd", "Usenet"),
                      ("tdarr", "Tdarr", "Transcoding")],
        "Admin": [("authentik", "Authentik", "Identity / SSO")],
    }
    sub = {a.name: a.sub for a in apps if a.sub}
    services = []
    for g, items in groups.items():
        entries = [{n: {"href": f"https://{sub[k]}.{DOMAIN}", "description": d}} for k, n, d in items if k in sub]
        if entries:
            services.append({g: entries})
    cm = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": meta("homepage-config"),
          "data": {"services.yaml": yaml.safe_dump(services, sort_keys=False),
                   "settings.yaml": yaml.safe_dump({"title": "MediaStack", "theme": "dark", "color": "slate"}),
                   "bookmarks.yaml": "[]\n", "widgets.yaml": "[]\n", "docker.yaml": "{}\n", "kubernetes.yaml": "{}\n"}}
    return [cm]


def network_policy():
    def ns_sel(n):
        return {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": n}}}
    return [{"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy", "metadata": meta("ingress-allowlist"),
             "spec": {"podSelector": {}, "policyTypes": ["Ingress"],
                      "ingress": [{"from": [{"podSelector": {}}, ns_sel("traefik"), ns_sel("monitoring"),
                                            ns_sel("cnpg-system")]}]}}]


def monitoring_rules():
    def rule(alert, expr, for_, sev, summary):
        return {"alert": alert, "expr": expr, "for": for_, "labels": {"severity": sev},
                "annotations": {"summary": summary}}
    rules = [
        rule("MediaStackAppDown", f'kube_deployment_status_replicas_available{{namespace="{NS}"}} == 0', "2m", "critical",
             "{{ $labels.deployment }} has no available replicas"),
        rule("MediaStackPodCrashLooping", f'increase(kube_pod_container_status_restarts_total{{namespace="{NS}"}}[15m]) > 3',
             "5m", "warning", "{{ $labels.pod }} is restarting repeatedly"),
        rule("MediaStackVolumeNearlyFull",
             f'kubelet_volume_stats_available_bytes{{namespace="{NS}"}} / kubelet_volume_stats_capacity_bytes{{namespace="{NS}"}} < 0.15',
             "10m", "warning", "PVC {{ $labels.persistentvolumeclaim }} is over 85% full"),
        rule("PostgresReplicaMissing", f'count(cnpg_collector_up{{namespace="{NS}"}} == 1) < {C["postgres"]["instances"]}',
             "5m", "critical", "Postgres has fewer healthy instances than configured: failover capacity is reduced"),
        rule("PostgresReplicationLag", f'max(cnpg_pg_replication_lag{{namespace="{NS}"}}) > 30', "5m", "warning",
             "Postgres replica is more than 30s behind"),
        rule("LonghornVolumeDegraded", "longhorn_volume_robustness >= 2", "10m", "warning",
             "Longhorn volume {{ $labels.volume }} has lost a replica (2=degraded, 3=faulted)"),
        rule("CertificateExpiringSoon", "certmanager_certificate_expiration_timestamp_seconds - time() < 14 * 24 * 3600",
             "1h", "warning", "Certificate {{ $labels.name }} expires in under 14 days"),
        rule("TraefikHigh5xxRate",
             'sum(rate(traefik_service_requests_total{code=~"5.."}[5m])) / sum(rate(traefik_service_requests_total[5m])) > 0.05',
             "10m", "warning", "More than 5% of proxied requests are failing"),
    ]
    return [{"apiVersion": "monitoring.coreos.com/v1", "kind": "PrometheusRule", "metadata": meta("mediastack-ha"),
             "spec": {"groups": [{"name": "mediastack.availability", "rules": rules}]}}]


# --------------------------------------------------------------------------- platform (rendered)
def platform():
    out = {}
    out["00-namespaces.yaml"] = dump([
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "traefik"}},
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "monitoring", "labels": {
            "pod-security.kubernetes.io/enforce": "privileged"}}},  # node-exporter needs host access
    ])
    out["10-metallb.yaml"] = dump([
        {"apiVersion": "metallb.io/v1beta1", "kind": "IPAddressPool", "metadata": meta("mediastack", "metallb-system"),
         "spec": {"addresses": [C["metallbPool"]], "autoAssign": False}},
        {"apiVersion": "metallb.io/v1beta1", "kind": "L2Advertisement", "metadata": meta("mediastack", "metallb-system"),
         "spec": {"ipAddressPools": ["mediastack"]}},
    ])
    out["20-storage.yaml"] = dump([
        {"apiVersion": "storage.k8s.io/v1", "kind": "StorageClass", "metadata": {"name": ST["configClass"]},
         "provisioner": "driver.longhorn.io", "allowVolumeExpansion": True, "reclaimPolicy": "Retain",
         "volumeBindingMode": "Immediate",
         "parameters": {"numberOfReplicas": "3", "staleReplicaTimeout": "30", "dataLocality": "best-effort",
                        "fsType": "ext4", "recurringJobSelector": '[{"name":"snapshot-daily","isGroup":false},{"name":"backup-weekly","isGroup":false}]'}},
        {"apiVersion": "storage.k8s.io/v1", "kind": "StorageClass", "metadata": {"name": ST["rwxClass"]},
         "provisioner": "driver.longhorn.io", "allowVolumeExpansion": True, "reclaimPolicy": "Retain",
         "volumeBindingMode": "Immediate",
         "parameters": {"numberOfReplicas": "3", "staleReplicaTimeout": "30", "nfsOptions": "vers=4.1,noresvport,softerr,timeo=600,retrans=5"}},
        # Postgres already replicates at the app layer (3 instances): one local copy per instance, not 3x3.
        {"apiVersion": "storage.k8s.io/v1", "kind": "StorageClass", "metadata": {"name": ST["dbClass"]},
         "provisioner": "driver.longhorn.io", "allowVolumeExpansion": True, "reclaimPolicy": "Delete",
         "volumeBindingMode": "WaitForFirstConsumer",
         "parameters": {"numberOfReplicas": "1", "dataLocality": "strict-local", "fsType": "ext4", "staleReplicaTimeout": "30"}},
        {"apiVersion": "longhorn.io/v1beta2", "kind": "RecurringJob", "metadata": meta("snapshot-daily", "longhorn-system"),
         "spec": {"cron": "0 3 * * *", "task": "snapshot", "retain": 7, "concurrency": 2, "groups": [], "labels": {}}},
        {"apiVersion": "longhorn.io/v1beta2", "kind": "RecurringJob", "metadata": meta("backup-weekly", "longhorn-system"),
         "spec": {"cron": "0 4 * * 0", "task": "backup", "retain": 4, "concurrency": 1, "groups": [], "labels": {}}},
    ])
    out["30-cert-manager.yaml"] = dump([
        {"apiVersion": "cert-manager.io/v1", "kind": "ClusterIssuer", "metadata": {"name": "letsencrypt-prod"},
         "spec": {"acme": {"server": "https://acme-v02.api.letsencrypt.org/directory", "email": C["acmeEmail"],
                           "privateKeySecretRef": {"name": "letsencrypt-prod-account"},
                           "solvers": [{"dns01": {"cloudflare": {"apiTokenSecretRef": {
                               "name": "cloudflare-api-token", "key": "api-token"}}}}]}}},
        {"apiVersion": "cert-manager.io/v1", "kind": "Certificate", "metadata": meta("wildcard-tls", "traefik"),
         "spec": {"secretName": "wildcard-tls", "issuerRef": {"name": "letsencrypt-prod", "kind": "ClusterIssuer"},
                  "dnsNames": [DOMAIN, f"*.{DOMAIN}"], "privateKey": {"algorithm": "ECDSA", "size": 384}}},
        {"apiVersion": "traefik.io/v1alpha1", "kind": "TLSStore", "metadata": meta("default", "traefik"),
         "spec": {"defaultCertificate": {"secretName": "wildcard-tls"}}},
    ])
    gi_host = f"grafana.{DOMAIN}"
    out["40-kube-prometheus-stack.values.yaml"] = yaml.safe_dump({
        "fullnameOverride": "kps",
        "prometheus": {"prometheusSpec": {
            "replicas": 2, "retention": "15d", "retentionSize": "45GB",
            "ruleSelectorNilUsesHelmValues": False, "serviceMonitorSelectorNilUsesHelmValues": False,
            "podMonitorSelectorNilUsesHelmValues": False, "probeSelectorNilUsesHelmValues": False,
            "priorityClassName": "mediastack-critical",
            "podAntiAffinity": "hard",
            "resources": res("500m", "2Gi", "2", "4Gi"),
            "storageSpec": {"volumeClaimTemplate": {"spec": {
                "storageClassName": ST["configClass"], "accessModes": ["ReadWriteOnce"],
                "resources": {"requests": {"storage": "50Gi"}}}}}}},
        "alertmanager": {"alertmanagerSpec": {
            "replicas": 3, "podAntiAffinity": "hard", "priorityClassName": "mediastack-critical",
            "storage": {"volumeClaimTemplate": {"spec": {
                "storageClassName": ST["configClass"], "accessModes": ["ReadWriteOnce"],
                "resources": {"requests": {"storage": "2Gi"}}}}}}},
        "grafana": {
            "replicas": 2,
            "admin": {"existingSecret": "grafana-admin", "userKey": "admin-user", "passwordKey": "admin-password"},
            "persistence": {"enabled": False},  # state lives in Postgres, so replicas are interchangeable
            "envValueFrom": {"GF_DATABASE_PASSWORD": {"secretKeyRef": {"name": "pg-grafana", "key": "password"}}},
            "grafana.ini": {
                "server": {"root_url": f"https://{gi_host}"},
                "database": {"type": "postgres", "host": f"{PG_RW}:5432", "name": "grafana", "user": "grafana",
                             "password": "$__env{GF_DATABASE_PASSWORD}", "ssl_mode": "require"},
                "analytics": {"reporting_enabled": False, "check_for_updates": False}},
            "topologySpreadConstraints": [{"maxSkew": 1, "topologyKey": "kubernetes.io/hostname",
                                           "whenUnsatisfiable": "DoNotSchedule",
                                           "labelSelector": {"matchLabels": {"app.kubernetes.io/name": "grafana"}}}],
            "podDisruptionBudget": {"maxUnavailable": 1},
            "ingress": {"enabled": True, "ingressClassName": "traefik", "hosts": [gi_host],
                        "annotations": {"traefik.ingress.kubernetes.io/router.entrypoints": "websecure",
                                        "traefik.ingress.kubernetes.io/router.tls": "true",
                                        "traefik.ingress.kubernetes.io/router.tls.options": f"{NS}-modern@kubernetescrd",
                                        "traefik.ingress.kubernetes.io/router.middlewares": f"{NS}-security-headers@kubernetescrd"},
                        "tls": [{"hosts": [gi_host]}]}},
        "kubeEtcd": {"enabled": False}, "kubeControllerManager": {"enabled": False},
        "kubeScheduler": {"enabled": False}, "kubeProxy": {"enabled": False},  # k3s binds these to localhost
    }, sort_keys=False)
    return out


# --------------------------------------------------------------------------- main
def main():
    apps = catalog()
    outdir = ROOT / "manifests"
    if outdir.exists():
        shutil.rmtree(outdir)
    outdir.mkdir()
    files = {
        "00-namespace-priority.yaml": namespace_and_priority(),
        "10-storage.yaml": media_storage() + authentik_media_pvc(),
        "20-postgres.yaml": postgres(),
        "21-valkey.yaml": valkey(),
        "30-traefik-config.yaml": traefik_config(),
        "31-homepage-config.yaml": homepage_config(apps),
        "90-networkpolicy.yaml": network_policy(),
        "91-alerts.yaml": monitoring_rules(),
    }
    for a in apps:
        files[f"40-{a.name}.yaml"] = a.objects()
    names = []
    for fname, objs in sorted(files.items()):
        if not objs:
            continue
        (outdir / fname).write_text(dump(objs))
        names.append(fname)
    (outdir / "kustomization.yaml").write_text(dump({
        "apiVersion": "kustomize.config.k8s.io/v1beta1", "kind": "Kustomization", "resources": names}))

    pdir = ROOT / "platform" / "rendered"
    if pdir.exists():
        shutil.rmtree(pdir)
    pdir.mkdir(parents=True)
    for fname, text in platform().items():
        (pdir / fname).write_text(text)
    print(f"rendered {len(names)} manifest files for {len(apps)} workloads -> {outdir.relative_to(ROOT.parent)}")


if __name__ == "__main__":
    sys.exit(main())
