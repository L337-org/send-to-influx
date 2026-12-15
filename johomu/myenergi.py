"""Functions to get MyEnergi data ready to send to InfluxDB."""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2025 Gavin Lucas"
__license__ = "MIT"

import datetime
from dataclasses import dataclass
import requests
from requests.auth import HTTPDigestAuth
from johomu.influx import DataHandler, escape_key_or_tag_value
from johomu.exceptions import ConfigError, SourceConnectionError
from johomu.general import render_external, render_values

# The device types that share the `myenergi` measurement, each its own source and settings
# block. Used to check label uniqueness across all three, since a label is the `device` tag
# value and two blocks agreeing on one would merge their series.
DEVICE_SOURCES = ("zappi", "eddi", "harvi")

# A newline cannot appear in a line protocol tag value: it is what separates points, so
# one inside a tag ends the point early and turns the rest into a second point. Written
# with chr() rather than escapes so it cannot be mangled by a shell or an editor.
NEWLINES = (chr(10), chr(13))

# Field descriptions that Zappi and Eddi both need, written once so the two cannot end up
# saying different things about the same MyEnergi field.
#
# `vol` deliberately carries no unit: MyEnergi's own documentation disagrees with itself
# about the scale (some of it says deciVolts), this project does not rescale, and declaring
# "V" would put a number on a chart's axis that may be ten times the real voltage. Saying so
# is the honest answer; guessing is not.
_VOL_DESCRIPTION = (
    "Supply voltage exactly as the API returns it, never rescaled - some MyEnergi "
    "documentation calls this deciVolts, so check it against the device before trusting the scale."
)

# `sta` is a code MyEnergi publishes no authoritative table for, so no `codes` map is
# declared: an invented one would decode a state to a confident, wrong label.
_STA_DESCRIPTION = "Raw MyEnergi status code; MyEnergi documents no value table, so it is passed through undecoded."

# The zappi's plug status codes, as the community documents them: MyEnergi publishes none.
# They appear to be the IEC 61851 control-pilot states, the letter the state and the digit
# whether the charger is offering power.
PST_CODES = {
    "A": "car disconnected",
    "B1": "car connected",
    "B2": "waiting for the car",
    "C1": "car ready to charge",
    "C2": "charging",
    "F": "fault",
}

#: The values of ``plug_state``, the number written beside ``pst`` so a control's rules can read
#: it: rules read only numbers. Ordered so ``> 0`` is "a car is plugged in" and ``== 2`` is
#: "charging", with fault and an unknown code both below zero, the safe side for a rule that
#: starts something only when a car is there.
PLUG_STATE_CODES = {
    -2: "unknown code",
    -1: "fault",
    0: "no car",
    1: "car connected, not charging",
    2: "charging",
}

# By the code's letter, so a digit not in the table still maps by its state. C and D are the
# states in which a car asks for power, but only their digit 2, the charger offering it, is
# charging: C1 is a car ready with nothing delivered, so it is connected rather than charging.
_PLUG_STATE_OF_LETTER = {"A": 0, "B": 1, "C": 1, "D": 1, "E": -1, "F": -1}
_CHARGING_LETTERS = frozenset({"C", "D"})

_PST_DESCRIPTION = (
    "Plug status as the zappi reports it, passed through exactly as it arrived; the meanings are the "
    "community's, as MyEnergi publishes none. plug_state is the same as a number a control's rule can read."
)
_PLUG_STATE_DESCRIPTION = (
    "The plug status pst as a number, written whenever pst is collected: above 0 a car is plugged in, 2 it is "
    "charging. "
    "A pst code with no known meaning is -2, not left unwritten, so a stale plugged-in value cannot outlive it."
)


def plug_state(pst):
    """Return the ``plug_state`` number for a ``pst`` code.

    Never raises: a code with no known meaning is a value, -2, because leaving it unwritten
    would leave the previous state readable until it aged out.

    Args:
        pst (object): the plug status code as the zappi reported it, such as "B1"

    Returns:
        float: one of :data:`PLUG_STATE_CODES`' keys, as the collector writes every number
    """
    code = pst.strip().upper() if isinstance(pst, str) else ""
    letter, digit = code[:1], code[1:]
    if letter in _CHARGING_LETTERS and digit == "2":
        return 2.0
    return float(_PLUG_STATE_OF_LETTER.get(letter, -2))


# The four day/hour energy fields, which are per-hour buckets rather than daily totals.
_HOURLY_DESCRIPTION = "Energy {} during the current hour; resets on the hour, so read its last value, not a mean."


