#!/usr/bin/env bash
# Build an .rpm package for johomu, for the current Fedora and for Enterprise Linux 10.
#
# One noarch package serves both, whatever machine builds it, for the reasons payload.sh gives.
# It is not signed here: the release does that afterwards, where the key is.
#
# Usage: packaging/rpm/build-rpm.sh [output-directory]
#   RPM_VERSION_OVERRIDE  the package's version, where it is not the one the metadata declares:
#                         a pre-release is 8.0.0rc1 to Python and has to be 8.0.0~rc1 to rpm,
#                         which orders that before 8.0.0, as Debian does.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
OUT_DIR="${1:-$REPO_ROOT}"

if ! command -v rpmbuild >/dev/null 2>&1; then
    echo "error: rpmbuild is required to build the package.  Install the rpm package on Debian or" >&2
    echo "Ubuntu, or rpm-build on Fedora or Enterprise Linux, and re-run." >&2
    exit 1
fi

BUILD_DIR="$(mktemp -d)"
PKG_ROOT="$BUILD_DIR/pkg"
trap 'rm -rf "$BUILD_DIR"' EXIT

# shellcheck source=packaging/payload.sh
. "$REPO_ROOT/packaging/payload.sh"
VERSION="${RPM_VERSION_OVERRIDE:-$VERSION}"

mkdir -p "$PKG_ROOT/etc/johomu/credstore.encrypted" "$PKG_ROOT/var/lib/johomu"
# Every supported Python finds the venv's one lib/python3.  Shipped as files, which dpkg cannot
# cope with and rpm can (see build-deb.sh), so rpm removes and verifies them itself.
for minor in $(seq "$PYTHON_MIN_SUPPORTED_MINOR" "$PYTHON_MAX_SUPPORTED_MINOR"); do
    ln -s python3 "$PKG_ROOT/opt/johomu/venv/lib/python3.$minor"
done

rpmbuild -bb --quiet \
    --define "_topdir $BUILD_DIR/rpmbuild" \
    --define "johomu_version $VERSION" \
    --define "johomu_payload $PKG_ROOT" \
    --define "johomu_python_min $PYTHON_MIN_SUPPORTED_MINOR" \
    --define "johomu_python_end $((PYTHON_MAX_SUPPORTED_MINOR + 1))" \
    "$REPO_ROOT/packaging/rpm/johomu.spec"

mkdir -p "$OUT_DIR"
for built in "$BUILD_DIR"/rpmbuild/RPMS/noarch/*.rpm; do
    cp "$built" "$OUT_DIR/"
    echo "Built $OUT_DIR/$(basename "$built")"
done
