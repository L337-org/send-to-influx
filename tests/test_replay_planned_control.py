"""Smoke tests for the planned-control replay script.

The script subclasses ``Lookahead`` and reads ``Plan``'s attributes, so a planner change can break
it while every package test stays green; it is run by hand, when a night needs explaining, which
is the worst time to find that out. These run every command, ``fetch`` against a stubbed
InfluxDB, on the closed-loop tests' synthetic plants, and check what each prints and that it reads
a document and records as the control would: not what a plan decides, which
``tests/test_closed_loop.py`` is the authority on.
"""

import base64
import copy
import importlib.util
import io
import json
import re
import urllib.parse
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
    _summary(lines)  # asserts the summary line is there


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
    # Asserts the summary line is there.
    _summary(_simulate(tmp_path, capsys, plant, 15.0, "--input", "outside=5", document=document))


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
            "predicted": 17.4,
            "shortfall": 0.25,
            "shortfall_in": 300.0,
            "plan_cost": 2.5,
        }
        for i in range(3)
    ]
    # A record from before 7.2, which wrote none of the plan's expectations: its setpoint was 7.1's
    # target, not the reading the plan intended, so it is not shown as one.
    rows.append({"time": START_SECONDS + 180, "planned": True, "input": 17.0, "estimate": 17.0, "setpoint": 18.0})
    replay.main(["plans", _document_file(tmp_path, plant), _records_file(tmp_path, rows), "--input", "outside=5"])
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 4
    assert lines[0].startswith("23:00 recorded: level 1 intends 17.40 shortfall 0.250 in 5m cost 2 | replayed: rung ")
    assert re.search(r"\| replayed: rung \S+ intends \d+\.\d\d shortfall \d+\.\d{3} in (\d+m|-) cost \d+", lines[0])
    assert "recorded: level 0 intends - shortfall - in - cost - |" in lines[3]


def test_plans_shows_the_penalty_only_for_a_plan_that_has_one(tmp_path, capsys):
    plant = small_room(floor=18.0)
    plant.document["plan"]["penalty"] = f"max(18 - {plant.document['controls']}, 0) * 5"
    rows = [{"time": START_SECONDS, "planned": True, "input": 17.0, "estimate": 17.0, "plan_penalty": 1.5}]
    replay.main(["plans", _document_file(tmp_path, plant), _records_file(tmp_path, rows), "--input", "outside=5"])
    line = capsys.readouterr().out.strip().splitlines()[0]
    assert re.search(r"cost - penalty 2 \| replayed: .* cost \d+ penalty \d+  \(estimate", line)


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
    assert str(refused.value) == (
        "no value from what fetch saved, asked at 23:00: 'price' for 23:00; save a longer range, or give each one "
        "with --input name=value"
    )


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
        return None


def _fetch(
    tmp_path,
    *bodies,
    extra=(),
    where=("--url", "http://influx.invalid:8086", "--database", "db"),
    typed="user:secret",
    control="room",
    span=("2026-12-06T23:00:00Z", "2026-12-07T07:00:00Z"),
):
    """Run fetch against stubbed answers, with no settings file unless ``extra`` names one.

    Returns:
        tuple: the output path, the stubbed urlopen, and the stubbed prompt
    """
    output = tmp_path / "night.json"
    argv = ["fetch", *where, "--control", control]
    argv += ["--from", span[0], "--to", span[1], "--output", str(output), *extra]
    with (
        # Never the developer's own settings.yaml in the project root.
        patch.object(replay, "DEFAULT_SETTINGS", str(tmp_path / "absent.yaml")),
        patch.object(replay.getpass, "getpass", return_value=typed) as prompted,
        patch.object(replay.urllib.request, "urlopen", side_effect=[_Answer(body) for body in bodies]) as opened,
    ):
        replay.main(argv)
    return output, opened, prompted


def test_fetch_saves_the_answer_and_sends_the_credential_in_a_header(tmp_path, capsys):
    body = json.dumps({"results": [{"statement_id": 0, "series": []}]}).encode()
    output, opened, _ = _fetch(tmp_path, body)
    assert json.loads(output.read_text()) == json.loads(body)
    request = opened.call_args.args[0]
    assert "secret" not in request.full_url
    assert request.get_header("Authorization").startswith("Basic ")
    assert "control%3D%27room%27" in request.full_url


