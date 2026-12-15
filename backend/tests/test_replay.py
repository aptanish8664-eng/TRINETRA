"""Mission replay (Feature 2): the flight recorder stores flown positions at 1 Hz in batches and records threat-level changes without Mission Control
being open; the replay API assembles one flight from stored data only and labels planned data as planned. Simulation only."""
from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import flight_recorder, operator_control, research_routes
from app.replay_routes import split_flights
from app.persistence.database import add_audit_event, add_flight_track_samples, flight_track_samples
from test_handover_jobs import two_flying  # noqa: F401  (fixture)
from test_mission_execution_api import sim  # noqa: F401
from test_mission_workflow_e2e import flight  # noqa: F401


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def _store(vehicles):
    return SimpleNamespace(snapshot=lambda include_trails=False: {"vehicles": vehicles})


def _vehicle(aircraft="px4-1", lat=34.08, lon=74.03, alt=40.0, age=0.4, valid=True, armed=True):
    return {"id": aircraft, "armed": armed, "telemetry_age_seconds": age, "position": {"latitude": lat, "longitude": lon, "relative_altitude_m": alt, "valid": valid}}


@pytest.fixture
def no_monitor(monkeypatch):
    monkeypatch.setattr(research_routes, "live_for_roles", lambda roles: {"aircraft": []})


def test_the_recorder_stores_one_valid_fresh_position_per_second_in_batches(two_flying, monkeypatch, no_monitor):
    _client, deployment_id, first_id = two_flying
    vehicles = [_vehicle()]
    monkeypatch.setattr(research_routes, "telemetry_store", _store(vehicles))
    clock = Clock()
    recorder = flight_recorder.FlightRecorder(clock=clock)
    for step in range(12):                                   # 6 s at 2 Hz ticks: one sample per second, the first batch written at 5 s
        clock.t = step * 0.5
        vehicles[0]["position"]["latitude"] = 34.08 + step * 1e-5
        recorder.tick()
    stored = flight_track_samples(deployment_id)
    assert 5 <= len(stored) <= 6 and len(recorder.buffer) <= 1
    assert {row["execution_id"] for row in stored} == {first_id} and stored[0]["relative_altitude_m"] == 40.0 and stored[0]["armed"] is True
    times = [row["at"] for row in stored]
    assert times == sorted(times)
    before = len(stored) + len(recorder.buffer)               # stored plus the one not yet written
    vehicles[0]["telemetry_age_seconds"] = 9.0                # stale: a gap, never filled in
    for step in range(12, 24):
        clock.t = step * 0.5
        recorder.tick()
    vehicles[0]["telemetry_age_seconds"] = 0.3
    vehicles[0]["position"]["valid"] = False                  # invalid position: not stored
    for step in range(24, 36):
        clock.t = step * 0.5
        recorder.tick()
    recorder.flush()
    assert len(flight_track_samples(deployment_id)) == before                  # nothing was added while stale or invalid


def test_level_changes_are_recorded_without_mission_control_open(two_flying, monkeypatch):
    _client, deployment_id, _first = two_flying
    monkeypatch.setattr(research_routes, "telemetry_store", _store([_vehicle()]))
    probability = {"p": 0.1}
    monkeypatch.setattr(research_routes, "live_for_roles", lambda roles: {"aircraft": [{"aircraft_id": "px4-1", "assessment": {"anomaly_confidence": probability["p"], "tier": "High"}},
                                                                                       {"aircraft_id": "px4-9", "assessment": {"anomaly_confidence": 0.99, "tier": "Critical"}}]})
    clock = Clock()
    recorder = flight_recorder.FlightRecorder(clock=clock)
    for step, p in enumerate((0.1, 0.4, 0.7, 0.9, 0.9)):
        probability["p"] = p
        clock.t = step * 2.0
        recorder.tick()
    kinds = [(item["kind"], item["aircraft_id"]) for item in operator_control.story_for(deployment_id) if item["kind"].startswith("level_")]
    assert kinds == [("level_watch", "px4-1"), ("level_suspected", "px4-1"), ("level_confirmed", "px4-1")]      # px4-9 is not part of this flight


