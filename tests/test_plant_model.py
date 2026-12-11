"""Tests for toinflux/plant_model.py: the plant model, its fit, and reading the history for it.

The recovery tests generate histories from known coefficients and check the fit finds them,
for a plant whose device raises the reading and one whose device lowers it, each with a field
that has no effect. **The tolerance is 5% of each true coefficient**, with a measurement noise
of 0.01 in the reading per step; the field with no effect must come back with no evidence and
a typical effect under 1% of the device's.

The history-reading tests answer InfluxDB from canned series shaped as ``record.run_query``
returns them: a list of ``QuerySeries`` with ``tags``, ``columns`` and ``values``, ``time`` in
unix seconds because every read is ``epoch=s``. That shape is the one ``run_query`` builds from
a real response (see its docstring, verified against InfluxDB 1.8 and 2.7), and the queries
themselves are run against real servers in
``tests/integration/test_plant_model_influxdb.py``.
"""

import math
import random
import sys

import pytest

from tests.harness.installation import conservatory
from toinflux.controls import CONTROL_EXAMPLE, model_parameters
from toinflux import plant_model
from toinflux.exceptions import ToolParamError
from toinflux.influx import QuerySeries
from toinflux.plant_model import (
    CONSTANT,
    MAX_HISTORY_POINTS,
    SELF,
    PlantModel,
    Sample,
    choose_fields,
    fit,
    fit_control_model,
    stage_outputs,
)

TOLERANCE = 0.05


def simulate(model, steps, output, inputs, seed=1, seconds=300.0, noise=0.01):
    """Return a history generated from a known model.

    Args:
        model (PlantModel): the truth
        steps (int): how many steps
        output (callable): (step, reading, rng) -> device name -> output
        inputs (callable): (step, rng) -> input name -> value
        seed (int): the random seed
        seconds (float): each step's length
        noise (float): the standard deviation of the noise added to each reading

    Returns:
        list: Samples, one unbroken run
    """
    rng = random.Random(seed)
    reading, samples = 10.0, []
    for k in range(steps):
        outputs, values = output(k, reading, rng), inputs(k, rng)
        following = model.step(reading, outputs, values, seconds) + rng.gauss(0, noise)
        samples.append(Sample(k * seconds, reading, following, seconds, outputs, values, 1))
        reading = following
    return samples


def heater_history(steps=2000):
    """Return a heated room's history: a heater raising the reading, the outside temperature
    pulling it toward itself, and a field with no effect.

    Returns:
        tuple: (truth, samples)
    """
    truth = PlantModel(constant=0.1, self_rate=-0.2, devices={"heater": 1.5}, inputs={"outside": 0.2, "unrelated": 0.0})

    def output(k, reading, rng):
        share = 1.0 if reading < 12 + 2 * math.sin(k / 80) else 0.0
        return {"heater": rng.random() if rng.random() < 0.2 else share}

    def inputs(k, rng):
        return {"outside": 5 + 4 * math.sin(k / 50) + rng.gauss(0, 0.5), "unrelated": rng.gauss(0, 1)}

    return truth, simulate(truth, steps, output, inputs)


def cooler_history(steps=2000):
    """Return a fridge's history: a compressor lowering the reading against a warm room, a door
    counter warming it, and a field with no effect.

    Returns:
        tuple: (truth, samples)
    """
    truth = PlantModel(
        constant=-0.2,
        self_rate=-0.1,
        devices={"compressor": -6.0},
        inputs={"room": 0.1, "door": 0.8, "unrelated": 0.0},
    )

    def output(k, reading, rng):
        share = 1.0 if reading > 4 + 3 * math.sin(k / 60) else 0.0
        return {"compressor": rng.random() if rng.random() < 0.2 else share}

    def inputs(k, rng):
        return {
            "room": 20 + 3 * math.sin(k / 90) + rng.gauss(0, 1.5),
            "door": float(rng.random() < 0.1),
            "unrelated": rng.gauss(0, 1),
        }

    return truth, simulate(truth, steps, output, inputs)


def coefficients(result):
    """Return a fit's terms by where each is written in the model section.

    Returns:
        dict: key, such as ``model.devices.heater`` -> term
    """
    return {term["key"]: term for term in result["terms"]}


def fitted(result):
    """Return a fit's model by the names a rule reads it by, such as ``model_device_heater``.

    Returns:
        dict: name -> value
    """
    return model_parameters({"model": result["model"]})


def term_keys(model):
    """Return the model section key of each term a model acts through, less the constant.

    Returns:
        list: such as ``model.self`` and ``model.devices.heater``
    """
    keys = []
    for key, value in model.document_section().items():
        if isinstance(value, dict):
            keys += [f"model.{key}.{name}" for name in value]
        elif key not in ("constant", "noise"):
            keys.append(f"model.{key}")
    return keys


def assert_recovered(truth, result):
    """Assert each non-zero true coefficient is within TOLERANCE of what was fitted."""
    fitted_model = fitted(result)
    for name, value in truth.parameters().items():
        if value == 0.0 or name == CONSTANT:
            continue
        assert fitted_model[name] == pytest.approx(value, rel=TOLERANCE), name
    # The constant is small beside the others in both plants, so judged absolutely.
    assert fitted_model[CONSTANT] == pytest.approx(truth.constant, abs=0.1)


