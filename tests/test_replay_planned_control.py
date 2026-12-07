"""Smoke tests for the planned-control replay script.

The script subclasses ``Lookahead`` and reads ``Plan``'s attributes, so a planner change can break
it while every package test stays green; it is run by hand, when a night needs explaining, which
is the worst time to find that out. These run each command once on the closed-loop tests'
synthetic plants and check what it prints, not what it decides: ``tests/test_closed_loop.py`` is
the authority on what a control does.
"""

import importlib.util
import json
import re
from pathlib import Path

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


def _document_file(tmp_path, plant):
    path = tmp_path / "document.json"
    path.write_text(json.dumps({"name": plant.document["name"], "document": plant.document}))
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


@pytest.mark.parametrize(
    "plant, start, inputs, heats",
    [(small_room(floor=18.0), 15.0, ["--input", "outside=5"], True), (cold_store(ceiling=4.0), 6.0, [], True)],
    ids=["small room below its floor", "cold store above its ceiling"],
)
def test_simulate_runs_and_acts_on_a_reading_outside_the_limits(tmp_path, capsys, plant, start, inputs, heats):
    argv = ["simulate", _document_file(tmp_path, plant), "--start", START, "--hours", "1"]
    replay.main(argv + ["--start-reading", str(start), "--trace"] + inputs)
    out = capsys.readouterr().out
    assert re.search(r"^\d\d:\d\d reading .* intends \d+\.\d\d$", out, re.MULTILINE), out
    summary = out.strip().splitlines()[-1]
    used = re.search(r"rungs used \[(.*)\]", summary)
    assert used is not None, summary
    assert ("1.0" in used.group(1)) is heats, summary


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