def test_the_replay_assembles_flown_track_levels_actions_and_runtime_route_and_labels_planned_data(two_flying, sim, monkeypatch, no_monitor):
    client, deployment_id, first_id = two_flying
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    add_flight_track_samples([{"execution_id": first_id, "deployment_id": deployment_id, "aircraft_id": "px4-1", "sampled_at": now + timedelta(seconds=i),
                               "latitude": 34.08 + i * 1e-4, "longitude": 74.03, "relative_altitude_m": 40.0, "armed": True} for i in range(5)])
    operator_control._observe(deployment_id, [{"aircraft_id": "px4-1", "assessment": {"anomaly_confidence": 0.72, "tier": "High"}}], "server monitor")
    done = client.post("/api/mission-control/aircraft/px4-1/reassign", json={"deployment_id": deployment_id, "taker": "px4-2", "original": "return_to_launch", "confirm": True})
    assert done.status_code == 200, done.text
    listed = client.get("/api/replay/flights").json()["flights"]
    assert [item["deployment_id"] for item in listed] == [deployment_id] and listed[0]["track_samples"] == 5 and listed[0]["active"] is True
    replay = client.get(f"/api/replay/flights/{deployment_id}").json()
    rows = {item["aircraft_id"]: item for item in replay["aircraft"]}
    assert len(rows["px4-1"]["track"]) == 5 and rows["px4-1"]["track_source"] == "flown" and rows["px4-1"]["planned_route_source"] == "planned"
    assert rows["px4-1"]["planned_route"][0]["action"] == "takeoff" and rows["px4-2"]["track"] == []
    assert len(rows["px4-2"]["runs"]) == 1                                     # the standby's hand-over run
    assert [(item["aircraft_id"], item["level"]) for item in replay["levels"]] == [("px4-1", "suspected")]
    handovers = [item for item in replay["actions"] if item["kind"] == "handover"]
    assert len(handovers) == 1 and handovers[0]["aircraft_id"] == "px4-1" and handovers[0]["taker"] == "px4-2" and handovers[0]["outcome"] == "success"
    assert any(item["kind"] == "return" for item in replay["actions"])           # the original's Return to launch (mission_execution_abort)
    assert any(item["kind"] == "start" for item in replay["actions"])
    assert [(item["aircraft_id"], item["covering"], item["source"]) for item in replay["runtime_routes"]] == [("px4-2", "px4-1", "planned_at_runtime")]
    assert not any("No flown positions" in note for note in replay["notes"]) and any("still running" in note for note in replay["notes"])
    assert {item["type"] for item in replay["flight_events"]} >= {"armed"}


def test_a_flight_without_a_recorded_track_says_so_and_attacks_fall_back_to_the_injection_audit(two_flying, no_monitor):
    client, deployment_id, _first = two_flying
    add_audit_event(action="attack_injection_started", outcome="success", reason="Injection started: drift", request_id="live-x", actor_id=None, actor_name=None,
                    target_type="attack_experiment", target_id="exp-1", metadata={"attacks": [{"aircraft": "px4-1", "type": "drift", "start_s": 30, "duration_s": 60}]})
    replay = client.get(f"/api/replay/flights/{deployment_id}").json()
    assert any("No flown positions were recorded" in note and "PLANNED routes only" in note for note in replay["notes"])
    assert any("No threat-level change was recorded" in note for note in replay["notes"])
    assert [(item["aircraft_id"], item["type"], item["source"], item["end_at"]) for item in replay["attacks"]] == [("px4-1", "drift", "audit", None)]


def test_another_users_flight_is_not_listed_and_not_readable(two_flying, operator_client):
    _client, deployment_id, _first = two_flying
    other, _ = operator_client
    assert other.get("/api/replay/flights").json()["flights"] == []
    assert other.get(f"/api/replay/flights/{deployment_id}").status_code == 404


