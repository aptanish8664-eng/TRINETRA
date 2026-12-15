"""Mission replay: one finished (or running) flight assembled ONLY from what is already stored. Read-only; nothing is computed into the past.

GET /api/replay/flights?q=&offset=&limit=&tz=        flights the user may see, newest first, one page at a time; `q` searches the mission name and the date and time
                                                    flown (in the `tz` time zone). One deployment can be flown several times: a FLIGHT is a group of runs that
                                                    overlap in time (a hand-over run overlaps the run it takes over); a run that starts after every earlier run of
                                                    the deployment has finished starts the next flight. Every flight ever made is listed: nothing is capped.
GET /api/replay/flights/{deployment_id}?flight=N    everything needed to replay flight N (1 = the first; default: the newest):

* `aircraft[].track`         FLOWN positions (flight_track_samples, 1 Hz). Absent for flights flown before the recorder existed.
* `aircraft[].planned_route` PLANNED data: the approved plan's route (labelled planned, never shown as flown).
* `runtime_routes`           PLANNED data: routes assigned at run time by a hand-over or a resume from the air (operator_state).
* `levels`                   Watch / Suspected / Confirmed changes per aircraft (the run's story, `level_*` events).
* `actions`                  operator actions from the audit log (hand-over, return, land, restart, pause, resume, ...), each with its time.
* `attacks`                  attack start/end per aircraft: from the Attack Lab run record (scheduled on the aircraft's attack clock, anchored at
                             its `armed` event) or, without a record, the server's injection start/end audit entries.
* `flight_events`            executor events (armed, take-off, waypoints, return, landing, failsafe, link lost).
* `notes`                    what is missing or approximate for THIS flight, in plain words.

Times are ISO UTC. Executor event times come from the simulator host's clock (on the Mac, the VM), the rest from the backend's clock.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Query

from . import execution_routes as execution
from .auth_routes import require_permission
from .authorization import Permission, has_permission
from .persistence.database import (all_mission_executions, audit_events_between, experiment_results_between, flight_track_counts_by_execution, flight_track_samples,
                                   flown_runs, list_mission_execution_events, operator_state_for)
from .security import AuthContext

router = APIRouter()

ACTION_TYPES: dict[str, str] = {
    "mission_execution_started": "start", "mission_execution_pause": "pause", "mission_execution_resume": "resume", "mission_execution_abort": "return",
    "aircraft_land_here": "land", "aircraft_disarm": "disarm", "reassign": "handover", "handover_land_fallback": "land", "handover_finished": "handover_result",
    "reallocation_approved": "reallocation", "reallocation_finished": "reallocation_result",
    "resume_on_track": "resume_on_track", "continue_monitoring": "continue_monitoring", "threat_response": "response",
    "simulation_restart": "restart", "simulation_switch_restart": "restart", "simulation_restart_partial_accepted": "restart",
}
RESPONSE_KIND = {"hold": "pause", "resume": "resume", "return_to_launch": "return", "land_here": "land", "handover_to_standby": "handover", "switch_primary": "switch_primary",
                 "acknowledge": "acknowledge"}
FLIGHT_EVENT_TYPES = {"armed", "mission_started", "takeoff_complete", "waypoint_reached", "return_to_launch", "return_accepted", "land_accepted", "landed",
                      "paused", "resumed", "completed", "aborted", "failed", "failsafe", "link_lost", "link_restored"}
LEVELS = ("clear", "watch", "suspected", "confirmed")


def _parse(stamp: Optional[str]) -> Optional[datetime]:
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(timezone.utc).replace(tzinfo=None)
    except ValueError:
        return None


def _iso(value: datetime) -> str:
    return value.isoformat() + "Z"


def _include_all(context: AuthContext) -> bool:
    return has_permission(context.user.role, Permission.MISSION_READ_ALL)


def split_flights(runs: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group a deployment's runs (oldest first) into flights: a run that starts after every run of the current group has finished starts a new flight."""
    flights: list[list[dict[str, Any]]] = []
    group_end: Optional[datetime] = None
    open_group = False
    for run in sorted(runs, key=lambda item: item["created_at"]):
        began = _parse(run["created_at"])
        if flights and (open_group or (group_end is not None and began is not None and began <= group_end)):
            flights[-1].append(run)
        else:
            flights.append([run])
            group_end, open_group = None, False
        finished = _parse(run["finished_at"])
        if finished is None:
            open_group = True
        elif group_end is None or finished > group_end:
            group_end = finished
    return flights


