#!/bin/sh
set -eu
cd "$(dirname "$0")"
registry=git.spammyhagar.com
image=$registry/caleb/replay
revision=$(git rev-parse HEAD)
test -z "$(git status --porcelain)" || { echo 'Use a clean checkout' >&2; exit 1; }

export DOCKER_CONFIG="$(mktemp -d)"
trap 'rm -rf "$DOCKER_CONFIG"' EXIT
docker build --pull --label "org.opencontainers.image.revision=$revision" \
  --label "org.opencontainers.image.source=https://$registry/caleb/replay" \
  -t "$image:$revision" .
docker run --rm --network none "$image:$revision" python -m unittest
docker run --rm --network none "$image:$revision" python smoke.py

: "${REGISTRY_TOKEN:?Set Forgejo Actions secret REGISTRY_TOKEN with write:package}"
printf '%s' "$REGISTRY_TOKEN" | docker login "$registry" --username caleb --password-stdin
unset REGISTRY_TOKEN
docker push "$image:$revision"
head=$(git ls-remote --exit-code origin refs/heads/main)
if [ "${head%%[[:space:]]*}" != "$revision" ]; then
  echo "main has advanced, leaving stable unchanged"
  exit 0
fi
docker tag "$image:$revision" "$image:stable"
docker push "$image:stable"
