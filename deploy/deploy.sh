#!/bin/sh
# Switches the server to a published image, and back again if it is unhealthy:
#
#   deploy/deploy.sh <commit> <sha256:digest>
#
# Run it from the repository folder, with the commit already fetched and .env
# in place. It prints only its own short messages, because they end up in a
# public GitHub Actions log. Application logs go to .deploy.log instead.
#
# Exit status: 0 deployed
#              1 failed, and the previous version is running
#              2 wrong arguments or wrong folder
#              3 failed, and no healthy version is running
#
# A rollback restores the code and the image, not the database, so every
# migration must also work with the version before it.
set -eu
LC_ALL=C
export LC_ALL

name=${IMAGE_NAME:-ghcr.io/alexanderdeal/forgequeue}
export COMPOSE_FILE="${COMPOSE_FILE:-compose.prod.yaml}"
export FORGEQUEUE_IMAGE=

say() { echo "deploy: $*"; }
fail() { echo "deploy: $*" >&2; }

is_hex() { # <text> <length>
    case $1 in *[!0-9a-f]*) return 1 ;; esac
    [ "${#1}" -eq "$2" ]
}

# One line per container. It changes if any of them restarts.
containers() {
    for id in $(docker compose ps --all --quiet api worker); do
        docker inspect --format \
            '{{.Id}} {{.State.Running}} {{.RestartCount}} {{.State.StartedAt}}' "$id"
    done
}

healthy() {
    tries=0
    # Through the published port, as a browser would reach it. /ready also
    # checks that the API can reach PostgreSQL and Redis.
    until curl -fsS -m 5 http://localhost/ready >/dev/null 2>&1; do
        tries=$((tries + 1))
        [ "$tries" -lt 10 ] || return 1
        sleep 2
    done
    # Workers have no port to check, and Docker restarts one that crashes, so
    # it can look fine at any single moment. Look twice instead.
    before=$(containers)
    sleep 15
    [ -n "$before" ] && [ "$before" = "$(containers)" ] || return 1
    case $before in *" false "*) return 1 ;; esac
}

start_databases() {
    docker compose up --detach --no-build --wait --wait-timeout 60 \
        postgres redis >> .deploy.log 2>&1
}

# --no-deps keeps Compose from running the migration again as part of this.
start_application() {
    docker compose up --detach --no-build --no-deps api worker \
        >> .deploy.log 2>&1 &&
        # Only the API. Compose would wait minutes for a crashing worker,
        # which the check in healthy() notices in seconds.
        docker compose up --detach --no-build --no-deps --wait --wait-timeout 90 api \
            >> .deploy.log 2>&1 &&
        healthy
}

# The migration runs on its own, while the old version still serves. Compose
# would stop the old API first, so a slow migration would be downtime.
start_new() {
    start_databases &&
        docker compose run --rm -T --no-deps migrate >> .deploy.log 2>&1 &&
        start_application
}

# Leaves out the migration on purpose. The database may already be at a
# revision the old image has never heard of, which makes its migration fail.
start_previous() {
    start_databases && start_application
}

# Keep only the running image and the one to go back to. The disk is small.
remove_old_images() { # <image> <image>
    docker image ls --digests --format '{{.Repository}}@{{.Digest}}' "$name" |
        while read -r image; do
            case $image in "$1" | "$2" | *"<none>") continue ;; esac
            docker image rm "$image" >/dev/null 2>&1 || true
        done
}

# In a function, so the shell reads all of it before checking out another
# commit, which can replace this file.
main() {
    if [ "$#" -ne 2 ] || ! is_hex "$1" 40 ||
        [ "${2#sha256:}" = "$2" ] || ! is_hex "${2#sha256:}" 64; then
        fail "usage: $0 <full commit hash> <sha256:digest>"
        exit 2
    fi
    commit=$1
    digest=$2
    if [ ! -f compose.prod.yaml ] || [ ! -f .env ]; then
        fail "run this from the repository folder, after deploy/create-env.sh"
        exit 2
    fi

    # Two deploys at once would each undo the other.
    exec 9> .deploy.lock
    if ! flock -n 9; then
        fail "another deploy is running, so nothing was changed"
        exit 1
    fi

    previous_commit=
    previous_digest=
    if [ -f .deployed ]; then
        read -r previous_commit previous_digest < .deployed
    fi

    # Everything that can fail early does so while the old version still runs.
    image="$name@$digest"
    say "downloading $image"
    if ! docker pull --quiet "$image" >/dev/null; then
        fail "could not download the image, so nothing was changed"
        exit 1
    fi
    revision=$(docker image inspect --format \
        '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image")
    if [ "$revision" != "$commit" ]; then
        fail "the image was built from another commit, so nothing was changed"
        exit 1
    fi
    if ! git checkout --quiet --detach "$commit"; then
        fail "could not check out $commit, so nothing was changed"
        exit 1
    fi

    (umask 077; : > .deploy.log)
    say "starting $commit"
    FORGEQUEUE_IMAGE=$image
    if start_new; then
        # Written last and in one step, so it always names a healthy version.
        echo "$commit $digest" > .deployed.new
        mv .deployed.new .deployed
        remove_old_images "$image" "$name@$previous_digest"
        say "$commit is healthy"
        exit 0
    fi

    fail "$commit is not healthy; see .deploy.log on the server"
    docker compose logs --tail 60 api worker >> .deploy.log 2>&1 || true
    if [ -z "$previous_commit" ]; then
        fail "there is no earlier version to return to"
        exit 3
    fi

    say "returning to $previous_commit"
    FORGEQUEUE_IMAGE="$name@$previous_digest"
    if git checkout --quiet --detach "$previous_commit" && start_previous; then
        remove_old_images "$FORGEQUEUE_IMAGE" "$FORGEQUEUE_IMAGE"
        fail "rolled back, and $previous_commit is running"
        exit 1
    fi
    fail "ROLLBACK FAILED: the application may be down"
    exit 3
}

main "$@"
