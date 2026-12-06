#!/usr/bin/env bash
# Deploy MiniShop to the Kubernetes cluster kubectl is pointed at.
#
# Needs kubectl and envsubst (Cloud Shell has both; on a Mac: brew install gettext).
#
#   export REGISTRY=us-central1-docker.pkg.dev/PROJECT/minishop-repo
#   export DB_PASSWORD=... DB_ROOT_PASSWORD=... JWT_SECRET=... INTERNAL_KEY=...
#   export SECRET_KEY=... ADMIN_EMAIL=... ADMIN_PASSWORD=...
#   ./scripts/deploy.sh
#
# Optional: TAG (default v1), DB_USER (default shop), WITH_HPA=yes to also
# apply k8s/hpa.yaml, DRY_RUN=yes to only validate (kubectl --dry-run=client).
set -euo pipefail

cd "$(dirname "$0")/.."

: "${REGISTRY:?set REGISTRY, e.g. us-central1-docker.pkg.dev/PROJECT/minishop-repo}"
export REGISTRY
export TAG=${TAG:-v1}
DB_USER=${DB_USER:-shop}

missing=""
for v in DB_PASSWORD DB_ROOT_PASSWORD JWT_SECRET INTERNAL_KEY SECRET_KEY ADMIN_EMAIL ADMIN_PASSWORD; do
  [ -n "${!v:-}" ] || missing="$missing $v"
done
if [ -n "$missing" ]; then
  echo "Missing env vars:$missing" >&2
  exit 1
fi
command -v envsubst >/dev/null || { echo "envsubst not found (brew install gettext)" >&2; exit 1; }

DRY=""
if [ "${DRY_RUN:-no}" = yes ]; then
  DRY="--dry-run=client"
  echo "(dry run, nothing will be changed)"
fi

# Fill in only our own placeholders, so nothing else that happens to
# contain a $ gets touched.
render() {
  envsubst '${REGISTRY} ${TAG} ${NOTIFIER_PUBLIC_URL}' < "$1"
}

apply() {
  render "$1" | kubectl apply $DRY -f -
}

notifier_ip() {
  kubectl get svc notifier -o jsonpath='{.status.loadBalancer.ingress[0].ip}' 2>/dev/null || true
}

echo "==> secret"
# built from env vars and piped straight in, so it never sits in a file
kubectl create secret generic minishop-secret \
  --from-literal=DB_USER="$DB_USER" \
  --from-literal=DB_PASSWORD="$DB_PASSWORD" \
  --from-literal=DB_ROOT_PASSWORD="$DB_ROOT_PASSWORD" \
  --from-literal=JWT_SECRET="$JWT_SECRET" \
  --from-literal=INTERNAL_KEY="$INTERNAL_KEY" \
  --from-literal=SECRET_KEY="$SECRET_KEY" \
  --from-literal=ADMIN_EMAIL="$ADMIN_EMAIL" \
  --from-literal=ADMIN_PASSWORD="$ADMIN_PASSWORD" \
  --dry-run=client -o yaml | kubectl apply $DRY -f -

# On a re-deploy the notifier already has its public IP, so we can use it
# right away. On the first deploy it's empty and gets filled in below.
ip=""
if [ -z "$DRY" ]; then
  ip=$(notifier_ip)
fi
export NOTIFIER_PUBLIC_URL=${ip:+http://$ip}

echo "==> config, storage and infrastructure"
apply k8s/configmap.yaml
apply k8s/mariadb.yaml
apply k8s/redis.yaml
apply k8s/kafka.yaml

echo "==> app services"
for svc in auth catalog orders notifier web; do
  apply "k8s/$svc.yaml"
done

if [ "${WITH_HPA:-no}" = yes ]; then
  echo "==> autoscalers"
  apply k8s/hpa.yaml
fi

if [ -n "$DRY" ]; then
  echo "Dry run finished."
  exit 0
fi

if [ -z "$ip" ]; then
  echo "==> waiting for the notifier's external IP (can take a couple of minutes)"
  for i in $(seq 1 60); do
    ip=$(notifier_ip)
    [ -n "$ip" ] && break
    sleep 5
  done
  if [ -z "$ip" ]; then
    echo "Timed out. Re-run this script once 'kubectl get svc notifier' shows an EXTERNAL-IP." >&2
    exit 1
  fi
  # now that we know it, tell web where the browser should open the websocket
  export NOTIFIER_PUBLIC_URL="http://$ip"
  apply k8s/configmap.yaml
  kubectl rollout restart deployment/web
fi

echo
echo "Notifier: http://$ip"
echo "Pods can take a few minutes to all be Ready:  kubectl get pods -w"
echo "The web IP shows up under EXTERNAL-IP here:     kubectl get svc web"
