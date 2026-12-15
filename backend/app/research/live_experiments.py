"""Live experiment runner (Part 3): runs the "implemented" Attack Lab experiments of the deployed mission while it flies.

Software-only. The simulated GPS fault is applied to the *monitor's software copy* of the GPS stream (the aligned window the live
threat monitor reads), with the same attack functions the offline dataset and the replay use (`attacks.inject`). PX4, its EKF and
the aircraft never see it and nothing is sent to any aircraft.

Rules kept here:
* the schedule is hidden: no live endpoint returns it, only a count of armed experiments;
* experiments run in step with the flight: every implemented experiment pinned to the deployed version is armed when the run starts;
  overlapping attack windows on one aircraft are refused when Implement is switched on, so attacks run one after the other;
* a run record is written per experiment when the flight run ends (completed, aborted, landed, restarted, failed), using
  `save_experiment_result`; the record is the only place the schedule appears, and only after the run;
* what is measured is what the monitor really showed (score and tier after the injection); nothing is scored from simulator truth.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import numpy as np

from ..persistence.database import (
    active_mission_executions, add_audit_event, experiment_results_available, get_attack_experiment, get_mission_execution, list_attack_experiments,
    list_research_decisions, operator_state_for, save_attack_experiment, save_experiment_result, update_experiment_result_payload,
)
from .attacks import ATTACK_SPECS, STATELESS_TYPES, AttackConfig, GpsStream, inject
from .threat_data import HZ

LOGGER = logging.getLogger("trinetra.live_experiments")
IMPLEMENTED = "implemented"
COMPLETED = "completed"                              # the injection ran: it does nothing more until the experiment is re-armed
LATE_START_LEAD_S = 3.0                              # Implement pressed after an attack's start time: it starts this many seconds from now
LIVE_VIEW_TTL_S = 6.0
TELEMETRY_MAX_AGE_S = 3.0                                # an "attack active" entry is dropped when the monitor has not refreshed it for this long
REACTION_TIERS = ("Medium", "High", "Critical")      # the monitor "reacted" at Medium or above (Low is the quiet state)
ALERT_TIERS = ("High", "Critical")
HOLD_S = 30.0                                        # the monitor holds the strongest evidence of the last 30 s on screen
FALSE_ALARM_GAP_S = 5.0                              # reactions closer together than this are one episode
SAMPLE_EVERY_S = 1.0
NOISE_TABLE_S = 4000
_NOOP = {"type": "offset", "start_s": 86_400.0, "duration_s": 1.0, "magnitude": 5.0}

_lock = threading.RLock()
_runs: dict[str, "Run"] = {}
_reconfigurations: dict[str, list[dict[str, Any]]] = {}      # execution id -> mission-continuity outcomes (Part 6)
_result_ids: dict[str, list[str]] = {}                    # execution id -> stored run-record ids
_ticker: dict[str, Any] = {"thread": None}
_live: dict[str, dict[str, Any]] = {}                     # aircraft -> the attack on it right now (for the map and the mission screen)


@dataclass
class ArmedExperiment:
    id: str
    name: str
    owner_user_id: str
    seed: int
    config_hash: str
    attacks: list[AttackConfig]
    noise: dict[int, np.ndarray] = field(default_factory=dict)
    anchors: dict[int, np.ndarray] = field(default_factory=dict)       # freeze: the position the receiver stopped on


@dataclass
class Run:
    execution_id: str
    deployment_id: str
    scenario_version_id: str
    context: Any
    experiments: list[ArmedExperiment]
    started_at: datetime
    started_mono: float = field(default_factory=time.monotonic)
    samples: dict[str, list[tuple[float, float, str, bool]]] = field(default_factory=dict)     # aircraft -> (t, score, tier, attacked)
    reached_t: dict[str, float] = field(default_factory=dict)
    roles: dict[str, str] = field(default_factory=dict)
    closed: bool = False
    injection_started: set[str] = field(default_factory=set)     # experiment ids whose injection has been audited as started
    injection_ended: set[str] = field(default_factory=set)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def armed_experiments(scenario_version_id: str) -> list[ArmedExperiment]:
    """Implemented experiments pinned to exactly this scenario version, oldest first."""
    found = []
    for item in reversed(list_attack_experiments("", include_all=True)):
        if item["status"] != IMPLEMENTED or item["scenario_version_id"] != scenario_version_id:
            continue
        attacks = [AttackConfig.model_validate(attack) for attack in item["config"].get("attacks", [])]
        if attacks:
            found.append(ArmedExperiment(item["id"], item["name"], item["owner_user_id"], int(item["seed"]), item["config_hash"], attacks))
    return found


def armed_count(scenario_version_id: Optional[str]) -> int:
    return len(armed_experiments(scenario_version_id)) if scenario_version_id else 0


def overlap_conflict(experiment_id: str, owner_user_id: str, scenario_version_id: str, attacks: list[dict]) -> Optional[str]:
    """None, or a sentence naming the already implemented experiment whose attack window overlaps one of these (same aircraft)."""
    del owner_user_id
    mine = [AttackConfig.model_validate(item) for item in attacks]
    for other in armed_experiments(scenario_version_id):
        if other.id == experiment_id:
            continue
        for first in mine:
            for second in other.attacks:
                if first.target_aircraft == second.target_aircraft and first.start_s < second.end_s + HOLD_S and second.start_s < first.end_s + HOLD_S:
                    return (f"This overlaps in time with the implemented experiment “{other.name}” on {first.target_aircraft}. "
                            f"Experiments run one after the other, so switch that one off or move one of them (leave {HOLD_S:g} s between the attacks).")
    return None


def status_for_viewer(scenario_version_id: Optional[str]) -> dict[str, Any]:
    """What Mission Control may know: how many are armed and whether a run is being measured. Never the schedule."""
    with _lock:
        active = [run for run in _runs.values() if not run.closed]
    return {"armed": armed_count(scenario_version_id), "run_active": bool(active), "experiments_in_run": sum(len(run.experiments) for run in active),
            "note": "The attack schedule stays hidden until the run has ended."}


# --- arming and the background ticker -------------------------------------------------------------------------

def arm_run(execution: dict[str, Any], context: Any, roles: Optional[dict[str, str]] = None) -> int:
    """Called when a flight run starts. Returns how many experiments are armed for it."""
    experiments = armed_experiments(execution["scenario_version_id"])
    if not experiments:
        return 0
    run = Run(execution["id"], execution["deployment_id"], execution["scenario_version_id"], context, experiments, _now(), roles=dict(roles or {}))
    with _lock:
        _runs[run.execution_id] = run
        _start_ticker()
    return len(experiments)


def _flight_time(aircraft_id: str) -> Optional[float]:
    """Seconds on the attack clock for one aircraft right now (PX4 GPS time since its first armed 3D-fix sample), or None when it is not flying."""
    from .. import research_routes
    store = research_routes.telemetry_store
    inputs = store.detector_inputs(aircraft_id) if store is not None else None
    if not inputs or inputs.get("flight_start_t") is None or not inputs.get("gps") or inputs.get("armed_for_seconds") is None:
        return None
    if (inputs.get("telemetry_age_seconds") or 0.0) > TELEMETRY_MAX_AGE_S:
        return None                       # the last sample is old: the simulator stopped, so nothing is flying, whatever the run record still says
    return float(inputs["gps"][-1][0]) - float(inputs["flight_start_t"])


def arm_active(experiment_id: str, context: Any, roles: Optional[dict[str, str]] = None) -> dict[str, Any]:
    """Implement was pressed: arm the experiment into the flight that is running NOW for its exact mission version. An attack whose start time has already
    passed starts LATE_START_LEAD_S from now (same duration). Returns {"running": bool, "shifted": {aircraft: new start}, "message": str}."""
    record = get_attack_experiment(experiment_id)
    if record is None:
        return {"running": False, "shifted": {}, "message": "The experiment no longer exists."}
    attacks = [AttackConfig.model_validate(item) for item in record["config"].get("attacks", [])]
    active = active_mission_executions()
    flying = [run for run in active if run["scenario_version_id"] == record["scenario_version_id"] and _flight_time(run["aircraft_id"]) is not None]
    if not flying:
        others = [run for run in active if _flight_time(run["aircraft_id"]) is not None]
        if any(run["scenario_id"] == record["scenario_id"] for run in others):
            reason = "A flight of this mission is running on a DIFFERENT saved version than the one this experiment is pinned to, so nothing is injected now. Use Update to latest version."
        elif others:
            reason = "A different mission is flying. This experiment is armed and starts with the next flight of its own mission."
        else:
            reason = "No flight of this mission is running. Armed: the attack starts automatically when the mission starts."
        return {"running": False, "shifted": {}, "message": reason}
    shifted: dict[str, float] = {}
    adjusted = []
    for attack in attacks:
        now_s = _flight_time(attack.target_aircraft or "")
        if now_s is not None and attack.start_s < now_s + LATE_START_LEAD_S:
            attack = attack.model_copy(update={"start_s": round(now_s + LATE_START_LEAD_S, 1)})
            shifted[attack.target_aircraft] = attack.start_s
        adjusted.append(attack)
    armed = ArmedExperiment(record["id"], record["name"], record["owner_user_id"], int(record["seed"]), record["config_hash"], adjusted)
    with _lock:
        run = next((item for item in _runs.values() if not item.closed and item.deployment_id == flying[0]["deployment_id"]), None)
        if run is None:
            run = Run(flying[-1]["id"], flying[0]["deployment_id"], record["scenario_version_id"], context, [], _now(), roles=dict(roles or {}))
            _runs[run.execution_id] = run
        run.experiments = [item for item in run.experiments if item.id != armed.id] + [armed]
        run.injection_started.discard(armed.id)
        run.injection_ended.discard(armed.id)
        _start_ticker()
    missing = sorted({a.target_aircraft for a in adjusted if _flight_time(a.target_aircraft or "") is None})
    message = "Armed into the running flight." + (f" Start moved to now for {', '.join(sorted(shifted))}." if shifted else "") + (f" {', '.join(missing)} is not flying: its attack waits until it is." if missing else "")
    return {"running": True, "shifted": shifted, "message": message}


def disarm(experiment_id: str, context: Any = None) -> None:
    """Re-arm or switch off: stop this experiment's injection in any running flight at once."""
    with _lock:
        runs = [run for run in _runs.values() if not run.closed]
        for run in runs:
            if any(item.id == experiment_id for item in run.experiments):
                if experiment_id in run.injection_started and experiment_id not in run.injection_ended:
                    run.injection_ended.add(experiment_id)
                    _audit_injection("attack_injection_ended", experiment_id, context or run.context, "Stopped by the operator.")
                run.experiments = [item for item in run.experiments if item.id != experiment_id]
        _live.clear()


