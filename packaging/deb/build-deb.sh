#!/usr/bin/env bash
# Build a .deb package for johomu.
#
# Bundles the app and its Python dependencies into a venv under
# /opt/johomu, with a systemd unit to run it as a service.
#
# The package is Architecture: all - the app and its dependencies are pure
# Python with pure-Python fallbacks for any optional compiled accelerators
# (see the .so-stripping step in ../payload.sh, which assembles
# everything but the Debian metadata), and the venv's own python3 is a symlink
# to the system-provided /usr/bin/python3 (declared as a Depends:), not a
# bundled interpreter binary. The two exceptions - pydantic_core and rpds-py,
# needed by the mcp SDK with no pure-Python fallback - are handled by bundling
# the full matrix of prebuilt manylinux wheels' compiled extensions (supported
# minors x amd64/arm64) into the shared site-packages: CPython only imports a
# .so tagged with its own exact ABI, so the variants coexist (see the
# compiled-wheel-matrix step in payload.sh). CI builds this once on x86, as a release
# does, and smoke-tests that package on an arm64 runner on every push/PR, to
# catch a dependency change that makes some OTHER compiled extension
# load-bearing, or a compiled-wheel version dropping a supported minor, before
# it can merge.
#
# Usage: packaging/deb/build-deb.sh [output-path.deb]
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

PKG_NAME="johomu"
BUILD_DIR="$(mktemp -d)"
PKG_ROOT="$BUILD_DIR/pkg"

cleanup() {
    rm -rf "$BUILD_DIR"
}
trap cleanup EXIT

# The files themselves, which every package format shares.
# shellcheck source=packaging/payload.sh
. "$REPO_ROOT/packaging/payload.sh"

# /etc/johomu ships as an (empty) directory even though settings.yaml
# itself is no longer packaged (see the /usr/share example note in payload.sh): dpkg
# then keeps owning the directory across upgrades from versions that *did*
# ship a file inside it, instead of warning "unable to delete old directory:
# Directory not empty" on the first upgrade past that change.
mkdir -p "$PKG_ROOT/DEBIAN" "$PKG_ROOT/etc/johomu"

# The per-minor python3.X -> python3 symlinks are deliberately NOT shipped in the
# package; postinst creates them (and postrm removes them). If they were shipped,
# they would exist during dpkg's post-unpack cleanup of the previous version's
# files, so every old lib/python3.<built-minor>/... path would resolve through the
# new symlink into the freshly-unpacked tree - which is populated, so each rmdir
# fails and dpkg prints "unable to delete old directory ... Directory not empty".
# That is ~166 alarming warnings on an upgrade that is in fact completely fine (no
# file is lost - verified by diffing the package contents against disk afterwards).
# Creating them after the unpack sidesteps it entirely: at cleanup time the paths
# simply do not exist, so there is nothing to warn about.

# Optional override of the Debian version. Locally-built dev packages
# (scripts/dev-build-deb.sh) stamp a "~dev<timestamp>.g<sha>" version so an installed
# dev build is distinguishable from the release, and release.yaml passes a
# pre-release's "~rc1", "~beta1" or "~alpha1" version: the metadata says 8.0.0rc1,
# which Debian orders after 8.0.0. "~" sorts BEFORE the bare version in Debian
# ordering, so the real 4.4 release still upgrades cleanly over a 4.4~dev build. For
# a full release, release.yaml passes the pyproject version itself.
VERSION="${DEB_VERSION_OVERRIDE:-$VERSION}"

# The maintainer scripts.  The unit itself comes from payload.sh, under /usr/lib: from Debian 13 no
# other package ships under /lib/systemd/system, so dpkg warned on removal that the directory,
# owned by this package alone, was not empty.  Moving a file between the two names in an upgrade
# can lose it on a merged-/usr system, so the unit stays where it is.
cp "$REPO_ROOT/packaging/deb/preinst" "$PKG_ROOT/DEBIAN/preinst"
cp "$REPO_ROOT/packaging/deb/postinst" "$PKG_ROOT/DEBIAN/postinst"
# postinst creates the venv's python3.X -> python3 symlinks (see above), and needs
# the same supported range payload.sh sets for Depends: - substituted here rather
# than duplicated as literals there.
sed -i.bak \
    -e "s/@PYTHON_MIN_SUPPORTED_MINOR@/${PYTHON_MIN_SUPPORTED_MINOR}/g" \
    -e "s/@PYTHON_MAX_SUPPORTED_MINOR@/${PYTHON_MAX_SUPPORTED_MINOR}/g" \
    "$PKG_ROOT/DEBIAN/postinst"
rm -f "$PKG_ROOT/DEBIAN/postinst.bak"
if grep -q "@PYTHON_M.._SUPPORTED_MINOR@" "$PKG_ROOT/DEBIAN/postinst"; then
    echo "error: unsubstituted placeholder left in postinst" >&2
    exit 1
fi
cp "$REPO_ROOT/packaging/deb/prerm" "$PKG_ROOT/DEBIAN/prerm"
cp "$REPO_ROOT/packaging/deb/postrm" "$PKG_ROOT/DEBIAN/postrm"
cp "$REPO_ROOT/packaging/deb/config" "$PKG_ROOT/DEBIAN/config"
cp "$REPO_ROOT/packaging/deb/johomu.templates" "$PKG_ROOT/DEBIAN/templates"
chmod 755 "$PKG_ROOT/DEBIAN/preinst" "$PKG_ROOT/DEBIAN/postinst" "$PKG_ROOT/DEBIAN/prerm" "$PKG_ROOT/DEBIAN/postrm" "$PKG_ROOT/DEBIAN/config"

