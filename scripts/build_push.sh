#!/usr/bin/env bash
# Build the five MiniShop images for linux/amd64 (what GKE nodes run, even
# if you're on an Apple Silicon Mac) and push them to Artifact Registry.
#
# One-time setup (replace PROJECT with your GCP project id):
#   gcloud artifacts repositories create minishop-repo \
#       --repository-format=docker --location=us-central1
#   gcloud auth configure-docker us-central1-docker.pkg.dev
#
# Then:
#   export REGISTRY=us-central1-docker.pkg.dev/PROJECT/minishop-repo
#   ./scripts/build_push.sh
set -euo pipefail

: "${REGISTRY:?set REGISTRY, e.g. us-central1-docker.pkg.dev/PROJECT/minishop-repo}"
TAG=${TAG:-v1}

# build from the repo root so the Dockerfiles can COPY common/
cd "$(dirname "$0")/.."

for svc in auth catalog orders notifier web; do
  echo "==> $REGISTRY/$svc:$TAG"
  docker buildx build --platform linux/amd64 \
    -f "$svc/Dockerfile" \
    -t "$REGISTRY/$svc:$TAG" \
    --push .
done

echo "All images pushed with tag $TAG."
