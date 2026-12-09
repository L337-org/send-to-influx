#!/usr/bin/env python3
"""Fetch a locked package's manylinux wheels from the URLs and hashes in uv.lock.

build-deb.sh ships one venv for every supported CPython minor and both architectures, so
for the few compiled dependencies with no pure-Python fallback it needs wheels for targets
other than the build host. uv has no download command, and pip's would resolve afresh and
check no hash against the lock. The lock already lists every wheel of the locked version,
with its URL, sha256 and size, so this picks the ones each target needs from there, fetches
them, and refuses any file whose size or hash differs from what the lock records.

Two kinds of wheel, matching the two shapes build-deb.sh handles:

  per-minor  one wheel per CPython minor (cp3X-cp3X), for each ``--minor``
  abi3       one stable-ABI wheel serving every minor from ``--floor`` up: the newest
             ``cp3X-abi3`` with X no higher than the floor, as pip would choose

Wheels are chosen for glibc 2.17 (manylinux2014) or older, preferring the newest such
build, so the package keeps installing wherever it did when pip chose them by
``--platform manylinux2014_<arch>``. Each target must find a wheel or the run fails.

Usage (run under the build host's /usr/bin/python3 with -I; needs Python 3.11+):
  locked_wheels.py --lock uv.lock --package NAME --version VERSION --arch ARCH
                   (--minor M [--minor M ...] | --abi3 --floor M) --dest DIR

Prints each file it saves, one per line.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import argparse
import hashlib
import os
import re
import sys
import tempfile
import urllib.request

try:
    import tomllib
except ImportError:  # pragma: no cover - the floor is 3.11, which has it
    sys.exit("error: locked_wheels.py needs Python 3.11 or later, for tomllib")

#: Newest glibc a chosen wheel may require: manylinux2014's, the target build-deb.sh has
#: always asked for.
GLIBC_CEILING = (2, 17)

#: The legacy manylinux names, as the glibc version each stands for (PEP 600).
LEGACY_MANYLINUX = {"manylinux1": (2, 5), "manylinux2010": (2, 12), "manylinux2014": (2, 17)}

#: No wheel this fetches comes near this; a response that does is not the file the lock names.
MAX_WHEEL_BYTES = 256 * 1024 * 1024

#: Seconds to wait on the index for a connection or for any one read.
TIMEOUT = 60


class LockedWheelError(Exception):
    """The lock cannot supply a wheel a target needs, or a fetched file does not match it."""


def wheel_tags(filename):
    """Split a wheel filename into its three tag sets (PEP 427).

    Args:
        filename (str): e.g. ``cffi-2.0.0-cp311-cp311-manylinux_2_17_x86_64.manylinux2014_x86_64.whl``

    Returns:
        tuple: ``(python tags, abi tags, platform tags)``, each a set of str

    Raises:
        LockedWheelError: if the name is not a wheel filename
    """
    parts = filename[: -len(".whl")].split("-") if filename.endswith(".whl") else []
    if len(parts) not in (5, 6):
        raise LockedWheelError(f"{filename!r} is not a wheel filename")
    python, abi, platform = parts[-3:]
    return set(python.split(".")), set(abi.split(".")), set(platform.split("."))


def glibc_of(platform_tags, arch):
    """The newest glibc among the manylinux tags for ``arch`` that fit under the ceiling.

    Args:
        platform_tags (set): a wheel's platform tags
        arch (str): ``x86_64`` or ``aarch64``

    Returns:
        tuple: ``(major, minor)``, or None if no tag fits
    """
    best = None
    for tag in platform_tags:
        if not tag.endswith("_" + arch):
            continue
        stem = tag[: -len(arch) - 1]
        modern = re.fullmatch(r"manylinux_(\d+)_(\d+)", stem)
        glibc = (int(modern.group(1)), int(modern.group(2))) if modern else LEGACY_MANYLINUX.get(stem)
        if glibc and glibc <= GLIBC_CEILING and (best is None or glibc > best):
            best = glibc
    return best


def locked_package(lock, name, version):
    """The one lock entry for ``name`` at ``version``.

    Args:
        lock (dict): the parsed uv.lock
        name (str): the package's name as the lock spells it
        version (str): the version installed from the lock

    Returns:
        dict: the entry

    Raises:
        LockedWheelError: if the lock has no such entry
    """
    for package in lock.get("package", ()):
        if package.get("name") == name and package.get("version") == version:
            return package
    raise LockedWheelError(f"uv.lock has no {name!r} at version {version!r}")


def choose_wheel(package, arch, minor=None, abi3_floor=None):
    """Pick the wheel one target needs from a lock entry.

    Args:
        package (dict): the lock entry, as ``locked_package`` returns it
        arch (str): ``x86_64`` or ``aarch64``
        minor (int): for a per-minor wheel, the CPython minor it is for
        abi3_floor (int): for a stable-ABI wheel, the oldest minor it must serve

    Returns:
        dict: the lock's record of the wheel, with ``url``, ``hash`` and ``size``

    Raises:
        LockedWheelError: if no wheel in the entry fits the target
    """
    candidates = []
    for wheel in package.get("wheels", ()):
        filename = wheel["url"].rsplit("/", 1)[-1]
        python, abi, platform = wheel_tags(filename)
        glibc = glibc_of(platform, arch)
        if glibc is None:
            continue
        if minor is not None and f"cp3{minor}" in python and f"cp3{minor}" in abi:
            candidates.append(((0, glibc), wheel))
        elif abi3_floor is not None and "abi3" in abi:
            built_for = [int(m.group(1)) for m in map(re.compile(r"cp3(\d+)").fullmatch, python) if m]
            fitting = [m for m in built_for if m <= abi3_floor]
            if fitting:
                candidates.append(((max(fitting), glibc), wheel))
    if not candidates:
        target = f"CPython 3.{minor}" if minor is not None else f"the stable ABI from CPython 3.{abi3_floor}"
        raise LockedWheelError(
            f"uv.lock lists no manylinux wheel of {package['name']!r} {package['version']!r} for {target} "
            f"on {arch} with glibc {GLIBC_CEILING[0]}.{GLIBC_CEILING[1]} or older "
            f"({len(package.get('wheels', ()))} wheels locked). Hold the package in pyproject.toml "
            f"at a version that publishes one, or drop the target from build-deb.sh deliberately"
        )
    return max(candidates, key=lambda pair: pair[0])[1]


def _open(url):
    """Open ``url`` for reading; the seam tests replace.

    Args:
        url (str): an https URL from the lock

    Returns:
        http.client.HTTPResponse: the open response
    """
    return urllib.request.urlopen(url, timeout=TIMEOUT)  # noqa: S310 - scheme checked by fetch()


def fetch(wheel, dest):
    """Download one locked wheel into ``dest``, checking it against the lock.

    The file is written under a temporary name and renamed into place only once its size and
    sha256 match the lock, so a failed or tampered download never leaves a file that looks
    complete.

    Args:
        wheel (dict): the lock's record of the wheel, with ``url``, ``hash`` and ``size``
        dest (str): the directory to save it in

    Returns:
        str: the path it was saved at

    Raises:
        LockedWheelError: if the URL is not https, the lock records no sha256, or the file
            differs from the lock in size or hash, or could not be fetched
    """
    url = wheel["url"]
    if not url.startswith("https://"):
        raise LockedWheelError(f"refusing to fetch {url!r}: uv.lock should only name https URLs")
    algorithm, _, expected = wheel.get("hash", "").partition(":")
    if algorithm != "sha256" or not expected:
        raise LockedWheelError(f"uv.lock records no sha256 for {url!r} (hash is {wheel.get('hash')!r})")
    size = wheel.get("size")
    limit = size if isinstance(size, int) else MAX_WHEEL_BYTES
    filename = url.rsplit("/", 1)[-1]
    digest = hashlib.sha256()
    received = 0
    handle, partial = tempfile.mkstemp(dir=dest, prefix=f".{filename}.", suffix=".part")
    try:
        with os.fdopen(handle, "wb") as out:
            try:
                with _open(url) as response:
                    while chunk := response.read(1024 * 1024):
                        received += len(chunk)
                        if received > limit:
                            raise LockedWheelError(
                                f"{url!r} sent more than the {limit} bytes uv.lock records for it; stopped reading"
                            )
                        digest.update(chunk)
                        out.write(chunk)
            except OSError as exc:
                raise LockedWheelError(f"could not fetch {url!r}: {exc}") from exc
        if isinstance(size, int) and received != size:
            raise LockedWheelError(f"{url!r} sent {received} bytes, but uv.lock records {size}")
        if digest.hexdigest() != expected:
            raise LockedWheelError(
                f"{url!r} has sha256 {digest.hexdigest()}, but uv.lock records {expected}; refusing to use it"
            )
        final = os.path.join(dest, filename)
        os.replace(partial, final)
        return final
    finally:
        if os.path.exists(partial):
            os.remove(partial)


def main(argv=None):
    """Fetch the wheels the arguments describe, printing each saved path.

    Args:
        argv (list): the arguments, without the program name; ``sys.argv[1:]`` if None

    Returns:
        int: 0 on success, 1 if any wheel could not be supplied or verified
    """
    parser = argparse.ArgumentParser(description="Fetch locked manylinux wheels, verified against uv.lock.")
    parser.add_argument("--lock", required=True, help="path to uv.lock")
    parser.add_argument("--package", required=True, help="package name as uv.lock spells it")
    parser.add_argument("--version", required=True, help="the version installed from the lock")
    parser.add_argument("--arch", required=True, choices=("x86_64", "aarch64"))
    parser.add_argument("--dest", required=True, help="directory to save the wheels in")
    kind = parser.add_mutually_exclusive_group(required=True)
    kind.add_argument("--minor", type=int, action="append", help="a CPython 3 minor needing its own wheel")
    kind.add_argument("--abi3", action="store_true", help="fetch the one stable-ABI wheel instead")
    parser.add_argument("--floor", type=int, help="with --abi3: the oldest minor the wheel must serve")
    args = parser.parse_args(argv)
    if args.abi3 and args.floor is None:
        parser.error("--abi3 needs --floor")

    try:
        with open(args.lock, "rb") as handle:
            lock = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        print(f"error: could not read the lock at {args.lock!r}: {exc}", file=sys.stderr)
        return 1
    try:
        package = locked_package(lock, args.package, args.version)
        if args.abi3:
            wheels = [choose_wheel(package, args.arch, abi3_floor=args.floor)]
        else:
            wheels = [choose_wheel(package, args.arch, minor=minor) for minor in args.minor]
        for wheel in wheels:
            print(fetch(wheel, args.dest))
    except LockedWheelError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"error: could not save a wheel of {args.package!r} in {args.dest!r}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
