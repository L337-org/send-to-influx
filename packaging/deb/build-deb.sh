#!/usr/bin/env bash
# Build a .deb package for johomu.
#
# Bundles the app and its Python dependencies into a venv under
# /opt/johomu, with a systemd unit to run it as a service.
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
PKG_NAME="johomu"
# The Python distribution the venv installs, `[project].name` in pyproject.toml, which is not the
# Debian package name above.
DIST_NAME="johomu"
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

# /etc/johomu ships as an (empty) directory even though settings.yaml
# itself is no longer packaged (see the /usr/share example note below): dpkg
# then keeps owning the directory across upgrades from versions that *did*
# ship a file inside it, instead of warning "unable to delete old directory:
# Directory not empty" on the first upgrade past that change.
mkdir -p "$PKG_ROOT/DEBIAN" "$PKG_ROOT/opt/johomu" "$PKG_ROOT/usr/share/johomu" \
    "$PKG_ROOT/etc/johomu" "$PKG_ROOT/usr/lib/systemd/system" "$PKG_ROOT/usr/sbin"

if ! command -v uv >/dev/null 2>&1; then
    echo "error: uv is required to build the package: the dependencies are installed from" >&2
    echo "uv.lock, so the .deb ships exactly the versions CI tested. Install it from" >&2
    echo "https://docs.astral.sh/uv/getting-started/installation/ and re-run." >&2
    exit 1
fi

echo "Building venv payload from $REPO_ROOT ..."
# The venv comes from the system interpreter, never a uv-managed one: its bin/python3 is a
# symlink to whatever created it, and only /usr/bin/python3 exists on the target (see above).
# --without-pip: uv installs everything below, and nothing at runtime installs packages, so
# pip (and the setuptools some Pythons seed beside it) would only ship unused, unlocked code.
"$BUILD_PYTHON" -m venv --without-pip "$PKG_ROOT/opt/johomu/venv"
# Exactly the locked runtime dependencies, hash-checked, and then the package itself with
# --no-deps so nothing outside the lock can be resolved in. --locked fails the build if
# uv.lock no longer matches pyproject.toml, rather than quietly shipping a re-resolution.
# The one venv serves every supported minor, so the lock must give each runtime package a
# single version across them: tests/test_repo_hygiene.py fails if it ever forks one by Python
# version, since the build interpreter would then decide which version every target gets.
LOCKED_REQUIREMENTS="$BUILD_DIR/requirements.locked.txt"
uv export --project "$REPO_ROOT" --locked --no-dev --no-emit-project \
    --format requirements.txt --quiet -o "$LOCKED_REQUIREMENTS"
# --link-mode=copy because uv otherwise links files from its cache, and nothing that ships
# should share an inode with a cache the steps below would then be editing through.
uv pip install --python "$PKG_ROOT/opt/johomu/venv/bin/python" --link-mode=copy \
    --require-hashes --no-deps --quiet -r "$LOCKED_REQUIREMENTS"
uv pip install --python "$PKG_ROOT/opt/johomu/venv/bin/python" --link-mode=copy \
    --no-deps --quiet "$REPO_ROOT"

# The installers bake the venv's *build-time* staging path (this script's mktemp -d, not
# where the venv actually ends up once installed) into console-script shebangs
# and venv/bin/activate*'s VIRTUAL_ENV - rewrite them to the real install path,
# or the resulting .deb installs "successfully" but every entry point is
# non-executable ("cannot execute: required file not found", a missing
# shebang interpreter) and activate exports the wrong VIRTUAL_ENV.
VENV_STAGING_PATH="$PKG_ROOT/opt/johomu/venv"
VENV_INSTALL_PATH="/opt/johomu/venv"
# -I skips binary files (e.g. the python3 symlink target); the process substitution
# (rather than a literal `| while`) plus `|| true` keeps `grep` finding zero matches
# from tripping `set -o pipefail` and aborting the whole build.
while IFS= read -r f; do
    sed -i.bak "s|$VENV_STAGING_PATH|$VENV_INSTALL_PATH|g" "$f"
done < <(grep -rlI "$VENV_STAGING_PATH" "$VENV_STAGING_PATH/bin" 2>/dev/null || true)
find "$VENV_STAGING_PATH/bin" -name "*.bak" -delete

# venv/bin isn't on $PATH, so johomu-set-credential (run by hand and by debconf) and johomu
# itself (run by hand for --check-config, --dump and the like; the unit uses its absolute path)
# need $PATH-reachable symlinks. Shipped as part of the package's own file tree (built here, at package
# build time) rather than created imperatively by postinst - /usr/local is reserved
# for locally-installed, non-package-managed software (FHS/Debian policy), so
# /usr/sbin is the correct target; and a dpkg-tracked file gets removed automatically
# on both `dpkg -r` and `--purge`, unlike a symlink postinst/postrm would otherwise
# have to create and clean up by hand outside dpkg's own file-list tracking.
ln -s /opt/johomu/venv/bin/johomu-set-credential "$PKG_ROOT/usr/sbin/johomu-set-credential"
ln -s /opt/johomu/venv/bin/johomu "$PKG_ROOT/usr/sbin/johomu"

