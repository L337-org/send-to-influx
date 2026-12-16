"""Repo-wide conventions that are cheaper to enforce than to remember.

Everything here is mechanical: a rule that could otherwise only live as prose in AGENTS.md and
be re-broken by whoever did not read it. The project's standing preference is a failing test
over a note asking someone to be careful.

**What is no longer here, and where it went.** Five checks moved to the shared repository
hygiene check in L337-org/github-workflows, which the ``Repository hygiene`` job runs at the
version ``.github/workflows/premerge.yaml`` names; that repository's README says what it covers.
They were not dropped - they are now enforced in every repository that calls it instead of one.
Reimplementing them here as well would be a second copy of the same check, free to drift.

What stays is what would mean nothing in a repository that had never heard of this product: the
supported-Python floor, the licence-header convention, the documented constants, the
``influx_header`` escaping rule, and the two checks whose generic form is genuinely weaker than
their specific one - ``test_at_least_one_file_is_searched`` names files only this repository has,
and ``test_shipped_files_do_not_send_readers_to_the_pointer_file`` depends on knowing which paths
here are shipped.
"""

import ast
import json
import os
import re
import subprocess
import sys
import tomllib
from collections import Counter
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent

# Only files git actually tracks. Deliberately not a filesystem walk: that would sweep in .venv
# and build output, and - the reason it matters - a developer's own settings.yaml, which is
# gitignored, holds real credentials and is none of this test's business.
#
# Every tracked *text* file, decided by sniffing rather than by a suffix allowlist. An allowlist
# has holes by construction and silently falls behind: the first version listed extensions and
# missed 14 tracked files, including every debconf maintainer script (`postinst`, `preinst`,
# `config`, ...) - shell files with no extension, and exactly the kind of place a comment cites
# an issue key. Sniffing covers anything added later with no list to maintain.
BINARY_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf", ".gz", ".zip", ".deb", ".whl")

# This file necessarily contains the patterns it searches for, so it cannot check itself.
SELF = Path(__file__).name

# Documents that restate the .deb's `Depends:` python3 floor. Folded into the floor check
# below rather than left as prose: each copy is correct today, and nothing else would notice
# the day the floor rises and a document keeps the old number - at which point the stale copy
# reads as authoritative to whoever finds it first.
DOC_COPIES_OF_THE_DEB_PYTHON_FLOOR = (
    "README.md",
    "architecture/packaging.md",
    "architecture/mcp-server.md",
)

# Figures a document states that a named constant actually owns. Same argument as the floor
# copies: correct today, unpinned, and a false finding the day one drifts. The rendering is a
# function rather than a format string because a document states a duration in whichever unit
# reads well, not the unit the constant happens to hold.
DOCUMENTED_CONSTANTS = (
    ("architecture/mcp-server.md", "johomu/mcpserver.py", "LOGIN_FAILURE_LIMIT", lambda v: f"{v} failures"),
    ("architecture/mcp-server.md", "johomu/mcpserver.py", "LOGIN_LOCKOUT_SECONDS", lambda v: f"{v} s lockout"),
    ("architecture/mcp-server.md", "johomu/mcpserver.py", "ACCESS_TOKEN_TTL_SECONDS", lambda v: f"{v // 3600} h TTL"),
    ("architecture/mcp-server.md", "johomu/general.py", "MCP_DEFAULT_BIND_ADDRESS", lambda v: f"`{v}`"),
    ("AGENTS.md", "johomu/speedtest.py", "MAX_PLAUSIBLE_PING_MS", lambda v: f"{v} ms"),
)


def _tracked_files():
    """Every source file git tracks that the conventions below apply to."""
    try:
        listing = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "ls-files", "-z"],
            capture_output=True,
            check=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        # No git, or not a checkout - a source tarball, say. That is a fact about the
        # environment, not about the repo's hygiene, and failing here would report the wrong
        # thing and take the whole suite down with it. An over-broad guard is one someone
        # eventually switches off wholesale.
        #
        # But a skip must never be how the guard quietly stops running where it is the actual
        # gate, so under CI this is an error rather than a skip. GitHub Actions always sets CI.
        if os.environ.get("CI"):
            raise RuntimeError(
                f"cannot list tracked files with git ({exc}), and CI is set - this check is a "
                f"merge gate there, so it must fail rather than skip"
            ) from exc
        pytest.skip(f"not a git checkout, or git is unavailable ({exc}) - repo hygiene is not checkable here")
    paths = []
    for name in listing.stdout.split("\0"):
        if not name or Path(name).name == SELF:
            continue
        path = REPO_ROOT / name
        if not path.is_file() or not _is_text(path):
            continue
        paths.append(path)
    return sorted(paths)


def _is_text(path):
    """Whether a file can be scanned as text.

    Sniffed rather than inferred from the name, so a text file with no extension - every
    maintainer script here - is covered, and a future binary asset cannot break the scan. A NUL
    byte is the usual binary marker, and anything that is not valid UTF-8 is not text we can
    meaningfully search either.

    Args:
        path (pathlib.Path): the file to check

    Returns:
        bool: True if the file should be scanned
    """
    if path.suffix.lower() in BINARY_SUFFIXES:
        return False
    try:
        chunk = path.read_bytes()[:8192]
    except OSError:
        return False
    if b"\0" in chunk:
        return False
    try:
        chunk.decode("utf-8")
    except UnicodeDecodeError:
        # Could be a multi-byte character split by the 8 KiB boundary; only reject if the whole
        # file fails, so a large UTF-8 file is not skipped on a boundary artefact.
        try:
            path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            return False
    return True


def test_at_least_one_file_is_searched():
    """Guards the guard: a glob that silently matched nothing would make every test below
    pass while checking absolutely nothing."""
    files = _tracked_files()
    assert len(files) > 40, f"only found {len(files)} files to check - the listing is wrong"
    names = {path.name for path in files}
    for expected in ("influx.py", "test_influx.py", "README.md", "CLAUDE.md", "build-deb.sh"):
        assert expected in names, f"{expected} is not being checked"
    # The developer's own settings.yaml is gitignored and holds real credentials; it must never
    # be read by this test, whatever the pattern list says.
    assert "settings.yaml" not in names
    assert "collectors.yaml" not in names
    assert "example_settings.yaml" in names
    assert "example_collectors.yaml" in names
    # Files the first, suffix-allowlist version silently skipped. Named individually so the hole
    # cannot reopen: the maintainer scripts have no extension and are exactly where a comment
    # would cite an issue key.
    for expected in (
        "postinst",
        "preinst",
        "prerm",
        "postrm",
        "config",
        "pyproject.toml",
        "uv.lock",
        "CODEOWNERS",
        "johomu.rsyslog",
        "johomu.logrotate",
    ):
        assert expected in names, f"{expected} is tracked but not being checked"


def test_shipped_files_do_not_send_readers_to_the_pointer_file():
    """`CLAUDE.md` is a generated pointer, so nothing may cite it as the home of content.

    The exit-code table moved into `AGENTS.md`, but two shipped files still told readers to
    look for it in `CLAUDE.md` - a reference that reads as authoritative and leads nowhere.
    Documentation may name `CLAUDE.md` when describing the pointer arrangement itself; shipped
    source and packaging have no reason to name it at all.
    """
    offenders = []
    for path in (REPO_ROOT / "johomu" / "cli.py", *(REPO_ROOT / "packaging").rglob("*")):
        if not path.is_file():
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "CLAUDE.md" in line:
                offenders.append(f"{path.relative_to(REPO_ROOT)}:{number}: {line.strip()}")
    assert not offenders, "shipped files must point at AGENTS.md, not the generated pointer:\n  " + "\n  ".join(
        offenders
    )


def _workflow_jobs():
    """Every CI job, as ``(workflow path, job name, job body)``.

    Sourced from ``_tracked_files()`` rather than a filesystem glob, for the same reason
    everything else here is: an untracked or gitignored workflow file a developer left in the
    directory is not part of the repo and must not fail their suite.

    Each job body is checked for being a mapping as it is yielded. A workflow with ``jobname:``
    and no body parses as ``None``, and the callers would then fail with an AttributeError from
    ``job.get(...)`` - which says nothing about which workflow or job is malformed.
    """
    import yaml

    workflows = [
        path
        for path in _tracked_files()
        if path.parent == REPO_ROOT / ".github" / "workflows" and path.suffix in (".yml", ".yaml")
    ]
    assert workflows, "no workflow files found - this check would pass while verifying nothing"
    for path in workflows:
        relative = path.relative_to(REPO_ROOT)
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert isinstance(document, dict), f"{relative} does not parse as a YAML mapping"
        # Not `document.get("jobs") or {}`: a missing or null `jobs:` would become an empty
        # mapping, and the workflow would be skipped silently while the timeout checks reported
        # success - a guard that quietly stops guarding. A workflow with no jobs is invalid to
        # Actions anyway, so there is no legitimate case to accommodate.
        jobs = document.get("jobs")
        assert isinstance(jobs, dict) and jobs, (
            f"{relative} has no usable `jobs:` mapping (got {jobs!r}). Every workflow must "
            f"declare its jobs, or the timeout checks would pass without inspecting it"
        )
        for name, job in jobs.items():
            assert isinstance(job, dict), f"{relative}:{name} has no body, or a body that is not a mapping"
            yield relative, name, job


def committed_text(relative):
    """A file's text as the commit checked out holds it, not as the working copy does.

    A pre-release's release run stamps its version into ``pyproject.toml`` and ``uv.lock``
    before the suite runs, on purpose, so a test about the declared version reads the commit.
    Outside a git checkout, a source tarball say, nothing has stamped it, and the working copy
    is read instead.

    Args:
        relative (str): The file's path from the repository root.

    Returns:
        str: The file's text.
    """
    try:
        shown = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "show", f"HEAD:{relative}"],
            capture_output=True,
            check=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.CalledProcessError):
        return (REPO_ROOT / relative).read_text(encoding="utf-8")
    return shown.stdout


def _pyproject():
    """The parsed ``pyproject.toml``.

    Returns:
        dict: the document as ``tomllib`` reads it
    """
    with open(REPO_ROOT / "pyproject.toml", "rb") as handle:
        return tomllib.load(handle)


def _declared_minimum_pythons():
    """The minimum supported Python minor, as each place that declares it states it.

    Each lookup asserts it found something, so a file reshuffled beyond its reach fails loudly
    instead of quietly checking nothing.

    Returns:
        dict: ``{source description: minor version}``
    """
    found = {}

    pyproject = _pyproject()
    requires = pyproject.get("project", {}).get("requires-python")
    assert requires, "could not find requires-python in pyproject.toml"
    # The floor is whatever `>=` or `~=` states; an upper bound such as "<4" is not a floor.
    floor = re.search(r"(?:>=|~=)\s*3\.(\d+)", requires)
    assert floor, f"requires-python is {requires!r}, which states no 3.x lower bound"
    found["pyproject requires-python"] = int(floor.group(1))

    target = pyproject.get("tool", {}).get("ruff", {}).get("target-version")
    assert target, "could not find [tool.ruff] target-version in pyproject.toml"
    minor = re.fullmatch(r"py3(\d+)", target)
    assert minor, f"target-version {target!r} names no py3XX version"
    found["ruff target-version"] = int(minor.group(1))

    checked_at = pyproject.get("tool", {}).get("pyright", {}).get("pythonVersion")
    assert checked_at, "could not find [tool.pyright] pythonVersion in pyproject.toml"
    minor = re.fullmatch(r"3\.(\d+)", checked_at)
    assert minor, f"pythonVersion {checked_at!r} names no 3.X version"
    found["pyright pythonVersion"] = int(minor.group(1))

    build = (REPO_ROOT / "packaging" / "payload.sh").read_text(encoding="utf-8")
    deb = re.search(r"^PYTHON_MIN_SUPPORTED_MINOR=(\d+)", build, re.M)
    assert deb, "could not find PYTHON_MIN_SUPPORTED_MINOR in packaging/payload.sh"
    found["packages' PYTHON_MIN_SUPPORTED_MINOR"] = int(deb.group(1))

    for path, name, job in _workflow_jobs():
        matrix = ((job.get("strategy") or {}).get("matrix") or {}).get("python-version")
        if matrix:
            found[f"{path}:{name} matrix"] = min(int(str(v).split(".")[1]) for v in matrix)

    # Whitespace is normalised before matching because one copy wraps across a line break, and
    # a copy that only fails when it happens to sit on one line is worse than no check. Each
    # occurrence is keyed separately: a document stating the floor twice must have both right,
    # and a dict keyed by filename alone would let the second overwrite the first unchecked.
    # Asserted per file rather than on the total. An aggregate count lets one document go
    # silent as long as another happens to state the floor twice, which is the same guard
    # quietly checking less than it appears to.
    for relative in DOC_COPIES_OF_THE_DEB_PYTHON_FLOOR:
        text = re.sub(r"\s+", " ", (REPO_ROOT / relative).read_text(encoding="utf-8"))
        matches = list(re.finditer(r"python3 \(>= 3\.(\d+)\)", text))
        assert matches, (
            f"{relative} no longer states the .deb's python3 floor, so it has removed itself "
            f"from this check - restore the `Depends: python3 (>= 3.X)` mention, or drop the "
            f"file from DOC_COPIES_OF_THE_DEB_PYTHON_FLOOR deliberately"
        )
        for index, match in enumerate(matches, 1):
            found[f"{relative} `Depends:` prose #{index}"] = int(match.group(1))

    return found


def test_the_supported_python_floor_is_declared_consistently():
    """Every place that states the minimum supported Python agrees with the others.

    `_declared_minimum_pythons()` lists them. `requires-python` gates installation, the .deb's
    PYTHON_MIN_SUPPORTED_MINOR drives its `Depends:` and the venv symlinks, the CI matrix
    decides what is actually tested, ruff's target-version decides what syntax the formatter
    may emit and the linter accepts, and pyright's pythonVersion what the type check allows.
    Raise the floor in one and forget another, and the failure is remote from the cause: a
    package that installs on a version nothing tested, or code a supported interpreter cannot
    run.

    Cheap to check, easy to forget, and the project already keeps the .deb's own range in one
    place for exactly this reason - this extends that to the rest.
    """
    declared = _declared_minimum_pythons()
    assert len(declared) >= 5, f"expected at least five declarations, found {sorted(declared)}"
    assert len(set(declared.values())) == 1, "the supported Python floor is declared inconsistently:\n  " + "\n  ".join(
        f"{source}: 3.{minor}" for source, minor in sorted(declared.items())
    )


def _minors_with_bundled_wheels():
    """The Python minors payload.sh bundles compiled wheels for, as a set of ints."""
    build = (REPO_ROOT / "packaging" / "payload.sh").read_text(encoding="utf-8")
    bundled = re.search(r'^COMPILED_WHEEL_MINORS="([\d ]+)"', build, re.M)
    assert bundled, "could not find COMPILED_WHEEL_MINORS in packaging/payload.sh"
    return {int(minor) for minor in bundled.group(1).split()}


def test_every_tested_python_has_its_compiled_wheels_in_the_deb():
    """The Pythons CI runs the suite on are the ones the .deb bundles compiled wheels for.

    The .deb installs on later minors than COMPILED_WHEEL_MINORS lists, and everything but the
    MCP server works there, so a Python added to the matrix alone passes CI while the package
    installed on it has no MCP server. One added to the package alone is never tested.
    """
    minors = _minors_with_bundled_wheels()
    matrices = {}
    for path, name, job in _workflow_jobs():
        matrix = ((job.get("strategy") or {}).get("matrix") or {}).get("python-version")
        if matrix:
            matrices[f"{path}:{name}"] = {int(str(version).split(".")[1]) for version in matrix}
    assert matrices, "no workflow job has a python-version matrix"

    wrong = {source: tested for source, tested in matrices.items() if tested != minors}
    assert not wrong, f"payload.sh bundles wheels for 3.x minors {sorted(minors)}, but CI tests:\n  " + "\n  ".join(
        f"{source}: {sorted(tested)}" for source, tested in sorted(wrong.items())
    )


def test_the_deb_is_installed_under_the_newest_python_it_bundles_wheels_for():
    """debian-verify installs the package on the newest minor in COMPILED_WHEEL_MINORS.

    The build checks only that each wheel's files are there, and the unit suite runs from the
    lock, not the package. A minor added to both without this has wheels nothing ever loads.
    """
    newest = f"3.{max(_minors_with_bundled_wheels())}"
    jobs = [job for _, name, job in _workflow_jobs() if name == "debian-verify"]
    assert len(jobs) == 1, f"expected one debian-verify job, found {len(jobs)}"
    entries = jobs[0]["strategy"]["matrix"]["include"]
    installed_under = sorted(str(entry["python"]) for entry in entries if "python" in entry)
    assert newest in installed_under, (
        f"payload.sh bundles wheels up to Python {newest}, but debian-verify sets `python:` only to "
        f"{installed_under} - move that entry to {newest}"
    )


