"""Tests for the script that stamps a pre-release's or a dev build's version.

It runs when a pre-release is published, on a runner nobody watches, and on every dev build,
and a wrong stamp ships a package with the wrong version, so each refusal is pinned here.  It
runs against copies of this repository's own pyproject.toml and uv.lock, so a change to either
file's layout that the script cannot follow fails here first.  The release workflow's wiring of
it, and scripts/dev-build-deb.sh's, are held in ``tests/test_repo_hygiene.py``.
"""

import importlib.util
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_repo_hygiene import committed_text

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "stamp-prerelease-version.py"


def _load():
    """Import the script by path: its filename is hyphenated and it is not a package module."""
    spec = importlib.util.spec_from_file_location("stamp_prerelease_version", SCRIPT)
    assert spec is not None and spec.loader is not None, SCRIPT
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


stamper = _load()


@pytest.fixture
def root(tmp_path):
    # As committed: a pre-release's release run has already stamped the working copy, and
    # stamping that again would test nothing.
    for name in ("pyproject.toml", "uv.lock"):
        (tmp_path / name).write_text(committed_text(name), encoding="utf-8")
    return tmp_path


def _declared(root):
    return stamper.PYPROJECT_VERSION.findall((root / "pyproject.toml").read_text(encoding="utf-8"))[0]


@pytest.mark.parametrize(
    "segment", ["a1", "b2", "rc1", "rc10", ".dev20261215214022", ".dev20261215214022+gde4f3e4.dirty"]
)
def test_both_files_get_the_pre_release_version_and_nothing_else_changes(root, segment):
    declared = _declared(root)
    before = {name: (root / name).read_text(encoding="utf-8").splitlines() for name in ("pyproject.toml", "uv.lock")}

    assert stamper.stamp(root, declared + segment) == declared

    for name, old in before.items():
        new = (root / name).read_text(encoding="utf-8").splitlines()
        changed = [(a, b) for a, b in zip(old, new, strict=True) if a != b]
        assert changed == [(f'version = "{declared}"', f'version = "{declared}{segment}"')], name


@pytest.mark.parametrize("segment", ["rc1", ".dev20261215214022+gde4f3e4.dirty"])
def test_uv_accepts_the_stamped_lock(root, segment):
    # The reason uv.lock is stamped at all: `uv sync --locked` refuses a lock whose project
    # version disagrees with pyproject.toml.
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not on PATH, so the stamped lock cannot be checked against it")
    stamper.stamp(root, _declared(root) + segment)
    result = subprocess.run(  # noqa: S603 - fixed arguments, uv resolved by lookup
        [uv, "lock", "--check", "--offline", "--directory", str(root)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "version",
    [
        "9.9.9rc1",
        "{d}",
        "{d}rc0",
        "{d}-rc1",
        "{d}.rc1",
        "{d}c1",
        "{d}rc",
        "{d}dev1",
        "{d}rc1.post1",
        "x{d}rc1",
        "9.9.9.dev1",
        "{d}.dev",
        "{d}.dev1+",
        "{d}.dev1+g-x",
        "{d}.dev1+g..x",
        "{d}.post1",
    ],
)
def test_a_version_that_is_not_the_declared_one_with_a_stage_is_refused(root, version):
    declared = _declared(root)
    version = version.format(d=declared)
    before = {name: (root / name).read_bytes() for name in ("pyproject.toml", "uv.lock")}
    refusal = re.escape(f"{version!r} is not {declared!r}, the version pyproject.toml declares")
    with pytest.raises(SystemExit, match=refusal):
        stamper.stamp(root, version)
    assert {name: (root / name).read_bytes() for name in before} == before


def test_a_lock_that_disagrees_with_pyproject_is_refused_untouched(root):
    declared = _declared(root)
    lock = root / "uv.lock"
    text = lock.read_text(encoding="utf-8")
    old = f'name = "johomu"\nversion = "{declared}"'
    assert old in text
    lock.write_text(text.replace(old, 'name = "johomu"\nversion = "0.0.1"', 1), encoding="utf-8")
    pyproject = (root / "pyproject.toml").read_bytes()
    with pytest.raises(SystemExit, match="records 'johomu' at '0.0.1', but pyproject.toml declares"):
        stamper.stamp(root, declared + "rc1")
    assert (root / "pyproject.toml").read_bytes() == pyproject


def test_a_lock_without_the_project_entry_is_refused(root):
    lock = root / "uv.lock"
    lock.write_text(lock.read_text(encoding="utf-8").replace('name = "johomu"', 'name = "other"'), encoding="utf-8")
    with pytest.raises(SystemExit, match="expected one package entry for 'johomu'"):
        stamper.stamp(root, _declared(root) + "rc1")


def test_a_missing_file_is_named(root):
    (root / "uv.lock").unlink()
    with pytest.raises(SystemExit, match=r"cannot read '.*uv\.lock'"):
        stamper.stamp(root, _declared(root) + "rc1")


def test_the_command_line_stamps_and_says_what_it_did(root):
    declared = _declared(root)
    result = subprocess.run(  # noqa: S603 - fixed arguments, this interpreter
        [sys.executable, str(SCRIPT), declared + "b1", str(root)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"stamp-prerelease-version: {declared} -> {declared}b1 in pyproject.toml and uv.lock\n"
    assert _declared(root) == declared + "b1"


def test_the_root_must_be_named(root):
    # No default, so trying the script cannot rewrite the checkout it sits in.
    result = subprocess.run(  # noqa: S603 - fixed arguments, this interpreter
        [sys.executable, str(SCRIPT), _declared(root) + "rc1"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 2
    assert result.stderr == "usage: stamp-prerelease-version.py VERSION ROOT\n"