@dataclass(frozen=True)
class MyEnergiDevice:
    """One configured MyEnergi device.

    Which serial identifies it, what to call it, and which fields to collect.

    ``label`` is the emitted ``device`` tag value, not a display name - see
    ``enumerate_devices``. ``fields`` is None when everything the API returns should be
    written.

    Attributes:
        serial (str): the device serial the API identifies it by.
        label (str): the value written as the ``device`` tag.
        fields (list or None): which fields to collect, or None for everything the API returns.
    """

    serial: str
    label: str
    fields: "list[str] | None"


def enumerate_devices(source, source_settings):
    """Return the devices configured for one MyEnergi source, plus any problems found.

    Two config shapes, and both may appear together. A ``serial`` at the top of the block is
    the legacy single-device form every existing install has; its ``label`` is optional and
    **defaults to the source name**, which is what keeps such an install writing
    ``device=zappi`` exactly as before and is why this feature needs no data migration. A
    ``devices:`` list adds further devices, and each entry must name its ``label``
    explicitly - there is no sensible default for the second device, and deriving one from
    the serial would produce exactly the unreadable tag values that tagging by label exists
    to avoid.

    ``fields`` resolves device-first, then block-level, then everything the API returns, so
    a shared list can be written once and overridden per device.

    Follows ``philipshue.enumerate_bridges``' shape - (devices, errors, warnings) - so the
    two instanced sources report configuration problems the same way, and validation can
    treat them alike.

    Args:
        source (str): the source name, used as the legacy device's default label
        source_settings (dict or None): that source's settings block

    Returns:
        tuple: (devices, errors, warnings)
    """
    if not isinstance(source_settings, dict):
        return [], [f"{source} settings must be a mapping"], []
    devices, errors, warnings = [], [], []
    block_fields, block_field_errors = _checked_fields(source, source_settings.get("fields"))
    errors.extend(block_field_errors)

    if source_settings.get("serial") is not None:
        serial, serial_errors = _checked_serial(source, source_settings["serial"])
        errors.extend(serial_errors)
        label, label_errors = _checked_legacy_label(source, source_settings)
        errors.extend(label_errors)
        # Not created when its fields failed validation either, matching the entry path
        # below. Unreachable while validate_settings() raises on any error, but the
        # alternative default would be to treat a broken `fields` as "collect everything",
        # which is the wrong way to fail if this ever became reachable.
        if serial is not None and label is not None and not block_field_errors:
            devices.append(MyEnergiDevice(serial=serial, label=label, fields=block_fields))

    raw = source_settings.get("devices")
    if raw is None:
        # A bare `devices:` key parses as None. Treated as absent rather than rejected, the
        # same way the shipped `sources:` key behaves when every entry is commented out. If
        # that leaves the block with no device at all, the source simply expands to no
        # worker and the existing nothing-to-collect path explains why.
        raw = []
    if not isinstance(raw, list):
        errors.append(f"{source}.devices must be a list (got {type(raw).__name__})")
        raw = []

    for index, entry in enumerate(raw):
        device, entry_errors = _device_from_entry(f"{source}.devices[{index}]", entry, block_fields)
        errors.extend(entry_errors)
        if device is not None:
            devices.append(device)

    errors.extend(_duplicate_errors(source, devices))
    if not devices:
        warnings.append(f"no {source} device is configured, so {source} will not be collected")
    return devices, errors, warnings


def _checked_label(position, label, what="label"):
    """Return a label as a stripped, writable string, or an error saying why not.

    A label becomes the InfluxDB ``device`` tag, and the line protocol has no escape for a
    newline - a newline is what separates points, so one inside a tag value ends the point
    early and turns the remainder into a *second* point. Reproduced with a label of
    "Garage<newline>myenergi,device=Injected fake=1", which produced an extra point nobody
    configured. Rejected here, at the configuration boundary, where the error can name the
    key at fault; ``escape_key_or_tag_value()`` refuses one too, as the backstop that makes
    it unreachable by any route.

    Args:
        position (str): what to name in the message
        label (object): the configured value
        what (str): the key name, for the message

    Returns:
        tuple: (label, errors); label is None when there are errors
    """
    if not isinstance(label, str):
        return None, [f"{position}.{what} must be a name (got {type(label).__name__})"]
    stripped = label.strip()
    if not stripped:
        return None, [f"{position}.{what} is blank"]
    if any(char in stripped for char in NEWLINES):
        return None, [
            f"{position}.{what} must not contain a newline - it becomes an InfluxDB tag, "
            f"and a newline there would split the point in two"
        ]
    return stripped, []


