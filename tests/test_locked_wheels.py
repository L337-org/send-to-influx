"""Tests for packaging/deb/locked_wheels.py, which build-deb.sh fetches compiled wheels with."""

import hashlib
import importlib.util
import io
import sys
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load():
    """Import the script by path: it ships with the packaging, not as a package module.

    Without writing bytecode, which would leave a ``__pycache__`` in ``packaging/deb`` - a
    directory the shipped-file checks read, and one a test run should leave as it found it.
    """
    spec = importlib.util.spec_from_file_location("locked_wheels", REPO_ROOT / "packaging" / "deb" / "locked_wheels.py")
    assert spec is not None and spec.loader is not None, "packaging/deb/locked_wheels.py could not be loaded"
    module = importlib.util.module_from_spec(spec)
    previous, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


lw = _load()

BASE = "https://files.example.org/packages/"


def _wheel(filename, content=b"wheel", size=None):
    return {
        "url": BASE + filename,
        "hash": "sha256:" + hashlib.sha256(content).hexdigest(),
        "size": len(content) if size is None else size,
    }


def _package(*filenames, name="demo", version="1.0"):
    return {"name": name, "version": version, "wheels": [_wheel(f) for f in filenames]}


def _names(wheel):
    return wheel["url"].rsplit("/", 1)[-1]


class TestChoosingAPerMinorWheel:
    def test_picks_the_wheel_for_each_minor_and_architecture(self):
        package = _package(
            "demo-1.0-cp311-cp311-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
            "demo-1.0-cp311-cp311-manylinux_2_17_aarch64.manylinux2014_aarch64.whl",
            "demo-1.0-cp312-cp312-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
        )
        assert _names(lw.choose_wheel(package, "x86_64", minor=11)).startswith(
            "demo-1.0-cp311-cp311-manylinux_2_17_x86_64"
        )
        assert "aarch64" in _names(lw.choose_wheel(package, "aarch64", minor=11))
        assert "cp312" in _names(lw.choose_wheel(package, "x86_64", minor=12))

    def test_never_picks_a_wheel_needing_a_newer_glibc_than_manylinux2014(self):
        package = _package(
            "demo-1.0-cp311-cp311-manylinux_2_28_x86_64.whl",
            "demo-1.0-cp311-cp311-manylinux_2_12_x86_64.manylinux2010_x86_64.whl",
        )
        assert "2_12" in _names(lw.choose_wheel(package, "x86_64", minor=11))

    def test_prefers_the_newest_glibc_under_the_ceiling(self):
        package = _package(
            "demo-1.0-cp311-cp311-manylinux_2_5_x86_64.manylinux1_x86_64.whl",
            "demo-1.0-cp311-cp311-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
        )
        assert "2_17" in _names(lw.choose_wheel(package, "x86_64", minor=11))

    def test_ignores_musllinux_other_systems_and_other_interpreters(self):
        package = _package(
            "demo-1.0-cp311-cp311-musllinux_1_2_x86_64.whl",
            "demo-1.0-cp311-cp311-macosx_11_0_arm64.whl",
            "demo-1.0-pp311-pypy311_pp73-manylinux_2_17_x86_64.whl",
        )
        with pytest.raises(lw.LockedWheelError, match="CPython 3.11 on x86_64"):
            lw.choose_wheel(package, "x86_64", minor=11)

    def test_a_missing_target_names_the_package_version_and_what_to_do(self):
        package = _package("demo-1.0-cp312-cp312-manylinux_2_17_x86_64.whl")
        with pytest.raises(lw.LockedWheelError) as raised:
            lw.choose_wheel(package, "x86_64", minor=11)
        message = str(raised.value)
        assert "'demo' '1.0'" in message and "1 wheels locked" in message and "pyproject.toml" in message


class TestChoosingAnAbi3Wheel:
    def test_picks_the_newest_build_no_newer_than_the_floor(self):
        package = _package(
            "crypto-1.0-cp39-abi3-manylinux_2_17_x86_64.whl",
            "crypto-1.0-cp311-abi3-manylinux_2_17_x86_64.whl",
            "crypto-1.0-cp312-abi3-manylinux_2_17_x86_64.whl",
        )
        assert "cp311-abi3" in _names(lw.choose_wheel(package, "x86_64", abi3_floor=11))

    def test_an_older_abi3_build_still_serves_a_newer_floor(self):
        package = _package("crypto-1.0-cp39-abi3-manylinux_2_17_aarch64.whl")
        assert "cp39-abi3" in _names(lw.choose_wheel(package, "aarch64", abi3_floor=11))

    def test_a_build_newer_than_the_floor_is_refused(self):
        package = _package("crypto-1.0-cp312-abi3-manylinux_2_17_x86_64.whl")
        with pytest.raises(lw.LockedWheelError, match="stable ABI from CPython 3.11"):
            lw.choose_wheel(package, "x86_64", abi3_floor=11)


class TestFindingThePackage:
    def test_finds_the_entry_at_the_installed_version(self):
        lock = {"package": [_package(version="1.0"), _package(version="2.0")]}
        assert lw.locked_package(lock, "demo", "2.0")["version"] == "2.0"

    def test_a_version_the_lock_does_not_hold_is_an_error(self):
        with pytest.raises(lw.LockedWheelError, match="no 'demo' at version '3.0'"):
            lw.locked_package({"package": [_package()]}, "demo", "3.0")


