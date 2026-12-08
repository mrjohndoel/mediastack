#!/usr/bin/env bash
# Creates every Secret the stack needs. Safe to re-run: existing secrets are never rotated or overwritten.
# Generated secrets are random; the ones that only you can know come from environment variables.
#
#   export CLOUDFLARE_DNS_API_TOKEN=...        # required: DNS-01 for the wildcard cert
#   export VPN_USERNAME=... VPN_PASSWORD=...   # openvpn, or
#   export WIREGUARD_PRIVATE_KEY=... WIREGUARD_ADDRESSES=...
#   export PLEX_CLAIM=claim-xxxx               # optional
#   export EMAIL_SERVER_HOST=... EMAIL_SERVER_PORT=... EMAIL_ADDRESS=... EMAIL_PASSWORD=... EMAIL_SENDER=...  # optional
#
# For GitOps, don't commit these: use SOPS / Sealed Secrets / External Secrets with the same names and keys.
set -euo pipefail
NS=mediastack
rand() { openssl rand -hex "${1:-32}"; }
exists() { kubectl -n "$1" get secret "$2" >/dev/null 2>&1; }

: "${CLOUDFLARE_DNS_API_TOKEN:?set CLOUDFLARE_DNS_API_TOKEN}"
kubectl get ns cert-manager >/dev/null 2>&1 || kubectl create ns cert-manager
for n in "$NS" monitoring; do kubectl get ns "$n" >/dev/null 2>&1 || kubectl create ns "$n"; done

if ! exists cert-manager cloudflare-api-token; then
  kubectl -n cert-manager create secret generic cloudflare-api-token --from-literal=api-token="$CLOUDFLARE_DNS_API_TOKEN"
fi

# --- Postgres roles (CloudNativePG wants kubernetes.io/basic-auth) ---------------------------------
for role in authentik grafana; do
  if ! exists "$NS" "pg-$role"; then
    pw=$(rand 24)
    kubectl -n "$NS" create secret generic "pg-$role" --type=kubernetes.io/basic-auth \
      --from-literal=username="$role" --from-literal=password="$pw"
    kubectl -n "$NS" label secret "pg-$role" cnpg.io/reload=true --overwrite
  fi
done
# Grafana (monitoring ns) needs the same password to reach the database.
if ! exists monitoring pg-grafana; then
  kubectl -n monitoring create secret generic pg-grafana \
    --from-literal=password="$(kubectl -n "$NS" get secret pg-grafana -o jsonpath='{.data.password}' | base64 -d)"
fi
if ! exists monitoring grafana-admin; then
  kubectl -n monitoring create secret generic grafana-admin \
    --from-literal=admin-user=admin --from-literal=admin-password="$(rand 16)"
  echo "Grafana admin password: kubectl -n monitoring get secret grafana-admin -o jsonpath='{.data.admin-password}' | base64 -d"
fi

# --- application secrets ------------------------------------------------------------------------
if ! exists "$NS" mediastack-secrets; then
  args=(
    --from-literal=AUTHENTIK_SECRET_KEY="$(rand 48)"
    --from-literal=SONARR_API_TOKEN="$(rand 16)"   --from-literal=RADARR_API_TOKEN="$(rand 16)"
    --from-literal=LIDARR_API_TOKEN="$(rand 16)"   --from-literal=READARR_API_TOKEN="$(rand 16)"
    --from-literal=WHISPARR_API_TOKEN="$(rand 16)" --from-literal=MYLAR_API_TOKEN="$(rand 16)"
  )
  for v in VPN_USERNAME VPN_PASSWORD WIREGUARD_PRIVATE_KEY WIREGUARD_ADDRESSES PLEX_CLAIM \
           EMAIL_SERVER_HOST EMAIL_SERVER_PORT EMAIL_ADDRESS EMAIL_PASSWORD EMAIL_SENDER; do
    [ -n "${!v:-}" ] && args+=(--from-literal="$v=${!v}")
  done
  kubectl -n "$NS" create secret generic mediastack-secrets "${args[@]}"
else
  echo "mediastack-secrets already exists - left untouched (edit it with kubectl to add VPN/email keys)"
fi
echo "secrets ready"