def test_the_dev_build_stamps_its_version_with_the_release_workflows_script():
    """scripts/dev-build-deb.sh stamps through stamp-prerelease-version.py, not a copy of it.

    The two once each carried their own rewrite of pyproject.toml and uv.lock; one place means
    a change to the lock's layout is handled, and tested, once.
    """
    script = (REPO_ROOT / "scripts/dev-build-deb.sh").read_text(encoding="utf-8")
    calls = re.findall(r"python3 \S*scripts/stamp-prerelease-version\.py\"? ", script)
    assert len(calls) == 2, f"expected the native and container builds each to call the stamp script, found {calls}"
    assert "re.subn" not in script, "dev-build-deb.sh rewrites the version itself again"


# Tools the maintainer scripts run that are not Essential, and the package that provides each.
# Only the tools listed here are checked: a script that starts running another one needs it
# adding here as well as to the control file.  postrm is left out: on purge its dependencies may
# already be gone, so it guards each call instead.
MAINTAINER_SCRIPT_TOOLS = {"adduser": "adduser", "addgroup": "adduser", "db_get": "debconf"}


def _runs(source, tool):
    """Whether a shell script runs a tool as a command, wherever a command can start.

    Args:
        source (str): The script's text.
        tool (str): The command's name.

    Returns:
        bool: True if the tool is run at the start of a line or after ``;``, ``&&``, ``||``,
        ``|``, ``$(``, ``!`` or a keyword that starts a command.
    """
    start = r"(?:^|[;&|(]|\b(?:if|then|elif|else|do|while|until)\b)"
    return re.search(rf"{start}\s*(?:!\s*)?{re.escape(tool)}\b", source, re.MULTILINE) is not None


@pytest.mark.parametrize(
    "line",
    [
        "adduser x",
        "    adduser x",
        "getent passwd x || adduser --system x",
        "true && adduser x",
        "if ! adduser x; then",
        "elif adduser x; then",
        "! adduser x",
        "x=$(adduser x)",
        "if ! getent passwd x; then adduser x; fi",
    ],
)
def test_a_tool_is_found_wherever_a_command_can_start(line):
    assert _runs(line, "adduser")


@pytest.mark.parametrize("line", ["# adduser is a Depends:", 'echo "run adduser"', "deluser x", "myadduser x"])
def test_a_tool_merely_mentioned_is_not_counted(line):
    assert not _runs(line, "adduser")


def _control_field(build, field):
    """The package names in the johomu control file's field, the first such line in build-deb.sh.

    Args:
        build (str): build-deb.sh's text.
        field (str): The field, such as ``Depends``.

    Returns:
        set: The package names, without version constraints; empty if the field is absent.
    """
    found = re.search(rf"^{field}: (.*)$", build, re.MULTILINE)
    return {part.split()[0] for part in found.group(1).split(",")} if found else set()


def test_every_tool_the_maintainer_scripts_need_is_a_dependency():
    """A maintainer script that runs a tool outside Essential has the package declare it.

    Debian guarantees only Essential packages and declared dependencies, so a tool a normal
    install happens to have can still be missing on a minimal image, and the script then fails
    halfway.  ``preinst`` runs before ``Depends:`` are unpacked, so its tools need
    ``Pre-Depends:``; ``config``, ``postinst`` and ``prerm`` can rely on ``Depends:``.
    """
    build = (REPO_ROOT / "packaging/deb/build-deb.sh").read_text(encoding="utf-8")
    depends = _control_field(build, "Depends")
    assert depends, "could not find the johomu control file's Depends: line in build-deb.sh"
    pre_depends = _control_field(build, "Pre-Depends")
    missing = []
    for script, declared, field in (
        ("preinst", pre_depends, "Pre-Depends:"),
        ("config", depends | pre_depends, "Depends:"),
        ("postinst", depends | pre_depends, "Depends:"),
        ("prerm", depends | pre_depends, "Depends:"),
    ):
        source = (REPO_ROOT / "packaging/deb" / script).read_text(encoding="utf-8")
        for tool, package in MAINTAINER_SCRIPT_TOOLS.items():
            if _runs(source, tool) and package not in declared:
                missing.append(f"{script} runs {tool}, from {package}, which {field} does not name")
    assert not missing, "\n".join(missing)


# What the RPM's install scripts run, and the package each comes from on Fedora and Enterprise
# Linux.  None means nothing to require: systemctl, whose every call is guarded.
RPM_SCRIPT_TOOLS = {
    "getent": "glibc-common",
    "groupadd": "shadow-utils",
    "useradd": "shadow-utils",
    "find": "findutils",
    "runuser": "util-linux",
    **dict.fromkeys(("basename", "cp", "install", "ln", "rm", "rmdir", "uname"), "coreutils"),
    "systemctl": None,
}
SHELL_WORDS = {"command", "do", "done", "echo", "exit", "fi", "if", "read", "then", "while"}


def _rpm_scripts(spec):
    """Each install script in the spec, by its section's name, without comments or joined lines.

    Args:
        spec (str): johomu.spec's text.

    Returns:
        dict: ``{"pre": text, "post": text, ...}``
    """
    sections = re.split(r"^%(pre|post|preun|postun|posttrans|description|install|files)\b.*$", spec, flags=re.MULTILINE)
    scripts = {}
    for name, text in zip(sections[1::2], sections[2::2], strict=True):
        if name not in ("description", "install", "files"):
            scripts[name] = re.sub(r"^\s*#.*$", "", text, flags=re.MULTILINE).replace("\\\n", " ")
    return scripts


def test_every_tool_the_rpm_scripts_run_is_required():
    """The spec names the package of every program an install script runs, for that script.

    Automatic dependencies are off in this package, so nothing else would, and a minimal system
    without the program fails halfway through an install.  A command this does not know fails it
    too, so a script that starts running another has to say where that one comes from.
    """
    spec = (REPO_ROOT / "packaging/rpm/johomu.spec").read_text(encoding="utf-8")
    scripts = _rpm_scripts(spec)
    assert set(scripts) == {"pre", "post", "preun", "postun", "posttrans"}
    problems = []
    for section, text in scripts.items():
        required = set(re.findall(rf"^Requires\({section}\):\s*(\S+)", spec, re.MULTILINE))
        # What runuser runs is a command too, and the words of a message are not.
        text = re.sub(r'"[^"$]*"', '""', text.replace("runuser -u johomu -- ", "runuser; "))
        started = re.findall(r"(?:^|[;|&]|\$\(|\b(?:then|do|if)\s)\s*([a-z][\w-]*)(?![\w=-])", text, re.MULTILINE)
        for tool in sorted(set(started) - SHELL_WORDS):
            if tool not in RPM_SCRIPT_TOOLS:
                problems.append(f"%{section} runs {tool}, which RPM_SCRIPT_TOOLS does not name")
            elif RPM_SCRIPT_TOOLS[tool] and RPM_SCRIPT_TOOLS[tool] not in required:
                problems.append(f"%{section} runs {tool}, but no Requires({section}) names {RPM_SCRIPT_TOOLS[tool]}")
    assert not problems, "\n".join(problems)


# The header block every non-test module carries. CS.9.5 makes this a test rather than a habit:
# the MCP modules arrived later than the collectors and could as easily have landed without it,
# and a convention only review enforces is one that drifts between reviewers.
#
# The year is deliberately not asserted. It records when a file was written, and both 2025 and
# 2026 appear legitimately across the tree; pinning it would turn every new module into a
# failing test for no benefit. The holder is asserted, because CS.9.4 wants the stable owner
# rather than whoever happened to write the file.
LICENCE_HEADER_FIELDS = ("__author__", "__copyright__", "__license__")
COPYRIGHT_HOLDER = "Gavin Lucas"


def _modules_that_carry_a_header():
    """Every tracked Python module the header convention applies to.

    Tests are excluded: the convention is about what ships and what a reader of the source
    finds at the top of a module, and a test file is neither. Derived from what git tracks
    rather than from a list, so a module added later is covered without anyone remembering.

    Returns:
        list: absolute paths, as ``_tracked_files()`` yields them
    """
    return [path for path in _tracked_files() if path.suffix == ".py" and "tests" not in path.parts]


def _header_assignments(text):
    """The dunders assigned above a module's first import or definition, with their values.

    Position is asserted rather than mere presence, because the convention is a header block:
    the same three assignments buried between two functions would satisfy a substring search
    while being no header at all. "Above the first import or definition" is what "at the top"
    means here in practice - comments and the module docstring do not count as statements.

    Args:
        text (str): the module's source

    Returns:
        dict: ``{name: value}`` for every literal assignment in the header region
    """
    import ast

    found = {}
    for node in ast.parse(text).body:
        if isinstance(
            node,
            (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef),
        ):
            break
        if not isinstance(node, ast.Assign):
            continue
        try:
            value = ast.literal_eval(node.value)
        except (ValueError, TypeError):
            # A header dunder built from an expression is not a literal we can read. Skipped
            # rather than fatal: the caller then reports it as a missing field, which is what
            # it effectively is, and names the module.
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                found[target.id] = value
    return found


def test_every_module_carries_the_licence_header():
    """Author, copyright and licence appear at the top of every non-test module.

    "At the top" is enforced, not just "somewhere in the file": the three assignments must sit
    above the module's first import or definition, which is what makes them a header rather
    than three statements that happen to exist.

    ``__license__`` is validated against the SPDX licence list rather than compared to a string
    literal here, because CS.9.2 asks for a *machine-readable* identifier and the only way to
    know a value is one is to ask the standard. This is not pedantry about a synonym: SPDX has
    no entry for "MIT License", so it is rejected outright as an invalid expression while "MIT"
    is accepted, and the same applies to "MPL 2.0" against "MPL-2.0". Validating rather than
    matching also means a relicence needs no edit here, while a typo in one module still fails.

    Collected into one report rather than failing on the first offender, so adding several
    modules at once shows every miss instead of one at a time across as many CI runs.
    """
    from packaging.licenses import InvalidLicenseExpression, canonicalize_license_expression

    modules = _modules_that_carry_a_header()
    # A guard that searched nothing reports the same green as one that found nothing wrong,
    # which is the failure VE.2.4 names. The floor is well below the current count so an
    # ordinary addition or removal does not trip it, but a broken discovery does.
    assert len(modules) >= 20, (
        f"only found {len(modules)} module(s) to check, so discovery is broken rather than the tree being clean"
    )

    missing = []
    for path in modules:
        header = _header_assignments(path.read_text(encoding="utf-8"))
        relative = path.relative_to(REPO_ROOT)
        absent = [field for field in LICENCE_HEADER_FIELDS if field not in header]
        if absent:
            missing.append(f"{relative} declares no {', '.join(absent)}")
            continue
        if COPYRIGHT_HOLDER not in str(header["__copyright__"]):
            missing.append(f"{relative} does not name {COPYRIGHT_HOLDER!r} as the copyright holder")
        declared = header["__license__"]
        try:
            canonical = canonicalize_license_expression(str(declared))
        except InvalidLicenseExpression as exc:
            missing.append(f"{relative} has __license__ = {declared!r}: {exc}")
        else:
            if canonical != declared:
                missing.append(
                    f"{relative} has __license__ = {declared!r}, which SPDX canonicalises to "
                    f"{canonical!r} - declare the canonical form"
                )
    assert not missing, f"{len(missing)} module(s) break the licence-header convention:\n  " + "\n  ".join(missing)


def test_the_declared_licence_agrees_across_the_project():
    """pyproject.toml and every module header must name the same SPDX licence.

    There are exactly two homes for this - the packaging metadata and the header block - and
    nothing previously compared them. They had in fact diverged in form for as long as both
    existed: the modules said "MIT License" while pyproject pointed at a file, so neither
    stated a machine-readable identifier and no single value was authoritative.

    A relicence now has to touch both places or fail here, which is the whole point - the
    licence a package advertises and the licence its source claims disagreeing is the one
    outcome worth a test.
    """
    from packaging.licenses import canonicalize_license_expression

    declared = _pyproject().get("project", {}).get("license")
    assert isinstance(declared, str), (
        "could not find a string `license` in pyproject.toml. PEP 639 deprecated the table "
        "forms, so a `license = { file = ... }` here is the thing to fix rather than this test"
    )
    packaged = canonicalize_license_expression(declared)

    disagreeing = {}
    for path in _modules_that_carry_a_header():
        header = _header_assignments(path.read_text(encoding="utf-8"))
        if header.get("__license__") != packaged:
            disagreeing[str(path.relative_to(REPO_ROOT))] = header.get("__license__")
    assert not disagreeing, f"pyproject.toml declares {packaged!r} but these modules disagree:\n  " + "\n  ".join(
        f"{where}: {what!r}" for where, what in sorted(disagreeing.items())
    )


def _help_options(lines):
    """Return the option strings of a --help options list, such as ``-s, --source SOURCE``.

    Args:
        lines (list): the lines of the list, each an option string then two or more spaces

    Returns:
        set: the option strings
    """
    options = {re.split(r"\s{2,}", line.strip(), maxsplit=1)[0] for line in lines if line.strip().startswith("-")}
    # Before Python 3.13 argparse repeats the metavar on every flag, "-s SOURCE, --source SOURCE";
    # from 3.13 it gives it once, "-s, --source SOURCE". The README has the later form.
    return {re.sub(r"^(-\w) (\S+), (--\S+) \2$", r"\1, \3 \2", option) for option in options}


def test_the_readme_s_copy_of_help_matches_the_program():
    """The README's ``johomu --help`` block has the program's usage line, description and options.

    It is a hand-kept copy of output the parser produces, and it drifted once: the usage line lost
    two options that the parser had gained. Wrapping and the README's own line breaks are not
    compared, only what a reader would act on.
    """
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8").splitlines()
    start = readme.index(">$ ./.venv/bin/johomu --help  ")
    block = []
    for line in readme[start + 1 :]:
        if not line.startswith(">"):
            break
        block.append(line[1:].replace("&emsp;", "").rstrip())
    run = subprocess.run(
        [sys.executable, "-c", "import sys; sys.argv = ['johomu', '--help']; from johomu.cli import main; main()"],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "COLUMNS": "1000"},
        check=False,
    )
    assert run.returncode == 0, run.stderr
    actual = run.stdout.splitlines()
    assert block[0] == actual[0], "the README's usage line differs from the program's"
    assert block[2] == actual[2], "the README's description differs from the program's"
    options_at = actual.index("options:")
    assert _help_options(block) == _help_options(actual[options_at + 1 :]), (
        "the README's options list differs from the program's"
    )


def test_every_command_the_installed_system_runs_is_declared():
    """The unit's ExecStart and the /usr/sbin symlinks name console scripts pyproject.toml declares.

    An installed system runs commands by name: the service through the unit's ExecStart, a
    person through the symlinks payload.sh puts in /usr/sbin. Dropping or renaming an entry in
    ``[project.scripts]`` builds cleanly and passes every unit test, and the service then fails to
    start; the packaging suite would catch it only in the .deb jobs.
    """
    declared = set(_pyproject().get("project", {}).get("scripts", {}))
    assert declared, "could not find [project.scripts] in pyproject.toml"

    run = {}
    unit = (REPO_ROOT / "packaging" / "johomu.service").read_text(encoding="utf-8")
    starts = re.findall(r"^ExecStart=(\S+)", unit, re.M)
    assert starts, "found no ExecStart= in packaging/johomu.service"
    for command in starts:
        run[Path(command).name] = "the unit's ExecStart"
    build = (REPO_ROOT / "packaging" / "payload.sh").read_text(encoding="utf-8")
    links = re.findall(r"^ln -s /opt/[^ ]*/venv/bin/(\S+) ", build, re.M)
    assert links, "found no venv/bin symlink in packaging/payload.sh; this test reads them"
    for command in links:
        run[command] = "a /usr/sbin symlink payload.sh makes"

    missing = {command: where for command, where in run.items() if command not in declared}
    assert not missing, "commands an installed system runs that pyproject.toml does not declare:\n  " + "\n  ".join(
        f"{command!r}, from {where}" for command, where in sorted(missing.items())
    )


