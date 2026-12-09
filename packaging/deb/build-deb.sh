#!/usr/bin/env bash
# Build a .deb package for send-to-influx.
#
# Bundles the app and its Python dependencies into a venv under
# /opt/send-to-influx, with a systemd unit to run it as a service.
#
# The package is Architecture: all - the app and its dependencies are pure
# Python with pure-Python fallbacks for any optional compiled accelerators
# (see the .so-stripping step below), and the venv's own python3 is a symlink
# to the system-provided /usr/bin/python3 (declared as a Depends:), not a
# bundled interpreter binary. The two exceptions - pydantic_core and rpds-py,
# needed by the mcp SDK with no pure-Python fallback - are handled by bundling
# the full matrix of prebuilt manylinux wheels' compiled extensions (supported
# minors x amd64/arm64) into the shared site-packages: CPython only imports a
# .so tagged with its own exact ABI, so the variants coexist (see the
# compiled-wheel-matrix step below). CI builds this once on x86, as a release
# does, and smoke-tests that package on an arm64 runner on every push/PR, to
# catch a dependency change that makes some OTHER compiled extension
# load-bearing, or a compiled-wheel version dropping a supported minor, before
# it can merge.
#
# Usage: packaging/deb/build-deb.sh [output-path.deb]
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

# Refuse to build from a tree containing a stale build/ directory. Installing
# "$REPO_ROOT" runs setuptools' build_py, which copies package sources into
# build/lib and SKIPS any file already there that looks newer - so a leftover
# build/ silently ships the code it holds instead of the code in the tree. Not
# hypothetical: a locally-built package shipped pre-Nuki library code under a 4.4
# version banner, producing "Source nuki not found" and "send_data() got an
# unexpected keyword argument use_buffer" at runtime while every file in the
# working tree was correct. Aborting beats deleting it: the directory is the
# developer's, and silently shipping the wrong code is far worse than one clear
# message.
#
# Deliberately NOT checking *.egg-info: it holds only metadata (PKG-INFO,
# entry_points.txt, ...) and no source copies, so it cannot shadow anything - and
# it legitimately exists in CI, where the test job's editable install (`uv sync`) creates it
# in the same workspace the .deb is then built from.
if [ -e "$REPO_ROOT/build" ] && [ "${ALLOW_STALE_BUILD_DIR:-0}" != "1" ]; then
    echo "error: stale Python build directory: $REPO_ROOT/build" >&2
    echo "(set ALLOW_STALE_BUILD_DIR=1 to override, e.g. if a future toolchain" >&2
    echo "legitimately creates it during the build itself.)" >&2
    echo "setuptools would copy code from there in preference to the current sources," >&2
    echo "shipping the wrong code. Remove it and re-run:  rm -rf '$REPO_ROOT/build'" >&2
    exit 1
fi
PKG_NAME="send-to-influx"
BUILD_DIR="$(mktemp -d)"
PKG_ROOT="$BUILD_DIR/pkg"

# Use /usr/bin/python3 explicitly, not just "python3" from $PATH: during a CI
# build, $PATH's python3 can point at an ephemeral, tool-cache-specific
# interpreter (e.g. actions/setup-python's) that won't exist on the machine
# this .deb gets installed on, leaving the venv's own bin/python3 as a
# dangling symlink. /usr/bin/python3 is the FHS-standard location backed by
# the target's own `python3` package (see Depends: below), so it resolves
# correctly on any Debian/Ubuntu install target regardless of build host.
BUILD_PYTHON=/usr/bin/python3
if [ ! -x "$BUILD_PYTHON" ]; then
    echo "Error: /usr/bin/python3 not found. This script builds a distributable .deb, and a" >&2
    echo "fallback to whatever python3 happens to be on \$PATH would silently reintroduce a" >&2
    echo "non-portable interpreter symlink - run this on a real Debian/Ubuntu host instead." >&2
    exit 1
fi

cleanup() {
    rm -rf "$BUILD_DIR"
}
trap cleanup EXIT