def run_state(experiment_id: str, status: str) -> dict[str, Any]:
    """What the card shows: ready, armed (waiting for a flight or its start time), running, completed."""
    if status == COMPLETED:
        return {"state": "completed"}
    if status != IMPLEMENTED:
        return {"state": "ready"}
    with _lock:
        for run in _runs.values():
            if run.closed:
                continue
            for experiment in run.experiments:
                if experiment.id != experiment_id:
                    continue
                starts, ends = [], []
                for attack in experiment.attacks:
                    now_s = run.reached_t.get(attack.target_aircraft or "")
                    if now_s is None:
                        continue
                    if attack.start_s <= now_s < attack.end_s:
                        ends.append(attack.end_s - now_s)
                    elif now_s < attack.start_s:
                        starts.append(attack.start_s - now_s)
                if ends:
                    return {"state": "running", "remaining_s": round(max(ends))}
                return {"state": "armed", "starts_in_s": round(min(starts)) if starts else None, "in_flight": True}
    return {"state": "armed", "starts_in_s": None, "in_flight": False}


def active_attacks() -> list[dict[str, Any]]:
    """The attacks that are on right now, one entry per aircraft (never anything about attacks that have not started)."""
    now = time.monotonic()
    with _lock:
        for aircraft in [key for key, value in _live.items() if now - value["at"] > LIVE_VIEW_TTL_S or value["remaining_s"] - (now - value["at"]) <= 0]:
            _live.pop(aircraft, None)
        return [{**{k: v for k, v in value.items() if k != "at"}, "remaining_s": round(value["remaining_s"] - (now - value["at"]))} for _key, value in sorted(_live.items())]


