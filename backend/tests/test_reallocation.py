"""Task reallocation (app/reallocation.py): the explainable rules, a read-only proposal, operator approval of exactly that proposal, and the job that
reuses the hand-over job. The simulator is the fake executor of test_mission_execution_api; nothing reaches a real aircraft."""
from __future__ import annotations

import pytest

from app import handover, operator_control, reallocation
from app.mission_planning.schemas import RouteWaypoint
from app.persistence.database import AuditLogRecord, ScenarioIntentRecord, SessionLocal, get_mission_deployment, get_mission_execution
from test_handover_jobs import Clock, _touchdown_after, clock  # noqa: F401  (clock is a fixture)
from test_mission_execution_api import deployed_roles, sim, start, vehicle  # noqa: F401  (sim is a fixture)
from test_mission_planning import offset
from test_mission_workflow_e2e import flight  # noqa: F401


def point(north: float, east: float) -> tuple[float, float]:
    at = offset(north, east)
    return at["latitude"], at["longitude"]


def waypoint(seq: int, north: float, east: float, action: str = "waypoint") -> RouteWaypoint:
    lat, lon = point(north, east)
    return RouteWaypoint(seq=seq, latitude=lat, longitude=lon, altitude_m=30.0, speed_mps=8.0, action=action)


def taker(name: str, *route: tuple[float, float], speed: float = 8.0, endurance: float = 3600.0, items: int = 400, distance: float = 1e6) -> dict:
    return {"aircraft_id": name, "route": list(route), "speed_mps": speed, "endurance_s": endurance, "max_items_left": items, "max_distance_m": distance}


def tasks_at(*places: tuple[float, float]) -> list[dict]:
    return [{"index": i + 1, "waypoint_number": i + 2, "point": point(*place), "altitude_m": 30.0, "hover_s": 0.0, "action": "waypoint"} for i, place in enumerate(places)]


# --- the rules (pure) ----------------------------------------------------------------------------------------------------------
def test_runs_are_consecutive_and_about_equal():
    assert reallocation.split_runs(7, 3) == [(0, 2), (2, 5), (5, 7)]
    assert reallocation.split_runs(2, 3) == [(0, 1), (1, 2)]
    assert reallocation.split_runs(6, 1) == [(0, 6)]


def test_each_run_goes_to_the_taker_that_adds_the_least_distance():
    tasks = tasks_at((0, 100), (0, 200), (0, -100), (0, -200))                     # two runs: east pair, west pair
    east = taker("px4-2", point(10, 150), point(10, 150))
    west = taker("px4-3", point(10, -150), point(10, -150))
    plan = reallocation.plan_allocation(tasks, [east, west])
    assert [(run["start"], run["end"], run["taker"]) for run in plan["runs"]] == [(0, 2, "px4-2"), (2, 4, "px4-3")]
    assert plan["uncovered_runs"] == [] and all(run["extra_m"] > 0 for run in plan["runs"])
    # the block is inserted where it costs least in the taker's own route, never after its landing
    own = taker("px4-2", point(0, 0), point(0, 90), point(0, 210), point(0, 0))
    gap, extra = reallocation.cheapest_insertion(own["route"], [point(0, 100), point(0, 200)])
    assert gap == 1 and extra < 1.0
    end_gap, _ = reallocation.cheapest_insertion(own["route"], [point(0, -50)])
    assert end_gap < len(own["route"]) - 1


def test_limits_move_a_run_to_the_next_taker_or_leave_it_uncovered():
    tasks = tasks_at((0, 1000), (0, 2000))
    near_but_flat = taker("px4-2", point(0, 900), point(0, 900), endurance=10.0)   # 10 s of endurance (80 m at 8 m/s): not enough
    far = taker("px4-3", point(0, -500), point(0, -500))
    plan = reallocation.plan_allocation(tasks, [near_but_flat, far])
    assert {run["taker"] for run in plan["runs"]} == {"px4-3"}
    nobody = reallocation.plan_allocation(tasks, [near_but_flat])
    assert nobody["runs"] == [] and "endurance estimate" in nobody["uncovered_runs"][0]["why"]
    full = reallocation.plan_allocation(tasks, [taker("px4-2", point(0, 0), point(0, 0), items=0)])
    assert full["runs"] == [] and "mission items" in full["uncovered_runs"][0]["why"]
    too_far = reallocation.plan_allocation(tasks, [taker("px4-2", point(0, 0), point(0, 0), distance=500.0)])
    assert "planning distance" in too_far["uncovered_runs"][0]["why"]


