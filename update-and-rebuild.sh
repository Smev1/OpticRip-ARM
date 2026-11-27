#!/bin/bash
# Pull the latest commit and rebuild the container from this checkout.
#
#   ./update-and-rebuild.sh
#
# The image is built from the local files, so a rebuild alone keeps whatever
# commit this checkout is on: the pull comes first.
set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")"

echo "==> Pulling the latest commit"
git pull --ff-only

# The install docs run docker with sudo, so do the same unless this user can already reach the daemon
if docker info >/dev/null 2>&1; then
    DOCKER=(docker)
elif sudo docker info >/dev/null 2>&1; then
    DOCKER=(sudo docker)
else
    echo "Cannot reach the Docker daemon. Is it running?" >&2
    exit 1
fi

if ! "${DOCKER[@]}" compose version >/dev/null 2>&1; then
    echo "'docker compose' (Compose v2) is not available." >&2
    exit 1
fi

echo "==> Rebuilding the image and restarting the container"
"${DOCKER[@]}" compose up -d --build

echo "==> Up. Web UI: http://localhost:${ARM_PORT:-8080}/"
"${DOCKER[@]}" compose ps
