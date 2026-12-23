#!/usr/bin/env bash
# Installs or upgrades Langfuse: dependencies, then migrations, then web and worker. Safe to re-run.
set -Eeuo pipefail
cd "$(dirname "$0")"
ns=langfuse
k(){ kubectl -n "$ns" "$@"; }
if grep -rqE 'example\.com.*CHANGE_ME|CHANGE_ME.*example\.com' k8s/ && [ "${ALLOW_EXAMPLE:-0}" != 1 ]; then
  echo "ERROR: replace the example.com values in k8s/ first" >&2; exit 1
fi
kubectl get crd clusters.postgresql.cnpg.io >/dev/null || { echo "ERROR: install the CloudNativePG operator first" >&2; exit 1; }
kubectl get namespace "$ns" >/dev/null 2>&1 || kubectl create namespace "$ns"
if ! k get secret langfuse-secrets >/dev/null 2>&1; then
  : "${LANGFUSE_PASSWORD:?set it to LANGFUSE_PASSWORD from the ClickHouse secrets.env}" "${S3_ACCESS_KEY_ID:?}" "${S3_SECRET_ACCESS_KEY:?}"
  # Through stdin, so that no value appears in the process list
  {
    echo "NEXTAUTH_SECRET=$(openssl rand -hex 32)"
    echo "SALT=$(openssl rand -hex 32)"
    echo "ENCRYPTION_KEY=$(openssl rand -hex 32)"
    echo "REDIS_AUTH=$(openssl rand -hex 24)"
    echo "CLICKHOUSE_PASSWORD=$LANGFUSE_PASSWORD"
    for p in EVENT MEDIA; do
      echo "LANGFUSE_S3_${p}_UPLOAD_ACCESS_KEY_ID=$S3_ACCESS_KEY_ID"
      echo "LANGFUSE_S3_${p}_UPLOAD_SECRET_ACCESS_KEY=$S3_SECRET_ACCESS_KEY"
    done
  } | k create secret generic langfuse-secrets --from-env-file=/dev/stdin
  echo "Created secret langfuse-secrets. BACK IT UP: without SALT and ENCRYPTION_KEY the database is unusable."
fi
echo "== Dependencies"
kubectl apply -k . -l stage=deps
k rollout status deployment/clickhouse-proxy statefulset/langfuse-redis --timeout=5m
k wait --for=condition=Ready cluster.postgresql.cnpg.io/langfuse-pg --timeout=10m
echo "== Migrations"
k delete job langfuse-migrate --ignore-not-found --wait
kubectl apply -k . -l stage=migrate
if ! k wait --for=condition=complete job/langfuse-migrate --timeout=30m; then
  k logs job/langfuse-migrate --tail=50; echo "ERROR: migration failed; the running version was not changed" >&2; exit 1
fi
echo "== Web and worker"
kubectl apply -k . -l stage=app
k rollout status deployment/langfuse-web deployment/langfuse-worker --timeout=10m
