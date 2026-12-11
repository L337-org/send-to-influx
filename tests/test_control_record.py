"""Tests for the controls' PID history: where it goes, what a point carries, and that a
failure to write one stays out of the cycle.

What the control loop writes, and when, is tested in ``tests/test_control_process.py``
against the stub InfluxDB. What is here is the record's own contract.
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import dataclasses
import logging

import pytest
import requests

from toinflux.control_record import (
    ACTIVE,
    FAIL_SAFE,
    RECORD_SOURCE,
    ControlRecord,
    log_record_destination,
    record_destination,
    record_settings_errors,
)
from toinflux.controller import StepTerms
from toinflux.exceptions import ConfigError
from toinflux.staging import DeviceWindow
from toinflux.general import _validate_controls_block, known_sources, source_class

V1 = {"url": "http://influx", "user": "u", "password": "p"}
V2 = {"url": "http://influx", "token": "t", "org": "o"}

TERMS = StepTerms(input=16.0, setpoint=18.0, demand=460.0, p=400.0, i=60.0, d=0.0, kp=200.0, ki=0.5, kd=0.0, curve=())


class TestWhereTheRecordGoes:
    def test_v1_takes_db(self):
        assert record_destination({"influx": V1, "controls": {"db": "control_db"}}) == "control_db"

    def test_v1_ignores_a_bucket_as_the_writer_does(self):
        """The same choice the write path makes, or reads and writes would disagree about
        which database the history is in."""
        assert record_destination({"influx": V1, "controls": {"bucket": "b"}}) is None

    def test_v2_takes_bucket_then_db(self):
        assert record_destination({"influx": V2, "controls": {"bucket": "b", "db": "d"}}) == "b"
        assert record_destination({"influx": V2, "controls": {"db": "d"}}) == "d"

    @pytest.mark.parametrize("block", [None, {}, {"enabled": True}, "controls"])
    def test_nothing_configured_is_no_record(self, block):
        assert record_destination({"influx": V1, "controls": block}) is None


class TestTheSettingIsChecked:
    @pytest.mark.parametrize("value", ["", "  ", 7, True, "control\ndb"])
    def test_an_unusable_name_is_an_error_naming_the_setting(self, value):
        (error,) = record_settings_errors({"controls": {"db": value}})
        assert error.startswith("controls.db ")

    def test_a_usable_name_is_not(self):
        assert record_settings_errors({"controls": {"db": "control_db", "bucket": "controls"}}) == []

    def test_it_is_part_of_validating_the_controls_block(self):
        """Where --check-config finds it, rather than at the first cycle's write."""
        assert _validate_controls_block({"controls": {"enabled": True, "bucket": ""}}) != []


class TestItIsNotACollector:
    def test_it_is_not_a_known_source(self):
        """There is nothing to poll. Registered as a collector, `sources: [controls]` would
        pass validation and then fail at its first collection."""
        assert RECORD_SOURCE not in known_sources()
        with pytest.raises(ConfigError):
            source_class(RECORD_SOURCE)


@pytest.fixture
def record(installation):
    """Yield the record for a control named with a space, written through a real session.

    Yields:
        ControlRecord: the writer, closed afterwards
    """
    installation.set_settings("controls", db="control_db")
    writer = ControlRecord(installation.settings_file, instance="back room")
    try:
        yield writer
    finally:
        writer.session.close()


def _written(influx):
    return [body.decode() if isinstance(body, bytes) else body for body in influx.writes]


