"""The live hand-over as a job with visible steps (app/handover.py): order of the steps, the 202 + GET API, the Land fallback (only for the original of the
approved hand-over, written to the story and the audit log), patience with stale telemetry that is shown and never hides a failure, standby aircraft first,
and the runtime route of the taker. The simulator is the fake executor of test_mission_execution_api; nothing reaches a real aircraft."""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from app import execution_routes, handover, operator_control
from app.persistence.database import SessionLocal, AuditLogRecord
from test_mission_execution_api import deployed_roles, sim, start, vehicle  # noqa: F401  (sim is a fixture)
from test_mission_workflow_e2e import flight  # noqa: F401


class Clock:
    """Fake time for the supervisor: every sleep moves the clock and lets the test change the simulated world."""

    def __init__(self):
        self.t = 0.0
        self.hooks = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds
        for hook in list(self.hooks):
            hook()


@pytest.fixture
def clock(monkeypatch):
    fake = Clock()
    monkeypatch.setattr(handover, "_now", fake.now)
    monkeypatch.setattr(handover, "_sleep", fake.sleep)
    monkeypatch.setattr(execution_routes, "LAND_ANSWER_WAIT_S", 0.0)
    return fake


@pytest.fixture
def two_flying(general_client, sim, monkeypatch):
    """px4-1 (primary) flying its mission in the air, px4-2 (standby) ready on the ground; the taker's start is reported executing at once."""
    client, _ = general_client
    sim.state["vehicles"].append(vehicle(id="px4-2", system_id=2))
    monkeypatch.setattr(operator_control, "_await_executing", lambda run_id, seconds=0, **kw: (True, "executing", ""))
    deployment_id = deployed_roles(client, ["primary", "standby"], "Handover job plan")
    first = start(client, deployment_id)
    assert first.status_code in (200, 201), first.text
    sim.fly(0)
    sim.state["vehicles"][0].update(armed=True, position={**sim.state["vehicles"][0]["position"], "relative_altitude_m": 40.0})
    return client, deployment_id, first.json()["id"]


def _post(client, deployment_id, original="return_to_launch", taker="px4-2", aircraft="px4-1"):
    return client.post(f"/api/mission-control/aircraft/{aircraft}/handover", json={"deployment_id": deployment_id, "taker": taker, "original": original, "confirm": True})


def _steps(job):
    return {item["key"]: item for item in job["steps"]}


def _audit(action):
    with SessionLocal() as session:
        return [row for row in session.query(AuditLogRecord).filter(AuditLogRecord.event_type == action).all()]


def _land_calls(sim):
    return [call for call in sim.calls if call[0] == "land"]


def _touchdown_after(sim, seconds=20.0):
    """The fake PX4 does not land by itself: after `seconds` of returning or landing it touches down and disarms (as PX4 would)."""
    state = {"t": 0.0}

    def hook():
        executor = sim.runs[0]["executor"]
        if executor.state in ("returning", "landing"):
            state["t"] += 2.0
            if state["t"] >= seconds:
                sim.runs[0]["fake"].armed = False
        sim.advance(2, instance=0)
        if executor.state in ("aborted", "completed", "failed"):
            sim.state["vehicles"][0].update(armed=False, position={**sim.state["vehicles"][0]["position"], "relative_altitude_m": 0.0})
    return hook


def test_the_202_job_shows_its_steps_in_order_and_brings_the_original_home(two_flying, sim, clock, handover_jobs_inline):
    client, deployment_id, first_id = two_flying
    answer = _post(client, deployment_id)
    assert answer.status_code == 202, answer.text
    job = answer.json()["job"]
    assert [item["key"] for item in job["steps"]] == ["checks", "release_taker", "start_taker", "taker_flying", "command_original", "roles", "original_safe", "land_fallback"]
    assert _steps(job)["checks"]["status"] == "ok" and all(item["status"] == "pending" for item in job["steps"][1:])
    assert sorted(sim.runs) == [0]                                        # nothing was commanded before the job runs

    clock.hooks.append(_touchdown_after(sim))                             # PX4 flies back, touches down and disarms
    assert len(handover_jobs_inline) == 1
    handover_jobs_inline.pop()()                                          # run the whole job
    job = client.get(f"/api/mission-control/handover-jobs/{job['id']}").json()["job"]
    steps = _steps(job)
    assert [steps[key]["status"] for key in ("release_taker", "start_taker", "taker_flying", "command_original", "roles")] == ["skipped", "ok", "ok", "ok", "ok"]
    assert steps["original_safe"]["status"] == "ok" and "on the ground and disarmed" in steps["original_safe"]["detail"], (steps["original_safe"], sim.runs[0]["executor"].state)
    assert steps["land_fallback"]["status"] == "skipped" and not _land_calls(sim)
    assert job["state"] == "completed" and sorted(sim.runs) == [0, 1]       # the standby really got a run
    assert operator_control.research_routes.ROLE_OVERRIDES[deployment_id] == {"px4-2": "primary", "px4-1": "standby"}
    assert [row.outcome for row in _audit("handover_finished")] == ["success"]
    story = client.get(f"/api/mission-control/threat-summary?deployment_id={deployment_id}").json()["story"]
    assert [item["kind"] for item in story if item["kind"] in ("operator_reassign", "handover_finished")] == ["operator_reassign", "handover_finished"]