def _checked_legacy_label(source, source_settings):
    """Return the label for the legacy top-of-block device, or an error saying why not.

    An **absent** label defaults to the source name, which is what keeps an existing install
    writing ``device=zappi`` and is why this feature needed no data migration.

    A **present but blank or non-string** label is an error rather than falling back to that
    default. The two cases are different intentions: no label means none was wanted, while
    ``label: "   "`` means one was wanted and got typed wrongly. Falling back there would
    hand the operator ``device=zappi`` when they asked for a name, so their dashboard would
    show the wrong thing with nothing saying why - and it would treat the same mistake more
    leniently than a ``devices:`` entry does, where a blank label is refused.

    Args:
        source (str): the source name, used as the default and in messages
        source_settings (dict): that source's settings block

    Returns:
        tuple: (label, errors); label is None when there are errors
    """
    if "label" not in source_settings or source_settings["label"] is None:
        return source, []
    label, errors = _checked_label(source, source_settings["label"])
    if not errors:
        return label, []
    # The blank case gets an extra hint that removing the key restores the default, which
    # only applies to this optional legacy form.
    return None, [
        e + f" - remove it to fall back to {source!r}, or give it a name" if e.endswith("is blank") else e
        for e in errors
    ]


def _device_from_entry(position, entry, block_fields):
    """Build one device from a ``devices:`` entry, or report why it cannot be built.

    Extracted from ``enumerate_devices`` to keep it inside the project's complexity limit
    once each field gained validation.

    Args:
        position (str): what to name in messages, e.g. "zappi.devices[0]"
        entry (object): the list entry as parsed from YAML
        block_fields (list or None): the block-level fields list, used when the entry names none

    Returns:
        tuple: (device, errors); device is None when there are errors
    """
    if not isinstance(entry, dict):
        return None, [f"{position} must be a mapping (got {type(entry).__name__})"]
    if entry.get("serial") is None:
        return None, [f"{position} has no serial"]
    serial, errors = _checked_serial(position, entry["serial"])
    # The checks return no value exactly when they return errors; both tested, so a type
    # checker sees the value is there.
    if errors or serial is None:
        return None, errors
    fields, errors = _checked_fields(position, entry.get("fields", block_fields))
    if errors:
        return None, errors
    if entry.get("label") is None:
        return None, [
            f"{position} has no label - every entry in a devices list must name one, "
            f"since the label is what identifies the device in InfluxDB and in answers"
        ]
    label, errors = _checked_label(position, entry["label"])
    if errors or label is None:
        return None, errors
    return MyEnergiDevice(serial=serial, label=label, fields=fields), []


def _checked_serial(position, value):
    """Return a device serial as a non-blank string, or an error saying why not.

    A blank serial was accepted before - only ``is None`` was tested - and failed much later
    at device selection, reported as "no device has serial ''" rather than as the
    configuration mistake it is.

    Args:
        position (str): what to name in the message, e.g. "zappi" or "zappi.devices[0]"
        value (object): the configured value

    Returns:
        tuple: (serial, errors); serial is None when there are errors
    """
    serial = str(value).strip()
    if not serial:
        return None, [f"{position} has a blank serial"]
    return serial, []


def _checked_fields(position, value):
    """Return a validated ``fields`` list, or an error saying why not.

    ``fields: "frq"`` - a bare string rather than a list - was accepted and then iterated
    character by character when filtering the API response, so the collector ran, wrote
    *nothing*, and said nothing about why. That is the worst shape a config mistake can take.
    It applied to the block-level list before devices existed, so this closes a latent bug as
    well as guarding the new path.

    Args:
        position (str): what to name in the message
        value (object): the configured value, or None

    Returns:
        tuple: (fields, errors); fields is None both on error and when nothing was configured, the latter meaning
            collect every field the API returns
    """
    if value is None:
        return None, []
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        return None, [
            f"{position}.fields must be a list of field names (got {type(value).__name__}); "
            f'a single field still needs to be a list, e.g. ["frq"]'
        ]
    bad = [item for item in value if not isinstance(item, str)]
    if bad:
        return None, [f"{position}.fields must contain only field names (got {', '.join(repr(b) for b in bad)})"]
    if any(not item.strip() for item in value):
        return None, [f"{position}.fields must not contain a blank field name"]
    # Stripped, because a padded name silently matches nothing in the API response: the field
    # would simply be missing from the written point with nothing saying why.
    return [item.strip() for item in value], []


