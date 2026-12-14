"""Task reallocation: a PROPOSAL to share a lost aircraft's remaining waypoints among healthy aircraft, executed only after an operator approves it.

Software-only (PX4 SITL). Nothing here runs on its own:
  * GET  /api/mission-control/aircraft/{id}/reallocation-proposal   computes a proposal (read-only: nothing is commanded, nothing is stored)
  * POST /api/mission-control/aircraft/{id}/reallocation            an operator approves THAT proposal (its fingerprint); a background job then
                                                                    runs it with visible steps, reusing the hand-over job (app/handover.py)
The approved plan version is never changed: every taker gets a RUNTIME copy of its route (like a hand-over), shown dashed on the map.

The rules (simple and explainable; shown to the operator with every proposal):
  1. Tasks: the lost aircraft's remaining waypoints from the one it was flying to, without its take-off and landing. A payload release
     point is never reassigned (the payload is on the lost aircraft): it is listed as not covered.
  2. Takers: ready aircraft only (live link, 3D fix, battery at or above the hand-over minimum, a position, not busy, not covering anyone,
     not itself at Suspected or above). Standby aircraft first, then primary / decoy aircraft whose plan allows reassignment (`reassignable`),
     each group nearest first. At most MAX_TAKERS.
  3. The tasks are cut into k = min(MAX_TAKERS, tasks, takers) runs of consecutive waypoints of about equal length. Each run, in route order,
     goes to the taker for which it adds the least distance, inserted as a block at the cheapest place of that taker's own remaining route
     (greedy, cheapest insertion; a taker may get more than one run). A taker keeps all of its own waypoints and its own landing; one with no
     route of its own lands back where it started.
  4. Inserted waypoints are flown at the TAKER's own altitude and speed (aircraft keep their altitude layers).
  5. A run is not given to a taker if the new route would need more than MAX_ITEMS mission items, exceed the planning distance, or take longer
     than the ENDURANCE ESTIMATE (battery % x the planning endurance MP_MAX_FLIGHT_MINUTES; an estimate, not a battery model). Then it goes to
     the next best taker, or it is listed as not covered.
  6. Spacing: a static check warns when an inserted waypoint is within SPACING_WARN_M horizontally and SPACING_ALT_M vertically of another
     taker's waypoint or of the lost aircraft's position. It is a warning only; it does not change the proposal.

`TRINETRA_REALLOCATION` (on by default): "off" disables both endpoints.
"""
from __future__ import annotations

import hashlib
import json
import os
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from . import handover
from .auth_routes import require_csrf, require_permission
from .authorization import Permission
from .config import MP_MAX_FLIGHT_DISTANCE_M, MP_MAX_FLIGHT_MINUTES
from .mission_execution.items import MAX_ITEMS, MissionItemsError, build_mission
from .mission_planning.geometry import distance_m
from .persistence.database import active_mission_execution
from .research import suggestions
from .security import AuthContext

router = APIRouter()
MAX_TAKERS = 3
SPACING_WARN_M = 30.0
SPACING_ALT_M = 5.0
TAKER_SWITCH_S = 8.0           # rough time for a taker to accept a new route (measured in the hand-over runs); shown, not used by the rules
RULES = [
    "Tasks are the lost aircraft's remaining waypoints from the one it was flying to (no take-off, no landing). Payload release points are never reassigned.",
    "Takers are ready aircraft only, standby first, then primary/decoy aircraft whose plan allows reassignment; nearest first; at most 3.",
    "The tasks are cut into up to 3 runs of consecutive waypoints. Each run goes to the taker for which it adds the least distance, inserted where it costs least in that taker's own route.",
    "Takers keep all their own waypoints and their own landing. Inserted waypoints are flown at the taker's own altitude and speed.",
    "A run is not given to a taker whose new route would exceed the mission item limit, the planning distance, or its endurance ESTIMATE (battery % x planning endurance).",
    "Spacing is checked statically (30 m horizontally, 5 m vertically): a warning only.",
]


def enabled() -> bool:
    return os.environ.get("TRINETRA_REALLOCATION", "on").strip().lower() not in ("0", "off", "false", "no", "disabled")


def _oc():
    from . import operator_control
    return operator_control


# ---------------------------------------------------------------------------------------------------- pure planning
def _point(waypoint: Any) -> tuple[float, float]:
    return (float(waypoint.latitude), float(waypoint.longitude))


def path_length(points: list[tuple[float, float]]) -> float:
    return float(sum(distance_m(a, b) for a, b in zip(points, points[1:])))


def split_runs(count: int, parts: int) -> list[tuple[int, int]]:
    """`count` consecutive tasks cut into `parts` runs of about equal length: [(start, end_exclusive)]."""
    parts = max(1, min(parts, count))
    edges = [round(i * count / parts) for i in range(parts + 1)]
    return [(edges[i], edges[i + 1]) for i in range(parts) if edges[i + 1] > edges[i]]


