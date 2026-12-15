"""Attack Lab: simulated GPS-attack experiments pinned to an exact schema-2 scenario version.

An experiment DEFINES simulated, software-only attacks. Nothing is executed here: there is no experiment runner yet,
nothing is sent to PX4 or Gazebo, and attack details are never returned by Mission Control or Scenario Lab endpoints.
GENERAL accounts create/edit; OPERATOR accounts are read-only (assumption recorded in docs/OVERNIGHT_RUN_LOG.md).

Presets define the ATTACK ONLY. An attack never changes an aircraft's role and no preset scripts a response:
isolation and handover are the operator's decisions in the Threat Monitor. The stored `response_policy` field is
kept for compatibility and is always `operator_decides`.
"""
from __future__ import annotations

from typing import Any, Literal, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .auth_routes import require_csrf, require_permission
from .authorization import Permission, has_permission
from .persistence.database import (
    RESULTS_STORAGE_MISSING, add_audit_event, delete_attack_experiment, deployment_times_for_versions, experiment_result_counts,
    experiment_results_available, get_attack_experiment, get_scenario,
    latest_mission_deployment, list_attack_experiments, list_experiment_results, list_scenarios, save_attack_experiment,
)
import re
from .research import live_experiments
from .research.attacks import ATTACK_SPECS, ATTACK_LAB_NAME, AttackConfig, attack_limits
from .schemas import ScenarioIntent
from .security import AuthContext

router = APIRouter()
MAX_ATTACKS = 10
RESPONSE_POLICY = "operator_decides"  # the only response: the operator decides in the Threat Monitor
DEFAULT_MIN_BATTERY_PCT = 40.0
SEED_MAX = 2**31 - 1


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ExperimentAttack(AttackConfig):
    target_aircraft: str = Field(max_length=16, pattern=r"^px4-[1-9][0-9]{0,2}$")  # required for experiments


class HandoverConfig(StrictModel):
    min_battery_pct: float = Field(default=DEFAULT_MIN_BATTERY_PCT, ge=0, le=100, allow_inf_nan=False)
    candidate_roles: list[Literal["standby", "decoy"]] = Field(default_factory=lambda: ["standby", "decoy"], min_length=1, max_length=2)


class Measurements(StrictModel):
    detection_latency: bool = True
    false_alarms: bool = True
    position_error: bool = True
    mission_completion: bool = True
    handover_time: bool = True


class ExperimentConfig(StrictModel):
    attacks: list[ExperimentAttack] = Field(default_factory=list, max_length=MAX_ATTACKS)
    # Kept for stored-record compatibility; any earlier value is read as operator_decides. Nothing scripts a response.
    response_policy: Literal["operator_decides"] = RESPONSE_POLICY
    # Eligibility settings for the operator's later handover choice; they never trigger a handover.
    handover: HandoverConfig = Field(default_factory=HandoverConfig)
    measurements: Measurements = Field(default_factory=Measurements)
    allow_overlap: bool = False

    @field_validator("response_policy", mode="before")
    @classmethod
    def fixed_policy(cls, _value: Any) -> str:
        return RESPONSE_POLICY


class ExperimentRequest(StrictModel):
    name: str = Field(min_length=1, max_length=120)
    scenario_id: str = Field(min_length=1, max_length=64)
    scenario_version_id: str = Field(min_length=1, max_length=64)
    preset_id: Optional[str] = Field(default=None, max_length=40)
    seed: int = Field(default=1, ge=0, le=SEED_MAX)
    config: ExperimentConfig = Field(default_factory=ExperimentConfig)
    status: Literal["draft", "ready"] = "draft"

    @field_validator("status", mode="before")
    @classmethod
    def implemented_is_not_requested(cls, value: Any) -> Any:
        return "ready" if value in ("implemented", "completed") else value      # both are only set by the Implement switch and the runner

    @field_validator("preset_id")
    @classmethod
    def known_preset(cls, value: Optional[str]) -> Optional[str]:
        preset = canonical_preset_id(value)
        if value is not None and preset is None:
            raise ValueError("Unknown preset")
        return preset

    @model_validator(mode="after")
    def trim_name(self) -> "ExperimentRequest":
        self.name = self.name.strip()
        if not self.name:
            raise ValueError("The experiment name cannot be blank")
        return self


class Issue(StrictModel):
    code: str
    message: str
    field: Optional[str] = None


# --- presets ---------------------------------------------------------------------------------------------------

