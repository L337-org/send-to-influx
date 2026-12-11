"""What a control had done when it last ran: its devices, and its loop's own memory.

Named for the transitions because that is the bulk of it and the part with a rule attached.
The PID's integral lives in the same file for the same reason the device states do - it is
what this control knew, it is worthless to anybody else, and it must not outlive the document
that produced it.



``min_transition_seconds`` is a promise to the hardware: do not switch this more often
than that. It used to be kept only *inside* a cycle window, because the planner is a pure
function of one window and had nothing to remember a previous one by - so a minimum longer
than the window could not be honoured at all, and was refused by validation. That coupled
two settings that have nothing to do with each other: ``cycle_seconds`` is how often the
loop recomputes, and the minimum is a property of a relay or a compressor. Protecting a
slow device meant slowing the whole loop down.

This module is the memory that decouples them. One file per control, holding each device's
last commanded state and the moment it was commanded, so the planner can be told which
devices may not move yet and keep them where they are.

**Epoch seconds, on disk, rather than a monotonic clock in memory.** A control process is
restarted by the supervisor on every document reload as well as on failure, and a restart
asserting the safe state does not necessarily change anything - commanding ``unenergised``
on a heater that is already off is not a transition, so nothing would be recorded and an
in-memory clock would come back empty. A heater switched off a second before a reload could
then be switched on again immediately, which is precisely the thing the setting exists to
prevent.

Epoch seconds carry no time zone, so that part is free, but the wall clock can still step -
an NTP correction or somebody running ``date``. A backwards step would make the interval
negative and read as "no time has passed at all", freezing a device until the clock caught
up. A negative interval is therefore treated as zero elapsed, which errs towards holding the
device rather than switching it.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import contextlib
import json
import logging
import math
import os
import stat
import tempfile
import time
from typing import TypeGuard

from toinflux.controls import require_valid_control_name
from toinflux.exceptions import ConfigError
from toinflux.general import render_values, resolve_state_dir

#: Where the logs live. Beside the control documents rather than among them: ``list_controls``
#: filters by suffix so a stray file there would be ignored, but a directory holding one kind
#: of thing is easier to reason about than one holding two, and these are written every cycle
#: while the documents are written by hand.
TRANSITION_DIR_NAME = "transitions"

#: Nothing here brings a transition forward, deliberately.
#:
#: An earlier version allowed one to happen up to half a window early, so that a minimum
#: falling just after a window boundary was not rounded up to the next one. It was wrong in
#: both directions. It released devices early - measured at 899 seconds against a 900-second
#: minimum, and at 100 against 120 - which is the one direction that breaks the promise the
#: setting makes to the hardware. And it was unnecessary, because the freeze only ever decides
#: anything when the minimum is longer than the window: below that, `plan_window` already
#: keeps the spacing on its own, by requiring both dwells to be at least the minimum, which
#: also spaces the change at a window boundary from the one before it.
#:
#: So the error is now always in the safe direction and is bounded by one window, which is by
#: definition shorter than the minimum wherever this code decides anything at all.


def usable_number(value) -> TypeGuard[float]:
    """Whether a stored number is one this module can actually use.

    **Finite, and not a bool.** `isinstance(x, (int, float))` admits both, and a hand-edited
    or interrupted file can hold either. Asked of a moment and of the loop's integral, because
    the failure is the same shape for both: a value that arithmetic accepts and then means
    nothing. An infinite `at` makes `now - at` negative for ever,
    which the backwards-clock clamp reads as "no time has passed" - so the device looks as
    though it has just moved, on every cycle, and its transition minimum freezes it
    permanently. A nan does the same by a different route, because every comparison against
    it is False. `True` is simply the epoch's second, which is merely wrong.

    Args:
        value (object): whatever the file held

    Returns:
        bool: True where it can be used as a moment
    """
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        # An arbitrarily large JSON integer - `10**1000` is a legal literal, and this file is
        # one somebody can edit. `isfinite` and `float` both raise on it rather than answering,
        # so the guard that exists to keep a corrupt cache recoverable would itself have been
        # the thing that stopped the control starting.
        return False


def _usable_identity(value):
    """Return a stored identity in the shape it was written, or None where it is not.

    What `controls.device_identity` produces is a tuple of ``(key, value)`` pairs of strings,
    which JSON returns as a list of two-element lists. Anything else is a file somebody has
    edited or a write that was interrupted, and the readers downstream assume the shape: one
    of them builds a `dict` out of it.

    Args:
        value (object): whatever the file held

    Returns:
        tuple or None: the identity as a tuple of pairs, or None where it is unusable
    """
    if value is None or not isinstance(value, (list, tuple)):
        return None
    pairs = []
    for item in value:
        # A string is excluded explicitly: `dict(["ab"])` is `{"a": "b"}`, so a two-character
        # string passes a length check and turns a corrupt file into a plausible identity.
        if isinstance(item, str) or not isinstance(item, (list, tuple)) or len(item) != 2:
            return None
        key, held = item
        if not isinstance(key, str) or not isinstance(held, str):
            return None
        pairs.append((key, held))
    return tuple(pairs)


#: The file's only top-level keys, and all the reader looks at. See `TransitionLog._sections`.
#: ``plan`` is what the control's planner last reported, for `get_control_state`; nothing the
#: control does reads it back. ``bias`` is a planned control's estimate of how far its model is
#: off its plant, which it does read back - see `TransitionLog.bias_state`.
SECTIONS = ("devices", "pid", "plan", "bias")


def _empty_sections():
    """Return the sections of a log with nothing in it.

    Returns:
        dict: each of :data:`SECTIONS`, empty
    """
    return {key: {} for key in SECTIONS}


def _usable_entries(devices):
    """Return only the device entries that carry a moment, which is what makes them useful.

    Applied here rather than inside the read, because the read now hands back both sections
    and only this half has a shape worth insisting on.

    Args:
        devices (dict): the stored device section

    Returns:
        dict: device name to its entry, dropping anything malformed
    """
    usable = {}
    for device, entry in devices.items():
        if not (isinstance(device, str) and isinstance(entry, dict) and usable_number(entry.get("at"))):
            continue
        identity = _usable_identity(entry.get("for"))
        if identity != entry.get("for"):
            # **Normalised, not discarded.** A corrupt identity reached `dict()` in
            # `get_control_state` and raised there, and one shaped `["ab"]` was worse still:
            # `dict(["ab"])` is `{"a": "b"}`, so a hand-edited file became a plausible-looking
            # identity rather than an obvious fault. This file is a cache, and an unreadable
            # one should cost a transition sooner than asked, never a control that will not
            # run or a scale that is quietly wrong.
            #
            # The entry keeps its moment, so the device is still held for its minimum, and
            # loses only the identity it cannot prove - which makes `_hold` decline to reuse
            # the value, so the device gets a fresh command. Dropping the whole entry would
            # have thrown the moment away too and switched a device sooner than its document
            # promised, which is the one direction this module says to err away from.
            entry = {**entry, "for": identity}
        usable[device] = entry
    return usable


def transition_dir(settings_file=None):
    """Return the directory transition logs are stored in.

    Args:
        settings_file (str or None): the settings path the process was started with

    Returns:
        str: the directory holding one log per control
    """
    return os.path.join(resolve_state_dir(settings_file), TRANSITION_DIR_NAME)


def transition_path(name, settings_file=None):  # noqa: DOC502
    """Return the path of one control's transition log.

    Args:
        name (str): the control's name
        settings_file (str or None): the settings path the process was started with

    Returns:
        str: the file the log is kept in

    Raises:
        ConfigError: the name is not one the store permits
    """
    require_valid_control_name(name)
    return os.path.join(transition_dir(settings_file), f"{name}.json")


class TransitionLog:
    """One control's record of when each device last changed, and what it was set to.

    Carries ``entries`` (device name to ``{"state": bool, "at": epoch seconds}``).

    Read once when the control starts and rewritten whenever a device actually changes.
    Every device command in this project goes through one function, so there is one place
    that writes this and it cannot be bypassed by a path somebody adds later.
    """

    def __init__(self, name, settings_file=None, clock=time.time):
        """Load a control's log, or start an empty one.

        Args:
            name (str): the control's name
            settings_file (str or None): the settings path the process was started with
            clock (callable): returns epoch seconds, injectable so a test is not a wait
        """
        self.name = name
        self.settings_file = settings_file
        self._clock = clock
        self.path = transition_path(name, settings_file)
        # **One open, both halves from the same parse.** They used to be read separately, and
        # `_read_loop` claimed in its own docstring that they could not disagree about which
        # version of the file they came from - which the code did not provide. The control
        # replaces this file atomically every cycle, so a reader landing between the two opens
        # could pair one generation's device entries with another's loop state.
        sections = self._load()
        self.entries = _usable_entries(sections["devices"])
        self._pid = sections["pid"]
        self._plan = sections["plan"]
        self._bias = sections["bias"]

    def _load(self):
        """Return both stored sections, from a single read of the file.

        One open rather than two, so the device entries and the loop state cannot come from
        different generations of a file the control rewrites every cycle.


        A log that cannot be read is not a reason to refuse to run: it is a cache of when
        things happened, and the worst an empty one costs is one transition sooner than the
        operator asked for. Refusing to start the control over it would trade a minor
        imprecision for no heating at all, which is the wrong way round. It is logged,
        because silently losing the record is how a device ends up being switched more often
        than its document says and nobody knows why.

        Returns:
            dict: ``{"devices": mapping, "pid": mapping}``, either possibly empty
        """
        try:
            with open(self.path, encoding="utf-8") as handle:
                # Parsed raw and checked here, before it is split into sections: the splitter
                # answers "which half is which" and turns anything unusable into two empty
                # ones, so a file holding a list would otherwise read as simply having nothing
                # in it rather than as the broken file it is.
                stored = json.load(handle)
        except FileNotFoundError:
            # Nothing has been commanded yet, which is the ordinary state of a control that
            # has never run. Not worth a line.
            return _empty_sections()
        except (OSError, ValueError, RecursionError) as exc:
            # RecursionError because deeply nested JSON raises it rather than a ValueError, and
            # escaping here would stop the control starting and a safe state being applied, for
            # the sake of a cache whose loss costs one early transition.
            logging.warning(
                "Control %r could not read its transition log at %r, so every device may change "
                "once sooner than its minimum asks: %r",
                self.name,
                self.path,
                exc,
            )
            return _empty_sections()
        if not isinstance(stored, dict):
            logging.warning(
                "Control %r found a transition log at %r that is not a mapping, so it is being ignored",
                self.name,
                self.path,
            )
            return _empty_sections()
        ignored = [key for key in stored if key not in SECTIONS]
        unreadable = [key for key in SECTIONS if key in stored and not isinstance(stored[key], dict)]
        if ignored or unreadable:
            # Said, because what is dropped here is a device's minimum or the loop's integral,
            # and a control switching sooner than its document asks with nothing in the log to
            # say why is the failure this module exists to prevent. Once per load, not per key.
            logging.warning(
                # Each list truncated, so a hand-edited file cannot put an unbounded line in the journal.
                "Control %r ignored part of its transition log at %r (unknown keys: %.200s; sections "
                "that are not mappings: %.200s), so a device may change once sooner than its minimum asks",
                self.name,
                self.path,
                render_values(ignored),
                render_values(unreadable),
            )
        return self._sections(stored)

    @staticmethod
    def _sections(stored):
        """Return a stored document's sections, reading nothing else.

        Args:
            stored (dict): the parsed file, already known to be a mapping

        Returns:
            dict: ``{"devices": mapping, "pid": mapping, "plan": mapping, "bias": mapping}``, any
            possibly empty
        """
        # **Each section is read from its own key, and no value decides how another is read.**
        # The writer emits exactly these keys. Anything else at the top of the file - a
        # hand edit, or the flat shape an unreleased build wrote before the sections existed -
        # is ignored rather than guessed at. Earlier versions tried to read that flat shape
        # too, and every one could be fooled by corrupting one value, because a flat log may
        # name its devices `devices` and `pid` and so only a value's contents could tell the
        # two shapes apart. Nothing released ever wrote the flat shape, so dropping it costs at
        # most one early transition on a machine that ran the unreleased build.
        #
        # What is left has one property to check: damage is confined to where it happens. A
        # section that is not a mapping is empty and costs only itself. Within a section,
        # `_usable_entries` judges each device's entry on its own, and `loop_state` judges the
        # loop's memory. `_load` has already refused a file that is not a mapping at all.
        return {key: stored[key] if isinstance(stored.get(key), dict) else {} for key in SECTIONS}

    @property
    def loop(self):
        """Return the loop's stored memory as written, without judging it.

        :meth:`loop_state` answers "may this be resumed from", which is the question the
        control asks. This answers "what is written down", which is the question somebody
        diagnosing it asks - including when the answer is that it no longer matches the
        document, because that is the finding rather than a reason to withhold it.

        Returns:
            dict: the stored state, empty where there is none
        """
        return dict(self._pid)

    def loop_state(self, fingerprint, max_age, now=None):
        """Return the PID state worth resuming from, or None to start afresh.

        **Two guards, both erring towards starting afresh**, because the failure they prevent
        is a control commanding output on the strength of something that is no longer true,
        and the cost of being wrong the other way is only the settling time it already has
        today.

        The fingerprint is the stricter of the two. An integral is in the output's units, so
        it means one thing under one set of gains and ladder and something else under
        another - and the commonest restart there is happens to be the one that changes them,
        because the supervisor restarts a control whenever its document is edited.

        Age covers the rest: a process that has been down long enough for the room to move on
        should look at the room rather than at what it remembered.

        Args:
            fingerprint (str): what the current document's tuning and ladder hash to
            max_age (float): how old the state may be and still describe the present
            now (float or None): epoch seconds; read from the clock when None

        Returns:
            dict or None: the state to resume from, or None
        """
        state = self._pid
        if not state or state.get("fingerprint") != fingerprint:
            return None
        at = state.get("at")
        if not usable_number(at):
            return None
        if not usable_number(state.get("integral")):
            # **The integral, here rather than only at the far end.** `resume_from` refuses a
            # value it cannot use, but a state returned from this reader is a state the caller
            # announces it has resumed - so a nan left the control logging that it had put back
            # a memory it had in fact discarded, `true` came back as an integral of 1.0, and a
            # string broke the log line's own formatting. The device half of this file already
            # refuses what it cannot use; this half now does the same.
            return None
        moment = self._clock() if now is None else now
        # Clamped like every other age here: a wall clock that stepped backwards must not
        # make a stale state look fresh.
        if not 0 <= float(moment) - float(at) <= float(max_age):
            return None
        return state

    def loop_age(self, now=None):
        """Return how long ago the loop state was written, or None where there is none.

        Separate from :meth:`loop_state` because the controller needs the age in seconds and
        must not read the timestamp itself: this log is written with epoch time so that it
        survives a restart, while a hold is measured with a monotonic clock so that it is not
        confused by one. Handing over the elapsed seconds is the only safe traffic between
        the two.

        Args:
            now (float or None): epoch seconds; read from the clock when None

        Returns:
            float or None: seconds since it was written, never negative, or None
        """
        at = (self._pid or {}).get("at")
        if not usable_number(at):
            return None
        # Clamped, matching `elapsed`: a clock that moved backwards makes a negative age,
        # which would otherwise read as state from the future.
        return max(0.0, float(self._clock() if now is None else now) - float(at))

    def record_loop(self, state, fingerprint, now=None) -> None:
        """Note the loop's own memory, so a restart does not rebuild it from nothing.

        Args:
            state (dict): what the controller wants back, already plain values
            fingerprint (str): what the current document's tuning and ladder hash to
            now (float or None): epoch seconds; read from the clock when None
        """
        self._pid = {
            **state,
            "fingerprint": fingerprint,
            "at": float(self._clock() if now is None else now),
        }
        self._write()

    @property
    def plan(self):
        """Return what the control's planner last reported, as written, without judging it.

        Returns:
            dict: the stored report, empty where there is none
        """
        return dict(self._plan)

    def note_plan(self, report, now=None) -> None:
        """Note what the planner did this cycle, so it can be read from outside the process.

        Nothing in the control reads this back: it is for `get_control_state`, which otherwise
        could say that planning stopped but not why, the reason reaching only the service log.
        **Not written here**: the loop's state is written a moment later, and that write carries
        this, rather than the file being rewritten twice a cycle. A cycle that fails before it
        gets that far leaves the last report written, which its age shows.

        Args:
            report (dict): plain values, as `ControlProcess` builds them
            now (float or None): epoch seconds; read from the clock when None
        """
        self._plan = {**report, "at": float(self._clock() if now is None else now)}

    @property
    def bias(self):
        """Return the stored bias estimate as written, without judging it.

        Returns:
            dict: the stored entry, empty where there is none
        """
        return dict(self._bias)

    def bias_state(self, fingerprint):
        """Return the bias estimate worth resuming from, or None to start from zero.

        **No age limit, unlike the loop's integral.** An integral is a demand, right for the
        stretch it was earned in, and a stale one drives the devices directly; the bias is how
        far the model is off this plant, which mostly holds from one night to the next, and a
        stale one only nudges a plan that still starts from the measured reading and still keeps
        its limits. It is kept through any idle gap, so it must survive a restart in one too.
        The fingerprint is the guard that matters: a different model, devices, inputs the model
        reads or reading make it about another plant.

        Args:
            fingerprint (str): what the current document's model and plant hash to

        Returns:
            float or None: the estimate, or None
        """
        entry = self._bias
        if not entry or entry.get("fingerprint") != fingerprint or not usable_number(entry.get("value")):
            return None
        return float(entry["value"])

    def note_bias(self, value, fingerprint, expected=None, now=None, prior=None, unabsorbed=None) -> None:
        """Note the bias estimate, written with the loop's state rather than on its own.

        Args:
            value (float): the estimate
            fingerprint (str): what the current document's model and plant hash to
            expected (tuple or None): what the model expects the reading to be at the next
                cycle - (reading, unix seconds it is for, seconds it was stepped over) - so a
                restart between the two cycles still learns from the error
            now (float or None): epoch seconds; read from the clock when None
            prior (tuple or None): the same for the filtered estimate the plan starts from, so a
                restart between two cycles still filters the next reading
            unabsorbed (tuple or None): (the mean prediction error the bias has not yet absorbed,
                how many errors it is over), so a restart does not drop the margin it keeps
        """
        self._bias = {
            "value": float(value),
            "fingerprint": fingerprint,
            "at": float(self._clock() if now is None else now),
        }
        if expected is not None:
            self._bias["expected"] = [float(part) for part in expected]
        if prior is not None:
            self._bias["prior"] = [float(part) for part in prior]
        if unabsorbed is not None:
            self._bias["unabsorbed"] = [float(unabsorbed[0]), int(unabsorbed[1])]

    def forget_expectation(self) -> None:
        """Drop the stored expectation, for a window that did not run as it assumed.

        Written at once rather than with the next cycle's loop state: the expectation reached
        the file before its window ran, and a restart before the next write would otherwise
        learn from an error the plant never made.
        """
        if self._bias and (self._bias.pop("expected", None), self._bias.pop("prior", None)) != (None, None):
            self._write()

    def expected_state(self, fingerprint):
        """Return what the model expected the next reading to be, where it is about this plant.

        Not judged for age here: the cycle compares when it was for with when the cycle
        begins, as it does for one carried in memory, and refuses one that is not this cycle's.

        Args:
            fingerprint (str): what the current document's model and plant hash to

        Returns:
            tuple or None: (reading, unix seconds it is for, seconds it was stepped over), or None
        """
        return self._kept_triple("expected", fingerprint)

    def prior_state(self, fingerprint):
        """Return the filtered estimate stepped to the next cycle, where it is about this plant.

        Judged as :meth:`expected_state` is.

        Args:
            fingerprint (str): what the current document's model and plant hash to

        Returns:
            tuple or None: (estimate, unix seconds it is for, seconds it was stepped over), or None
        """
        return self._kept_triple("prior", fingerprint)

    def unabsorbed_state(self, fingerprint):
        """Return the mean prediction error the bias had not yet absorbed, where it is about this plant.

        Args:
            fingerprint (str): what the current document's model and plant hash to

        Returns:
            tuple or None: (mean, how many errors it is over), or None
        """
        entry = self._bias
        kept = entry.get("unabsorbed") if entry and entry.get("fingerprint") == fingerprint else None
        if not isinstance(kept, list) or len(kept) != 2 or not all(usable_number(part) for part in kept):
            return None
        return float(kept[0]), max(0, int(kept[1]))

    def _kept_triple(self, key, fingerprint):
        """Return a stored (value, unix seconds it is for, seconds) where it is about this plant.

        Args:
            key (str): ``expected`` or ``prior``
            fingerprint (str): what the current document's model and plant hash to

        Returns:
            tuple or None: the three numbers, or None where there is none usable
        """
        entry = self._bias
        kept = entry.get(key) if entry and entry.get("fingerprint") == fingerprint else None
        if not isinstance(kept, list) or len(kept) != 3 or not all(usable_number(part) for part in kept):
            return None
        return tuple(float(part) for part in kept)

    def states(self):
        """Return what each device was last commanded to.

        The value as commanded, not coerced to a boolean: a switched device holds true or
        false and a driven one holds a number, and flattening the second into the first would
        make a lamp at 40% indistinguishable from the same lamp at 5%.

        Returns:
            dict: device name to the state it was last set to
        """
        return {device: entry.get("state") for device, entry in self.entries.items()}

    def identities(self):
        """Return what each device's recorded state is meaningful against.

        None where the entry has no identity or one that could not be read; `frozen` treats
        both as a record it cannot vouch for.

        No production code calls this; it remains as a read accessor for tests and for anything
        wanting the recorded identities without the surrounding judgement.

        Returns:
            dict: device name to its identity, or None where there is none to be had
        """
        return {device: entry.get("for") for device, entry in self.entries.items()}

    def elapsed(self, device, now=None):
        """Return how long since a device last changed, or None where it never has.

        Args:
            device (str): the device name
            now (float or None): epoch seconds; read from the clock when None

        Returns:
            float or None: seconds, never negative, or None for a device with no record
        """
        entry = self.entries.get(device)
        if entry is None:
            return None
        moment = self._clock() if now is None else now
        # Clamped rather than returned as measured: a wall clock that stepped backwards would
        # otherwise read as a negative age, which passes no comparison and would hold the
        # device frozen until real time caught up with the jump.
        return max(0.0, float(moment) - float(entry["at"]))

    def released(self, device):
        """Whether a device's last move was one the minimum does not govern.

        A safe state overrides the minimum in both directions: it is applied whatever the
        clock says, and the control is not then made to wait out a full minimum before it
        may act again. Recording it as an ordinary transition would enforce the second half
        anyway - a heater forced off by a transient fault would sit there for the whole
        minimum after the fault cleared, which is the setting protecting the hardware from
        the safety mechanism.

        So the state is recorded, because the planner needs to know where the devices
        actually are, and the timing is marked as not binding.

        Args:
            device (str): the device name

        Returns:
            bool: True where the last command was a safe state
        """
        return bool((self.entries.get(device) or {}).get("forced"))

    def frozen(self, min_transition_for, devices, now=None, identities=None):
        """Return the devices that may not change state yet.

        A device is free once its minimum has actually elapsed, and not a moment before.
        The question is asked once per window, so a minimum that expires part way through
        one is honoured at the next boundary rather than in the middle - late rather than
        early, which is the direction that keeps the promise rather than breaking it.

        Args:
            min_transition_for (callable): device name -> its minimum in seconds
            devices (iterable): the control's device names
            now (float or None): epoch seconds; read from the clock when None
            identities (dict or None): device name to what it is now, from
                `controls.device_identity`. A device whose record was written against
                something else is not held, because the state being protected is not its own

        Returns:
            frozenset: the device names that must keep the state they are in
        """
        moment = self._clock() if now is None else now
        held = set()
        for device in devices:
            entry = self.entries.get(device) or {}
            if identities is not None and entry.get("for") != identities.get(device):
                # **The record is not provably about this device.** A control key is a name in
                # a document and what it points at can be changed underneath it, so a state
                # written against the old target says nothing about the new one - not for a
                # driven device, whose value would be pinned, and not for a switched one,
                # whose recorded state decides which rungs `reachable_ladder` leaves standing.
                # Asked here because this is the one place both kinds pass through.
                #
                # The writer always records an identity, so a missing one and one that
                # `_usable_entries` could not read (and replaced with None) are both a damaged
                # record, and are treated alike: the device is not held, and `_hold` never sees
                # it, so it is not pinned to a value on a scale nobody can vouch for. That costs
                # at most one transition sooner than the minimum asks, on a damaged file.
                continue
            elapsed = self.elapsed(device, moment)
            if elapsed is None:
                # Never commanded, so there is nothing it is too soon after.
                continue
            if self.released(device):
                # Last moved by a safe state, which the minimum does not govern in either
                # direction. The next ordinary command restores the normal rule.
                continue
            if elapsed < float(min_transition_for(device)):
                held.add(device)
        return frozenset(held)

    def record(self, commands, now=None, forced=False, identities=None) -> None:
        """Note the devices whose state this command actually changes.

        Only the ones that change: commanding a heater off when it is already off is not a
        transition, and restarting its clock would make the minimum mean "this long since
        anybody mentioned it" rather than "this long since it moved". That is the same rule
        the planner already applies when deciding which devices a rung change concerns.

        Args:
            commands (dict): device name to the state it has just been set to
            now (float or None): epoch seconds; read from the clock when None
            forced (bool): True where this is a safe state rather than a control decision,
                which the minimum governs in neither direction - see :meth:`released`
            identities (dict or None): device name to what its state is meaningful against,
                from `controls.device_identity`. Kept with the state because a number means
                nothing on its own: 40 is a percentage or a colour temperature, and it belongs
                to one bulb on one bridge rather than to the name that happened to point there
        """
        identities = identities or {}
        moment = float(self._clock() if now is None else now)
        changed = False
        for device, state in commands.items():
            entry = self.entries.get(device)
            # Compared as commanded rather than as booleans, so a dimmer moving from 40% to
            # 5% is a move. Under the old comparison both were true and nothing was timed,
            # which would have made `min_transition_seconds` mean nothing at all for the one
            # kind of device whose whole job is to change by degrees.
            if entry is not None and entry.get("state") == state and entry.get("for") == identities.get(device):
                # No move, so nothing to time. The mark still has to go when an ordinary
                # command confirms a state a safe state put the device in, or the exemption
                # would outlive the safe state that earned it.
                if entry.get("forced") and not forced:
                    del entry["forced"]
                    changed = True
                continue
            self.entries[device] = {"state": state, "at": moment, "for": identities.get(device)}
            if forced:
                self.entries[device]["forced"] = True
            changed = True
        if changed:
            self._write()

    def _write(self) -> None:
        """Replace the stored log, atomically.

        Written by rename so a process killed mid-write leaves the previous log rather than
        half of this one - a truncated file would parse as nothing and lose every device's
        history at once, which is the moment a heater gets switched twice in quick
        succession. A failure here is logged and not raised: the devices have already been
        commanded, and refusing to carry on because the note about it could not be filed
        would stop a working control over its own bookkeeping.

        Raises:
            BaseException: re-raised after the temporary file is cleaned up, where the
                failure was not an OSError this method is willing to tolerate - a
                KeyboardInterrupt or a MemoryError mid-write belongs to the caller
        """
        directory = os.path.dirname(self.path)
        try:
            os.makedirs(directory, exist_ok=True)
            handle = tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=directory, prefix=f".{self.name}.", suffix=".tmp", delete=False
            )
            try:
                with handle:
                    json.dump(
                        {"devices": self.entries, "pid": self._pid, "plan": self._plan, "bias": self._bias}, handle
                    )
                os.chmod(handle.name, stat.S_IRUSR | stat.S_IWUSR)
                os.replace(handle.name, self.path)
            except BaseException:
                # The rename did not happen, so this temporary file is ours to clean up and
                # nothing else will. Left behind, a control restarting every few seconds
                # against a full disk would paper the state directory with them.
                with contextlib.suppress(OSError):
                    os.unlink(handle.name)
                raise
        except OSError as exc:
            logging.warning(
                "Control %r could not write its transition log at %r, so a device may change once "
                "sooner than its minimum asks after a restart: %r",
                self.name,
                self.path,
                exc,
            )


def forget_control(name, settings_file=None) -> None:
    """Remove a deleted control's transition log.

    Args:
        name (str): the control that has been deleted
        settings_file (str or None): the settings path the process was started with
    """
    try:
        os.unlink(transition_path(name, settings_file))
    except FileNotFoundError:
        # It never ran, or never changed a device. Not a fault.
        pass
    except (OSError, ConfigError) as exc:
        # The control is already gone; a log left behind costs nothing but a stale file, and
        # a name that reappears later reads it and finds states that no longer describe
        # anything. Worth saying so, not worth failing the delete over.
        logging.warning("Could not remove the transition log for deleted control %r: %r", name, exc)
