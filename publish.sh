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
# Keep the private checkout URL out of public image labels and build metadata.
source_label=$SOURCE_URL
if [ -n "${DOCKERHUB_USERNAME:-}${DOCKERHUB_TOKEN:-}${DOCKERHUB_REPOSITORY:-}" ]; then
  source_label=${PUBLIC_SOURCE_URL:-}
  export BUILDX_GIT_INFO=false
fi
set -- docker build --pull --label "org.opencontainers.image.revision=$revision"
if [ -n "$source_label" ]; then
  set -- "$@" --label "org.opencontainers.image.source=$source_label"
fi
"$@" -t "$image:$revision" .
docker run --rm --network none "$image:$revision" python -m unittest
docker run --rm --network none "$image:$revision" python smoke.py

printf '%s' "$REGISTRY_TOKEN" | docker login "$registry" --username "$username" --password-stdin
unset REGISTRY_TOKEN
publish() {
  target=$1
  docker push "$target:$revision"
  head=$(git ls-remote --exit-code origin refs/heads/main)
  if [ "${head%%[[:space:]]*}" != "$revision" ]; then
    echo "main has advanced, leaving stable unchanged"
    return 0
  fi
  docker tag "$target:$revision" "$target:stable"
  docker push "$target:stable"
}

publish "$image"

if [ -z "${DOCKERHUB_USERNAME:-}${DOCKERHUB_TOKEN:-}${DOCKERHUB_REPOSITORY:-}" ]; then
  echo "Docker Hub publishing is not configured"
  exit 0
fi
: "${DOCKERHUB_USERNAME:?Set the Docker Hub username}"
: "${DOCKERHUB_TOKEN:?Set the Docker Hub write token}"
hub_repo=${DOCKERHUB_REPOSITORY:-$DOCKERHUB_USERNAME/replay}
printf '%s' "$hub_repo" | grep -Eq '^[a-z0-9][a-z0-9_-]*/[a-z0-9][a-z0-9._-]*$' || {
  echo "DOCKERHUB_REPOSITORY must be a lowercase namespace/name" >&2
  exit 1
}
hub_image="docker.io/$hub_repo"
printf '%s' "$DOCKERHUB_TOKEN" | docker login --username "$DOCKERHUB_USERNAME" --password-stdin
unset DOCKERHUB_TOKEN
docker tag "$image:$revision" "$hub_image:$revision"
publish "$hub_image"