class TestTheParametersRoundTrip:
    """The names a fit writes are the names a planner reads, through the one class."""

    def test_parameters_and_from_parameters_agree(self):
        model = PlantModel(constant=0.1, self_rate=-0.2, devices={"far": 1.0, "near": 2.0}, inputs={"outside": 0.3})
        named = model.parameters()
        assert named == {
            "model_constant": 0.1,
            "model_self": -0.2,
            "model_device_far": 1.0,
            "model_device_near": 2.0,
            "model_input_outside": 0.3,
        }
        assert PlantModel.from_parameters(named, ["far", "near"], ["outside"]) == model

    def test_a_device_with_no_parameter_has_no_term(self):
        model = PlantModel.from_parameters({CONSTANT: 0, SELF: -0.1, "model_device_far": 1}, ["far", "near"], [])
        assert model.devices == {"far": 1.0}

    def test_a_model_missing_a_term_is_refused_by_name(self):
        with pytest.raises(ToolParamError, match="there is no model: 'model.self' missing"):
            PlantModel.from_parameters({CONSTANT: 0}, [], [])

    @pytest.mark.parametrize("value", ["1", True, float("nan")])
    def test_a_parameter_that_is_not_a_finite_number_is_refused(self, value):
        with pytest.raises(ToolParamError, match="model_self"):
            PlantModel.from_parameters({CONSTANT: 0, SELF: value}, [], [])

    def test_step_solves_the_rate_over_the_step(self):
        """rate = 1 - 0.5*10 + 2*0.5 + 0.25*4 = -2 per hour at 10, zero at 6: the reading relaxes
        toward 6 with a two-hour time constant, so half an hour later it is 6 + 4 * exp(-0.25)."""
        model = PlantModel(constant=1.0, self_rate=-0.5, devices={"heater": 2.0}, inputs={"outside": 0.25})
        assert model.rate(10.0, {"heater": 0.5}, {"outside": 4.0}) == pytest.approx(-2.0)
        assert model.step(10.0, {"heater": 0.5}, {"outside": 4.0}, 1800) == pytest.approx(6.0 + 4.0 * math.exp(-0.25))

    def test_a_step_long_beside_the_time_constant_settles_rather_than_overshooting(self):
        """A straight-line step of three time constants would take 10 to -2 and swing back; the
        exact one approaches 6 from above and never passes it."""
        model = PlantModel(constant=1.0, self_rate=-0.5, devices={"heater": 2.0}, inputs={"outside": 0.25})
        readings = [10.0]
        for _ in range(5):
            readings.append(model.step(readings[-1], {"heater": 0.5}, {"outside": 4.0}, 6 * 3600))
        assert all(6.0 < later < earlier for earlier, later in zip(readings, readings[1:]))

    @pytest.mark.parametrize("self_rate", [-0.1, -0.5, -0.9, -2.0])
    @pytest.mark.parametrize("minutes", [5, 15, 60, 180, 600])
    def test_any_step_moves_toward_where_the_rate_is_zero_without_passing_it(self, self_rate, minutes):
        """Whatever the step's length beside the time constant, from either side."""
        model = PlantModel(constant=1.0, self_rate=self_rate, devices={"heater": 2.0}, inputs={})
        settled = -(1.0 + 2.0 * 0.5) / self_rate
        for start in (settled + 10.0, settled - 10.0):
            readings = [start]
            for _ in range(6):
                readings.append(model.step(readings[-1], {"heater": 0.5}, {}, minutes * 60))
            gaps = [abs(reading - settled) for reading in readings]
            assert all(later <= earlier for earlier, later in zip(gaps, gaps[1:]))
            assert all((reading - settled) * (start - settled) >= 0 for reading in readings)

    def test_a_short_step_is_the_rate_over_the_step(self):
        model = PlantModel(constant=1.0, self_rate=-0.5, devices={"heater": 2.0}, inputs={"outside": 0.25})
        change = model.step(10.0, {"heater": 0.5}, {"outside": 4.0}, 1.0) - 10.0
        assert change == pytest.approx(-2.0 / 3600, rel=1e-3)

    @pytest.mark.parametrize("self_rate", [0.0, 0.5])
    def test_a_plant_that_does_not_settle_is_stepped_too(self, self_rate):
        model = PlantModel(constant=1.0, self_rate=self_rate, devices={}, inputs={})
        expected = 10.0 + 3600 / 3600 if self_rate == 0.0 else (10.0 + 2.0) * math.exp(0.5) - 2.0
        assert model.step(10.0, {}, {}, 3600) == pytest.approx(expected)
        assert model.step(10.0, {}, {}, 3600 * 10_000) == (math.inf if self_rate else pytest.approx(10_010.0))