def test_payload_release_points_are_never_reassigned():
    route = [waypoint(0, 0, 0, "takeoff"), waypoint(1, 0, 50), waypoint(2, 0, 100, "payload_release_point"), waypoint(3, 0, 150), waypoint(4, 0, 0, "land")]
    tasks, kept_back = reallocation.tasks_from(route, 1)
    assert [task["waypoint_number"] for task in tasks] == [2, 4]
    assert [item["waypoint_number"] for item in kept_back] == [3] and "payload release point" in kept_back[0]["why"]


def test_spacing_is_only_a_warning():
    def assignment(name: str, *places: tuple[float, float], altitude: float = 30.0) -> dict:
        return {"taker": name, "route": [{"latitude": point(*p)[0], "longitude": point(*p)[1], "altitude_m": altitude, "action": "waypoint", "inserted": True, "from_waypoint": i + 2}
                                         for i, p in enumerate(places)]}
    warnings = reallocation.spacing_warnings([assignment("px4-2", (0, 100)), assignment("px4-3", (0, 110))], "px4-1", point(0, 105), 31.0)
    assert any("px4-2 and px4-3" in text for text in warnings) and any("where px4-1 is now" in text for text in warnings)
    assert reallocation.spacing_warnings([assignment("px4-2", (0, 100)), assignment("px4-3", (0, 110), altitude=45.0)], "px4-1", None, None) == []


def test_fingerprint_is_about_structure_not_positions():
    runs = [{"start": 0, "end": 2, "taker": "px4-2", "gap": 0, "extra_m": 10.0}]
    a = reallocation.fingerprint("px4-1", 2, [2, 3], ["px4-2"], runs)
    assert a == reallocation.fingerprint("px4-1", 2, [2, 3], ["px4-2"], [{**runs[0], "extra_m": 99.0}])
    assert a != reallocation.fingerprint("px4-1", 3, [3], ["px4-2"], runs) and a != reallocation.fingerprint("px4-1", 2, [2, 3], ["px4-3"], runs)


def test_the_switch(monkeypatch):
    for value in ("off", "0", "false"):
        monkeypatch.setenv("TRINETRA_REALLOCATION", value)
        assert not reallocation.enabled()
    monkeypatch.delenv("TRINETRA_REALLOCATION")
    assert reallocation.enabled()


# --- through the API, with the simulated executor -----------------------------------------------------------------------------------
@pytest.fixture
def three(general_client, sim, monkeypatch):
    """px4-1 (primary) flying its mission in the air; px4-2 and px4-3 (standby) ready on the ground near the start."""
    client, _ = general_client
    for n, north in ((2, 10.0), (3, -10.0)):
        at = offset(north, 0)
        sim.state["vehicles"].append(vehicle(id=f"px4-{n}", system_id=n, position={"latitude": at["latitude"], "longitude": at["longitude"], "relative_altitude_m": 0.02, "valid": True}))
    sim.state["manager"] = {"instances": [{"system_id": n, "managed": True} for n in (1, 2, 3)]}
    monkeypatch.setattr("app.scenario_routes._planning_aircraft_ids", lambda: {"px4-1", "px4-2", "px4-3"})
    monkeypatch.setattr("app.scenario_routes.invoke_fleet_manager", lambda *a, **k: {"instances": [{"system_id": n} for n in (1, 2, 3)], "manager": "px4_wsl_fleet_v1"})
    monkeypatch.setattr("app.fleet_routes._verified_fleet", lambda count: ([{"aircraft_id": f"px4-{i + 1}", "system_id": i + 1, "gazebo_model": f"x500_{i}", "verified": True} for i in range(count)], []))
    monkeypatch.setattr(operator_control, "_await_executing", lambda run_id, seconds=0, **kw: (True, "executing", ""))
    deployment_id = deployed_roles(client, ["primary", "standby", "standby"], "Reallocation plan")
    first = start(client, deployment_id)
    assert first.status_code in (200, 201), first.text
    sim.fly(0)
    sim.state["vehicles"][0].update(armed=True, position={**sim.state["vehicles"][0]["position"], "relative_altitude_m": 40.0})
    return client, deployment_id, first.json()["id"]


def _proposal(client, deployment_id, aircraft="px4-1"):
    return client.get(f"/api/mission-control/aircraft/{aircraft}/reallocation-proposal?deployment_id={deployment_id}")