def test_the_packaged_default_paths_are_the_unit_s():
    """The paths payload.sh records for a hand run are the ones the service uses.

    johomu run by hand on a packaged install reads its settings and state from the file
    payload.sh writes into the venv (see johomu/locations.py).  If that drifted from the
    unit's ExecStart= --settings and StateDirectory=, a hand --check-config would check files
    the service never reads and could report a clean pass.
    """
    build = (REPO_ROOT / "packaging" / "payload.sh").read_text(encoding="utf-8")
    recorded = re.search(
        r"^printf '(\{.*\})\\n' \\\n\s*> \"\$PKG_ROOT/opt/johomu/venv/johomu-paths.json\"", build, re.M
    )
    assert recorded, "found no johomu-paths.json written in packaging/payload.sh; this test reads it"
    paths = json.loads(recorded.group(1))
    unit = (REPO_ROOT / "packaging" / "johomu.service").read_text(encoding="utf-8")
    settings = re.search(r"^ExecStart=\S+ .*--settings (\S+)", unit, re.M)
    state = re.search(r"^StateDirectory=(\S+)$", unit, re.M)
    assert settings and state, "found no --settings in ExecStart= or no StateDirectory= in packaging/johomu.service"
    assert paths["settings"] == settings.group(1)
    # StateDirectory= is relative to /var/lib for a system unit.
    assert paths["state_dir"] == f"/var/lib/{state.group(1)}"


def test_releases_are_numbered_major_minor_patch_and_tagged_with_a_v():
    """The version is MAJOR.MINOR.PATCH and a release is tagged with a v before it.

    As v8.0.0 for 8.0.0; this repository used a bare two-part version, such as 7.2, up to 7.2.
    The two halves live apart - the version in pyproject.toml, the prefix in the release
    workflow's preflight - and the preflight refuses a published release whose tag is not the
    prefix followed by the version, so a two-part version or a dropped prefix would first be
    found when a release failed.
    """
    # From the commit: a pre-release's release run has stamped 8.0.0rc1 into the working copy.
    declared = tomllib.loads(committed_text("pyproject.toml")).get("project", {}).get("version")
    assert isinstance(declared, str), "could not find a string `version` in pyproject.toml"
    assert re.fullmatch(r"\d+\.\d+\.\d+", declared), (
        f"pyproject.toml declares version {declared!r}; declare MAJOR.MINOR.PATCH, such as 8.0.0"
    )

    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "release.yaml").read_text(encoding="utf-8"))
    preflights = [
        step
        for job in workflow.get("jobs", {}).values()
        for step in job.get("steps", [])
        if str(step.get("uses", "")).startswith("L337-org/github-workflows/actions/release-preflight@")
    ]
    assert len(preflights) == 1, (
        f"expected one release-preflight step in release.yaml, found {len(preflights)}; this test "
        "reads its tag-prefix, so it needs updating if the preflight moved or was split"
    )
    # Required rather than defaulted: the action's own default lives in another repository, and
    # this test should depend only on what this one says.
    prefix = preflights[0].get("with", {}).get("tag-prefix")
    assert prefix == "v", f"release.yaml's preflight passes tag-prefix {prefix!r}; releases are tagged v{declared}"


def test_the_release_builds_a_pre_release_with_its_own_versions():
    """A pre-release must be tested and packaged with the version its tag names.

    pyproject.toml keeps the final version, and the build reads the package version from the
    installed metadata, so without the stamp a pre-release would ship as the final version, and
    without the override as 8.0.0rc1, which Debian orders after 8.0.0.  Neither shows until a
    pre-release is published.
    """
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "release.yaml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["build-and-release"]["steps"]
    names = [step.get("name", step.get("uses", "")) for step in steps]

    preflight_action = "L337-org/github-workflows/actions/release-preflight@"
    (preflight,) = [s for s in steps if str(s.get("uses", "")).startswith(preflight_action)]
    assert preflight.get("id") == "preflight"

    (stamp,) = [s for s in steps if "stamp-prerelease-version.py" in s.get("run", "")]
    assert stamp.get("if") == "steps.preflight.outputs.stage != ''"
    assert stamp.get("env") == {"PEP440_VERSION": "${{ steps.preflight.outputs.pep440-version }}"}
    assert stamp["run"].endswith('"$PEP440_VERSION" .')
    first_use_of_the_version = min(
        names.index(name) for name in names if name in ("Install dependencies", "Run pytest", "Build .deb package")
    )
    assert names.index(preflight.get("name")) < names.index(stamp["name"]) < first_use_of_the_version

    (build,) = [s for s in steps if "build-deb.sh" in s.get("run", "")]
    assert build.get("env") == {"DEB_VERSION_OVERRIDE": "${{ steps.preflight.outputs.debian-version }}"}
    # rpm orders the two spellings as Debian does.
    (build_rpm,) = [s for s in steps if "build-rpm.sh" in s.get("run", "")]
    assert build_rpm.get("env") == {"RPM_VERSION_OVERRIDE": "${{ steps.preflight.outputs.debian-version }}"}


def test_the_release_signs_the_rpm_away_from_everything_else():
    """The job holding the RPM key signs before it attaches, and runs only known actions.

    The key signs for every project in the organisation.  A ``run:`` step or a checkout in its job
    would put this repository's code, or a dependency's, beside it, and an environment named wrongly
    is created by GitHub with no limit on who may use it.  None of this shows until a release.
    """
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "release.yaml").read_text(encoding="utf-8"))
    secret = "secrets.RPM_GPG_PRIVATE_KEY"
    holders = [name for name, job in workflow["jobs"].items() if secret in json.dumps(job)]
    assert holders == ["sign-and-attach-rpm"]
    job = workflow["jobs"]["sign-and-attach-rpm"]
    assert job.get("environment") == "rpm-signing"
    assert job.get("needs") == ["build-and-release"]
    # The build job's last step starts the apt repository's update.  If only that fails, the RPM
    # must still be signed, so this goes by whether there is one to sign and not by the job.
    assert job.get("if") == "${{ !cancelled() && needs.build-and-release.outputs.unsigned-rpm != '' }}"
    build = workflow["jobs"]["build-and-release"]
    assert build["outputs"] == {"unsigned-rpm": "${{ steps.unsigned-rpm.outputs.artifact-id }}"}
    (upload,) = [step for step in build["steps"] if step.get("id") == "unsigned-rpm"]
    assert upload["with"]["name"] == job["steps"][0]["with"]["name"]

    used = [str(step.get("uses", step.get("run"))).split("@")[0] for step in job["steps"]]
    shared = "L337-org/github-workflows/actions/"
    assert used == ["actions/download-artifact", f"{shared}apt-install", f"{shared}rpm-sign", f"{shared}release-attach"]
    assert "fingerprint" not in job["steps"][2]["with"], "the action's default is the organisation's key"


@pytest.mark.parametrize(
    ("job", "repository", "publisher"),
    [
        ("build-and-release", "L337-org/apt", "aggregate.yaml"),
        ("sign-and-attach-rpm", "L337-org/dnf", "publish.yaml"),
    ],
)
def test_the_release_starts_each_package_repository_once_attached(job, repository, publisher):
    """Each attach step starts the repository that serves its package, with the App's secrets.

    Without the dispatch a release waits for that repository's schedule.  The inputs are all
    needed together, and a typo in a secret's name reads as empty, which the action fails on only
    once a release is published.
    """
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "release.yaml").read_text(encoding="utf-8"))
    attach_action = "L337-org/github-workflows/actions/release-attach@"
    (attach,) = [s for s in workflow["jobs"][job]["steps"] if str(s.get("uses", "")).startswith(attach_action)]
    dispatch = {key: value for key, value in attach["with"].items() if key.startswith("dispatch-")}
    assert dispatch == {
        "dispatch-repository": repository,
        "dispatch-workflow": publisher,
        "dispatch-app-id": "${{ secrets.PUBLISH_ARTEFACT_APP_ID }}",
        "dispatch-private-key": "${{ secrets.PUBLISH_ARTEFACT_PRIVATE_KEY }}",
    }


def test_the_docstring_exemption_matches_the_decorators_in_use():
    """The docstring rules must keep skipping the tool docstrings, and only those.

    A tool's docstring *is* its advertised description, and the schema alongside it already
    carries every parameter's type - so CS.6.14 hands it to the AI-consumer rules rather than to
    CS.6's, where D417 would demand an `Args:` block duplicating the schema on every session that
    loads the surface. pyproject.toml exempts them through ruff's `ignore-decorators`, which
    names the decorator by its fully-qualified path, and a path goes stale silently: rename
    `register_tool` or move it to another module and the advertised descriptions quietly fall
    under rules that are wrong for them.

    Prompts and resources are **not** exempt, and are asserted absent below. Both pass
    `description=` explicitly at registration, so their docstrings reach no client at all and
    there is nothing to trade off - they follow the ordinary convention like any other code.
    They were exempt once on the assumption that "registered" meant "advertised".

    Asserts in every direction. Every tool decorator in use resolves, through its module's
    imports, to a path the setting names, so a rename or a move fails here; the setting names
    nothing that is not in use; the scan must find something, so a scan that found nothing
    cannot pass; and the two dead entries cannot come back.
    """
    import ast

    configured = _pyproject().get("tool", {}).get("ruff", {}).get("lint", {}).get("pydocstyle", {})
    exempt = configured.get("ignore-decorators")
    assert exempt, "could not find [tool.ruff.lint.pydocstyle] ignore-decorators in pyproject.toml"

    # Ruff matches a decorator by the qualified name it resolves to, so this resolves each one
    # the same way: the bare name at the call site, looked up in the module's own imports.
    found = {}
    # Every module, not a list of the ones that register tools: a list misses the next one.
    for path in sorted((REPO_ROOT / "johomu").glob("*.py")):
        module = path.name
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imported = {
            alias.asname or alias.name: f"{node.module}.{alias.name}"
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module
            for alias in node.names
        }
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                call = decorator.func if isinstance(decorator, ast.Call) else decorator
                if isinstance(call, ast.Name) and "register_tool" in call.id:
                    where = f"{module}:{node.name}"
                    found[where] = imported.get(call.id, f"<{call.id}, not imported by {module}>")

    # One, not a count. The floor exists so a scan that matched nothing cannot pass vacuously;
    # anything higher is the number of tools in disguise, and would fail the day one is removed
    # for reasons that have nothing to do with the exemption this checks.
    assert found, "found no tool registrations at all, so this check is not seeing the surface it protects"
    for dead in ("prompt", "_register_resource"):
        named = [entry for entry in exempt if entry.rsplit(".", 1)[-1] == dead]
        assert not named, (
            f"ignore-decorators names {named!r}, but that registration passes `description=` "
            f"explicitly, so its docstring reaches no client and the exemption buys nothing. It "
            f"follows the ordinary convention."
        )
    unmatched = sorted(f"{where} -> {path}" for where, path in found.items() if path not in exempt)
    assert not unmatched, (
        f"ignore-decorators {exempt!r} does not name the path these registration decorators "
        f"resolve to, so their advertised docstrings would fall under the CS.6 rules:\n  " + "\n  ".join(unmatched)
    )
    unused = sorted(set(exempt) - set(found.values()))
    assert not unused, f"ignore-decorators names {unused!r}, which no tool registration uses"


def test_every_tool_with_signature_hints_is_exempted_from_doc108():
    """Each @register_tool function carries `# noqa: DOC108` exactly when it needs one.

    ruff's `ignore-decorators` covers the D codes and stops there: pydoclint has no
    decorator-based exemption at all.
    So the DOC half of the same exemption is per function, and nothing in the config would
    notice a new tool missing it.

    A tool's signature type hints are load-bearing rather than decorative - the MCP SDK builds
    the advertised inputSchema from them, and a `bool` parameter with the hint removed is
    published to the model as a string - so the marker is the right answer and removing the
    hints is not.

    Asserted in both directions, because a marker on a tool that needs none is the same kind of
    inert configuration this test exists to catch.
    """
    import ast

    # Matched as a code within the marker, not as an exact string: the same markers carry
    # DOC101 and DOC103 too, and will carry DOC201 when that comes off the ignore list.
    marker = "DOC108"
    wrong = []
    # Every module, for the reason the test above gives.
    for path in sorted((REPO_ROOT / "johomu").glob("*.py")):
        module = path.name
        lines = path.read_text(encoding="utf-8").splitlines()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not any("register_tool" in ast.unparse(d) for d in node.decorator_list):
                continue
            args = node.args
            hinted = any(a.annotation for a in args.args + args.posonlyargs + args.kwonlyargs)
            noqa = re.search(r"#\s*noqa:\s*([\w,\s]+)", lines[node.lineno - 1])
            marked = marker in [c.strip() for c in noqa.group(1).split(",")] if noqa else False
            if hinted and not marked:
                wrong.append(f"{module}:{node.lineno} {node.name}: has signature type hints but no {marker!r}")
            if marked and not hinted:
                wrong.append(f"{module}:{node.lineno} {node.name}: carries {marker!r} but has no signature type hints")

    assert not wrong, "the per-tool half of the CS.6.14 exemption is out of step:\n  " + "\n  ".join(wrong)


def test_the_raises_markers_sit_on_real_exemptions():
    """A `# noqa` naming DOC502 or DOC503 appears only where the docstring has a reason to differ.

    This code documents what a caller can catch, which includes what its callees raise, and
    pydoclint only sees exceptions constructed literally in the body. That is a decision rather
    than a backlog, but pydoclint run on its own has no way to ignore a code project-wide, so it
    is expressed per function. A marker is only defensible where the exceptions the docstring
    names differ from those the body raises literally - a callee's exception documented, one
    raised and caught in the same body, a subclass raised where its base is documented - or the
    body has a raise pydoclint cannot resolve to a type: a bare `raise`, or `raise some_variable`.
    A marker anywhere else suppresses nothing today and would hide a real mismatch tomorrow.
    """
    import ast

    wrong = []
    for path in _every_python_file():
        if path.is_relative_to(REPO_ROOT / "tests"):
            continue
        lines = path.read_text(encoding="utf-8").splitlines()
        for node in ast.walk(ast.parse("\n".join(lines))):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            noqa = re.search(r"#\s*noqa:\s*([\w,\s]+)", lines[node.lineno - 1])
            codes = {c.strip() for c in noqa.group(1).split(",")} if noqa else set()
            if not {"DOC502", "DOC503"} & codes:
                continue
            docstring = ast.get_docstring(node) or ""
            section = re.search(r"^Raises:\n((?:    .*\n?)+)", docstring, re.MULTILINE)
            documented = set(re.findall(r"^    ([\w.]+):", section.group(1), re.MULTILINE)) if section else set()
            nested = {
                id(inner)
                for child in ast.walk(node)
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child is not node
                for inner in ast.walk(child)
            }
            own = [x for x in ast.walk(node) if isinstance(x, ast.Raise) and id(x) not in nested]
            raised = {ast.unparse(x.exc).split("(")[0] for x in own if x.exc}
            unresolvable = any(x.exc is None or isinstance(x.exc, ast.Name) for x in own)
            where = f"{path.relative_to(REPO_ROOT)}:{node.lineno} {node.name}"
            if not documented:
                wrong.append(f"{where}: marked DOC502/DOC503 but documents no exception")
            elif documented == raised and not unresolvable:
                wrong.append(
                    f"{where}: marked DOC502/DOC503 but the body raises exactly what the docstring "
                    f"documents, so there is nothing for the marker to suppress"
                )

    assert not wrong, "the propagated-exception markers are out of step:\n  " + "\n  ".join(wrong)


def test_every_security_marker_says_why():
    """A `# noqa` silencing a security rule (S) gives the reason the line is safe.

    The MCP server may face the internet, so a security finding is fixed or explained, never
    just silenced. A bare `# noqa: S608` tells the next reader nothing about whether anyone
    looked, which is the question the rule exists to make someone answer.

    A blanket `noqa`, on a line or file-wide, is refused by ruff itself (PGH004). What is left
    for this test is a coded marker with no reason, and a file-wide one naming an S rule, which
    has no line to give a reason on.
    """
    # Not after a backtick: prose quoting a marker, as this docstring does, is not one.
    marker = re.compile(r"(?<!`)#\s*noqa:\s*([A-Z]+\d+(?:\s*,\s*[A-Z]+\d+)*)(.*)$")
    file_wide = re.compile(r"(?<!`)#\s*(?:ruff|flake8)\s*:\s*noqa\s*:([^#]*)")
    bare = []
    checked = 0
    for path in _every_python_file():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            wide = file_wide.search(line)
            if wide and any(code.strip().startswith("S") for code in wide.group(1).split(",")):
                bare.append(f"{path.relative_to(REPO_ROOT)}:{number}: {line.strip()} (file-wide)")
            match = marker.search(line)
            if not match or not any(code.strip().startswith("S") for code in match.group(1).split(",")):
                continue
            checked += 1
            if not re.match(r"\s+-\s+\S", match.group(2)):
                bare.append(f"{path.relative_to(REPO_ROOT)}:{number}: {line.strip()}")
    assert checked, "found no security marker at all, so this check is not seeing what it protects"
    assert not bare, "these security markers give no reason, as `# noqa: S608 - why`:\n  " + "\n  ".join(bare)