def _duplicate_errors(source, devices):
    """Return errors for duplicate labels or serials within one source's devices.

    A repeated label means two devices writing to one series, silently interleaving two
    devices' readings; a repeated serial means two workers collecting the same device and
    overwriting each other at second precision. Both are self-contradictory config rather
    than something to warn about and continue past.

    Args:
        source (str): source name, for the messages
        devices (list): the devices enumerated so far

    Returns:
        list: error strings, empty when there are none
    """
    errors = []
    for attribute, description in (("label", "label"), ("serial", "serial")):
        seen, repeated = set(), set()
        for device in devices:
            value = getattr(device, attribute)
            if value in seen:
                repeated.add(value)
            seen.add(value)
        for value in sorted(repeated):
            errors.append(
                f"{source} has more than one device with {description} {value!r}; "
                f"each device needs its own {description}"
            )
    return errors


def duplicate_label_errors(settings):
    """Return errors for a label used by more than one MyEnergi source.

    Uniqueness has to span all three blocks, not just one: the types share the ``myenergi``
    measurement and the label is the ``device`` tag value, so a zappi and an eddi both
    labelled "Garage" would merge into a single series carrying both devices' fields.

    Args:
        settings (dict): parsed settings dictionary

    Returns:
        list: error strings, empty when there are none
    """
    owners = {}
    for source in DEVICE_SOURCES:
        devices, _, _ = enumerate_devices(source, settings.get(source))
        for device in devices:
            owners.setdefault(device.label, []).append(source)
    errors = []
    for label, sources in sorted(owners.items()):
        if len(sources) > 1:
            errors.append(
                f"MyEnergi label {label!r} is used by more than one source ({render_values(sources)}); "
                f"labels are the shared `device` tag, so they must be unique across zappi, eddi and harvi"
            )
    return errors