class TestRecoveringKnownValues:
    """The acceptance question: fits of synthetic histories recover the values they came from."""

    def test_a_plant_whose_output_raises_the_reading(self):
        truth, samples = heater_history()
        assert_recovered(truth, fit(samples, ["heater"], ["outside", "unrelated"]))

    def test_a_plant_whose_output_lowers_the_reading(self):
        truth, samples = cooler_history()
        result = fit(samples, ["compressor"], ["room", "door", "unrelated"])
        assert_recovered(truth, result)
        assert result["model"]["devices"]["compressor"] < 0

    @pytest.mark.parametrize("history", [heater_history, cooler_history])
    def test_a_field_with_no_effect_is_reported_as_contributing_nothing(self, history):
        truth, samples = history()
        devices, inputs = list(truth.devices), list(truth.inputs)
        terms = coefficients(fit(samples, devices, inputs))
        unrelated, device = terms["model.inputs.unrelated"], terms["model.devices." + devices[0]]
        assert unrelated["evidence"] is False
        assert unrelated["typical_effect"] < 0.01 * device["typical_effect"]
        # Every term that does act is found to.
        assert all(terms[key]["evidence"] for key in term_keys(truth) if "unrelated" not in key)

    def test_the_held_out_error_is_measured_and_beats_no_change(self):
        _, samples = heater_history()
        prediction = fit(samples, ["heater"], ["outside", "unrelated"])["prediction"]
        assert prediction["free_run_error"] < prediction["free_run_error_no_change"] / 10
        assert prediction["one_step_error"] < prediction["one_step_error_no_change"]
        # The noise added was 0.01 a step: the one-step error cannot honestly be below it.
        assert prediction["one_step_error"] == pytest.approx(0.01, rel=0.2)

    def test_the_last_quarter_is_held_out(self):
        _, samples = heater_history(steps=400)
        assert fit(samples, ["heater"], ["outside"])["samples"] == {"fitted": 300, "held_out": 100}

    def test_the_error_is_measured_on_the_end_of_the_period(self):
        """Five times the noise in the last quarter, so an error measured anywhere else is small."""
        truth, quiet = heater_history(steps=1500)
        _, noisy = heater_history(steps=2000)
        rng = random.Random(9)
        tail = [
            Sample(s.time, s.reading, s.following + rng.gauss(0, 0.05), s.seconds, s.outputs, s.inputs, s.run)
            for s in noisy[1500:]
        ]
        prediction = fit(quiet + tail, ["heater"], ["outside"])["prediction"]
        assert prediction["one_step_error"] == pytest.approx(0.05, rel=0.2)

    def test_dropping_a_term_that_matters_makes_the_held_out_error_worse(self):
        _, samples = heater_history()
        result = fit(samples, ["heater"], ["outside", "unrelated"])
        terms = coefficients(result)
        error = result["prediction"]["one_step_error"]
        assert terms["model.devices.heater"]["holdout_error_without"] > 2 * error
        assert terms["model.inputs.unrelated"]["holdout_error_without"] == pytest.approx(error, rel=0.05)

    def test_a_settling_reading_reports_its_time_constant(self):
        _, samples = heater_history()
        assert fit(samples, ["heater"], ["outside"])["time_constant_hours"] == pytest.approx(5.0, rel=TOLERANCE)

    def test_each_rung_reports_the_sum_of_its_devices(self):
        truth = PlantModel(constant=0.0, self_rate=-0.2, devices={"far": 1.0, "near": 2.0}, inputs={})
        samples = simulate(
            truth,
            1500,
            lambda k, reading, rng: {"far": float(rng.random() < 0.5), "near": float(rng.random() < 0.5)},
            lambda k, rng: {},
        )
        stages = [
            {"level": 0, "set": {"far": False, "near": False}},
            {"level": 500, "set": {"far": True, "near": False}},
            {"level": 1000, "set": {"far": True, "near": True}},
        ]
        rungs = fit(samples, ["far", "near"], [], stages=stages)["rungs"]
        assert [rung["level"] for rung in rungs] == [0, 500, 1000]
        assert [rung["rate"] for rung in rungs] == pytest.approx([0.0, 1.0, 3.0], rel=TOLERANCE, abs=0.01)

    def test_each_rung_suggests_the_level_its_rate_implies(self):
        """Far adds 1 and near 2 to the rate, so a third of the heat is at the 500 rung: the
        lowest and highest keep their levels and the middle one is suggested at a third."""
        rungs = self._fit_far_and_near({"far": 1.0, "near": 2.0}, [(0, {}), (500, {"far"}), (1000, {"far", "near"})])
        assert [rung["suggested_level"] for rung in rungs] == pytest.approx([0, 1000 / 3, 1000], rel=0.02, abs=5)
        assert [rung["order_differs"] for rung in rungs] == [False, False, False]

    def test_a_ladder_in_the_wrong_order_is_marked(self):
        """Near, declared above far, warms half as fast: both are marked, and the suggestions
        put them the other way round."""
        rungs = self._fit_far_and_near(
            {"far": 2.0, "near": 1.0}, [(0, {}), (500, {"far"}), (750, {"near"}), (1000, {"far", "near"})]
        )
        far, near = rungs[1], rungs[2]
        assert far["suggested_level"] > near["suggested_level"]
        assert far["order_differs"] and near["order_differs"]
        assert not rungs[0]["order_differs"] and not rungs[3]["order_differs"]

    def test_of_two_lowest_rungs_the_earliest_declared_keeps_its_level(self):
        """It is the one a level command lands on, so it is the end the scale is pinned to."""
        rungs = self._fit_far_and_near({"far": 2.0, "near": 1.0}, [(0, {}), (0, {"near"}), (1000, {"far", "near"})])
        assert rungs[0]["suggested_level"] == 0
        assert rungs[1]["suggested_level"] == pytest.approx(1000 / 3, rel=0.02)

    def test_of_two_highest_rungs_the_earliest_declared_keeps_its_level(self):
        rungs = self._fit_far_and_near({"far": 2.0, "near": 1.0}, [(0, {}), (1000, {"far"}), (1000, {"far", "near"})])
        assert rungs[1]["suggested_level"] == 1000
        assert rungs[2]["suggested_level"] == pytest.approx(1500, rel=0.02)

    def test_a_cooling_plant_maps_its_falling_rates_the_same_way(self):
        rungs = self._fit_far_and_near({"far": -1.0, "near": -2.0}, [(0, {}), (500, {"far"}), (1000, {"far", "near"})])
        assert [rung["suggested_level"] for rung in rungs] == pytest.approx([0, 1000 / 3, 1000], rel=0.02, abs=5)

    def test_a_rung_whose_device_has_no_evidence_gets_no_suggestion(self):
        """Near does nothing, so nothing can be said about a rung that has only near on; the
        others, whose devices do have evidence, still get theirs."""
        # Evidence is two standard errors, so a device that does nothing shows some about one fit
        # in twenty: the seed is pinned to one where it does not, which the test checks by failing.
        rungs = self._fit_far_and_near({"far": 2.0, "near": 0.0}, [(0, {}), (500, {"near"}), (1000, {"far"})], seed=2)
        assert rungs[1]["no_suggestion"] == "'near' has no evidence"
        assert "suggested_level" not in rungs[1]
        assert rungs[2]["suggested_level"] == 1000

    def test_with_no_evidence_at_an_end_there_is_no_scale(self):
        rungs = self._fit_far_and_near({"far": 2.0, "near": 0.0}, [(0, {}), (500, {"far"}), (1000, {"near"})], seed=2)
        assert all("on the lowest or highest rung has no evidence" in rung["no_suggestion"] for rung in rungs)

    @pytest.mark.parametrize(
        "stages, reason",
        [
            ([(500, {"far"}), (500, {"near"})], "one level"),
            ([(0, {"far"}), (500, {"near"}), (1000, {"far"})], "within two standard errors"),
        ],
        ids=["one-level", "equal-ends"],
    )
    def test_a_ladder_with_no_scale_gets_no_suggestions(self, stages, reason):
        rungs = self._fit_far_and_near({"far": 2.0, "near": 1.0}, stages)
        assert all(reason in rung["no_suggestion"] for rung in rungs)

    @pytest.mark.parametrize("seed", [1, 2, 3])
    def test_ends_that_cannot_be_told_apart_give_no_scale(self, seed):
        """Far and near add the same, so ends of far alone and near alone differ only by noise,
        though each device has evidence: dividing by that would suggest levels anywhere."""
        rungs = self._fit_far_and_near(
            {"far": 1.0, "near": 1.0}, [(0, {"far"}), (500, {"far", "near"}), (1000, {"near"})], seed=seed
        )
        assert all("within two standard errors" in rung["no_suggestion"] for rung in rungs)

    @pytest.mark.parametrize("seed", [1, 2, 3, 4])
    def test_rungs_the_fit_cannot_tell_apart_are_named_and_not_out_of_order(self, seed):
        """Far and near add the same, as two identical heaters do, but the ladder puts them at
        500 and 750: the history cannot support either order, so each names the other rather
        than whichever way the noise fell being reported as the ladder being wrong."""
        rungs = self._fit_far_and_near(
            {"far": 1.0, "near": 1.0}, [(0, {}), (500, {"far"}), (750, {"near"}), (1000, {"far", "near"})], seed=seed
        )
        assert [rung.get("indistinguishable_from") for rung in rungs] == [None, [2], [1], None]
        assert [rung["order_differs"] for rung in rungs] == [False, False, False, False]

    def test_rungs_that_differ_are_not_named(self):
        rungs = self._fit_far_and_near(
            {"far": 2.0, "near": 1.0}, [(0, {}), (500, {"far"}), (750, {"near"}), (1000, {"far", "near"})]
        )
        assert not any("indistinguishable_from" in rung for rung in rungs)

    def _fit_far_and_near(self, gains, ladder, seed=1):
        truth = PlantModel(constant=0.0, self_rate=-0.2, devices=gains, inputs={})
        samples = simulate(
            truth,
            1500,
            lambda k, reading, rng: {"far": float(rng.random() < 0.5), "near": float(rng.random() < 0.5)},
            lambda k, rng: {},
            seed=seed,
        )
        stages = [{"level": level, "set": {name: name in on for name in ("far", "near")}} for level, on in ladder]
        return fit(samples, ["far", "near"], [], stages=stages)["rungs"]

    def test_a_driven_device_is_fitted_per_unit_of_its_value(self):
        truth = PlantModel(constant=0.0, self_rate=-0.3, devices={"lamp": 0.02}, inputs={})
        samples = simulate(truth, 1500, lambda k, reading, rng: {"lamp": rng.uniform(0, 100)}, lambda k, rng: {})
        result = fit(samples, ["lamp"], [], stages=[{"level": 400, "set": {"lamp": 40}}], driven={"lamp": "pct"})
        assert result["model"]["devices"]["lamp"] == pytest.approx(0.02, rel=TOLERANCE)
        assert result["rungs"][0]["rate"] == pytest.approx(0.8, rel=TOLERANCE)