class TestAPoint:
    def test_an_active_point_carries_every_term(self, record, influx):
        record.write(ACTIVE, TERMS, delivered=750.0, timestamp=1700000000)
        (line,) = _written(influx)
        assert line == (
            "control,control=back\\ room input=16.0,setpoint=18.0,demand=460.0,p=400.0,i=60.0,d=0.0,"
            'kp=200.0,ki=0.5,kd=0.0,delivered=750.0,state="active" 1700000000'
        )

    def test_a_fail_safe_point_carries_its_state_alone(self, record, influx):
        record.write(FAIL_SAFE, timestamp=1700000000)
        assert _written(influx) == ['control,control=back\\ room state="fail_safe" 1700000000']

    def test_every_field_it_writes_is_described_to_readers(self, record, influx):
        """An agent tuning the loop reads the meanings from here; a field written with none
        would reach it as a bare name."""
        plan = {
            "planned": True,
            "rule_setpoint": 8.0,
            "predicted": 8.2,
            "prediction_error": -0.1,
            "model_bias": -0.2,
            "estimate": 8.4,
            "backoff": 0.06,
            "shortfall": 0.4,
            "shortfall_in": 3600.0,
            "plan_cost": 2.5,
            "plan_penalty": 1.5,
        }
        record.write(ACTIVE, TERMS, delivered=750.0, timestamp=1700000000, plan=plan)
        _series, fields, _stamp = _written(influx)[0].rsplit(" ", 2)
        written = {pair.split("=", 1)[0] for pair in fields.split(",")}
        assert written == set(ControlRecord.MCP_FIELD_METADATA)

    def test_a_planned_cycle_writes_no_pid_terms(self, record, influx):
        """The plan decided and the PID was not stepped, so a gain or a term beside the plan's
        level would describe a decision nobody made."""
        planned = dataclasses.replace(TERMS, p=None, i=None, d=None, kp=None, ki=None, kd=None)
        record.write(ACTIVE, planned, delivered=750.0, timestamp=1700000000, plan={"planned": True})
        _series, fields, _stamp = _written(influx)[0].rsplit(" ", 2)
        written = {pair.split("=", 1)[0] for pair in fields.split(",")}
        assert written == {"input", "setpoint", "demand", "delivered", "planned", "state"}


class TestADevicePoint:
    """One per device per cycle, in a measurement of its own, for tuning the ladder."""

    def test_a_switched_device_says_how_long_it_was_on(self, record, influx):
        record.write_devices({"far heater": DeviceWindow(60.0, 23.0, None, 1)}, set(), {}, timestamp=1700000000)
        assert _written(influx) == [
            "control_device,control=back\\ room,device=far\\ heater "
            "seconds=60.0,on_seconds=23.0,changes=1,held=false 1700000000"
        ]

    def test_a_driven_device_carries_its_value_and_its_scale(self, record, influx):
        """The parameter is a tag, so a device moved to another scale is a separate series
        rather than one averaged across both."""
        record.write_devices({"lamp": DeviceWindow(60.0, None, 40.0, 0)}, {"lamp"}, {"lamp": "brightness_pct"})
        (line,) = _written(influx)
        assert line.startswith(
            "control_device,control=back\\ room,device=lamp,parameter=brightness_pct "
            "seconds=60.0,value=40.0,changes=0,held=true "
        )

    def test_a_device_that_cannot_be_a_tag_is_said_once_and_skipped(self, record, influx, caplog):
        """Nothing in the store constrains a device's key, and a newline cannot be written as a
        tag. The other devices are still recorded."""
        windows = {"bad\nname": DeviceWindow(60.0, 0.0, None, 0), "good": DeviceWindow(60.0, 0.0, None, 0)}
        with caplog.at_level(logging.WARNING):
            record.write_devices(windows, set(), {}, timestamp=1700000000)
            record.write_devices(windows, set(), {}, timestamp=1700000060)
        assert [line.rsplit(" ", 2)[0] for line in _written(influx)] == [
            "control_device,control=back\\ room,device=good"
        ] * 2
        warnings = [r for r in caplog.records if "cannot record device" in r.getMessage()]
        assert len(warnings) == 1
        assert "'bad\\nname'" in warnings[0].getMessage()


class TestAFailedWrite:
    def test_it_does_not_raise_and_the_point_waits(self, record, influx, monkeypatch):
        """An unreachable InfluxDB is the writer's: the cycle that recorded the point carries
        on, and the point is sent once InfluxDB is back."""
        from toinflux import writer

        current = writer.current()
        assert current is not None
        monkeypatch.setattr(current._session, "post", _refuse)
        record.write(FAIL_SAFE, timestamp=1700000000)
        assert current.pending()
        monkeypatch.undo()
        current.run_until_idle()
        assert _written(influx) == ['control,control=back\\ room state="fail_safe" 1700000000']


def _refuse(*_args, **_kwargs):
    raise requests.exceptions.ConnectionError("connection refused")


class TestSayingWhereItGoes:
    def test_absent_says_so_and_names_the_settings(self, caplog):
        with caplog.at_level(logging.INFO):
            log_record_destination({"influx": V1, "controls": {"enabled": True}})
        assert "not recording their PID history" in caplog.text
        assert "controls.db" in caplog.text

    def test_present_names_the_database(self, caplog):
        with caplog.at_level(logging.INFO):
            log_record_destination({"influx": V1, "controls": {"db": "control_db"}})
        assert "'control_db'" in caplog.text