def test_return_not_engaged_triggers_the_land_fallback_only_for_the_original_and_it_is_recorded(two_flying, sim, clock, handover_jobs_inline, monkeypatch):
    client, deployment_id, first_id = two_flying
    real_control = execution_routes._control
    monkeypatch.setattr(execution_routes, "_control", lambda command, run_id, request, context: {} if command == "abort" else real_control(command, run_id, request, context))
    job_id = _post(client, deployment_id).json()["job"]["id"]

    touchdown = _touchdown_after(sim)
    clock.hooks.append(lambda: touchdown() if _land_calls(sim) else None)    # nothing changes until the fallback's Land arrives
    handover_jobs_inline.pop()()
    job = handover.get(job_id).view()
    steps = _steps(job)
    assert steps["command_original"]["status"] == "ok"                    # the command was sent, PX4 just never showed Return to launch
    assert steps["land_fallback"]["status"] == "ok" and "did not show Return to launch" in steps["land_fallback"]["detail"]
    assert {call[1] for call in _land_calls(sim)} == {first_id}           # Land went ONLY to the original's run
    assert steps["original_safe"]["status"] == "ok" and job["state"] == "completed"
    fallback = _audit("handover_land_fallback")
    assert len(fallback) == 1 and fallback[0].target_id == "px4-1" and fallback[0].outcome == "success"
    story = [item["kind"] for item in operator_control.story_for(deployment_id)]
    assert "handover_land_fallback" in story


def test_a_failed_return_command_goes_straight_to_the_fallback_and_a_refused_land_is_a_visible_failure(two_flying, sim, clock, handover_jobs_inline, monkeypatch):
    client, deployment_id, _first = two_flying
    real_control = execution_routes._control

    def control(command, run_id, request, context):
        if command == "abort":
            raise HTTPException(503, {"code": "executor_unreachable", "message": "The abort request did not reach the executor."})
        return real_control(command, run_id, request, context)
    monkeypatch.setattr(execution_routes, "_control", control)
    monkeypatch.setattr(execution_routes, "land_aircraft", lambda *a, **k: (_ for _ in ()).throw(HTTPException(409, {"code": "land_refused", "message": "PX4 refused to land."})))
    monkeypatch.setattr(handover, "SAFE_CONFIRM_S", 20.0)
    job_id = _post(client, deployment_id).json()["job"]["id"]
    handover_jobs_inline.pop()()
    steps = _steps(handover.get(job_id).view())
    assert steps["command_original"]["status"] == "failed" and "did not reach the executor" in steps["command_original"]["detail"]
    assert steps["land_fallback"]["status"] == "failed" and "PX4 refused to land" in steps["land_fallback"]["detail"]
    assert steps["original_safe"]["status"] == "failed" and "NOT confirmed" in steps["original_safe"]["detail"]
    assert handover.get(job_id).state == "failed"
    assert [row.outcome for row in _audit("handover_land_fallback")] == ["refused"] and [row.outcome for row in _audit("handover_finished")] == ["failed"]


def test_hold_never_uses_the_land_fallback(two_flying, sim, clock, handover_jobs_inline):
    client, deployment_id, _first = two_flying
    job_id = _post(client, deployment_id, original="hold").json()["job"]["id"]
    clock.hooks.append(lambda: sim.advance(2, instance=0))
    handover_jobs_inline.pop()()
    steps = _steps(handover.get(job_id).view())
    assert steps["land_fallback"]["status"] == "skipped" and "Hold" in steps["land_fallback"]["detail"]
    assert steps["original_safe"]["status"] == "ok" and "holding" in steps["original_safe"]["detail"]
    assert not _land_calls(sim) and not [call for call in sim.calls if call[0] == "abort"]


def test_stale_telemetry_gets_more_time_and_says_so(two_flying, sim, clock, handover_jobs_inline, monkeypatch):
    client, deployment_id, _first = two_flying
    waits = []

    def await_executing(run_id, seconds=0, **kw):
        waits.append((seconds, kw))
        if len(waits) == 1:
            sim.state["vehicles"][1]["telemetry_age_seconds"] = 9.0         # the taker's telemetry goes stale during the start
            return False, "uploaded", "the run was still uploaded after 40 s"
        sim.state["vehicles"][1]["telemetry_age_seconds"] = 0.3
        return True, "executing", ""
    monkeypatch.setattr(operator_control, "_await_executing", await_executing)
    job_id = _post(client, deployment_id, original="decoy").json()["job"]["id"]
    handover_jobs_inline.pop()()
    job = handover.get(job_id).view()
    assert waits[1] == (handover.STALE_EXTRA_S, {"tolerate_link_lost": True})
    assert _steps(job)["taker_flying"]["status"] == "ok" and job["state"] == "completed"