class TestRefusingWhatTheHistoryCannotSupport:
    def test_too_few_cycles_says_how_many_were_needed(self):
        _, samples = heater_history(steps=50)
        with pytest.raises(ToolParamError, match=r"too few cycles to fit: 50 usable steps.*5 terms need at least 66"):
            fit(samples, ["heater"], ["outside", "unrelated"])

    @pytest.mark.parametrize("width", [2, 3, 4, 6, 10])
    def test_the_minimum_quoted_is_the_minimum_accepted(self, width):
        """The number a refusal quotes, and one fewer, either side of the line."""
        from toinflux.plant_model import minimum_samples

        _, samples = heater_history(steps=minimum_samples(width))
        devices = ["heater"] if width >= 3 else []
        fields = [f"x{n}" for n in range(width - 3)]
        rng = random.Random(5)
        widened = [
            Sample(
                s.time,
                s.reading,
                s.following,
                s.seconds,
                {name: s.outputs[name] for name in devices},
                {name: rng.gauss(0, 1) for name in fields},
                s.run,
            )
            for s in samples
        ]
        fit(widened, devices, fields)
        with pytest.raises(ToolParamError, match=rf"{width} terms need at least {minimum_samples(width)} "):
            fit(widened[:-1], devices, fields)

    def test_a_device_that_never_varied_is_named(self):
        _, samples = heater_history()
        off = [Sample(s.time, s.reading, s.following, s.seconds, {"heater": 0.0}, s.inputs, s.run) for s in samples]
        with pytest.raises(ToolParamError, match=r"device 'heater' never varied.*always 0\.0"):
            fit(off, ["heater"], ["outside"])

    def test_two_devices_switched_together_cannot_be_told_apart(self):
        _, samples = heater_history()
        paired = [
            Sample(
                s.time,
                s.reading,
                s.following,
                s.seconds,
                {"far": s.outputs["heater"], "near": s.outputs["heater"]},
                s.inputs,
                s.run,
            )
            for s in samples
        ]
        with pytest.raises(ToolParamError, match=r"device 'near' moved in step with .*device 'far'"):
            fit(paired, ["far", "near"], ["outside"])

    def test_an_input_that_is_a_copy_of_the_reading_is_named(self):
        _, samples = heater_history()
        copied = [
            Sample(s.time, s.reading, s.following, s.seconds, s.outputs, {"echo": s.reading * 2 + 1}, s.run)
            for s in samples
        ]
        with pytest.raises(ToolParamError, match=r"input 'echo' moved in step with .*the reading itself"):
            fit(copied, ["heater"], ["echo"])


class TestStageOutputs:
    def test_a_switched_device_is_one_or_zero_and_a_driven_one_its_value(self):
        stage = {"level": 500, "set": {"heater": True, "fan": False, "lamp": 40}}
        assert stage_outputs(stage, {"lamp": "brightness_pct"}) == {"heater": 1.0, "fan": 0.0, "lamp": 40.0}


def example():
    """Return a copy of the shipped example control, which declares four inputs.

    Returns:
        dict: the control document
    """
    import copy

    return copy.deepcopy(CONTROL_EXAMPLE)


class TestChoosingFields:
    def test_the_default_leaves_out_what_pid_input_reads_and_the_clock(self):
        control = example()
        control["inputs"]["minute"] = {"source": "clock", "field": "minute_of_day"}
        assert sorted(choose_fields(control)) == ["dew", "grid_co2", "outside"]

    def test_named_fields_are_used_instead_and_may_include_the_clock(self):
        control = example()
        control["inputs"]["minute"] = {"source": "clock", "field": "minute_of_day"}
        assert sorted(choose_fields(control, ["outside", "minute"])) == ["minute", "outside"]

    def test_a_field_the_controlled_reading_reads_is_refused(self):
        with pytest.raises(ToolParamError, match=r"'inside' is read by controls"):
            choose_fields(example(), ["inside"])

    def test_an_undeclared_name_is_refused_and_points_at_extra_inputs(self):
        with pytest.raises(ToolParamError, match=r"no declared input: 'solar'.*extra_inputs"):
            choose_fields(example(), ["solar"])

    def test_a_bare_string_is_refused_rather_than_read_per_letter(self):
        with pytest.raises(ToolParamError, match="must be a list"):
            choose_fields(example(), "outside")

    def test_an_extra_input_is_added(self):
        extra = {"solar": {"source": "openmeteo", "field": "shortwave_radiation", "max_age": 3600}}
        assert choose_fields(example(), ["outside"], extra)["solar"] == extra["solar"]

    @pytest.mark.parametrize(
        "name, spec, message",
        [
            ("outside", {"source": "openmeteo", "field": "x"}, "already declares"),
            ("2bad", {"source": "openmeteo", "field": "x"}, "letters, digits"),
            ("solar", "openmeteo.x", r"extra_inputs\['solar'\]: must be a mapping"),
            ("solar", {"source": "openmeteo"}, "field is required"),
            ("solar", {"source": "openmeteo", "field": "x", "fallback": 0}, "'fallback' is not an input key"),
            ("now", {"source": "clock", "field": "hour"}, "the 'clock' source has no field 'hour'"),
            ("rising", {"source": "openmeteo", "field": "x", "difference": "true"}, "difference must be true or false"),
            ("solar", {"source": "openmeteo", "field": "x", "instance": ""}, "instance: must be a non-empty name"),
            ("solar", {"source": "openmeteo", "field": "x", "max_age": "1h"}, "max_age must be a positive number"),
            ("solar", {"source": "openmeteo", "field": "x", "fuzz": 1}, "fuzz"),
        ],
    )
    def test_an_unusable_extra_input_is_refused(self, name, spec, message):
        with pytest.raises(ToolParamError, match=message):
            choose_fields(example(), [], {name: spec})


# --- Reading the history ----------------------------------------------------------------


CYCLE = 300