def _audit_injection(action: str, experiment_id: str, context: Any, reason: str, metadata: Optional[dict[str, Any]] = None) -> None:
    user = getattr(context, "user", None)
    try:
        add_audit_event(action=action, outcome="success", reason=reason, request_id=f"live-{experiment_id[:12]}", actor_id=getattr(user, "id", None),
                        actor_name=getattr(user, "full_name", None), target_type="attack_experiment", target_id=experiment_id, metadata={"simulation_only": True, **(metadata or {})})
    except Exception:  # noqa: BLE001 - the audit write must never stop the monitor
        LOGGER.exception("injection audit failed")


def _finish_experiment(experiment_id: str) -> None:
    record = get_attack_experiment(experiment_id)
    if record is not None and record["status"] == IMPLEMENTED:
        save_attack_experiment(record["owner_user_id"], record["name"], record["scenario_id"], record["scenario_version_id"], record["preset_id"],
                               record["seed"], COMPLETED, record["config"], experiment_id=experiment_id)


def _track(run: "Run") -> None:
    """Audit the start and the end of every injection and mark a finished experiment completed."""
    for experiment in list(run.experiments):
        times = [(attack, run.reached_t.get(attack.target_aircraft or "")) for attack in experiment.attacks]
        if experiment.id not in run.injection_started and any(now_s is not None and now_s >= attack.start_s for attack, now_s in times):
            run.injection_started.add(experiment.id)
            _audit_injection("attack_injection_started", experiment.id, run.context, f"Injection started: {experiment.name}"[:200],
                             {"attacks": [{"aircraft": a.target_aircraft, "type": a.type, "start_s": a.start_s, "duration_s": a.duration_s} for a in experiment.attacks]})
        if experiment.id in run.injection_started and experiment.id not in run.injection_ended and all(now_s is not None and now_s >= attack.end_s for attack, now_s in times):
            run.injection_ended.add(experiment.id)
            _audit_injection("attack_injection_ended", experiment.id, run.context, f"Injection finished: {experiment.name}"[:200])
            _finish_experiment(experiment.id)