def _asked(opened, index=0):
    """The InfluxQL a stubbed urlopen was sent.

    Returns:
        str: the decoded ``q`` parameter
    """
    query = urllib.parse.urlsplit(opened.call_args_list[index].args[0].full_url).query
    return urllib.parse.parse_qs(query)["q"][0]


EMPTY = json.dumps({"results": [{"statement_id": 0, "series": []}]}).encode()


def test_fetch_quotes_a_control_name_ending_in_a_backslash(tmp_path):
    # Escaping the quote alone turns `room\` into `'room\\'`, where the backslash escapes the
    # escape and the quote closes the literal early.
    _, opened, _ = _fetch(tmp_path, EMPTY, control="room\\")
    assert _asked(opened).startswith("SELECT * FROM control WHERE control='room\\\\' AND time >= ")


def test_fetch_quotes_the_times_it_is_given(tmp_path):
    span = ("2026-12-06T23:00:00Z' OR 1=1 --", "2026-12-07T07:00:00Z")
    _, opened, _ = _fetch(tmp_path, EMPTY, span=span)
    assert "time >= '2026-12-06T23:00:00Z\\' OR 1=1 --' AND time <= '2026-12-07T07:00:00Z'" in _asked(opened)


def test_a_measurement_is_quoted_as_an_identifier():
    query = replay._range_query('we"ird', "2026-12-06T23:00:00Z", "2026-12-07T07:00:00Z")
    assert query.startswith('SELECT * FROM "we\\"ird" WHERE ')


def test_a_query_refuses_a_url_that_is_not_http_whoever_calls_it():
    with patch.object(replay.urllib.request, "urlopen") as opened, pytest.raises(SystemExit) as refused:
        replay._query("file:///etc/passwd", "db", "user:secret", "SELECT 1", "a test")
    assert str(refused.value) == "querying 'file:///etc/passwd' database 'db' for a test: the URL is not http or https"
    opened.assert_not_called()


@pytest.mark.parametrize(
    "where, said",
    [
        (("--url", "file:///etc/passwd", "--database", "db"), "give --url as http:// or https://"),
        ((), "set influx.url in "),
    ],
    ids=["from the command line", "from the settings file"],
)
def test_fetch_refuses_a_url_that_is_not_http_before_asking_for_anything(tmp_path, where, said):
    extra = ()
    if not where:
        settings = _settings_file(tmp_path, {**INFLUX, "url": "file:///etc/passwd"}, controls={"db": "db"})
        extra = ("--settings", settings)
    with (
        patch.object(replay, "DEFAULT_SETTINGS", str(tmp_path / "absent.yaml")),
        patch.object(replay.getpass, "getpass") as prompted,
        patch.object(replay.urllib.request, "urlopen") as opened,
        pytest.raises(SystemExit) as refused,
    ):
        replay.main(["fetch", *where, "--control", "room", "--from", "a", "--to", "b", "--output", "x", *extra])
    message = str(refused.value)
    assert message.startswith("fetch: InfluxDB's URL 'file:///etc/passwd' is not http or https; ")
    assert said in message
    prompted.assert_not_called()
    opened.assert_not_called()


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


HOUR_SECONDS = 3600.0


def _answer(measurement, rows):
    columns = sorted({key for row in rows for key in row})
    values = [[row.get(column) for column in columns] for row in rows]
    return {"results": [{"statement_id": 0, "series": [{"name": measurement, "columns": columns, "values": values}]}]}


def test_fetch_with_the_document_saves_each_sources_readings_and_forecasts(tmp_path):
    plant = small_room(floor=18.0)
    control = json.dumps(_answer("control", [{"time": START_SECONDS, "input": 17.0}])).encode()
    weather = _answer("weather", [{"time": START_SECONDS, "temperature_2m": 4.0}])
    forecasts = _answer("weather_forecast", [{"time": START_SECONDS, "temperature_2m_forecast_4h": 3.0}])
    bodies = (control, json.dumps(weather).encode(), json.dumps(forecasts).encode())
    extra = ["--document", _document_file(tmp_path, plant), "--source-database", "openmeteo=weather_db"]
    output, opened, _ = _fetch(tmp_path, *bodies, extra=extra)
    saved = json.loads(output.read_text())
    assert saved["inputs"] == {"live": {"openmeteo": weather}, "forecast": {"openmeteo": forecasts}}
    asked = [call.args[0].full_url for call in opened.call_args_list]
    assert "FROM+%22weather%22" in asked[1] and "FROM+%22weather_forecast%22" in asked[2]
    # The control's records from its own database, each source's from the source's.
    assert "db=db&" in asked[0] and all("db=weather_db&" in url for url in asked[1:])
    # From three hours before the night, and forecasts to the plan's hour-long horizon past its
    # last cycle, and a slot more.
    assert "2026-12-06T20%3A00%3A00Z" in asked[1] and "2026-12-07T08%3A30%3A00Z" in asked[2]