class MyEnergi(DataHandler):
    """Child class of DataHandler to get data from MyEnergi.

    Attributes:
        MINIMUM_INTERVAL (int): 60 - myenergi's cloud API rather than the hardware, and
            one known to be unreliable under load; shared by zappi, harvi and eddi.
        DEFAULT_MAX_AGE (int): 300 - live power, changing second to second; the one
            quantity here where a stale value is worse than none.
        MCP_INSTANCE_TAG (str): "device" - the trio share one measurement, so each point names
            which device produced it.
        MCP_TAG_FILTERS (dict): empty, and stays empty - the filter varies per instance, so it comes
            from ``mcp_tag_filters()`` rather than from a class constant that cannot vary.
    """

    # myenergi's cloud API rather than the hardware: a third party, and one whose director
    # service is known to be unreliable under load. Sixty seconds sits well inside the
    # shipped 300 while leaving a control real headroom, and applies to zappi, harvi and
    # eddi alike because they share this base and the same endpoint.
    MINIMUM_INTERVAL = 60
    # Live power, changing second to second as the sun goes behind a cloud or a car starts
    # charging. The one quantity here where a stale value is worse than no value: acting on
    # five-minute-old import power can mean doing exactly the wrong thing.
    DEFAULT_MAX_AGE = 300

    # All three types share the `myenergi` measurement, and `device` is the tag that tells
    # them apart - now carrying the operator's label rather than the type name. Naming it as
    # the instance axis is what lets a read scope to one device and report per device.
    # MCP_TAG_FILTERS is deliberately empty now: the filter is per instance, so it comes from
    # mcp_tag_filters() below rather than a class constant that cannot vary.
    MCP_INSTANCE_TAG = "device"
    MCP_TAG_FILTERS: dict = {}

    def device(self):
        """Return the configured device this handler collects from.

        ``self.instance`` is a device label; ``None`` means the first configured device, which
        is what keeps a single-device install - and every caller that builds a handler without
        an instance - behaving exactly as it did before this existed.

        Returns:
            MyEnergiDevice: the device

        Raises:
            ConfigError: nothing is configured, or the named label is not configured. Fatal rather than transient, so a
                worker whose device has been removed stops instead of retrying a doomed lookup forever
        """
        devices, errors, _ = enumerate_devices(self.source, self.source_settings)
        if errors:
            raise ConfigError("; ".join(errors))
        if not devices:
            raise ConfigError(f"no {self.source} device is configured")
        if self.instance is None:
            return devices[0]
        for device in devices:
            if device.label == self.instance:
                return device
        known = ", ".join(sorted(device.label for device in devices))
        raise ConfigError(f"no {self.source} device is labelled {self.instance!r}; configured labels: {known}")

    def mcp_tag_filters(self):
        """Scope reads to this handler's own device.

        A method rather than the class attribute because the answer depends on which device
        this handler serves. It also carries the type discrimination that
        ``MCP_TAG_FILTERS = {"device": "zappi"}`` used to: the three types share one
        measurement, so without a device filter a read of "the myenergi measurement" would
        return all three types' devices.

        Returns:
            dict: tag filters for this handler's reads
        """
        return {"device": self.device().label}

    def heartbeat_tags(self):
        """Tag the heartbeat with this device, matching the tag its own data carries.

        The base implementation would tag ``host=<instance>``, which for MyEnergi is a device
        label and not a host at all - so the health series would disagree with the
        measurement it reports on, and could not be joined to it. Several devices of one type
        would otherwise also share ``collector_status,source=zappi`` and overwrite each other
        at second precision, the same defect Speedtest had across hosts.

        This adds a ``device`` tag to a legacy install's heartbeat, where previously there was
        none. A deliberate emitted-data change on a liveness signal, noted in UNITS.md: old
        heartbeat points sit in an untagged series.

        Returns:
            dict: ``{"device": <this device's label>}``
        """
        return {"device": self.device().label}

    def auth_serial(self):
        """Return the serial used as the MyEnergi API's digest username.

        The credential is account-scoped rather than per device: the real zappi serial
        authenticates against the zappi, eddi *and* harvi endpoints alike, verified against
        the live account. So this defaults to the device's own serial, which is what every
        existing install already sends.

        ``myenergi.auth_serial`` overrides it, and exists because that account-scoping is not
        *proven* for a second device of one type - the test account has one zappi. If a
        second device's own serial turns out not to authenticate, this is already here and no
        one needs a config change to work around it.

        Returns:
            str: the serial to authenticate with
        """
        # Stripped, and ignored when that leaves nothing: `auth_serial: "   "` is truthy, so
        # it was sent as the Digest username and authentication simply failed, with nothing
        # pointing at three spaces in the config as the cause. Falling back is safe here -
        # unlike a blank `label`, which is refused, because the fallback for this *is* the
        # normal behaviour rather than a different answer.
        override = str(self.settings.get("myenergi", {}).get("auth_serial") or "").strip()
        if override:
            return override
        return self.device().serial

    def get_data_from_myenergi(self, url):
        """Get the data from the myenergi API.

        Args:
            url (str): full API endpoint URL

        Returns:
            dict: parsed JSON response

        Raises:
            SourceConnectionError: the API could not be reached, or answered with an error
        """
        # Get the data for the given serial from the MyEnergi API
        auth = HTTPDigestAuth(self.auth_serial(), self.settings["myenergi"]["apikey"])
        try:
            response = self.session.get(url, auth=auth, timeout=self.settings["myenergi"].get("timeout", 5))
        except requests.exceptions.RequestException as e:
            # Raised, not logged as well: every caller reports a failed read itself, and at
            # the level its own situation deserves. See the note in philipshue.py.
            raise SourceConnectionError(render_external(e)) from e

        if response.status_code == 200:
            pass
        elif response.status_code == 401:
            raise SourceConnectionError("Login unsuccessful. Please check username, password or URL.")
        else:
            raise SourceConnectionError(f"Login unsuccessful. Return code: {response.status_code}")

        try:
            return response.json()
        except requests.exceptions.JSONDecodeError as e:
            raise SourceConnectionError(f"Error parsing the MyEnergi API response - {render_external(e)}") from e

    def _parse_device_data(self, device_key, url_key):  # noqa: DOC502
        """Fetch data for a MyEnergi device and filter it to configured fields if set.

        The endpoint is per device *type* and returns every device of that type on the
        account, so the configured serial is what picks one out of the list. Taking index 0
        instead meant a second device of the same type was silently never collected, and an
        account owning none of that type raised ``IndexError`` - which the worker loop's
        broad handler caught, logged as "list index out of range", and retried forever
        without ever naming the cause.

        Args:
            device_key (str): settings/response key for the device, e.g. "eddi", "harvi", "zappi"
            url_key (str): settings key (under "myenergi") for the device's API URL, e.g. "eddi_url"

        Returns:
            dict: device data, filtered to the configured "fields" list if present

        Raises:
            SourceConnectionError: the account has no device of this type. Transient rather than fatal because a device
                can legitimately be mid-provisioning, and because an absent key is not distinguishable here from a
                temporary API oddity
            ConfigError: devices of this type came back but none has the configured serial. The account is reachable and
                the type exists, so the serial is simply wrong, and no amount of waiting fixes that - this stops the
                worker instead of backing off forever
        """
        device = self.device()
        myenergi_data = self.get_data_from_myenergi(self.settings["myenergi"][url_key])
        device_data = self._select_device(myenergi_data, device_key, device)

        # Fields resolve device-first, then block-level, then everything the API returned -
        # see enumerate_devices, which does that resolution once so this cannot disagree.
        if device.fields is not None:
            return {k: device_data[k] for k in device.fields if k in device_data}
        return device_data

    def _select_device(self, myenergi_data, device_key, device=None):
        """Pick the device matching this source's configured serial out of the API response.

        ``sno`` is the serial field - confirmed against the live MyEnergi API, where it is
        the only key in a device object whose value equals the configured serial. Compared
        as strings on both sides: an all-digit serial in ``settings.yaml`` is an ``int``
        unless quoted, so a raw comparison would never match and would look exactly like a
        wrong serial rather than a type mismatch.

        Args:
            myenergi_data (dict): the parsed API response
            device_key (str): the response key for this device type, e.g. "zappi"
            device (str or None): the serial to select, or None for this handler's configured one

        Returns:
            dict: the matching device's data

        Raises:
            SourceConnectionError: no device of this type in the response
            ConfigError: devices present, but none with the configured serial
        """
        # A missing key is treated as an empty list rather than allowed to raise KeyError:
        # the response shape is the vendor's to change, and a KeyError would escape the
        # SourceConnectionError/ConfigError split the worker loop relies on exactly as the
        # IndexError did.
        devices = myenergi_data.get(device_key) or []
        serial = (device or self.device()).serial
        for device in devices:
            if str(device.get("sno")) == serial:
                return device
        if not devices:
            raise SourceConnectionError(
                f"MyEnergi returned no {device_key} devices for this account - check that a "
                f"{device_key} is provisioned, or remove {device_key} from the configured sources"
            )
        # Name what the account does have: the difference between a message the operator
        # can act on and one that only says no.
        found = ", ".join(sorted(str(device.get("sno")) for device in devices)) or "(none reported a serial)"
        raise ConfigError(
            f"no {device_key} on this MyEnergi account has serial {serial!r}; "
            f"the account reports these {device_key} serials: {found}"
        )

    @staticmethod
    def _entry_hour(item):
        """Return which hour a day/hour entry describes.

        A missing ``hr`` is read as hour 0, not as "unknown". The MyEnergi API omits keys
        whose value is zero - which is why every reader here is a ``.get(key, 0)`` - so
        the midnight entry arrives without one. The previous ``-1`` default meant hour 0
        could never be matched, and asking for it fell through to summing the whole day.

        Harmless under the other reading, too: if the API does always send ``hr``, this
        default never fires. It can only turn a miss into a hit.

        Args:
            item (dict): one entry from the day/hour response

        Returns:
            int: the hour the entry describes
        """
        return item.get("hr", 0)

    def dayhour_results(self, year, month, day, hour=None):
        """Get the data for a specific day.

        Args:
            year (str): four-digit year, e.g. "2026"
            month (str): zero-padded month, e.g. "06"
            day (str): zero-padded day, e.g. "29"
            hour (int or None): hour of the day (0-23); if None, results for the whole day are returned

        Returns:
            dict: Charge, Import, Export and Genera values in kWh
        """
        # Get the Day/Hour data from the MyEnergi API - this handler's own device, so a
        # second zappi's day totals are its own rather than the first one's.
        serial = self.device().serial
        dayhour_url = self.settings["myenergi"]["dayhour_url"] + serial
        response_data = self.get_data_from_myenergi(dayhour_url + "-" + str(year) + "-" + str(month) + "-" + str(day))
        charge_amount = 0
        import_amount = 0
        export_amount = 0
        genera_amount = 0

        # Select, then total. The two modes were entangled - accumulate every entry, and
        # overwrite with one of them on a match - which is what let a *failure* to match
        # fall through and return the day so far under a field meaning "this hour".
        # Demonstrated on a day importing 1 kWh per hour: asking for hour 13 with that
        # hour's entry missing returned 13 kWh. Midnight was the only harmless case, the
        # day so far and hour 0 being the same thing, so the error grew through the day.
        entries = response_data.get("U" + serial) or []
        if hour is not None:
            # An absent hour means no energy recorded in it yet, which is zero - not the
            # accumulated day. There is deliberately no fallback: a wrong value under the
            # right name is worse than a zero, because nothing downstream can tell.
            matched = next((item for item in entries if self._entry_hour(item) == hour), None)
            entries = [matched] if matched is not None else []

        # Tot up the data: one entry for a specific hour, every entry for the whole day.
        for item in entries:
            charge_amount += item.get("h1d", 0)
            import_amount += item.get("imp", 0)
            export_amount += item.get("exp", 0)
            genera_amount += item.get("gep", 0)

        # Convert and round the data to 4 decimal places
        data = {
            "Charge": round((charge_amount / 3600 / 1000), 4),
            "Import": round((import_amount / 3600 / 1000), 4),
            "Export": round((export_amount / 3600 / 1000), 4),
            "Genera": round((genera_amount / 3600 / 1000), 4),
        }

        return data