def recorded(truth, steps, start=1_000_000, seed=2, driven=()):
    """Return a conservatory's history as InfluxDB would hold it.

    Two heaters with independent random shares, and the outside temperature written every
    ten minutes to the weather source.

    Args:
        truth (PlantModel): the plant
        steps (int): how many cycles
        start (int): the first cycle's unix seconds
        seed (int): the random seed

    Returns:
        tuple: (cycle rows, device rows by device, outside points)
    """
    rng = random.Random(seed)
    cycles, devices, outside = [], {"far": [], "near": []}, []
    reading = 10.0
    for k in range(steps):
        stamp = start + k * CYCLE
        if k % 2 == 0:
            outside.append((float(stamp), 5 + 4 * math.sin(k / 40) + rng.gauss(0, 0.3)))
        shares = {"far": rng.random(), "near": float(rng.random() < 0.5)}
        cycles.append([stamp, reading, "active"])
        for device, share in shares.items():
            if device in driven:
                # A driven device records its value and no on_seconds; the model's output for
                # it is that value, here a percentage.
                devices[device].append([stamp, float(CYCLE), None, share * 100])
            else:
                devices[device].append([stamp, float(CYCLE), share * CYCLE, None])
        value = outside[-1][1]
        outputs = {device: share * 100 if device in driven else share for device, share in shares.items()}
        reading = truth.step(reading, outputs, {"outside": value}, CYCLE) + rng.gauss(0, 0.01)
    return cycles, devices, outside


class FakeInflux:
    """Answers the record's two queries, and an input's history, from lists a test fills in."""

    def __init__(self, cycles, devices, histories):
        self.cycles = cycles
        self.devices = devices
        self.histories = histories
        self.queries = []
        #: device -> the parameter tag its points carry, as write_devices tags a driven
        #: device; a switched device's points carry none, which a GROUP BY returns as "".
        self.parameters = {}

    def run_query(self, _session, _settings, database, query):
        self.queries.append((database, query))
        if 'FROM "control_device"' in query:
            return [
                QuerySeries(
                    tags={"device": device, "parameter": self.parameters.get(device, "")},
                    columns=["time", "on_seconds", "seconds", "value"],
                    values=[[row[0], row[2], row[1], row[3]] for row in rows],
                )
                for device, rows in self.devices.items()
            ]
        assert 'FROM "control"' in query, query
        return [QuerySeries(tags={}, columns=["time", "input", "state"], values=self.cycles)] if self.cycles else []

    def history_points(self, _session, _settings, handler, field, start, end, limit):
        self.queries.append((handler.source, field, start, end, limit))
        return list(self.histories.get(field, []))


@pytest.fixture
def record(state_directory, monkeypatch):
    """Record `controls.db` and answer every read from a FakeInflux the test fills in.

    Yields:
        FakeInflux: the answers
    """
    state_directory.set_settings("controls", db="controls")
    fake = FakeInflux([], {}, {})
    monkeypatch.setattr(plant_model, "run_query", fake.run_query)
    monkeypatch.setattr(plant_model, "history_points", fake.history_points)
    yield fake


def document():
    """Return the harness conservatory with an explicit max_age on its weather input.

    Returns:
        dict: the control document
    """
    found = conservatory()
    found["inputs"]["outside"]["max_age"] = 1800
    return found


def run_fit(state_directory, fields=("outside",), extra_inputs=None, start=1_000_000, end=2_000_000):
    """Fit the conservatory over the period, the way the tool does.

    Returns:
        dict: the fit
    """
    from toinflux.general import load_settings

    settings = load_settings(state_directory.settings_file)
    return fit_control_model(
        "conservatory",
        document(),
        settings,
        state_directory.settings_file,
        start,
        end,
        list(fields) if fields is not None else None,
        extra_inputs,
    )


TWO_HEATERS = PlantModel(constant=0.0, self_rate=-0.2, devices={"far": 1.0, "near": 2.0}, inputs={"outside": 0.2})