def test_fetch_reads_forecasts_as_far_as_a_look_ahead_reads_past_the_horizon(tmp_path):
    document = copy.deepcopy(small_room(floor=18.0).document)
    document["inputs"]["outside"]["field"] = "temperature_2m_forecast_24h"
    extra = ["--document", _document_file(tmp_path, None, document), "--source-database", "openmeteo=weather_db"]
    _, opened, _ = _fetch(tmp_path, *_night_bodies(), extra=extra)
    # 07:00, the one-hour horizon, 24 hours of look-ahead, and a slot.
    assert "2026-12-08T08%3A30%3A00Z" in opened.call_args_list[2].args[0].full_url


def test_fetch_with_the_document_refuses_a_source_with_no_database_named(tmp_path):
    control = json.dumps(_answer("control", [{"time": START_SECONDS, "input": 17.0}])).encode()
    with pytest.raises(SystemExit) as refused:
        _fetch(tmp_path, control, extra=["--document", _document_file(tmp_path, small_room(floor=18.0))])
    assert "no database found for 'openmeteo' in no settings file" in str(refused.value)
    assert "--source-database" in str(refused.value)
    assert not (tmp_path / "night.json").exists()


def test_fetch_says_when_a_source_has_nothing_saved(tmp_path, capsys):
    control = json.dumps(_answer("control", [{"time": START_SECONDS, "input": 17.0}])).encode()
    empty = json.dumps({"results": [{"statement_id": 0}]}).encode()
    extra = ["--document", _document_file(tmp_path, small_room(floor=18.0)), "--source-database", "openmeteo=pid_db"]
    _fetch(tmp_path, control, empty, empty, extra=extra)
    said = capsys.readouterr().err
    assert "no readings found for 'openmeteo' in 'weather' of database 'pid_db'" in said
    assert "no forecasts found for 'openmeteo' in 'weather_forecast'" in said


def _settings_file(tmp_path, influx, **sections):
    path = tmp_path / "settings.yaml"
    path.write_text(json.dumps({"influx": influx, **sections}))  # JSON is YAML
    return str(path)


INFLUX = {"url": "http://influx.example:8086", "user": "reader", "password": "s3cret"}


def _night_bodies():
    control = json.dumps(_answer("control", [{"time": START_SECONDS, "input": 17.0}])).encode()
    weather = json.dumps(_answer("weather", [{"time": START_SECONDS, "temperature_2m": 4.0}])).encode()
    forecasts = json.dumps(_answer("weather_forecast", [{"time": START_SECONDS, "temperature_2m_forecast_4h": 3.0}]))
    return control, weather, forecasts.encode()


def test_fetch_takes_the_server_databases_and_credential_from_the_settings_file(tmp_path):
    settings = _settings_file(tmp_path, INFLUX, controls={"db": "pid_db"}, openmeteo={"db": "weather_db"})
    document = _document_file(tmp_path, small_room(floor=18.0))
    _, opened, prompted = _fetch(
        tmp_path, *_night_bodies(), where=(), extra=["--settings", settings, "--document", document]
    )
    prompted.assert_not_called()
    asked = [call.args[0] for call in opened.call_args_list]
    assert all(request.full_url.startswith("http://influx.example:8086/query?") for request in asked)
    assert "db=pid_db&" in asked[0].full_url and all("db=weather_db&" in r.full_url for r in asked[1:])
    sent = base64.b64decode(asked[0].get_header("Authorization").split()[1]).decode()
    assert sent == "reader:s3cret"


