#!/bin/sh
set -eu
cd "$(dirname "$0")"
# SOURCE_URL is the public repository URL without a trailing .git.
: "${SOURCE_URL:?Set SOURCE_URL to the repository URL}"
: "${REGISTRY_TOKEN:?Set REGISTRY_TOKEN with package write access}"
source=${SOURCE_URL#*://}
registry=${REGISTRY:-${source%%/*}}
project=${REPOSITORY:-${source#*/}}
repository=${IMAGE_REPOSITORY:-$project}
username=${REGISTRY_USERNAME:-${project%%/*}}
image="$registry/$(printf '%s' "$repository" | tr '[:upper:]' '[:lower:]')"
revision=$(git rev-parse HEAD)
test -z "$(git status --porcelain)" || { echo 'Use a clean checkout' >&2; exit 1; }

export DOCKER_CONFIG="$(mktemp -d)"
trap 'rm -rf "$DOCKER_CONFIG"' EXIT
docker build --pull --label "org.opencontainers.image.revision=$revision" \
  --label "org.opencontainers.image.source=$SOURCE_URL" \
  -t "$image:$revision" .
docker run --rm --network none "$image:$revision" python -m unittest
docker run --rm --network none "$image:$revision" python smoke.py

printf '%s' "$REGISTRY_TOKEN" | docker login "$registry" --username "$username" --password-stdin
unset REGISTRY_TOKEN
docker push "$image:$revision"
head=$(git ls-remote --exit-code origin refs/heads/main)
if [ "${head%%[[:space:]]*}" != "$revision" ]; then
  echo "main has advanced, leaving stable unchanged"
  exit 0
fi
docker tag "$image:$revision" "$image:stable"
docker push "$image:stable"
