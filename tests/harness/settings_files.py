"""Write a test's settings the way an installation holds them: fixed and collector parts apart.

Tests describe their configuration as one document, which is easier to read, and this writes
it as the two files the program reads: the fixed settings at the path given, and the
collector settings in ``collectors.yaml`` in the state directory that path resolves to.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import os

import yaml

from johomu.general import resolve_state_dir
from johomu.settings_split import collectors_path, split


def write_settings(path, document, mode=0o600, state_dir=None):
    """Write one settings document as ``settings.yaml`` and ``collectors.yaml``.

    Args:
        path (str or os.PathLike): where the fixed settings go
        document (dict): the whole configuration
        mode (int): the fixed file's permissions; owner-only by default, as an installation's are
        state_dir (str or None): the state directory the reader will see; None means the one
            this process resolves for ``path``, which is right unless the reader is a child
            given a ``STATE_DIRECTORY`` of its own

    Returns:
        str: the path of the collector settings file written
    """
    fixed, collector = split(document)
    path = str(path)
    with open(path, "w", encoding="utf-8") as handle:
        yaml.safe_dump(fixed, handle, sort_keys=False)
    os.chmod(path, mode)
    collectors = collectors_path(state_dir or resolve_state_dir(path))
    os.makedirs(os.path.dirname(collectors), exist_ok=True)
    with open(collectors, "w", encoding="utf-8") as handle:
        yaml.safe_dump(collector, handle, sort_keys=False)
    return collectors


def write_settings_text(path, text, mode=0o600, state_dir=None):
    """Write settings given as YAML text as the two files, for a test that reads better as YAML.

    Args:
        path (str or os.PathLike): where the fixed settings go
        text (str): the whole configuration, as YAML
        mode (int): the fixed file's permissions
        state_dir (str or None): as for :func:`write_settings`

    Returns:
        str: the path of the collector settings file written
    """
    return write_settings(path, yaml.safe_load(text), mode=mode, state_dir=state_dir)