def test_the_command_line_wins_over_the_settings_file(tmp_path):
    settings = _settings_file(tmp_path, INFLUX, controls={"db": "pid_db"}, openmeteo={"db": "weather_db"})
    document = _document_file(tmp_path, small_room(floor=18.0))
    extra = ["--settings", settings, "--document", document, "--source-database", "openmeteo=other_db"]
    _, opened, _ = _fetch(
        tmp_path, *_night_bodies(), where=("--url", "http://elsewhere:8086", "--database", "mine"), extra=extra
    )
    asked = [call.args[0].full_url for call in opened.call_args_list]
    assert asked[0].startswith("http://elsewhere:8086/query?") and "db=mine&" in asked[0]
    assert all("db=other_db&" in url for url in asked[1:])


@pytest.mark.parametrize(
    "password",
    [
        "your_influx_password",
        "<stored in systemd-creds - run 'send-to-influx-set-credential influx-password' to modify>",
        "",
    ],
    ids=["the example's", "systemd-creds'", "empty"],
)
def test_a_password_the_file_does_not_hold_is_asked_for_with_the_user_filled_in(tmp_path, password):
    settings = _settings_file(tmp_path, {**INFLUX, "password": password}, controls={"db": "pid_db"})
    _, opened, prompted = _fetch(tmp_path, _night_bodies()[0], where=(), extra=["--settings", settings], typed="typed")
    assert prompted.call_args.args[0] == "InfluxDB password for 'reader': "
    sent = base64.b64decode(opened.call_args.args[0].get_header("Authorization").split()[1]).decode()
    assert sent == "reader:typed"


def test_a_settings_file_for_influxdb_2_is_refused(tmp_path):
    settings = _settings_file(tmp_path, {**INFLUX, "token": "abc"}, controls={"bucket": "pid"})
    with pytest.raises(SystemExit) as refused:
        _fetch(tmp_path, where=(), extra=["--settings", settings])
    assert "sets influx.token" in str(refused.value) and "1.x" in str(refused.value)
    assert "abc" not in str(refused.value)


def test_what_neither_the_file_nor_the_command_line_says_is_refused_naming_both(tmp_path):
    settings = _settings_file(tmp_path, INFLUX)
    with pytest.raises(SystemExit) as refused:
        _fetch(tmp_path, where=(), extra=["--settings", settings])
    message = str(refused.value)
    assert "the control records' database is not known" in message
    assert "sets no controls.db" in message and "--database" in message


def test_without_a_settings_file_everything_comes_from_the_command_line(tmp_path):
    with pytest.raises(SystemExit) as refused:
        _fetch(tmp_path, where=("--database", "db"))
    assert str(refused.value) == "fetch: InfluxDB's URL is not known: no settings file was read; give --url"


def test_a_settings_file_named_but_missing_is_an_error(tmp_path):
    with pytest.raises(SystemExit) as refused:
        _fetch(tmp_path, where=(), extra=["--settings", str(tmp_path / "nowhere.yaml")])
    assert "reading the settings file" in str(refused.value) and "nowhere.yaml" in str(refused.value)


def _saved_night(tmp_path, rows, stored, readings):
    """Write records with the readings and forecasts fetch --document saves beside them."""
    path = Path(_records_file(tmp_path, rows))
    loaded = json.loads(path.read_text())
    forecast_rows = {}
    for lead, points in stored.items():
        for stamp, value in points:
            forecast_rows.setdefault(stamp, {"time": stamp})[f"temperature_2m_forecast_{lead}h"] = value
    loaded["inputs"] = {
        "live": {"openmeteo": _answer("weather", [{"time": t, "temperature_2m": v} for t, v in readings])},
        "forecast": {
            "openmeteo": _answer("weather_forecast", sorted(forecast_rows.values(), key=lambda row: row["time"]))
        },
    }
    path.write_text(json.dumps(loaded))
    return str(path)