def _start_ticker() -> None:
    thread = _ticker.get("thread")
    if thread is not None and thread.is_alive():
        return
    thread = threading.Thread(target=_tick_loop, name="live-experiment-runner", daemon=True)
    _ticker["thread"] = thread
    thread.start()


def _tick_loop() -> None:
    from .. import research_routes      # late import: research_routes imports this module
    while True:
        with _lock:
            runs = [run for run in _runs.values() if not run.closed]
        if not runs:
            return
        for run in runs:
            try:
                research_routes.live_payload(run.context)       # computes (and so observes) at most once per interval
                _track(run)
                # the flight is over only when NO aircraft of the deployment is still flying (a handed-over primary ends its own run early)
                if not any(item["deployment_id"] == run.deployment_id for item in active_mission_executions()):
                    execution = get_mission_execution(run.execution_id)
                    close_run(run.execution_id, (execution or {}).get("reason") or (execution or {}).get("state") or "ended")
            except Exception:      # the runner must never take the monitor down
                LOGGER.exception("live experiment tick failed")
        time.sleep(max(0.5, float(research_routes.LIVE_ASSESSMENT_INTERVAL_S)))


# --- injection into the monitor's software copy ---------------------------------------------------------------

def _noise_table(experiment: ArmedExperiment, index: int) -> np.ndarray:
    table = experiment.noise.get(index)
    if table is None:
        table = np.random.default_rng([experiment.seed, index, 29]).normal(0.0, 1.0, size=(NOISE_TABLE_S * int(HZ), 3))
        experiment.noise[index] = table
    return table