# Where this install keeps its settings and state, so johomu run by hand finds the same files as
# the service rather than looking beside a settings file the package never put in the venv: see
# johomu/locations.py.  Kept in step with ExecStart= and StateDirectory= in packaging/johomu.service.
printf '{"settings": "/etc/johomu/settings.yaml", "state_dir": "/var/lib/johomu"}\n' \
    > "$PKG_ROOT/opt/johomu/venv/johomu-paths.json"

# Strip any compiled extensions the dependency install happened to pull
# in (e.g. PyYAML's / charset-normalizer's optional C accelerators) - those
# have documented pure-Python fallbacks, and stripping them makes the package
# architecture-independent regardless of what wheels were available on the
# build host. This also removes the build host's own pydantic_core/rpds-py
# extensions, which have NO pure-Python fallback - the compiled-wheel-matrix
# step further down re-adds those for every supported minor and both
# architectures, which is what keeps Architecture: all honest.
find "$PKG_ROOT/opt/johomu/venv/lib" -type f \( -name "*.so" -o -name "*.pyd" \) -delete

# A venv's site-packages lives at lib/pythonX.Y/site-packages, named after the exact
# major.minor of the interpreter that created it - so a target system whose python3 is
# a *different* minor than the build host's would normally find that directory missing
# (silent ModuleNotFoundError at runtime). An earlier version of this script "fixed"
# that by pinning Depends: to the exact build-time major.minor - but that just traded
# one failure for another: it made the package installable only on systems whose python3
# happens to match whatever GitHub's CI runner image ships *at build time*, which drifts
# out of sync with real target systems (confirmed in practice: built against 3.12,
# rejected on a target running 3.13). Since everything left in the venv after the
# .so-stripping above is pure Python (no version-specific compiled ABI code), any supported
# interpreter can safely use the exact same site-packages - the only thing tying it to
# one minor is the directory name. Symlink every other plausible minor to the real one so
# apt can use a plain floor (Depends: below) instead of a brittle exact-version pin.
# PYTHON_MAX_SUPPORTED_MINOR bounds both the symlink range and Depends:'s upper bound
# together (below) - keeping them as one source of truth, since a target whose python3
# is newer than the last symlinked minor would otherwise hit the exact same missing-
# site-packages failure this change exists to prevent, just at a higher version number.
PYTHON_MAJOR_MINOR="$("$PKG_ROOT/opt/johomu/venv/bin/python" -c \
    'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
PYTHON_MIN_SUPPORTED_MINOR=11
PYTHON_MAX_SUPPORTED_MINOR=30
VENV_LIB_DIR="$PKG_ROOT/opt/johomu/venv/lib"
# Read the version from the venv while its site-packages is still at the path the
# interpreter computes (lib/python<major.minor>/) - after the rename below it is not
# on sys.path at all. Run it from a neutral cwd too: `python -c` puts the current
# directory on sys.path, and the build backend regenerates a *.egg-info in the source tree during
# the install above, so running from the repo root would read the version out of
# that source-tree artefact instead of out of what was actually installed into the
# package. That masked this exact ordering bug (the lookup appeared to work while
# silently consulting the wrong thing) and is the same failure class as building
# from a stale build/ directory.
VERSION="$(cd / && "$PKG_ROOT/opt/johomu/venv/bin/python" -c \
    "from importlib.metadata import version; print(version('${DIST_NAME}'))")"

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
# locked_wheels.py takes each package's wheels at the exact version the lock installed
# into the venv, from the URLs uv.lock records, and refuses any whose sha256 or size
# differs from the lock - so the .so and its pure-Python half can never disagree, and
# every byte that ships is one the lock vouches for. It fails the build (deliberately)
# if that version has no wheel for a minor or architecture here.
#
# Two shapes of wheel need handling, and they are NOT interchangeable:
#   - COMPILED_WHEEL_PACKAGES build a separate wheel per CPython minor, and their
#     .so filename carries both the minor and the architecture
#     (_cffi_backend.cpython-311-aarch64-linux-gnu.so), so every variant can be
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
COMPILED_WHEEL_MINORS="11 12 13 14 15"
COMPILED_WHEEL_ARCHES="x86_64 aarch64"
WHEEL_DIR="$BUILD_DIR/compiled-wheels"
SITE_PACKAGES="$VENV_LIB_DIR/python3/site-packages"
mkdir -p "$WHEEL_DIR"
# Run by the BUILD HOST's interpreter, not the staged venv's: the shebang rewrite near the
# top of this script already re-pointed every venv/bin script at the final /opt install
# path, and the venv's site-packages has just been renamed out from under its own
# interpreter anyway. -I keeps the repository off sys.path; it needs only the stdlib.
fetch_locked_wheels() {
    "$BUILD_PYTHON" -I "$REPO_ROOT/packaging/deb/locked_wheels.py" --lock "$REPO_ROOT/uv.lock" "$@" >/dev/null
}
for pkg in $COMPILED_WHEEL_PACKAGES; do
    # Resolve the exact version installed into the venv (the locked one) from its .dist-info
    # directory name (e.g. pydantic_core-2.47.0.dist-info) - the staged venv's
    # own interpreter can no longer run to be asked (see above).
    dist_name="${pkg//-/_}"
    info_dir="$(find "$SITE_PACKAGES" -maxdepth 1 -type d -name "${dist_name}-*.dist-info" | head -n 1)"
    if [ -z "$info_dir" ]; then
        echo "error: $pkg is not installed in the venv - did the mcp dependency chain change?" >&2
        exit 1
    fi
    ver="$(basename "$info_dir")"
    ver="${ver#"${dist_name}"-}"
    ver="${ver%.dist-info}"
    minor_args=()
    for minor in $COMPILED_WHEEL_MINORS; do
        minor_args+=(--minor "$minor")
    done
    for arch in $COMPILED_WHEEL_ARCHES; do
        fetch_locked_wheels --package "$pkg" --version "$ver" --arch "$arch" "${minor_args[@]}" --dest "$WHEEL_DIR"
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
    for arch in $COMPILED_WHEEL_ARCHES; do
        rm -rf "$ABI3_WHEEL_DIR"
        mkdir -p "$ABI3_WHEEL_DIR"
        # The floor of the supported range: the wheel must serve every minor from there up.
        fetch_locked_wheels --package "$pkg" --version "$ver" --arch "$arch" \
            --abi3 --floor "$PYTHON_MIN_SUPPORTED_MINOR" --dest "$ABI3_WHEEL_DIR"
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
    for arch in $COMPILED_WHEEL_ARCHES; do
        for probe in "pydantic_core/_pydantic_core" "rpds/rpds" "_cffi_backend"; do
            if [ ! -f "$SITE_PACKAGES/${probe}.cpython-3${minor}-${arch}-linux-gnu.so" ]; then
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
ABI3_PROBE="cryptography/hazmat/bindings/_rust.abi3.so"
for arch in $COMPILED_WHEEL_ARCHES; do
    if [ ! -f "$SITE_PACKAGES/${ABI3_PROBE}.${arch}" ]; then
        echo "error: missing abi3 extension ${ABI3_PROBE} for ${arch}" >&2
        exit 1
    fi