class TestFetching:
    @pytest.fixture
    def dest(self, tmp_path):
        """An empty directory of its own: the suite's fixtures put other things in tmp_path."""
        path = tmp_path / "wheels"
        path.mkdir()
        return path

    @pytest.fixture
    def serve(self, monkeypatch):
        """Make ``_open`` return the given bytes, recording each URL asked for."""
        asked = []

        def install(body):
            def fake_open(url):
                asked.append(url)
                return io.BytesIO(body)

            monkeypatch.setattr(lw, "_open", fake_open)
            return asked

        return install

    def test_saves_a_file_that_matches_the_lock(self, dest, serve):
        wheel = _wheel("demo-1.0-cp311-cp311-manylinux2014_x86_64.whl", b"the real wheel")
        asked = serve(b"the real wheel")
        saved = lw.fetch(wheel, str(dest))
        assert Path(saved).read_bytes() == b"the real wheel"
        assert asked == [wheel["url"]]
        assert [p.name for p in dest.iterdir()] == ["demo-1.0-cp311-cp311-manylinux2014_x86_64.whl"]

    def test_a_hash_mismatch_is_refused_and_leaves_nothing_behind(self, dest, serve):
        wheel = _wheel("demo-1.0-cp311-cp311-manylinux2014_x86_64.whl", b"the real wheel")
        serve(b"the fake wheel")
        with pytest.raises(lw.LockedWheelError, match="refusing to use it"):
            lw.fetch(wheel, str(dest))
        assert list(dest.iterdir()) == []

    def test_more_bytes_than_the_lock_records_stops_the_read(self, dest, serve):
        wheel = _wheel("demo-1.0-cp311-cp311-manylinux2014_x86_64.whl", b"short")
        serve(b"short, and then a great deal more")
        with pytest.raises(lw.LockedWheelError, match="more than the 5 bytes"):
            lw.fetch(wheel, str(dest))
        assert list(dest.iterdir()) == []

    def test_fewer_bytes_than_the_lock_records_is_refused(self, dest, serve):
        wheel = _wheel("demo-1.0-cp311-cp311-manylinux2014_x86_64.whl", b"complete")
        serve(b"comp")
        with pytest.raises(lw.LockedWheelError, match="sent 4 bytes, but uv.lock records 8"):
            lw.fetch(wheel, str(dest))
        assert list(dest.iterdir()) == []

    def test_a_network_failure_says_what_was_being_fetched(self, dest, monkeypatch):
        def refuse(_url):
            raise ConnectionRefusedError("connection refused")

        monkeypatch.setattr(lw, "_open", refuse)
        wheel = _wheel("demo-1.0-cp311-cp311-manylinux2014_x86_64.whl")
        with pytest.raises(
            lw.LockedWheelError, match="could not fetch 'https://files.example.org/.*connection refused"
        ):
            lw.fetch(wheel, str(dest))
        assert list(dest.iterdir()) == []

    def test_only_https_urls_are_fetched(self, dest, serve):
        asked = serve(b"wheel")
        wheel = dict(_wheel("demo-1.0-cp311-cp311-manylinux2014_x86_64.whl"), url="http://files.example.org/demo.whl")
        with pytest.raises(lw.LockedWheelError, match="only name https"):
            lw.fetch(wheel, str(dest))
        assert asked == []

    def test_a_wheel_without_a_sha256_is_not_fetched(self, dest, serve):
        asked = serve(b"wheel")
        wheel = dict(_wheel("demo-1.0-cp311-cp311-manylinux2014_x86_64.whl"), hash="md5:abc")
        with pytest.raises(lw.LockedWheelError, match="records no sha256"):
            lw.fetch(wheel, str(dest))
        assert asked == []


class TestTheRealLock:
    """The packages build-deb.sh fetches this way are in uv.lock with the wheels it needs."""

    @staticmethod
    def _build_setting(name):
        text = (REPO_ROOT / "packaging" / "deb" / "build-deb.sh").read_text(encoding="utf-8")
        line = next(line for line in text.splitlines() if line.startswith(f"{name}="))
        return line.split("=", 1)[1].strip('"').split()

    def test_every_compiled_package_has_every_wheel_build_deb_asks_for(self):
        with open(REPO_ROOT / "uv.lock", "rb") as handle:
            lock = tomllib.load(handle)
        minors = [int(m) for m in self._build_setting("COMPILED_WHEEL_MINORS")]
        arches = self._build_setting("COMPILED_WHEEL_ARCHES")
        floor = int(self._build_setting("PYTHON_MIN_SUPPORTED_MINOR")[0])
        entries = {package["name"]: package for package in lock["package"]}
        missing = []
        for name in self._build_setting("COMPILED_WHEEL_PACKAGES"):
            for arch in arches:
                for minor in minors:
                    try:
                        lw.choose_wheel(entries[name], arch, minor=minor)
                    except lw.LockedWheelError as exc:
                        missing.append(str(exc))
        for name in self._build_setting("COMPILED_WHEEL_ABI3_PACKAGES"):
            for arch in arches:
                try:
                    lw.choose_wheel(entries[name], arch, abi3_floor=floor)
                except lw.LockedWheelError as exc:
                    missing.append(str(exc))
        assert not missing, "\n".join(missing)