def _window(group: list[dict[str, Any]], now: datetime) -> tuple[datetime, datetime]:
    start = min(_parse(run["created_at"]) or now for run in group)
    end = max((_parse(run["finished_at"]) if run["finished_at"] else now) for run in group)
    return start, end


def _status(group: list[dict[str, Any]]) -> str:
    """One word for a whole flight from the states of its runs."""
    if any(run["active"] for run in group):
        return "in_progress"
    states = {run["state"] for run in group}
    if states == {"completed"}:
        return "completed"
    if "completed" in states:
        return "partly_completed"
    return "aborted" if "aborted" in states else "failed"


def _zone(name: str) -> Any:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return timezone.utc


def _search_text(title: Optional[str], began: datetime, zone: Any) -> str:
    """What the search box matches: the mission name and the ways a person writes the date and time it was flown (their time zone)."""
    local = began.replace(tzinfo=timezone.utc).astimezone(zone)
    return (f"{title or 'mission'} {local:%d %b %Y, %H:%M} {local.day} {local:%b %Y} {local:%d %B %Y} {local.day} {local:%B} "
            f"{local:%Y-%m-%d} {local:%d/%m/%Y}").casefold()


@router.get("/api/replay/flights")
def list_flights(q: str = Query(default="", max_length=100), offset: int = Query(default=0, ge=0), limit: int = Query(default=30, ge=1, le=100),
                 tz: str = Query(default="UTC", max_length=64), context: AuthContext = Depends(require_permission(Permission.MISSION_READ_OWN))) -> dict:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    by_mission: dict[str, list[dict[str, Any]]] = {}
    for run in flown_runs(context.user.id, include_all=_include_all(context)):
        by_mission.setdefault(run["deployment_id"], []).append(run)
    words, zone = q.casefold().replace(",", " ").split(), _zone(tz)
    found: list[tuple[datetime, int, list[dict[str, Any]], int]] = []                 # (start, flight number, its runs, flights of the mission)
    for runs in by_mission.values():
        groups = split_flights(runs)
        for number, group in enumerate(groups, start=1):
            start, _end = _window(group, now)
            if words:
                text = _search_text(group[0]["title"], start, zone)
                if not all(word in text for word in words):
                    continue
            found.append((start, number, group, len(groups)))
    found.sort(key=lambda item: (item[0], item[2][0]["id"]), reverse=True)
    page = found[offset:offset + limit]
    counts = flight_track_counts_by_execution([run["id"] for _start, _number, group, _total in page for run in group])
    out = []
    for start, number, group, of_mission in page:
        _start, end = _window(group, now)
        first = group[0]
        active = any(run["active"] for run in group)
        out.append({"deployment_id": first["deployment_id"], "flight": number, "flights_of_mission": of_mission, "title": first["title"], "version": first["version"],
                    "deployed_at": first["deployed_at"], "first_run_at": _iso(start), "last_finished_at": None if active else _iso(end),
                    "runs": len(group), "aircraft": sorted({run["aircraft_id"] for run in group}, key=lambda item: (len(item), item)), "active": active,
                    "status": _status(group), "track_samples": sum(counts.get(run["id"], 0) for run in group)})
    return {"flights": out, "total": len(found), "offset": offset, "limit": limit, "has_more": offset + len(out) < len(found), "simulation_only": True}


@router.get("/api/replay/flights/{deployment_id}")
def read_flight(deployment_id: str, flight: Optional[int] = Query(default=None, ge=1), context: AuthContext = Depends(require_permission(Permission.MISSION_READ_OWN))) -> dict:
    deployment, _scenario, plan = execution._load_deployment(context, deployment_id)       # 404 unless the caller may read it
    return build_replay(deployment, plan, flight)