def _approve(client, deployment_id, fingerprint, original="return_to_launch", aircraft="px4-1", confirm=True):
    return client.post(f"/api/mission-control/aircraft/{aircraft}/reallocation", json={"deployment_id": deployment_id, "fingerprint": fingerprint, "original": original, "confirm": confirm})


def _audit(action):
    with SessionLocal() as session:
        return [row for row in session.query(AuditLogRecord).filter(AuditLogRecord.event_type == action).all()]


def test_a_proposal_is_read_only_and_approval_runs_it_with_steps_runtime_copies_and_audit(three, sim, clock, handover_jobs_inline, monkeypatch):
    client, deployment_id, first_id = three
    plan_before = get_mission_deployment(deployment_id)["intent"]
    with SessionLocal() as session:
        versions_before = sorted((row.version_id, row.intent_json) for row in session.query(ScenarioIntentRecord).all())
    calls_before = len(sim.calls)
    answer = _proposal(client, deployment_id)
    assert answer.status_code == 200, answer.text
    proposal = answer.json()["proposal"]
    assert proposal["status"] == "proposal" and proposal["approved"] is False and proposal["rules"]
    takers = [item["taker"] for item in proposal["assignments"]]
    assert takers and set(takers) <= {"px4-2", "px4-3"} and handover_jobs_inline == []
    assert len([c for c in sim.calls[calls_before:] if c[0] != "status"]) == 0             # nothing commanded by looking
    taken = sorted(n for item in proposal["assignments"] for n in item["waypoints_taken"])
    assert taken == sorted(task["waypoint_number"] for task in proposal["tasks"]) and proposal["totals"]["waypoints_assigned"] == len(taken)
    for item in proposal["assignments"]:
        assert item["extra_distance_m"] > 0 and item["route"][0]["action"] == "takeoff" and item["route"][-1]["action"] == "land"
        assert all(w["altitude_m"] == item["altitude_m"] for w in item["route"] if w.get("inserted"))       # the taker's own altitude

    assert _approve(client, deployment_id, proposal["fingerprint"], confirm=False).status_code == 422
    stale = _approve(client, deployment_id, "0" * 16)
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "proposal_changed" and stale.json()["detail"]["proposal"]["fingerprint"] == proposal["fingerprint"]
    assert handover_jobs_inline == [] and len(sim.runs) == 1

    approved = _approve(client, deployment_id, proposal["fingerprint"])
    assert approved.status_code == 202, approved.text
    job = approved.json()["job"]
    assert job["kind"] == "reallocation" and job["takers"] == takers and job["steps"][0]["status"] == "ok"
    assert [s["key"] for s in job["steps"]][:4] == ["checks", f"release_{takers[0]}", f"start_{takers[0]}", f"flying_{takers[0]}"]
    assert len(sim.runs) == 1                                                                # nothing before the job runs
    assert handover.busy_reason(takers[0]) is not None

    clock.hooks.append(_touchdown_after(sim))
    handover_jobs_inline.pop()()
    job = client.get(f"/api/mission-control/handover-jobs/{job['id']}").json()["job"]
    steps = {s["key"]: s for s in job["steps"]}
    for name in takers:
        assert steps[f"release_{name}"]["status"] == "skipped" and steps[f"start_{name}"]["status"] == "ok" and steps[f"flying_{name}"]["status"] == "ok"
    assert steps["command_original"]["status"] == "ok" and steps["roles"]["status"] == "ok" and steps["original_safe"]["status"] == "ok", steps
    assert job["state"] == "completed"
    assert len(sim.runs) == 1 + len(takers)
    for item in proposal["assignments"]:
        instance = int(item["taker"][4:]) - 1
        mission = sim.runs[instance]["mission"]
        assert mission["route_total"] == len(item["route"])
    routes = {r["aircraft_id"]: r for r in operator_control.runtime_routes(deployment_id)}
    assert set(routes) >= set(takers) and all(routes[name]["covering"] == "px4-1" and routes[name]["kind"] == "reallocation" for name in takers)
    roles = operator_control.research_routes.ROLE_OVERRIDES[deployment_id]
    assert roles["px4-1"] == "standby" and all(roles[name] == "primary" for name in takers)
    assert [row.outcome for row in _audit("reallocation_approved")] == ["success"] and [row.outcome for row in _audit("reallocation")] == ["refused", "success"]
    assert [row.outcome for row in _audit("reallocation_finished")] == ["success"]
    story = [e["kind"] for e in operator_control.story_for(deployment_id)]
    assert "operator_reallocation" in story and "reallocation_finished" in story
    actions = client.get(f"/api/replay/flights/{deployment_id}").json()["actions"]              # the mission replay lists both
    assert {(a["kind"], a["aircraft_id"]) for a in actions} >= {("reallocation", "px4-1"), ("reallocation_result", "px4-1")}
    # the approved plan is unchanged: the deployment and every stored plan version hold exactly what they held (the takers got runtime copies)
    assert get_mission_deployment(deployment_id)["intent"] == plan_before
    with SessionLocal() as session:
        assert sorted((row.version_id, row.intent_json) for row in session.query(ScenarioIntentRecord).all()) == versions_before