def test_every_type_check_suppression_names_its_rule_and_says_why():
    """A `# pyright: ignore` names the rule it silences and gives the reason the line is right.

    A bare one silences every rule on its line, including one that has not fired yet, and a
    reasonless one tells the next reader nothing about whether anyone looked. A file-level
    `# pyright:` comment changing the mode or a rule has no line to give a reason on, so it is
    refused outright. `# type: ignore` is not checked here: `enableTypeIgnoreComments` is off,
    so pyright does not honour it and reports the finding regardless.
    """
    # Not after a backtick: prose quoting a marker, as this docstring does, is not one.
    marker = re.compile(r"(?<!`)#\s*pyright:\s*ignore(\[[^\]]*\])?(.*)$")
    file_level = re.compile(r"^\s*#\s*pyright:\s*(?!ignore)\S")
    wrong = []
    checked = 0
    for path in _every_python_file():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            where = f"{path.relative_to(REPO_ROOT)}:{number}: {line.strip()}"
            if file_level.search(line):
                wrong.append(f"{where} (file-level)")
            match = marker.search(line)
            if not match:
                continue
            checked += 1
            if not match.group(1) or match.group(1) == "[]":
                wrong.append(f"{where} (no rule)")
            elif not re.match(r"\s+-\s+\S", match.group(2)):
                wrong.append(f"{where} (no reason)")
    assert checked, "found no type-check suppression at all, so this check is not seeing what it protects"
    assert not wrong, "these type-check suppressions should read `# pyright: ignore[rule] - why`:\n  " + "\n  ".join(
        wrong
    )


def test_pyright_checks_every_python_file():
    """[tool.pyright]'s include covers every tracked Python file, the tests included.

    pyright checks what `include` names, and CI runs it with no paths so that list is the one in
    force. A new top-level module or directory outside it would go unchecked while the job
    reports clean.
    """
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    include = pyproject.get("tool", {}).get("pyright", {}).get("include")
    assert include, "could not find [tool.pyright] include in pyproject.toml"
    roots = [REPO_ROOT / entry for entry in include]
    files = _every_python_file()
    assert files, "found no Python file, so this check is not seeing what it protects"
    outside = [
        str(path.relative_to(REPO_ROOT))
        for path in files
        if not any(path == root or path.is_relative_to(root) for root in roots)
    ]
    assert not outside, "pyright's include misses these files:\n  " + "\n  ".join(outside)


def test_pydoclint_runs_over_every_python_file_outside_tests():
    """Every pydoclint command, in CI or in the docs, names paths that cover all the code but tests/.

    pydoclint is given paths rather than `.`, because tests/ is exempt and an --exclude regex is
    unanchored. A list of paths has holes by construction: a new top-level module or directory
    would be outside it, and its docstrings unchecked while the job reports clean. The docs
    repeat the command for a developer to run, so their copies are held to the same paths.
    """
    import shlex

    code = [
        path.relative_to(REPO_ROOT) for path in _every_python_file() if not path.is_relative_to(REPO_ROOT / "tests")
    ]
    assert code, "found no Python outside tests/, so this check is not seeing what it protects"
    runs = []
    for path, name, job in _workflow_jobs():
        for step in job.get("steps") or []:
            command = step.get("run") or ""
            if command.startswith("pydoclint "):
                runs.append((f"{path}:{name}", shlex.split(command)[1:]))
    assert runs, "no workflow step runs pydoclint, so its checks are not enforced"
    for document in ("AGENTS.md", "CONTRIBUTING.md", ".github/PULL_REQUEST_TEMPLATE.md"):
        commands = re.findall(
            r"\.venv/bin/pydoclint((?: [\w./-]+)+)", (REPO_ROOT / document).read_text(encoding="utf-8")
        )
        assert commands, f"{document} no longer gives the pydoclint command, so it has left this check"
        runs += [(document, command.split()) for command in commands]
    for where, targets in runs:
        missed = [str(path) for path in code if not any(path.is_relative_to(target) for target in targets)]
        assert not missed, f"{where} runs pydoclint over {targets}, which misses:\n  " + "\n  ".join(missed)


def _every_python_file():
    """Every Python file whose docstrings this project's conventions govern.

    Derived from `_tracked_files()` rather than walking the filesystem, for the reason given
    there: a scratch .py left under `tests/` on someone's machine is not a fact about this
    repository, and failing on one would report the wrong thing.

    This file is added back explicitly. `_tracked_files()` drops it because the checks that
    scan for a forbidden pattern would otherwise match the pattern's own definition here - but
    a docstring convention applies to this file exactly as it does to any other, and its own
    docstrings were part of the conversion these guards protect.

    Returns:
        list: every tracked .py path, sorted
    """
    # Every tracked .py, not an allow-list of directories. The allow-list named johomu/,
    # scripts/ and tests/ and so left johomu/cli.py - the entry point, and the largest single
    # module - outside all three docstring guards, which is how four untyped Returns entries
    # survived in it. A guard with a directory allow-list has a blind spot by construction.
    tracked = {path for path in _tracked_files() if path.suffix == ".py"}
    return sorted(tracked | {Path(__file__).resolve()})


def test_no_docstring_uses_the_reStructuredText_field_syntax():
    """Every docstring uses Google sections, not reST field lists.

    CS.6.3 is one format per project, and the linter cannot enforce it here: tests/ is exempt
    from D and DOC in pyproject.toml, so a `:param x:` under tests/ passes CI in silence. That is not
    hypothetical - three files under tests/ kept 43 reST fields through a conversion that was
    reported as covering the repository, and nothing failed.

    Checked against the docstrings themselves rather than the file text, so a string that
    merely contains a colon-prefixed word is not a false positive.
    """
    import ast

    fields = re.compile(r"^\s*:(param|type|returns?|rtype|raises|ivar|vartype)\b", re.MULTILINE)
    found = []
    for path in _every_python_file():
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            docstring = ast.get_docstring(node) or ""
            if fields.search(docstring):
                name = getattr(node, "name", "<module>")
                found.append(f"{path.relative_to(REPO_ROOT)}:{getattr(node, 'lineno', 0)} {name}")

    assert not found, (
        "these docstrings still use reST field lists; the project convention is Google sections:\n  "
        + "\n  ".join(found)
    )


def test_every_docstring_orders_its_sections_conventionally():
    """Sections appear in Google's own order: Args, Returns, Yields, Raises, Attributes.

    Neither pydocstyle nor pydoclint checks section order, so a docstring listing what it
    raises before what it takes passes every gate while reading backwards. That is not
    hypothetical: adding a missing `Args:` to a docstring that already had `Raises:` appends
    it, and 44 docstrings ended up that way in one pass before this test existed.
    """
    import ast

    order = ["Args", "Returns", "Yields", "Raises", "Attributes"]
    wrong = []
    for path in _every_python_file():
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            docstring = ast.get_docstring(node) or ""
            found = [m.group(1) for m in re.finditer(r"^(\w+):\s*$", docstring, re.MULTILINE) if m.group(1) in order]
            if found != sorted(found, key=order.index):
                name = getattr(node, "name", "<module>")
                wrong.append(f"{path.relative_to(REPO_ROOT)}:{getattr(node, 'lineno', 0)} {name}: {found}")

    assert not wrong, (
        "these docstrings list their sections out of order; the convention is "
        + ", ".join(order)
        + ":\n  "
        + "\n  ".join(wrong)
    )


def test_every_returns_entry_carries_a_type():
    """Every `Returns:` entry starts with a type, as this project's convention requires.

    The code is largely unannotated, so the docstring is the only place a return type is
    written down - which is why `arg-type-hints-in-docstring` is True in pyproject.toml. pydoclint
    enforces that for *arguments* (DOC109, DOC110) but has no equivalent for the return, so a
    `Returns:` entry with no type passes every gate.

    It went unnoticed until a reviewer read one: twelve entries under tests/ had prose where a
    type belonged, and two of those had a type mangled into the prose - "str the correct
    nodeid" and "str, the nodeid" - which reads as a type to a human and as neither to a parser.
    """
    import ast

    typed = re.compile(r"^[\w\.\[\], |]+(\s+or\s+[\w\.]+)*:\s+\S")
    wrong = []
    for path in _every_python_file():
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            docstring = ast.get_docstring(node) or ""
            section = re.search(r"^Returns:\n((?:    .*\n?)+)", docstring, re.MULTILINE)
            if not section:
                continue
            first = section.group(1).splitlines()[0].strip()
            if not typed.match(first):
                wrong.append(f"{path.relative_to(REPO_ROOT)}:{node.lineno} {node.name}: {first[:60]!r}")

    assert not wrong, (
        "these Returns entries do not start with a type, which for unannotated code is the only "
        "place the return type is recorded:\n  " + "\n  ".join(wrong)
    )


def test_no_docstring_repeats_a_section_header():
    """No docstring carries the same Google section header twice.

    A second ``Raises:`` is not a style nit: pydocstyle and pydoclint both read the first
    section and stop, so the duplicate is invisible to every check while a human reader sees
    two contradictory lists. Both instances this catches were introduced by a script that
    appended a section without noticing the docstring already had one, and were found in
    review rather than by CI - which is what this test is here to change.
    """
    import ast

    duplicated = []
    for path in _every_python_file():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            docstring = ast.get_docstring(node) or ""
            for section in ("Args", "Returns", "Raises", "Yields", "Attributes"):
                count = len(re.findall(rf"^\s*{section}:\s*$", docstring, re.MULTILINE))
                if count > 1:
                    name = getattr(node, "name", "<module>")
                    duplicated.append(f"{path.name}:{getattr(node, 'lineno', 0)} {name}: {count}x '{section}:'")

    assert not duplicated, (
        "these docstrings repeat a section header, so everything after the first is ignored:\n  "
        + "\n  ".join(duplicated)
    )


def _module_constant(relative, name):
    """The value of a module-level constant, read without importing the module.

    Parsed rather than imported: importing a collector runs its module body and pulls in its
    dependencies, which a hygiene check has no business doing, and the MCP modules are
    optional at runtime so importing them here would make this test depend on an extra.

    Args:
        relative (str): module path relative to the repository root
        name (str): the constant's name

    Returns:
        object: the constant's literal value
    """
    import ast

    tree = ast.parse((REPO_ROOT / relative).read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in node.targets
        ):
            try:
                return ast.literal_eval(node.value)
            except (ValueError, TypeError) as exc:
                # Turning a constant into a computed expression is a legitimate change.
                # Failing here with a raw traceback would report that Python could not
                # evaluate something, rather than which constant this check can no longer
                # read and what to do instead.
                raise AssertionError(
                    f"{relative} declares {name} as a computed expression rather than a "
                    f"literal ({exc}), so it cannot be read without importing the module. "
                    f"Keep it literal, or drop it from DOCUMENTED_CONSTANTS and guard the "
                    f"documented figure another way"
                ) from exc
    raise AssertionError(f"{relative} declares no module-level {name}")


def test_every_documented_constant_matches_its_source():
    """A figure stated in a document must still match the constant that owns it.

    These copies are all correct at the time of writing, which is the argument for the test
    rather than against it: the failure mode is not a wrong number today but a right one that
    silently stops being right, leaving two documents describing the same behaviour
    differently and no way for a reader to tell which is current.

    Reported as a collected list rather than one assertion per row, so a floor change that
    invalidates four copies shows all four instead of hiding three behind the first.
    """
    stale = []
    for doc, module, name, render in DOCUMENTED_CONSTANTS:
        expected = render(_module_constant(module, name))
        text = re.sub(r"\s+", " ", (REPO_ROOT / doc).read_text(encoding="utf-8"))
        if expected not in text:
            stale.append(f"{doc} no longer states {expected!r}, which {module} sets in {name}")
    assert not stale, "documented figures no longer match their source:\n  " + "\n  ".join(stale)


def test_the_lock_gives_every_runtime_package_one_version():
    """The .deb's one venv serves every supported Python, so the lock must not fork it.

    uv resolves for every Python in requires-python and may lock a package at a different
    version for each, which is fine for a venv built per interpreter. The .deb is not: its
    venv is built once, by whichever interpreter the build host has, and installed on every
    supported minor. A forked runtime package would let the build host decide which version
    every target gets - which is how a package built on 3.12 once shipped versions needing
    3.11 to targets the package still accepted on 3.10. Dev dependencies may fork freely.

    The walk follows dependency edges, and the extras an edge asks for (``pyjwt[crypto]`` is
    how ``cryptography`` arrives), without evaluating markers, so it may count a package only
    some platforms install; that errs towards failing, never towards silence.
    """
    with open(REPO_ROOT / "uv.lock", "rb") as handle:
        lock = tomllib.load(handle)
    versions = {}
    # name -> (plain dependency edges, {extra: edges}); each edge is (name, extras it asks for)
    graph = {}
    for package in lock["package"]:
        versions.setdefault(package["name"], set()).add(package["version"])
        plain, extras = graph.setdefault(package["name"], (set(), {}))
        plain.update((dep["name"], tuple(dep.get("extra", ()))) for dep in package.get("dependencies", ()))
        for extra, deps in package.get("optional-dependencies", {}).items():
            extras.setdefault(extra, set()).update((dep["name"], tuple(dep.get("extra", ()))) for dep in deps)
    project = _pyproject()["project"]["name"]
    assert project in graph, f"uv.lock has no entry for {project!r} - is it the lock for this project?"
    seen, pending = set(), [(project, ())]
    while pending:
        node = pending.pop()
        if node in seen:
            continue
        seen.add(node)
        name, wanted = node
        plain, extras = graph.get(name, (set(), {}))
        pending.extend(plain)
        for extra in wanted:
            pending.extend(extras.get(extra, ()))
    runtime = {name for name, _ in seen}
    forked = {name: sorted(versions[name]) for name in runtime if len(versions[name]) > 1}
    assert not forked, (
        "uv.lock locks these runtime packages at more than one version, by Python version, so "
        "the .deb would ship whichever the build host's interpreter picks. Cap them in "
        "pyproject.toml at a version every supported Python can use:\n  "
        + "\n  ".join(f"{name}: {', '.join(found)}" for name, found in sorted(forked.items()))
    )


def test_every_dynamic_tag_value_in_a_header_is_escaped():
    """No `influx_header` may be built from a computed value without escaping it.

    Line protocol gives a tag value's spaces, commas and equals signs structural meaning, and
    has no escape for a newline at all - so an unescaped value can silently truncate a point
    or forge a second one. Every source that builds a header from data therefore passes it
    through ``escape_key_or_tag_value()``.

    Written as a sweep because remembering did not work: Hue, MyEnergi and Nuki were all done
    in one pass and Speedtest's own header was missed, because its value comes from the OS
    rather than from configuration and so did not look like input. It was found in review,
    not here, which is the argument for the check existing at all.

    Scoped to the enclosing function rather than the single line, deliberately. The heartbeat
    builds its tag string over several lines and splices the finished string into the header,
    which a line-level check flags as a false positive - and an over-broad guard is one
    someone eventually switches off wholesale, which costs more than it ever caught. Asking
    "does this function escape anything at all?" allows that shape while still catching a
    value interpolated straight into the header, which is the bug that actually happened.
    """
    import ast

    offenders = []
    for path in _tracked_files():
        if path.suffix != ".py" or "tests" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            body = ast.dump(node)
            # Does this function assign a header built by interpolation at all?
            builds_header = any(
                isinstance(inner, ast.Assign)
                and any(
                    (isinstance(t, ast.Attribute) and t.attr == "influx_header")
                    or (isinstance(t, ast.Name) and t.id == "influx_header")
                    for t in inner.targets
                )
                and isinstance(inner.value, ast.JoinedStr)
                and any(isinstance(v, ast.FormattedValue) for v in inner.value.values)
                for inner in ast.walk(node)
            )
            if builds_header and "escape_key_or_tag_value" not in body:
                offenders.append(f"{path.relative_to(REPO_ROOT)}:{node.lineno}: {node.name}()")
    assert not offenders, (
        "these functions build an influx_header by interpolation without escaping anything, so "
        "a space, comma or newline in the value would corrupt or split the point:\n  " + "\n  ".join(offenders)
    )


# A ::-qualified reference is a promise that `pytest <it>` works from the repository root, so the
# prefix is part of the nodeid rather than decoration.
TESTS_DIR = "tests/"


