"""Whole nights of a planned control, run against a simulated plant.

The real ``ControlProcess`` cycles through an active period against the stub Hue bridge, and
a simulated plant steps the reading from what the bridge was actually commanded. What one
cycle does is tested elsewhere; this is what a night of them adds up to, which is where the
previous designs failed: each cycle looked right, and the room still sat below its floor for
hours because what one cycle left behind was wrong for the next.

Three plants, so nothing here holds only for one installation: a room heated by two
heaters on five-minute cycles, a small room with a fan heater on one-minute cycles that
settles in minutes, and a cold store kept below a ceiling by a compressor, which settles over
hours and is cooled rather than heated.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import copy
import dataclasses
import datetime
import os
import random

import pytest

import toinflux.control_process as control_process
from tests.harness.bridge import plug
from toinflux.control_process import ControlProcess
from toinflux.plant_model import PlantModel
from toinflux.transitions import TransitionLog, forget_control

#: 23:30 London on a winter night, which is 23:30 UTC in December.
NIGHT = datetime.datetime(2026, 12, 2, 23, 30, tzinfo=datetime.timezone.utc)

#: How far below a floor, or above a ceiling, counts as missing it, beyond the plan's own grid.
MARGIN = 0.1

#: How long the conservatory's and the store's nights run, in hours: short by default, so the suite
#: stays quick, and longer where ``CLOSED_LOOP_HOURS`` says, as the nightly 'Chaos run' workflow
#: does, for a bias to settle and a whole night's economics to show.
NIGHT_HOURS = float(os.environ.get("CLOSED_LOOP_HOURS", "2"))
#: The minute of the day the night ends, from its 23:30 start.
NIGHT_ENDS = round(23 * 60 + 30 + NIGHT_HOURS * 60) % (24 * 60)


#: The least each night below could draw, in device-hours, keeping its limit throughout: worked
#: out by dynamic programming over every cycle, every rung and split of a cycle between two in
#: twentieths, and every device's minimum, with the model known exactly and the reading on a grid
#: of 2001 points on the safe side of the limit, so a bound the true least is at or below. Worked
#: out for the conservatory's nights of two and six hours only; None for any other length.
LEAST = {"conservatory from 9": {2.0: 1.021, 6.0: 4.562}.get(NIGHT_HOURS), "small room from 19": 1.336}


@dataclasses.dataclass(frozen=True)
class Plant:
    """One kind of plant, and the control document that runs it.

    Attributes:
        document (dict): the control document, model included
        model (PlantModel): the model in the document
        reading (str): the stub InfluxDB field the controlled reading is written to
        cycle (int): seconds per cycle
        hours (float): how long the night runs
        limit (str): ``lower`` or ``upper``, the limit the plan keeps
        bound (float): that limit's value
    """

    document: dict
    model: PlantModel
    reading: str
    cycle: int
    hours: float
    limit: str
    bound: float


def room(outside=0.0, floor=7.0, cost="1"):
    """Return a conservatory heated by two heaters, as fitted on a real one.

    Args:
        outside (float): the outside temperature, constant all night
        floor (float): the lower limit
        cost (str): the plan's cost rule

    Returns:
        Plant: the plant
    """
    model = PlantModel(3.90781, -0.786818, {"far": 1.79225, "near": 1.85975}, {"outside": 0.457338})
    document = {
        "name": "conservatory",
        "enabled": True,
        "timezone": "Europe/London",
        "controls": "inside",
        "inputs": {
            "inside": {"source": "hue", "field": "conservatory_temperature", "max_age": 600},
            "outside": {"source": "openmeteo", "field": "temperature_2m", "max_age": 10800, "fallback": outside},
            "time": {"source": "clock", "field": "minute_of_day"},
        },
        "parameters": {"floor": floor},
        "model": model.document_section(),
        # As fitted and tuned on the real one, starting output included, so a plan must not run
        # the heaters on a warm night however much the PID would start from.
        "pid": {
            "setpoint": "floor",
            "kp": 1.0,
            "ki": 0.0002,
            "kd": 0.0,
            "starting_output": "0.36 * max(setpoint - outside, 0)",
        },
        "devices": {
            "far": {"source": "hue", "device": "far", "power": 1.1, "min_transition_seconds": 60},
            "near": {"source": "hue", "device": "near", "power": 1.1, "min_transition_seconds": 600},
        },
        "output": {
            "cycle_seconds": 300,
            "min_transition_seconds": 60,
            "stages": [
                {"level": 0, "set": {"far": False, "near": False}},
                {"level": 1, "set": {"far": True, "near": False}},
                {"level": 2, "set": {"far": False, "near": True}},
                {"level": 3, "set": {"far": True, "near": True}},
            ],
        },
        "acting": {
            "period": {"from": "23:30", "to": "05:30", "end_state": "unenergised"},
            "safe_state": "unenergised",
        },
        # The floor only while the control can act: written for all day, the plan would heat ahead
        # to hold the room up through the hours after 05:30, when the heaters are off.
        "plan": {
            # The floor ends with the night, so the plan holds nothing in reserve past it.
            "lower": f"if(time >= 1410 or time <= {NIGHT_ENDS}, floor, 0)",
            "cost": cost,
            "step_minutes": 30,
            "horizon_hours": NIGHT_HOURS + 2,
        },
    }
    return Plant(document, model, "conservatory_temperature", 300, NIGHT_HOURS, "lower", floor)


def small_room(outside=5.0, floor=18.0):
    """Return a small room with a fan heater, settling in ten minutes, on one-minute cycles.

    Args:
        outside (float): the outside temperature
        floor (float): the lower limit

    Returns:
        Plant: the plant
    """
    model = PlantModel(0.0, -6.0, {"fan": 120.0}, {"outside": 6.0})
    document = {
        "name": "study",
        "enabled": True,
        "timezone": "Europe/London",
        "controls": "inside",
        "inputs": {
            "inside": {"source": "hue", "field": "study_temperature", "max_age": 120},
            "outside": {"source": "openmeteo", "field": "temperature_2m", "max_age": 10800, "fallback": outside},
        },
        "parameters": {"floor": floor},
        "model": model.document_section(),
        "pid": {"setpoint": "floor", "kp": 0.5, "ki": 0.001, "kd": 0.0},
        "devices": {"fan": {"source": "hue", "device": "fan", "power": 2.0}},
        "output": {
            "cycle_seconds": 60,
            "min_transition_seconds": 20,
            "stages": [{"level": 0, "set": {"fan": False}}, {"level": 1, "set": {"fan": True}}],
        },
        "acting": {"safe_state": "unenergised"},
        "plan": {"lower": "floor", "step_minutes": 5, "horizon_hours": 1},
    }
    return Plant(document, model, "study_temperature", 60, 2.0, "lower", floor)


def cold_store(ceiling=4.0):
    """Return a cold store kept below a ceiling by a compressor, settling over five hours.

    Args:
        ceiling (float): the upper limit

    Returns:
        Plant: the plant
    """
    model = PlantModel(5.0, -0.2, {"compressor": -6.0}, {})
    document = {
        "name": "store",
        "enabled": True,
        "timezone": "Europe/London",
        "controls": "store",
        "inputs": {"store": {"source": "hue", "field": "store_temperature", "max_age": 600}},
        "parameters": {"ceiling": ceiling},
        "model": model.document_section(),
        "pid": {"setpoint": "ceiling - 1", "kp": -1.0, "ki": -0.0003, "kd": 0.0},
        "devices": {"compressor": {"source": "hue", "device": "compressor", "power": 0.15}},
        "output": {
            "cycle_seconds": 300,
            "min_transition_seconds": 60,
            "stages": [{"level": 0, "set": {"compressor": False}}, {"level": 1, "set": {"compressor": True}}],
        },
        "acting": {"safe_state": "energised"},
        "plan": {"upper": "ceiling", "step_minutes": 30, "horizon_hours": NIGHT_HOURS + 2},
    }
    return Plant(document, model, "store_temperature", 300, NIGHT_HOURS, "upper", ceiling)


@dataclasses.dataclass
class Night:
    """What a night came to.

    Attributes:
        readings (list): the reading at each minute
        missed_hours (float): hours spent more than :data:`MARGIN` the wrong side of the limit
        on_hours (dict): device name -> hours it was on
        switches (dict): device name -> the simulated times it changed state
        biases (list): the bias estimate after each cycle
        load (list): how many devices were on, each minute
    """

    readings: list = dataclasses.field(default_factory=list)
    missed_hours: float = 0.0
    on_hours: dict = dataclasses.field(default_factory=dict)
    switches: dict = dataclasses.field(default_factory=dict)
    biases: list = dataclasses.field(default_factory=list)
    load: list = dataclasses.field(default_factory=list)


class Simulation:
    """A plant through a night: stepped by what the bridge was told, on the night's clock.

    Attributes:
        night (Night): what has happened so far
        now (list): a one-element list holding the simulated epoch seconds
        reading (float): the plant's true reading now
    """

    def __init__(self, plant, bridge, start, truth):
        """Start the night.

        Args:
            plant (Plant): the plant and its document
            bridge (StubBridge): the bridge the devices are commanded through
            start (float): the reading at the start of the night
            truth (PlantModel): how the plant really behaves
        """
        self.plant, self.bridge, self.truth = plant, bridge, truth
        self.devices = sorted(plant.document["devices"])
        self.night = Night(
            on_hours={device: 0.0 for device in self.devices}, switches={device: [] for device in self.devices}
        )
        self.state = {device: False for device in self.devices}
        self.now = [NIGHT.timestamp()]
        self.reading = start

    def sleep(self, seconds):
        """Wait out a dwell, as the control process's own sleep: the plant moves meanwhile.

        Args:
            seconds (float): how long
        """
        energised = self.bridge.energised()
        for device in self.devices:
            if bool(energised.get(device)) != self.state[device]:
                self.state[device] = bool(energised.get(device))
                self.night.switches[device].append(self.now[0])
        remaining = seconds
        while remaining > 0:
            piece = min(60.0, remaining)
            self._advance(piece)
            remaining -= piece

    def _advance(self, seconds):
        """Step the plant by up to a minute, and note what it did.

        Args:
            seconds (float): how long
        """
        outputs = {device: float(self.state[device]) for device in self.devices}
        self.reading = self.truth.step(self.reading, outputs, model_inputs(self.plant), seconds)
        night, plant = self.night, self.plant
        night.readings.append(self.reading)
        night.load.append(sum(self.state.values()))
        if plant.limit == "lower":
            wrong = self.reading < plant.bound - MARGIN
        else:
            wrong = self.reading > plant.bound + MARGIN
        night.missed_hours += seconds / 3600.0 if wrong else 0.0
        for device in self.devices:
            night.on_hours[device] += seconds / 3600.0 if self.state[device] else 0.0
        self.now[0] += seconds


def run_night(installation, influx, bridge, monkeypatch, plant, start, truth=None, noise=0.0, restart_after=None):
    """Run a plant's control through a night and return what it came to.

    Args:
        installation (Installation): the installation, with the state directory set
        influx (StubInflux): the database the readings are written to
        bridge (StubBridge): the bridge the devices are commanded through
        monkeypatch (pytest.MonkeyPatch): for the simulated clock
        plant (Plant): the plant and its document
        start (float): the reading at the start of the night
        truth (PlantModel or None): how the plant really behaves; the document's model where None
        noise (float): how far each reading may be off, either way, seeded so a run repeats
        restart_after (int or None): the cycle after which the process is stopped and a new one
            started, as an edit or an upgrade would

    Returns:
        Night: what happened
    """
    simulation = Simulation(plant, bridge, start, truth or plant.model)
    now = simulation.now
    # The control's record of when devices changed, on the simulated clock, so its minimums
    # and the age of what it stored are measured in the night's time.
    monkeypatch.setattr(
        control_process,
        "TransitionLog",
        lambda name, settings_file=None: TransitionLog(name, settings_file, clock=lambda: now[0]),
    )
    installation.set_settings("controls", db="control_db")
    installation.write_control(plant.document)
    # Each night from nothing: a second night in one test would otherwise inherit the first's
    # bias and its device switch times, stamped later than the reset clock, which the control
    # rightly reads as devices that may not switch yet.
    forget_control(plant.document["name"], installation.settings_file)
    # The plugs this plant's devices are, beside the bridge's own two, and the inputs the model
    # reads at the values the simulated plant is stepped with: a control reading a different
    # outside temperature from the one its plant has would be planning for another night.
    for device in simulation.devices:
        if device not in ("far", "near"):
            bridge.lights[str(len(bridge.lights) + 1)] = plug(device)
    for name, value in model_inputs(plant).items():
        influx.write_reading(plant.document["inputs"][name]["field"], value)

    def started():
        process = ControlProcess(plant.document["name"], settings_file=installation.settings_file)
        # As `run` does, before the first cycle: a process that has just started puts its devices
        # in a known state, which for a restart in the middle of the night is the safe state.
        moment = datetime.datetime.fromtimestamp(now[0], datetime.timezone.utc)
        process.guard.assert_starting_state(process.gate.starting_state(moment))
        return process

    jitter = random.Random(1)
    process = started()
    try:
        for index in range(int(plant.hours * 3600 / plant.cycle)):
            moment = NIGHT + datetime.timedelta(seconds=index * plant.cycle)
            now[0] = moment.timestamp()
            influx.write_reading(plant.reading, round(simulation.reading + jitter.uniform(-noise, noise), 3))
            process.cycle(dt=plant.cycle, moment=moment, sleep=simulation.sleep)
            simulation.night.biases.append(None if process.bias is None else process.bias.value)
            if restart_after is not None and index == restart_after:
                process.guard.close()
                process.close()
                process = started()
    finally:
        process.guard.close()
        process.close()
    return simulation.night


def model_inputs(plant):
    """Return the inputs the plant's model reads, at their constant values for the night.

    Args:
        plant (Plant): the plant

    Returns:
        dict: input name -> value
    """
    return {name: plant.document["inputs"][name]["fallback"] for name in plant.model.inputs}


def assert_no_switch_too_soon(plant, night):
    """Assert no device changed state sooner after its last change than its minimum allows.

    Args:
        plant (Plant): the plant and its document
        night (Night): what happened
    """
    default = plant.document["output"].get("min_transition_seconds", 0)
    for device, times in night.switches.items():
        minimum = plant.document["devices"][device].get("min_transition_seconds", default)
        gaps = [later - earlier for earlier, later in zip(times, times[1:])]
        assert all(gap >= minimum - 1e-6 for gap in gaps), f"{device} switched {min(gaps)}s after its last change"


@pytest.fixture
def night(state_directory, influx, bridge, monkeypatch):
    """Yield a function running one night against the stubs.

    Yields:
        callable: :func:`run_night` with the installation and stubs filled in
    """

    def run(plant, start, **kwargs):
        return run_night(state_directory, influx, bridge, monkeypatch, plant, start, **kwargs)

    yield run


def faster(plant, share):
    """Return the plant's model losing its reading a share faster than the document says.

    Args:
        plant (Plant): the plant
        share (float): how much faster, 0.2 for a fifth

    Returns:
        PlantModel: the truth
    """
    return dataclasses.replace(plant.model, self_rate=plant.model.self_rate * (1 + share))


class TestAWarmNight:
    def test_a_room_that_stays_above_its_floor_draws_nothing(self, night):
        """The night the planned control first ran: settling above the floor with nothing on.
        It must coast down towards the floor, not hold where it started."""
        result = night(room(outside=7.8), 10.5)
        assert result.on_hours == {"far": 0.0, "near": 0.0}
        assert min(result.readings) >= 7.0


class TestAColdNight:
    """Settling about two degrees below its floor with nothing on, so the plan must heat."""

    def test_the_floor_is_kept_on_less_than_the_rule_alone_draws(self, night):
        """Against the PID on the floor rule alone, started as a tuned one is from an estimate of
        what holds the floor: both keep it, and the plan, coasting down to it first, draws less.
        Without that start the PID draws less only by sitting below the floor while its integral
        builds, which is no comparison."""
        plant = room()
        result = night(plant, 9.0)
        assert result.missed_hours == 0.0
        assert_no_switch_too_soon(plant, result)
        alone = copy.deepcopy(plant.document)
        alone.pop("plan")
        rule = night(dataclasses.replace(plant, document=alone), 9.0)
        assert rule.missed_hours == 0.0
        assert sum(result.on_hours.values()) < sum(rule.on_hours.values())
        # And within a percent of the least any plan could draw on this night.
        if LEAST["conservatory from 9"] is None:
            pytest.skip(f"no least is worked out for a {NIGHT_HOURS:g}-hour night; CLOSED_LOOP_HOURS of 2 or 6 has one")
        assert sum(result.on_hours.values()) <= LEAST["conservatory from 9"] * 1.01

    def test_from_the_floor_it_draws_little_more_than_holding_it_needs(self, night):
        """Holding 7 against 0 outside needs 1.61 an hour of heater effect, which the stronger
        heater gives at 87% of the time. The weaker heater may switch only every ten minutes, so
        the plan may draw a little more, and no less without dropping below the floor."""
        plant = room()
        result = night(plant, 7.0)
        assert result.missed_hours == 0.0
        assert_no_switch_too_soon(plant, result)
        assert sum(result.on_hours.values()) < 0.87 * NIGHT_HOURS * 1.1

    @pytest.mark.parametrize("share", [0.2, -0.17], ids=["model-too-warm", "model-too-cold"])
    def test_a_model_that_is_wrong_is_corrected_by_its_bias(self, night, share):
        """The room really loses heat a fifth faster, or a sixth slower, than its model says. The
        bias learns the difference and the floor is kept, bar the first hour's learning."""
        plant = room()
        result = night(plant, 9.0, truth=faster(plant, share))
        assert result.missed_hours <= 0.25
        assert min(result.readings) > 7.0 - 0.2
        assert (result.biases[-1] < 0) is (share > 0)

    def test_noise_on_the_reading_does_not_break_the_floor(self, night):
        result = night(room(), 9.0, noise=0.15)
        assert result.missed_hours == 0.0

    def test_noise_the_model_knows_of_is_filtered_and_the_floor_still_kept(self, night):
        """Up to 0.15 either way, evenly, which is a variance of 0.0075: filtered by it, the plan
        no longer takes a high reading for the room, and backs off by what remains uncertain. The
        room itself then stays within 0.03 of the floor, closer than the same night planned on the
        raw reading, as the test above runs it, keeps."""
        plant = room()
        plant.document["model"]["noise"] = 0.15**2 / 3
        result = night(plant, 9.0, noise=0.15)
        assert result.missed_hours == 0.0
        assert min(result.readings) > plant.bound - 0.03

    def test_heat_is_bought_while_it_is_cheap(self, night):
        """Cheap for the first half of the night, six times dearer after. Against the same night
        priced flat, the plan heats more while it is cheap and less after, and the night costs
        less, while still keeping the floor."""
        # One load entry a minute from 23:30; the cheap stretch ends half way, on the clock.
        cheap = int(NIGHT_HOURS * 30)
        ends = (23 * 60 + 30 + cheap) % (24 * 60)

        def bill(load):
            return 5 * sum(load[:cheap]) + 30 * sum(load[cheap:])

        flat = night(room(), 8.0)
        priced = night(room(cost=f"if(time >= 1410 or time < {ends}, 5, 30)"), 8.0)
        assert priced.missed_hours == 0.0
        assert sum(priced.load[:cheap]) > sum(flat.load[:cheap])
        assert bill(priced.load) < bill(flat.load)