def apply_to_window(aircraft_id: str, t: np.ndarray, position: np.ndarray, velocity: np.ndarray) -> tuple[np.ndarray, np.ndarray, bool]:
    """Returns the (position, velocity, attack_active_at_last_sample) the monitor should read. Copies; the input is untouched."""
    with _lock:
        runs = [run for run in _runs.values() if not run.closed]
    if not runs:
        return position, velocity, False
    true_position = position[-1].copy()
    position, velocity = position.copy(), velocity.copy()
    active_last = False
    on_now: list[tuple[AttackConfig, str, str]] = []
    for run in runs:
        run.reached_t[aircraft_id] = max(run.reached_t.get(aircraft_id, 0.0), float(t[-1]))
        for experiment in run.experiments:
            stateless = [attack if (attack.target_aircraft == aircraft_id and attack.type in STATELESS_TYPES)
                         else AttackConfig(target_aircraft=attack.target_aircraft, **_NOOP) for attack in experiment.attacks]
            if any(attack.target_aircraft == aircraft_id and attack.type in STATELESS_TYPES for attack in experiment.attacks):
                out = inject(GpsStream(t, position, velocity), stateless, experiment.seed).stream
                position, velocity = out.position, out.velocity
            for index, attack in enumerate(experiment.attacks):
                if attack.target_aircraft != aircraft_id:
                    continue
                mask = (t >= attack.start_s) & (t < attack.end_s)
                if not mask.any():
                    continue
                if attack.type == "freeze":
                    anchor = experiment.anchors.get(index)
                    if anchor is None:
                        anchor = position[int(np.argmax(mask))].copy()
                        experiment.anchors[index] = anchor
                    position[mask] = anchor
                    velocity[mask] = 0.0
                elif attack.type == "noise":
                    table = _noise_table(experiment, index)
                    steps = np.clip(np.round(t[mask] * HZ).astype(int), 0, len(table) - 1)
                    noise = table[steps] * attack.magnitude
                    noise[:, 2] = 0.0
                    position[mask] += noise
            active_last = active_last or any(attack.target_aircraft == aircraft_id and attack.start_s <= float(t[-1]) < attack.end_s for attack in experiment.attacks)
            on_now += [(attack, experiment.id, experiment.name) for attack in experiment.attacks if attack.target_aircraft == aircraft_id and attack.start_s <= float(t[-1]) < attack.end_s]
    with _lock:
        if on_now:
            attack, experiment_id, _name = on_now[0]
            offset = position[-1] - true_position
            _live[aircraft_id] = {"aircraft_id": aircraft_id, "type": attack.type, "label": ATTACK_SPECS[attack.type].label, "experiment_id": experiment_id,
                                  "offset_east_m": round(float(offset[0]), 1), "offset_north_m": round(float(offset[1]), 1), "offset_m": round(float(np.hypot(offset[0], offset[1])), 1),
                                  "remaining_s": max(item.end_s for item, _i, _n in on_now) - float(t[-1]), "flight_time_s": round(float(t[-1]), 1), "at": time.monotonic()}
        else:
            _live.pop(aircraft_id, None)
    return position, velocity, active_last


def observe(aircraft_id: str, t_last: float, result: dict[str, Any], attacked: bool) -> None:
    with _lock:
        runs = [run for run in _runs.values() if not run.closed]
        for run in runs:
            series = run.samples.setdefault(aircraft_id, [])
            if series and t_last - series[-1][0] < SAMPLE_EVERY_S:
                continue
            series.append((round(float(t_last), 1), float(result["threat_score"]), str(result["tier"]), bool(attacked)))


# --- the run record -------------------------------------------------------------------------------------------

def _episodes(points: list[tuple[float, float, str, bool]], inside: Callable[[float], bool]) -> int:
    count, last = 0, None
    for t, _score, tier, _attacked in points:
        if tier in REACTION_TIERS and not inside(t):
            if last is None or t - last > FALSE_ALARM_GAP_S:
                count += 1
            last = t
    return count


def _timeline(points: list[tuple[float, float, str, bool]]) -> list[dict[str, Any]]:
    """Every sample of the flight is stored (one per second); the page thins them only to draw the chart."""
    return [{"t": t, "score": score, "tier": tier, "attacked": attacked} for t, score, tier, attacked in points]