def _test_index():
    """Index every test under `tests/`, keeping enough structure to judge a reference runnable.

    Parsed rather than imported: importing the suite to inspect it would run module-level
    fixtures and make this check depend on the rest of the suite being importable, which is
    exactly when a documentation reference most needs verifying.

    Files are keyed by their path relative to `tests/`, not by basename, because
    `tests/integration/` holds a suite too: collapsing to the basename would both reject a
    correct reference into a subdirectory and accept one naming a file that does not exist at
    the path it gives. Only `Test`-prefixed classes are indexed, because those are the ones
    pytest collects - `pytest tests/test_mqtt.py::_FakeReasonCode` is an error, so accepting a
    reference to a helper class would be this check certifying something it cannot run.

    Returns:
        tuple: ``(bare test names, complete nodeids, {nodeid missing its class: class})``
    """
    import ast

    bare, nodeids, owner = set(), set(), {}
    root = REPO_ROOT / "tests"
    for path in sorted(root.rglob("test_*.py")):
        relative = path.relative_to(root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                bare.add(node.name)
                nodeids.add(f"{relative}::{node.name}")
            elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                nodeids.add(f"{relative}::{node.name}")
                for member in node.body:
                    if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and member.name.startswith("test_"):
                        bare.add(member.name)
                        nodeids.add(f"{relative}::{node.name}::{member.name}")
                        owner[f"{relative}::{member.name}"] = node.name
    return bare, nodeids, owner


def _recovered_nodeid(token, nodeids):
    """The real nodeid for a reference whose test exists but whose path is wrong.

    `tests/test_mqtt_streaming.py::test_x` names a real test at a path it does not live at,
    because that file is under `tests/integration/`. Matching the filename *and* the rest of the
    nodeid distinguishes that from a test which genuinely does not exist, which matters because
    the two deserve opposite messages: one is a path to correct, the other an invariant left
    guarded by nothing.

    Args:
        token (str): the reference as written in the document
        nodeids (set): every complete nodeid, relative to `tests/`

    Returns:
        str or None: the correct nodeid, or None where no single file carries that test
    """
    filename, _, rest = token.partition("::")
    tail = f"{filename.split('/')[-1]}::{rest}"
    matches = {known for known in nodeids if known.split("/")[-1] == tail}
    return f"{TESTS_DIR}{matches.pop()}" if len(matches) == 1 else None


def _suggested_nodeid(token, nodeids, owner):
    """Rebuild `token` as a nodeid under `tests/`, completed as far as the index allows.

    Three degrees of help, best first: the real path where the test can be found, the missing
    class where the path is right but the nodeid is a bare method, and otherwise the whole token
    prefixed. That last case runs when the filename is unknown or sits in two subtrees, so any
    directory the author wrote is the only evidence left of where they meant - discarding it
    would answer an unresolvable reference with a suggestion less likely to run than what they
    had.

    Args:
        token (str): the reference as written in the document
        nodeids (set): every complete nodeid, relative to `tests/`
        owner (dict): class owning each nodeid written without one

    Returns:
        str: the nodeid to suggest
    """
    recovered = _recovered_nodeid(token, nodeids)
    if recovered:
        return recovered
    unprefixed = token[len(TESTS_DIR) :] if token.startswith(TESTS_DIR) else token
    if unprefixed in owner:
        return f"{TESTS_DIR}{unprefixed.replace('::', '::' + owner[unprefixed] + '::', 1)}"
    return f"{TESTS_DIR}{token}"


def _classify(token, where, bare, nodeids, owner):
    """Judge one reference, saying which way it fails and what to write instead.

    The two verdicts are deliberately not interchangeable. **missing** means no such test
    exists, so the invariant it stood in for is now guarded by nothing - the failure this whole
    check is for. **unrunnable** means the test is there but the reference cannot be run at it,
    which is a correction to the document and nothing more. Reporting the second as the first
    would tell a reader an invariant had lost its guard when it had not.

    Args:
        token (str): the reference as written
        where (str): the document or documents carrying it, already rendered
        bare (set): every test name
        nodeids (set): every complete nodeid, relative to `tests/`
        owner (dict): class owning each nodeid written without one

    Returns:
        tuple: ``(None | "missing" | "unrunnable", message)``
    """
    if "::" not in token:
        # A bare name claims only that the test exists, so there is no path to get wrong.
        return (None, "") if token in bare else ("missing", f"`{token}` in {where} is not a test")
    if not token.startswith(TESTS_DIR):
        return "unrunnable", (
            f"`{token}` in {where} is not a path pytest can find from the repository "
            f"root - write `{_suggested_nodeid(token, nodeids, owner)}`"
        )
    nodeid = token[len(TESTS_DIR) :]
    if nodeid in nodeids:
        return None, ""
    if nodeid in owner:
        qualified = nodeid.replace("::", "::" + owner[nodeid] + "::", 1)
        return "unrunnable", (f"`{token}` in {where} is not one pytest can collect - write `{TESTS_DIR}{qualified}`")
    recovered = _recovered_nodeid(token, nodeids)
    if recovered:
        return "unrunnable", f"`{token}` in {where} is that test at the wrong path - write `{recovered}`"
    return "missing", f"`{token}` in {where} is not a test"


def test_every_named_guard_exists():
    """A test named in the documentation must still be a test, or the reference is worse than none.

    `AGENTS.md` omits an invariant that CI already guarantees and names the guard where the
    invariant would have been, so that deleting the guard leaves a reference to something that
    no longer exists rather than silence. That only works while the reference resolves: a
    renamed test turns the pointer back into the silence it was meant to replace, and does it
    invisibly, because a wrong name reads exactly like a right one.

    Two forms are allowed, and the difference is what the reference claims to be.

    A `::`-qualified reference claims to be a **pytest nodeid**, so it must be one you can
    actually run from the repository root - correctly pathed under `tests/`, and carrying the
    owning class where the test is a method. Any omission means a reader who copies the pointer
    to go and look at the guard gets a collection error rather than the guard. The failure says
    what to write instead.

    A bare `test_name` claims only that a test by that name exists, which is what prose wants
    when it names a file once and then several of its tests - three full nodeids in one sentence
    is unreadable, and the existence check is no weaker for the shorter form.

    A failure names every document carrying the stale reference, not the first one found, so a
    rename that invalidates three copies shows all three instead of hiding two behind the first.
    """
    bare, nodeids, owner = _test_index()
    # Every document a token appears in, not just the first. A guard named in `AGENTS.md` and
    # again in the architecture layer is the expected case rather than an exotic one, and
    # reporting one site at a time means fixing one and being told about the next on the
    # following run.
    referenced = {}
    for relative in sorted(p.relative_to(REPO_ROOT) for p in _tracked_files() if p.suffix == ".md"):
        text = (REPO_ROOT / relative).read_text(encoding="utf-8")
        pattern = r"`((?:[\w/]+/)?[A-Za-z_][A-Za-z0-9_]*\.py(?:::[A-Za-z_][A-Za-z0-9_]*)+|test_[a-z0-9_]+)`"
        for match in re.finditer(pattern, text):
            token = match.group(1)
            # A bare `test_foo.py` names a file, not a test, so it makes no claim to check here.
            if not token.endswith(".py"):
                referenced.setdefault(token, set()).add(str(relative))

    missing, unrunnable = [], []
    for token, documents in sorted(referenced.items()):
        bucket, message = _classify(token, ", ".join(sorted(documents)), bare, nodeids, owner)
        if bucket == "missing":
            missing.append(message)
        elif bucket == "unrunnable":
            unrunnable.append(message)

    assert referenced, "found no test references in any tracked document - the scan is not working"
    assert not missing, (
        "these documents name a test that does not exist, so the reference resolves to nothing "
        "and the invariant it stands in for is now guarded by neither:\n  " + "\n  ".join(missing)
    )
    assert not unrunnable, (
        "these references are not nodeids you can run from the repository root, so a reader "
        "following one gets a collection error:\n  " + "\n  ".join(unrunnable)
    )


# The one sanctioned way to put a collection into a message. Anything else joining one
# into a `raise` is the shape of two real defects written two days apart.
VALUE_RENDERER = "render_values"
RENDERER_HOME = Path("johomu") / "general.py"

# The rule covers feature code: the package and the entry point.
PRODUCT_CODE_ROOTS = ("johomu",)


#: Lists a module gathers messages in before raising them joined together.  A message built
#: here ends up in the raise just as surely as one built inside it, and the raise itself
#: then joins prose, so it is the append the guard has to look at.
MESSAGE_LISTS = frozenset({"errors", "problems", "failures", "reasons"})


def _adds_to_a_message_list(node):
    """Whether a node appends to one of the lists in ``MESSAGE_LISTS``.

    Args:
        node (ast.AST): any node

    Returns:
        bool: true for ``errors.append(...)`` and the like
    """
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "append"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in MESSAGE_LISTS
    )


def _joins_inside_raises(source):
    """Find collections joined straight into the message of a raise.

    Parsed rather than pattern-matched, because the shape spans lines and nests inside an
    f-string. Scoped to ``raise`` deliberately: the same call in a query builder is
    correct - ``' AND '.join(where)`` assembles InfluxQL, and quoting it would break the
    query - so a rule over every join would be noise, and noise is what gets a guard
    switched off.

    Args:
        source (str): the module's text

    Returns:
        list: ``(line, expression)`` for each offending join
    """
    found = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Raise) or _adds_to_a_message_list(node)):
            continue
        for piece in ast.walk(node):
            if not isinstance(piece, ast.JoinedStr):
                continue
            for call in ast.walk(piece):
                if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "join":
                    found.append((call.lineno, ast.unparse(call)))
    return found


def _collection_constants(tree):
    """Return the module-level names bound to a collection literal.

    Args:
        tree (ast.Module): the parsed module

    Returns:
        set: the names
    """
    names = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        value = node.value
        built = (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id in ("frozenset", "set", "list", "tuple", "dict")
        )
        if isinstance(value, (ast.List, ast.Tuple, ast.Set, ast.Dict)) or built:
            names.update(target.id for target in node.targets if isinstance(target, ast.Name))
    return names


def _collections_inside_raises(source, imported=()):
    """Find collection constants interpolated straight into the message of a raise.

    The other half of the join check. ``f"must be one of {SOME_TUPLE}"`` renders a Python
    tuple repr into a message a user reads, with the same two failure modes the renderer
    exists for, and the join detector cannot see it because there is no join.

    Args:
        source (str): the module's text
        imported (iterable): collection names this module imports from another of ours

    Returns:
        list: ``(line, name)`` for each offending interpolation
    """
    tree = ast.parse(source)
    collections = _collection_constants(tree) | set(imported)
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Raise):
            continue
        for piece in ast.walk(node):
            if not isinstance(piece, ast.FormattedValue):
                continue
            if isinstance(piece.value, ast.Name) and piece.value.id in collections:
                found.append((piece.lineno, piece.value.id))
    return found


def test_every_collection_interpolated_into_an_error_is_rendered_safely():
    """A collection *interpolated into* an error message goes through ``render_values``.

    **What this does and does not cover**, because the boundary is a judgement the guard
    cannot make and the docstring should not pretend otherwise.

    It covers a collection interpolated into an f-string inside a ``raise`` - a list of
    identifiers, field keys, device names, bridge names - which is where both real
    defects were. Two shapes: a bare ``", ".join(...)``, and a name bound to a collection
    constant, resolved across modules because the three sites review found had imported
    theirs from another module and a per-module view could not see them.

    It does not cover a collection built inline in the message, or one arriving through a
    parameter, because neither is recognisable from the raise itself.

    It does not cover ``raise ConfigError("; ".join(errors))``, where the items are
    prose we wrote: "mqtt.broker_host is required for MQTT-based sources". Rendering
    those would quote whole sentences, which is worse to read and protects nothing,
    because the external values inside them are already quoted at the point each
    sentence was built. Eight such sites exist and all of them are correct as they are.

    Telling a list of values from a list of sentences is not something an AST can do, so
    the guard covers the shape that goes wrong and this docstring is the record of the
    shape it deliberately leaves alone.

    Two problems, one rule, for what it does cover. A value may not be a string - mapping keys read from YAML need
    not be - so sorting a mixed collection raises ``TypeError`` while reporting bad input,
    turning a message into a crash. And a value may not be ours: field keys come back from
    InfluxDB, device names from a control document, bridge names from settings, and any of
    them can carry a newline that writes its own line into the journal and into a connected
    client's output.

    This exists as a test rather than as prose because the prose already existed. The rule
    is in AGENTS.md, and two distinct defects of exactly this shape were written two days
    apart anyway - the second after the first had been found and fixed. The judgement the
    rule asks for at each call site is "is this value external", and that judgement is what
    keeps going wrong, so the rule here needs none: every collection is rendered the same
    way whether it came from InfluxDB or from a constant two lines up.
    """
    # general.py is scanned like every other module. An earlier version excluded the
    # whole file because it defines the renderer, which would have left a permanent
    # hole: a collection interpolated into a raise there would never have been checked.
    # The helper needs no exemption anyway - its own join is not inside a raise, so the
    # detector never looks at it.
    candidates = [
        path for path in _modules_that_carry_a_header() if path.relative_to(REPO_ROOT).parts[0] in PRODUCT_CODE_ROOTS
    ]
    # A guard that searched nothing looks identical to a clean tree.
    assert len(candidates) >= 15, f"only found {len(candidates)} module(s) to check, so discovery is broken"

    trees = {path: ast.parse(path.read_text(encoding="utf-8")) for path in candidates}
    # Resolved across modules, because the collection that went wrong here was imported:
    # BUILT_IN_SAFE_STATES is defined in controls.py and interpolated raw in two others,
    # which a per-module view cannot see at all.
    constants_by_module = {
        ".".join(path.relative_to(REPO_ROOT).with_suffix("").parts): {
            name: True for name in _collection_constants(tree)
        }
        for path, tree in trees.items()
    }

    offenders = []
    for path in candidates:
        relative = path.relative_to(REPO_ROOT)
        text = path.read_text(encoding="utf-8")
        for line, expression in _joins_inside_raises(text):
            offenders.append(f"{relative}:{line}  {expression}")
        imported = _imported_names(trees[path], constants_by_module)
        for line, name in _collections_inside_raises(text, imported):
            offenders.append(f"{relative}:{line}  {{{name}}}")
    assert not offenders, (
        f"these raise a message built with a bare join; use {VALUE_RENDERER}() so a "
        f"non-string value cannot crash the report and a newline cannot forge a log "
        f"line:\n  " + "\n  ".join(offenders)
    )


def test_the_renderer_the_guard_points_at_actually_exists():
    """Guards the guard: a renamed helper would leave the message above naming nothing.

    Resolved as an attribute rather than searched for as text. The first version of this
    test asked whether the string "render_values" appeared anywhere in the module, which
    a comment or a docstring mentioning the old name satisfies perfectly well after the
    function itself has gone - so it would have kept passing while the message it
    protects pointed at nothing.
    """
    import johomu.general

    renderer = getattr(johomu.general, VALUE_RENDERER, None)
    assert callable(renderer), (
        f"the guard's message tells people to use {VALUE_RENDERER}(), but {RENDERER_HOME} defines no such callable"
    )


class TestTheCollectionGuardActuallyDetects:
    """Guards the guard.

    The check above passes because the tree is clean, which is indistinguishable from a
    detector that never matches anything. These exercise the detector directly, on source
    written for the purpose, so a broken matcher fails here rather than silently
    approving the tree for ever.

    **Fixture source must parse on the oldest supported interpreter**, which means an
    f-string here may not reuse its own quote character: ``f"{" AND ".join(w)}"`` is PEP
    701 and legal only from 3.12, so the outer and inner quotes always differ below. This
    cannot be caught locally - a newer interpreter accepts it, and ``ast.parse``'s
    ``feature_version`` does not reject it either - so the version matrix in CI is the
    only thing that sees it. It has already caught it once.
    """

    def test_a_bare_join_in_a_raise_is_found(self):
        found = _joins_inside_raises("def f(xs):\n    raise ValueError(f'bad: {\", \".join(xs)}')\n")
        assert len(found) == 1

    def test_a_join_spanning_lines_is_found(self):
        source = 'def f(xs):\n    raise ValueError(\n        f"bad: "\n        f"{chr(44).join(xs)}"\n    )\n'
        assert len(_joins_inside_raises(source)) == 1

    def test_a_join_outside_a_raise_is_left_alone(self):
        # The query builders do this and must keep doing it: ' AND '.join(where) assembles
        # InfluxQL, and quoting the pieces would break the query rather than protect it.
        assert _joins_inside_raises("def f(w):\n    return f'WHERE {\" AND \".join(w)}'\n") == []

    def test_a_join_in_a_log_call_is_left_alone(self):
        # Out of scope, and not because logging is inherently safe - the example below
        # proves it is not, since the join happens before the argument is ever deferred.
        # It is out of scope because logging call sites were not measured or converted in
        # this change, so guarding them would fail on correct code. One genuinely unsafe
        # log site was found by review and fixed by hand (philipshue's write failure,
        # which joins strings the bridge wrote); the rest were left, and widening the
        # guard to logging needs that measurement doing first.
        assert _joins_inside_raises("def f(xs):\n    logging.warning(f'{\", \".join(xs)}')\n") == []

    def test_a_join_in_a_message_gathered_for_a_raise_is_found(self):
        # Messages gathered in a list and raised joined together: the raise joins our prose,
        # so the bare join is in the append, where the guard once could not see it.
        source = "def f(xs):\n    errors = []\n    errors.append(f'bad: {\", \".join(xs)}')\n"
        assert len(_joins_inside_raises(source)) == 1

    def test_a_join_appended_to_any_other_list_is_left_alone(self):
        assert _joins_inside_raises("def f(w, xs):\n    where.append(f'{\" OR \".join(xs)}')\n") == []

    def test_the_sanctioned_renderer_is_not_flagged(self):
        assert _joins_inside_raises("def f(xs):\n    raise ValueError(f'bad: {render_values(xs)}')\n") == []

    def test_the_report_names_the_line_and_the_expression(self):
        line, expression = _joins_inside_raises("\n\ndef f(xs):\n    raise ValueError(f'{\", \".join(xs)}')\n")[0]
        assert line == 4
        assert "join" in expression