def cheapest_insertion(route: list[tuple[float, float]], block: list[tuple[float, float]]) -> tuple[int, float]:
    """Where a block of points costs least between two consecutive points of `route` (never after its last point, the landing): (gap index, extra m)."""
    inner = path_length(block)
    best = (0, float("inf"))
    for j in range(len(route) - 1):
        extra = distance_m(route[j], block[0]) + inner + distance_m(block[-1], route[j + 1]) - distance_m(route[j], route[j + 1])
        if extra < best[1] - 1e-9:
            best = (j, extra)
    return best


def plan_allocation(tasks: list[dict[str, Any]], takers: list[dict[str, Any]], max_takers: int = MAX_TAKERS) -> dict[str, Any]:
    """Greedy allocation (rules 3 and 5). `tasks`: [{"index", "point", ...}] in route order. `takers`: in preference order, each
    {"aircraft_id", "route": [points from its position to its landing], "speed_mps", "endurance_s", "max_items_left", "max_distance_m"}.
    Returns runs with their taker, insertion gap and extra distance, plus the runs no taker could fly."""
    pool = takers[:max_takers]
    routes = {taker["aircraft_id"]: list(taker["route"]) for taker in pool}
    added = {taker["aircraft_id"]: 0 for taker in pool}
    inserted: dict[str, list[tuple[int, int, int]]] = {taker["aircraft_id"]: [] for taker in pool}   # (gap in the CURRENT route, run start, run end)
    runs = split_runs(len(tasks), min(max_takers, len(tasks), len(pool))) if pool and tasks else []
    out, uncovered = [], []
    for start, end in runs:
        block = [task["point"] for task in tasks[start:end]]
        options = []
        for order, taker in enumerate(pool):
            key = taker["aircraft_id"]
            gap, extra = cheapest_insertion(routes[key], block)
            new_length = path_length(routes[key]) + extra
            reasons = []
            if added[key] + (end - start) > taker["max_items_left"]:
                reasons.append(f"more than the {MAX_ITEMS} mission items a route may have")
            if new_length > taker["max_distance_m"]:
                reasons.append(f"longer than the planning distance limit ({taker['max_distance_m'] / 1000:.0f} km)")
            if new_length / max(taker["speed_mps"], 0.1) > taker["endurance_s"]:
                reasons.append(f"longer than its endurance estimate ({taker['endurance_s'] / 60:.0f} min)")
            options.append((extra, order, key, gap, reasons))
        feasible = sorted((option for option in options if not option[4]), key=lambda item: (item[0], item[1]))
        if not feasible:
            uncovered.append({"start": start, "end": end, "why": "; ".join(f"{key}: {', '.join(reasons)}" for _e, _o, key, _g, reasons in options)})
            continue
        extra, _order, key, gap, _reasons = feasible[0]
        routes[key][gap + 1:gap + 1] = block
        added[key] += end - start
        out.append({"start": start, "end": end, "taker": key, "gap": gap, "extra_m": round(extra, 1)})
    return {"runs": out, "uncovered_runs": uncovered, "routes": routes}


