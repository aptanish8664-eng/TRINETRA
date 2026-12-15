"""Every executed mission is in Replay and its recording is kept: a run started from Mission Control is listed with or without a recorded track, the run
picker pages and searches all runs, and nothing is capped, trimmed or deleted however much is stored. Simulation only."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import insert, inspect, text

from app import flight_recorder, research_routes
from app.persistence import database
from app.persistence.database import (AuditLogRecord, ExperimentResultRecord, FlightTrackSampleRecord, MissionDeploymentRecord, MissionExecutionEventRecord,
                                      MissionExecutionRecord, ScenarioRecord, ScenarioVersionRecord, SessionLocal)
from test_handover_jobs import two_flying  # noqa: F401  (fixture)
from test_mission_execution_api import sim  # noqa: F401
from test_mission_workflow_e2e import flight  # noqa: F401
from test_replay import Clock, _store, _vehicle, no_monitor  # noqa: F401  (no_monitor is a fixture)


def seed(owner_id: str, title: str, began: datetime, *, aircraft: int = 1, state: str = "completed", deployment_id: str | None = None) -> tuple[str, list[str]]:
    """One flown mission written straight to the database: scenario, version, deployment and one finished run per aircraft."""
    deployment_id = deployment_id or uuid.uuid4().hex
    scenario_id, version_id = f"s-{deployment_id}", f"v-{deployment_id}"
    runs = [uuid.uuid4().hex for _ in range(aircraft)]
    with SessionLocal() as db:
        db.add(ScenarioRecord(id=scenario_id, owner_user_id=owner_id, title=title))
        db.add(ScenarioVersionRecord(id=version_id, scenario_id=scenario_id, version_number=1, config_json="{}", config_hash="h", created_by=owner_id))
        db.flush()
        db.add(MissionDeploymentRecord(id=deployment_id, mission_id=f"m-{deployment_id}", scenario_id=scenario_id, scenario_version_id=version_id,
                                       deployed_by=owner_id, payload_json=json.dumps({"scenario_title": title, "intent": {}}), created_at=began))
        db.flush()
        for number, run_id in enumerate(runs, start=1):
            db.add(MissionExecutionRecord(id=run_id, deployment_id=deployment_id, scenario_id=scenario_id, scenario_version_id=version_id, aircraft_id=f"px4-{number}",
                                          instance_number=number - 1, started_by=owner_id, started_by_name="General", started_by_role="GENERAL", state=state,
                                          created_at=began, finished_at=began + timedelta(minutes=5)))
        db.commit()
    return deployment_id, runs


def listed(client, **params) -> dict:
    response = client.get("/api/replay/flights", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_a_mission_control_run_is_listed_without_a_track_and_then_with_one_recorded_at_1_hz(two_flying, monkeypatch, no_monitor):
    client, deployment_id, run_id = two_flying                       # started through POST /api/mission-control/executions
    page = listed(client)
    assert page["total"] == 1 and page["flights"][0]["deployment_id"] == deployment_id
    assert page["flights"][0]["track_samples"] == 0 and page["flights"][0]["status"] == "in_progress"
    before = client.get(f"/api/replay/flights/{deployment_id}").json()
    assert any("No flown positions were recorded" in note for note in before["notes"])
    assert all(row["track"] == [] for row in before["aircraft"]) and before["aircraft"][0]["planned_route"]          # planned routes, nothing invented

    vehicles = [_vehicle()]
    monkeypatch.setattr(research_routes, "telemetry_store", _store(vehicles))
    clock, began = Clock(), datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    recorder = flight_recorder.FlightRecorder(clock=clock, wall=lambda: began + timedelta(seconds=clock.t))
    for step in range(40):                                           # 20 s of flight at the recorder's 2 ticks per second
        clock.t = step * 0.5
        vehicles[0]["position"]["latitude"] = 34.08 + step * 1e-5
        recorder.tick()
    recorder.flush()

    assert listed(client)["flights"][0]["track_samples"] == 20
    track = next(row for row in client.get(f"/api/replay/flights/{deployment_id}").json()["aircraft"] if row["aircraft_id"] == "px4-1")["track"]
    times = [datetime.fromisoformat(point[0].replace("Z", "+00:00")) for point in track]
    assert len(track) == 20 and {b - a for a, b in zip(times, times[1:])} == {timedelta(seconds=1)} and {point[4] for point in track} == {run_id}


def test_the_picker_reaches_every_run_newest_first_one_page_at_a_time(general_client):
    client, user = general_client
    start = datetime(2026, 3, 1, 6, 0)
    seeded = [seed(user.id, f"Patrol {index:03d}", start + timedelta(hours=index))[0] for index in range(137)]        # the old list stopped at 100 missions
    seen: list[dict] = []
    offset = 0
    while True:
        page = listed(client, offset=offset, limit=30)
        assert page["total"] == 137
        seen += page["flights"]
        offset += len(page["flights"])
        if not page["has_more"]:
            break
    assert [item["deployment_id"] for item in seen] == list(reversed(seeded))
    assert [item["first_run_at"] for item in seen] == sorted((item["first_run_at"] for item in seen), reverse=True)
    assert len(client.get(f"/api/replay/flights/{seeded[0]}").json()["aircraft"]) == 1                                 # the oldest still opens


def test_the_picker_searches_by_mission_name_and_by_date_in_the_viewers_time_zone(general_client):
    client, user = general_client
    kupwara_evening, _ = seed(user.id, "Kupwara patrol", datetime(2026, 12, 14, 13, 0), aircraft=3)        # 18:30 in India
    kupwara_next_day, _ = seed(user.id, "Kupwara patrol", datetime(2026, 12, 15, 4, 0), state="failed")    # the same name: the date tells them apart
    uri, _ = seed(user.id, "Uri survey", datetime(2026, 9, 2, 9, 15))

    def found(q: str, tz: str = "Asia/Kolkata") -> list[str]:
        return [item["deployment_id"] for item in listed(client, q=q, tz=tz)["flights"]]

    assert found("kupwara") == [kupwara_next_day, kupwara_evening]
    assert found("14 Dec 2026, 18:30") == [kupwara_evening]
    assert found("kupwara 15 dec") == [kupwara_next_day]
    assert found("2 september") == [uri] and found("2 Sept") == [uri] and found("2026-09-02") == [uri] and found("02/09/2026") == [uri]
    assert found("13:00", tz="UTC") == [kupwara_evening] and found("18:30", tz="UTC") == []
    assert found("13:00", tz="Not/AZone") == [kupwara_evening]                                             # an unknown zone falls back to UTC
    assert found("leh") == [] and listed(client, q="leh")["total"] == 0
    evening = listed(client, q="14 dec 18:30", tz="Asia/Kolkata")["flights"][0]
    assert evening["aircraft"] == ["px4-1", "px4-2", "px4-3"] and evening["status"] == "completed" and evening["title"] == "Kupwara patrol"
    assert listed(client, q="15 dec")["flights"][0]["status"] == "failed"


def test_no_recording_is_capped_however_long_the_flight_or_busy_the_mission(general_client):
    client, user = general_client
    began = datetime(2026, 6, 1, 8, 0)
    deployment_id, runs = seed(user.id, "Long endurance", began, aircraft=2)
    samples = 201_000                                                     # beyond the old 200 000 read limit
    events, actions, results = 5_100, 2_050, 215                          # beyond the old 5 000, 2 000 and 200
    with SessionLocal() as db:
        db.execute(insert(FlightTrackSampleRecord), [
            {"execution_id": runs[i % 2], "deployment_id": deployment_id, "aircraft_id": f"px4-{i % 2 + 1}", "sampled_at": began + timedelta(milliseconds=i),
             "latitude": 34.0 + i * 1e-7, "longitude": 74.0, "relative_altitude_m": 40.0, "armed": True} for i in range(samples)])
        db.execute(insert(MissionExecutionEventRecord), [
            {"execution_id": runs[0], "source": "executor", "type": "waypoint_reached", "message": f"waypoint {i}", "data_json": "{}", "executor_index": i,
             "occurred_at": began + timedelta(milliseconds=i)} for i in range(events)])
        db.execute(insert(AuditLogRecord), [
            {"id": f"a-{i}", "event_type": "mission_execution_pause", "target_type": "mission_execution", "target_id": runs[0], "outcome": "success",
             "reason": "Hold", "request_id": "r", "metadata_json": "{}", "created_at": began + timedelta(milliseconds=i)} for i in range(actions)])
        db.execute(insert(ExperimentResultRecord), [
            {"id": f"r-{i}", "experiment_id": "e", "experiment_name": "Drift", "owner_user_id": user.id, "scenario_id": "s", "scenario_version_id": "v",
             "config_hash": "h", "config_json": "{}", "payload_json": "{}", "created_at": began + timedelta(seconds=i)} for i in range(results)])
        db.commit()
    assert listed(client)["flights"][0]["track_samples"] == samples
    replay = client.get(f"/api/replay/flights/{deployment_id}").json()
    assert sum(len(row["track"]) for row in replay["aircraft"]) == samples
    assert len(replay["flight_events"]) == events and len(replay["actions"]) == actions
    assert len(client.get("/api/attack-lab/results").json()["results"]) == results
    with SessionLocal() as db:                                            # reading changed nothing
        assert db.query(FlightTrackSampleRecord).count() == samples


def test_an_older_database_gets_the_track_index_without_losing_anything(general_client):
    if database.engine.dialect.name != "sqlite":
        pytest.skip("SQLite adds the index at startup; PostgreSQL gets it from the Alembic revision")
    _client, user = general_client
    deployment_id, runs = seed(user.id, "Recorded", datetime(2026, 5, 5, 5, 0))
    database.add_flight_track_samples([{"execution_id": runs[0], "deployment_id": deployment_id, "aircraft_id": "px4-1", "sampled_at": datetime(2026, 5, 5, 5, 0),
                                        "latitude": 34.0, "longitude": 74.0, "relative_altitude_m": 40.0, "armed": True}])
    name = "ix_flight_track_samples_execution_id_sampled_at"
    with database.engine.begin() as connection:                          # as a database made before this index existed
        connection.execute(text(f"DROP INDEX {name}"))
    assert name not in {index["name"] for index in inspect(database.engine).get_indexes("flight_track_samples")}
    database.initialize_database()                                       # what the server does at startup
    assert name in {index["name"] for index in inspect(database.engine).get_indexes("flight_track_samples")}
    assert len(database.flight_track_samples(deployment_id)) == 1


def test_stopping_the_recorder_writes_the_last_seconds(two_flying, monkeypatch, no_monitor):
    _client, deployment_id, run_id = two_flying
    monkeypatch.setenv("TRINETRA_FLIGHT_RECORDER", "on")
    monkeypatch.setattr(research_routes, "telemetry_store", None)        # the thread itself records nothing; only what is waiting matters here
    recorder = flight_recorder.start()
    assert recorder is not None
    recorder.last_flush = recorder.clock() + 3600                        # no periodic flush before the shutdown
    recorder.buffer.append({"execution_id": run_id, "deployment_id": deployment_id, "aircraft_id": "px4-1", "sampled_at": database.utcnow_naive(),
                            "latitude": 34.0, "longitude": 74.0, "relative_altitude_m": 40.0, "armed": True})
    flight_recorder.stop()
    assert len(database.flight_track_samples(deployment_id)) == 1        # written before stop() returned