# rsyslog + logrotate config for the packaged install's own dedicated logfile
# - unlike settings.yaml, no maintainer script ever rewrites either of
# these, so the Policy 10.7.3 conflict that rules out conffile treatment for
# settings.yaml doesn't apply here: they're real dpkg conffiles (see the
# DEBIAN/conffiles write below), exactly like haproxy's own
# /etc/rsyslog.d/49-haproxy.conf + /etc/logrotate.d/haproxy.
mkdir -p "$PKG_ROOT/etc/rsyslog.d" "$PKG_ROOT/etc/logrotate.d"
cp "$REPO_ROOT/packaging/deb/johomu.rsyslog" "$PKG_ROOT/etc/rsyslog.d/49-johomu.conf"
cp "$REPO_ROOT/packaging/deb/johomu.logrotate" "$PKG_ROOT/etc/logrotate.d/johomu"
cat > "$PKG_ROOT/DEBIAN/conffiles" <<'CONFFILES'
/etc/rsyslog.d/49-johomu.conf
/etc/logrotate.d/johomu
CONFFILES

# No hard Depends: on systemd - shipping a unit file doesn't require it
# (Debian packages with units conventionally don't depend on an init), every
# systemctl call in the maintainer scripts is already guarded on
# /run/systemd/system (systemd running, not merely installed - the guard a
# hard dependency couldn't replace anyway, e.g. in a chroot/container), and
# systemd-creds availability is checked at runtime with its own specific
# error message (see architecture/packaging.md's "Credential storage" section).
#
# rsyslog/logrotate are Recommends:, not Depends:, for the same reason: the
# service logs to stdout/journald regardless, so the rsyslog+logrotate config
# above is an optional enhancement (its own dedicated logfile), not something
# the package needs to function - matching neither being Priority:essential
# on Debian, so not guaranteed present on a minimal image.
#
# adduser is a Depends: because postinst creates the service user with it, and
# it is not Essential, so a minimal image lacks it and the configure would fail.
cat > "$PKG_ROOT/DEBIAN/control" <<CONTROL
Package: ${PKG_NAME}
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: all
Depends: adduser, debconf (>= 0.5), python3 (>= 3.${PYTHON_MIN_SUPPORTED_MINOR}), python3 (<< 3.$((PYTHON_MAX_SUPPORTED_MINOR + 1)))
Recommends: rsyslog, logrotate
Suggests: mosquitto, mosquitto-clients
Maintainer: Gavin Lucas
Description: Collects data from smart home / energy devices and writes it to InfluxDB
 johomu polls Hue, MyEnergi, Octopus, Open-Meteo, National Grid Carbon
 Intensity, Nuki smart locks (via MQTT) and Speedtest sources and writes the
 results to InfluxDB using the line protocol, for visualisation in Grafana.
 .
 The Nuki source needs an MQTT broker on the local network - mosquitto (and
 mosquitto-clients, for verifying the setup) are suggested rather than
 depended on, since the broker may equally run on a different host.
CONTROL

OUT_FILE="${1:-${REPO_ROOT}/${PKG_NAME}_${VERSION}_all.deb}"
dpkg-deb --build --root-owner-group "$PKG_ROOT" "$OUT_FILE"
echo "Built $OUT_FILE"

# The package's previous name, as an empty package that depends on this one.  An install made
# under that name gets an ordinary upgrade to a newer send-to-influx, and depending on johomu
# brings johomu in with it; johomu's postinst then carries the old install across.  Its own
# scripts stop and disable the old service and, on purge, remove what the old name left behind.
# Built with every release, not only the first, so that whichever releases the APT repository
# (L337-org/apt) still serves, a machine that has not upgraded for a while finds the hand-over.
OLD_PKG_NAME="send-to-influx"
OLD_ROOT="$BUILD_DIR/transitional"
# /etc/send-to-influx ships empty, as the old release shipped it: dpkg then keeps owning the
# directory, which still holds the old configuration, instead of warning that it cannot delete
# it.  Removed on purge by postrm with everything in it.  /lib/systemd/system ships empty for
# the same reason: the old release shipped its unit there, and from Debian 13, where nothing
# else does, dpkg warned during the hand-over that it could not delete it (it is /usr/lib's,
# through the /lib link, and holds every unit).  The one warning left is when this package is
# purged, as the old release's own purge always gave; it cannot be avoided while dpkg records
# the directory under a name that is a link.
mkdir -p "$OLD_ROOT/DEBIAN" "$OLD_ROOT/etc/send-to-influx" "$OLD_ROOT/lib/systemd/system"
for script in preinst postinst postrm; do
    cp "$REPO_ROOT/packaging/deb/transitional/$script" "$OLD_ROOT/DEBIAN/$script"
    chmod 755 "$OLD_ROOT/DEBIAN/$script"
done
cat > "$OLD_ROOT/DEBIAN/control" <<CONTROL
Package: ${OLD_PKG_NAME}
Version: ${VERSION}
Section: oldlibs
Priority: optional
Architecture: all
Depends: ${PKG_NAME} (>= ${VERSION})
Maintainer: Gavin Lucas
Description: transitional package: send-to-influx is now johomu
 This package moves an existing installation to johomu, which copies its
 configuration, credentials and state.  It can be purged once johomu is
 running; purging it removes what was installed under the old name.
CONTROL
OLD_OUT_FILE="$(dirname "$OUT_FILE")/${OLD_PKG_NAME}_${VERSION}_all.deb"
dpkg-deb --build --root-owner-group "$OLD_ROOT" "$OLD_OUT_FILE"
echo "Built $OLD_OUT_FILE"