class TestThePlanSource:
    """The read-only source the MCP tools read the plans through."""

    def test_it_reads_the_plan_measurement_by_control(self):
        from toinflux.control_record import PLAN_MEASUREMENT, PlanRecord, RECORD_TAG

        assert (PlanRecord.MCP_MEASUREMENT, PlanRecord.MCP_INSTANCE_TAG) == (PLAN_MEASUREMENT, RECORD_TAG)
        assert PlanRecord.MCP_FORECAST is True and PlanRecord.MCP_LIVE_STATE is False

    @staticmethod
    def _described(monkeypatch, keys=(), failure=None):
        """Return the plan source's metadata where InfluxDB holds these field keys, or fails."""
        from types import SimpleNamespace

        from toinflux import mcp_read
        from toinflux.control_record import PlanRecord

        def query(session, influx_settings, db, text):
            if failure is not None:
                raise failure
            assert text == 'SHOW FIELD KEYS FROM "control_plan"'
            return [SimpleNamespace(values=[[key, "string" if key.startswith("from_") else "float"] for key in keys])]

        monkeypatch.setattr(mcp_read, "run_query", query)
        monkeypatch.setattr(mcp_read, "resolve_db", lambda section, influx: "control_db")
        record = PlanRecord.__new__(PlanRecord)
        record.settings, record.source_settings, record.session = {"influx": {}}, {}, requests.Session()
        return record.mcp_field_metadata()

    def test_each_input_field_is_described_by_its_own_key(self, monkeypatch):
        """Resolved as the read tools resolve a field: an exact key first, then the longest
        `_` suffix. An input named `price` must not read as the step's price."""
        from toinflux.mcp_read import metadata_for

        keys = ["reading", "price", "input_outside", "from_outside", "input_price", "from_price"]
        described = self._described(monkeypatch, keys)
        assert "'outside'" in metadata_for(described, "input_outside")["description"]
        assert metadata_for(described, "from_outside")["kind"] == "state"
        assert "'price'" in metadata_for(described, "input_price")["description"]
        assert "plan.cost" in metadata_for(described, "price")["description"]

    def test_inputs_x_and_x_from_are_told_apart(self, monkeypatch):
        described = self._described(monkeypatch, ["input_x", "from_x", "input_x_from", "from_x_from"])
        assert described["input_x_from"]["kind"] == "gauge" and "'x_from'" in described["input_x_from"]["description"]
        assert described["from_x"]["kind"] == "state" and "'x'" in described["from_x"]["description"]

    def test_a_failed_read_leaves_the_fixed_fields_and_raises_nothing(self, monkeypatch):
        from toinflux.control_record import PlanRecord

        described = self._described(monkeypatch, failure=OSError("connection refused"))
        assert described == PlanRecord.MCP_FIELD_METADATA

    def test_the_price_without_a_cost_is_described_as_the_planner_sets_it(self):
        """The description states the value rather than importing the planner for one number,
        so this is what keeps the two in step."""
        from toinflux.control_record import PlanRecord
        from toinflux.lookahead import NO_COST_PRICE

        assert f"{NO_COST_PRICE:g} where the plan has no cost" in PlanRecord.MCP_FIELD_METADATA["price"]["description"]


def _plan_fields(influx):
    """Return each control_plan point's fields, values as written, in the order written.

    Args:
        influx (StubInflux): the database written to

    Returns:
        list: one dict per point
    """
    points = []
    for body in _written(influx):
        for line in body.splitlines():
            if line.startswith("control_plan,"):
                _series, fields, _stamp = line.rsplit(" ", 2)
                points.append(dict(pair.split("=", 1) for pair in fields.split(",")))
    return points


