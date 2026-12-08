#!/usr/bin/env bash
# Bootstraps the whole platform on an existing HA Kubernetes cluster (k8s >= 1.29), then the apps.
# Usage: ./install.sh            (run from kubernetes/platform; needs kubectl, helm, python3 + PyYAML)
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT=$(cd .. && pwd)
cfg() { python3 -c "import yaml,sys;print(yaml.safe_load(open('$ROOT/config.yaml'))$1)"; }
LB_IP=$(cfg "['loadBalancerIP']")

python3 "$ROOT/tools/gen.py"

helm repo add metallb https://metallb.github.io/metallb
helm repo add jetstack https://charts.jetstack.io
helm repo add traefik https://traefik.github.io/charts
helm repo add longhorn https://charts.longhorn.io
helm repo add cnpg https://cloudnative-pg.github.io/charts
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo update

echo "== namespaces + priority classes"
kubectl apply -f rendered/00-namespaces.yaml
kubectl apply -f "$ROOT/manifests/00-namespace-priority.yaml"

echo "== MetalLB (virtual IP $LB_IP)"
helm upgrade --install metallb metallb/metallb -n metallb-system --create-namespace -f helm/metallb.values.yaml --wait
kubectl apply -f rendered/10-metallb.yaml

echo "== Longhorn (replicated block storage)"
helm upgrade --install longhorn longhorn/longhorn -n longhorn-system --create-namespace -f helm/longhorn.values.yaml --wait --timeout 15m
kubectl apply -f rendered/20-storage.yaml

echo "== secrets"
./scripts/create-secrets.sh

echo "== cert-manager (wildcard cert via Cloudflare DNS-01)"
helm upgrade --install cert-manager jetstack/cert-manager -n cert-manager --create-namespace -f helm/cert-manager.values.yaml --wait
echo "== CloudNativePG operator"
helm upgrade --install cnpg cnpg/cloudnative-pg -n cnpg-system --create-namespace -f helm/cnpg.values.yaml --wait

echo "== Traefik (3+ replicas)"
helm upgrade --install traefik traefik/traefik -n traefik -f helm/traefik.values.yaml \
  --set-string "service.annotations.metallb\.io/loadBalancerIPs=$LB_IP" --wait
kubectl apply -f rendered/30-cert-manager.yaml

echo "== kube-prometheus-stack (Grafana waits for Postgres; that is expected)"
helm upgrade --install kps prometheus-community/kube-prometheus-stack -n monitoring -f rendered/40-kube-prometheus-stack.values.yaml

echo "== MediaStack apps"
kubectl apply -k "$ROOT/manifests"

echo
echo "Done. Watch it come up:  kubectl -n mediastack get pods -w"
echo "Point *.$(cfg "['domain']") (or each app's name) at $LB_IP and forward 80/443 from your router."