# The one module allowed to import subprocess. Everything else goes through
# johomu.process.run_command, whose protections (no shell, an allow-listed
# environment, a mandatory timeout, a capped read) are worth nothing if a single call
# site opts out.
PROCESS_HELPER = Path("johomu") / "process.py"


def _imports_subprocess(source):
    """Whether a module imports subprocess, in any of the forms Python allows.

    Parsed rather than pattern-matched. The first version was a regex anchored at the
    start of a line, which `import os, subprocess` walked straight past - a guard with a
    bypass is worse than none, because it reads as enforcement while providing none. The
    grammar already knows what an import is, so ask it.

    Args:
        source (str): the module's text

    Returns:
        bool: True if subprocess is imported by any spelling
    """
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            if any(alias.name == "subprocess" or alias.name.startswith("subprocess.") for alias in node.names):
                return True
        elif isinstance(node, ast.ImportFrom):
            if node.module == "subprocess" or (node.module or "").startswith("subprocess."):
                return True
    return False


def test_only_the_process_helper_starts_a_process():
    """Shipped code reaches subprocess through johomu.process, never directly.

    This is the guard that makes the helper real. Before it existed the credential CLI
    called ``subprocess.run`` four times, each inheriting the caller's whole environment
    with no timeout, and the next author would have copied the nearest example. Prose
    saying "use the helper" fails silently the first time someone does not read it.

    Tests are excluded: they legitimately spawn processes to probe what the platform
    does, and ``tests/test_process.py`` in particular has to, because what it asserts
    only exists at the boundary.
    """
    candidates = [
        path
        for path in _modules_that_carry_a_header()
        if path.relative_to(REPO_ROOT).parts[0] in PRODUCT_CODE_ROOTS and path.relative_to(REPO_ROOT) != PROCESS_HELPER
    ]
    # A guard that searched nothing looks identical to a clean tree.
    assert len(candidates) >= 15, f"only found {len(candidates)} module(s) to check, so discovery is broken"

    offenders = [
        str(path.relative_to(REPO_ROOT)) for path in candidates if _imports_subprocess(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, (
        f"these modules import subprocess directly instead of using johomu.process.run_command: {', '.join(offenders)}"
    )


@pytest.mark.parametrize(
    "source",
    [
        "import subprocess",
        "import os, subprocess",
        "import subprocess as sp",
        "import os, subprocess as sp",
        "from subprocess import run",
        "from subprocess import run as r",
        "def f():\n    import subprocess\n",
    ],
)
def test_the_subprocess_guard_sees_every_import_spelling(source):
    """The guard must not be dodgeable by how the import is written.

    `import os, subprocess` slipped past the first version, which anchored a regex at the
    start of a line. Parametrised over every form Python accepts, including one nested in
    a function, because a guard with a known bypass reads as enforcement and provides
    none.
    """
    assert _imports_subprocess(source), f"not detected: {source!r}"


def test_the_subprocess_guard_does_not_fire_on_unrelated_imports():
    """Guards the guard: something matching everything would pass the check above while
    reporting every module in the tree as an offender."""
    assert not _imports_subprocess("import os\nfrom pathlib import Path\nsubprocess = None\n")


def _bound_names(target):
    """Yield every name a single assignment target binds.

    Recursive because a target nests: `A, (B, *rest) = ...` binds three names, and reading
    only `ast.Name` at the top would report the whole statement as binding nothing.

    Args:
        target (ast.AST): one element of an assignment's `targets`

    Yields:
        str: each bound name
    """
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, ast.Starred):
        yield from _bound_names(target.value)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for element in target.elts:
            yield from _bound_names(element)


def _module_level_rebindings(source):
    """Return every module-level name this source assigns, defines or classes twice.

    Imports are deliberately not counted, and neither is a function or class redefinition
    that shadows an import: ruff already reports both as F811, and ruff is a required
    check here, so counting them again would put two failures on one fault. What F811 does
    *not* see is a plain assignment rebound - `X = re.compile(...)` twice - which is the
    case this exists for. Verified by probing ruff rather than assumed.

    Only the module's own top-level statements, so a name defined once in each arm of an
    `if TYPE_CHECKING:` or a `try/except ImportError` is not reported: those are one binding
    chosen at runtime, which is the normal way to write them.

    Args:
        source (str): the module's source text

    Returns:
        set: the rebound names, empty when every top-level name is bound once
    """
    names = []
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                names.extend(_bound_names(target))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.append(node.target.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(node.name)
    return {name for name, count in Counter(names).items() if count > 1}


def test_no_module_binds_a_top_level_name_twice():
    """A shadowed module-level name is invisible in review and can disable a check.

    `_DURATION_RE` was defined twice in johomu/mcp_read.py: a `^\\d+[smhdw]$` validator for
    the `group_by` interval, and 500 lines later a `(?:\\d+[wdhms])+` parser for retention
    strings. The second won at import time, so the validator silently became a prefix match
    on a value interpolated into `GROUP BY time(...)`, and `1h);DROP MEASUREMENT x` passed it.

    Neither definition is wrong to read. That is the whole problem: review sees two correct
    constants, never the pair, and the test suite went on passing because every case it
    checked failed at the first character rather than at the prefix. A machine comparing
    names across the file is the only reader that sees it.

    Covers tests too, where a redefined `def test_...` replaces the first one and takes it
    out of the run without failing anything.
    """
    offenders = {}
    for path in _every_python_file():
        rebound = _module_level_rebindings(path.read_text(encoding="utf-8"))
        if rebound:
            offenders[path] = rebound
    assert not offenders, "module-level names bound twice: " + "; ".join(
        f"{path}: {', '.join(sorted(names))}" for path, names in sorted(offenders.items())
    )


@pytest.mark.parametrize(
    "source",
    [
        "X = 1\nX = 2\n",
        "def f():\n    pass\n\n\ndef f():\n    pass\n",
        "class C:\n    pass\n\n\nclass C:\n    pass\n",
        "X: int = 1\nX: int = 2\n",
        "import re\nX = re.compile('a')\nX = re.compile('b')\n",
        "X, Y = 1, 2\nX = 3\n",
        "X, (Y, *Z) = 1, (2, 3)\nZ = 4\n",
        "X = Y = 1\nY = 2\n",
    ],
)
def test_the_rebinding_guard_sees_each_kind_of_definition(source):
    """A constant, a function, a class, an annotated assignment and a destructured one.

    The real case was a plain constant, but a redefined function or class disappears the same
    way, and a guard that only looked at assignments would report a file as clean while one of
    its tests never ran.

    Destructuring is here because reading only the top-level `ast.Name` of a target sees no
    names at all in `X, Y = ...`, so the statement would look like it bound nothing and every
    later rebinding of X would go unreported. Nested and starred targets bind names too.
    """
    assert _module_level_rebindings(source), f"not detected: {source!r}"


@pytest.mark.parametrize(
    "source",
    [
        "X = 1\nY = 2\n",
        "def f():\n    x = 1\n    x = 2\n",
        "try:\n    import fast as impl\nexcept ImportError:\n    import slow as impl\n",
        "import typing\nif typing.TYPE_CHECKING:\n    X = 1\nelse:\n    X = 2\n",
        "class C:\n    X = 1\n\n\nclass D:\n    X = 2\n",
        "import os\nimport os\n",
        "from a import parse\n\n\ndef parse():\n    pass\n",
    ],
)
def test_the_rebinding_guard_leaves_legitimate_code_alone(source):
    """Guards the guard: one that fired on these would be switched off within a day.

    A local rebound inside a function, the same name bound in each arm of a try/except or a
    TYPE_CHECKING split, and the same attribute name on two classes are all normal. Only a
    module's own top-level statements count.

    The last two are real faults that this guard deliberately does not report, because
    ruff already reports both as F811 and is a required check. Two failures for
    one fault teaches people to read neither. Probed against ruff rather than assumed:
    it flags a repeated import and a function shadowing one, and stays silent on a repeated
    assignment, which is the gap this fills.
    """
    assert not _module_level_rebindings(source), f"false positive: {source!r}"


def test_every_source_declares_a_minimum_interval():
    """A source must say how often anything may go live to it, rather than inheriting a guess.

    The base class leaves ``MINIMUM_INTERVAL`` as None, which falls back to the operator's
    collection ``interval``. That is a safe answer and a poor one: the interval is how often
    *this* operator wants data, and says nothing about what the far end tolerates. Someone
    polling a free public API every six hours has not thereby decided it may be asked every
    six hours.

    So the fallback exists for a source under development, and shipping one without a number
    fails here. The value is a judgement about somebody else's endpoint, which is exactly the
    kind of decision that should be made deliberately rather than inherited.
    """
    from johomu.general import known_sources, source_class

    missing = sorted(source for source in known_sources() if source_class(source).MINIMUM_INTERVAL is None)
    assert not missing, (
        f"these sources inherit the interval fallback instead of declaring a minimum interval: "
        f"{', '.join(missing)}. Set MINIMUM_INTERVAL on each class, with the reasoning beside it"
    )


def test_every_source_declares_a_default_max_age():
    """A source must say how long its readings stay worth acting on.

    Deliberately separate from ``MINIMUM_INTERVAL``, and the first attempt derived one from
    the other, which is wrong in both directions. Nuki's minimum interval is 0 because an
    MQTT read sends nothing, so a multiple of it made every reading instantly stale; Octopus
    data is around a day behind by nature, so a multiple of its rate limit would have put a
    healthy feed permanently in the fail-safe.

    How often a source may be asked and how long its answer stays true are unrelated
    questions, so each gets its own answer and each has to be chosen.
    """
    from johomu.general import known_sources, source_class

    missing = sorted(source for source in known_sources() if source_class(source).DEFAULT_MAX_AGE is None)
    assert not missing, (
        f"these sources declare no default max age: {', '.join(missing)}. Set DEFAULT_MAX_AGE on "
        f"each class, reasoned from how long its readings stay true rather than from its rate limit"
    )


def test_the_example_collectors_quote_the_real_per_source_defaults():
    """A default written into the shipped example must be the one the code uses.

    example_collectors.yaml documents `minimum_interval` and `max_age` per source and names
    each default in the comment above it. Those numbers live on the handler classes, so a
    hand-written copy in a YAML comment is exactly the kind of thing that is right the day
    it is written and wrong six months later - and wrong in the file an operator trusts.

    Checked by reading both and comparing, rather than by remembering to update two places.
    """
    from johomu.general import known_sources, source_class

    text = (REPO_ROOT / "example_collectors.yaml").read_text(encoding="utf-8")
    wrong, missing = [], []
    for source in sorted(known_sources()):
        handler = source_class(source)
        section = re.search(rf"^{re.escape(source)}:$(.*?)(?=^\S|\Z)", text, re.M | re.S)
        if not section:
            continue
        for key, expected in (("minimum_interval", handler.MINIMUM_INTERVAL), ("max_age", handler.DEFAULT_MAX_AGE)):
            found = re.search(
                rf"^  # Uncomment[^\n]*\(default: (\d+) seconds\)\n  # {key}: (\d+)$", section.group(1), re.M
            )
            if not found:
                missing.append(f"{source}.{key}")
            elif {int(found.group(1)), int(found.group(2))} != {expected}:
                wrong.append(f"{source}.{key}: example says {found.group(1)}/{found.group(2)}, code says {expected}")
    assert not missing, "sources documented in example_collectors.yaml without these keys: " + ", ".join(missing)
    assert not wrong, "example_collectors.yaml disagrees with the handler classes: " + "; ".join(wrong)


def _pattern_text(node):
    """Return the literal text of a pattern expression, or None where it cannot be read.

    An f-string's constant parts count, because that is where the anchors are written: a
    pattern spelled ``rf"^{re.escape(field)}$"`` is as anchored as a plain one, and the old
    regex-based version of this guard could not see it at all.

    Args:
        node (ast.AST): the expression the pattern was given as

    Returns:
        str or None: the readable text, or None where there is none
    """
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.JoinedStr):
        parts = [p.value for p in node.values if isinstance(p, ast.Constant) and isinstance(p.value, str)]
        return "".join(parts) if parts else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _pattern_text(node.left), _pattern_text(node.right)
        return None if left is None or right is None else left + right
    return None


def _module_patterns(tree):
    """Return the pattern text of every module-level name that holds one.

    Both spellings are used in this project: a compiled ``re.compile(...)`` constant, and a
    bare pattern string shared between a validator and the parser that must agree with it.

    Args:
        tree (ast.Module): the parsed module

    Returns:
        dict: name to pattern text, the text None where the pattern cannot be read
    """
    patterns = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        value = node.value
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and value.func.attr == "compile"
            and isinstance(value.func.value, ast.Name)
            and value.func.value.id == "re"
        ):
            text = _pattern_text(value.args[0]) if value.args else None
        else:
            text = _pattern_text(value)
            if text is None:
                continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                patterns[target.id] = text
    return patterns


def _imported_names(tree, by_module):
    """Return what a module imports, resolved through the module that defines it.

    Resolved rather than guessed from the name alone: two modules may spell a constant the
    same way, and a guard that answered from a global pool of names would eventually answer
    about the wrong one.

    Args:
        tree (ast.Module): the parsed module
        by_module (dict): dotted module name to that module's own map of name to whatever
            the caller is tracking

    Returns:
        dict: local name to the defining module's value for it
    """
    resolved = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or node.module is None:
            continue
        source = by_module.get(node.module, {})
        for alias in node.names:
            if alias.name in source:
                resolved[alias.asname or alias.name] = source[alias.name]
    return resolved


def _resolve_pattern(node, patterns):
    """Return the pattern text an argument names, or None where it cannot be read.

    A name is looked up rather than given up on, because the shared-constant spelling -
    ``re.match(CONTROL_NAME_PATTERN, name)`` - is the idiom this project actually uses for
    the patterns that decide filenames.

    Args:
        node (ast.AST): the expression the pattern was given as
        patterns (dict): known pattern names, local and imported

    Returns:
        str or None: the pattern text, or None where it is not readable
    """
    if isinstance(node, ast.Name):
        return patterns.get(node.id)
    return _pattern_text(node)


def _is_anchored(text):
    """Whether a pattern carries a real anchor.

    A bare ``"^" in text`` would fire on ``[^a-z]``, where the caret negates a character
    class and anchors nothing, and on an escaped literal caret. A guard that refuses a
    legitimate pattern is a guard somebody switches off, so escapes and character classes
    come out before the question is asked.

    Args:
        text (str): the pattern

    Returns:
        bool: whether it anchors either end
    """
    without_escapes = re.sub(r"\\.", "", text)
    without_classes = re.sub(r"\[[^]]*]", "", without_escapes)
    return "^" in without_classes or "$" in without_classes