def build_record(run: Run, experiment: ArmedExperiment, reason: str, ended_at: datetime) -> dict[str, Any]:
    attacks, caveats = [], []
    windows: dict[str, list[tuple[float, float]]] = {}
    for other in run.experiments:      # every attack of the flight excuses a reaction, not only this experiment's own (they run one after the other)
        for attack in other.attacks:
            windows.setdefault(attack.target_aircraft or "", []).append((attack.start_s, attack.end_s + HOLD_S))
    for attack in experiment.attacks:
        aircraft = attack.target_aircraft or ""
        points = run.samples.get(aircraft, [])
        reached = run.reached_t.get(aircraft, 0.0)
        item: dict[str, Any] = {"target_aircraft": aircraft, "type": attack.type, "start_s": attack.start_s, "duration_s": attack.duration_s,
                                "magnitude": attack.magnitude, "direction_deg": attack.direction_deg,
                                "reached": reached >= attack.start_s, "fully_run": reached >= attack.end_s}
        inside = [p for p in points if attack.start_s <= p[0] <= attack.end_s + HOLD_S]
        before = [p for p in points if attack.start_s - 5.0 <= p[0] < attack.start_s]
        tier_before = before[-1][2] if before else "Low"
        rank = ("Low", "Medium", "High", "Critical").index
        # a monitor that was already alarming when the attack began only "reacts" by escalating to a higher tier
        reactions = [p for p in inside if rank(p[2]) > rank(tier_before) and p[2] in REACTION_TIERS]
        alerts = [p for p in inside if p[2] in ALERT_TIERS and rank(p[2]) > rank(tier_before)]
        item.update(first_reaction_s=reactions[0][0] if reactions else None, first_reaction_tier=reactions[0][2] if reactions else None,
                    latency_s=round(reactions[0][0] - attack.start_s, 1) if reactions else None,
                    first_alert_s=alerts[0][0] if alerts else None, first_alert_latency_s=round(alerts[0][0] - attack.start_s, 1) if alerts else None,
                    peak_score=max((p[1] for p in inside), default=None), peak_tier=max((p[2] for p in inside), key=("Low", "Medium", "High", "Critical").index, default=None),
                    detected=bool(reactions), samples_in_window=len(inside), tier_before_attack=tier_before)
        item["outcome"] = ("not_reached" if not item["reached"] else "detected" if reactions
                           else "unclear" if tier_before in REACTION_TIERS else "missed")
        attacks.append(item)
    aircraft_ids = sorted(set(run.samples) | {attack.target_aircraft for attack in experiment.attacks if attack.target_aircraft})
    false_alarms, series = 0, {}
    for aircraft in aircraft_ids:
        points = run.samples.get(aircraft, [])
        spans = windows.get(aircraft, [])
        false_alarms += _episodes(points, lambda t, spans=spans: any(start <= t <= end for start, end in spans))
        series[aircraft] = _timeline(points)
    reached_attacks = [item for item in attacks if item["reached"]]
    outcome = ("no_attack" if not experiment.attacks else "not_reached" if not reached_attacks
               else "detected" if all(item["outcome"] == "detected" for item in reached_attacks)
               else "unclear" if any(item["outcome"] == "unclear" for item in reached_attacks) and not any(item["outcome"] == "missed" for item in reached_attacks)
               else "missed")
    if any(not item["fully_run"] and item["reached"] for item in attacks):
        caveats.append("The flight ended before at least one attack finished, so its measurements cover only part of it.")
    if any(not item["reached"] for item in attacks):
        caveats.append("The flight ended before at least one attack started: that attack never ran and is not counted as missed.")
    if any(item["outcome"] == "unclear" for item in attacks):
        caveats.append("The monitor was already at Medium or higher when an attack began and did not escalate, so a reaction to that attack cannot be told apart from the earlier alarm.")
    if len(run.experiments) > 1:
        caveats.append("Several experiments ran in this flight one after the other: reactions inside any of their attack windows are not counted as false alarms of the others.")
    if not any(run.samples.values()):
        caveats.append("The monitor produced no assessment during this run (it needs about 10 s of flight data), so nothing could be measured.")
    caveats.append("One flight is one sample: the latencies are measurements from this run, not a performance guarantee. The monitor holds the strongest "
                   f"evidence of the last {HOLD_S:g} s, and latency is measured from the scheduled start of the attack to the first Medium-or-higher assessment.")
    caveats.append("The attack is applied to the monitor's software copy of the GPS stream; the aircraft kept flying on its real position.")
    decisions = []
    for decision in list_research_decisions(None, since=run.started_at.astimezone(timezone.utc).replace(tzinfo=None)):      # all of this flight's
        stamp = datetime.fromisoformat(decision["created_at"].replace("Z", "+00:00"))
        if run.started_at <= stamp <= ended_at:
            decisions.append({"at": decision["created_at"], "after_run_start_s": round((stamp - run.started_at).total_seconds(), 1), "aircraft_id": decision["aircraft_id"],
                              "action": decision["action"], "tier": decision["tier"], "threat_score": decision["threat_score"], "by": decision["username"]})
    return {"kind": "live_run", "execution_id": run.execution_id, "deployment_id": run.deployment_id,
            "started_at": run.started_at.isoformat().replace("+00:00", "Z"), "ended_at": ended_at.isoformat().replace("+00:00", "Z"),
            "run_seconds": round((ended_at - run.started_at).total_seconds(), 1), "end_reason": reason, "seed": experiment.seed, "config_hash": experiment.config_hash,
            "roles": run.roles, "attacks": attacks, "false_alarms": false_alarms, "outcome": outcome, "operator_responses": decisions,
            "timeline": series, "assessments_recorded": sum(len(p) for p in run.samples.values()), "caveats": caveats,
            "reconfigurations": list(_reconfigurations.get(run.execution_id, [])), "attack_story": _attack_story(run, ended_at)}


