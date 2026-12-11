"""A model of how a control's reading responds to its devices and its other inputs.

The model is first order and linear, in the reading's own units per hour:

    rate = model_constant + model_self * reading
           + sum(model_device_<device> * output of that device)
           + sum(model_input_<input> * value of that input)

A switched device's output is the share of the cycle it was on, 0 to 1; a driven device's
is the value it was set to, on its parameter's scale. Nothing here knows which way any term
pushes: a heater fits a positive device coefficient and a cooler a negative one, and a loss
toward the outside fits a negative ``model_self`` with a positive outside coefficient. The
names are those a control's rules read the document's ``model`` section by
(``model.constant`` as ``model_constant``, ``model.devices.<device>`` as
``model_device_<device>``), so a fit, a plan and a rule read the same numbers the same way.

**One model, two users.** :class:`PlantModel` is what a planner steps forward; :func:`fit`
estimates it from a control's own history, and :func:`fit_control_model` reads that history
from InfluxDB. Fitted by least squares in pure Python, because the problem is a few
thousand rows by a handful of terms and a compiled numerical dependency would cost the
``.deb`` its single architecture-independent build.

Deliberately imports nothing from the MCP layer, so a control process can step the model
without the MCP SDK installed.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import bisect
import dataclasses
import datetime
import functools
import math
import re
from dataclasses import dataclass

from toinflux.control_record import (
    ACTIVE,
    DEVICE_MEASUREMENT,
    DEVICE_TAG,
    PARAMETER_TAG,
    RECORD_MEASUREMENT,
    RECORD_SOURCE,
    RECORD_TAG,
    ControlRecord,
    record_destination,
)
from toinflux.controls import CONTROLLED_KEY, input_problems, is_clock_input, parameter_devices, rule_names
from toinflux.exceptions import ToInfluxError, ToolParamError
from toinflux.general import close_session, enabled_sources, render_external, render_values
from toinflux.influx import build_range_query, run_query
from toinflux.inputs import history_points, input_max_age, source_handler
from toinflux.rules import RuleSyntaxError, parse_rule
from toinflux.schedule import clock_reading, control_zone

#: The parameter holding the rate the reading changes at with every other term at zero.
CONSTANT = "model_constant"

#: The parameter holding how the rate depends on the reading itself, per hour.
SELF = "model_self"

#: The prefix of the parameter holding one device's effect on the rate.
DEVICE_PREFIX = "model_device_"

#: The prefix of the parameter holding one input's effect on the rate.
INPUT_PREFIX = "model_input_"

#: The parameter holding the sensor's noise: the variance of a reading about the true value, in
#: the reading's units squared. Measured by the fit; where it is absent the reading is planned
#: from as it is.
NOISE = "model_noise"

#: The plant's own disturbance over a cycle, as a share of the sensor's noise variance, for the
#: filter: small, so the filter leans on the model and the bias estimate carries what the model
#: gets wrong. Larger costs margin it does not need; smaller trusts a wrong model too long.
DISTURBANCE_SHARE = 0.03

#: How many standard deviations of where the reading truly is the limits are moved in by.
BACKOFF_DEVIATIONS = 2.0

#: The cycles the prediction error is averaged over for what the bias estimate has not yet
#: absorbed: long enough that noise averages out, short enough to follow the bias as it learns.
UNABSORBED_CYCLES = 100

#: The fewest consecutive pairs of one-step errors the fit measures the sensor's noise on: the
#: measurement rests on how consecutive errors correlate, which few pairs cannot tell from chance.
MIN_NOISE_PAIRS = 500

#: A device or input name becomes part of a rule name, so it must be one.
_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

#: Usable cycle pairs wanted per fitted term. Fewer, and the noise in one evening decides
#: the coefficients.
MIN_SAMPLES_PER_TERM = 10

#: The fewest pairs the prediction error is measured on.
MIN_HOLDOUT = 10

#: The share of the period, at its end, kept back to measure the prediction error on.
HOLDOUT_FRACTION = 0.25

#: The most points read from any one series. A bound on what one call can buffer: a year of
#: one-minute cycles is half a million rows, which is a period to shorten, not to read.
MAX_HISTORY_POINTS = 100_000

#: How much longer than its own window the gap to the next cycle may be and still be one
#: step. A cycle runs a little late under load; one that is twice as late missed a cycle.
GAP_TOLERANCE = 1.5

#: A term left with less than this share of its own size once the earlier terms are taken
#: out of it cannot be told apart from them.
_COLLINEAR = 1e-7

SECONDS_PER_HOUR = 3600.0


@dataclass(frozen=True)
class PlantModel:
    """A fitted model of a control's plant.

    Attributes:
        constant (float): ``model_constant``, reading per hour
        self_rate (float): ``model_self``, per hour
        devices (dict): device name -> coefficient, reading per hour per unit of output
        inputs (dict): input name -> coefficient, reading per hour per unit of the input
        noise (float): ``model_noise``, the sensor's noise variance; zero where not known
    """

    constant: float
    self_rate: float
    devices: dict
    inputs: dict
    noise: float = 0.0

    def rate(self, reading, outputs, inputs):  # noqa: DOC502
        """Return how fast the reading is changing, in its units per hour.

        Args:
            reading (float): the reading now
            outputs (dict): device name -> its output: the share of the step a switched one
                is on, 0 to 1, or the value a driven one is set to
            inputs (dict): input name -> its value

        Returns:
            float: the rate of change, per hour

        Raises:
            KeyError: where a device or input the model has a term for is missing
        """
        total = self.constant + self.self_rate * reading
        total += sum(coefficient * outputs[name] for name, coefficient in self.devices.items())
        total += sum(coefficient * inputs[name] for name, coefficient in self.inputs.items())
        return total

    def step(self, reading, outputs, inputs, seconds):
        """Return the reading one step later.

        **The exact solution over the step**, with the outputs and inputs held for it: the rate
        depends on the reading, so the reading relaxes exponentially toward where the rate is
        zero. A single straight-line step from the starting rate overshoots that once the step is
        long beside the time constant, and oscillates or diverges past twice it; this does not,
        at any step length. Over a step short beside the time constant the two agree.

        Args:
            reading (float): the reading at the start of the step
            outputs (dict): device name -> its output over the step, as for :meth:`rate`
            inputs (dict): input name -> its value over the step
            seconds (float): the step's length

        Returns:
            float: the predicted reading at the end of the step; infinite where a plant whose
            reading feeds itself (``model_self`` above zero) runs away beyond what a float holds
        """
        hours = seconds / SECONDS_PER_HOUR
        drive = self.rate(0.0, outputs, inputs)
        exponent = self.self_rate * hours
        if exponent == 0.0:
            return reading + drive * hours
        try:
            grown = math.exp(exponent)
        except OverflowError:
            return math.copysign(math.inf, reading * self.self_rate + drive)
        return reading * grown + drive * math.expm1(exponent) / self.self_rate

    def document_section(self):
        """Return the model as a control document's ``model`` section holds it.

        Returns:
            dict: ``constant`` and ``self``, and ``noise``, ``devices`` and ``inputs`` where the
            model has any
        """
        section: dict[str, object] = {"constant": self.constant, "self": self.self_rate}
        if self.noise:
            section["noise"] = self.noise
        if self.devices:
            section["devices"] = dict(self.devices)
        if self.inputs:
            section["inputs"] = dict(self.inputs)
        return section

    def parameters(self):
        """Return the model by the names a rule reads it by, as ``model_parameters`` gives them.

        Returns:
            dict: name -> value
        """
        named = {CONSTANT: self.constant, SELF: self.self_rate}
        named.update({DEVICE_PREFIX + name: value for name, value in self.devices.items()})
        named.update({INPUT_PREFIX + name: value for name, value in self.inputs.items()})
        if self.noise:
            named[NOISE] = self.noise
        return named

    @classmethod
    def from_parameters(cls, parameters, devices, inputs):
        """Build the model from its numbers named as a rule reads them.

        A device or input with no term of its own has no effect in the model, which is what a
        fit that dropped it means.

        Args:
            parameters (dict): name -> value, as
                :func:`toinflux.controls.model_parameters` gives a document's
            devices (collections.abc.Iterable): the document's device names
            inputs (collections.abc.Iterable): the document's input names

        Returns:
            PlantModel: the model

        Raises:
            ToolParamError: where ``model_constant`` or ``model_self`` is missing, a model
                parameter is not a number, or ``model_noise`` is below zero
        """
        missing = [f"model.{key}" for name, key in ((CONSTANT, "constant"), (SELF, "self")) if name not in parameters]
        if missing:
            raise ToolParamError(f"there is no model: {render_values(missing)} missing")

        def number(name):
            value = parameters[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ToolParamError(f"model parameter {name!r} must be a finite number, got {value!r}")
            return float(value)

        noise = number(NOISE) if NOISE in parameters else 0.0
        if noise < 0:
            raise ToolParamError(f"model parameter {NOISE!r} is a variance, so it cannot be below zero, got {noise!r}")
        return cls(
            constant=number(CONSTANT),
            self_rate=number(SELF),
            devices={name: number(DEVICE_PREFIX + name) for name in devices if DEVICE_PREFIX + name in parameters},
            inputs={name: number(INPUT_PREFIX + name) for name in inputs if INPUT_PREFIX + name in parameters},
            noise=noise,
        )


#: The bias estimate's time constant, in hours, where the model has no time constant of its own
#: to take it from: a ``model_self`` of zero or above, a plant that does not settle by itself.
DEFAULT_BIAS_HOURS = 1.0


def rate_offset(model, error, seconds):
    """Return the constant rate that, added to the model, would have explained a prediction error.

    The inverse of what a change to ``model_constant`` does to :meth:`PlantModel.step`: a rate
    ``r`` added to the constant moves the reading at the end of a step by ``r`` times the step's
    response to a unit of drive, which is ``expm1(self x hours) / self``, or the hours themselves
    where ``model_self`` is zero. Only ``model_self`` enters, so the model the error was measured
    against and the model before its bias give the same answer.

    Args:
        model (PlantModel): the model
        error (float): the reading minus what the model expected, after one step
        seconds (float): the step's length

    Returns:
        float: the rate, in the reading's units per hour; zero where the step has no length or
        the response cannot be worked out
    """
    hours = seconds / SECONDS_PER_HOUR
    if not hours > 0:
        return 0.0
    exponent = model.self_rate * hours
    try:
        response = hours if exponent == 0.0 else math.expm1(exponent) / model.self_rate
    except OverflowError:
        return 0.0
    if not math.isfinite(response) or response <= 0:
        return 0.0
    return error / response


def bias_hours(model, override=None):
    """Return the bias estimate's time constant, in hours.

    **The plant's own time constant unless the document says otherwise**: ``1 / |model_self|``,
    how long the plant takes to settle by itself. A fast plant then learns its bias in minutes
    and a slow one over hours, with nothing to set, and a document whose plant needs something
    else can say so (``plan.bias_hours``).

    Args:
        model (PlantModel): the model
        override (float or None): the document's own figure, or None

    Returns:
        float: hours, positive
    """
    if override is not None:
        return float(override)
    if model.self_rate < 0:
        return -1.0 / model.self_rate
    return DEFAULT_BIAS_HOURS


def bias_bound(model, stages=(), driven=None):
    """Return how large a bias estimate may grow, either way, in the reading's units per hour.

    **What every device at full output could move the reading by.** A bias beyond that would
    say the plant drifts faster than the devices can answer, which no plan can keep its limits
    against, and is far more likely a model that no longer describes the plant - a refit, not
    a correction, is what it wants. Bounded by the devices rather than by ``model_constant``,
    which may be near zero in a model that carries the drift on an input instead.

    Full output is the largest the ladder ever gives a device, as :func:`stage_outputs` reads
    it: 1 for a switched device, and for a driven one the largest value on its parameter's
    scale, since its coefficient is per unit of that scale.

    Args:
        model (PlantModel): the model
        stages (collections.abc.Iterable): the document's ``output.stages``
        driven (dict or None): device name -> parameter, for the devices set to a value

    Returns:
        float: the bound, zero where the model gives the devices no effect
    """
    full = {}
    for stage in stages:
        for name, output in stage_outputs(stage, driven or {}).items():
            full[name] = max(full.get(name, 0.0), abs(output))
    return sum(abs(coefficient) * full.get(name, 1.0) for name, coefficient in model.devices.items())


@dataclass
class BiasEstimate:
    """How far a planned control's model is off its plant, as a rate added to ``model_constant``.

    **The planned control's integral action.** Re-planning from the measured reading every
    cycle corrects for anything the plan can see; a model that is consistently wrong is not
    one of those, and would leave the reading sitting off its limit. Each prediction error is
    turned into the rate that would have explained it and folded in with a first-order filter,
    so a persistent error moves the estimate and noise mostly does not. The estimate feeds the
    model that produces the next expectation, so what it integrates is what is left
    unexplained, and it settles where the corrected model predicts the plant.

    Attributes:
        hours (float): the time constant, from :func:`bias_hours`
        bound (float): the largest it may be either way, from :func:`bias_bound`
        value (float): the estimate, in the reading's units per hour
    """

    hours: float
    bound: float
    value: float = 0.0

    def learn(self, model, error, seconds) -> None:
        """Fold one cycle's prediction error into the estimate.

        Args:
            model (PlantModel): the model the error was measured against
            error (float): the reading minus what that model expected
            seconds (float): how long the step it was expected over lasted
        """
        if not (math.isfinite(error) and seconds > 0):
            return
        weight = min(1.0, (seconds / SECONDS_PER_HOUR) / self.hours)
        moved = self.value + weight * rate_offset(model, error, seconds)
        self.value = max(-self.bound, min(self.bound, moved)) if math.isfinite(moved) else self.value

    def applied_to(self, model):
        """Return the model with the estimate added to its constant.

        Args:
            model (PlantModel): the document's model

        Returns:
            PlantModel: the model to plan and predict with
        """
        if not self.value:
            return model
        return dataclasses.replace(model, constant=model.constant + self.value)


@dataclass
class StateEstimate:
    """Where a planned control's reading truly is, and how far it may be from that.

    **The reading is filtered by what the model predicted of it**, the standard steady-state
    Kalman filter for a first-order plant: last cycle's estimate stepped through the model is
    corrected toward the reading by the gain the sensor's noise (``model_noise``) and the
    plant's own disturbance (:data:`DISTURBANCE_SHARE` of it) settle at. A plan made from the
    raw reading heats too little after a reading that reads high, and the filter is what keeps
    one high reading from being taken as the room. Without a noise figure there is nothing to
    filter by, and the estimate is the reading.

    **The limits are moved in for what is still uncertain** (:meth:`backoff`): by
    :data:`BACKOFF_DEVIATIONS` standard deviations of where the reading may be at the next
    check, and by the prediction error the bias estimate has not yet absorbed, where the plant
    is doing worse than the model in the direction the devices push against. The second is what
    keeps a wrong model from costing the limit while the bias learns.

    Attributes:
        noise (float): the sensor's noise variance; zero for no filter
        unabsorbed (float): the mean prediction error over the last :data:`UNABSORBED_CYCLES`
        count (int): how many errors that mean is over, up to that many
    """

    noise: float
    unabsorbed: float = 0.0
    count: int = 0

    def settled(self, model, seconds):
        """Return the filter's gain, and the variance of where the reading may be a cycle on.

        Args:
            model (PlantModel): the model
            seconds (float): a cycle

        Returns:
            tuple: (gain, variance); (1.0, 0.0) where there is no noise to filter
        """
        if self.noise <= 0 or seconds <= 0:
            return 1.0, 0.0
        slope = math.exp(model.self_rate * seconds / SECONDS_PER_HOUR)
        disturbance = DISTURBANCE_SHARE * self.noise
        # The steady state of the variance a cycle ahead, P, from P = a^2 P R / (P + R) + Q.
        spread = self.noise * (1.0 - slope * slope) - disturbance
        ahead = (-spread + math.sqrt(spread * spread + 4.0 * disturbance * self.noise)) / 2.0
        return ahead / (ahead + self.noise), ahead

    def correct(self, model, seconds, predicted, reading):
        """Return the estimate: the prediction moved toward the reading by the filter's gain.

        Args:
            model (PlantModel): the model
            seconds (float): the cycle the prediction was stepped over
            predicted (float): last cycle's estimate stepped through the model
            reading (float): this cycle's reading

        Returns:
            float: the estimate
        """
        gain, _ = self.settled(model, seconds)
        return predicted + gain * (reading - predicted)

    def note_error(self, error) -> None:
        """Fold one cycle's prediction error into the mean the bias has not yet absorbed.

        Args:
            error (float): the reading minus what the model expected
        """
        if not math.isfinite(error):
            return
        self.count = min(self.count + 1, UNABSORBED_CYCLES)
        self.unabsorbed += (error - self.unabsorbed) / self.count

    def backoff(self, model, seconds, drift):
        """Return how far to move the limits in.

        Args:
            model (PlantModel): the model
            seconds (float): a cycle
            drift (int): which way the devices push: 1 where they raise the reading, -1 where
                they lower it, 0 where both

        Returns:
            float: the distance, in the reading's units
        """
        _, ahead = self.settled(model, seconds)
        return BACKOFF_DEVIATIONS * math.sqrt(ahead) + max(0.0, -drift * self.unabsorbed)


@dataclass(frozen=True)
class Sample:
    """One step of a control's history: two consecutive cycles and what acted between them.

    Attributes:
        time (float): unix seconds the step began
        reading (float): the reading at its start
        following (float): the reading at its end
        seconds (float): its length
        outputs (dict): device name -> output over the step, as :meth:`PlantModel.rate` takes
        inputs (dict): input name -> value at its start
        run (int): which unbroken stretch of steps it belongs to; a step whose start is not
            the previous one's end begins a new one
    """

    time: float
    reading: float
    following: float
    seconds: float
    outputs: dict
    inputs: dict
    run: int


def stage_outputs(stage, driven):
    """Return the outputs a rung of the ladder gives its devices, as the model takes them.

    Args:
        stage (dict): one entry of ``output.stages``
        driven (dict): device name -> parameter, for the devices set to a value

    Returns:
        dict: device name -> 1.0 or 0.0 for a switched device, the value for a driven one
    """
    return {name: float(state) for name, state in stage["set"].items() if name in driven or isinstance(state, bool)}


def _terms(devices, inputs):
    """Return the model's terms in fitting order: (parameter, kind, name).

    Args:
        devices (list): device names
        inputs (list): input names

    Returns:
        list: the terms
    """
    terms = [(CONSTANT, "constant", None), (SELF, "reading", None)]
    terms += [(DEVICE_PREFIX + name, "device", name) for name in devices]
    terms += [(INPUT_PREFIX + name, "input", name) for name in inputs]
    return terms


def _row(sample, terms):
    """Return one sample's values for each term.

    Args:
        sample (Sample): the step
        terms (list): from :func:`_terms`

    Returns:
        list: one float per term
    """
    values = []
    for _, kind, name in terms:
        if kind == "constant":
            values.append(1.0)
        elif kind == "reading":
            values.append(sample.reading)
        elif kind == "device":
            values.append(sample.outputs[name])
        else:
            values.append(sample.inputs[name])
    return values


def _observed_rate(sample):
    """Return how fast the reading changed over a step, per hour.

    Args:
        sample (Sample): the step

    Returns:
        float: the rate
    """
    return (sample.following - sample.reading) * SECONDS_PER_HOUR / sample.seconds


class _Collinear(ToInfluxError):
    """A term that cannot be told apart from the terms before it.

    Internal: :func:`fit` turns it into a refusal naming the term.
    """

    def __init__(self, index):
        """Record which term it was.

        Args:
            index (int): the term's position
        """
        super().__init__(index)
        self.index = index


def _least_squares(rows, targets):
    """Solve an ordinary least-squares problem by Householder QR.

    QR rather than the normal equations: the reading and the constant are close to collinear
    on a plant held near its setpoint, and forming the normal equations squares the condition
    number that makes them so.

    Args:
        rows (list): one list of term values per sample
        targets (list): the value each sample is fitted to

    Returns:
        tuple: (coefficients, unscaled covariance as a list of rows, residual sum of squares)

    Raises:
        _Collinear: where a term is a combination of the terms before it
    """
    count, width = len(rows), len(rows[0])
    columns = [[row[j] for row in rows] for j in range(width)]
    target = list(targets)
    sizes = [math.sqrt(sum(value * value for value in column)) for column in columns]
    upper = [[0.0] * width for _ in range(width)]
    for j in range(width):
        column = columns[j]
        norm = math.sqrt(sum(column[i] * column[i] for i in range(j, count)))
        if sizes[j] == 0.0 or norm < _COLLINEAR * sizes[j]:
            raise _Collinear(j)
        alpha = -math.copysign(norm, column[j])
        reflector = [0.0] * j + column[j:]
        reflector[j] -= alpha
        length = sum(reflector[i] * reflector[i] for i in range(j, count))
        for other in columns[j + 1 :] + [target]:
            scale = 2.0 * sum(reflector[i] * other[i] for i in range(j, count)) / length
            for i in range(j, count):
                other[i] -= scale * reflector[i]
        upper[j][j] = alpha
        for k in range(j + 1, width):
            upper[j][k] = columns[k][j]
    coefficients = [0.0] * width
    for j in reversed(range(width)):
        known = sum(upper[j][k] * coefficients[k] for k in range(j + 1, width))
        coefficients[j] = (target[j] - known) / upper[j][j]
    residual = sum(value * value for value in target[width:])
    inverse = [[0.0] * width for _ in range(width)]
    for column_index in range(width):
        for j in reversed(range(column_index + 1)):
            unit = 1.0 if j == column_index else 0.0
            known = sum(upper[j][k] * inverse[k][column_index] for k in range(j + 1, column_index + 1))
            inverse[j][column_index] = (unit - known) / upper[j][j]
    covariance = [
        [sum(inverse[a][k] * inverse[b][k] for k in range(width)) for b in range(width)] for a in range(width)
    ]
    return coefficients, covariance, residual


def _model(terms, coefficients):
    """Return the PlantModel a set of fitted coefficients describes.

    Args:
        terms (list): from :func:`_terms`, possibly with some left out
        coefficients (list): one per term

    Returns:
        PlantModel: the model, with no term for anything ``terms`` left out
    """
    named = dict(zip((parameter for parameter, _, _ in terms), coefficients))
    return PlantModel(
        constant=named.get(CONSTANT, 0.0),
        self_rate=named.get(SELF, 0.0),
        devices={name: named[parameter] for parameter, kind, name in terms if kind == "device"},
        inputs={name: named[parameter] for parameter, kind, name in terms if kind == "input"},
    )


def _model_key(kind, name):
    """Return where in a control document one term of the model is written.

    Args:
        kind (str): ``constant``, ``reading``, ``device`` or ``input``
        name (str or None): the device or input, for those two

    Returns:
        str: such as ``model.devices.heater``
    """
    if kind == "constant":
        return "model.constant"
    if kind == "reading":
        return "model.self"
    return f"model.{kind}s.{name}"


def _sig_section(section):
    """Return a model section with every number rounded as the fit reports numbers.

    Args:
        section (dict): from :meth:`PlantModel.document_section`

    Returns:
        dict: the same, rounded
    """
    return {key: _sig_section(value) if isinstance(value, dict) else _sig(value) for key, value in section.items()}


def _rms(errors):
    """Return the root mean square of some errors.

    Args:
        errors (list): the errors, non-empty

    Returns:
        float: the root mean square
    """
    return math.sqrt(sum(error * error for error in errors) / len(errors))


def _one_step_errors(model, samples):
    """Return the error of each step's prediction made from the reading at its start.

    Args:
        model (PlantModel): the model
        samples (list): the steps

    Returns:
        list: predicted minus actual, per step
    """
    return [model.step(s.reading, s.outputs, s.inputs, s.seconds) - s.following for s in samples]


def _sensor_noise(model, samples):
    """Return the sensor's noise variance, measured from how consecutive one-step errors correlate.

    **An error made from a noisy reading carries that reading's noise twice**: once in the
    reading the step ended on, and once, scaled by the step's slope, in the one it started
    from. So consecutive errors share a term of the opposite sign, and their covariance is
    minus the slope times the noise variance. Anything that varies slowly - weather the model
    does not know, a door left open for an hour - correlates consecutive errors and errors two
    apart alike, so the covariance at two steps apart is taken off first, which leaves the
    sensor's own. Fewer than :data:`MIN_NOISE_PAIRS` pairs measure nothing.

    Args:
        model (PlantModel): the fitted model
        samples (list): every step, in time order

    Returns:
        tuple: (the variance, or None where it cannot be measured; how many pairs it rested on)
    """
    errors = [s.following - model.step(s.reading, s.outputs, s.inputs, s.seconds) for s in samples]
    mean = sum(errors) / len(errors) if errors else 0.0
    centred = [error - mean for error in errors]
    lag_one, lag_two = [], []
    for index in range(1, len(samples)):
        if samples[index].run == samples[index - 1].run:
            lag_one.append(centred[index] * centred[index - 1])
            if index >= 2 and samples[index - 2].run == samples[index].run:
                lag_two.append(centred[index] * centred[index - 2])
    if len(lag_one) < MIN_NOISE_PAIRS or not lag_two:
        return None, len(lag_one)
    slope = sum(math.exp(model.self_rate * s.seconds / SECONDS_PER_HOUR) for s in samples) / len(samples)
    variance = -(sum(lag_one) / len(lag_one) - sum(lag_two) / len(lag_two)) / slope
    return (variance if math.isfinite(variance) and variance > 0 else None), len(lag_one)


def _describe_noise(noise, pairs):
    """Return what the fit says about the sensor's noise.

    Args:
        noise (float or None): the variance, from :func:`_sensor_noise`
        pairs (int): how many pairs of consecutive steps it rested on

    Returns:
        dict: the standard deviation and the pairs, or why there is none
    """
    if noise is not None:
        return {"standard_deviation": _sig(math.sqrt(noise)), "pairs": pairs}
    if pairs < MIN_NOISE_PAIRS:
        why = f"too few consecutive steps to measure it: {pairs}, of the {MIN_NOISE_PAIRS} it needs"
    else:
        why = "none measurable: consecutive errors do not show the pattern a sensor's noise leaves"
    return {"pairs": pairs, "note": f"{why}, so {NOISE} is left out and the plan uses the reading as it is"}


def _free_run(model, samples):
    """Return the errors of predicting each unbroken run from its first reading alone.

    The planner's question: given only where the reading is now, the outputs and the inputs,
    where will it be in a few hours. A one-step error is small on any slow plant whatever the
    model, so it cannot answer that on its own.

    Args:
        model (PlantModel or None): the model, or None for the no-change prediction
        samples (list): the steps, in time order

    Returns:
        tuple: (errors, longest run in hours)
    """
    errors, longest = [], 0.0
    run, predicted, hours = None, 0.0, 0.0
    for sample in samples:
        if sample.run != run:
            run, predicted, hours = sample.run, sample.reading, 0.0
        if model is not None:
            predicted = model.step(predicted, sample.outputs, sample.inputs, sample.seconds)
        hours += sample.seconds / SECONDS_PER_HOUR
        longest = max(longest, hours)
        errors.append(predicted - sample.following)
    return errors, longest


def _spread(values):
    """Return the standard deviation of some values.

    Args:
        values (list): the values, non-empty

    Returns:
        float: the population standard deviation
    """
    mean = sum(values) / len(values)
    return math.sqrt(sum((value - mean) ** 2 for value in values) / len(values))


def _sig(value):
    """Round to six significant figures, which is more than any reading here is good for.

    Args:
        value (float): the value

    Returns:
        float: the rounded value
    """
    return float(f"{value:.6g}")


def _describe_term(kind, name):
    """Return a term's name as a refusal says it.

    Args:
        kind (str): the term's kind
        name (str or None): the device or input it belongs to

    Returns:
        str: a phrase naming it
    """
    if kind == "constant":
        return "the constant"
    if kind == "reading":
        return "the reading itself"
    return f"{kind} {name!r}"


def _held_out(count):
    """Return how many of the last steps are held back to measure the error on.

    Args:
        count (int): how many usable steps there are

    Returns:
        int: the number held out
    """
    return max(MIN_HOLDOUT, round(count * HOLDOUT_FRACTION))


def minimum_samples(width):
    """Return the fewest usable steps a fit of so many terms accepts.

    Found by asking the same question :func:`fit` asks rather than by a formula beside it,
    so the number a refusal quotes is the number that would have been accepted.

    Args:
        width (int): how many terms, the constant and the reading included

    Returns:
        int: the fewest steps
    """
    count = MIN_SAMPLES_PER_TERM * width
    while count - _held_out(count) < MIN_SAMPLES_PER_TERM * width:
        count += 1
    return count


def fit(samples, devices, inputs, stages=None, driven=None):
    """Fit the model to a control's history and measure how well it predicts.

    The first part of the period is fitted and the last :data:`HOLDOUT_FRACTION` of it kept
    back, so the prediction error reported is on steps the fit never saw.

    Raises rather than returning a partial answer, because a model fitted to history that
    cannot support it is a set of numbers that look like evidence and are not.

    Args:
        samples (list): Samples, in time order
        devices (list): the device names to fit a term for
        inputs (list): the input names to fit a term for
        stages (list or None): the ladder, to report what each rung does to the rate
        driven (dict or None): device name -> parameter, for the driven devices

    Returns:
        dict: ``model`` (the fitted model, ready to be the control's ``model`` section),
        ``terms`` (each term's ``key`` in the model section, coefficient, standard error,
        typical effect and the held-out error without it), ``rungs`` (each rung's effect on the rate, and the level that
        suggests or why there is none - see :func:`_rungs`), ``prediction`` (the
        held-out one-step and free-run errors beside the no-change baseline), ``samples``
        (how many steps were fitted and held out) and, where the reading settles,
        ``time_constant_hours``

    Raises:
        ToolParamError: where the history is too short for the terms asked for, a term never
            varied, or a term cannot be told apart from the others
    """
    terms = _terms(devices, inputs)
    width = len(terms)
    held = _held_out(len(samples))
    if len(samples) - held < MIN_SAMPLES_PER_TERM * width:
        raise ToolParamError(
            f"too few cycles to fit: {len(samples)} usable steps in the period, and {width} terms "
            f"need at least {minimum_samples(width)} ({MIN_SAMPLES_PER_TERM} a term to fit on, and "
            f"a quarter of the period, at least {MIN_HOLDOUT}, held back to measure the error on). "
            f"Choose a longer period, or fewer fields"
        )
    fitting, holdout = samples[:-held], samples[-held:]
    rows = [_row(sample, terms) for sample in fitting]
    for j, (_, kind, name) in enumerate(terms):
        if kind != "constant" and _spread([row[j] for row in rows]) == 0.0:
            raise ToolParamError(
                f"{_describe_term(kind, name)} never varied over the fitted part of the period "
                f"(always {rows[0][j]!r}), so its effect cannot be told from the constant. "
                f"Choose a period in which it changed, or leave it out"
            )
    targets = [_observed_rate(sample) for sample in fitting]
    try:
        coefficients, covariance, residual = _least_squares(rows, targets)
    except _Collinear as exc:
        _, kind, name = terms[exc.index]
        others = render_values([_describe_term(k, n) for _, k, n in terms[: exc.index]])
        raise ToolParamError(
            f"{_describe_term(kind, name)} moved in step with {others} throughout the fitted part "
            f"of the period, so their effects cannot be told apart. Choose a period in which "
            f"they varied independently, or leave one out"
        ) from None
    model = _model(terms, coefficients)
    noise, pairs = _sensor_noise(model, samples)
    model = dataclasses.replace(model, noise=noise or 0.0)
    variance = residual / max(len(rows) - width, 1)
    held_error = _rms(_one_step_errors(model, holdout))
    result_terms = []
    for j, (_parameter, kind, name) in enumerate(terms):
        error = math.sqrt(max(covariance[j][j], 0.0) * variance)
        entry = {
            "key": _model_key(kind, name),
            "term": _describe_term(kind, name),
            "coefficient": _sig(coefficients[j]),
            "standard_error": _sig(error),
        }
        if kind != "constant":
            entry["typical_effect"] = _sig(abs(coefficients[j]) * _spread([row[j] for row in rows]))
            entry["holdout_error_without"] = _sig(_without(terms, j, fitting, holdout))
            entry["evidence"] = abs(coefficients[j]) > 2.0 * error
        result_terms.append(entry)
    run_errors, longest = _free_run(model, holdout)
    baseline_errors, _ = _free_run(None, holdout)
    result = {
        "model": _sig_section(model.document_section()),
        "terms": result_terms,
        "prediction": {
            "one_step_error": _sig(held_error),
            "one_step_error_no_change": _sig(_rms([s.reading - s.following for s in holdout])),
            "free_run_error": _sig(_rms(run_errors)),
            "free_run_error_no_change": _sig(_rms(baseline_errors)),
            "longest_free_run_hours": _sig(longest),
        },
        "samples": {"fitted": len(fitting), "held_out": len(holdout)},
        "sensor_noise": _describe_noise(noise, pairs),
    }
    if model.self_rate < 0:
        result["time_constant_hours"] = _sig(-1.0 / model.self_rate)
    if stages:
        evidence = {name: entry["evidence"] for entry, (_, kind, name) in zip(result_terms, terms) if kind == "device"}
        position = {name: j for j, (_, kind, name) in enumerate(terms) if kind == "device"}
        error_of = functools.partial(_sum_error, position, covariance, variance)
        result["rungs"] = _rungs(model, stages, driven or {}, evidence, error_of)
    return result


def _sum_error(position, covariance, variance, weights):
    """Return the standard error of a weighted sum of device coefficients.

    From their covariance rather than their separate errors, because the coefficients are
    correlated: what a difference between two rungs' rates is uncertain by.

    Args:
        position (dict): device name -> its term's index
        covariance (list): the fit's unscaled covariance, as rows
        variance (float): the residual variance it scales by
        weights (dict): device name -> its weight in the sum

    Returns:
        float: the standard error
    """
    spread = sum(
        wa * wb * covariance[position[a]][position[b]] for a, wa in weights.items() for b, wb in weights.items()
    )
    return math.sqrt(max(spread, 0.0) * variance)


def _rungs(model, stages, driven, evidence, error_of):
    """Return each rung's effect on the rate, and the level that effect suggests.

    **A suggested level maps the measured rates onto the author's own scale**, keeping the
    lowest and highest declared levels where they are: a rung whose rate is 70% of the way from
    the lowest rung's to the highest's is suggested 70% of the way between their levels. The PID
    and the plan both treat a level as how much the rung does, so a ladder whose levels say
    otherwise has the loop proportioning between rungs on a false premise. Information only: the
    ladder is the author's to change.

    Given only where the fit supports it: none at all where a device on the lowest or highest rung
    has no evidence, or those two rungs' rates are within two standard errors of each other - the
    test ``evidence`` applies to one coefficient, applied to the scale's span, since dividing by a
    span that is mostly noise suggests levels anywhere; and none for a rung whose own devices lack
    it.
    A rung declared below another and measured above it, or the other way about, is marked
    ``order_differs`` - the ladder's order is wrong as well as its spacing.

    **Two rungs whose rates are within two standard errors of each other** are listed in each
    other's ``indistinguishable_from``, by position in ``output.stages`` counted from 0: the history cannot tell
    them apart, so a ladder giving them different levels rests on nothing the fit measured, and
    neither counts as out of order against the other.

    Args:
        model (PlantModel): the fitted model
        stages (list): ``output.stages``, in declared order
        driven (dict): device name -> parameter, for the devices set to a value
        evidence (dict): device name -> whether its coefficient is distinguishable from zero
        error_of (callable): device name -> weight, to the standard error of that weighted sum
            of coefficients

    Returns:
        list: one entry per stage in declared order: ``level`` and ``rate``, either
        ``suggested_level`` and ``order_differs`` or ``no_suggestion`` saying why not, and
        ``indistinguishable_from`` where the fit cannot tell it from another
    """
    outputs = [stage_outputs(stage, driven) for stage in stages]
    rates = [sum(model.devices[d] * v for d, v in out.items()) for out in outputs]
    levels = [stage["level"] for stage in stages]

    def unsupported(index):
        return sorted(d for d, v in outputs[index].items() if v and not evidence.get(d, False))

    # The earliest declared of each extreme, as a level command lands on it.
    bottom = min(range(len(stages)), key=lambda i: (levels[i], i))
    top = min(range(len(stages)), key=lambda i: (-levels[i], i))
    reason = None
    ends = sorted(set(unsupported(bottom)) | set(unsupported(top)))
    if levels[top] == levels[bottom]:
        reason = "the ladder has one level, so there is no scale to map the rates onto"
    elif ends:
        reason = f"{render_values(ends)} on the lowest or highest rung has no evidence, so the scale has no ends"
    else:
        weights = {
            d: outputs[top].get(d, 0.0) - outputs[bottom].get(d, 0.0)
            for d in outputs[top].keys() | outputs[bottom].keys()
        }
        span, error = rates[top] - rates[bottom], error_of(weights)
        if abs(span) <= 2.0 * error:
            reason = (
                f"the lowest and highest rungs' rates differ by {_sig(span)}, within two standard errors "
                f"({_sig(2.0 * error)}), so the rates give no scale"
            )
    suggested = [None] * len(stages)
    entries = [{"level": levels[i], "rate": _sig(rates[i])} for i in range(len(stages))]
    for i, entry in enumerate(entries):
        missing = unsupported(i)
        if reason is not None:
            entry["no_suggestion"] = reason
        elif missing:
            entry["no_suggestion"] = f"{render_values(missing)} has no evidence"
        else:
            share = (rates[i] - rates[bottom]) / (rates[top] - rates[bottom])
            suggested[i] = levels[bottom] + share * (levels[top] - levels[bottom])
            entry["suggested_level"] = _sig(suggested[i])
    _mark_order(entries, levels, suggested, _indistinguishable(outputs, rates, error_of))
    return entries


def _mark_order(entries, levels, suggested, same):
    """Add ``indistinguishable_from``, and ``order_differs`` to each rung given a suggestion.

    Args:
        entries (list): the rungs' report entries, changed in place
        levels (list): each rung's declared level
        suggested (list): each rung's suggested level, or None
        same (list): for each rung, the rungs the fit cannot tell it from
    """
    for i, entry in enumerate(entries):
        if same[i]:
            entry["indistinguishable_from"] = sorted(same[i])
        if suggested[i] is None:
            continue
        # Two rungs the fit cannot tell apart have no measured order, so neither is out of it.
        entry["order_differs"] = any(
            suggested[j] is not None
            and j not in same[i]
            and (levels[j] - levels[i]) * (suggested[j] - suggested[i]) < 0
            for j in range(len(entries))
        )


def _indistinguishable(outputs, rates, error_of):
    """Return, for each rung, the rungs whose rates are within two standard errors of its own.

    Args:
        outputs (list): each rung's device outputs
        rates (list): each rung's rate
        error_of (callable): device name -> weight, to the standard error of that weighted sum
            of coefficients

    Returns:
        list: one set of rung positions per rung
    """
    same = [set() for _ in outputs]
    for i in range(len(outputs)):
        for j in range(i + 1, len(outputs)):
            weights = {
                d: outputs[i].get(d, 0.0) - outputs[j].get(d, 0.0) for d in outputs[i].keys() | outputs[j].keys()
            }
            # Identical outputs are the same rung by construction, not a finding about the fit.
            if any(weights.values()) and abs(rates[i] - rates[j]) <= 2.0 * error_of(weights):
                same[i].add(j)
                same[j].add(i)
    return same


def _without(terms, index, fitting, holdout):
    """Return the held-out one-step error of the model refitted without one term.

    Args:
        terms (list): every term
        index (int): the one to leave out
        fitting (list): the steps to fit on
        holdout (list): the steps to measure on

    Returns:
        float: the root mean square error, in the reading's units
    """
    kept = terms[:index] + terms[index + 1 :]
    rows = [_row(sample, kept) for sample in fitting]
    coefficients, _, _ = _least_squares(rows, [_observed_rate(sample) for sample in fitting])
    return _rms(_one_step_errors(_model(kept, coefficients), holdout))


# --- Reading the history -------------------------------------------------------------------


def _rfc3339(moment):
    """Return unix seconds as the RFC3339 InfluxQL takes.

    Args:
        moment (float): unix seconds

    Returns:
        str: the time, UTC
    """
    return datetime.datetime.fromtimestamp(moment, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _refuse_truncated(count, what) -> None:
    """Refuse a read that reached the bound on what one call may buffer.

    Args:
        count (int): how many points came back
        what (str): what was read, for the message

    Raises:
        ToolParamError: where the bound was passed
    """
    if count > MAX_HISTORY_POINTS:
        raise ToolParamError(
            f"the period holds more than {MAX_HISTORY_POINTS} points of {what}, more than one fit "
            f"reads: choose a shorter period"
        )


def rule_reads(rule_text, names):
    """Return the names a rule reads.

    Asked of the parser rather than worked out from the text: the rule is parsed without
    each name in turn, and a refusal means it reads that one.

    Args:
        rule_text (str): the rule
        names (tuple): every name it may read

    Returns:
        set: the names it reads
    """
    if not isinstance(rule_text, str) or not rule_text.strip():
        return set()
    try:
        parse_rule(rule_text, allowed_names=names)
    except RuleSyntaxError:
        # A rule that does not parse reads nothing a fit could use; the store reports it.
        return set()
    read = set()
    for name in names:
        try:
            parse_rule(rule_text, allowed_names=tuple(other for other in names if other != name))
        except RuleSyntaxError:
            read.add(name)
    return read


def choose_fields(document, fields=None, extra_inputs=None):
    """Return the inputs to fit terms for, as name -> input declaration.

    By default every declared input that is not the clock and that ``controls`` does not
    read: the reading being modelled is not also a term of its own model, and the clock's
    fields are a sawtooth and a weekday, which a linear term fits only by accident. Named
    explicitly, the clock may be used.

    Args:
        document (dict): the control document
        fields (list or None): declared input names to fit against instead of the default
        extra_inputs (dict or None): name -> an input declaration the document does not hold

    Returns:
        dict: input name -> declaration

    Raises:
        ToolParamError: where a name is not a declared input, is what ``controls`` reads,
            or an extra input is not a usable declaration
    """
    declared = document.get("inputs") or {}
    names = rule_names(document)
    steered = rule_reads(document.get(CONTROLLED_KEY) or "", names)
    if fields is None:
        chosen = {name: spec for name, spec in declared.items() if name not in steered and not is_clock_input(spec)}
    else:
        if isinstance(fields, str) or not isinstance(fields, list):
            raise ToolParamError(f"fields must be a list of input names, got {fields!r}")
        unknown = [name for name in fields if name not in declared]
        if unknown:
            raise ToolParamError(
                f"fields names no declared input: {render_values(unknown)}; the control declares "
                f"{render_values(sorted(declared))}. Name an undeclared field in extra_inputs"
            )
        chosen = {name: declared[name] for name in fields}
    reading = sorted(set(chosen) & steered)
    if reading:
        raise ToolParamError(
            f"{render_values(reading)} is read by controls: it is the reading being modelled, "
            f"not something acting on it"
        )
    for name, spec in (extra_inputs or {}).items():
        _check_extra_input(name, spec, names)
        chosen[name] = spec
    return chosen


def _check_extra_input(name, spec, names) -> None:
    """Refuse an extra input that is not a usable declaration.

    Args:
        name (str): its name
        spec (object): its declaration
        names (tuple): the names the document already declares

    Raises:
        ToolParamError: where it is not usable
    """
    where = f"extra_inputs[{name!r}]"
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise ToolParamError(f"{where}: a name must be letters, digits and underscores, not starting with a digit")
    if name in names:
        raise ToolParamError(f"{where}: the control already declares {name!r}; name it in fields instead")
    if isinstance(spec, dict) and "fallback" in spec:
        # A fit reads what was recorded; a value standing in for a missing reading has no
        # place in it.
        raise ToolParamError(f"{where}: 'fallback' is not an input key a fit uses")
    problems = input_problems({name: spec})
    if problems:
        # The store names the section it checked; here the declarations came in extra_inputs.
        raise ToolParamError("; ".join(problem.replace("inputs[", "extra_inputs[", 1) for problem in problems))


def _check_term_names(devices, inputs) -> None:
    """Refuse a device or input whose name cannot be part of a parameter name.

    Args:
        devices (list): device names
        inputs (list): input names

    Raises:
        ToolParamError: where one cannot
    """
    unusable = [name for name in list(devices) + list(inputs) if not _NAME_RE.fullmatch(str(name))]
    if unusable:
        raise ToolParamError(
            f"{render_values(unusable)} cannot be part of a parameter name, so no model term can "
            f"be written for it: rename it to letters, digits and underscores"
        )


def _cell(row, index, name):
    """Return a named column's value from a result row, or None where it has none.

    Args:
        row (list): one row
        index (dict): column name -> position
        name (str): the column

    Returns:
        object or None: the value
    """
    position = index.get(name)
    return row[position] if position is not None and position < len(row) else None


def _record_rows(handler, database, name, start, end):  # noqa: DOC502
    """Return a control's cycles and each device's share of them over a period.

    Args:
        handler (ControlRecord): the record's handler, for its session and settings
        database (str): where the record is kept
        name (str): the control
        start (str): RFC3339
        end (str): RFC3339

    Returns:
        tuple: (cycles as (time, input, state) in time order, device series as QuerySeries)

    Raises:
        ToolParamError: where the period holds more than one call may read
    """
    influx = handler.settings["influx"]
    tags = {RECORD_TAG: name}
    cycles = run_query(
        handler.session,
        influx,
        database,
        build_range_query(RECORD_MEASUREMENT, tags, {"input", "state"}, start, end, MAX_HISTORY_POINTS + 1),
    )
    rows = []
    for series in cycles:
        index = {column: position for position, column in enumerate(series.columns)}
        for row in series.values:
            rows.append((_cell(row, index, "time"), _cell(row, index, "input"), _cell(row, index, "state")))
    _refuse_truncated(len(rows), f"the cycles of control {name!r}")
    devices = run_query(
        handler.session,
        influx,
        database,
        build_range_query(
            DEVICE_MEASUREMENT,
            tags,
            {"seconds", "on_seconds", "value"},
            start,
            end,
            MAX_HISTORY_POINTS + 1,
            group_by_tags=(DEVICE_TAG, PARAMETER_TAG),
        ),
    )
    for series in devices:
        _refuse_truncated(len(series.values), f"device {series.tags.get(DEVICE_TAG)!r}")
    return rows, devices


def _device_outputs(series_list, devices, driven):
    """Return each device's output per cycle, keyed by the cycle's time.

    Args:
        series_list (list): the device series, grouped by device and parameter
        devices (list): the document's device names
        driven (dict): device name -> parameter, for the driven ones

    Returns:
        dict: cycle time -> (window seconds, device name -> output)

    Raises:
        ToolParamError: where the record holds a device the document does not, a device on
            two scales or on another scale from the document's, or no point for a device the
            document has
    """
    by_device = {}
    for series in series_list:
        device = series.tags.get(DEVICE_TAG)
        by_device.setdefault(device, []).append(series)
    strangers = sorted(str(device) for device in set(by_device) - set(devices))
    if strangers:
        raise ToolParamError(
            f"the record holds {render_values(strangers)}, which the control no longer has: what "
            f"acted on the reading then is not what the document describes now. Choose a period "
            f"after the edit"
        )
    absent = sorted(set(devices) - set(by_device))
    if absent:
        raise ToolParamError(
            f"no recorded points for device {render_values(absent)} in the period: the control did not act "
            f"in it, or its history predates per-device recording"
        )
    cycles = {}
    for device, series_group in by_device.items():
        if len(series_group) > 1:
            raise ToolParamError(
                f"device {device!r} was recorded on {len(series_group)} parameters in the period, "
                f"so its output is on more than one scale. Choose a period after the edit"
            )
        series = series_group[0]
        _refuse_another_scale(device, series.tags.get(PARAMETER_TAG) or None, driven.get(device))
        index = {column: position for position, column in enumerate(series.columns)}
        for row in series.values:
            stamp, seconds = _cell(row, index, "time"), _cell(row, index, "seconds")
            if stamp is None or not seconds:
                continue
            output = _cell(row, index, "value" if device in driven else "on_seconds")
            if output is None:
                continue
            if device not in driven:
                output = output / seconds
            cycles.setdefault(stamp, (float(seconds), {}))[1][device] = float(output)
    return cycles


def _refuse_another_scale(device, recorded, declared) -> None:
    """Refuse a device recorded on another scale from the one the document gives it now.

    A driven device's points carry its ``parameter`` as a tag and a switched device's carry
    none, so a record from before an edit that moved a device to another parameter, or between
    switched and driven, says so. Fitted anyway, its coefficient would be on the old scale, or
    every output would be missing and the refusal would blame the period's length.

    Args:
        device (str): the device
        recorded (str or None): the parameter its points were recorded on, None for switched
        declared (str or None): the parameter the document drives it by, None for switched

    Raises:
        ToolParamError: where the two differ
    """
    if recorded == declared:
        return

    def scale(parameter):
        return "switched" if parameter is None else f"driven by {parameter!r}"

    raise ToolParamError(
        f"device {device!r} was recorded {scale(recorded)} but the control now has it {scale(declared)}: "
        f"what acted on the reading then is not what the document describes now. Choose a period "
        f"after the edit"
    )


class _FieldHistory:
    """One input's history, for reading its value as a cycle would have seen it."""

    def __init__(self, points, max_age, difference):
        """Hold the points.

        Args:
            points (list): ``(unix seconds, value)``, oldest first
            max_age (float): how old a point may be and still be the value at a moment
            difference (bool): whether the input reports the change from the point before
        """
        self.times = [stamp for stamp, _ in points]
        self.values = [value for _, value in points]
        self.max_age = max_age
        self.difference = difference

    def at(self, moment):
        """Return the input's value at a moment, or None where it had no usable one.

        Args:
            moment (float): unix seconds

        Returns:
            float or None: the newest point at or before the moment, within ``max_age``, or
            its change from the point before it for a difference
        """
        position = bisect.bisect_right(self.times, moment) - 1
        if position < 0 or moment - self.times[position] > self.max_age:
            return None
        if not self.difference:
            return self.values[position]
        if position < 1:
            return None
        return self.values[position] - self.values[position - 1]


def _field_histories(chosen, document, settings, settings_file, start, end):
    """Read each chosen input's history over the period.

    Args:
        chosen (dict): input name -> declaration
        document (dict): the control document, for its time zone
        settings (dict): the whole parsed settings document
        settings_file (str or None): the settings path
        start (float): unix seconds
        end (float): unix seconds

    Returns:
        dict: input name -> a callable from unix seconds to its value or None

    Raises:
        ToolParamError: where an input has no history in the period, or more than one call
            may read
    """
    zone = control_zone(document)
    histories = {}
    enabled = enabled_sources(settings)
    for name, spec in chosen.items():
        if is_clock_input(spec):
            field = spec["field"]
            histories[name] = lambda moment, field=field: clock_reading(field, moment, zone)
            continue
        max_age = input_max_age(spec, settings)
        # Back by twice the age, so the first cycle has a point to read, and a difference the
        # one before it.
        since = _rfc3339(start - 2 * max_age)
        with source_handler(
            spec["source"], enabled, settings_file=settings_file, instance=spec.get("instance")
        ) as handler:
            points = history_points(
                handler.session, settings, handler, spec["field"], since, _rfc3339(end), MAX_HISTORY_POINTS + 1
            )
        _refuse_truncated(len(points), f"input {name!r}")
        if not points:
            raise ToolParamError(
                f"input {name!r} ({spec['source']!r} field {spec['field']!r}) has no history in the "
                f"period, so no term can be fitted for it"
            )
        histories[name] = _FieldHistory(points, max_age, spec.get("difference") is True).at
    return histories


def gather_samples(document, name, settings, settings_file, start, end, chosen):  # noqa: DOC503
    """Read a control's history over a period and return its usable steps.

    A step is two consecutive cycles that both ran the loop, no further apart than
    :data:`GAP_TOLERANCE` times the first one's window, with every device's output and every
    chosen input's value known at its start.

    Args:
        document (dict): the control document
        name (str): the control
        settings (dict): the whole parsed settings document
        settings_file (str or None): the settings path
        start (float): unix seconds
        end (float): unix seconds
        chosen (dict): input name -> declaration, from :func:`choose_fields`

    Returns:
        tuple: (Samples in time order, skipped: why each unusable cycle was left out)

    Raises:
        ToolParamError: where the record is not kept, or the history cannot be read as one
        SourceConnectionError: where InfluxDB cannot be reached
    """
    database = record_destination(settings)
    if not database:
        raise ToolParamError(f"no control's history is recorded: set {RECORD_SOURCE}.db in the settings to keep it")
    devices = list(document.get("devices") or {})
    driven = parameter_devices(document.get("devices"))
    handler = ControlRecord(settings_file)
    try:
        cycles, device_series = _record_rows(handler, database, name, _rfc3339(start), _rfc3339(end))
    finally:
        close_session(handler.session)
    if not cycles:
        raise ToolParamError(f"control {name!r} recorded no cycles in the period")
    outputs = _device_outputs(device_series, devices, driven)
    histories = _field_histories(chosen, document, settings, settings_file, start, end)
    samples, skipped, run = [], {"not_acting": 0, "gap": 0, "no_device_point": 0, "inputs": {}}, 0
    previous_end = None
    for first, second in zip(cycles, cycles[1:]):
        step = _step(first, second, outputs, len(devices), histories, skipped)
        if step is None:
            continue
        stamp, reading, following, seconds, device_outputs, values = step
        if previous_end != stamp:
            run += 1
        previous_end = second[0]
        samples.append(Sample(stamp, reading, following, seconds, device_outputs, values, run))
    return samples, skipped


def _step(first, second, outputs, device_count, histories, skipped):
    """Return one step's values from two consecutive cycles, or None and why in ``skipped``.

    Args:
        first (tuple): the earlier cycle, (time, input, state)
        second (tuple): the later one
        outputs (dict): from :func:`_device_outputs`
        device_count (int): how many devices the control has
        histories (dict): input name -> its reader, from :func:`_field_histories`
        skipped (dict): counts of what was left out and why, added to

    Returns:
        tuple or None: (time, reading, following, seconds, outputs, inputs), or None where
        the step cannot be used
    """
    (stamp, reading, state), (after, following, after_state) = first, second
    if state != ACTIVE or after_state != ACTIVE or reading is None or following is None:
        skipped["not_acting"] += 1
        return None
    window = outputs.get(stamp)
    if window is None or len(window[1]) != device_count:
        skipped["no_device_point"] += 1
        return None
    seconds = float(after) - float(stamp)
    if not 0 < seconds <= window[0] * GAP_TOLERANCE:
        skipped["gap"] += 1
        return None
    values = {field: reader(float(stamp)) for field, reader in histories.items()}
    missing = [field for field, value in values.items() if value is None]
    for field in missing:
        skipped["inputs"][field] = skipped["inputs"].get(field, 0) + 1
    if missing:
        return None
    return float(stamp), float(reading), float(following), seconds, dict(window[1]), values


def _describe_skipped(skipped):
    """Return why steps were left out, as a refusal says it, or an empty string for none.

    Args:
        skipped (dict): from :func:`gather_samples`

    Returns:
        str: the reasons, with counts
    """
    reasons = []
    if skipped["not_acting"]:
        reasons.append(f"{skipped['not_acting']} beside a cycle that did not run the loop")
    if skipped["gap"]:
        reasons.append(f"{skipped['gap']} across a missed cycle")
    if skipped["no_device_point"]:
        reasons.append(f"{skipped['no_device_point']} with no device point")
    for name, count in sorted(skipped["inputs"].items()):
        reasons.append(f"{count} with no reading of input {name!r} within its max_age")
    return "; ".join(reasons)


def fit_control_model(name, document, settings, settings_file, start, end, fields=None, extra_inputs=None):  # noqa: DOC503
    """Fit a model of a control's plant from its own recorded history.

    Reads only: no document, setting or device is changed.

    Args:
        name (str): the control
        document (dict): its document
        settings (dict): the whole parsed settings document
        settings_file (str or None): the settings path
        start (float): the period's start, unix seconds
        end (float): its end, unix seconds
        fields (list or None): declared input names to fit against; None for the default,
            see :func:`choose_fields`
        extra_inputs (dict or None): name -> input declaration for fields the document does
            not declare

    Returns:
        dict: what :func:`fit` returns, with the inputs fitted against and the cycles left out

    Raises:
        ToolParamError: where the history cannot support a fit, saying what is missing
        SourceConnectionError: where InfluxDB cannot be reached
        ConfigError: where an input names a disabled or unusable source
    """
    chosen = choose_fields(document, fields, extra_inputs)
    devices = list(document.get("devices") or {})
    _check_term_names(devices, list(chosen))
    samples, skipped = gather_samples(document, name, settings, settings_file, start, end, chosen)
    try:
        result = fit(
            samples,
            devices,
            list(chosen),
            stages=(document.get("output") or {}).get("stages"),
            driven=parameter_devices(document.get("devices")),
        )
    except ToolParamError as exc:
        left_out = _describe_skipped(skipped)
        if not left_out:
            raise
        # Said with the refusal, because "choose a longer period" is the wrong advice where
        # the steps were lost to an input too sparse for its max_age or a run of fail-safes.
        raise ToolParamError(f"{render_external(exc)}; steps left out of the period: {left_out}") from exc
    result["inputs"] = {field: {k: v for k, v in spec.items() if k != "fallback"} for field, spec in chosen.items()}
    result["skipped"] = skipped
    undeclared = sorted(set(extra_inputs or {}))
    if undeclared:
        result["note"] = (
            f"{render_values(undeclared)} is not declared in the control, so a plan cannot read it: "
            f"declare it under inputs with the same name before using its term"
        )
    return result