# /etc/send-to-influx ships as an (empty) directory even though settings.yaml
# itself is no longer packaged (see the /usr/share example note below): dpkg
# then keeps owning the directory across upgrades from versions that *did*
# ship a file inside it, instead of warning "unable to delete old directory:
# Directory not empty" on the first upgrade past that change.
mkdir -p "$PKG_ROOT/DEBIAN" "$PKG_ROOT/opt/send-to-influx" "$PKG_ROOT/usr/share/send-to-influx" \
    "$PKG_ROOT/etc/send-to-influx" "$PKG_ROOT/lib/systemd/system" "$PKG_ROOT/usr/sbin"

if ! command -v uv >/dev/null 2>&1; then
    echo "error: uv is required to build the package: the dependencies are installed from" >&2
    echo "uv.lock, so the .deb ships exactly the versions CI tested. Install it from" >&2
    echo "https://docs.astral.sh/uv/getting-started/installation/ and re-run." >&2
    exit 1
fi

echo "Building venv payload from $REPO_ROOT ..."
# The venv comes from the system interpreter, never a uv-managed one: its bin/python3 is a
# symlink to whatever created it, and only /usr/bin/python3 exists on the target (see above).
"$BUILD_PYTHON" -m venv "$PKG_ROOT/opt/send-to-influx/venv"
"$PKG_ROOT/opt/send-to-influx/venv/bin/pip" install --upgrade pip --quiet
# Exactly the locked runtime dependencies, hash-checked, and then the package itself with
# --no-deps so nothing outside the lock can be resolved in. --locked fails the build if
# uv.lock no longer matches pyproject.toml, rather than quietly shipping a re-resolution.
# Which of the lock's per-Python forks is installed is decided by the build interpreter's
# version. Accepted limitation, still open: built on 3.11 or later, the shared venv gets
# versions that require 3.11 (starlette, uvicorn, httpx2 and others), so on a 3.10 target
# the optional MCP server cannot import; the collectors are unaffected.
LOCKED_REQUIREMENTS="$BUILD_DIR/requirements.locked.txt"
uv export --project "$REPO_ROOT" --locked --no-dev --no-emit-project \
    --format requirements.txt --quiet -o "$LOCKED_REQUIREMENTS"
# --link-mode=copy because uv otherwise links files from its cache, and nothing that ships
# should share an inode with a cache the steps below would then be editing through.
uv pip install --python "$PKG_ROOT/opt/send-to-influx/venv/bin/python" --link-mode=copy \
    --require-hashes --no-deps --quiet -r "$LOCKED_REQUIREMENTS"
uv pip install --python "$PKG_ROOT/opt/send-to-influx/venv/bin/python" --link-mode=copy \
    --no-deps --quiet "$REPO_ROOT"

# The installers bake the venv's *build-time* staging path (this script's mktemp -d, not
# where the venv actually ends up once installed) into console-script shebangs
# and venv/bin/activate*'s VIRTUAL_ENV - rewrite them to the real install path,
# or the resulting .deb installs "successfully" but every entry point is
# non-executable ("cannot execute: required file not found", a missing
# shebang interpreter) and activate exports the wrong VIRTUAL_ENV.
VENV_STAGING_PATH="$PKG_ROOT/opt/send-to-influx/venv"
VENV_INSTALL_PATH="/opt/send-to-influx/venv"
# -I skips binary files (e.g. the python3 symlink target); the process substitution
# (rather than a literal `| while`) plus `|| true` keeps `grep` finding zero matches
# from tripping `set -o pipefail` and aborting the whole build.
while IFS= read -r f; do
    sed -i.bak "s|$VENV_STAGING_PATH|$VENV_INSTALL_PATH|g" "$f"
done < <(grep -rlI "$VENV_STAGING_PATH" "$VENV_STAGING_PATH/bin" 2>/dev/null || true)
find "$VENV_STAGING_PATH/bin" -name "*.bak" -delete