def tasks_from(waypoints: list[Any], from_index: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Rule 1: the remaining waypoints that can be reassigned, and those that cannot (payload release points)."""
    tasks, not_covered = [], []
    for index, waypoint in list(enumerate(waypoints))[from_index:]:
        if waypoint.action in ("takeoff", "land"):
            continue
        if waypoint.action == "payload_release_point":
            not_covered.append({"waypoint_number": index + 1, "why": "a payload release point is never reassigned (the payload is on the lost aircraft)"})
            continue
        tasks.append({"index": index, "waypoint_number": index + 1, "point": _point(waypoint), "altitude_m": waypoint.altitude_m, "hover_s": waypoint.hover_s, "action": waypoint.action})
    return tasks, not_covered


def fingerprint(lost: str, rejoin_index: int, task_indices: list[int], pool: list[str], runs: list[dict[str, Any]]) -> str:
    """The structure of a proposal (who takes which waypoints, inserted where): positions move, so they are not part of it."""
    shape = {"lost": lost, "from": rejoin_index, "tasks": task_indices, "pool": pool, "runs": [[run["start"], run["end"], run["taker"], run["gap"]] for run in runs]}
    return hashlib.sha256(json.dumps(shape, sort_keys=True).encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------------------------------- the proposal from live state
def _cruise(plan: Any) -> tuple[Optional[float], Optional[float]]:
    """(altitude, speed) of an aircraft plan: its own settings, else the median of its route's cruise waypoints."""
    altitude, speed = getattr(plan, "altitude_m", None), getattr(plan, "speed_mps", None)
    points = [w for w in (plan.route.waypoints if plan is not None and plan.route is not None else []) if w.action not in ("takeoff", "land")]
    if points:
        altitudes = sorted(w.altitude_m for w in points)
        speeds = sorted(w.speed_mps for w in points)
        altitude = altitude or altitudes[len(altitudes) // 2]
        speed = speed or speeds[len(speeds) // 2]
    return altitude, speed


def _threatened(context: AuthContext) -> dict[str, float]:
    oc = _oc()
    out = {}
    for row in oc._live_rows(context):
        probability = oc.monitor_probability(row.get("assessment"))
        if probability is not None:
            out[row["aircraft_id"]] = probability
    return out


def build_proposal(context: AuthContext, aircraft_id: str, deployment_id: str) -> dict[str, Any]:
    oc = _oc()
    deployment, _scenario, plan, roles, lost_plan, run, progress, lost_vehicle, rejoin = oc._reassign_context(context, aircraft_id, deployment_id)
    waypoints = list(lost_plan.route.waypoints)
    tasks, not_covered = tasks_from(waypoints, rejoin["index"])
    if not tasks:
        raise oc._error(409, "nothing_to_reallocate", f"{aircraft_id} has no remaining waypoints that can be reassigned" + (" (only payload release points are left)." if not_covered else "."))
    first = tasks[0]["point"]
    in_plan = {item.uav_id: item for item in plan.aircraft}
    threatened = _threatened(context)
    candidates, excluded = [], []
    for row in oc.candidate_rows(context, deployment["id"], aircraft_id, first):
        taker = row["aircraft_id"]
        why = list(row["not_ready_reasons"])
        role = row["role"]
        taker_plan = in_plan.get(taker)
        if role in ("primary", "decoy") and taker_plan is not None and not taker_plan.reassignable:
            why.append("its plan does not allow reassignment")
        level = suggestions.level_for(threatened.get(taker))
        if level in ("suspected", "confirmed"):
            why.append(f"its own threat level is {suggestions.HEADLINES[level]}")
        if why:
            excluded.append({"aircraft_id": taker, "why": why})
            continue
        candidates.append(row)
    # standby (and aircraft outside the plan, which can only be standby) first, then primary/decoy; nearest first within each group
    candidates.sort(key=lambda row: (row["role"] not in ("standby", None), row["distance_from_task_m"] if row["distance_from_task_m"] is not None else 1e12, row["aircraft_id"]))
    takers, info = [], {}
    for row in candidates:
        taker = row["aircraft_id"]
        vehicle = oc._vehicle(taker)
        position = oc._position(vehicle)
        taker_plan = in_plan.get(taker)
        airborne = bool(oc._is_airborne(vehicle))
        taker_run = active_mission_execution(taker)
        own: list[Any] = []
        if taker_run is not None and taker_plan is not None:
            try:
                flying = oc._own_route(plan, taker, deployment["id"])
                _active, taker_progress = oc._progress_of(deployment["id"], taker)
                own_rejoin = oc.rejoin_point(list(flying.route.waypoints), position, taker_progress.get("route_current"), own_next_only=True)
                own = [w for w in list(flying.route.waypoints)[own_rejoin["index"]:] if w.action != "takeoff"]
            except HTTPException:
                own = []
        altitude, speed = _cruise(taker_plan)
        if airborne:
            relative = ((vehicle or {}).get("position") or {}).get("relative_altitude_m")
            altitude = altitude or (float(relative) if isinstance(relative, (int, float)) else None)
        altitude = float(altitude or tasks[0]["altitude_m"])
        speed = float(speed or waypoints[min(rejoin["index"], len(waypoints) - 1)].speed_mps)
        battery = row["battery_percent"]
        endurance_s = (float(battery) / 100.0) * MP_MAX_FLIGHT_MINUTES * 60.0 if isinstance(battery, (int, float)) else 0.0
        route = [position] + [_point(w) for w in own] if own else [position, position]   # no route of its own: it lands back where it starts
        takers.append({"aircraft_id": taker, "route": route, "speed_mps": speed, "endurance_s": endurance_s, "max_items_left": MAX_ITEMS - 2 * (len(own) + 2),
                       "max_distance_m": float(MP_MAX_FLIGHT_DISTANCE_M)})
        info[taker] = {"row": row, "plan": taker_plan, "own": own, "airborne": airborne, "run": taker_run, "altitude_m": altitude, "speed_mps": speed,
                       "position": position, "relative_altitude_m": ((vehicle or {}).get("position") or {}).get("relative_altitude_m")}
    if not takers:
        raise oc._error(409, "no_takers", f"No aircraft is ready to take over {aircraft_id}'s waypoints.", excluded=excluded)
    allocation = plan_allocation(tasks, takers)
    pool = [taker["aircraft_id"] for taker in takers[:MAX_TAKERS]]
    assignments = _assignments(aircraft_id, lost_plan, roles, tasks, allocation, takers, info)
    uncovered = not_covered + [{"waypoint_number": f"{tasks[item['start']]['waypoint_number']}-{tasks[item['end'] - 1]['waypoint_number']}", "why": item["why"]}
                               for item in allocation["uncovered_runs"]]
    lost_position = oc._position(lost_vehicle)
    lost_altitude = ((lost_vehicle or {}).get("position") or {}).get("relative_altitude_m")
    warnings = spacing_warnings(assignments, aircraft_id, lost_position, lost_altitude)
    total_extra = sum(item["extra_distance_m"] for item in assignments)
    return {
        "aircraft_id": aircraft_id, "deployment_id": deployment["id"], "lost_role": roles.get(aircraft_id), "run_state": (run or {}).get("state"),
        "rejoin": rejoin, "tasks": [{k: task[k] for k in ("waypoint_number", "action", "hover_s")} for task in tasks],
        "fingerprint": fingerprint(aircraft_id, rejoin["index"], [task["index"] for task in tasks], pool, allocation["runs"]),
        "assignments": assignments, "not_covered": uncovered, "excluded": excluded, "considered": pool, "warnings": warnings,
        "totals": {"extra_distance_m": round(total_extra, 1), "waypoints_assigned": sum(len(item["waypoints_taken"]) for item in assignments),
                   "waypoints_total": len(tasks) + len(not_covered),
                   "finish_estimate_s": max((item["route_time_s"] for item in assignments), default=None)},
        "rules": RULES, "status": "proposal", "approved": False,
        "note": ("A PROPOSAL only: nothing has been sent to any aircraft. Approving it starts a background job with visible steps; the approved plan version "
                 "is never changed (each taker gets a runtime copy of its route)."),
        "original_choices": [{"value": "hold", "label": "Hold (pause the mission)"}, {"value": "return_to_launch", "label": "Return to launch"},
                             {"value": "land", "label": "Land here"}, {"value": "as_is", "label": "Leave it as it is"}],
        "simulation_only": True,
    }


def _assignments(lost: str, lost_plan: Any, roles: dict[str, Any], tasks: list[dict[str, Any]], allocation: dict[str, Any], takers: list[dict[str, Any]],
                 info: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Per taker: which waypoints it takes, where they are inserted, and the merged route (as waypoint dicts for the map and for the derived plan)."""
    by_taker: dict[str, list[dict[str, Any]]] = {}
    for run in allocation["runs"]:
        by_taker.setdefault(run["taker"], []).append(run)
    out = []
    for taker in [t["aircraft_id"] for t in takers if t["aircraft_id"] in by_taker]:
        facts = info[taker]
        runs = by_taker[taker]
        # rebuild the merged route in order: the taker's own waypoints with each run's block inserted in its gap (gaps refer to the route at that time)
        route_items: list[dict[str, Any]] = [{"kind": "start", "point": facts["position"]}]
        route_items += [{"kind": "own", "waypoint": w, "point": _point(w)} for w in facts["own"]] if facts["own"] else [{"kind": "home", "point": facts["position"]}]
        for run in runs:
            block = [{"kind": "task", "task": task, "point": task["point"]} for task in tasks[run["start"]:run["end"]]]
            route_items[run["gap"] + 1:run["gap"] + 1] = block
        speed, altitude = facts["speed_mps"], facts["altitude_m"]
        waypoints = []
        for item in route_items:
            if item["kind"] == "start":
                start_altitude = facts["relative_altitude_m"] if facts["airborne"] and isinstance(facts["relative_altitude_m"], (int, float)) and facts["relative_altitude_m"] > 1 else altitude
                waypoints.append({"latitude": item["point"][0], "longitude": item["point"][1], "altitude_m": max(2.0, float(start_altitude)), "speed_mps": speed, "hover_s": 0.0, "action": "takeoff", "inserted": False})
            elif item["kind"] == "own":
                w = item["waypoint"]
                waypoints.append({"latitude": w.latitude, "longitude": w.longitude, "altitude_m": w.altitude_m, "speed_mps": w.speed_mps, "hover_s": w.hover_s, "action": w.action, "inserted": False})
            elif item["kind"] == "home":
                waypoints.append({"latitude": item["point"][0], "longitude": item["point"][1], "altitude_m": altitude, "speed_mps": speed, "hover_s": 0.0, "action": "land", "inserted": False})
            else:
                task = item["task"]
                waypoints.append({"latitude": task["point"][0], "longitude": task["point"][1], "altitude_m": altitude, "speed_mps": speed, "hover_s": task["hover_s"],
                                  "action": "hover" if task["action"] == "hover" else "waypoint", "inserted": True, "from_waypoint": task["waypoint_number"]})
        points = [(w["latitude"], w["longitude"]) for w in waypoints]
        before = path_length([facts["position"]] + [_point(w) for w in facts["own"]]) if facts["own"] else 0.0
        length = path_length(points)
        extra = length - before
        taken = [w["from_waypoint"] for w in waypoints if w.get("inserted")]
        hover = sum(w["hover_s"] for w in waypoints if w.get("inserted"))
        route_time = length / max(speed, 0.1) + sum(w["hover_s"] for w in waypoints)
        taker_row = facts["row"]
        endurance = next(t["endurance_s"] for t in takers if t["aircraft_id"] == taker)
        out.append({"taker": taker, "role": taker_row["role"], "new_role": taker_row["role"] if taker_row["role"] in ("primary", "decoy") else (roles.get(lost) or "primary"),
                    "state": taker_row["state"], "battery_percent": taker_row["battery_percent"], "has_own_route": bool(facts["own"]),
                    "waypoints_taken": taken, "runs": [{"from_waypoint": tasks[run["start"]]["waypoint_number"], "to_waypoint": tasks[run["end"] - 1]["waypoint_number"],
                                                        "inserted_after": _gap_label(route_items, run, tasks), "extra_m": run["extra_m"]} for run in runs],
                    "altitude_m": round(altitude, 1), "speed_mps": round(speed, 1), "extra_distance_m": round(extra, 1),
                    "extra_time_s": round(extra / max(speed, 0.1) + hover, 1), "route_length_m": round(length, 1), "route_time_s": round(route_time, 1),
                    "endurance_estimate_s": round(endurance, 0), "endurance_note": "estimate: battery % x planning endurance, not a battery model",
                    "switch_time_s_estimate": TAKER_SWITCH_S, "route": waypoints})
    return out


def _gap_label(route_items: list[dict[str, Any]], run: dict[str, Any], tasks: list[dict[str, Any]]) -> str:
    first = tasks[run["start"]]["waypoint_number"]
    for position, item in enumerate(route_items):
        if item["kind"] == "task" and item["task"]["waypoint_number"] == first:
            before = route_items[position - 1] if position else None
            if before is None or before["kind"] == "start":
                return "its current position"
            if before["kind"] == "own":
                return f"its own waypoint {before['waypoint'].seq + 1}"
            if before["kind"] == "task":
                return f"waypoint {before['task']['waypoint_number']} of the lost route"
            return "its start"
    return "-"


def spacing_warnings(assignments: list[dict[str, Any]], lost: str, lost_position: Optional[tuple[float, float]], lost_altitude: Any) -> list[str]:
    """Rule 6: static closeness of inserted waypoints to other takers' waypoints and to where the lost aircraft is. Warnings only."""
    warnings = []
    for i, item in enumerate(assignments):
        inserted = [w for w in item["route"] if w.get("inserted")]
        for w in inserted:
            if lost_position is not None:
                horizontal = distance_m((w["latitude"], w["longitude"]), lost_position)
                vertical = abs(w["altitude_m"] - float(lost_altitude)) if isinstance(lost_altitude, (int, float)) else 0.0
                if horizontal < SPACING_WARN_M and vertical < SPACING_ALT_M:
                    warnings.append(f"{item['taker']}'s inserted waypoint (from {lost}'s waypoint {w['from_waypoint']}) is {horizontal:.0f} m from where {lost} is now, "
                                    f"{vertical:.0f} m apart in altitude.")
            for other in assignments[i + 1:]:
                for v in other["route"]:
                    if v["action"] == "takeoff":
                        continue
                    horizontal = distance_m((w["latitude"], w["longitude"]), (v["latitude"], v["longitude"]))
                    if horizontal < SPACING_WARN_M and abs(w["altitude_m"] - v["altitude_m"]) < SPACING_ALT_M:
                        warnings.append(f"{item['taker']} and {other['taker']} have waypoints {horizontal:.0f} m apart at about the same altitude "
                                        f"({w['altitude_m']:.0f} m / {v['altitude_m']:.0f} m).")
                        break
    return sorted(set(warnings))


# ---------------------------------------------------------------------------------------------------- the job (reuses the hand-over job)
class ReallocationJob(handover.HandoverJob):
    KIND = "reallocation"
    NOUN = "Reallocation"

    def __init__(self, *, request: Request, context: AuthContext, deployment: dict[str, Any], aircraft_id: str, original: str, roles: dict[str, Any],
                 rejoin: dict[str, Any], run: Optional[dict[str, Any]], proposal: dict[str, Any], derived: dict[str, Any], facts: dict[str, dict[str, Any]]):
        takers = [item["taker"] for item in proposal["assignments"]]
        super().__init__(request=request, context=context, deployment=deployment, aircraft_id=aircraft_id, taker=", ".join(takers), original=original, roles=roles,
                         rejoin=rejoin, run=run, taker_run=None, taker_plan=None, taker_airborne=False, derived=None, chosen={"state": "several"})
        self.takers = takers
        self.proposal, self.derived_by_taker, self.facts = proposal, derived, facts
        self.started_by_taker: dict[str, dict[str, Any]] = {}
        steps = [("checks", "Checks before any command")]
        for taker in takers:
            steps += [(f"release_{taker}", f"Release {taker}'s own run"), (f"start_{taker}", f"Start {taker} on its merged route"), (f"flying_{taker}", f"{taker} flying its merged route")]
        steps += [("command_original", "Command the lost aircraft"), ("roles", "Update roles and record the reallocation"),
                  ("original_safe", "Lost aircraft confirmed safe"), ("land_fallback", "Land fallback (only if Return / Land is not confirmed)")]
        self.steps = [{"key": key, "label": label, "status": "pending", "detail": "", "started_at": None, "finished_at": None} for key, label in steps]
        self.detail = {"takers": takers, "original": original, "fingerprint": proposal["fingerprint"], "handover_job": self.id, "kind": "reallocation",
                       "assignments": [{k: item[k] for k in ("taker", "waypoints_taken", "extra_distance_m", "altitude_m")} for item in proposal["assignments"]]}

    def view(self) -> dict[str, Any]:
        out = super().view()
        out["assignments"] = [{k: item[k] for k in ("taker", "role", "new_role", "waypoints_taken", "extra_distance_m", "extra_time_s", "altitude_m")} for item in self.proposal["assignments"]]
        out["fingerprint"] = self.proposal["fingerprint"]
        return out

    def run_handover(self) -> dict[str, Any]:
        """Stage A for several takers: release, start and confirm each taker in turn. The lost aircraft is commanded only after every taker flies."""
        oc = self._oc()
        from . import execution_routes as execution
        from . import operator_state, research_routes
        from .persistence.database import update_mission_execution
        from .research import continuity
        from .telemetry.mission_executor import invoke_mission_executor

        request, context, deployment, lost = self.request, self.context, self.deployment, self.aircraft_id
        switched: list[str] = []
        current = "checks"
        try:
            for taker in self.takers:
                facts = self.facts[taker]
                current = f"release_{taker}"
                taker_run = active_mission_execution(taker)
                if taker_run is not None:
                    self.step(current, "running", f"{taker} flies its own run; holding it and ending that run (its waypoints are in the merged route).")
                    taker_run = execution.sync_execution(taker_run, force=True)
                    if taker_run.get("state") not in ("paused",):
                        execution._control("pause", taker_run["id"], request, context)
                    ended = invoke_mission_executor("end", instance=taker_run["instance_number"], timeout_seconds=20)
                    if ended.get("failure"):
                        raise oc._error(502, "taker_release_failed", f"{taker}'s current run could not be released: {ended['failure']}")
                    update_mission_execution(taker_run["id"], state="aborted", reason=f"Released so {taker} could fly its merged route (reallocation of {lost}'s waypoints).", finished=True)
                    self.step(current, "ok", f"{taker}'s own run was ended; PX4 holds it until the merged route is sent.")
                else:
                    self.step(current, "skipped", f"{taker} has no run of its own.")
                current = f"start_{taker}"
                derived = self.derived_by_taker[taker]
                self.step(current, "running", f"Uploading {len(derived.route.waypoints)} waypoints to {taker} ({len(self.facts[taker]['taken'])} of them from {lost}).")
                started = execution._start_one(request, context, deployment, derived, in_air=facts["airborne"])
                self.started_by_taker[taker] = started
                with oc._lock:
                    oc._flown[(deployment["id"], taker)] = {"run_id": started["id"], "aircraft": derived, "covering": lost, "kind": "reallocation"}
                operator_state.save_flown(deployment["id"], taker, started["id"], derived, covering=lost)
                switched.append(taker)
                self.step(current, "ok", f"Run {started['id'][:8]} started {'from the air' if facts['airborne'] else 'with a take-off at its own position'}.")
                current = f"flying_{taker}"
                self.step(current, "running", f"Waiting up to {oc.RUN_START_WAIT_S:g} s for {taker}'s run to be executing.")
                began = handover._now()
                flying, state, reason = oc._await_executing(started["id"])
                if not flying and state not in ("failed", "aborted", "completed") and self._stale(taker):
                    self.step(current, "running", f"{taker}'s telemetry is stale and its run is still {state}; waiting up to {handover.STALE_EXTRA_S:g} s more.")
                    flying, state, reason = oc._await_executing(started["id"], handover.STALE_EXTRA_S, tolerate_link_lost=True)
                if not flying:
                    raise oc._error(502, "taker_not_flying", f"{taker}'s merged route did not start flying ({state}): {reason}")
                self.step(current, "ok", f"{taker}'s run is {state} (after {handover._now() - began:.0f} s).")
        except HTTPException as error:
            message = handover._message(error)
            self.step(current, "failed", message)
            kept = (f" {', '.join(switched)} already fl{'ies' if len(switched) == 1 else 'y'} the merged route (its own waypoints included), so nothing of "
                    f"{'its' if len(switched) == 1 else 'their'} own mission is lost.") if switched else ""
            for item in self.steps:
                if item["status"] == "pending":
                    self.step(item["key"], "skipped", f"Not done: {current.split('_', 1)[1] if '_' in current else 'a taker'} did not start, so {lost} was not changed.")
            oc._audit(request, context, "reallocation", lost, "refused" if not switched else "partial", f"Stopped: {message}.{kept}", {**self.detail, "switched": switched})
            oc.story_add(deployment["id"], "operator_reallocation_failed", f"{context.user.full_name}'s reallocation of {lost}'s waypoints stopped: {message} {lost} was not changed.{kept}",
                         aircraft=lost, by=context.user.full_name, data={**self.detail, "switched": switched})
            code = (error.detail or {}).get("code", "taker_start_failed") if isinstance(error.detail, dict) else "taker_start_failed"
            self.error = {"code": code, "message": f"The reallocation stopped: {message} Nothing was changed on {lost}.{kept}", "switched": switched}
            self.result = {"outcome": "stopped", "switched": switched}
            self._finish("failed", self.error["message"])
            raise HTTPException(status_code=error.status_code, detail=dict(self.error)) from error

        self.step("command_original", "running", f"Sending {self.original.replace('_', ' ')} to {lost}.")
        run = self.run
        try:
            if self.original == "hold":
                if run is not None and run.get("state") != "paused":
                    execution._control("pause", run["id"], request, context)
                original_result = f"{lost} is holding"
            elif self.original == "return_to_launch":
                if run is not None:
                    execution._control("abort", run["id"], request, context)
                    original_result = f"{lost} was sent back to launch"
                else:
                    self.command_failed = f"{lost} has no active run, so Return to launch could not be sent through it"
                    original_result = f"{lost} could not be sent back to launch: it has no active run"
            elif self.original == "land":
                execution.land_aircraft(lost, execution.LandRequest(confirm=True), request, context, context)
                original_result = f"{lost} is landing where it is"
            else:
                original_result = f"{lost} was left as it is"
        except HTTPException as error:
            self.command_failed = handover._message(error)
            original_result = f"{lost} could not be put in the state you chose ({self.original.replace('_', ' ')}): {self.command_failed}"
        self.step("command_original", "failed" if self.command_failed else ("skipped" if self.original == "as_is" else "ok"), original_result)

        self.step("roles", "running")
        changes = {lost: "standby"}
        for item in self.proposal["assignments"]:
            changes[item["taker"]] = item["new_role"]
        operator_state.set_roles(deployment["id"], changes)
        research_routes._roles_cache.clear()
        for taker in self.takers:
            # the same follow-up checks as a hand-over (each taker flying and progressing; the lost aircraft safe)
            continuity.watch("handover", lost, taker, deployment["id"], (run or {}).get("id"), self.started_by_taker[taker]["id"], context.user.full_name)
        shares = "; ".join(f"{item['taker']} took waypoints {', '.join(str(n) for n in item['waypoints_taken'])}" for item in self.proposal["assignments"])
        message = f"{lost}'s remaining waypoints were shared: {shares}; {original_result}."
        oc.story_add(deployment["id"], "operator_reallocation", f"{context.user.full_name} approved the reallocation: {message}", aircraft=lost, by=context.user.full_name, data=self.detail)
        oc._audit(request, context, "reallocation", lost, "success", message, {**self.detail, "original_result": original_result, "new_roles": changes})
        oc._decision(context, lost, "response_reallocate", self.takers[0], f"executed: {message}", {"assessment": None})
        self.step("roles", "ok", "Roles now: " + ", ".join(f"{key} {value}" for key, value in changes.items()) + ". Recorded in the story and the audit log.")
        self.result = {"aircraft_id": lost, "takers": self.takers, "outcome": "executed", "message": message, "original_result": original_result, "new_roles": changes,
                       "executions": {key: value["id"] for key, value in self.started_by_taker.items()}, "handover_job_id": self.id, "simulation_only": True}
        with handover._lock:
            self.state = "handed_over"
            self.outcome = message
        return self.result

    def _supervise(self) -> None:
        if self.original == "as_is":
            self.step("original_safe", "skipped", f"You chose to leave {self.aircraft_id} as it is.")
            self.step("land_fallback", "skipped", "Not used: you chose to leave it as it is.")
            return self._finish("completed", self.outcome)
        return super()._supervise()


# ---------------------------------------------------------------------------------------------------- endpoints
class ReallocationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    deployment_id: str = Field(min_length=1, max_length=64)
    fingerprint: str = Field(pattern=r"^[0-9a-f]{16}$")
    original: Literal["hold", "return_to_launch", "land", "as_is"]
    confirm: bool = False


def _require_enabled() -> None:
    if not enabled():
        raise _oc()._error(404, "reallocation_disabled", "Task reallocation is switched off on this server (TRINETRA_REALLOCATION=off).")


@router.get("/api/mission-control/aircraft/{aircraft_id}/reallocation-proposal")
def reallocation_proposal(aircraft_id: str, deployment_id: str = Query(min_length=1, max_length=64),
                          context: AuthContext = Depends(require_permission(Permission.MISSION_READ_OWN))) -> dict:
    """A proposal only: computed now, nothing is commanded or stored."""
    _require_enabled()
    oc = _oc()
    oc.execution._AIRCRAFT_ID.fullmatch(aircraft_id) or (_ for _ in ()).throw(oc._error(422, "aircraft_invalid", "The aircraft id must look like px4-1."))
    proposal = build_proposal(context, aircraft_id, deployment_id)
    return {"proposal": proposal}


def _derived_plan(plan: Any, lost_plan: Any, taker: str, item: dict[str, Any]) -> Any:
    taker_plan = next((entry for entry in plan.aircraft if entry.uav_id == taker), None)
    base = taker_plan if taker_plan is not None and taker_plan.route is not None else lost_plan
    waypoint_type = type(lost_plan.route.waypoints[0])
    waypoints = [waypoint_type.model_validate({"seq": index, **{k: v for k, v in w.items() if k in ("latitude", "longitude", "altitude_m", "speed_mps", "hover_s", "action")}})
                 for index, w in enumerate(item["route"])]
    route = base.route.model_copy(update={"waypoints": waypoints, "length_m": item["route_length_m"], "duration_s": item["route_time_s"], "events": []})
    return (taker_plan or lost_plan).model_copy(update={"uav_id": taker, "route": route, "role": item["new_role"], "decoy_of": None,
                                                         "start_location": None if taker_plan is None else taker_plan.start_location})


@router.post("/api/mission-control/aircraft/{aircraft_id}/reallocation", status_code=202)
def approve_reallocation(aircraft_id: str, payload: ReallocationRequest, request: Request, context: AuthContext = Depends(require_permission(Permission.SCENARIO_EXECUTE)),
                         _csrf: AuthContext = Depends(require_csrf)) -> dict:
    """The operator approves ONE proposal (by its fingerprint). It is recomputed now; if it changed, nothing is done (409 with the new proposal)."""
    _require_enabled()
    oc = _oc()
    oc.execution._AIRCRAFT_ID.fullmatch(aircraft_id) or (_ for _ in ()).throw(oc._error(422, "aircraft_invalid", "The aircraft id must look like px4-1."))
    if not payload.confirm:
        raise oc._error(422, "confirmation_required", "Confirm the reallocation first (see which aircraft take which waypoints).")
    proposal = build_proposal(context, aircraft_id, payload.deployment_id)
    if proposal["fingerprint"] != payload.fingerprint:
        oc._audit(request, context, "reallocation", aircraft_id, "refused", "The proposal changed since it was shown; nothing was done.",
                  {"shown": payload.fingerprint, "now": proposal["fingerprint"]})
        raise oc._error(409, "proposal_changed", "The situation changed since the proposal was shown (takers or remaining waypoints differ). Nothing was done: review the new proposal.",
                        proposal=proposal)
    if not proposal["assignments"]:
        raise oc._error(409, "nothing_to_reallocate", "No taker can fly any of the remaining waypoints: " + "; ".join(item["why"] for item in proposal["not_covered"]))
    deployment, _scenario, plan, roles, lost_plan, run, _progress, _vehicle, rejoin = oc._reassign_context(context, aircraft_id, payload.deployment_id)
    derived, facts = {}, {}
    try:
        for item in proposal["assignments"]:
            derived[item["taker"]] = _derived_plan(plan, lost_plan, item["taker"], item)
            build_mission(derived[item["taker"]], "check", in_air=item["state"] == "airborne")       # the executor's own item limits, before anything is sent
            facts[item["taker"]] = {"airborne": item["state"] == "airborne", "taken": item["waypoints_taken"]}
    except (MissionItemsError, ValueError) as error:
        raise oc._error(409, "route_not_flyable", f"A merged route cannot be flown: {error}") from error
    job = ReallocationJob(request=request, context=context, deployment=deployment, aircraft_id=aircraft_id, original=payload.original, roles=roles, rejoin=rejoin,
                          run=run, proposal=proposal, derived=derived, facts=facts)
    handover.register(job)
    job.step("checks", "ok", f"Proposal {proposal['fingerprint']} is unchanged; " + "; ".join(f"{item['taker']} is ready ({item['state']}, battery {item['battery_percent']} %)" for item in proposal["assignments"]) + ".")
    oc._audit(request, context, "reallocation_approved", aircraft_id, "success", f"{context.user.full_name} approved proposal {proposal['fingerprint']}.", job.detail)
    handover._spawn(job.run_all, f"reallocation-{job.id[:8]}")
    return {"job": job.view()}