def test_stale_telemetry_that_never_recovers_is_a_failure_and_the_original_is_not_touched(two_flying, sim, clock, handover_jobs_inline, monkeypatch):
    client, deployment_id, first_id = two_flying

    def await_executing(run_id, seconds=0, **kw):
        sim.state["vehicles"][1]["status"] = "stale"
        return False, "uploaded", f"the run was still uploaded after {seconds:g} s"
    monkeypatch.setattr(operator_control, "_await_executing", await_executing)
    job_id = _post(client, deployment_id).json()["job"]["id"]
    handover_jobs_inline.pop()()
    job = handover.get(job_id).view()
    steps = _steps(job)
    assert job["state"] == "failed" and steps["taker_flying"]["status"] == "failed" and "did not start flying" in steps["taker_flying"]["detail"]
    assert all(steps[key]["status"] == "skipped" for key in ("command_original", "roles", "original_safe", "land_fallback"))
    assert not [call for call in sim.calls if call[0] in ("abort", "land", "pause") and call[1] == first_id]
    assert client.get(f"/api/mission-control/executions/{first_id}").json()["state"] == "executing"
    assert [row.outcome for row in _audit("reassign")] == ["refused"]


def test_a_second_handover_of_the_same_aircraft_is_refused_while_one_runs(two_flying, handover_jobs_inline):
    client, deployment_id, _first = two_flying
    assert _post(client, deployment_id).status_code == 202
    again = _post(client, deployment_id)
    assert again.status_code == 409 and again.json()["detail"]["code"] in ("handover_running", "taker_not_ready")
    listed = client.get(f"/api/mission-control/handover-jobs?deployment_id={deployment_id}").json()["jobs"]
    assert len(listed) == 1 and listed[0]["aircraft_id"] == "px4-1"


def test_the_old_reassign_endpoint_still_answers_synchronously_with_the_same_body(two_flying, sim, handover_jobs_inline):
    client, deployment_id, _first = two_flying
    done = client.post("/api/mission-control/aircraft/px4-1/reassign", json={"deployment_id": deployment_id, "taker": "px4-2", "original": "return_to_launch", "confirm": True})
    assert done.status_code == 200, done.text
    body = done.json()
    assert {"aircraft_id", "taker", "outcome", "message", "steps", "rejoin", "original_result", "new_roles", "execution", "simulation_only"} <= set(body)
    assert body["outcome"] == "executed" and "took over px4-1's route" in body["message"]
    assert len(handover_jobs_inline) == 1                                 # bringing px4-1 home continues on the job, in the background
    job = handover.get(body["handover_job_id"]).view()
    assert job["state"] == "handed_over" and _steps(job)["original_safe"]["status"] == "pending"


def test_the_takers_runtime_route_is_served_for_the_map(two_flying, handover_jobs_inline):
    client, deployment_id, _first = two_flying
    client.post("/api/mission-control/aircraft/px4-1/reassign", json={"deployment_id": deployment_id, "taker": "px4-2", "original": "decoy", "confirm": True})
    routes = client.get(f"/api/mission-control/threat-summary?deployment_id={deployment_id}").json()["runtime_routes"]
    assert len(routes) == 1 and routes[0]["aircraft_id"] == "px4-2" and routes[0]["covering"] == "px4-1" and routes[0]["kind"] == "handover"
    assert routes[0]["waypoints"][0]["action"] == "takeoff" and routes[0]["waypoints"][-1]["action"] == "land"


def test_standby_aircraft_are_listed_first_among_ready_takers(monkeypatch):
    from types import SimpleNamespace
    from test_operator_control import _vehicle
    plan = SimpleNamespace(aircraft=[SimpleNamespace(uav_id="px4-1", route=object())])
    roles = {"px4-1": "primary", "px4-2": "decoy", "px4-3": "standby"}
    monkeypatch.setattr(operator_control, "_plan_and_roles", lambda context, deployment_id: ({"id": "dep"}, None, plan, roles))
    near = _vehicle(id="px4-2")
    far = _vehicle(id="px4-3", position={"latitude": 0.01, "longitude": 0.01, "relative_altitude_m": 0.0, "valid": True})
    monkeypatch.setattr(operator_control, "_vehicles", lambda: [_vehicle(id="px4-1"), near, far])
    monkeypatch.setattr(operator_control, "_live_rows", lambda context: [])
    monkeypatch.setattr(operator_control, "active_mission_execution", lambda uav: None)
    rows = operator_control.candidate_rows(None, "dep", "px4-1", (0.0, 0.0))
    assert [row["aircraft_id"] for row in rows] == ["px4-3", "px4-2"]


def test_another_user_cannot_read_a_handover_job(two_flying, operator_client, handover_jobs_inline):
    client, deployment_id, _first = two_flying
    job_id = _post(client, deployment_id).json()["job"]["id"]
    other, _ = operator_client
    assert other.get(f"/api/mission-control/handover-jobs/{job_id}").status_code == 404