def _anchored_match_calls(source, imported=None):
    """Return anchored patterns checked with ``.match()``, and the calls this cannot read.

    ``$`` matches before a trailing newline, so ``re.match(r"^x$", "x\\n")`` succeeds. An
    anchored pattern read with ``match()`` therefore is not the whole-string test it looks
    like, which matters most where the string becomes a filename or reaches a query.

    Parsed rather than grepped, and that is not a tidying-up. The regex this replaced read
    the pattern literal as ``r?["']``, so every ``rf"..."`` was invisible to it - and it
    was invisible in exactly the way the two hand sweeps before it were.

    Args:
        source (str): the module's source text
        imported (dict or None): pattern text for names this module imports, from
            :func:`_imported_names`

    Returns:
        tuple: ``(offenders, unreadable)``, each a list of ``(line, snippet)``. A call whose
        pattern cannot be read is reported rather than skipped silently: the one site this
        guard could not read turned out to be a real instance of the bug.
    """
    tree = ast.parse(source)
    patterns = dict(imported or {})
    patterns.update(_module_patterns(tree))
    offenders, unreadable = [], []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "match"):
            continue
        owner = node.func.value
        if isinstance(owner, ast.Name) and owner.id == "re":
            text = _resolve_pattern(node.args[0], patterns) if node.args else None
            snippet = "re.match()"
        elif isinstance(owner, ast.Name) and owner.id in patterns:
            text = patterns[owner.id]
            snippet = f"{owner.id}.match()"
        elif (
            isinstance(owner, ast.Call)
            and isinstance(owner.func, ast.Attribute)
            and owner.func.attr == "compile"
            and isinstance(owner.func.value, ast.Name)
            and owner.func.value.id == "re"
        ):
            text = _resolve_pattern(owner.args[0], patterns) if owner.args else None
            snippet = "re.compile(...).match()"
        elif isinstance(owner, ast.Name) and owner.id.isupper():
            # A shouted name this module neither defines nor imports from one of ours.
            # Not readable from here, and not to be passed over on that account.
            text, snippet = None, f"{owner.id}.match()"
        else:
            # Somebody else's match(): a difflib matcher, a parser's own method. Not a
            # regex question.
            continue
        if text is None:
            unreadable.append((node.lineno, snippet))
        elif _is_anchored(text):
            offenders.append((node.lineno, snippet))
    return offenders, unreadable


def test_no_anchored_pattern_is_read_with_match():
    """An anchored pattern checked with ``match()`` is not a whole-string test.

    ``$`` matches before a trailing newline, so ``"conservatory\\n"`` passed the control-name
    allow-list, ``"host2\\n"`` was read as naming a second Hue bridge, ``"2\\n"`` as a
    canonical credential slot, and ``"1h);DROP"`` reached InfluxDB through the ``group_by``
    validator - that last one on main, for months.

    This guard exists because sweeping for it by hand did not work twice, and the first
    machine version of it had the same shape of blind spot: it read the pattern literal with
    a regex of its own, which could not see ``rf"^...$"``. Parsing the module is what closed
    that, and it immediately found two more sites.

    ``fullmatch`` is the fix in every case, and the anchors can go with it.

    Product code only, for two reasons. The risk is product-side - a name that becomes a
    filename, a value that reaches a query - and the tests that do this parse lines from
    ``splitlines()``, which has already removed the newline, so ``match`` there is ordinary
    line parsing rather than a latent hole. Scoping this way also keeps the guard from
    reporting its own examples, which is why the subprocess guard is scoped the same way.
    """
    product = [path for path in _every_python_file() if path.relative_to(REPO_ROOT).parts[0] in PRODUCT_CODE_ROOTS]
    trees = {path: ast.parse(path.read_text(encoding="utf-8")) for path in product}
    patterns_by_module = {
        ".".join(path.relative_to(REPO_ROOT).with_suffix("").parts): _module_patterns(tree)
        for path, tree in trees.items()
    }
    offenders, unreadable = [], []
    for path, tree in trees.items():
        imported = _imported_names(tree, patterns_by_module)
        found, skipped = _anchored_match_calls(path.read_text(encoding="utf-8"), imported)
        offenders += [f"{path.relative_to(REPO_ROOT)}:{line} {snippet}" for line, snippet in found]
        unreadable += [f"{path.relative_to(REPO_ROOT)}:{line} {snippet}" for line, snippet in skipped]
    assert not offenders, "anchored patterns read with match() instead of fullmatch(): " + "; ".join(offenders)
    # Reported as a failure rather than logged and passed over. A guard that meets a case it
    # cannot read and says nothing is indistinguishable from one that found nothing, and the
    # single site this could not read was a real instance of the bug.
    assert not unreadable, (
        "match() calls whose pattern this guard cannot read - use fullmatch(), or define the "
        "pattern where it can be seen: " + "; ".join(unreadable)
    )


@pytest.mark.parametrize(
    "source",
    [
        'X_RE = re.compile(r"^\\d+$")\nX_RE.match(value)\n',
        'X_RE = re.compile(r"^\\d+")\nX_RE.match(value)\n',
        're.match(r"^[a-z]+$", value)\n',
        "re.match(r'^[a-z]+$', value)\n",
        're.match(rf"^{re.escape(field)}$", value)\n',
        'PATTERN = r"^[a-z]+$"\nre.match(PATTERN, value)\n',
        'PATTERN = r"^[a-z]+$"\nre.compile(PATTERN).match(value)\n',
    ],
)
def test_the_anchored_match_guard_sees_every_spelling(source):
    """Five ways to write it, and every one of them has been missed by something. The hand
    sweeps missed the inline literal; the regex version of this guard could not see an
    f-string prefix or a pattern held in a named constant, and two real sites were sitting
    behind exactly those."""
    assert _anchored_match_calls(source)[0], f"not detected: {source!r}"


def test_the_anchored_match_guard_reports_what_it_cannot_read():
    """A guard that meets a case it does not understand and says nothing is indistinguishable
    from one that found nothing. The single site this could not read - a pattern imported
    from another module - turned out to be a real instance of the bug, and it surfaced only
    because the skip was reported rather than swallowed."""
    assert _anchored_match_calls("IMPORTED_RE.match(value)\n") == ([], [(1, "IMPORTED_RE.match()")])


@pytest.mark.parametrize(
    "source",
    [
        'X_RE = re.compile(r"^\\d+$")\nX_RE.fullmatch(value)\n',
        're.fullmatch(r"^[a-z]+$", value)\n',
        'X_RE = re.compile(r"\\d+")\nX_RE.match(value)\n',
        're.match(r"[a-z]+", value)\n',
        "re.search(r'^[a-z]+$', value)\n",
        're.match(r"[^a-z]+", value)\n',
        'X_RE = re.compile(r"[^,]+")\nX_RE.match(value)\n',
    ],
)
def test_the_anchored_match_guard_leaves_the_rest_alone(source):
    """fullmatch is the fix, an unanchored match is how a tokeniser works, and search is a
    different question entirely. A guard firing on those would be switched off.

    The last two are the caret that anchors nothing: inside a character class it negates,
    and reading it as an anchor would refuse the ordinary way to write "up to the next
    comma"."""
    assert _anchored_match_calls(source) == ([], []), f"false positive: {source!r}"


def test_the_runtime_state_a_control_writes_is_ignored():
    """Off systemd, a control writes beside settings.yaml - which in a checkout is the
    repository root, so running one leaves its directories here.

    Asked of git rather than by reading .gitignore, because what matters is the answer git
    gives: a later rule can re-include a path, and a pattern that looks right can be wrong
    about a directory. The names come from the constants the code actually uses, so renaming
    one and forgetting the ignore rule fails here rather than in somebody's `git status`.
    """
    from johomu.controls import CONTROL_DIR_NAME
    from johomu.inputs import LOCK_DIR_NAME

    for name in (CONTROL_DIR_NAME, LOCK_DIR_NAME):
        failure = ""
        try:
            finished = subprocess.run(
                ["git", "-C", str(REPO_ROOT), "check-ignore", f"{name}/"],
                capture_output=True,
                check=False,
                text=True,
            )
        except OSError as exc:
            finished = None
            failure = str(exc)
        # check-ignore answers 0 for ignored and 1 for not; anything else is git declining to
        # answer at all. Same handling as `_tracked_files` above, and for the same reason: no
        # git or no checkout is a fact about the environment rather than about this repo, but
        # a skip must never be how a merge gate quietly stops running - so under CI it fails.
        if finished is None or finished.returncode not in (0, 1):
            failure = failure if finished is None else (finished.stderr.strip() or f"exit {finished.returncode}")
            if os.environ.get("CI"):
                raise RuntimeError(
                    f"cannot ask git whether {name}/ is ignored ({failure}), and CI is set - this "
                    f"check is a merge gate there, so it must fail rather than skip"
                )
            pytest.skip(
                f"not a git checkout, or git is unavailable ({failure}) - the ignore rules are not checkable here"
            )
        assert finished.returncode == 0, f"{name}/ is runtime state the code writes, and is not in .gitignore"


def _rule_call_sites(relative):
    """Return the rule-slot parse sites in one module, and why any were unreadable.

    A *slot* is a place the runtime turns a piece of a control document into a rule. The
    shared helpers' own calls to the parser are not: they are the mechanism the slots go
    through, so counting them would report slots that do not exist.

    Args:
        relative (str): the module's path relative to the repository root

    Returns:
        tuple: the number of slot call sites found, and a reason string where the module
        could not be read at all

    Raises:
        AssertionError: never; an unreadable module is reported rather than raised
    """
    path = REPO_ROOT / relative
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError) as exc:
        return 0, f"{relative} could not be parsed: {exc!r}"
    sites = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        # Inside the shared helpers, the parse call is the mechanism rather than a slot.
        if node.name in ("_rule", "_optional_rule"):
            continue
        for inner in ast.walk(node):
            if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name):
                if inner.func.id in ("_rule", "_optional_rule", "parse_rule"):
                    sites += 1
    return sites, ""


def test_the_rule_slot_table_describes_every_slot_the_runtime_parses():
    """A rule slot the runtime honours and `CONTROL_RULE_SLOTS` has never heard of passes
    `--check-config` and kills the control at startup - which is the exact failure the
    table exists to prevent, arriving through the table itself being incomplete.

    Counted rather than matched by name: the runtime binds each slot to its own attribute,
    so there is no shared loop to read the list off. A guard that cannot find the call
    sites at all fails saying so rather than passing on a count of zero.
    """
    from johomu.controls import CONTROL_RULE_SLOTS

    found = 0
    unreadable = []
    for relative in ("johomu/controller.py", "johomu/gating.py", "johomu/lookahead.py"):
        sites, reason = _rule_call_sites(relative)
        found += sites
        if reason:
            unreadable.append(reason)

    assert not unreadable, "; ".join(unreadable)
    assert found, (
        "no rule parse sites were found in the runtime at all, so this guard is no longer "
        "guarding anything - it looks for calls to `_rule`, `_optional_rule` or `parse_rule`, and one of "
        "those has been renamed"
    )
    assert found == len(CONTROL_RULE_SLOTS), (
        f"the runtime parses {found} rule slot(s) but CONTROL_RULE_SLOTS describes "
        f"{len(CONTROL_RULE_SLOTS)}. A slot the validator does not know about is one that "
        f"passes --check-config and fails at startup instead"
    )


def test_every_source_that_claims_to_actuate_devices_can():
    """`MCP_ACTUATES_DEVICES` is a promise that `mcp_set_device_state()` exists, and a
    control calls that method on the strength of the flag alone.

    The reverse of this pair is how the flag came to exist. `command_devices` tested
    `MCP_WRITABLE`, which says only that *some* write path exists - Speedtest's is
    `mcp_trigger_run()` - so a control naming Speedtest as a device source passed the check
    and raised AttributeError on the next line. That is not one of the types the
    supervisor's safe-state pass handles, so one control's document could end the thread
    supervising all of them.

    A flag and the method it promises, in different files, is exactly the pair a machine
    should be comparing rather than a reviewer.

    Read from the source registry rather than by walking `DataHandler.__subclasses__()`.
    The registry is what decides whether a name in a control document resolves at all, so
    a handler it does not list cannot be reached by a control and does not need the promise
    kept; and reaching every subclass would mean importing every module first, which is a
    larger claim about the tree than this guard needs to make.
    """
    from johomu.general import known_sources, source_class

    names = known_sources()
    assert names, "the source registry is empty, so this guard is guarding nothing"

    liars = []
    for name in names:
        handler = source_class(name)
        if getattr(handler, "MCP_ACTUATES_DEVICES", False) and not hasattr(handler, "mcp_set_device_state"):
            liars.append(name)
    liars.sort()
    assert not liars, (
        f"{', '.join(liars)} declare MCP_ACTUATES_DEVICES without defining "
        f"mcp_set_device_state(), which a control calls on the strength of that flag alone"
    )


def test_every_permitted_control_key_is_described_for_a_client():
    """`CONTROL_KEY_HELP` is what `get_control_schema` hands a client that has to write a
    control document. A key added to the permitted set without a line there is a key nobody
    outside this repository can use, because being told is the only way to learn the format -
    and the store refuses an unknown key, so guessing does not work either.

    The reverse matters as much: a description for a key the store no longer permits tells a
    client to write something that will be refused.
    """
    from johomu.controls import CONTROL_KEY_HELP, CONTROL_KEYS

    undescribed = sorted(CONTROL_KEYS - set(CONTROL_KEY_HELP))
    stale = sorted(set(CONTROL_KEY_HELP) - CONTROL_KEYS)
    assert not undescribed, (
        f"{', '.join(undescribed)} may appear in a control document and CONTROL_KEY_HELP does "
        f"not describe them, so get_control_schema tells a client nothing about them"
    )
    assert not stale, (
        f"CONTROL_KEY_HELP describes {', '.join(stale)}, which the store does not permit - a "
        f"client following it would write a document that is refused for an unknown key"
    )


def test_the_controls_reference_names_every_key_and_function():
    """`CONTROLS.md` is what somebody writing a control by hand reads, and it was written by
    generating it from these same constants. Committed, it is static text that drifts.

    Documentation drifting from the format is not hypothetical here: the design note's worked
    example read an input it never declared, and stayed that way until rules were validated.
    A key or a rule function that exists and is not in the reference is one nobody hand-editing
    a document can find out about.
    """
    from johomu.controls import CONTROL_KEYS
    from johomu.rules import FUNCTION_ARITY

    reference = (REPO_ROOT / "CONTROLS.md").read_text(encoding="utf-8")
    missing_keys = sorted(key for key in CONTROL_KEYS if f"`{key}`" not in reference)
    missing_functions = sorted(name for name in FUNCTION_ARITY if f"`{name}`" not in reference)
    assert not missing_keys, f"CONTROLS.md does not mention the control key(s): {', '.join(missing_keys)}"
    assert not missing_functions, f"CONTROLS.md does not mention the rule function(s): {', '.join(missing_functions)}"


def test_the_worked_examples_in_the_reference_survive_being_pasted():
    """`CONTROLS.md` tells a reader to start from one of its worked examples, so the test is
    not that the file contains the right characters but that pasting them yields a control
    this project accepts. Parsed with the same loader the store uses and run through the same
    validator.

    Every one of them, and they must be the documents actually shipped rather than prose that
    has drifted from them: the reference and `get_control_schema` are two copies of the same
    thing, and a reader following the one that went stale gets an error from the one that did
    not.

    YAML makes that less obvious than it sounds. Under PyYAML's 1.1 resolver an unquoted
    `23:35` is the integer 1415, while `05:25` is the string it looks like - the sexagesimal
    pattern needs a leading non-zero digit. `yaml.safe_dump` quotes exactly the values that
    would otherwise change type, so the generated example is right by construction; this guard
    is for the day somebody edits the file by hand and reasons about it the way a person does.
    """
    from johomu.controls import CONTROL_EXAMPLES, validate_control

    reference = (REPO_ROOT / "CONTROLS.md").read_text(encoding="utf-8")
    blocks = [block for block in re.findall(r"```yaml\n(.*?)```", reference, re.S) if "name:" in block]
    expected = {entry["document"]["name"]: entry["document"] for entry in CONTROL_EXAMPLES.values()}
    assert len(blocks) == len(expected), (
        f"expected {len(expected)} worked control examples in CONTROLS.md, found {len(blocks)}"
    )

    for block in blocks:
        document = yaml.safe_load(block)
        assert isinstance(document, dict), "a worked example does not parse as a mapping"
        name = document.get("name")
        problems = validate_control(name, document)
        assert not problems, f"the {name!r} example in CONTROLS.md does not validate: " + "; ".join(problems)
        assert name in expected, f"CONTROLS.md carries an example {name!r} that the store does not ship"
        assert document == expected[name], f"the {name!r} example in CONTROLS.md has drifted from the shipped one"


# The one place a swallowed exception is rendered with %s rather than %r, and why.
# Keyed by module and the name of the function the call sits in, not by line number,
# so editing the file above it does not silently move the exemption somewhere else.
SWALLOWED_EXCEPTION_RENDERED_FOR_A_PERSON = {("johomu/cli.py", "_configure_logging_or_exit")}


LOG_LEVEL_METHODS = frozenset({"debug", "info", "warning", "error", "critical", "exception"})
# `logging.log(level, msg, *args)` takes the level first, so its format string and its
# arguments both sit one place further along than every other call above. Named here
# rather than handled at the call site because forgetting it is invisible: the guard goes
# on passing and simply stops looking, which is the failure mode a guard must not have.
LOG_METHOD_WITH_LEVEL_FIRST = "log"


