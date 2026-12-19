#!/bin/sh
# Pushes an already built image and prints its digest:
#
#   deploy/publish-image.sh <registry/name:tag>
#
# A tag can be moved to another image later. A digest is a hash of the
# image's contents, so deploying by digest always runs exactly what was
# tested. Only the digest goes to standard output.
set -eu

if [ "$#" -ne 1 ]; then
    echo "usage: $0 <registry/name:tag>" >&2
    exit 2
fi
image=$1
name=${image%:*}

docker push --quiet "$image" >&2

digest=$(docker image inspect \
    --format '{{range .RepoDigests}}{{println .}}{{end}}' "$image" \
    | sed -n "s|^$name@||p")
if ! printf '%s\n' "$digest" | grep -Eqx 'sha256:[0-9a-f]{64}' \
    || [ "$(printf '%s\n' "$digest" | wc -l)" -ne 1 ]; then
    echo "could not read one digest for $image, got: $digest" >&2
    exit 1
fi
echo "$digest"
