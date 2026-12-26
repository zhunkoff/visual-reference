#!/bin/sh
set -eu

cd "$(dirname "$0")/.."
image=$(cat build-env/image.lock)
if ! printf '%s\n' "$image" | grep -Eq '^ghcr\.io/zhunkoff/world-illustrated-build-env@sha256:[0-9a-f]{64}$' || \
    [ "$(printf '%s\n' "$image" | wc -l | tr -d ' ')" -ne 1 ]; then
    echo 'build-env/image.lock must contain the published GHCR image reference pinned by digest.' >&2
    exit 1
fi

./scripts/build-env-recipe.sh verify "$image"
docker build --platform linux/amd64 --build-arg "BUILD_ENV_IMAGE=$image" \
    --tag world-illustrated-build .