def test_the_migration_creates_the_track_table_on_a_fresh_database(tmp_path):
    database = tmp_path / "fresh.db"
    backend = Path(__file__).resolve().parents[1]
    env = {**os.environ, "TRINETRA_DB_PATH": str(database)}
    env.pop("DATABASE_URL", None)
    for command in (["upgrade", "head"], ["downgrade", "-1"], ["upgrade", "head"]):
        run = subprocess.run([sys.executable, "-m", "alembic", *command], cwd=backend, env=env, capture_output=True, text=True, timeout=120)
        assert run.returncode == 0, run.stderr[-2000:]
    import sqlite3
    with sqlite3.connect(database) as con:
        columns = [row[1] for row in con.execute("pragma table_info(flight_track_samples)")]
        version = con.execute("select version_num from alembic_version").fetchone()[0]
    assert columns == ["id", "execution_id", "deployment_id", "aircraft_id", "sampled_at", "latitude", "longitude", "relative_altitude_m", "armed"]
    assert version == "20261214_flight_track_run_time_index"
    with sqlite3.connect(database) as con:
        indexes = {row[1] for row in con.execute("pragma index_list(flight_track_samples)")}
    assert "ix_flight_track_samples_execution_id_sampled_at" in indexes


def test_runs_are_split_into_flights_and_a_handover_run_stays_in_its_flight():
    run = lambda rid, start, end: {"id": rid, "created_at": f"2026-12-12T10:{start}Z", "finished_at": None if end is None else f"2026-12-12T10:{end}Z"}
    flights = split_flights([run("a", "00:00", "05:00"), run("b", "03:00", "09:00"),       # b (a hand-over run) starts while a flies
                             run("c", "20:00", "25:00"), run("d", "30:00", None), run("e", "40:00", None)])
    assert [[item["id"] for item in group] for group in flights] == [["a", "b"], ["c"], ["d", "e"]]


def test_each_flight_of_a_mission_is_replayed_on_its_own(two_flying, sim, no_monitor):
    client, deployment_id, first_id = two_flying
    client.post(f"/api/mission-control/executions/{first_id}/abort")
    sim.advance(3, instance=0)
    sim.runs[0]["fake"].armed = False
    sim.advance(5, instance=0, until=lambda: sim.runs[0]["executor"].terminal)
    assert client.get(f"/api/mission-control/executions/{first_id}").json()["state"] == "aborted"
    from app.persistence.database import create_mission_execution, get_mission_execution
    first_row = get_mission_execution(first_id)
    second = create_mission_execution(execution_id="second-run", deployment_id=deployment_id, scenario_id=first_row["scenario_id"],
                                      scenario_version_id=first_row["scenario_version_id"], aircraft_id="px4-1", instance_number=0,
                                      user_id=first_row["started_by"], user_name="second", role="GENERAL")
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    add_flight_track_samples([{"execution_id": "second-run", "deployment_id": deployment_id, "aircraft_id": "px4-1", "sampled_at": now, "latitude": 34.0, "longitude": 74.0, "relative_altitude_m": 1.0, "armed": True}])
    listed = [item for item in client.get("/api/replay/flights").json()["flights"] if item["deployment_id"] == deployment_id]
    assert [(item["flight"], item["track_samples"], item["active"]) for item in listed] == [(2, 1, True), (1, 0, False)]
    first = client.get(f"/api/replay/flights/{deployment_id}?flight=1").json()
    latest = client.get(f"/api/replay/flights/{deployment_id}").json()
    assert first["flight"] == 1 and [run["id"] for row in first["aircraft"] for run in row["runs"]] == [first_id]
    assert latest["flight"] == 2 and [run["id"] for row in latest["aircraft"] for run in row["runs"]] == [second["id"]]
    assert sum(len(row["track"]) for row in latest["aircraft"]) == 1 and sum(len(row["track"]) for row in first["aircraft"]) == 0
    assert client.get(f"/api/replay/flights/{deployment_id}?flight=3").status_code == 404