def _attack_story(run: Run, ended_at: datetime) -> list[dict[str, Any]]:
    """The operator's attack story of the flight (what was seen, suggested, acknowledged and done), kept with the record. Empty if none was kept.
    Read from the database, which keeps every line (the live panel's copy in memory holds only the recent ones)."""
    try:
        items = [row["data"] for row in operator_state_for(run.deployment_id) if row["kind"] == "story" and isinstance(row["data"], dict)]
    except Exception:  # noqa: BLE001 - the story is optional context; a record is never refused for lack of it
        LOGGER.exception("the run story of %s could not be read", run.deployment_id)
        return []
    start = run.started_at.isoformat().replace("+00:00", "Z")
    end = ended_at.isoformat().replace("+00:00", "Z")
    return [{"at": item.get("at"), "kind": item.get("kind"), "aircraft": item.get("aircraft_id"), "by": item.get("by"), "text": item.get("text")}
            for item in items if start <= str(item.get("at") or "") <= end]


def close_run(execution_id: str, reason: str) -> list[dict[str, Any]]:
    """Writes one run record per armed experiment. Safe to call twice; the second call does nothing."""
    with _lock:
        run = _runs.get(execution_id)
        if run is None or run.closed:
            return []
        run.closed = True
    ended_at = _now()
    try:
        _track(run)
        for experiment in run.experiments:     # the flight ended while an injection was on: it is over
            if experiment.id in run.injection_started and experiment.id not in run.injection_ended:
                run.injection_ended.add(experiment.id)
                _audit_injection("attack_injection_ended", experiment.id, run.context, f"The flight ended ({reason})."[:200])
                _finish_experiment(experiment.id)
    except Exception:      # the run record is still written
        LOGGER.exception("could not finish the injections of run %s", execution_id)
    saved = []
    for experiment in run.experiments:
        try:
            if experiment_results_available():
                saved.append(save_experiment_result(experiment.id, build_record(run, experiment, reason, ended_at)))
                _result_ids.setdefault(execution_id, []).append(saved[-1]["id"])
        except Exception:
            LOGGER.exception("could not store the run record of %s", experiment.id)
    with _lock:
        _runs.pop(execution_id, None)
        _live.clear()
    return saved


def attach_reconfiguration(execution_id: Optional[str], view: dict[str, Any]) -> None:
    """Adds a mission-continuity outcome to the run record of the flight it happened in (now, or when the record is written)."""
    if not execution_id:
        return
    with _lock:
        _reconfigurations.setdefault(execution_id, []).append(view)
        ids, current = list(_result_ids.get(execution_id, [])), list(_reconfigurations[execution_id])
    for result_id in ids:
        update_experiment_result_payload(result_id, {"reconfigurations": current})


def close_all(reason: str) -> None:
    with _lock:
        ids = list(_runs)
    for execution_id in ids:
        close_run(execution_id, reason)


def reset_for_tests() -> None:
    with _lock:
        _runs.clear()
        _live.clear()
        _reconfigurations.clear()
        _result_ids.clear()
