"""Tests for running the command line as ``python -m johomu``."""

import subprocess
import sys

from johomu import cli


def test_python_m_johomu_runs_the_command_line():
    """``python -m johomu`` reaches the same entry point as the ``johomu`` command.

    The supervisor and the process tests start children this way, and a source checkout runs it
    in place of the entry script it replaced.
    """
    run = subprocess.run(
        [sys.executable, "-m", "johomu", "--version"], capture_output=True, text=True, timeout=60, check=False
    )
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip().endswith(f" {cli.__version__}")
