"""Smoke tests for the planned-control replay script.

The script subclasses ``Lookahead`` and reads ``Plan``'s attributes, so a planner change can break
it while every package test stays green; it is run by hand, when a night needs explaining, which
is the worst time to find that out. These run every command, ``fetch`` against a stubbed
InfluxDB, on the closed-loop tests' synthetic plants, and check what each prints and that it reads
a document and records as the control would: not what a plan decides, which
``tests/test_closed_loop.py`` is the authority on.
"""

import copy
import importlib.util
import io
import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.test_closed_loop import cold_store, small_room


def _load_replay():
    """Import the replay script by path: its filename is hyphenated and it is not a package module."""
    path = Path(__file__).resolve().parent.parent / "scripts" / "replay-planned-control.py"
    spec = importlib.util.spec_from_file_location("replay_planned_control", path)
    assert spec is not None and spec.loader is not None, path
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


replay = _load_replay()

START = "2026-12-06T23:00:00Z"
#: 2026-12-06T23:00:00Z, as the records hold it.
START_SECONDS = 1796598000


def _document_file(tmp_path, plant, document=None):
    document = plant.document if document is None else document
    path = tmp_path / "document.json"
    path.write_text(json.dumps({"name": document["name"], "document": document}))
    return str(path)


def _records_file(tmp_path, rows):
    """Write records in the shape fetch saves: InfluxDB's v1 query answer."""
    columns = sorted({key for row in rows for key in row})
    answer = {
        "results": [{"series": [{"columns": columns, "values": [[row.get(c) for c in columns] for row in rows]}]}]
    }
    path = tmp_path / "records.json"
    path.write_text(json.dumps(answer))
    return str(path)


def _simulate(tmp_path, capsys, plant, start, *extra, document=None):
    argv = ["simulate", _document_file(tmp_path, plant, document), "--start", START, "--hours", "1"]
    replay.main(argv + ["--start-reading", str(start)] + list(extra))
    return capsys.readouterr().out.strip().splitlines()


def _summary(lines):
    found = re.match(r"room (\S+)-(\S+)  switches \d+  energy (\S+) .* rungs used \[(.*)\]$", lines[-1])
    assert found is not None, lines[-1]
    return float(found.group(1)), float(found.group(2)), float(found.group(3)), found.group(4)


@pytest.mark.parametrize(
    "plant, start, inputs",
    [(small_room(floor=18.0), 15.0, ["--input", "outside=5"]), (cold_store(ceiling=4.0), 6.0, [])],
    ids=["small room below its floor", "cold store above its ceiling"],
)
def test_simulate_runs_the_device_on_a_reading_outside_the_limits(tmp_path, capsys, plant, start, inputs):
    lines = _simulate(tmp_path, capsys, plant, start, "--trace", *inputs)
    assert re.match(r"\d\d:\d\d reading .* rung \S+ intends \d+\.\d\d$", lines[0]), lines[0]
    _, _, energy, used = _summary(lines)
    assert "'1'" in used and energy > 0, lines[-1]


def test_simulate_runs_with_every_option(tmp_path, capsys):
    lines = _simulate(
        tmp_path,
        capsys,
        small_room(floor=18.0),
        15.0,
        "--input",
        "outside=5",
        "--no-bias",
        "--noise",
        "0.05",
        "--limits-only-while-acting",
        "--delay",
        "2",
        "--sensor-sd",
        "0.1",
        "--offset",
        "-1",
    )
    assert _summary(lines)


def test_simulate_steps_the_room_on_a_cycle_shorter_than_a_minute(tmp_path, capsys):
    plant = small_room(floor=18.0)
    document = copy.deepcopy(plant.document)
    document["output"]["cycle_seconds"] = 30
    lowest, highest, _, _ = _summary(
        _simulate(tmp_path, capsys, plant, 15.0, "--input", "outside=5", document=document)
    )
    assert highest > 16.0, (lowest, highest)


def test_simulate_runs_the_state_the_devices_are_left_in(tmp_path, capsys):
    # Outside its period, which leaves the fan on: the room warms with no rung chosen.
    plant = small_room(floor=18.0)
    document = copy.deepcopy(plant.document)
    document["acting"] = {
        "period": {"from": "08:00", "to": "09:00", "end_state": "energised"},
        "safe_state": "energised",
    }
    lowest, highest, energy, used = _summary(
        _simulate(tmp_path, capsys, plant, 15.0, "--input", "outside=5", document=document)
    )
    assert used == "'left'" and highest > 16.0 and energy > 0, (lowest, highest, energy, used)


