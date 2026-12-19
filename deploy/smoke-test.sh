#!/bin/sh
# Runs the production stack from an already built image, with a local fake of
# S3, and sends one picture through it:
#
#   deploy/smoke-test.sh <image>
#
# CI runs this before publishing, so an image that cannot migrate the
# database, start, or finish a job is never available to deploy. It needs
# ports 80 and 5000, and removes everything it started.
set -eu

if [ "$#" -ne 1 ]; then
    echo "usage: $0 <image>" >&2
    exit 2
fi
cd "$(dirname "$0")/.."

# Exported values win over any .env file. These work only in this stack.
export FORGEQUEUE_IMAGE="$1"
export FORGEQUEUE_DB_PASSWORD=smoke-test-only
export FORGEQUEUE_S3_BUCKET=forgequeue-media-local
export FORGEQUEUE_S3_REGION=us-east-2

compose() {
    docker compose -p forgequeue-smoke \
        -f compose.prod.yaml -f compose.s3-local.yaml "$@"
}

finish() {
    status=$?
    trap - EXIT
    if [ "$status" -ne 0 ]; then
        compose ps -a || true
        compose logs --tail 40 migrate create-bucket api worker || true
    fi
    compose down -v --remove-orphans >/dev/null 2>&1 || true
    exit "$status"
}
trap finish EXIT

# --no-build: test the image that was given, never a fresh one.
compose up -d --no-build --quiet-pull

# Through the published port, as a browser would reach it.
tries=0
until curl -fsS -m 3 http://localhost/health >/dev/null 2>&1; do
    tries=$((tries + 1))
    if [ "$tries" -ge 30 ]; then
        echo "the API did not become healthy" >&2
        exit 1
    fi
    sleep 2
done

# From inside the network, where the fake S3 host name resolves.
compose exec -T api python - < deploy/smoke_check.py