done
if [ -e "$SITE_PACKAGES/${ABI3_PROBE}" ]; then
    echo "error: ${ABI3_PROBE} exists un-suffixed - an architecture variant has overwritten another" >&2
    exit 1
fi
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

# The example settings ship under /usr/share; postinst copies them to
# /etc/johomu/settings.yaml only if that file doesn't exist yet.
# Deliberately NOT a dpkg conffile: postinst and johomu-set-credential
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
cp "$REPO_ROOT/example_settings.yaml" "$PKG_ROOT/usr/share/johomu/example_settings.yaml"
# The collector settings example, copied into the state directory by postinst on the same terms:
# only if missing, never a conffile, because the service and an MCP client write that file.
cp "$REPO_ROOT/example_collectors.yaml" "$PKG_ROOT/usr/share/johomu/example_collectors.yaml"

# The Nuki device-tag migration, shipped alongside the example so an apt install can run it
# without cloning the repo. Deliberately NOT a pyproject.toml entry point and not on $PATH:
# putting a destructive, irreversible one-off on the path is the wrong signal, and nothing in
# the package or the service ever invokes it - see UPGRADING.md and the script's own docstring
# for why it must be a deliberate, hand-run act. It needs `requests`, which this package keeps
# in its own venv rather than as a system dependency, so UPGRADING.md documents running it with
# /opt/johomu/venv/bin/python3 - a bare `python3` only works where python3-requests
# happens to be installed.
cp "$REPO_ROOT/scripts/migrate-nuki-device-tag.py" "$PKG_ROOT/usr/share/johomu/migrate-nuki-device-tag.py"
chmod 755 "$PKG_ROOT/usr/share/johomu/migrate-nuki-device-tag.py"

# UPGRADING.md travels with it: the script's summary output means little without the narrative
# of what changed, when to run each phase, and how to verify before the irreversible one. Kept
# beside the script rather than in /usr/share/doc, which this package does not otherwise use -
# adding a directory there would mean dpkg managing its ownership across upgrades for one file,
# and the instructions are most useful next to the thing they are instructions for.
cp "$REPO_ROOT/UPGRADING.md" "$PKG_ROOT/usr/share/johomu/UPGRADING.md"

# systemd unit (format-agnostic, stays at the top of packaging/) and .deb-specific maintainer scripts.
# Under /usr/lib, not /lib: /lib is a link to it on every supported release, and from Debian 13 no
# other package ships under /lib/systemd/system, so dpkg warned on removal that the directory,
# owned by this package alone, was not empty.  Moving a file between the two names in an upgrade
# can lose it on a merged-/usr system, so the unit stays where it is.
cp "$REPO_ROOT/packaging/johomu.service" "$PKG_ROOT/usr/lib/systemd/system/johomu.service"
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