def closing_with_the_night(plant):
    """Return the plant with its active period ending as the night does, and a horizon reaching
    six hours past it, so every plan sees hours ahead in which the heaters must be off.

    Args:
        plant (Plant): the plant

    Returns:
        Plant: a copy, changed
    """
    plant = dataclasses.replace(plant, document=copy.deepcopy(plant.document))
    hours, minutes = divmod(NIGHT_ENDS, 60)
    plant.document["acting"]["period"]["to"] = f"{hours:02d}:{minutes:02d}"
    plant.document["plan"]["horizon_hours"] = NIGHT_HOURS + 6
    return plant


class TestAPenaltyWhereTheWindowCloses:
    """A floor written for all day, where the heaters must be off after the night: as a limit it
    is kept at any cost, so the plan runs both heaters flat out all night to shave a miss it
    cannot prevent; as a penalty it is weighed against what heating costs."""

    @staticmethod
    def every_cycle_planned(influx):
        """Assert the plan decided every cycle, so the PID, which aims at the same floor, did not."""
        cycles = [
            line
            for body in influx.writes
            for line in (body.decode() if isinstance(body, bytes) else body).splitlines()
            if line.startswith("control,")
        ]
        assert cycles and all("planned=true" in line for line in cycles)

    def test_a_penalty_holds_the_room_near_its_floor_where_a_limit_runs_flat_out(self, night, influx):
        limit = closing_with_the_night(room())
        limit.document["plan"]["lower"] = "floor"
        kept = night(limit, 9.0)
        assert kept.load and all(load == 2 for load in kept.load), "the all-day limit should run flat out"
        priced = closing_with_the_night(room())
        del priced.document["plan"]["lower"]
        priced.document["plan"]["penalty"] = "max(floor - inside, 0) * 1"
        influx.writes.clear()
        result = night(priced, 9.0)
        self.every_cycle_planned(influx)
        assert_no_switch_too_soon(priced, result)
        assert min(result.readings) > priced.bound - 0.2
        assert sum(result.on_hours.values()) < 0.75 * sum(kept.on_hours.values())

    def test_a_penalty_worth_less_than_the_heat_buys_none(self, night, influx):
        """Heat lifting the room a degree-hour costs about 0.48 here; a penalty of 0.3 a
        degree-hour is not worth it, so nothing runs and the room falls below the floor."""
        priced = closing_with_the_night(room())
        del priced.document["plan"]["lower"]
        priced.document["plan"]["penalty"] = "max(floor - inside, 0) * 0.3"
        result = night(priced, 9.0)
        self.every_cycle_planned(influx)
        assert result.on_hours == {"far": 0.0, "near": 0.0}
        assert min(result.readings) < priced.bound