def test_a_document_in_the_7_0_layout_is_read_as_the_control_reads_it(tmp_path, capsys):
    plant = small_room(floor=18.0)
    document = copy.deepcopy(plant.document)
    model = document.pop("model")
    document["pid"]["input"] = document.pop("controls")
    document["parameters"].update(
        {"model_constant": model["constant"], "model_self": model["self"]},
        **{f"model_device_{name}": value for name, value in model["devices"].items()},
        **{f"model_input_{name}": value for name, value in model["inputs"].items()},
    )
    assert _summary(_simulate(tmp_path, capsys, plant, 15.0, "--input", "outside=5", document=document))


def test_limits_are_dropped_where_the_devices_are_left_unchanged(tmp_path):
    plant = small_room(floor=18.0)
    document = copy.deepcopy(plant.document)
    document["acting"] = {
        "period": {"from": "08:00", "to": "09:00", "end_state": "leave_unchanged"},
        "safe_state": "unenergised",
    }
    kept = replay.Replay(document, {"outside": 5.0})
    dropped = replay.Replay(document, {"outside": 5.0}, limits_only_while_acting=True)
    now = replay._unix(START)
    assert kept._step(now, 300, kept.values_at(now)).lower == 18.0
    step = dropped._step(now, 300, dropped.values_at(now))
    assert step.holds and step.lower is None


def test_plans_shows_what_was_recorded_beside_what_the_replay_decides(tmp_path, capsys):
    plant = small_room(floor=18.0)
    rows = [
        {
            "time": START_SECONDS + i * 60,
            "planned": True,
            "input": 17.0,
            "estimate": 17.0,
            "delivered": 1.0,
            "model_bias": 0.0,
            "setpoint": 17.4,
            "shortfall": 0.25,
            "shortfall_in": 300.0,
            "plan_cost": 2.5,
        }
        for i in range(3)
    ]
    # A record from before 7.2, which wrote none of the plan's expectations.
    rows.append({"time": START_SECONDS + 180, "planned": True, "input": 17.0, "estimate": 17.0, "setpoint": 18.0})
    replay.main(["plans", _document_file(tmp_path, plant), _records_file(tmp_path, rows), "--input", "outside=5"])
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 4
    assert lines[0].startswith("23:00 recorded: level 1 intends 17.40 shortfall 0.250 in 5m cost 2 | replayed: rung ")
    assert re.search(r"\| replayed: rung \S+ intends \d+\.\d\d shortfall \d+\.\d{3} in (\d+m|-) cost \d+", lines[0])
    assert "recorded: level 0 intends 18.00 shortfall - in - cost - |" in lines[3]


def test_plans_at_a_time_lists_every_step(tmp_path, capsys):
    plant = small_room(floor=18.0)
    rows = [{"time": START_SECONDS, "planned": True, "input": 17.0, "estimate": 17.0, "delivered": 1.0}]
    replay.main(
        [
            "plans",
            _document_file(tmp_path, plant),
            _records_file(tmp_path, rows),
            "--input",
            "outside=5",
            "--at",
            "23:00",
        ]
    )
    lines = capsys.readouterr().out.strip().splitlines()
    # One line for the cycle, then one per step: one-cycle steps up to the first step boundary a
    # whole step away, then five-minute steps, together covering the hour's horizon.
    steps = [re.match(r"\s+\d\d:\d\d\s+(\d+) min  rung ", line) for line in lines[1:]]
    assert all(steps), lines
    minutes = [int(step.group(1)) for step in steps if step]
    lead = minutes.index(5)
    assert set(minutes[:lead]) == {1} and set(minutes[lead:]) == {5} and sum(minutes) >= 60, minutes


def test_a_recorded_mix_is_replayed_as_the_mix_that_delivers_it():
    plant = small_room(floor=18.0)
    one = replay.Replay(plant.document, {"outside": 5.0})
    assert one.rung_of_level(0.6) == pytest.approx(0.6)
    assert one.outputs(0.6) == {"fan": pytest.approx(0.6)}
    assert one.states_of_level(0.6) == {"fan": True}
    assert one.states_of_level(0.0) == {"fan": False}


def _estimator(tmp_path, capsys, rows, *extra, plant=None):
    plant = small_room(floor=18.0) if plant is None else plant
    replay.main(["estimator", _document_file(tmp_path, plant), _records_file(tmp_path, rows), *extra])
    return capsys.readouterr().out.strip().splitlines()


def _bias_column(lines):
    # time, reading, estimate recorded and replayed, bias recorded and replayed, level
    return [float(line.split()[5]) for line in lines if re.match(r"\d\d:\d\d ", line)]