# venv/bin isn't on $PATH, so send-to-influx-set-credential (meant for direct human/
# debconf invocation, unlike the main send-to-influx binary which is only ever
# invoked via the systemd unit's absolute ExecStart= path) needs a $PATH-reachable
# symlink. Shipped as part of the package's own file tree (built here, at package
# build time) rather than created imperatively by postinst - /usr/local is reserved
# for locally-installed, non-package-managed software (FHS/Debian policy), so
# /usr/sbin is the correct target; and a dpkg-tracked file gets removed automatically
# on both `dpkg -r` and `--purge`, unlike a symlink postinst/postrm would otherwise
# have to create and clean up by hand outside dpkg's own file-list tracking.
ln -s /opt/send-to-influx/venv/bin/send-to-influx-set-credential "$PKG_ROOT/usr/sbin/send-to-influx-set-credential"

# Strip any compiled extensions the dependency install happened to pull
# in (e.g. PyYAML's / charset-normalizer's optional C accelerators) - those
# have documented pure-Python fallbacks, and stripping them makes the package
# architecture-independent regardless of what wheels were available on the
# build host. This also removes the build host's own pydantic_core/rpds-py
# extensions, which have NO pure-Python fallback - the compiled-wheel-matrix
# step further down re-adds those for every supported minor and both
# architectures, which is what keeps Architecture: all honest.
find "$PKG_ROOT/opt/send-to-influx/venv/lib" -type f \( -name "*.so" -o -name "*.pyd" \) -delete

# A venv's site-packages lives at lib/pythonX.Y/site-packages, named after the exact
# major.minor of the interpreter that created it - so a target system whose python3 is
# a *different* minor than the build host's would normally find that directory missing
# (silent ModuleNotFoundError at runtime). An earlier version of this script "fixed"
# that by pinning Depends: to the exact build-time major.minor - but that just traded
# one failure for another: it made the package installable only on systems whose python3
# happens to match whatever GitHub's CI runner image ships *at build time*, which drifts
# out of sync with real target systems (confirmed in practice: built against 3.12,
# rejected on a target running 3.13). Since everything left in the venv after the
# .so-stripping above is pure Python (no version-specific compiled ABI code), any 3.10+
# interpreter can safely use the exact same site-packages - the only thing tying it to
# one minor is the directory name. Symlink every other plausible minor to the real one so
# apt can use a plain floor (Depends: below) instead of a brittle exact-version pin.
# PYTHON_MAX_SUPPORTED_MINOR bounds both the symlink range and Depends:'s upper bound
# together (below) - keeping them as one source of truth, since a target whose python3
# is newer than the last symlinked minor would otherwise hit the exact same missing-
# site-packages failure this change exists to prevent, just at a higher version number.
PYTHON_MAJOR_MINOR="$("$PKG_ROOT/opt/send-to-influx/venv/bin/python" -c \
    'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
PYTHON_MIN_SUPPORTED_MINOR=10
PYTHON_MAX_SUPPORTED_MINOR=30
VENV_LIB_DIR="$PKG_ROOT/opt/send-to-influx/venv/lib"
# Read the version from the venv while its site-packages is still at the path the
# interpreter computes (lib/python<major.minor>/) - after the rename below it is not
# on sys.path at all. Run it from a neutral cwd too: `python -c` puts the current
# directory on sys.path, and the build backend regenerates a *.egg-info in the source tree during
# the install above, so running from the repo root would read the version out of
# that source-tree artefact instead of out of what was actually installed into the
# package. That masked this exact ordering bug (the lookup appeared to work while
# silently consulting the wrong thing) and is the same failure class as building
# from a stale build/ directory.
VERSION="$(cd / && "$PKG_ROOT/opt/send-to-influx/venv/bin/python" -c \
    "from importlib.metadata import version; print(version('${PKG_NAME}'))")"