class TestFittingFromTheRecord:
    def test_the_recorded_history_is_fitted(self, record, state_directory):
        record.cycles, record.devices, outside = recorded(TWO_HEATERS, 1500)
        record.histories = {"temperature_2m": outside}
        result = run_fit(state_directory)
        # Written as the control's model section, ready to be saved as it is.
        assert (
            {"constant", "self", "devices", "inputs"}
            <= set(result["model"])
            <= {
                "constant",
                "self",
                "noise",
                "devices",
                "inputs",
            }
        )
        assert set(result["model"]["devices"]) == {"far", "near"}
        assert set(result["model"]["inputs"]) == {"outside"}
        for name, value in TWO_HEATERS.parameters().items():
            if name != CONSTANT:
                assert fitted(result)[name] == pytest.approx(value, rel=TOLERANCE), name
        assert result["inputs"] == {"outside": document()["inputs"]["outside"]}
        assert result["skipped"] == {"not_acting": 0, "gap": 0, "no_device_point": 0, "inputs": {}}
        assert result["samples"]["fitted"] + result["samples"]["held_out"] == 1499

    def test_a_driven_device_is_fitted_on_its_recorded_value(self, record, state_directory, monkeypatch):
        truth = PlantModel(constant=0.0, self_rate=-0.2, devices={"far": 1.0, "near": 0.02}, inputs={"outside": 0.2})
        record.cycles, record.devices, outside = recorded(truth, 1500, driven={"near"})
        record.histories = {"temperature_2m": outside}
        record.parameters = {"near": "brightness_pct"}
        dimmed = document()
        dimmed["devices"]["near"]["parameter"] = "brightness_pct"
        monkeypatch.setattr(sys.modules[__name__], "document", lambda: dimmed)
        result = run_fit(state_directory)
        assert result["model"]["devices"]["near"] == pytest.approx(0.02, rel=TOLERANCE)

    def test_a_cycle_that_did_not_run_the_loop_is_left_out_whatever_it_carries(self, record, state_directory):
        record.cycles, record.devices, outside = recorded(TWO_HEATERS, 400)
        stamp, reading, _ = record.cycles[200]
        record.cycles[200] = [stamp, reading, "fail_safe"]
        record.histories = {"temperature_2m": outside}
        assert run_fit(state_directory)["skipped"]["not_acting"] == 2

    def test_it_reads_that_control_from_the_record_s_database(self, record, state_directory):
        record.cycles, record.devices, outside = recorded(TWO_HEATERS, 400)
        record.histories = {"temperature_2m": outside}
        run_fit(state_directory)
        record = [query for query in record.queries if len(query) == 2]
        assert {database for database, _ in record} == {"controls"}
        assert all("\"control\" = 'conservatory'" in query for _, query in record)

    def test_an_input_is_read_back_by_twice_its_max_age(self, record, state_directory):
        record.cycles, record.devices, outside = recorded(TWO_HEATERS, 400)
        record.histories = {"temperature_2m": outside}
        run_fit(state_directory, start=1_000_000)
        (read,) = [query for query in record.queries if len(query) == 5]
        # outside's max_age is 1800, so from an hour before the period.
        assert read == ("openmeteo", "temperature_2m", "1970-01-12T12:46:40Z", "1970-01-24T03:33:20Z", 100_001)

    def test_a_fail_safe_cycle_breaks_the_steps_either_side(self, record, state_directory):
        record.cycles, record.devices, outside = recorded(TWO_HEATERS, 400)
        record.cycles[200] = [record.cycles[200][0], None, "fail_safe"]
        record.histories = {"temperature_2m": outside}
        assert run_fit(state_directory)["skipped"]["not_acting"] == 2

    def test_a_missed_cycle_is_a_gap_not_a_long_step(self, record, state_directory):
        record.cycles, record.devices, outside = recorded(TWO_HEATERS, 400)
        del record.cycles[200]
        record.histories = {"temperature_2m": outside}
        assert run_fit(state_directory)["skipped"]["gap"] == 1

    def test_an_input_older_than_its_max_age_leaves_the_step_out(self, record, state_directory):
        record.cycles, record.devices, outside = recorded(TWO_HEATERS, 400)
        # Drop an hour of weather in the middle: the cycles over it have no usable reading.
        middle = record.cycles[200][0]
        record.histories = {"temperature_2m": [p for p in outside if not middle <= p[0] < middle + 3600]}
        skipped = run_fit(state_directory)["skipped"]
        # The point before the hole is 600s before it and serves for 1800s, so the cycles from
        # 1500s to 3300s into the hole - seven of them - have nothing.
        assert skipped["inputs"] == {"outside": 7}

    def test_a_difference_input_reads_the_change_from_the_point_before(self, record, state_directory):
        record.cycles, record.devices, outside = recorded(TWO_HEATERS, 400)
        counter = [(float(stamp), float(k)) for k, (stamp, _, _) in enumerate(record.cycles)]
        record.histories = {"temperature_2m": outside, "che": counter}
        extra = {"rising": {"source": "openmeteo", "field": "che", "difference": True}}
        # A counter rising by one a cycle differs by exactly one every time: read as the
        # value it would vary, and be fitted; read as a difference, it never varies.
        with pytest.raises(ToolParamError, match=r"input 'rising' never varied .*always 1\.0"):
            run_fit(state_directory, extra_inputs=extra)

    def test_the_clock_is_read_in_the_control_s_zone(self, record, state_directory):
        record.cycles, record.devices, outside = recorded(TWO_HEATERS, 400)
        clocked = document()
        clocked["inputs"]["minute"] = {"source": "clock", "field": "minute_of_day"}
        from toinflux.general import load_settings
        from toinflux.plant_model import gather_samples

        settings = load_settings(state_directory.settings_file)
        samples, _ = gather_samples(
            clocked,
            "conservatory",
            settings,
            state_directory.settings_file,
            1_000_000,
            2_000_000,
            {"minute": clocked["inputs"]["minute"]},
        )
        # 1,000,000 is 13:46:40 UTC on 12 January 1970, and London was on UTC+1 all that year.
        assert samples[0].inputs == {"minute": float(14 * 60 + 46)}

    def test_an_undeclared_input_is_fitted_and_noted(self, record, state_directory):
        record.cycles, record.devices, outside = recorded(TWO_HEATERS, 400)
        rng = random.Random(3)
        solar = [(float(stamp), rng.uniform(0, 500)) for stamp, _, _ in record.cycles]
        record.histories = {"temperature_2m": outside, "shortwave_radiation": solar}
        extra = {"solar": {"source": "openmeteo", "field": "shortwave_radiation"}}
        result = run_fit(state_directory, extra_inputs=extra)
        assert "solar" in result["model"]["inputs"]
        assert "'solar' is not declared in the control" in result["note"]


class TestRefusingAHistoryThatIsNotOne:
    def test_no_record_names_the_setting(self, state_directory):
        with pytest.raises(ToolParamError, match=r"controls\.db"):
            run_fit(state_directory)

    def test_no_cycles_says_so(self, record, state_directory):
        with pytest.raises(ToolParamError, match="recorded no cycles in the period"):
            run_fit(state_directory)

    def test_an_input_with_no_history_is_named(self, record, state_directory):
        record.cycles, record.devices, _ = recorded(TWO_HEATERS, 400)
        with pytest.raises(
            ToolParamError, match=r"input 'outside' \('openmeteo' field 'temperature_2m'\) has no history"
        ):
            run_fit(state_directory)

    def test_a_device_the_document_no_longer_has_is_refused(self, record, state_directory):
        record.cycles, record.devices, outside = recorded(TWO_HEATERS, 400)
        record.devices["old"] = record.devices["far"]
        record.histories = {"temperature_2m": outside}
        with pytest.raises(ToolParamError, match=r"'old', which the control no longer has"):
            run_fit(state_directory)

    def test_a_device_with_no_points_is_refused(self, record, state_directory):
        record.cycles, record.devices, outside = recorded(TWO_HEATERS, 400)
        del record.devices["near"]
        record.histories = {"temperature_2m": outside}
        with pytest.raises(ToolParamError, match=r"no recorded points for device 'near'"):
            run_fit(state_directory)

    def test_a_device_recorded_on_two_parameters_is_refused(self, record, state_directory, monkeypatch):
        record.cycles, record.devices, outside = recorded(TWO_HEATERS, 400)
        record.histories = {"temperature_2m": outside}
        original = record.run_query

        def twice(*args):
            found = original(*args)
            if 'FROM "control_device"' in args[3]:
                found.append(QuerySeries(tags={"device": "far", "parameter": "pct"}, columns=["time"], values=[]))
            return found

        monkeypatch.setattr(plant_model, "run_query", twice)
        with pytest.raises(ToolParamError, match=r"'far' was recorded on 2 parameters"):
            run_fit(state_directory)

    @pytest.mark.parametrize(
        "recorded_as, declared, message",
        [
            ("color_temp", "brightness_pct", "recorded driven by 'color_temp' but the control now has it driven by"),
            ("brightness_pct", None, "recorded driven by 'brightness_pct' but the control now has it switched"),
            ("", "brightness_pct", "recorded switched but the control now has it driven by 'brightness_pct'"),
        ],
    )
    def test_a_device_recorded_on_another_scale_is_refused(
        self, record, state_directory, monkeypatch, recorded_as, declared, message
    ):
        record.cycles, record.devices, outside = recorded(TWO_HEATERS, 400)
        record.histories = {"temperature_2m": outside}
        record.parameters = {"near": recorded_as}
        edited = document()
        if declared:
            edited["devices"]["near"]["parameter"] = declared
        monkeypatch.setattr(sys.modules[__name__], "document", lambda: edited)
        with pytest.raises(ToolParamError, match=message):
            run_fit(state_directory)

    def test_a_refusal_for_too_few_steps_says_why_steps_were_left_out(self, record, state_directory):
        record.cycles, record.devices, outside = recorded(TWO_HEATERS, 400)
        # Weather only for the first hour: every later step has no reading of it.
        record.histories = {"temperature_2m": outside[:6]}
        with pytest.raises(
            ToolParamError,
            match=r"too few cycles.*fewer fields; steps left out of the period: \d+ with no reading of input 'outside'",
        ):
            run_fit(state_directory)

    def test_more_points_than_one_call_reads_is_refused(self, record, state_directory, monkeypatch):
        record.cycles = [[k, 10.0, "active"] for k in range(MAX_HISTORY_POINTS + 1)]
        with pytest.raises(ToolParamError, match=r"more than 100000 points of the cycles of control 'conservatory'"):
            run_fit(state_directory)

    def test_a_device_name_that_cannot_be_a_parameter_is_refused(self, record, state_directory):
        document = conservatory()
        document["devices"]["far heater"] = document["devices"].pop("far")
        from toinflux.general import load_settings

        with pytest.raises(ToolParamError, match=r"'far heater' cannot be part of a parameter name"):
            fit_control_model(
                "conservatory", document, load_settings(state_directory.settings_file), None, 0, 1, ["outside"]
            )