def _format_specifier_positions(text):
    """Return the index of each %-conversion's specifier character, skipping ``%%``.

    Args:
        text (str): the format string's source, which may span several concatenated literals

    Returns:
        list: one index per conversion, in order, so the Nth matches the Nth argument
    """
    found = []
    index = 0
    while index < len(text) - 1:
        if text[index] != "%":
            index += 1
            continue
        if text[index + 1] == "%":
            index += 2
            continue
        cursor = index + 1
        while cursor < len(text) and text[cursor] in "-+ #0123456789.*":
            cursor += 1
        if cursor < len(text):
            found.append(cursor)
        index = cursor + 1
    return found


def _enclosing_function_names(tree):
    """Map each node to the name of the function containing it.

    Args:
        tree (ast.Module): the parsed module

    Returns:
        dict: id(node) -> the innermost enclosing function's name
    """
    names = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for inner in ast.walk(node):
                names.setdefault(id(inner), node.name)
    return names


def _swallowing_handlers(tree):
    """Yield every ``except X as e:`` handler that does not re-raise.

    Args:
        tree (ast.Module): the parsed module

    Yields:
        ast.ExceptHandler: a handler that binds its exception and swallows it
    """
    for handler in (node for node in ast.walk(tree) if isinstance(node, ast.ExceptHandler)):
        if handler.name is None:
            continue
        if any(isinstance(node, ast.Raise) for node in ast.walk(handler)):
            continue
        yield handler


def _exception_renderings(source, tree, handler):
    """Yield how each log call in one handler renders the exception it caught.

    Args:
        source (str): the module's source, for reading a format string's own span
        tree (ast.Module): the parsed module
        handler (ast.ExceptHandler): the handler to look inside

    Yields:
        tuple: (the enclosing function's name, line number, the conversion character used)
    """
    starts = [0]
    for line in source.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    enclosing = _enclosing_function_names(tree)
    for call in (node for node in ast.walk(handler) if isinstance(node, ast.Call)):
        method = getattr(call.func, "attr", None)
        if method not in LOG_LEVEL_METHODS and method != LOG_METHOD_WITH_LEVEL_FIRST:
            continue
        first = 1 if method == LOG_METHOD_WITH_LEVEL_FIRST else 0
        fmt = call.args[first] if len(call.args) > first else None
        if not isinstance(fmt, ast.Constant) or not isinstance(fmt.value, str):
            continue
        # Set on every node ast.parse makes; optional only in the type, for nodes built by hand.
        assert fmt.end_lineno is not None and fmt.end_col_offset is not None
        span = source[starts[fmt.lineno - 1] + fmt.col_offset : starts[fmt.end_lineno - 1] + fmt.end_col_offset]
        specifiers = _format_specifier_positions(span)
        carries_traceback = any(
            keyword.arg == "exc_info" and getattr(keyword.value, "value", True) for keyword in call.keywords
        )
        for position, argument in enumerate(call.args[first + 1 :]):
            if isinstance(argument, ast.Name) and argument.id == handler.name and position < len(specifiers):
                conversion = "duplicated" if carries_traceback else span[specifiers[position]]
                yield enclosing.get(id(call), "<module>"), call.lineno, conversion


def _swallowed_exception_log_calls():
    """Yield every log call that renders a caught-and-not-re-raised exception.

    Yields:
        tuple: (module path, enclosing function name, line number, the conversion used)
    """
    for path in _modules_that_carry_a_header():
        if path.relative_to(REPO_ROOT).parts[0] not in PRODUCT_CODE_ROOTS:
            continue
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, str(path))
        module = str(path.relative_to(REPO_ROOT))
        for handler in _swallowing_handlers(tree):
            for function, line, conversion in _exception_renderings(source, tree, handler):
                yield module, function, line, conversion


def test_a_swallowed_exception_keeps_its_type_in_the_log():
    """An exception that is caught, logged and not re-raised is rendered with ``%r``.

    The log line is the only record that it happened, so the type has to be in it. Nothing
    else carries it: there is no traceback, and no ``raise ... from exc`` chain for a reader
    to follow. ``ConfigError('hue.host is not set')`` and
    ``SourceConnectionError('hue.host is not set')`` render identically under ``%s``, and
    those two mean opposite things - one is stop, the other is retry.

    Deliberately not applied to an exception that is re-raised, where ``from exc`` preserves
    the chain and the traceback prints the type at the top, so ``%r`` there is noise. The
    rule follows what the reader can otherwise recover, not a preference about quoting.

    One exemption, named in ``SWALLOWED_EXCEPTION_RENDERED_FOR_A_PERSON`` above: a message
    whose entire text is the exception, shown to somebody starting the service before it
    exits. ``%r`` would wrap a sentence written for them in a class name and quotes.
    """
    wrong = [
        f"{module}:{line} in {function}()"
        for module, function, line, conversion in _swallowed_exception_log_calls()
        if conversion != "r" and (module, function) not in SWALLOWED_EXCEPTION_RENDERED_FOR_A_PERSON
    ]
    assert not wrong, "a swallowed exception must be logged with %r so its type survives: " + ", ".join(wrong)


def test_the_exemption_list_names_something_real():
    """An exemption that stops matching is an exemption nobody notices has gone stale.

    Without this, deleting or renaming the exempted call leaves an entry that silently
    permits a future ``%s`` in whatever function later takes that name.
    """
    exempted = {
        (module, function)
        for module, function, _line, conversion in _swallowed_exception_log_calls()
        if conversion != "r"
    }
    stale = SWALLOWED_EXCEPTION_RENDERED_FOR_A_PERSON - exempted
    assert not stale, f"these exemptions no longer match a %s log call and should be removed: {stale}"


def test_an_exception_is_not_rendered_twice_into_one_record():
    """Where ``exc_info`` attaches the traceback, the message does not also name the exception.

    The rule above exists because a swallowed exception's log line is the only record of it,
    so the type has to be in that line. ``exc_info=True`` puts the type in the record by
    another route - the traceback's last line is the type and the message - so repeating it
    in the summary prints it twice in the same entry:

        WARNING  Error handling MQTT message on topic 'sensors/x': RuntimeError('boom')
          Traceback (most recent call last):
            ...
          RuntimeError: boom

    The message carries what the traceback cannot: which topic, which control, which file.
    ``mcp_common.py`` already logs this way, and this is the rule it was following.
    """
    duplicated = [
        f"{module}:{line} in {function}()"
        for module, function, line, conversion in _swallowed_exception_log_calls()
        if conversion == "duplicated"
    ]
    assert not duplicated, (
        "these pass exc_info and also render the exception into the message, printing it "
        "twice in one record: " + ", ".join(duplicated)
    )


def test_every_product_module_is_findable_from_the_contributor_docs():
    """A new module under `johomu/` appears in CONTRIBUTING.md's tree and AGENTS.md's routing.

    Both are steps in CONTRIBUTING.md's own "Checklist when adding a module under
    `johomu/`". The checklist did not hold: seven modules carrying the entire control
    loop - the supervisor, the control process, the PID, the gate, the schedule, the stage
    ladder and the input reader - were in neither file, added by the same branch that wrote
    the checklist. Prose asking somebody to remember is what this repository turns into a
    test, so here it is.

    A wildcard line counts. `johomu/mcp_*.py` is one row for the whole MCP surface in both
    files, and expanding it per module would make both documents worse to read.
    """
    contributing = (REPO_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    agents = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")

    def findable(module, text):
        """Whether this module is named in that document, directly or by a wildcard.

        Args:
            module (str): the module's file name, e.g. "supervision.py"
            text (str): the document's contents

        Returns:
            bool: True where a reader would be routed to it
        """
        if module in text:
            return True
        prefix = module.removesuffix(".py").split("_")[0]
        # A name starting with "_", such as __main__.py, has no prefix, and "*.py" would match
        # any wildcard row in the document, so such a module must be named outright.
        return bool(prefix) and (f"{prefix}_*.py" in text or f"{prefix}*.py" in text)

    modules = sorted(path.name for path in (REPO_ROOT / "johomu").glob("*.py") if path.name != "__init__.py")
    missing = {
        "CONTRIBUTING.md": [m for m in modules if not findable(m, contributing)],
        "AGENTS.md": [m for m in modules if not findable(m, agents)],
    }
    assert not any(missing.values()), (
        "these modules are not findable from the contributor documentation, which "
        f"CONTRIBUTING.md's own checklist requires: {missing}"
    )


#: Where logging a failure and then raising it is correct rather than a double report, with
#: the reason, because the general rule below would otherwise have to be weakened for all of
#: them.  `load_settings` and `validate_settings` run before `configure_logging` and their
#: ConfigError is caught in `main()` by a bare `sys.exit(1)` that reports nothing: the log
#: line is the only account a misconfigured service ever gives of why it stopped.  Fixing
#: that means moving the report to the caller, which is a change to startup control flow
#: rather than to a collector.
LOG_THEN_RAISE_ALLOWED = {"general.py"}


def _log_then_raise_sites():
    """Every place a module logs a failure and then raises in the next breath.

    Matched on statement adjacency rather than by regular expression: the pair is a log call
    followed immediately by a `raise` in the same block, and a comment, a blank line or a
    reformat between them must not hide it.

    Returns:
        list: ``(module, line)`` for each site, module first so the result sorts readably
    """
    sites = []
    for path in sorted((REPO_ROOT / "johomu").glob("*.py")):
        if path.name in LOG_THEN_RAISE_ALLOWED:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            # A list of statements, not any attribute called "body": a lambda's body is an
            # expression and an if-expression's is too, and both would be walked into here.
            blocks = [
                attr
                for name in ("body", "orelse", "finalbody")
                for attr in [getattr(node, name, None)]
                if isinstance(attr, list) and all(isinstance(item, ast.stmt) for item in attr)
            ]
            for block in blocks:
                for first, second in zip(block, block[1:]):
                    if not isinstance(second, ast.Raise) or not isinstance(first, ast.Expr):
                        continue
                    call = ast.unparse(first.value)
                    if call.startswith("logging.error(") or call.startswith("logging.critical("):
                        sites.append((path.name, first.lineno))
    return sorted(set(sites))


def test_no_handler_logs_a_failure_and_then_raises_it():
    """A failure is reported once, where it is handled rather than where it is detected.

    Every source handler used to do both: an ERROR naming the failure, then a raise carrying
    the same text.  The caller then reported it again at the level its own situation deserved
    - the collector worker warns and backs off, a control's input read warns and falls back
    to its stored value, an MCP tool hands the message to the client - so each of those
    arrived behind an ERROR that disagreed with it.  During a five-minute Hue outage one
    control produced four ERRORs a cycle, half of them from the handler.

    Written as a test rather than a note because the pattern was in eight modules at once,
    and the next handler will be written by copying one of them.
    """
    sites = _log_then_raise_sites()
    assert sites == [], (
        "these log a failure and then raise it, which reports it twice - raise it and let the "
        f"caller, which knows how bad it is, do the reporting: {sites}"
    )


def test_the_documented_examples_are_the_shipped_ones():
    """CONTROLS.md carries each example as YAML and `CONTROL_EXAMPLES` carries it as a dict,
    and nothing held the two together.

    Two copies of the same thing in two files is the shape that goes stale, and here it goes
    stale in the worst direction: an MCP client is handed the dict, a person reads the
    markdown, and the two quietly stop being the same advice.  Compared after parsing, so
    key order and quoting are free to differ - the only claim is that a reader and a client
    get the same document.

    Extra blocks are fine: the file also carries fragments illustrating one setting at a
    time, which are not documents and are not checked here.
    """
    from johomu.controls import CONTROL_EXAMPLES

    text = (REPO_ROOT / "CONTROLS.md").read_text(encoding="utf-8")
    blocks = []
    for raw in re.findall(r"```yaml\n(.*?)```", text, re.S):
        try:
            loaded = yaml.safe_load(raw)
        except yaml.YAMLError:
            # A deliberately broken snippet, of which the file has several showing what is
            # refused. Not a document, and not this test's business.
            continue
        if isinstance(loaded, dict):
            blocks.append(loaded)
    missing = sorted(name for name, entry in CONTROL_EXAMPLES.items() if entry["document"] not in blocks)
    assert missing == [], (
        "these shipped examples do not appear in CONTROLS.md exactly as they are shipped, so "
        f"the documentation and the MCP client disagree about them: {missing}"
    )


def _bare_external_in_a_raise():
    """Every place a raise interpolates an exception without rendering it safely.

    Matched on the AST rather than by text, so `str(exc)`, `repr(exc)` and an f-string's
    `{exc}` are all seen, and a reformat cannot hide one.

    Returns:
        list: ``(module, line)`` for each site
    """
    names = {"e", "exc", "error", "err"}
    found = []
    for path in sorted((REPO_ROOT / "johomu").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Raise) or node.exc is None:
                continue
            for sub in ast.walk(node.exc):
                bare_format = (
                    isinstance(sub, ast.FormattedValue) and isinstance(sub.value, ast.Name) and sub.value.id in names
                )
                bare_call = (
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Name)
                    and sub.func.id in {"str", "repr"}
                    and sub.args
                    and isinstance(sub.args[0], ast.Name)
                    and sub.args[0].id in names
                )
                if bare_format or bare_call:
                    found.append((path.name, node.lineno))
                    break
    return sorted(set(found))


def test_an_exception_reaches_a_message_through_render_external():
    """A raised message is the only report of a failure once the duplicate log is gone, and
    the text inside it was written by a library, a bridge or a parser rather than by us.

    One newline in that text puts a line of its choosing into whatever the caller logs, or a
    paragraph of its choosing into a model's context where the message reaches an MCP client.
    `render_external` keeps the readable form where it is safe and quotes it where it is not,
    so nothing has to choose between a message a person can read and one that cannot be
    forged.

    Written as a check because four review rounds on one branch were all this same rule,
    found in a new place each time: two handlers fixed without a sweep, then the sweep, then
    the sites the sweep did not reach.
    """
    sites = _bare_external_in_a_raise()
    assert sites == [], (
        "these raise a message holding an exception rendered unsafely - pass it through "
        f"`render_external` so a newline in it cannot forge a line: {sites}"
    )


def test_the_tuning_note_quotes_a_ratio_the_examples_bear_out():
    """The client-facing `ki` note quoted a ratio that none of the shipped examples used.

    It read "roughly kp/100 in these examples" while they run kp/3333, kp/500 and kp/250, so
    a client copying an example and following the note would have set `ki` between two and
    thirty times too high - and the neighbouring note warns that too high is the direction
    that is neither visible nor harmless.  Two rounds of review raised it and it survived
    both, because nothing was holding the sentence to the numbers it describes.

    The claim checked is deliberately loose: the quoted starting ratio only has to fall
    inside the range the shipped examples actually span.  It is a starting point rather than
    a formula, so any figure a real example bears out passes, and only one describing no
    example at all fails.
    """
    from johomu.controls import CONTROL_EXAMPLES, TUNING_NOTES

    ratios = sorted(
        entry["document"]["pid"]["kp"] / entry["document"]["pid"]["ki"]
        for entry in CONTROL_EXAMPLES.values()
        if entry["document"].get("pid", {}).get("ki")
    )
    assert ratios, "no shipped example declares a ki, so this test is checking nothing"
    quoted = [int(found) for note in TUNING_NOTES for found in re.findall(r"kp\s*/\s*(\d+)", note)]
    assert quoted, "the tuning notes no longer quote a kp/ki ratio, so the guidance has moved"
    stray = sorted(value for value in quoted if not ratios[0] <= value <= ratios[-1])
    assert stray == [], (
        "the tuning notes tell a client to start at a kp/ki ratio that no shipped example "
        f"uses, so copying an example and following the note disagree: quoted {stray}, "
        f"examples span kp/{ratios[0]:.0f} to kp/{ratios[-1]:.0f}"
    )


def test_the_controls_guide_says_which_rule_slots_may_read_the_setpoint():
    """CONTROLS.md keeps a hand-written table of the rule slots and whether each may read
    `setpoint`. It drifted once, still saying yes for `output.max_level` after validation
    refused it, so an operator writing from it got a document `--check-config` rejects.
    """
    from johomu.controls import CONTROL_RULE_SLOTS

    text = (REPO_ROOT / "CONTROLS.md").read_text(encoding="utf-8")
    header = "| Slot | | May read `setpoint` |"
    assert header in text, f"CONTROLS.md no longer has the table headed {header!r}, so this guard checks nothing"
    table = {}
    for line in text.split(header, 1)[1].splitlines()[2:]:
        if not line.startswith("|"):
            break
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        for slot in re.findall(r"`([^`]+)`", cells[0]):
            table[slot] = cells[-1]
    expected = {where: "yes" if reads else "no" for _path, where, _optional, reads in CONTROL_RULE_SLOTS}
    assert table == expected