def test_a_replay_reads_saved_inputs_as_they_stood_at_each_cycle(tmp_path, capsys):
    from tests.test_lookup import NOW, _stored

    plant = small_room(floor=18.0)
    rows = [{"time": NOW, "planned": True, "input": 17.0, "estimate": 17.0, "delivered": 0.0}]
    # A reading three hours old, past an hour's max_age: the forecast for now stands in.
    document = copy.deepcopy(plant.document)
    document["inputs"]["outside"]["max_age"] = 3600
    records = _saved_night(tmp_path, rows, _stored(), [(NOW - 3 * HOUR_SECONDS, 7.0)])
    found = replay._stored_inputs(json.loads(Path(records).read_text()), document)
    one = replay.Replay(document, {}, stored=found)
    assert one.values_at(NOW)["outside"] == 4000.0
    # Asked at 06:00 for noon, only the 8-hour lead had written that slot.
    assert one.values_at(NOW, now=NOW - 6 * HOUR_SECONDS)["outside"] == 8000.0
    # A young enough reading is used as it is.
    fresh = replay.Replay(document, {}, stored={**found, "outside": (0, [(NOW - 60, 7.0)], found["outside"][2])})
    assert fresh.values_at(NOW)["outside"] == 7.0
    # No --input needed: plans reads outside from what was saved.
    replay.main(["plans", _document_file(tmp_path, plant, document), records])
    assert capsys.readouterr().out.startswith("12:00 recorded:")


def _difference_room(stored_series=None):
    """A Replay whose outside input is a difference with a fallback, and two saved readings."""
    from tests.test_lookup import NOW

    document = copy.deepcopy(small_room(floor=18.0).document)
    document["inputs"]["outside"].update({"difference": True, "fallback": 5.0, "max_age": 600})
    readings = [(NOW - 120, 99.0), (NOW - 60, 100.0)]
    return replay.Replay(document, {}, stored={"outside": (0, readings, stored_series or {})}), NOW


def test_a_difference_input_replays_its_change_now_and_its_fallback_later():
    one, now = _difference_room()
    assert one.values_at(now)["outside"] == 1.0
    assert one.values_at(now + HOUR_SECONDS, now=now)["outside"] == 5.0


def test_a_difference_input_too_old_now_takes_its_fallback():
    one, now = _difference_room()
    assert one.values_at(now + 3600, now=now + 3600)["outside"] == 5.0


def test_a_difference_input_whose_field_is_forecast_must_be_given():
    one, now = _difference_room({4: [(now_slot, 1.0) for now_slot in (0.0, 1800.0)]})
    with pytest.raises(SystemExit) as refused:
        one.values_at(now + HOUR_SECONDS, now=now)
    assert "--input outside=value" in str(refused.value)


def test_an_input_with_nothing_saved_for_a_step_takes_its_fallback():
    from tests.test_lookup import NOW

    plant = small_room(floor=18.0)  # outside has fallback 5.0
    one = replay.Replay(plant.document, {}, stored={"outside": (0, [(NOW - 60, 7.0)], {})})
    assert one.values_at(NOW)["outside"] == 7.0
    assert one.values_at(NOW + HOUR_SECONDS, now=NOW)["outside"] == 5.0


def test_the_same_field_at_the_same_moment_is_the_same_value_live_in_a_plan_and_in_a_replay(monkeypatch):
    import contextlib

    from tests.test_lookup import NOW, _stored
    from toinflux import control_process
    from toinflux.lookahead import Lookahead
    from toinflux.lookup import value_at

    plant = small_room(floor=18.0)
    series = _stored()
    planning = Lookahead(plant.document)
    replaying = replay.Replay(plant.document, {}, stored={"outside": (0, [], series)})
    for hours in (0.0, 1.0, 4.0, 4.5, 6.0, 8.5, 20.0):
        moment = NOW + hours * HOUR_SECONDS
        expected = value_at(moment, NOW, forecasts=series).value
        planned, _ = planning._future_bindings(moment, {"outside": (0, series)}, NOW)
        assert planned["outside"] == expected, hours
        assert replaying.values_at(moment, now=NOW)["outside"] == expected, hours

    # Live, for now: a reading too old to act on gives way to the same forecast.
    @contextlib.contextmanager
    def handler(*args, **kwargs):
        yield None

    monkeypatch.setattr(control_process, "source_handler", handler)
    monkeypatch.setattr(control_process, "input_forecasts", lambda *args, **kwargs: (0, series))
    stale = type("Reading", (), {"timestamp": NOW - 7200, "value": 1.0})()
    spec = plant.document["inputs"]["outside"]
    live = control_process._forecast_for_now("outside", spec, {}, None, None, NOW, stale, 600)
    assert live is not None
    assert live.value == value_at(NOW, NOW, forecasts=series).value