def build_replay(deployment: dict[str, Any], plan: Any, flight: Optional[int] = None) -> dict[str, Any]:
    deployment_id = deployment["id"]
    groups = split_flights(all_mission_executions(deployment_id))
    if flight is not None and not 1 <= flight <= len(groups):
        raise HTTPException(status_code=404, detail={"code": "flight_not_found", "message": f"This mission has {len(groups)} flight(s)."})
    number = flight or len(groups)
    runs = groups[number - 1] if groups else []
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    notes: list[str] = []
    if not runs:
        start = end = _parse(deployment.get("created_at")) or now
    else:
        start, end = _window(runs, now)
    # this flight's own window for records without a run id (audit, story): from the end of the previous flight to the start of the next one
    previous_end = _window(groups[number - 2], now)[1] if number >= 2 else None
    next_start = _window(groups[number], now)[0] if number < len(groups) else None
    if any(run["active"] for run in runs):
        notes.append("This flight is still running: the replay ends at the moment it was opened.")
    plan_aircraft = {item.uav_id: item for item in (plan.aircraft if plan is not None else [])}
    run_ids = {run["id"] for run in runs}
    aircraft_ids = sorted(set(plan_aircraft) | {run["aircraft_id"] for run in runs}, key=lambda item: (len(item), item))

    # flown tracks
    tracks: dict[str, list[list[Any]]] = {}
    for sample in flight_track_samples(deployment_id, execution_ids=[run["id"] for run in runs]):
        tracks.setdefault(sample["aircraft_id"], []).append([sample["at"], sample["latitude"], sample["longitude"], sample["relative_altitude_m"], sample["execution_id"]])
    if runs and not tracks:
        notes.append("No flown positions were recorded for this flight (positions are recorded only for flights flown since the flight recorder was added). "
                     "The map shows the PLANNED routes only.")

    # executor events: flight events, and each aircraft's arming time (the anchor of its attack clock)
    flight_events: list[dict[str, Any]] = []
    armed_at: dict[str, datetime] = {}
    for run in runs:
        for event in list_mission_execution_events(run["id"], limit=None):
            if event["type"] in FLIGHT_EVENT_TYPES:
                flight_events.append({"at": event["occurred_at"], "aircraft_id": run["aircraft_id"], "run_id": run["id"], "type": event["type"], "message": event["message"]})
            if event["type"] == "armed" and run["aircraft_id"] not in armed_at:
                armed_at[run["aircraft_id"]] = _parse(event["occurred_at"]) or start
    flight_events.sort(key=lambda item: item["at"])

    # story: level changes (and the runtime routes of hand-overs / resumes)
    levels: list[dict[str, Any]] = []
    runtime_routes: list[dict[str, Any]] = []
    stored = operator_state_for(deployment_id)
    window_start = max(start - timedelta(seconds=60), previous_end) if previous_end else start - timedelta(seconds=60)
    window_end = min(end + timedelta(minutes=15), next_start) if next_start else end + timedelta(minutes=15)
    for row in stored:
        data = row["data"]
        if row["kind"] == "story" and isinstance(data, dict) and str(data.get("kind", "")).startswith("level_"):
            level = str(data["kind"])[len("level_"):]
            stamp = _parse(data.get("at"))
            if level in LEVELS and stamp is not None and window_start <= stamp <= window_end:
                levels.append({"at": data.get("at"), "aircraft_id": data.get("aircraft_id"), "level": level, "probability": (data.get("data") or {}).get("probability"),
                               "tier": (data.get("data") or {}).get("tier"), "text": data.get("text")})
        elif row["kind"] == "flown" and isinstance(data, dict) and data.get("run_id") in run_ids:
            route = ((data.get("aircraft") or {}).get("route") or {}).get("waypoints") or []
            runtime_routes.append({"aircraft_id": row["key"], "run_id": data["run_id"], "covering": data.get("covering"), "source": "planned_at_runtime",
                                   "waypoints": [{"latitude": w["latitude"], "longitude": w["longitude"], "altitude_m": w.get("altitude_m"), "action": w.get("action")} for w in route]})
    levels.sort(key=lambda item: item["at"] or "")
    if runs and not levels:
        notes.append("No threat-level change was recorded for this flight. Levels are recorded on the server while a run is active (before this feature, only while "
                     "Mission Control was open), and only when the threat monitor produced an assessment: without a trained detector model it produces none.")

    # operator actions from the audit log (it has no deployment column: matched by time window, aircraft, run or deployment id)
    actions: list[dict[str, Any]] = []
    injections: list[dict[str, Any]] = []
    for entry in audit_events_between(window_start, window_end, event_types=tuple(ACTION_TYPES) + ("attack_injection_started", "attack_injection_ended")):
        meta = entry["metadata"] or {}
        if entry["event_type"].startswith("attack_injection"):
            for attack in meta.get("attacks") or []:
                if attack.get("aircraft") in aircraft_ids:
                    injections.append({"at": entry["at"], "aircraft_id": attack["aircraft"], "type": attack.get("type"), "event": entry["event_type"], "experiment_id": entry["target_id"]})
            if entry["event_type"] == "attack_injection_ended":
                injections.append({"at": entry["at"], "aircraft_id": None, "event": entry["event_type"], "experiment_id": entry["target_id"]})
            continue
        target = entry["target_id"]
        belongs = (entry["target_type"] == "aircraft" and target in aircraft_ids) or target in run_ids or target == deployment_id or meta.get("execution_id") in run_ids
        if not belongs:
            continue
        kind = ACTION_TYPES[entry["event_type"]]
        if kind == "response":
            kind = RESPONSE_KIND.get(str(meta.get("action")), "response")
        aircraft = target if entry["target_type"] == "aircraft" else next((run["aircraft_id"] for run in runs if run["id"] == target), None)
        actions.append({"at": entry["at"], "kind": kind, "event_type": entry["event_type"], "aircraft_id": aircraft, "outcome": entry["outcome"], "by": entry["actor_name"],
                        "text": entry["reason"], "taker": meta.get("taker")})

    # attacks: the Attack Lab run record of this flight when there is one, else the server's injection audit entries
    attacks: list[dict[str, Any]] = []
    for result in experiment_results_between(start - timedelta(minutes=1), window_end):
        record = result.get("result") or {}
        if record.get("kind") != "live_run" or record.get("deployment_id") != deployment_id or record.get("execution_id") not in run_ids:
            continue
        for attack in record.get("attacks") or []:
            aircraft = attack.get("target_aircraft")
            anchor = armed_at.get(aircraft)
            if anchor is None or not attack.get("reached"):
                continue
            begin = anchor + timedelta(seconds=float(attack["start_s"]))
            finish = begin + timedelta(seconds=float(attack["duration_s"]))
            attacks.append({"aircraft_id": aircraft, "type": attack.get("type"), "magnitude": attack.get("magnitude"), "start_at": _iso(begin), "end_at": _iso(finish),
                            "fully_run": attack.get("fully_run"), "outcome": attack.get("outcome"), "experiment": result.get("experiment_name"),
                            "source": "attack_lab_record", "how": "scheduled on the aircraft's attack clock (its arming time + start_s)"})
    if not attacks:
        open_starts: dict[str, dict[str, Any]] = {}
        for item in injections:
            if item["event"] == "attack_injection_started":
                open_starts[item["aircraft_id"]] = item
            elif item["aircraft_id"] is None:
                for aircraft, began in list(open_starts.items()):
                    attacks.append({"aircraft_id": aircraft, "type": began.get("type"), "start_at": began["at"], "end_at": item["at"], "source": "audit",
                                    "how": "when the server noticed the injection start and end (within about a second)"})
                    open_starts.pop(aircraft, None)
        for aircraft, began in open_starts.items():
            attacks.append({"aircraft_id": aircraft, "type": began.get("type"), "start_at": began["at"], "end_at": None, "source": "audit",
                            "how": "start noticed by the server; no end was recorded (the flight ended first)"})
    if any(run["aircraft_id"] for run in runs) and armed_at and flight_events:
        notes.append("Executor event times (armed, take-off, landing) come from the simulator host's clock; positions, levels and actions from the backend's clock.")

    aircraft_rows = []
    for aircraft_id in aircraft_ids:
        item = plan_aircraft.get(aircraft_id)
        planned = [] if item is None or item.route is None else [{"latitude": w.latitude, "longitude": w.longitude, "altitude_m": w.altitude_m, "action": w.action} for w in item.route.waypoints]
        aircraft_rows.append({
            "aircraft_id": aircraft_id, "planned_role": None if item is None else item.role, "in_plan": item is not None,
            "planned_route": planned, "planned_route_source": "planned",
            "runs": [{"id": run["id"], "state": run["state"], "reason": run["reason"], "started_at": run["created_at"], "finished_at": run["finished_at"]}
                     for run in runs if run["aircraft_id"] == aircraft_id],
            "track": tracks.get(aircraft_id, []), "track_source": "flown"})
    return {"deployment_id": deployment_id, "flight": number, "flights_of_mission": len(groups), "title": deployment.get("scenario_title"), "version": deployment.get("scenario_version_number"),
            "start_at": _iso(start), "end_at": _iso(end), "aircraft": aircraft_rows, "runtime_routes": runtime_routes, "levels": levels, "actions": actions,
            "attacks": attacks, "flight_events": flight_events, "notes": notes, "simulation_only": True}