# Give the real site-packages directory a version-INDEPENDENT name and point every
# supported minor at it as a symlink, rather than leaving the real directory named
# after whichever interpreter happened to build the package.
#
# The reason is dpkg, not Python: with a version-named real directory, a package
# built against a different Python minor than the installed one needs the real
# directory and one of the symlinks to swap places, and dpkg cannot reliably
# replace a directory with a symlink or vice versa. In practice it emits a long
# list of "unable to delete old directory ... Directory not empty" warnings and can
# leave the OLD directory shadowing the new one. With this layout the topology is
# byte-identical no matter which interpreter built the package - lib/python3 is
# always the real directory, every lib/python3.X is always a symlink - so there is
# never a swap to perform. (preinst still clears the venv on upgrade, which is what
# gets installs created under the old scheme onto this one.)
mv "$VENV_LIB_DIR/python${PYTHON_MAJOR_MINOR}" "$VENV_LIB_DIR/python3"

# ---- compiled-wheel matrix (pydantic_core, rpds-py, cffi, cryptography) ----
# The mcp SDK's dependency chain needs pydantic_core (via pydantic), rpds-py
# (via jsonschema/referencing), and - since mcp 2.x - cffi and cryptography (via
# pyjwt[crypto], which mcp/server/request_state.py imports unconditionally, so it
# is load-bearing rather than optional). All are compiled with no pure-Python
# fallback, so the blanket .so-strip above removed something load-bearing. Rather
# than giving up Architecture: all, download the prebuilt manylinux wheels for
# JUST these packages across the supported minors and both target architectures, and merge
# only their compiled extensions into the shared site-packages (the pure-Python
# half of each package is already installed from the lock above). CPython imports only
# a .so whose filename carries its own exact ABI tag, so the variants coexist
# with zero collision.
#
# COMPILED_WHEEL_MINORS spans the minors these packages publish wheels for
# today - unlike the symlink range (which extends to PYTHON_MAX_SUPPORTED_MINOR
# for pure-Python code), compiled wheels can only exist for released CPythons.
# On a target running a newer minor the collectors still work; only the opt-in
# MCP server would fail to import until a rebuilt package ships newer wheels.
# The pip download below pins each package to the exact version the lock
# installed into the venv, so the .so and its pure-Python half can never disagree - and
# fails the build (deliberately) if that version doesn't cover every minor
# here, which is why pyproject.toml holds rpds-py to a version that does.
#
# Two shapes of wheel need handling, and they are NOT interchangeable:
#   - COMPILED_WHEEL_PACKAGES build a separate wheel per CPython minor, and their
#     .so filename carries both the minor and the architecture
#     (_cffi_backend.cpython-310-aarch64-linux-gnu.so), so every variant can be
#     dropped into one directory and coexist. That is the mechanism this whole
#     step relies on.
#   - COMPILED_WHEEL_ABI3_PACKAGES build one wheel for all minors via the stable
#     ABI, and their .so filename carries NEITHER
#     (cryptography/hazmat/bindings/_rust.abi3.so is byte-identically *named* in
#     the x86_64 and the aarch64 wheel). Merging both architectures would
#     therefore have one silently overwrite the other, so these are staged
#     side-by-side with an .<arch> suffix and postinst symlinks the one matching
#     the host - see the block below and the matching one in postinst.
COMPILED_WHEEL_PACKAGES="pydantic-core rpds-py cffi"
COMPILED_WHEEL_ABI3_PACKAGES="cryptography"
COMPILED_WHEEL_MINORS="10 11 12 13 14"
COMPILED_WHEEL_PLATFORMS="manylinux2014_x86_64 manylinux2014_aarch64"
WHEEL_DIR="$BUILD_DIR/compiled-wheels"
SITE_PACKAGES="$VENV_LIB_DIR/python3/site-packages"
mkdir -p "$WHEEL_DIR"
# The downloads run via the BUILD HOST's pip, not the staged venv's: the shebang
# rewrite near the top of this script already re-pointed every venv/bin script
# (pip included) at the final /opt install path, which doesn't exist at build
# time - and the venv's site-packages has just been renamed out from under its
# own interpreter anyway. `pip download` never touches the host environment, so
# Debian/Ubuntu's externally-managed-environment guard doesn't apply to it.
if ! "$BUILD_PYTHON" -m pip --version >/dev/null 2>&1; then
    echo "error: pip for $BUILD_PYTHON is required for the compiled-wheel matrix" >&2
    echo "(on Debian/Ubuntu: apt-get install python3-pip)" >&2
    exit 1