# One line on what the attack does and one on why it is useful. `min_aircraft` is how many aircraft the ATTACK
# itself needs; a preset is kept out of the list (with `needs` as the reason) when the pinned plan has fewer.
PRESET_INFO: dict[str, dict[str, Any]] = {
    "baseline": {"label": "Baseline (no attack)", "min_aircraft": 1, "needs": "",
                 "does": "No attack: the GPS data is left untouched.",
                 "useful": "Shows how quiet the monitor stays and how many false alarms it raises."},
    "slow_drift": {"label": "Slow drift", "min_aircraft": 1, "needs": "",
                   "does": "The primary aircraft's reported position creeps away at 0.5 m/s for 40% of the route.",
                   "useful": "The hardest attack to notice: measures how long a gradual error stays hidden."},
    "rapid_jump": {"label": "Rapid jump", "min_aircraft": 1, "needs": "",
                   "does": "The primary aircraft's reported position leaps 150 m for 10 seconds.",
                   "useful": "The easiest attack to notice: measures the fastest detection time."},
    "strong_offset": {"label": "Strong offset", "min_aircraft": 1, "needs": "",
                      "does": "The primary aircraft's reported position is held 150 m away for 60% of the route.",
                      "useful": "A sustained, obvious error: measures detection and how the options offered to the operator hold up."},
    "noise_burst": {"label": "Noise burst", "min_aircraft": 1, "needs": "",
                    "does": "15 m of random scatter is added to the primary aircraft's reported position for 30% of the route.",
                    "useful": "Checks that jitter is told apart from a real displacement."},
    "paired_drift": {"label": "Drift on two aircraft", "min_aircraft": 2,
                     "needs": "It attacks two aircraft at once, so the plan needs a second aircraft.",
                     "does": "The same 0.5 m/s drift is applied to the primary and to a second aircraft at the same time.",
                     "useful": "The monitor compares aircraft with each other: measures detection when the comparison aircraft is attacked too."},
}
for _item in PRESET_INFO.values():
    _item["summary"] = f"{_item['does']} {_item['useful']}"
PRESET_IDS: tuple[str, ...] = tuple(PRESET_INFO)
# Preset ids stored before presets were renamed to describe the attack. Stored rows are not rewritten.
LEGACY_PRESET_IDS = {"mild_drift": "slow_drift", "rapid_spoof": "rapid_jump", "role_handover": "strong_offset",
                     "isolation_fallback": "slow_drift"}