class Zappi(MyEnergi):
    """Child class of MyEnergi (which is in turn a child of DataHandler) to get data from a Zappi.

    Attributes:
        MCP_DESCRIPTION (str): what this source advertises to an MCP client.
        MCP_MEASUREMENT (str): "myenergi" - the charger shares one measurement with its
            siblings, told apart by the ``device`` tag rather than by measurement.
        MCP_FIELD_METADATA (dict): units and aggregation kinds for this device's fields.
    """

    MCP_DESCRIPTION = "MyEnergi Zappi EV charger: charge and session energy, grid/generation power, and status."

    # All three MyEnergi devices share the "myenergi" measurement, distinguished
    # by the device tag - so the read schema needs both the measurement override
    # and the tag filter, or a query for one device would return all three.
    MCP_MEASUREMENT = "myenergi"
    MCP_FIELD_METADATA = {
        "frq": {"unit": "Hz", "kind": "gauge"},
        "vol": {"kind": "gauge", "description": _VOL_DESCRIPTION},
        "gen": {"unit": "W", "kind": "gauge", "description": "Power being generated locally, e.g. by solar."},
        "grd": {"unit": "W", "kind": "gauge", "description": "Power flowing to or from the grid."},
        "che": {
            "unit": "kWh",
            "kind": "counter",
            "description": "Energy delivered so far in the current charging session; resets when it ends.",
        },
        "sta": {"kind": "state", "description": _STA_DESCRIPTION},
        "pst": {"kind": "state", "codes": PST_CODES, "description": _PST_DESCRIPTION},
        "plug_state": {"kind": "state", "codes": PLUG_STATE_CODES, "description": _PLUG_STATE_DESCRIPTION},
        # These four are per-hour buckets from the day/hour endpoint, not day totals: the
        # collector asks for the current hour, so each one grows through the hour and drops
        # back at the top of the next. A mean across a day is therefore meaningless, and the
        # useful reading is the last value within each hour.
        #
        # An hour the API has no entry for reads 0 - nothing recorded in it yet. That used
        # to fall through to the day so far under this same field name; see
        # dayhour_results for what that cost and why it is now a selection rather than an
        # accumulation.
        "Charge": {"unit": "kWh", "kind": "counter", "description": _HOURLY_DESCRIPTION.format("delivered to the car")},
        "Import": {"unit": "kWh", "kind": "counter", "description": _HOURLY_DESCRIPTION.format("imported")},
        "Export": {"unit": "kWh", "kind": "counter", "description": _HOURLY_DESCRIPTION.format("exported")},
        "Genera": {"unit": "kWh", "kind": "counter", "description": _HOURLY_DESCRIPTION.format("generated")},
        "wifiLink": {"kind": "state", "description": "Wi-Fi link status as MyEnergi reports it."},
        "ethernetLink": {"kind": "state", "description": "Ethernet link status as MyEnergi reports it."},
        "newAppAvailable": {"kind": "state", "description": "Flag: a newer MyEnergi app version exists."},
        "newBootloaderAvailable": {"kind": "state", "description": "Flag: a newer bootloader exists."},
    }

    def get_data(self):
        """Get the data from the Zappi.

        Returns:
            dict: data
        """
        # The label, escaped: send_data() takes the header verbatim, so a label
        # containing a comma, space or equals would end the tag set early and
        # silently corrupt the point. A legacy install's label defaults to the
        # source name, so this stays byte-identical to what it already writes.
        self.influx_header = f"myenergi,device={escape_key_or_tag_value(self.device().label)} "
        self.data = self.parse_zappi_data()
        return self.data

    def parse_zappi_data(self):
        """Parse the data from the myenergi to get the values we want.

        Returns:
            dict: data
        """
        # Get the data for the Zappi from the MyEnergi API
        zappi_data = self._parse_device_data("zappi", "zappi_url")
        # Derived wherever pst is collected, so listing "pst" in fields is all it takes.
        if "pst" in zappi_data:
            zappi_data["plug_state"] = plug_state(zappi_data["pst"])

        # Get the day/hour data for the Zappi. The MyEnergi day/hour API is keyed by UTC,
        # so the day/hour must be computed in UTC too - using local time would pick the
        # wrong hour (or the wrong day, around midnight) whenever local time isn't UTC.
        now = datetime.datetime.now(datetime.UTC)
        day_data = self.dayhour_results(
            now.strftime("%Y"),
            now.strftime("%m"),
            now.strftime("%d"),
            now.hour,
        )

        return zappi_data | day_data


