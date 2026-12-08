# MediaStack on Kubernetes: high availability, sized for ~100 users

A Kubernetes port of the compose stack in this repo. Everything is driven by [`config.yaml`](config.yaml):
`make render` turns it into plain manifests (`manifests/`) and platform config (`platform/rendered/`).

## What "HA" means here, per component

Most of this stack (Sonarr, Radarr, Jellyfin, ...) keeps state in **SQLite and cannot run as two active copies**.
Pretending otherwise corrupts data. So there are two honest tiers:

| Tier | Components | Mechanism | Failure behaviour |
|---|---|---|---|
| **Active/active** | Traefik (3-6), Authentik server (3), Authentik worker (2), Homepage (2), FlareSolverr (2), Grafana (2), Prometheus (2), Alertmanager (3) | replicas spread across nodes, PDB `maxUnavailable: 1`, state in Postgres | No visible outage |
| **Replicated database** | PostgreSQL via CloudNativePG, 3 instances, 1 synchronous standby | automatic promotion, anti-affinity, one local volume per instance | ~10-30 s write pause |
| **Single active, fast failover** | Jellyfin, Plex, Seerr, Sonarr, Radarr, Lidarr, Prowlarr, Bazarr, qBittorrent, SABnzbd, Unpackerr, Valkey, Tdarr server | 1 replica, `Recreate`, config on 3-way replicated Longhorn volume, pods evicted from dead nodes after **30 s** (not 300 s), Longhorn force-detaches | ~1-3 min outage on node loss, no data loss |

For 100 users the tier that matters is **Jellyfin** (what users hit) and **Seerr/Authentik** (what they log in with).
Authentik and ingress are truly active/active; Jellyfin is fast-failover. If you need Jellyfin with *zero* downtime
you need a different design (e.g. several independent Jellyfin instances behind sticky routing, each with its own library DB).

Known single points that remain, on purpose or by necessity:
- **Valkey** (Authentik <= 2025.8 needs Redis; Authentik does not support Sentinel). It is a cache/queue: a restart is seconds, nothing durable is lost. Authentik 2025.10+ removed the Redis dependency, so upgrading removes this SPOF (verify in its release notes; the pinned version here matches `base-working-files/.env`).
- **The media library.** `storage.media` must itself be HA (CephFS/Rook, an HA NFS pair, GlusterFS...). A single NAS is a single point of failure no matter what Kubernetes does.
- **Your internet link / router / the MetalLB VIP's L2 segment.**

## Reference sizing (100 users)

Assumes ~25-30 concurrent streams, mostly direct play. Adjust `config.yaml` and the resource blocks in `tools/gen.py`.

| Role | Count | Spec |
|---|---|---|
| Control plane (etcd) | 3 | 2 vCPU / 4 GB / SSD |
| Workers | 3 (min) | 8 vCPU / 32 GB / NVMe for `/var/lib/longhorn` (>= 500 GB) |
| Transcode nodes | 2 of the workers | iGPU (Intel QuickSync) or NVIDIA, labelled `mediastack/gpu=true`: without a GPU, software transcoding of just 3-4 1080p streams saturates 8 cores |
| Network | | 2.5 GbE minimum, 10 GbE preferred: 30 streams x ~20 Mbit/s = 600 Mbit/s |

3 control-plane + 3 workers is the recommended layout; 3 combined nodes works but a node loss then costs both etcd quorum margin and workload capacity.
Requested (not limits): ~8 vCPU / ~17 GB for apps + Postgres, plus ~3-4 vCPU / ~8 GB for platform (Longhorn, Prometheus, Traefik); keep >= 1 node's worth of headroom so a failed node's pods can land elsewhere.

## Layout

```
config.yaml              your settings (domain, IPs, storage, VPN, which apps)
tools/gen.py             config -> manifests;  tools/lint.py = offline checks
manifests/               generated app manifests (kubectl apply -k manifests/)
platform/cluster/        k3s HA config (3 servers, embedded etcd) incl. faster failure detection
platform/helm/           values: MetalLB, Longhorn, cert-manager, CloudNativePG, Traefik
platform/rendered/       generated: MetalLB pool, StorageClasses, ClusterIssuer, wildcard cert, monitoring values
platform/scripts/        install.sh, create-secrets.sh
```

