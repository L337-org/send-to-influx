"""Which settings are fixed and which belong to the collectors, and where each kind lives.

The configuration is two files.  ``settings.yaml`` holds the fixed settings: credentials,
database connections, every host, URL or broker a credential is sent to, the MCP server's own
settings and every opt-in that enables a write capability.  On the packaged install it lives in
``/etc/johomu``, which the service cannot write.  ``collectors.yaml`` holds the collector
settings: which sources run, how often, with what timeouts, which values are fetched and which
database each writes to.  It lives in the state directory beside the controls, which the
service can write.

The rule for any field, now or added later: if a credential travels to it, or it enables a
write capability, it is fixed.  A collector's destination is fixed because otherwise whatever
can change collector settings could point the service at a machine it controls and receive the
credential without ever reading a secret.

Classification fails closed: a key this module does not name as a collector setting is fixed,
so a field added without updating the tables below stays out of the writable file rather than
landing in it.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import os

#: The file the collector settings live in, inside the state directory.
COLLECTORS_FILE = "collectors.yaml"

FIXED = "fixed"
COLLECTOR = "collector"

#: Top-level keys that are collector settings as a whole.
_COLLECTOR_TOP_LEVEL = frozenset({"sources", "stagger_seconds"})

# The keys every source accepts, shared so the per-source tables below say only what is
# particular to each.  db and bucket name where in the fixed InfluxDB the points go, not a host.
_SCHEDULE = frozenset({"db", "bucket", "interval", "at", "minimum_interval", "max_age"})

#: The collector settings inside each section that is split key by key.  Any other key in one
#: of these sections, and every key in a section not listed, is fixed.
_COLLECTOR_KEYS = {
    # enabled and mcp_write both let the service actuate devices.
    "controls": frozenset({"db"}),
    # host, user and their numbered slots are where the bridge token goes; insecure records
    # the user's acceptance of the bridge's self-signed certificate; mcp_read_write is a
    # write capability.
    "hue": _SCHEDULE | {"timeout", "temperature_units", "sensors"},
    # mcp_read_write is a write capability.
    "speedtest": _SCHEDULE | {"timeout", "at", "fields"},
    "openmeteo": _SCHEDULE | {"fields", "timeout", "latitude", "longitude", "forecast_hours"},
    "carbonintensity": _SCHEDULE | {"fields", "timeout", "include_generation", "forecast_hours"},
    # The URLs and auth_serial are where, and as whom, the API key is sent.
    "myenergi": frozenset({"timeout"}),
    # Device serials choose which device to read on the account the fixed API key already
    # reaches, so they send the key nowhere new.
    "zappi": _SCHEDULE | {"fields", "serial", "label", "devices"},
    "harvi": _SCHEDULE | {"fields", "serial", "label", "devices"},
    "eddi": _SCHEDULE | {"fields", "serial", "label", "devices"},
    # The meter identifiers choose which meter on the account to read; the API host is fixed
    # in the code.
    "octopus": _SCHEDULE
    | {
        "timeout",
        "mpan",
        "meter_serial",
        "gas_mprn",
        "gas_meter_serial",
        "product_code",
        "tariff_code",
        "rates_ahead",
        "charging_slots",
    },
    # Nuki is read over the shared, fixed mqtt connection.
    "nuki": _SCHEDULE | {"timeout"},
}


def classify(section, key=None):
    """Return whether a setting is fixed or a collector setting.

    Args:
        section (str): the top-level key, such as ``"hue"`` or ``"sources"``
        key (str or None): the key inside that section, or None to classify the section as a
            whole

    Returns:
        str: :data:`FIXED` or :data:`COLLECTOR`; a section asked about as a whole is a
        collector setting only when it is one in its entirety
    """
    if section in _COLLECTOR_TOP_LEVEL:
        return COLLECTOR
    if key is None or section not in _COLLECTOR_KEYS:
        return FIXED
    return COLLECTOR if key in _COLLECTOR_KEYS[section] else FIXED


def collector_keys():
    """Return every collector setting by name: what an MCP client may change.

    Returns:
        dict: ``top_level``, the sorted keys that are collector settings as a whole, and
        ``sections``, each section that is split key by key mapped to its sorted collector keys
    """
    return {
        "top_level": sorted(_COLLECTOR_TOP_LEVEL),
        "sections": {section: sorted(keys) for section, keys in sorted(_COLLECTOR_KEYS.items())},
    }


def _split_section(section):
    """Return whether a section is divided between the two files key by key.

    Args:
        section (str): the top-level key

    Returns:
        bool: True for a section holding both kinds of setting
    """
    return section in _COLLECTOR_KEYS


def misplaced(document, kind):
    """Return the settings in a document that belong in the other file.

    Args:
        document (dict): one file's parsed contents
        kind (str): which file it is, :data:`FIXED` for ``settings.yaml`` or :data:`COLLECTOR`
            for ``collectors.yaml``

    Returns:
        list: the dotted names of the settings that do not belong there, in document order;
        empty when everything is in the right place
    """
    wrong = []
    for section, value in document.items():
        section_name = str(section)
        if _split_section(section_name) and value is None:
            # A section whose keys are all commented out, as the example ships controls.
            continue
        if _split_section(section_name) and isinstance(value, dict):
            wrong.extend(f"{section_name}.{key}" for key in value if classify(section_name, str(key)) != kind)
        elif _split_section(section_name) and kind == COLLECTOR:
            # A split section that is not a mapping cannot be checked key by key; refuse it
            # here rather than let it shadow the fixed half on merge.
            wrong.append(section_name)
        elif not _split_section(section_name) and classify(section_name) != kind:
            wrong.append(section_name)
    return wrong


def split(document):
    """Divide one combined settings document into its fixed and collector parts.

    Used to migrate a single-file configuration.  Key order within each part follows the
    original, and a split section whose keys are all of one kind appears only in that part.

    Args:
        document (dict): a parsed single-file configuration

    Returns:
        tuple: ``(fixed, collector)``, two new dicts that together hold every key of the
        original exactly once
    """
    fixed, collector = {}, {}
    for section, value in document.items():
        section_name = str(section)
        if _split_section(section_name) and isinstance(value, dict):
            for key, item in value.items():
                target = collector if classify(section_name, str(key)) == COLLECTOR else fixed
                target.setdefault(section, {})[key] = item
        else:
            target = collector if classify(section_name) == COLLECTOR else fixed
            target[section] = value
    return fixed, collector


def merge(fixed, collector):
    """Combine the two files into the one settings dict the rest of the program reads.

    The caller has already checked each file with :func:`misplaced`, so the two cannot set the
    same key: a split section is merged key by key and every other key comes from one file.

    Args:
        fixed (dict): the parsed ``settings.yaml``
        collector (dict): the parsed ``collectors.yaml``

    Returns:
        dict: a new dict holding both
    """
    merged = dict(fixed)
    for section, value in collector.items():
        if value is None and _split_section(str(section)):
            # Every key commented out: it holds nothing, so it must not blank the fixed half.
            continue
        if isinstance(value, dict) and isinstance(merged.get(section), dict):
            merged[section] = {**merged[section], **value}
        else:
            merged[section] = value
    return merged


def collectors_path(state_dir):
    """Return where the collector settings live for a state directory.

    Args:
        state_dir (str): the directory runtime state lives in, from
            :func:`johomu.general.resolve_state_dir`

    Returns:
        str: the path of ``collectors.yaml`` in it
    """
    return os.path.join(state_dir, COLLECTORS_FILE)