fi
for pkg in $COMPILED_WHEEL_PACKAGES; do
    # Resolve the exact version installed into the venv (the locked one) from its .dist-info
    # directory name (e.g. pydantic_core-2.47.0.dist-info) - the staged venv's
    # own pip can no longer run to be asked (see above).
    dist_name="${pkg//-/_}"
    info_dir="$(find "$SITE_PACKAGES" -maxdepth 1 -type d -name "${dist_name}-*.dist-info" | head -n 1)"
    if [ -z "$info_dir" ]; then
        echo "error: $pkg is not installed in the venv - did the mcp dependency chain change?" >&2
        exit 1
    fi
    ver="$(basename "$info_dir")"
    ver="${ver#"${dist_name}"-}"
    ver="${ver%.dist-info}"
    for minor in $COMPILED_WHEEL_MINORS; do
        for plat in $COMPILED_WHEEL_PLATFORMS; do
            "$BUILD_PYTHON" -m pip download "$pkg==$ver" \
                --only-binary=:all: --no-deps --quiet \
                --python-version "3.$minor" --implementation cp --platform "$plat" \
                -d "$WHEEL_DIR"
        done
    done
done
EXTRACT_DIR="$BUILD_DIR/compiled-wheels-extracted"
for whl in "$WHEEL_DIR"/*.whl; do
    rm -rf "$EXTRACT_DIR"
    mkdir -p "$EXTRACT_DIR"
    "$BUILD_PYTHON" -m zipfile -e "$whl" "$EXTRACT_DIR"
    while IFS= read -r -d '' so; do
        rel="${so#"$EXTRACT_DIR"/}"
        mkdir -p "$SITE_PACKAGES/$(dirname "$rel")"
        cp "$so" "$SITE_PACKAGES/$rel"
    done < <(find "$EXTRACT_DIR" -name "*.so" -print0)
done

# ---- abi3 packages, staged per-architecture ----
# One wheel per architecture (not per minor), and its .so name carries no
# architecture tag, so the two cannot share a filename. Stage each as
# <name>.so.<arch> and let postinst symlink the matching one into place; the
# un-suffixed name is deliberately never written here, so a package that somehow
# reached a target without postinst running fails with a clean ImportError
# (surfaced as the MCP server's "could not be imported" ConfigError, collectors
# unaffected) rather than loading a foreign-architecture object.
ABI3_WHEEL_DIR="$BUILD_DIR/compiled-wheels-abi3"
mkdir -p "$ABI3_WHEEL_DIR"
for pkg in $COMPILED_WHEEL_ABI3_PACKAGES; do
    dist_name="${pkg//-/_}"
    info_dir="$(find "$SITE_PACKAGES" -maxdepth 1 -type d -name "${dist_name}-*.dist-info" | head -n 1)"
    if [ -z "$info_dir" ]; then
        echo "error: $pkg is not installed in the venv - did the mcp dependency chain change?" >&2
        exit 1
    fi
    ver="$(basename "$info_dir")"
    ver="${ver#"${dist_name}"-}"
    ver="${ver%.dist-info}"
    for plat in $COMPILED_WHEEL_PLATFORMS; do
        # Spelled out rather than derived from the tag: "${plat##*_}" looks right
        # but strips to the LAST underscore, so manylinux2014_x86_64 yields "64".
        # An unknown platform must fail the build, not stage a mis-named file that
        # postinst would then never link.
        case "$plat" in
            *_x86_64) arch=x86_64 ;;
            *_aarch64) arch=aarch64 ;;
            *) echo "error: cannot determine architecture for platform tag $plat" >&2; exit 1 ;;
        esac
        rm -rf "$ABI3_WHEEL_DIR"
        mkdir -p "$ABI3_WHEEL_DIR"
        # --python-version is still required for the resolve even though the wheel
        # serves every minor; the floor of the supported range is the right probe.
        "$BUILD_PYTHON" -m pip download "$pkg==$ver" \
            --only-binary=:all: --no-deps --quiet \
            --python-version "3.$PYTHON_MIN_SUPPORTED_MINOR" --implementation cp --platform "$plat" \
            -d "$ABI3_WHEEL_DIR"
        rm -rf "$EXTRACT_DIR"
        mkdir -p "$EXTRACT_DIR"
        for whl in "$ABI3_WHEEL_DIR"/*.whl; do
            "$BUILD_PYTHON" -m zipfile -e "$whl" "$EXTRACT_DIR"
        done
        while IFS= read -r -d '' so; do
            rel="${so#"$EXTRACT_DIR"/}"
            mkdir -p "$SITE_PACKAGES/$(dirname "$rel")"
            cp "$so" "$SITE_PACKAGES/${rel}.${arch}"
        done < <(find "$EXTRACT_DIR" -name "*.so" -print0)
    done
done
# Fail the build if the matrix came out incomplete - a runtime ImportError on
# some target's minor/arch combination is far harder to diagnose than this.
for minor in $COMPILED_WHEEL_MINORS; do
    for arch in x86_64 aarch64; do
        for probe in "pydantic_core/_pydantic_core" "rpds/rpds" "_cffi_backend"; do
            if ! ls "$SITE_PACKAGES/${probe}".cpython-3"${minor}"-"${arch}"-linux-gnu.so >/dev/null 2>&1; then
                echo "error: missing compiled extension ${probe} for Python 3.${minor}/${arch}" >&2
                exit 1
            fi
        done
    done
done
# The abi3 half: both architectures staged, and the un-suffixed name absent (its
# presence would mean one architecture had overwritten the other - the exact
# failure the .<arch> staging exists to prevent, and one that would otherwise
# only show up as a wrong-architecture ImportError on half the installs).
for arch in x86_64 aarch64; do
    for probe in "cryptography/hazmat/bindings/_rust.abi3.so"; do
        if [ ! -f "$SITE_PACKAGES/${probe}.${arch}" ]; then
            echo "error: missing abi3 extension ${probe} for ${arch}" >&2
            exit 1
        fi
        if [ -e "$SITE_PACKAGES/${probe}" ]; then
            echo "error: ${probe} exists un-suffixed - an architecture variant has overwritten another" >&2
            exit 1
        fi
    done
done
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

# Optional override for locally-built dev packages (scripts/dev-build-deb.sh),
# which stamp a "~dev<timestamp>.g<sha>" version so an installed dev build is
# distinguishable from the release. "~" sorts BEFORE the bare version in Debian
# ordering, so the real 4.4 release still upgrades cleanly over a 4.4~dev build.
# Never set by CI or release.yaml - those always ship the pyproject version.
VERSION="${DEB_VERSION_OVERRIDE:-$VERSION}"

# The example settings ship under /usr/share; postinst copies them to
# /etc/send-to-influx/settings.yaml only if that file doesn't exist yet.
# Deliberately NOT a dpkg conffile: postinst and send-to-influx-set-credential
# write debconf answers/sentinels into settings.yaml, and dpkg's conffile
# machinery treats any such write as a local modification - guaranteeing a
# confusing "modified (by you or by a script)" prompt on every upgrade that
# ships a changed example_settings.yaml, with a one-keypress path to replacing
# a fully-configured file with the pristine example. Debian Policy 10.7.3
# forbids maintainer scripts modifying conffiles for exactly this reason; this
# is the Policy-blessed alternative ("configuration files" managed by the
# maintainer scripts, removed by postrm on purge). Upgrades never touch the
# file at all - the earlier conffile-shipped copy simply goes obsolete in
# dpkg's records and stays in place on disk.
cp "$REPO_ROOT/example_settings.yaml" "$PKG_ROOT/usr/share/send-to-influx/example_settings.yaml"

# The Nuki device-tag migration, shipped alongside the example so an apt install can run it
# without cloning the repo. Deliberately NOT a pyproject.toml entry point and not on $PATH:
# putting a destructive, irreversible one-off on the path is the wrong signal, and nothing in
# the package or the service ever invokes it - see UPGRADING.md and the script's own docstring
# for why it must be a deliberate, hand-run act. It needs `requests`, which this package keeps
# in its own venv rather than as a system dependency, so UPGRADING.md documents running it with
# /opt/send-to-influx/venv/bin/python3 - a bare `python3` only works where python3-requests
# happens to be installed.
cp "$REPO_ROOT/scripts/migrate-nuki-device-tag.py" "$PKG_ROOT/usr/share/send-to-influx/migrate-nuki-device-tag.py"
chmod 755 "$PKG_ROOT/usr/share/send-to-influx/migrate-nuki-device-tag.py"

# UPGRADING.md travels with it: the script's summary output means little without the narrative
# of what changed, when to run each phase, and how to verify before the irreversible one. Kept
# beside the script rather than in /usr/share/doc, which this package does not otherwise use -
# adding a directory there would mean dpkg managing its ownership across upgrades for one file,
# and the instructions are most useful next to the thing they are instructions for.
cp "$REPO_ROOT/UPGRADING.md" "$PKG_ROOT/usr/share/send-to-influx/UPGRADING.md"

# systemd unit (format-agnostic, stays at the top of packaging/) and .deb-specific maintainer scripts
cp "$REPO_ROOT/packaging/send-to-influx.service" "$PKG_ROOT/lib/systemd/system/send-to-influx.service"
cp "$REPO_ROOT/packaging/deb/preinst" "$PKG_ROOT/DEBIAN/preinst"
cp "$REPO_ROOT/packaging/deb/postinst" "$PKG_ROOT/DEBIAN/postinst"
# postinst creates the venv's python3.X -> python3 symlinks (see above), and needs
# the same supported range this script uses for Depends: - substituted here rather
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
cp "$REPO_ROOT/packaging/deb/send-to-influx.templates" "$PKG_ROOT/DEBIAN/templates"
chmod 755 "$PKG_ROOT/DEBIAN/preinst" "$PKG_ROOT/DEBIAN/postinst" "$PKG_ROOT/DEBIAN/prerm" "$PKG_ROOT/DEBIAN/postrm" "$PKG_ROOT/DEBIAN/config"

# rsyslog + logrotate config for the packaged install's own dedicated logfile
# - unlike settings.yaml, no maintainer script ever rewrites either of
# these, so the Policy 10.7.3 conflict that rules out conffile treatment for
# settings.yaml doesn't apply here: they're real dpkg conffiles (see the
# DEBIAN/conffiles write below), exactly like haproxy's own
# /etc/rsyslog.d/49-haproxy.conf + /etc/logrotate.d/haproxy.
mkdir -p "$PKG_ROOT/etc/rsyslog.d" "$PKG_ROOT/etc/logrotate.d"
cp "$REPO_ROOT/packaging/deb/send-to-influx.rsyslog" "$PKG_ROOT/etc/rsyslog.d/49-send-to-influx.conf"
cp "$REPO_ROOT/packaging/deb/send-to-influx.logrotate" "$PKG_ROOT/etc/logrotate.d/send-to-influx"
cat > "$PKG_ROOT/DEBIAN/conffiles" <<'CONFFILES'
/etc/rsyslog.d/49-send-to-influx.conf
/etc/logrotate.d/send-to-influx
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
cat > "$PKG_ROOT/DEBIAN/control" <<CONTROL
Package: ${PKG_NAME}
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: all
Depends: debconf (>= 0.5), python3 (>= 3.${PYTHON_MIN_SUPPORTED_MINOR}), python3 (<< 3.$((PYTHON_MAX_SUPPORTED_MINOR + 1)))
Recommends: rsyslog, logrotate
Suggests: mosquitto, mosquitto-clients
Maintainer: Gavin Lucas
Description: Collects data from smart home / energy devices and writes it to InfluxDB
 send-to-influx polls Hue, MyEnergi, Octopus, Open-Meteo, National Grid Carbon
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