## Install

1. **Cluster**: 3 servers + workers with the files in `platform/cluster/` (k3s, k8s >= 1.29 for native sidecars). Put a VIP/LB in front of the 3 API servers (kube-vip, keepalived or an external LB) and use it in `tls-san`/`server:`.
   Nodes need `open-iscsi` and `nfs-common`; label GPU nodes `mediastack/gpu=true`.
2. Edit `config.yaml` (domain, `loadBalancerIP`, media NFS/CephFS, VPN, apps).
3. Export `CLOUDFLARE_DNS_API_TOKEN`, VPN credentials (see header of `create-secrets.sh`), then `make install`.
   It installs MetalLB -> Longhorn -> cert-manager -> CloudNativePG -> Traefik -> kube-prometheus-stack -> the apps, in that order.
4. DNS: point `*.example.com` at the VIP; forward 80/443 on your router to it.

## After install (things Kubernetes can't know)

- **Authentik**: create the proxy provider + embedded outpost for forward-auth (same as the compose setup). Admin UIs (`sonarr`, `radarr`, `qbittorrent`, `home`, ...) are already wired to the `authentik-forwardauth` middleware; Jellyfin/Plex/Seerr are not, because native apps can't follow an SSO redirect.
- **Wire apps together with Service names**, not `gluetun`: Sonarr -> `http://qbittorrent:8200`, Prowlarr -> `http://sonarr:8989`, Seerr -> `http://jellyfin:8096`, etc. API keys are pre-seeded from the `*_API_TOKEN` secret keys (`SONARR__AUTH__APIKEY`...).
- **SABnzbd**: add `sabnzbd.<domain>` to `host_whitelist` (Config -> Special) or it rejects proxied requests.
- **Jellyfin**: set the Traefik pod network (`10.42.0.0/16`) as a known proxy so client IPs are logged correctly.
- **Pin image tags** in `config.yaml: images` (compose used `:latest`; a node reschedule can otherwise pull a different version of a database-backed app).
- qBittorrent runs with a gluetun **native sidecar in the same pod**: qBittorrent can't start until the tunnel is healthy and has no route if it drops. gluetun needs `privileged` (hence the `mediastack` namespace enforces PSA `privileged`). Cluster DNS is not resolvable *from inside* that pod; other pods reach it fine.
- Optional Postgres backups to S3: `postgres.backup.enabled: true`, install the [barman-cloud plugin](https://cloudnative-pg.io/plugin-barman-cloud/), create secret `pg-backup-s3`. Longhorn off-cluster backups: set `backupTarget` in `platform/helm/longhorn.values.yaml`.

## Prove it works (do this before trusting it)

```bash
kubectl drain <node> --ignore-daemonsets --delete-emptydir-data   # graceful: Authentik/Traefik/Grafana stay up
# hard failure: power off or `ip link set <nic> down` on the node running Jellyfin, then:
kubectl -n mediastack get pods -o wide -w     # Jellyfin should be Running elsewhere in ~1-3 min
kubectl cnpg status mediastack-pg -n mediastack   # kill the primary pod: a standby is promoted in seconds
```
`91-alerts.yaml` alerts on missing Postgres instances, degraded Longhorn volumes, apps with zero replicas, cert expiry and 5xx rate.

## Not ported (and why)

CrowdSec bouncer (deploy the CrowdSec Helm chart and add its Traefik plugin if you want it), Headscale/Headplane/Tailscale (stateful singletons with no HA story; run them outside the cluster), DDNS-Updater (use your DNS provider/external-dns), Portainer, Chromium, Filebot, Guacamole, Heimdall/Homarr (Homepage is the one dashboard), Huntarr (deprecated), Gluetun for the other apps (only qBittorrent needs the tunnel here).

## Verification status

`make lint` passes (cross-references, selectors, PDBs, secrets, HA invariants), and all core Kubernetes objects validate
against the 1.31 API schema. **CRD-backed objects (Traefik, CloudNativePG, Longhorn, Prometheus) were not schema-checked and the
whole stack has not been deployed to a live cluster**; run `make check` with `kubeconform` and a staging install before production.