class Eddi(MyEnergi):
    """Child class of MyEnergi to get data from an Eddi hot water diverter.

    Attributes:
        MCP_DESCRIPTION (str): what this source advertises to an MCP client.
        MCP_MEASUREMENT (str): "myenergi" - the diverter shares one measurement with its
            siblings, told apart by the ``device`` tag rather than by measurement.
        MCP_FIELD_METADATA (dict): units and aggregation kinds for this device's fields.
    """

    MCP_DESCRIPTION = "MyEnergi Eddi hot-water diverter: diversion power, tank temperatures, and status."
    MCP_MEASUREMENT = "myenergi"
    MCP_FIELD_METADATA = {
        "frq": {"unit": "Hz", "kind": "gauge"},
        "vol": {"kind": "gauge", "description": _VOL_DESCRIPTION},
        "div": {"unit": "W", "kind": "gauge", "description": "Power being diverted into the immersion heater."},
        "che": {
            "unit": "kWh",
            "kind": "counter",
            "description": "Energy diverted so far today; resets at midnight.",
        },
        "sta": {"kind": "state", "description": _STA_DESCRIPTION},
        "hno": {"kind": "state", "description": "Which heater output is active, 1 or 2."},
        "tp1": {"unit": "°C", "kind": "gauge", "description": "Hot-water tank probe 1."},
        "tp2": {"unit": "°C", "kind": "gauge", "description": "Hot-water tank probe 2."},
    }

    def get_data(self):
        """Get the data from the Eddi.

        Returns:
            dict: data
        """
        # The label, escaped: send_data() takes the header verbatim, so a label
        # containing a comma, space or equals would end the tag set early and
        # silently corrupt the point. A legacy install's label defaults to the
        # source name, so this stays byte-identical to what it already writes.
        self.influx_header = f"myenergi,device={escape_key_or_tag_value(self.device().label)} "
        self.data = self.parse_eddi_data()
        return self.data

    def parse_eddi_data(self):
        """Parse the data from the MyEnergi API for the Eddi device.

        Returns:
            dict: data
        """
        return self._parse_device_data("eddi", "eddi_url")


