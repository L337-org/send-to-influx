#!/usr/bin/env bash
# Run test-packaging.sh in a throwaway container with systemd as its init, which is what it needs
# and a plain container lacks.  The same on a CI runner and a developer's machine.
#
# The container is privileged, because systemd has to manage control groups and the unit's
# sandbox has to mount file systems, so give it only packages you trust.  SELinux is not
# exercised: it belongs to the host's kernel.
#
# Usage: packaging/rpm/test-in-container.sh IMAGE NEW.rpm OLDER.rpm [KEY.asc]
#   IMAGE  such as fedora:latest or quay.io/centos/centos:stream10
set -euo pipefail

usage="usage: test-in-container.sh IMAGE NEW.rpm OLDER.rpm [KEY.asc]"
image="${1:?$usage}"
shift
[ "$#" -ge 2 ] || { echo "$usage" >&2; exit 1; }
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

share="$(mktemp -d)"
name="johomu-rpm-test-$$"
trap 'docker rm -f "$name" >/dev/null 2>&1 || true; rm -rf "$share"' EXIT
cp "$here/test-packaging.sh" "$share/"
inside=()
for file in "$@"; do
    cp "$file" "$share/"
    inside+=("/share/$(basename "$file")")
done

# Shared mounts, as a booted system has and Docker does not give: systemd 257 mounts a service's
# credentials from outside the service's own view, and without this they never appear in it.
docker run -d --name "$name" --privileged --cgroupns=private --tmpfs /run --tmpfs /tmp \
    -v "$share:/share:ro" "$image" \
    bash -c 'dnf install -y systemd util-linux >/var/log/prepare.log 2>&1 && mount --make-rshared / \
        && exec /usr/lib/systemd/systemd' >/dev/null
for _ in $(seq 1 180); do
    # "degraded" is a running system in which some unit failed, as some do in a container.
    state="$(docker exec "$name" systemctl is-system-running 2>/dev/null || true)"
    case "$state" in running | degraded) break ;; esac
    if [ "$(docker inspect -f '{{.State.Running}}' "$name")" != true ]; then break; fi
    sleep 1
done
case "${state:-}" in
    running | degraded) ;;
    *)
        echo "error: systemd did not start in $image (state '${state:-none}')" >&2
        docker logs "$name" 2>&1 | tail -20 >&2
        docker cp "$name:/var/log/prepare.log" - 2>/dev/null | tail -20 >&2 || true
        exit 1
        ;;
esac
docker exec "$name" bash /share/test-packaging.sh "${inside[@]}"