class TestARestartPartWayThrough:
    def test_the_night_carries_on_with_what_the_control_had_learned(self, night):
        """A restart half way through, as an edit or an upgrade would make: the new process
        resumes the bias it had learned rather than starting from zero, and the floor is kept.
        The restart does switch the heaters off once, since every control asserts its safe
        state as its process starts."""
        plant = room()
        truth = faster(plant, 0.2)
        half = int(NIGHT_HOURS * 3600 / plant.cycle / 2)
        straight = night(plant, 9.0, truth=truth)
        restarted = night(plant, 9.0, truth=truth, restart_after=half - 1)
        assert restarted.biases[half] != 0.0
        assert restarted.biases[half] == pytest.approx(straight.biases[half], rel=0.5)
        assert restarted.missed_hours <= straight.missed_hours + 0.1
        assert_no_switch_too_soon(plant, restarted)


class TestOtherPlants:
    """Nothing above holds only for one conservatory."""

    @pytest.mark.parametrize("share", [0.0, 0.25], ids=["model-right", "model-too-warm"])
    def test_a_fast_plant_on_short_cycles_keeps_its_floor(self, night, share):
        plant = small_room()
        result = night(plant, 19.0, truth=faster(plant, share))
        assert result.missed_hours <= 0.1
        assert_no_switch_too_soon(plant, result)
        if share == 0.0:
            # Within three percent of the least any plan could draw.
            assert sum(result.on_hours.values()) <= LEAST["small room from 19"] * 1.03

    @pytest.mark.parametrize("leak", [0.0, 1.0], ids=["model-right", "door-seal-leaking"])
    def test_a_slow_plant_cooled_rather_than_heated_keeps_its_ceiling(self, night, leak):
        """The store warms a degree an hour faster than its model says where the seal leaks."""
        plant = cold_store()
        truth = dataclasses.replace(plant.model, constant=plant.model.constant + leak)
        result = night(plant, 3.0, truth=truth)
        assert result.missed_hours <= 0.25
        assert max(result.readings) < 4.0 + 0.3
        assert_no_switch_too_soon(plant, result)