def canonical_preset_id(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    value = LEGACY_PRESET_IDS.get(value, value)
    return value if value in PRESET_INFO else None


def preset_catalogue(aircraft_count: Optional[int] = None) -> dict[str, list[dict[str, Any]]]:
    """Presets offered for a plan with `aircraft_count` aircraft, and the ones kept out with the reason."""
    offered, hidden = [], []
    for key, item in PRESET_INFO.items():
        entry = {"id": key, "label": item["label"], "summary": item["summary"], "does": item["does"],
                 "useful": item["useful"], "min_aircraft": item["min_aircraft"]}
        if aircraft_count is not None and aircraft_count < item["min_aircraft"]:
            hidden.append({**entry, "reason": item["needs"]})
        else:
            offered.append(entry)
    return {"presets": offered, "hidden": hidden}


# Attack times are on the attack clock, which starts when the aircraft arms: take-off and the climb come BEFORE the route. Measured in the simulator: 40-41 s to 100 m.
CLIMB_S_PER_M = 0.42


def _aircraft_info(plan) -> dict[str, dict[str, Any]]:
    """duration_s is the flying time of the route; route_end_s is when it ends on the attack clock (take-off and climb included)."""
    return {item.uav_id: {"role": item.role, "reassignable": item.reassignable, "duration_s": item.route.duration_s if item.route else None,
                          "route_end_s": round(item.route.duration_s + CLIMB_S_PER_M * float(getattr(item, "altitude_m", 0.0) or 0.0), 1) if item.route else None}
            for item in plan.aircraft}


def build_preset(preset_id: str, plan, seed: int = 1) -> dict[str, Any]:
    """Preset defaults sized from the pinned plan's real route durations. Editable after loading."""
    info = _aircraft_info(plan)
    primary = next((uav for uav, item in info.items() if item["role"] == "primary"), next(iter(info), None))
    duration = float((info.get(primary) or {}).get("duration_s") or 0.0)

    def window(start_fraction: float, length_fraction: float, cap: float) -> tuple[float, float]:
        start = round(duration * start_fraction, 1)
        return start, round(max(1.0, min(cap, duration * length_fraction, duration - start)), 1)

    def attack(target: str, kind: str, start: float, length: float, magnitude: float) -> dict[str, Any]:
        assert kind in ATTACK_SPECS  # ranges are enforced by AttackConfig when the experiment is validated
        return {"target_aircraft": target, "type": kind, "start_s": start, "duration_s": length, "magnitude": magnitude, "direction_deg": None}

    attacks: list[dict[str, Any]] = []
    if preset_id != "baseline" and primary is not None and duration > 0:
        if preset_id == "slow_drift":
            attacks = [attack(primary, "drift", *window(0.3, 0.4, 600), 0.5)]
        elif preset_id == "rapid_jump":
            attacks = [attack(primary, "jump", *window(0.4, 0.1, 10), 150.0)]
        elif preset_id == "strong_offset":
            attacks = [attack(primary, "offset", *window(0.3, 0.6, 600), 150.0)]
        elif preset_id == "noise_burst":
            attacks = [attack(primary, "noise", *window(0.35, 0.3, 600), 15.0)]
        elif preset_id == "paired_drift":
            attacks = [attack(primary, "drift", *window(0.3, 0.4, 600), 0.5)]
            second = next((uav for uav in info if uav != primary and (info[uav]["duration_s"] or 0) > 0), None)
            if second is not None:
                duration = float(info[second]["duration_s"])
                attacks.append(attack(second, "drift", *window(0.3, 0.4, 600), 0.5))
    return {"preset_id": preset_id, "seed": seed, "config": {
        "attacks": attacks, "response_policy": RESPONSE_POLICY, "allow_overlap": False,
        "handover": {"min_battery_pct": DEFAULT_MIN_BATTERY_PCT, "candidate_roles": ["standby", "decoy"]},
        "measurements": Measurements().model_dump(),
    }}


# --- validation ------------------------------------------------------------------------------------------------

def _pydantic_issues(error: ValidationError) -> list[dict[str, Any]]:
    return [{"code": "invalid_field", "message": item["msg"].removeprefix("Value error, "),
             "field": ".".join(str(part) for part in item["loc"])} for item in error.errors()]


def load_pinned_plan(context: AuthContext, scenario_id: str, version_id: str) -> tuple[Any, dict, list[dict[str, Any]]]:
    """Returns (plan, scenario, issues). The version must exist, belong to the scenario and be schema 2."""
    include_all = has_permission(context.user.role, Permission.MISSION_READ_ALL)
    scenario = get_scenario(scenario_id, context.user.id, include_all=include_all)
    if scenario is None:
        return None, {}, [{"code": "scenario_not_found", "message": "The referenced scenario does not exist.", "field": "scenario_id"}]
    version = next((item for item in scenario["versions"] if item["id"] == version_id), None)
    if version is None:
        return None, scenario, [{"code": "version_not_found", "message": "The referenced scenario version does not exist.", "field": "scenario_version_id"}]
    intent = ScenarioIntent.model_validate(version["intent"])
    if intent.schema_version != 2 or intent.mission_plan is None:
        return None, scenario, [{"code": "version_not_schema_2", "message": "Attack Lab needs a schema-2 mission plan version.", "field": "scenario_version_id"}]
    return intent.mission_plan, scenario, []


def validate_experiment(request: ExperimentRequest, plan) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    info = _aircraft_info(plan)
    attacks = request.config.attacks
    for index, attack in enumerate(attacks):
        field = f"config.attacks.{index}"
        if attack.target_aircraft not in info:
            issues.append({"code": "target_not_in_plan", "message": f"{attack.target_aircraft} is not an aircraft of the referenced plan.", "field": f"{field}.target_aircraft"})
            continue
        duration = info[attack.target_aircraft]["route_end_s"]
        if duration is None:
            issues.append({"code": "route_missing", "message": f"{attack.target_aircraft} has no generated route, so the attack window cannot be checked.", "field": f"{field}.start_s"})
        elif attack.end_s > duration:
            issues.append({"code": "attack_outside_route", "message": f"The attack ends at {attack.end_s:g} s but {attack.target_aircraft}'s route ends about {duration:g} s after arming.", "field": f"{field}.duration_s"})
    if not request.config.allow_overlap:
        by_target: dict[str, list[tuple[float, float, int]]] = {}
        for index, attack in enumerate(attacks):
            by_target.setdefault(attack.target_aircraft, []).append((attack.start_s, attack.end_s, index))
        for target, windows in by_target.items():
            windows.sort()
            for (s1, e1, i1), (s2, e2, i2) in zip(windows, windows[1:]):
                if s2 < e1:
                    issues.append({"code": "attacks_overlap", "message": f"Attacks {i1 + 1} and {i2 + 1} overlap on {target}; enable overlap explicitly to allow it.", "field": f"config.attacks.{i2}.start_s"})
    preset = request.preset_id
    if preset == "baseline" and attacks:
        issues.append({"code": "preset_baseline_has_attacks", "message": "The baseline preset has no attacks; remove them or clear the preset.", "field": "config.attacks"})
    if preset is not None and preset != "baseline" and not attacks:
        issues.append({"code": "preset_needs_attack", "message": f"The {PRESET_INFO[preset]['label']} preset needs at least one attack.", "field": "config.attacks"})
    if preset is not None and len(info) < PRESET_INFO[preset]["min_aircraft"]:
        issues.append({"code": "preset_needs_two_aircraft", "field": "preset_id",
                       "message": f"The {PRESET_INFO[preset]['label']} preset is not available for this plan. {PRESET_INFO[preset]['needs']}"})
    return issues


def _view(record: dict[str, Any], latest_version_by_scenario: dict[str, str], result_count: Optional[int] = None) -> dict[str, Any]:
    latest = latest_version_by_scenario.get(record["scenario_id"])
    count = experiment_result_counts([record["id"]]).get(record["id"], 0) if result_count is None else result_count
    return {**record, "preset_id": canonical_preset_id(record.get("preset_id")),
            "config": {**record["config"], "response_policy": RESPONSE_POLICY},
            "superseded": latest is not None and latest != record["scenario_version_id"], "executed": False,
            "latest_version_id": latest, "result_count": count, "has_results": count > 0,
            # never run: edit in place or delete outright. Has results: edits are saved as a copy; delete keeps the results.
            "edit_mode": "copy" if count else "in_place", "delete_keeps_results": count > 0,
            "implemented": record.get("status") == live_experiments.IMPLEMENTED,
        "run": live_experiments.run_state(record["id"], record.get("status") or "draft"),
            "implement_note": ("Implemented: it runs automatically in the next flight of this exact mission version and cannot be edited or deleted until Implement is switched off."
                               if record.get("status") == live_experiments.IMPLEMENTED else
                               "Not implemented: it does nothing until Implement is switched on. It then runs automatically in a flight of this exact version."),
            "note": "Defines a simulated, software-only attack on the monitor's copy of the GPS data; it never reaches the aircraft."}


def _latest_versions(context: AuthContext, scenario_ids: set[str]) -> dict[str, str]:
    include_all = has_permission(context.user.role, Permission.MISSION_READ_ALL)
    result = {}
    for scenario_id in scenario_ids:
        scenario = get_scenario(scenario_id, context.user.id, include_all=include_all)
        if scenario and scenario["versions"]:
            result[scenario_id] = scenario["versions"][0]["id"]
    return result


def _require_general(context: AuthContext) -> None:
    if context.user.role != "GENERAL":
        raise HTTPException(status_code=403, detail={"code": "read_only_role", "message": "Operator accounts can view Attack Lab experiments but not create or edit them."})


def _parse(body: dict) -> ExperimentRequest:
    try:
        return ExperimentRequest.model_validate(body)
    except ValidationError as error:
        raise HTTPException(status_code=422, detail={"code": "experiment_invalid", "message": "The experiment is invalid.", "issues": _pydantic_issues(error)}) from error


def _checked(context: AuthContext, request: ExperimentRequest):
    plan, _scenario, issues = load_pinned_plan(context, request.scenario_id, request.scenario_version_id)
    if plan is not None:
        issues = validate_experiment(request, plan)
    if issues:
        raise HTTPException(status_code=422, detail={"code": "experiment_invalid", "message": issues[0]["message"], "issues": issues})
    return plan


# --- routes ----------------------------------------------------------------------------------------------------

@router.get("/api/attack-lab/limits")
def attack_lab_limits(_context: AuthContext = Depends(require_permission(Permission.MISSION_READ_OWN))) -> dict:
    return {**attack_limits(), "name": ATTACK_LAB_NAME, "max_attacks": MAX_ATTACKS, "seed": {"min": 0, "max": SEED_MAX},
            "response": {"policy": RESPONSE_POLICY, "note": "Presets and experiments define the attack only. Isolation and handover are the operator's decisions in the Threat Monitor."},
            "handover": {"min_battery_pct": DEFAULT_MIN_BATTERY_PCT, "roles": ["standby", "decoy"],
                         "label": "Handover eligibility: minimum battery (%)",
                         "note": "Used later, when the operator considers a handover: an aircraft below this battery level is not offered. It never triggers a handover."},
            "presets": preset_catalogue()["presets"], "executes": False}


def _area_summary(plan) -> str:
    area = plan.operating_area
    if area is None:
        return "no operating area"
    if area.kind == "circle":
        return f"circle, radius {area.radius_m:g} m" if area.radius_m is not None else "circle"
    return f"polygon, {len(area.vertices)} vertices"


@router.get("/api/attack-lab/missions")
def list_missions(context: AuthContext = Depends(require_permission(Permission.MISSION_READ_OWN))) -> dict:
    """Saved schema-2 scenarios and their versions for the mission picker. Carries no attack or experiment data."""
    include_all = has_permission(context.user.role, Permission.MISSION_READ_ALL)
    current = latest_mission_deployment(context.user.id, include_all=include_all)
    missions, legacy_only = [], 0
    for summary in list_scenarios(context.user.id, include_all=include_all):
        scenario = get_scenario(summary["id"], context.user.id, include_all=include_all)
        if scenario is None:
            continue
        deployed_at = deployment_times_for_versions({item["id"] for item in scenario["versions"]})
        versions = []
        for index, version in enumerate(scenario["versions"]):
            intent = version.get("intent") or {}
            if intent.get("schema_version") != 2 or intent.get("mission_plan") is None:
                continue
            try:
                plan = ScenarioIntent.model_validate(intent).mission_plan
            except ValidationError:
                continue
            aircraft = [{"uav_id": uav, **item} for uav, item in _aircraft_info(plan).items()]
            durations = [item["duration_s"] for item in aircraft if item["duration_s"]]
            versions.append({
                "id": version["id"], "version_number": version["version_number"], "config_hash": version["config_hash"],
                "created_at": version["created_at"], "latest": index == 0, "superseded": index != 0,
                "deployed": version["id"] in deployed_at, "deployed_at": deployed_at.get(version["id"]),
                "in_mission_control": bool(current and current["scenario_version_id"] == version["id"]),
                "aircraft": aircraft, "estimated_duration_s": max(durations) if durations else None,
                "area_summary": _area_summary(plan), "objectives": list(plan.objectives),
                "presets": preset_catalogue(len(aircraft)),
            })
        if versions:
            missions.append({"scenario_id": scenario["id"], "title": scenario["title"], "versions": versions})
        else:
            legacy_only += 1
    return {"missions": missions, "legacy_only_count": legacy_only}


@router.get("/api/attack-lab/experiments")
def list_experiments(context: AuthContext = Depends(require_permission(Permission.MISSION_READ_OWN))) -> dict:
    records = list_attack_experiments(context.user.id, include_all=has_permission(context.user.role, Permission.MISSION_READ_ALL))
    latest = _latest_versions(context, {item["scenario_id"] for item in records})
    counts = experiment_result_counts([item["id"] for item in records])
    return {"experiments": [_view(item, latest, counts.get(item["id"], 0)) for item in records], **_results_storage()}


@router.get("/api/attack-lab/results")
def list_results(context: AuthContext = Depends(require_permission(Permission.MISSION_READ_OWN))) -> dict:
    """Stored results, including those whose experiment was deleted (marked `from a deleted experiment`)."""
    return {"results": list_experiment_results(context.user.id, include_all=has_permission(context.user.role, Permission.MISSION_READ_ALL)),
            "runner_available": True, **_results_storage()}


def _results_storage() -> dict[str, Any]:
    """Says plainly when the results table is missing (experiments then behave as never run) instead of failing later."""
    available = experiment_results_available()
    return {"results_storage": "available" if available else "missing", **({} if available else {"results_storage_message": RESULTS_STORAGE_MISSING})}


@router.get("/api/attack-lab/experiments/{experiment_id}")
def read_experiment(experiment_id: str, context: AuthContext = Depends(require_permission(Permission.MISSION_READ_OWN))) -> dict:
    record = get_attack_experiment(experiment_id)
    visible = {item["id"] for item in list_attack_experiments(context.user.id, include_all=has_permission(context.user.role, Permission.MISSION_READ_ALL))}
    if record is None or experiment_id not in visible:
        raise HTTPException(status_code=404, detail="Experiment not found.")
    return _view(record, _latest_versions(context, {record["scenario_id"]}))


@router.post("/api/attack-lab/validate")
def validate_endpoint(body: dict = Body(...), context: AuthContext = Depends(require_permission(Permission.MISSION_READ_OWN))) -> dict:
    try:
        request = ExperimentRequest.model_validate(body)
    except ValidationError as error:
        return {"valid": False, "issues": _pydantic_issues(error)}
    plan, _scenario, issues = load_pinned_plan(context, request.scenario_id, request.scenario_version_id)
    if plan is not None:
        issues = validate_experiment(request, plan)
    return {"valid": not issues, "issues": issues}


@router.post("/api/attack-lab/presets/{preset_id}/apply")
def apply_preset(preset_id: str, body: dict = Body(...), context: AuthContext = Depends(require_permission(Permission.MISSION_READ_OWN))) -> dict:
    preset_id = canonical_preset_id(preset_id) or ""
    if preset_id not in PRESET_IDS:
        raise HTTPException(status_code=404, detail={"code": "unknown_preset", "message": "Unknown preset."})
    plan, _scenario, issues = load_pinned_plan(context, str(body.get("scenario_id", "")), str(body.get("scenario_version_id", "")))
    if plan is None:
        raise HTTPException(status_code=422, detail={"code": "experiment_invalid", "message": issues[0]["message"], "issues": issues})
    if len(plan.aircraft) < PRESET_INFO[preset_id]["min_aircraft"]:
        issue = {"code": "preset_needs_two_aircraft", "field": "preset_id",
                 "message": f"The {PRESET_INFO[preset_id]['label']} preset is not available for this plan. {PRESET_INFO[preset_id]['needs']}"}
        raise HTTPException(status_code=422, detail={"code": "experiment_invalid", "message": issue["message"], "issues": [issue]})
    seed = body.get("seed", 1)
    return build_preset(preset_id, plan, int(seed) if isinstance(seed, int) and 0 <= seed <= SEED_MAX else 1)


@router.post("/api/attack-lab/experiments", status_code=201)
def create_experiment(request: Request, body: dict = Body(...), context: AuthContext = Depends(require_permission(Permission.SCENARIO_CREATE)),
                      _csrf: AuthContext = Depends(require_csrf)) -> dict:
    _require_general(context)
    parsed = _parse(body)
    _checked(context, parsed)
    saved = save_attack_experiment(context.user.id, parsed.name, parsed.scenario_id, parsed.scenario_version_id, parsed.preset_id,
                                   parsed.seed, parsed.status, parsed.config.model_dump(mode="json"))
    add_audit_event(action="attack_experiment_saved", outcome="success", reason="Simulated, software-only attack experiment defined; nothing executed.",
                    request_id=getattr(request.state, "request_id", "request-unavailable"), actor_id=context.user.id, actor_name=context.user.full_name,
                    target_type="attack_experiment", target_id=saved["id"], metadata={"preset_id": parsed.preset_id, "status": parsed.status, "attacks": len(parsed.config.attacks)})
    return _view(saved, _latest_versions(context, {saved["scenario_id"]}))


@router.put("/api/attack-lab/experiments/{experiment_id}")
def update_experiment(experiment_id: str, request: Request, body: dict = Body(...), context: AuthContext = Depends(require_permission(Permission.SCENARIO_CREATE)),
                      _csrf: AuthContext = Depends(require_csrf)) -> dict:
    _require_general(context)
    existing = get_attack_experiment(experiment_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Experiment not found.")
    if experiment_result_counts([experiment_id]).get(experiment_id):
        raise HTTPException(status_code=409, detail={"code": "has_results", "message": "This experiment has results, so it cannot be edited in place. Save your changes as a copy instead.",
                                                     "copy_url": f"/api/attack-lab/experiments/{experiment_id}/copy"})
    if existing.get("status") == live_experiments.IMPLEMENTED:
        raise HTTPException(status_code=409, detail={"code": "implemented", "message": "This experiment is implemented, so it cannot be edited. Switch Implement off first (or save a copy)."})
    parsed = _parse(body)
    _checked(context, parsed)
    saved = save_attack_experiment(existing["owner_user_id"], parsed.name, parsed.scenario_id, parsed.scenario_version_id, parsed.preset_id,
                                   parsed.seed, parsed.status, parsed.config.model_dump(mode="json"), experiment_id=experiment_id)
    return _view(saved, _latest_versions(context, {saved["scenario_id"]}))


@router.delete("/api/attack-lab/experiments/{experiment_id}", status_code=204, response_class=Response)
def remove_experiment(experiment_id: str, request: Request, context: AuthContext = Depends(require_permission(Permission.SCENARIO_CREATE)),
                      _csrf: AuthContext = Depends(require_csrf)) -> Response:
    _require_general(context)
    existing = get_attack_experiment(experiment_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Experiment not found.")
    if existing.get("status") == live_experiments.IMPLEMENTED:
        raise HTTPException(status_code=409, detail={"code": "implemented", "message": "This experiment is implemented, so it cannot be deleted. Switch Implement off first."})
    delete_attack_experiment(experiment_id)      # results, if any, are kept and marked as from a deleted experiment
    add_audit_event(action="attack_experiment_deleted", outcome="success", reason="Experiment definition deleted; any stored results were kept.",
                    request_id=getattr(request.state, "request_id", "request-unavailable"), actor_id=context.user.id, actor_name=context.user.full_name,
                    target_type="attack_experiment", target_id=experiment_id, metadata={"kept_results": experiment_result_counts([experiment_id]).get(experiment_id, 0)})
    return Response(status_code=204)


EXPERIMENT_FIELDS = ("name", "scenario_id", "scenario_version_id", "preset_id", "seed", "config", "status")


def next_copy_name(name: str, taken: set[str]) -> str:
    """\"name\" -> \"name v2\"; \"name v2\" -> \"name v3\"; skips names already used (the limit is 120 characters)."""
    match = re.match(r"^(.*?) v(\d{1,4})$", name)
    stem, number = (match.group(1), int(match.group(2)) + 1) if match else (name, 2)
    while True:
        suffix = f" v{number}"
        candidate = f"{stem[:120 - len(suffix)]}{suffix}"
        if candidate not in taken:
            return candidate
        number += 1


def _visible_experiment(experiment_id: str, context: AuthContext) -> dict[str, Any]:
    record = get_attack_experiment(experiment_id)
    visible = {item["id"] for item in list_attack_experiments(context.user.id, include_all=has_permission(context.user.role, Permission.MISSION_READ_ALL))}
    if record is None or experiment_id not in visible:
        raise HTTPException(status_code=404, detail="Experiment not found.")
    return record


def _save_copy(context: AuthContext, request: Request, source: dict[str, Any], body: Optional[ExperimentRequest], action: str) -> dict[str, Any]:
    names = {item["name"] for item in list_attack_experiments(context.user.id, include_all=True)}
    parsed = body or ExperimentRequest.model_validate({k: source[k] for k in ("name", "scenario_id", "scenario_version_id", "preset_id", "seed", "config", "status")})
    parsed = parsed.model_copy(update={"name": next_copy_name(source["name"], names), "status": "draft"})
    _checked(context, parsed)
    saved = save_attack_experiment(context.user.id, parsed.name, parsed.scenario_id, parsed.scenario_version_id, parsed.preset_id,
                                   parsed.seed, parsed.status, parsed.config.model_dump(mode="json"))
    add_audit_event(action=action, outcome="success", reason="Experiment copy saved; the original and its results are unchanged.",
                    request_id=getattr(request.state, "request_id", "request-unavailable"), actor_id=context.user.id, actor_name=context.user.full_name,
                    target_type="attack_experiment", target_id=saved["id"], metadata={"copied_from": source["id"]})
    return _view(saved, _latest_versions(context, {saved["scenario_id"]}), 0)


@router.post("/api/attack-lab/experiments/{experiment_id}/copy", status_code=201)
def copy_experiment(experiment_id: str, request: Request, body: Optional[dict] = Body(default=None), context: AuthContext = Depends(require_permission(Permission.SCENARIO_CREATE)),
                    _csrf: AuthContext = Depends(require_csrf)) -> dict:
    """Saves the experiment (optionally with edits in the body) as a new draft named `name v2`. The original and its results stay as they were."""
    _require_general(context)
    source = _visible_experiment(experiment_id, context)
    return _save_copy(context, request, source, _parse({**{k: source[k] for k in EXPERIMENT_FIELDS}, **(body or {})}) if body else None, "attack_experiment_copied")


@router.post("/api/attack-lab/experiments/{experiment_id}/repin")
def repin_experiment(experiment_id: str, request: Request, context: AuthContext = Depends(require_permission(Permission.SCENARIO_CREATE)),
                     _csrf: AuthContext = Depends(require_csrf)) -> dict:
    """Moves the experiment to the latest version of its mission without rebuilding the attacks. The attacks are re-checked against the new
    version first. A never-run experiment is updated in place; one with results is saved as a copy so the results keep their original version."""
    _require_general(context)
    source = _visible_experiment(experiment_id, context)
    latest = _latest_versions(context, {source["scenario_id"]}).get(source["scenario_id"])
    if latest is None or latest == source["scenario_version_id"]:
        raise HTTPException(status_code=409, detail={"code": "already_latest", "message": "This experiment is already pinned to the latest version."})
    request_body = ExperimentRequest.model_validate({**{k: source[k] for k in ("name", "scenario_id", "preset_id", "seed", "config", "status")}, "scenario_version_id": latest})
    if experiment_result_counts([experiment_id]).get(experiment_id):
        return _save_copy(context, request, source, request_body, "attack_experiment_repinned_copy")
    _checked(context, request_body)
    saved = save_attack_experiment(source["owner_user_id"], request_body.name, request_body.scenario_id, latest, request_body.preset_id, request_body.seed,
                                   request_body.status, request_body.config.model_dump(mode="json"), experiment_id=experiment_id)
    add_audit_event(action="attack_experiment_repinned", outcome="success", reason="Experiment re-pinned to the latest mission version; attacks unchanged.",
                    request_id=getattr(request.state, "request_id", "request-unavailable"), actor_id=context.user.id, actor_name=context.user.full_name,
                    target_type="attack_experiment", target_id=experiment_id, metadata={"from_version": source["scenario_version_id"], "to_version": latest})
    return _view(saved, _latest_versions(context, {saved["scenario_id"]}), 0)


class ImplementRequest(StrictModel):
    enabled: bool


@router.post("/api/attack-lab/experiments/{experiment_id}/implement")
def implement_experiment(experiment_id: str, payload: ImplementRequest, request: Request, context: AuthContext = Depends(require_permission(Permission.SCENARIO_CREATE)),
                         _csrf: AuthContext = Depends(require_csrf)) -> dict:
    """Switches the experiment's Implement switch. On: it runs automatically in every flight of its exact mission version (the schedule stays
    hidden until the run ends). Off: it is a plain definition again and can be edited or deleted."""
    _require_general(context)
    source = _visible_experiment(experiment_id, context)
    implemented = source["status"] == live_experiments.IMPLEMENTED
    if payload.enabled and not implemented:
        if not source["config"].get("attacks"):
            raise HTTPException(status_code=409, detail={"code": "nothing_to_run", "message": "This experiment has no attack to run, so there is nothing to implement. Add an attack first."})
        request_body = ExperimentRequest.model_validate({k: source[k] for k in EXPERIMENT_FIELDS})
        _checked(context, request_body)                       # the attacks must still fit the pinned version
        conflict = live_experiments.overlap_conflict(experiment_id, source["owner_user_id"], source["scenario_version_id"], source["config"]["attacks"])
        if conflict:
            raise HTTPException(status_code=409, detail={"code": "overlapping_experiments", "message": conflict})
    status = live_experiments.IMPLEMENTED if payload.enabled else "ready"
    if payload.enabled != implemented:
        saved = save_attack_experiment(source["owner_user_id"], source["name"], source["scenario_id"], source["scenario_version_id"], source["preset_id"],
                                       source["seed"], status, source["config"], experiment_id=experiment_id)
        add_audit_event(action="attack_experiment_implemented" if payload.enabled else "attack_experiment_unimplemented", outcome="success",
                        reason="Implement switched " + ("on: the experiment runs automatically in flights of its exact version." if payload.enabled else "off."),
                        request_id=getattr(request.state, "request_id", "request-unavailable"), actor_id=context.user.id, actor_name=context.user.full_name,
                        target_type="attack_experiment", target_id=experiment_id, metadata={"scenario_version_id": source["scenario_version_id"]})
    else:
        saved = source
    # Implement means NOW when the mission is already flying; otherwise it stays armed for the next flight and the answer says so.
    message = "Implement is off."
    if payload.enabled:
        from .research_routes import _deployment_roles
        already = live_experiments.run_state(experiment_id, saved["status"]).get("in_flight") or live_experiments.run_state(experiment_id, saved["status"])["state"] == "running"
        message = "Already armed in the running flight." if already else live_experiments.arm_active(experiment_id, context, _deployment_roles(context))["message"]
    else:
        live_experiments.disarm(experiment_id, context)
    return {**_view(saved, _latest_versions(context, {saved["scenario_id"]})), "message": message}


@router.post("/api/attack-lab/experiments/{experiment_id}/rearm")
def rearm_experiment(experiment_id: str, request: Request, context: AuthContext = Depends(require_permission(Permission.SCENARIO_CREATE)),
                     _csrf: AuthContext = Depends(require_csrf)) -> dict:
    """Back to ready (from implemented or completed): stops any injection of it at once, so it can be implemented again."""
    _require_general(context)
    source = _visible_experiment(experiment_id, context)
    if source["status"] in (live_experiments.IMPLEMENTED, live_experiments.COMPLETED):
        live_experiments.disarm(experiment_id, context)
        source = save_attack_experiment(source["owner_user_id"], source["name"], source["scenario_id"], source["scenario_version_id"], source["preset_id"],
                                        source["seed"], "ready", source["config"], experiment_id=experiment_id)
        add_audit_event(action="attack_experiment_rearmed", outcome="success", reason="Re-armed: back to ready.", request_id=getattr(request.state, "request_id", "request-unavailable"),
                        actor_id=context.user.id, actor_name=context.user.full_name, target_type="attack_experiment", target_id=experiment_id, metadata={})
    return {**_view(source, _latest_versions(context, {source["scenario_id"]})), "message": "Ready."}


@router.get("/api/attack-lab/active")
def active_attacks(_context: AuthContext = Depends(require_permission(Permission.MISSION_READ_OWN))) -> dict:
    """Attacks that are ON right now (aircraft, type, time left, how far the reported position is from the true one). Nothing about attacks not yet started."""
    return {"attacks": live_experiments.active_attacks(), "simulation_only": True}


@router.get("/api/attack-lab/live")
def live_status(context: AuthContext = Depends(require_permission(Permission.MISSION_READ_OWN))) -> dict:
    """For Mission Control: how many experiments are armed for the deployed mission version. Never the schedule, types or targets."""
    deployment = latest_mission_deployment(context.user.id, include_all=has_permission(context.user.role, Permission.MISSION_READ_ALL))
    return live_experiments.status_for_viewer(deployment["scenario_version_id"] if deployment else None)


@router.get("/api/attack-lab/results/export")
def export_results(context: AuthContext = Depends(require_permission(Permission.MISSION_READ_OWN))) -> Response:
    """Excel workbook of the stored run records the viewer may see (README, Runs, Attacks, Operator responses, Timeline). Read-only."""
    from .research.run_export import build_workbook
    results = list_experiment_results(context.user.id, include_all=has_permission(context.user.role, Permission.MISSION_READ_ALL))
    return Response(content=build_workbook(results), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="trinetra_run_records.xlsx"', "Cache-Control": "no-store"})