class Harvi(MyEnergi):
    """Child class of MyEnergi to get data from a Harvi CT clamp energy monitor.

    Attributes:
        MCP_DESCRIPTION (str): what this source advertises to an MCP client.
        MCP_MEASUREMENT (str): "myenergi" - the monitor shares one measurement with its
            siblings, told apart by the ``device`` tag rather than by measurement.
        MCP_FIELD_METADATA (dict): units and aggregation kinds for this device's fields.
    """

    MCP_DESCRIPTION = "MyEnergi Harvi energy monitor: CT-clamp power readings per channel."
    MCP_MEASUREMENT = "myenergi"
    MCP_FIELD_METADATA = {
        "ectp1": {"unit": "W", "kind": "gauge", "description": "Power measured by CT clamp channel 1."},
        "ectp2": {"unit": "W", "kind": "gauge", "description": "Power measured by CT clamp channel 2."},
        "ectp3": {"unit": "W", "kind": "gauge", "description": "Power measured by CT clamp channel 3."},
        # Text, so a query returns the channel's name rather than a number - which is what
        # makes ectp1..3 interpretable at all ("Grid", "Solar", ...).
        "ectt1": {"kind": "state", "description": 'Name given to CT clamp channel 1, e.g. "Grid".'},
        "ectt2": {"kind": "state", "description": "Name given to CT clamp channel 2."},
        "ectt3": {"kind": "state", "description": "Name given to CT clamp channel 3."},
    }

    def get_data(self):
        """Get the data from the Harvi.

        Returns:
            dict: data
        """
        # The label, escaped: send_data() takes the header verbatim, so a label
        # containing a comma, space or equals would end the tag set early and
        # silently corrupt the point. A legacy install's label defaults to the
        # source name, so this stays byte-identical to what it already writes.
        self.influx_header = f"myenergi,device={escape_key_or_tag_value(self.device().label)} "
        self.data = self.parse_harvi_data()
        return self.data

    def parse_harvi_data(self):
        """Parse the data from the MyEnergi API for the Harvi device.

        Returns:
            dict: data
        """
        return self._parse_device_data("harvi", "harvi_url")