class TestTheModuleStandsAlone:
    def test_importing_it_loads_nothing_from_the_mcp_layer(self):
        """A control process steps the model with the MCP SDK absent. Imported in a fresh
        interpreter, because this one has the MCP modules loaded by other tests already."""
        import subprocess

        script = (
            "import sys, toinflux.plant_model\n"
            "print(sorted(m for m in sys.modules if m == 'mcp' or m.startswith(('mcp.', 'toinflux.mcp'))))"
        )
        result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "[]"


class TestTheBiasEstimate:
    """How far a model is off its plant, learned from prediction errors and planned with."""

    @pytest.mark.parametrize("self_rate", [-1.5, -0.2, 0.0, 0.3])
    @pytest.mark.parametrize("seconds", [60.0, 300.0, 1800.0])
    def test_the_offset_explains_the_error_it_came_from(self, self_rate, seconds):
        """Added to the constant, the rate moves the model's step by exactly the error."""
        model = plant_model.PlantModel(constant=1.0, self_rate=self_rate, devices={"heater": 4.0}, inputs={})
        offset = plant_model.rate_offset(model, -0.37, seconds)
        corrected = plant_model.PlantModel(1.0 + offset, self_rate, {"heater": 4.0}, {})
        moved = corrected.step(12.0, {"heater": 0.5}, {}, seconds) - model.step(12.0, {"heater": 0.5}, {}, seconds)
        assert moved == pytest.approx(-0.37)

    def test_a_step_with_no_length_explains_nothing(self):
        model = plant_model.PlantModel(1.0, -1.0, {}, {})
        assert plant_model.rate_offset(model, 1.0, 0.0) == 0.0

    def test_the_time_constant_is_the_plant_s_own_unless_overridden(self):
        settles = plant_model.PlantModel(0.0, -0.5, {}, {})
        assert plant_model.bias_hours(settles) == pytest.approx(2.0)
        assert plant_model.bias_hours(settles, override=0.25) == 0.25
        drifts = plant_model.PlantModel(0.0, 0.0, {}, {})
        assert plant_model.bias_hours(drifts) == plant_model.DEFAULT_BIAS_HOURS

    def test_the_bound_is_what_the_devices_can_answer(self):
        model = plant_model.PlantModel(0.0, -1.0, {"heater": 3.0, "fan": -1.5}, {"outside": 9.0})
        assert plant_model.bias_bound(model) == 4.5

    def test_a_driven_device_answers_at_the_largest_value_the_ladder_sets(self):
        """A dimmer's coefficient is per percent, so at 100% it moves the reading a hundred times
        as far; a switched device beside it still counts once."""
        model = plant_model.PlantModel(0.0, -0.5, {"lamp": 0.02, "heater": 1.0}, {})
        stages = [
            {"level": 0, "set": {"lamp": 0, "heater": False}},
            {"level": 1, "set": {"lamp": 40, "heater": False}},
            {"level": 2, "set": {"lamp": 100, "heater": True}},
        ]
        assert plant_model.bias_bound(model, stages, {"lamp": "brightness_pct"}) == pytest.approx(3.0)

    def test_a_steady_error_is_learned_at_the_time_constant(self):
        """With no correction fed back, each cycle adds its share of the offset: a twelfth an hour
        for five-minute cycles at a one-hour constant."""
        model = plant_model.PlantModel(0.0, -1.0, {"heater": 10.0}, {})
        estimate = plant_model.BiasEstimate(hours=1.0, bound=10.0)
        offset = plant_model.rate_offset(model, -0.1, 300.0)
        estimate.learn(model, -0.1, 300.0)
        assert estimate.value == pytest.approx(offset / 12)

    def test_it_settles_where_the_corrected_model_predicts_the_plant(self):
        """The plant loses 2 an hour more than its model; fed back through the corrected model,
        the estimate converges on -2 and the error it learns from falls to nothing."""
        model = plant_model.PlantModel(5.0, -1.0, {"heater": 10.0}, {})
        plant = plant_model.PlantModel(3.0, -1.0, {"heater": 10.0}, {})
        estimate = plant_model.BiasEstimate(hours=1.0, bound=10.0)
        reading, error = 10.0, None
        for _ in range(200):
            expected = estimate.applied_to(model).step(reading, {"heater": 0.3}, {}, 300.0)
            reading = plant.step(reading, {"heater": 0.3}, {}, 300.0)
            error = reading - expected
            estimate.learn(model, error, 300.0)
        assert estimate.value == pytest.approx(-2.0, abs=1e-3)
        assert error is not None
        assert abs(error) < 1e-4

    def test_it_never_passes_its_bound(self):
        model = plant_model.PlantModel(0.0, -1.0, {"heater": 1.0}, {})
        estimate = plant_model.BiasEstimate(hours=0.01, bound=1.0)
        for _ in range(10):
            estimate.learn(model, -50.0, 300.0)
        assert estimate.value == -1.0

    def test_a_non_finite_error_changes_nothing(self):
        model = plant_model.PlantModel(0.0, -1.0, {"heater": 1.0}, {})
        estimate = plant_model.BiasEstimate(hours=1.0, bound=1.0, value=0.2)
        estimate.learn(model, math.nan, 300.0)
        assert estimate.value == 0.2

    def test_the_model_planned_with_carries_it_on_its_constant(self):
        model = plant_model.PlantModel(5.0, -1.0, {"heater": 10.0}, {})
        assert plant_model.BiasEstimate(1.0, 10.0).applied_to(model) is model
        assert plant_model.BiasEstimate(1.0, 10.0, value=-0.5).applied_to(model).constant == 4.5


