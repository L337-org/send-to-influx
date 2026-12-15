#!/usr/bin/env python3
"""Rewrite the declared version to a pre-release's, in pyproject.toml and uv.lock.

Run by the release workflow, in the runner's own checkout, when the release's tag names a
stage, as in v8.0.0-rc1, and by scripts/dev-build-deb.sh, in its copy of the tree, with a dev
version such as 8.0.0.dev20261215214022+gde4f3e4.  The repository keeps the final version, so
the final release can be published from the commit the pre-release tested; this gives the
build the pre-release's version instead, as Python writes it, such as 8.0.0rc1.  The Debian version, 8.0.0~rc1, is
passed to the package build separately, because Debian orders 8.0.0rc1 after 8.0.0.

uv.lock records the project's own version, and ``uv sync --locked`` refuses a lock that
disagrees with pyproject.toml, so both are rewritten.  Each is edited as text, one line each,
rather than re-locked, so nothing else in the lock can move between the pre-release and the
final release.

Not for a developer checkout: it leaves both files changed, which is the point on a runner
that is thrown away after the build, or in a copy made for one build.

Usage: stamp-prerelease-version.py VERSION ROOT

VERSION must be the declared version followed by a PEP 440 pre-release segment, a, b or rc and
a number, or by a dev-release segment, .dev and a number with an optional local label such as
+gde4f3e4.dirty, so a mistake in a caller cannot stamp an unrelated version.  ROOT is the
repository root.  It has no default, so that trying the script out cannot rewrite the files of
the checkout it happens to sit in.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import re
import sys
from pathlib import Path

# What may follow the declared version: a pre-release segment, as a release tagged with a stage
# gets, or a dev-release one with a local label, as a dev build gets.  Both sort before the
# declared version, so neither can pass for the release.
STAMPED_SUFFIX = r"(?:(?:a|b|rc)[1-9][0-9]*|\.dev[0-9]+(?:\+[A-Za-z0-9]+(?:\.[A-Za-z0-9]+)*)?)"

# The [project] table's version line, which is the first top-level `version =` in the file.
PYPROJECT_VERSION = re.compile(r'^version = "(?P<version>[^"]*)"$', re.MULTILINE)


def _lock_version(project):
    """Match the version line of the project's own package entry in uv.lock.

    Args:
        project (str): The project name, as pyproject.toml declares it.

    Returns:
        re.Pattern: Matches the entry's name line and version line, capturing the version.
    """
    return re.compile(
        rf'^(?P<head>\[\[package\]\]\nname = "{re.escape(project)}"\n)version = "(?P<version>[^"]*)"$',
        re.MULTILINE,
    )


def stamp(root, version):
    """Rewrite the declared version in root's pyproject.toml and uv.lock to version.

    Raises rather than returning a status: a stamp that half-worked must stop the release
    before anything is built from it.

    Args:
        root (Path): The repository root.
        version (str): The version to stamp, as PEP 440 writes it: a pre-release such as
            8.0.0rc1, or a dev release such as 8.0.0.dev20261215214022+gde4f3e4.

    Returns:
        str: The version the files declared before, such as 8.0.0.

    Raises:
        SystemExit: If a file cannot be read, does not hold exactly one version line where
            expected, or version is not the declared version with a pre-release or dev-release
            segment.
    """
    pyproject_path = root / "pyproject.toml"
    lock_path = root / "uv.lock"
    try:
        pyproject = pyproject_path.read_text(encoding="utf-8")
        lock = lock_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(f"stamp-prerelease-version: cannot read {exc.filename!r}: {exc.strerror}") from exc

    versions = PYPROJECT_VERSION.findall(pyproject)
    if len(versions) != 1:
        raise SystemExit(
            f"stamp-prerelease-version: expected one top-level version line in {str(pyproject_path)!r}, "
            f"found {len(versions)}"
        )
    declared = versions[0]
    if not re.fullmatch(rf"{re.escape(declared)}{STAMPED_SUFFIX}", version):
        raise SystemExit(
            f"stamp-prerelease-version: {version!r} is not {declared!r}, the version pyproject.toml "
            f"declares, followed by a, b or rc and a number from 1, as in {declared + 'rc1'!r}, "
            f"or by .dev and a number, as in {declared + '.dev1+gabc1234'!r}"
        )

    names = re.findall(r'^name = "([^"]*)"$', pyproject, re.MULTILINE)
    if not names:
        raise SystemExit(f"stamp-prerelease-version: no project name in {str(pyproject_path)!r}")
    entry = _lock_version(names[0])
    found = entry.findall(lock)
    if len(found) != 1:
        raise SystemExit(
            f"stamp-prerelease-version: expected one package entry for {names[0]!r} in "
            f"{str(lock_path)!r}, found {len(found)}"
        )
    if found[0][1] != declared:
        raise SystemExit(
            f"stamp-prerelease-version: {str(lock_path)!r} records {names[0]!r} at {found[0][1]!r}, "
            f"but pyproject.toml declares {declared!r}; run `uv lock` and commit it"
        )

    pyproject_path.write_text(PYPROJECT_VERSION.sub(f'version = "{version}"', pyproject), encoding="utf-8")
    lock_path.write_text(entry.sub(rf'\g<head>version = "{version}"', lock), encoding="utf-8")
    return declared


def main(argv):
    """Stamp the version given on the command line.

    Args:
        argv (list): The command-line arguments, without the program name.

    Returns:
        int: The exit status.
    """
    if len(argv) != 2:
        print("usage: stamp-prerelease-version.py VERSION ROOT", file=sys.stderr)
        return 2
    root = Path(argv[1])
    declared = stamp(root, argv[0])
    print(f"stamp-prerelease-version: {declared} -> {argv[0]} in pyproject.toml and uv.lock")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