def test_a_taker_that_cannot_start_stops_the_job_and_the_lost_aircraft_is_not_commanded(three, sim, clock, handover_jobs_inline, monkeypatch):
    client, deployment_id, first_id = three
    proposal = _proposal(client, deployment_id).json()["proposal"]
    monkeypatch.setattr(operator_control, "_await_executing", lambda run_id, seconds=0, **kw: (False, "failed", "the take-off was refused"))
    job_id = _approve(client, deployment_id, proposal["fingerprint"]).json()["job"]["id"]
    before = [c for c in sim.calls if c[0] in ("pause", "abort", "land") and c[1] == first_id]
    handover_jobs_inline.pop()()
    job = handover.get(job_id).view()
    assert job["state"] == "failed" and job["error"]["code"] == "taker_not_flying" and "Nothing was changed on px4-1" in job["error"]["message"]
    steps = {s["key"]: s["status"] for s in job["steps"]}
    assert steps["command_original"] == "skipped" and steps["roles"] == "skipped" and steps["original_safe"] == "skipped"
    assert [c for c in sim.calls if c[0] in ("pause", "abort", "land") and c[1] == first_id] == before     # px4-1 keeps flying
    assert get_mission_execution(first_id)["state"] in ("executing", "starting")
    assert operator_control.research_routes.ROLE_OVERRIDES.get(deployment_id, {}).get("px4-1") is None


def test_leave_it_as_it_is_sends_nothing_to_the_lost_aircraft(three, sim, clock, handover_jobs_inline):
    client, deployment_id, first_id = three
    proposal = _proposal(client, deployment_id).json()["proposal"]
    job_id = _approve(client, deployment_id, proposal["fingerprint"], original="as_is").json()["job"]["id"]
    handover_jobs_inline.pop()()
    job = handover.get(job_id).view()
    steps = {s["key"]: s for s in job["steps"]}
    assert job["state"] == "completed" and steps["command_original"]["status"] == "skipped" and "left as it is" in steps["command_original"]["detail"]
    assert not [c for c in sim.calls if c[0] in ("pause", "abort", "land") and c[1] == first_id]


def test_threatened_busy_or_not_reassignable_aircraft_are_excluded_and_switch_off_disables(three, sim, monkeypatch):
    client, deployment_id, _first = three
    monkeypatch.setattr(reallocation, "_threatened", lambda context: {"px4-2": 0.9})
    proposal = _proposal(client, deployment_id).json()["proposal"]
    assert proposal["considered"] == ["px4-3"]
    excluded = {item["aircraft_id"]: item["why"] for item in proposal["excluded"]}
    assert any("threat level is Confirmed" in why for why in excluded["px4-2"])
    sim.state["vehicles"][2]["battery"] = {"remaining_percent": 10.0}
    nobody = _proposal(client, deployment_id)
    assert nobody.status_code == 409 and nobody.json()["detail"]["code"] == "no_takers"
    monkeypatch.setenv("TRINETRA_REALLOCATION", "off")
    assert _proposal(client, deployment_id).status_code == 404
    summary = client.get(f"/api/mission-control/threat-summary?deployment_id={deployment_id}").json()
    assert summary["reallocation"] == {"enabled": False, "aircraft": []}


def test_only_the_owner_or_a_general_sees_it_and_approval_needs_csrf(three, operator_client):
    owner, deployment_id, _first = three
    stranger, _ = operator_client                                  # an OPERATOR who does not own this deployment
    assert _proposal(stranger, deployment_id).status_code == 404
    assert _approve(stranger, deployment_id, "0" * 16).status_code == 404
    anonymous = owner.__class__(owner.app)
    assert _proposal(anonymous, deployment_id).status_code == 401
    token = owner.headers.pop("X-CSRF-Token")
    assert _approve(owner, deployment_id, "0" * 16).status_code == 403
    owner.headers["X-CSRF-Token"] = token