class TestTheStateEstimate:
    """The reading filtered by the model, and how far the limits are moved in for what is uncertain."""

    MODEL = plant_model.PlantModel(3.9, -0.787, {"heater": 1.8}, {}, noise=0.0075)

    def test_without_noise_it_is_the_reading(self):
        estimate = plant_model.StateEstimate(noise=0.0)
        assert estimate.settled(self.MODEL, 300.0) == (1.0, 0.0)
        assert estimate.correct(self.MODEL, 300.0, 7.0, 7.4) == 7.4

    def test_the_gain_is_the_kalman_filter_s_steady_state(self):
        """Iterated to its steady state, the textbook recursion gives the same gain and variance."""
        estimate = plant_model.StateEstimate(noise=0.0075)
        gain, ahead = estimate.settled(self.MODEL, 300.0)
        slope = math.exp(-0.787 * 300.0 / 3600.0)
        disturbance = plant_model.DISTURBANCE_SHARE * 0.0075
        variance = disturbance
        predicted = iterated = math.nan
        for _ in range(500):
            predicted = slope * slope * variance + disturbance
            iterated = predicted / (predicted + 0.0075)
            variance = (1 - iterated) * predicted
        assert gain == pytest.approx(iterated, rel=1e-9)
        assert ahead == pytest.approx(predicted, rel=1e-9)
        assert 0.05 < gain < 0.3, "leaning on the model, not ignoring the sensor"

    def test_the_estimate_moves_the_prediction_toward_the_reading_by_the_gain(self):
        estimate = plant_model.StateEstimate(noise=0.0075)
        gain, _ = estimate.settled(self.MODEL, 300.0)
        assert estimate.correct(self.MODEL, 300.0, 7.0, 7.4) == pytest.approx(7.0 + gain * 0.4)

    def test_the_unabsorbed_error_is_the_mean_of_the_latest_cycles(self):
        estimate = plant_model.StateEstimate(noise=0.0)
        for _ in range(plant_model.UNABSORBED_CYCLES * 3):
            estimate.note_error(-0.2)
        assert estimate.unabsorbed == pytest.approx(-0.2)
        assert estimate.count == plant_model.UNABSORBED_CYCLES
        estimate.note_error(math.nan)
        assert estimate.count == plant_model.UNABSORBED_CYCLES

    def test_the_backoff_is_twice_the_uncertainty_and_the_unabsorbed_error_the_unsafe_way(self):
        """A room losing heat faster than its model counts for a heater; a room warmer than its
        model does not, and nor does either for devices that push both ways."""
        estimate = plant_model.StateEstimate(noise=0.0075, unabsorbed=-0.05, count=10)
        _, ahead = estimate.settled(self.MODEL, 300.0)
        spread = plant_model.BACKOFF_DEVIATIONS * math.sqrt(ahead)
        assert estimate.backoff(self.MODEL, 300.0, 1) == pytest.approx(spread + 0.05)
        assert estimate.backoff(self.MODEL, 300.0, -1) == pytest.approx(spread)
        assert estimate.backoff(self.MODEL, 300.0, 0) == pytest.approx(spread)
        assert plant_model.StateEstimate(noise=0.0, unabsorbed=-0.05).backoff(self.MODEL, 300.0, 1) == 0.05


def measured_history(days, noise, swing=0.0, seed=3, seconds=300.0):
    """Return a history whose readings carry a sensor's noise, and optionally a daily disturbance.

    Unlike :func:`simulate`, the noise is on each reading and not carried into the next: the
    plant's true reading evolves by the model alone, plus ``swing`` degrees an hour of drive the
    model does not know about, rising and falling once a day.
    """
    model = plant_model.PlantModel(3.9, -0.787, {"heater": 1.8}, {})
    rng = random.Random(seed)
    true, samples, on = 9.0, [], 0.0
    measured = true + rng.uniform(-noise, noise)
    for index in range(int(days * 86400 / seconds)):
        if index % 6 == 0:
            on = rng.choice([0.0, 0.0, 1.0, 1.0])
        hidden = swing * math.sin(2 * math.pi * index * seconds / 86400)
        true = plant_model.PlantModel(3.9 + hidden, -0.787, {"heater": 1.8}, {}).step(true, {"heater": on}, {}, seconds)
        following = true + rng.uniform(-noise, noise)
        samples.append(Sample(index * seconds, measured, following, seconds, {"heater": on}, {}, 1))
        measured = following
    return model, samples


class TestTheSensorNoise:
    """Measured by the fit from how consecutive one-step errors correlate, and stored as model.noise."""

    def test_a_month_of_history_measures_it(self):
        _, samples = measured_history(30, 0.15)
        result = fit(samples, ["heater"], [])
        assert result["model"]["noise"] == pytest.approx(0.15**2 / 3, rel=0.1)
        assert result["sensor_noise"]["standard_deviation"] == pytest.approx(0.15 / math.sqrt(3), rel=0.05)

    def test_a_disturbance_the_model_does_not_know_does_not_pass_for_noise(self):
        """A daily swing of two degrees an hour in the drive: the model's errors correlate from one
        step to the next, and two apart, alike, so it cancels."""
        _, samples = measured_history(30, 0.15, swing=2.0)
        result = fit(samples, ["heater"], [])
        assert result["model"]["noise"] == pytest.approx(0.15**2 / 3, rel=0.15)

    def test_too_short_a_history_measures_nothing_and_says_why(self):
        _, samples = measured_history(1, 0.15)
        result = fit(samples, ["heater"], [])
        assert "noise" not in result["model"]
        assert "too few consecutive steps" in result["sensor_noise"]["note"]
        assert result["sensor_noise"]["pairs"] < plant_model.MIN_NOISE_PAIRS

    def test_it_round_trips_through_the_parameters(self):
        model = plant_model.PlantModel(1.0, -0.5, {}, {}, noise=0.004)
        assert model.parameters()["model_noise"] == 0.004
        assert plant_model.PlantModel.from_parameters(model.parameters(), [], []).noise == 0.004
        assert "model_noise" not in plant_model.PlantModel(1.0, -0.5, {}, {}).parameters()

    def test_a_negative_variance_is_refused(self):
        with pytest.raises(ToolParamError, match="model_noise.*cannot be below zero"):
            plant_model.PlantModel.from_parameters({CONSTANT: 1.0, SELF: -0.5, "model_noise": -0.1}, [], [])