def test_estimator_replays_every_cycle_from_the_recorded_bias_and_not_across_a_gap(tmp_path, capsys):
    rows = [
        {"time": START_SECONDS, "input": 17.0, "estimate": 17.0, "model_bias": 0.5, "delivered": 0.0, "planned": True},
        # A cycle the PID decided: replayed, because the control filters and learns from it too.
        {"time": START_SECONDS + 60, "input": 16.0, "delivered": 0.0},
        {"time": START_SECONDS + 120, "input": 15.0, "estimate": 15.1, "delivered": 0.5, "planned": True},
        # Ten minutes later: a restart, which the control does not learn across.
        {"time": START_SECONDS + 720, "input": 10.0, "estimate": 10.0, "delivered": 0.0, "planned": True},
    ]
    lines = _estimator(tmp_path, capsys, rows, "--input", "outside=5")
    biases = _bias_column(lines)
    assert len(biases) == 4
    assert biases[0] == pytest.approx(0.5)
    assert biases[1] != pytest.approx(biases[0])
    assert biases[3] == pytest.approx(biases[2])
    # The PID cycle recorded no estimate, shown as such rather than as 0.
    (row,) = [line for line in lines if line.startswith("23:01 ")]
    assert re.match(r"23:01\s+16\.00\s+-\s", row), row


def test_estimator_asks_only_for_the_inputs_the_model_reads(tmp_path, capsys):
    plant = small_room(floor=18.0)
    document = copy.deepcopy(plant.document)
    document["inputs"]["price"] = {"source": "octopus", "field": "price", "max_age": 3600}
    document["plan"]["cost"] = "price"
    rows = [{"time": START_SECONDS, "input": 17.0, "estimate": 17.0, "delivered": 0.0, "planned": True}]
    path = _document_file(tmp_path, plant, document)
    replay.main(["estimator", path, _records_file(tmp_path, rows), "--input", "outside=5"])
    assert _bias_column(capsys.readouterr().out.strip().splitlines())
    with pytest.raises(SystemExit) as refused:
        replay.main(["plans", path, _records_file(tmp_path, rows), "--input", "outside=5"])
    assert str(refused.value) == "['price'] have no value: give each one with --input name=value"


def test_plans_skips_a_planned_cycle_with_no_estimate_and_says_so(tmp_path, capsys):
    rows = [
        {"time": START_SECONDS, "input": 17.0, "planned": True, "delivered": 0.0},
        {"time": START_SECONDS + 60, "input": 17.0, "estimate": 17.0, "planned": True, "delivered": 0.0},
    ]
    path = _document_file(tmp_path, small_room(floor=18.0))
    replay.main(["plans", path, _records_file(tmp_path, rows), "--input", "outside=5"])
    captured = capsys.readouterr()
    assert captured.err.strip() == "skipped 1 planned cycles that recorded no estimate to plan from"
    assert len(captured.out.strip().splitlines()) == 1
    with pytest.raises(SystemExit) as refused:
        replay.main(["plans", path, _records_file(tmp_path, rows[:1]), "--input", "outside=5"])
    assert "holds no planned cycles that recorded an estimate" in str(refused.value)


class _Answer(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _fetch(tmp_path, body):
    output = tmp_path / "night.json"
    argv = ["fetch", "--url", "http://influx.invalid:8086", "--database", "db", "--control", "room"]
    argv += ["--from", "2026-12-06T23:00:00Z", "--to", "2026-12-07T07:00:00Z", "--output", str(output)]
    with (
        patch.object(replay.getpass, "getpass", return_value="user:secret"),
        patch.object(replay.urllib.request, "urlopen", return_value=_Answer(body)) as opened,
    ):
        replay.main(argv)
    return output, opened


def test_fetch_saves_the_answer_and_sends_the_credential_in_a_header(tmp_path, capsys):
    body = json.dumps({"results": [{"statement_id": 0, "series": []}]}).encode()
    output, opened = _fetch(tmp_path, body)
    assert output.read_bytes() == body
    request = opened.call_args.args[0]
    assert "secret" not in request.full_url
    assert request.get_header("Authorization").startswith("Basic ")
    assert "control%3D%27room%27" in request.full_url


@pytest.mark.parametrize(
    "body, said",
    [
        (b'{"results": [{"statement_id": 0, "error": "database not found: db"}]}', "'database not found: db'"),
        (b'{"error": "authorization failed"}', "'authorization failed'"),
        (b"<html>proxy error</html>", "is not JSON"),
    ],
    ids=["a query error", "a request error", "not JSON"],
)
def test_fetch_refuses_an_answer_that_is_an_error_and_says_what_it_was(tmp_path, body, said):
    with pytest.raises(SystemExit) as refused:
        _fetch(tmp_path, body)
    message = str(refused.value)
    assert message.startswith("querying 'http://influx.invalid:8086' database 'db' for control 'room'")
    assert said in message
    assert not (tmp_path / "night.json").exists()