class TestThePlanAsWritten:
    @staticmethod
    def _outlook(names):
        from toinflux.lookahead import Outlook
        from toinflux.plant_model import PlantModel
        from toinflux.planner import Option, Step, make_plan

        model = PlantModel(constant=0.0, self_rate=-1.0, devices={"heater": 10.0}, inputs={})
        options = (Option(0, {"heater": 0.0}, 0.0), Option(1, {"heater": 1.0}, 2.0))
        steps = [Step(1700000100.0 + index * 900.0, 900.0, {}, 5.0, None, 1.0, options) for index in range(3)]
        sources = tuple({name: "fallback" for name in names} for _ in steps)
        values = tuple({name: float(index) for index, name in enumerate(names)} for _ in steps)
        return Outlook(plan=make_plan(model, 4.0, steps), sources=sources, values=values, horizon=1700002800.0)

    def test_the_reading_at_a_step_is_the_one_expected_at_its_start(self, record, influx):
        """The reading predicted at the step's start, which is the previous step's end, so the plan
        lines up with what happened at the same time."""
        outlook = self._outlook([])
        record.write_plan(outlook, [])
        readings = [float(fields["reading"]) for fields in _plan_fields(influx)]
        assert readings == pytest.approx([planned.reading for planned in outlook.plan.steps[:-1]])

    def test_a_step_that_holds_is_not_acting_and_shows_the_rung_left_in_place(self, record, influx):
        from toinflux.planner import Step

        outlook = self._outlook([])
        held = outlook.plan.steps[2]
        steps = outlook.plan.steps[:2] + (
            type(held)(**{**vars(held), "step": Step(**{**vars(held.step), "holds": True})}),
        )
        record.write_plan(type(outlook)(**{**vars(outlook), "plan": type(outlook.plan)(outlook.plan.start, steps)}), [])
        last = _plan_fields(influx)[-1]
        assert last["acting"] == "false"
        assert float(last["rung"]) == float(held.option.rung)

    def test_a_mix_is_written_as_its_fractional_rung(self, record, influx):
        from toinflux.planner import Option

        outlook = self._outlook([])
        steps = list(outlook.plan.steps)
        mixed = Option(0.5, {"heater": 0.5}, 1.0)
        steps[1] = type(steps[1])(**{**vars(steps[1]), "option": mixed})
        record.write_plan(
            type(outlook)(**{**vars(outlook), "plan": type(outlook.plan)(outlook.plan.start, tuple(steps))}), []
        )
        assert float(_plan_fields(influx)[0]["rung"]) == 0.5

    def test_a_cost_on_the_reading_is_recorded_at_the_reading_the_step_starts_from(self, record, influx):
        """Such a step's `price` is a placeholder and its `pricing` the real cost, so recording
        `price` would write 0 for every step."""
        from toinflux.planner import Step

        outlook = self._outlook([])
        steps = tuple(
            type(planned)(
                **{**vars(planned), "step": Step(**{**vars(planned.step), "price": 0.0, "pricing": lambda r: 2.0 * r})}
            )
            for planned in outlook.plan.steps
        )
        record.write_plan(type(outlook)(**{**vars(outlook), "plan": type(outlook.plan)(outlook.plan.start, steps)}), [])
        prices = [float(fields["price"]) for fields in _plan_fields(influx)]
        assert prices == pytest.approx([2.0 * planned.reading for planned in outlook.plan.steps[:-1]])

    def test_each_point_carries_the_limits_its_reading_was_held_to(self, record, influx):
        """A step's limits bind on its end reading, which is the next point's reading, so each point
        carries the limits of the step before it: reading and limit for the same moment."""
        from toinflux.planner import Step

        outlook = self._outlook([])
        steps = tuple(
            type(planned)(**{**vars(planned), "step": Step(**{**vars(planned.step), "lower": float(index)})})
            for index, planned in enumerate(outlook.plan.steps)
        )
        record.write_plan(type(outlook)(**{**vars(outlook), "plan": type(outlook.plan)(outlook.plan.start, steps)}), [])
        lowers = [float(fields["lower"]) for fields in _plan_fields(influx)]
        assert lowers == [float(index) for index in range(len(steps) - 1)]

    def test_the_limits_are_written_as_the_rules_gave_them_not_as_backed_off(self, record, influx):
        """A floor of 5 planned to with a back-off of 0.4 is still recorded as 5: a panel set
        against the reading shows the limit the user wrote, and `backoff` is on the control point."""
        from toinflux.planner import Step

        outlook = self._outlook([])
        steps = tuple(
            type(planned)(
                **{**vars(planned), "step": Step(**{**vars(planned.step), "lower": 5.4, "limits": (5.0, None)})}
            )
            for planned in outlook.plan.steps
        )
        record.write_plan(type(outlook)(**{**vars(outlook), "plan": type(outlook.plan)(outlook.plan.start, steps)}), [])
        assert {float(fields["lower"]) for fields in _plan_fields(influx)} == {5.0}

    def test_inputs_named_x_and_x_from_each_keep_their_own_fields(self, record, influx):
        record.write_plan(self._outlook(["x", "x_from"]), ["x", "x_from"])
        fields = _plan_fields(influx)[0]
        assert (fields["input_x"], fields["input_x_from"]) == ("0.0", "1.0")
        assert fields["from_x"] == fields["from_x_from"] == '"fallback"'
