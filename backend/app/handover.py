"""The live hand-over to another aircraft, run as a job with visible steps.

Software-only (PX4 SITL). An operator approves ONE hand-over of a threatened aircraft (the "original") to another aircraft (the "taker", usually a standby).
Nothing here starts on its own: a job exists only because an operator pressed and confirmed Reassign / Hand over, and every command it sends is for the two
aircraft of that approved hand-over.

Steps, in order (each is shown with its state, detail and times):

    checks            the taker is ready and the remaining route can be flown (done before anything is commanded; a refusal changes nothing)
    release_taker     a taker that already flies its own run is held and that run is ended (skipped when it has none)
    start_taker       the taker gets the remaining route of the original (a runtime assignment; the approved plan is never changed)
    taker_flying      the taker's run really is executing (waits longer, up to STALE_EXTRA_S, while its telemetry is stale, and says so)
    command_original  the original does what the operator chose: hold, return to launch, land here, or keep flying as a decoy
    roles             roles are swapped at run time, the story, audit log and research decision are written
    original_safe     the original is confirmed holding / on the ground and disarmed (return to launch and land) - or the step fails and says why
    land_fallback     ONLY for the original of this hand-over, ONLY when the operator chose Return to launch or Land and that was not confirmed:
                      a Land at its current position is sent. Written to the story and the audit log. Skipped otherwise.

`perform_reassign` (the existing synchronous endpoints) runs the steps up to `roles` in the request, exactly as before, and leaves the last two to a
background supervisor. The 202 endpoint runs every step in the background and the browser follows it with GET.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from fastapi import HTTPException, Request

from .security import AuthContext

LOGGER = logging.getLogger("trinetra.handover")

STEPS: tuple[tuple[str, str], ...] = (
    ("checks", "Checks before any command"),
    ("release_taker", "Release the taker's own run"),
    ("start_taker", "Start the taker on the remaining route"),
    ("taker_flying", "Taker flying the route"),
    ("command_original", "Command the original aircraft"),
    ("roles", "Swap roles and record the hand-over"),
    ("original_safe", "Original aircraft confirmed safe"),
    ("land_fallback", "Land fallback (only if Return / Land is not confirmed)"),
)
POLL_S = 2.0
STALE_EXTRA_S = 90.0          # extra patience while telemetry is stale (the owner asked for 1-2 minutes); the wait is always shown, never hidden
STALE_AFTER_S = 3.0           # telemetry older than this counts as stale
CONFIRM_S = 30.0              # how long PX4 has to show that Hold / Return / Land was engaged before the fallback
SAFE_CONFIRM_S = 900.0        # how long the original has to be on the ground and disarmed (a Return to launch may fly a long way back)
JOBS_KEPT = 50

_lock = threading.Lock()
_jobs: dict[str, "HandoverJob"] = {}

# Indirections the tests replace (no real waiting, no stray threads).
_now: Callable[[], float] = time.monotonic
_sleep: Callable[[float], None] = time.sleep


def _spawn(target: Callable[[], None], name: str) -> None:
    threading.Thread(target=target, name=name, daemon=True).start()


def _iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _message(error: HTTPException) -> str:
    return str(error.detail.get("message")) if isinstance(error.detail, dict) else str(error.detail)


class HandoverJob:
    KIND = "handover"                               # audit/story names: "<KIND>_finished"
    NOUN = "Hand-over"

    def __init__(self, *, request: Request, context: AuthContext, deployment: dict[str, Any], aircraft_id: str, taker: str, original: str, roles: dict[str, Any],
                 rejoin: dict[str, Any], run: Optional[dict[str, Any]], taker_run: Optional[dict[str, Any]], taker_plan: Any, taker_airborne: bool, derived: Any, chosen: dict[str, Any]):
        self.id = uuid.uuid4().hex
        self.request, self.context, self.deployment = request, context, deployment
        self.aircraft_id, self.taker, self.original = aircraft_id, taker, original
        self.takers: list[str] = [taker]           # every aircraft this job commands besides the original (one for a hand-over)
        self.roles, self.rejoin, self.run, self.taker_run = roles, rejoin, run, taker_run
        self.taker_plan, self.taker_airborne, self.derived, self.chosen = taker_plan, taker_airborne, derived, chosen
        self.created_at = _iso()
        self.finished_at: Optional[str] = None
        self.state = "running"                      # running | handed_over (taker flying, original being brought to safety) | completed | failed
        self.outcome = ""                           # the one-line result shown at the end
        self.steps = [{"key": key, "label": label, "status": "pending", "detail": "", "started_at": None, "finished_at": None} for key, label in STEPS]
        self.old_steps: list[str] = []              # the step sentences the synchronous endpoints have always returned
        self.started: Optional[dict[str, Any]] = None
        self.result: Optional[dict[str, Any]] = None
        self.error: Optional[dict[str, Any]] = None
        self.command_failed = ""                    # why the operator's command to the original did not go through ("" = it did)
        self.detail: dict[str, Any] = {"taker": taker, "original": original, "rejoin": rejoin, "taker_was": chosen["state"], "handover_job": self.id}

    # ------------------------------------------------------------------------------------------------ steps
    def step(self, key: str, status: str, detail: Optional[str] = None) -> None:
        with _lock:
            item = next(item for item in self.steps if item["key"] == key)
            if status == "running" and item["started_at"] is None:
                item["started_at"] = _iso()
            if status in ("ok", "failed", "skipped", "warning"):
                item["finished_at"] = _iso()
                item["started_at"] = item["started_at"] or item["finished_at"]
            item["status"] = status
            if detail is not None:
                item["detail"] = detail

    def status_of(self, key: str) -> str:
        return next(item["status"] for item in self.steps if item["key"] == key)

    def view(self) -> dict[str, Any]:
        with _lock:
            steps = [dict(item) for item in self.steps]
        return {"id": self.id, "kind": self.KIND, "takers": list(self.takers), "deployment_id": self.deployment["id"], "aircraft_id": self.aircraft_id, "taker": self.taker, "original": self.original,
                "state": self.state, "outcome": self.outcome, "created_at": self.created_at, "finished_at": self.finished_at, "by": self.context.user.full_name,
                "rejoin": self.rejoin, "steps": steps, "result": self.result, "error": self.error, "simulation_only": True}

    # ------------------------------------------------------------------------------------------------ reading the simulator
    def _oc(self):
        from . import operator_control
        return operator_control

    def _stale(self, aircraft_id: str) -> bool:
        vehicle = self._oc()._vehicle(aircraft_id)
        if vehicle is None or vehicle.get("status") != "connected":
            return True
        age = vehicle.get("telemetry_age_seconds")
        return isinstance(age, (int, float)) and age > STALE_AFTER_S

    def _run_state(self, run_id: Optional[str]) -> Optional[str]:
        if not run_id:
            return None
        from . import execution_routes as execution
        from .persistence.database import get_mission_execution
        current = get_mission_execution(run_id)
        if current is None:
            return None
        return execution.sync_execution(current, force=True)["state"]

    def _on_ground_disarmed(self, aircraft_id: str) -> Optional[bool]:
        """True: disarmed and on the ground; False: still armed or in the air; None: cannot tell (no fresh telemetry)."""
        if self._stale(aircraft_id):
            return None
        vehicle = self._oc()._vehicle(aircraft_id) or {}
        relative = (vehicle.get("position") or {}).get("relative_altitude_m")
        if vehicle.get("armed") is False and (not isinstance(relative, (int, float)) or relative <= self._oc().AIRBORNE_ABOVE_M):
            return True
        return False

    # ------------------------------------------------------------------------------------------------ stage A: hand the route over (as the synchronous endpoint always did)
    def run_handover(self) -> dict[str, Any]:
        """Release, start, wait for the taker, command the original, swap roles. Raises HTTPException exactly like the old synchronous code."""
        oc = self._oc()
        from . import execution_routes as execution
        from . import operator_state, research_routes
        from .persistence.database import update_mission_execution
        from .research import continuity
        from .telemetry.mission_executor import invoke_mission_executor

        request, context, deployment = self.request, self.context, self.deployment
        aircraft_id, taker = self.aircraft_id, self.taker
        current = "release_taker"
        try:
            if self.taker_run is not None:                 # an airborne taker with its own run: hold it, then release its executor (PX4 stays in Hold) so the new route can be sent
                self.step("release_taker", "running", f"{taker} flies its own run; holding it and ending that run.")
                taker_run = execution.sync_execution(self.taker_run, force=True)
                if taker_run.get("state") not in ("paused",):
                    execution._control("pause", taker_run["id"], request, context)
                    self.old_steps.append(f"{taker} was held")
                ended = invoke_mission_executor("end", instance=taker_run["instance_number"], timeout_seconds=20)
                if ended.get("failure"):
                    raise oc._error(502, "taker_release_failed", f"{taker}'s current run could not be released: {ended['failure']}")
                update_mission_execution(taker_run["id"], state="aborted", reason=f"Released so {taker} could take over {aircraft_id}'s route (reassign).", finished=True)
                self.old_steps.append(f"{taker}'s previous run was ended")
                self.step("release_taker", "ok", f"{taker}'s own run was ended; PX4 holds it until the new route is sent.")
            else:
                self.step("release_taker", "skipped", f"{taker} has no run of its own.")
            current = "start_taker"
            self.step("start_taker", "running", f"Uploading the remaining {self.rejoin['remaining_waypoints']} waypoints to {taker}.")
            # FIRST the taker: if it cannot start, nothing about the original has changed
            self.started = execution._start_one(request, context, deployment, self.derived, in_air=self.taker_airborne)
            with oc._lock:
                oc._flown[(deployment["id"], taker)] = {"run_id": self.started["id"], "aircraft": self.derived, "covering": aircraft_id}
            operator_state.save_flown(deployment["id"], taker, self.started["id"], self.derived, covering=aircraft_id)
            self.old_steps.append(f"{taker} started the remaining route (run {self.started['id'][:8]})" + ("" if self.taker_plan is not None else f"; {taker} is not in the deployed plan, so this route was assigned to it now and recorded in its run"))
            self.step("start_taker", "ok", f"Run {self.started['id'][:8]} started: {'from the air' if self.taker_airborne else 'take-off at its own position'}, then waypoint {self.rejoin['waypoint_number']} of {self.rejoin['of']} to the landing.")
            current = "taker_flying"
            self.step("taker_flying", "running", f"Waiting up to {oc.RUN_START_WAIT_S:g} s for {taker}'s run to be executing.")
            began = _now()
            flying, state, reason = oc._await_executing(self.started["id"])
            if not flying and state not in ("failed", "aborted", "completed") and self._stale(taker):
                self.step("taker_flying", "running", f"{taker}'s telemetry is stale and its run is still {state}; waiting up to {STALE_EXTRA_S:g} s more (not hidden: this is a slow start).")
                flying, state, reason = oc._await_executing(self.started["id"], STALE_EXTRA_S, tolerate_link_lost=True)
            waited = _now() - began
            if not flying:
                raise oc._error(502, "taker_not_flying", f"{taker}'s new run did not start flying ({state}): {reason}")
            self.old_steps.append(f"{taker} is flying it (state {state})")
            self.step("taker_flying", "ok", f"{taker}'s run is {state} (after {waited:.0f} s).")
        except HTTPException as error:
            message = _message(error)
            self.step(current, "failed", message)
            for key in ("taker_flying", "command_original", "roles", "original_safe", "land_fallback"):
                if self.status_of(key) == "pending":
                    self.step(key, "skipped", f"Not done: {taker} did not start, so {aircraft_id} was not changed.")
            oc._audit(request, context, "reassign", aircraft_id, "refused", f"{taker} did not start: {message}", self.detail)
            oc.story_add(deployment["id"], "operator_reassign_failed", f"{context.user.full_name} tried to hand {aircraft_id}'s route to {taker}, but it could not start: {message} {aircraft_id} was not changed.", aircraft=aircraft_id, by=context.user.full_name, data=self.detail)
            code = (error.detail or {}).get("code", "taker_start_failed") if isinstance(error.detail, dict) else "taker_start_failed"
            self.error = {"code": code, "message": f"{taker} could not start the route, so nothing was changed on {aircraft_id}: {message}", "steps_done": list(self.old_steps)}
            self._finish("failed", self.error["message"])
            raise HTTPException(status_code=error.status_code, detail=dict(self.error)) from error

        # the original does what the operator chose
        self.step("command_original", "running", f"Sending {self.original.replace('_', ' ')} to {aircraft_id}.")
        run = self.run
        try:
            if self.original == "hold":
                if run is not None and run.get("state") != "paused":
                    execution._control("pause", run["id"], request, context)
                original_result = f"{aircraft_id} is holding"
            elif self.original == "return_to_launch":
                if run is not None:
                    execution._control("abort", run["id"], request, context)
                    original_result = f"{aircraft_id} was sent back to launch"
                else:
                    self.command_failed = f"{aircraft_id} has no active run, so Return to launch could not be sent through it"
                    original_result = f"{aircraft_id} could not be sent back to launch: it has no active run"
            elif self.original == "land":
                execution.land_aircraft(aircraft_id, execution.LandRequest(confirm=True), request, context, context)
                original_result = f"{aircraft_id} is landing where it is"
            else:
                original_result = f"{aircraft_id} keeps flying its own route as a decoy"
        except HTTPException as error:
            message = _message(error)
            self.command_failed = message
            original_result = f"{aircraft_id} could not be put in the state you chose ({self.original.replace('_', ' ')}): {message}"
            self.detail["original_failed"] = True
        if self.command_failed:
            self.detail["original_failed"] = True
            self.step("command_original", "failed", original_result)
        else:
            self.step("command_original", "ok", original_result)

        self.step("roles", "running")
        new_original_role = "decoy" if self.original == "decoy" else "standby"
        taker_role = self.roles.get(aircraft_id) or "primary"
        operator_state.set_roles(deployment["id"], {taker: taker_role, aircraft_id: new_original_role})
        research_routes._roles_cache.clear()
        continuity.watch("handover", aircraft_id, taker, deployment["id"], (run or {}).get("id"), self.started["id"], context.user.full_name)
        message = f"{taker} took over {aircraft_id}'s route from waypoint {self.rejoin['waypoint_number']} of {self.rejoin['of']} as {taker_role}; {original_result}."
        oc.story_add(deployment["id"], "operator_reassign", f"{context.user.full_name} handed {aircraft_id}'s route to {taker}: {message}", aircraft=aircraft_id, by=context.user.full_name, data=self.detail)
        oc._audit(request, context, "reassign", aircraft_id, "success", message, {**self.detail, "steps": list(self.old_steps), "original_result": original_result, "new_roles": {taker: taker_role, aircraft_id: new_original_role}})
        oc._decision(context, aircraft_id, "response_reassign", taker, f"executed: {message}", {"assessment": None})
        self.step("roles", "ok", f"{taker} is now {taker_role}; {aircraft_id} is now {new_original_role}. Recorded in the story and the audit log.")
        self.result = {"aircraft_id": aircraft_id, "taker": taker, "outcome": "executed", "message": message, "steps": list(self.old_steps), "rejoin": self.rejoin,
                       "original_result": original_result, "new_roles": {taker: taker_role, aircraft_id: new_original_role}, "execution": self.started,
                       "handover_job_id": self.id, "simulation_only": True}
        with _lock:
            self.state = "handed_over"
            self.outcome = message
        return self.result

    # ------------------------------------------------------------------------------------------------ stage B: bring the original to safety (and the one fallback)
    def _wait(self, done: Callable[[], Optional[str]], seconds: float, aircraft_id: str, key: str, waiting: str) -> tuple[Optional[str], float]:
        """Polls `done` (returns a non-empty reason when finished) for `seconds`, plus up to STALE_EXTRA_S while the aircraft's telemetry is stale. Returns (reason or None, waited)."""
        began = _now()
        deadline = began + seconds
        extended = False
        while True:
            answer = done()
            if answer:
                return answer, _now() - began
            if _now() >= deadline:
                if not extended and self._stale(aircraft_id):
                    extended = True
                    deadline = _now() + STALE_EXTRA_S
                    self.step(key, "running", f"{waiting} {aircraft_id}'s telemetry is stale: waiting up to {STALE_EXTRA_S:g} s more.")
                else:
                    return None, _now() - began
            _sleep(POLL_S)

    def supervise(self) -> None:
        try:
            self._supervise()
        except Exception as error:  # noqa: BLE001 - a supervisor failure is reported on the job, never swallowed
            LOGGER.exception("hand-over supervisor failed")
            for key in ("original_safe", "land_fallback"):
                if self.status_of(key) in ("pending", "running"):
                    self.step(key, "failed", f"The supervisor stopped with an error: {error}")
            self._finish("failed", f"The hand-over supervisor stopped with an error: {error}")

    def _supervise(self) -> None:
        aircraft_id = self.aircraft_id
        run_id = (self.run or {}).get("id")
        if self.original == "decoy":
            self.step("original_safe", "skipped", f"You chose Continue as decoy: {aircraft_id} keeps flying its own route.")
            self.step("land_fallback", "skipped", "Not used: you chose Continue as decoy.")
            return self._finish("completed", self.outcome)
        if self.original == "hold":
            self.step("land_fallback", "skipped", "Not used for Hold: holding was your choice, so nothing else is sent.")
            if self.command_failed:
                self.step("original_safe", "failed", f"Hold was not sent: {self.command_failed}")
                return self._finish("failed", f"{self.outcome} Hold was not confirmed.")
            if run_id is None:
                self.step("original_safe", "warning", f"{aircraft_id} had no active run, so no Hold was sent; it is not flying a mission of TRINETRA's.")
                return self._finish("completed", self.outcome)
            self.step("original_safe", "running", f"Waiting for {aircraft_id} to report Hold.")
            reason, waited = self._wait(lambda: "paused" if self._run_state(run_id) == "paused" else None, CONFIRM_S, aircraft_id, "original_safe", "Hold not reported yet.")
            if reason:
                self.step("original_safe", "ok", f"{aircraft_id} is holding (confirmed after {waited:.0f} s).")
                return self._finish("completed", self.outcome)
            self.step("original_safe", "failed", f"{aircraft_id} did not report Hold within {waited:.0f} s (run state {self._run_state(run_id)}).")
            return self._finish("failed", f"{self.outcome} Hold was not confirmed.")

        # Return to launch or Land: engaged? then on the ground and disarmed?
        engaged_states = {"returning", "landing"} if self.original == "return_to_launch" else {"landing"}
        self.step("original_safe", "running", f"Waiting for {aircraft_id} to {'return to launch' if self.original == 'return_to_launch' else 'land'}.")

        def engaged() -> Optional[str]:
            state = self._run_state(run_id)
            if state in engaged_states or state in ("aborted", "completed"):
                return f"run {state}"
            if self._on_ground_disarmed(aircraft_id):
                return "on the ground and disarmed"
            return None

        fallback_why = ""
        if self.command_failed:
            fallback_why = f"{'Return to launch' if self.original == 'return_to_launch' else 'Land'} was not sent: {self.command_failed}"
        else:
            reason, waited = self._wait(engaged, CONFIRM_S, aircraft_id, "original_safe", "Not engaged yet.")
            if not reason:
                fallback_why = f"{aircraft_id} did not show {'Return to launch' if self.original == 'return_to_launch' else 'Land'} within {waited:.0f} s (run state {self._run_state(run_id)})"
            else:
                self.step("original_safe", "running", f"{aircraft_id}: {reason} after {waited:.0f} s; waiting until it is on the ground and disarmed.")
        if fallback_why:
            self._land_fallback(fallback_why)

        def safe() -> Optional[str]:
            if self._on_ground_disarmed(aircraft_id):
                return "on the ground and disarmed"
            state = self._run_state(run_id)
            if state in ("link_lost", "failed") and self.status_of("land_fallback") == "pending":
                self._land_fallback(f"{aircraft_id}'s run became {state} while it was not yet on the ground")
            return None

        reason, waited = self._wait(safe, SAFE_CONFIRM_S, aircraft_id, "original_safe", "Not on the ground yet.")
        if self.status_of("land_fallback") == "pending":
            self.step("land_fallback", "skipped", f"Not needed: {'Return to launch' if self.original == 'return_to_launch' else 'Land'} was confirmed.")
        if reason:
            self.step("original_safe", "ok", f"{aircraft_id} is {reason} (confirmed {waited:.0f} s after the command).")
            return self._finish("completed", self.outcome)
        self.step("original_safe", "failed", f"{aircraft_id} was NOT confirmed on the ground and disarmed within {waited:.0f} s"
                  + (" (its telemetry is stale)." if self._stale(aircraft_id) else "."))
        return self._finish("failed", f"{self.outcome} {aircraft_id} was not confirmed safe.")

    def _land_fallback(self, why: str) -> None:
        """Land at the current position: ONLY the original of this approved hand-over, ONLY once, written to the story and the audit log."""
        oc = self._oc()
        from . import execution_routes as execution
        aircraft_id = self.aircraft_id
        self.step("land_fallback", "running", f"{why}. Sending Land at its current position to {aircraft_id}.")
        try:
            execution.land_aircraft(aircraft_id, execution.LandRequest(confirm=True), self.request, self.context, self.context)
            outcome, text = "success", f"Land fallback sent to {aircraft_id} (part of the hand-over {self.context.user.full_name} approved): {why}."
            self.step("land_fallback", "ok", f"Land sent: {why}.")
        except HTTPException as error:
            outcome, text = "refused", f"Land fallback for {aircraft_id} was refused: {_message(error)} (reason for the fallback: {why})."
            self.step("land_fallback", "failed", text)
        oc._audit(self.request, self.context, "handover_land_fallback", aircraft_id, outcome, text, {"handover_job": self.id, "taker": self.taker, "why": why})
        oc.story_add(self.deployment["id"], "handover_land_fallback", text, aircraft=aircraft_id, by=self.context.user.full_name, data={"handover_job": self.id, "why": why, "outcome": outcome})

    def _finish(self, state: str, outcome: str) -> None:
        with _lock:
            already = self.finished_at is not None
            self.state, self.outcome, self.finished_at = state, outcome, self.finished_at or _iso()
        if already or self.result is None:
            return
        oc = self._oc()
        summary = "; ".join(f"{item['label']}: {item['status']}" for item in self.steps)
        oc._audit(self.request, self.context, f"{self.KIND}_finished", self.aircraft_id, "success" if state == "completed" else "failed", outcome[:500],
                  {"handover_job": self.id, "taker": self.taker, "takers": list(self.takers), "steps": [{k: item[k] for k in ("key", "status", "detail")} for item in self.steps]})
        oc.story_add(self.deployment["id"], f"{self.KIND}_finished", f"{self.NOUN} of {self.aircraft_id} to {self.taker} {'completed' if state == 'completed' else 'ended with a problem'}: {summary}.",
                     aircraft=self.aircraft_id, by=self.context.user.full_name, data={"handover_job": self.id, "state": state})

    def run_all(self) -> None:
        try:
            self.run_handover()
        except HTTPException:
            return
        except Exception as error:  # noqa: BLE001
            LOGGER.exception("hand-over failed")
            self.error = {"code": "handover_error", "message": f"The hand-over stopped with an error: {error}"}
            for item in self.steps:
                if item["status"] in ("pending", "running"):
                    self.step(item["key"], "failed" if item["status"] == "running" else "skipped", "Stopped by an internal error." if item["status"] == "running" else "Not done.")
            self._finish("failed", self.error["message"])
            return
        self.supervise()


# ---------------------------------------------------------------------------------------------------- the registry
def busy_reason(aircraft_id: str) -> Optional[str]:
    """Why an aircraft cannot be part of another hand-over or reallocation right now (None: it can)."""
    with _lock:
        for job in _jobs.values():
            if job.finished_at is not None:
                continue
            if aircraft_id in job.takers and job.state == "running":
                return f"it is taking over {job.aircraft_id}'s route right now" if job.KIND == "handover" else f"it is taking over part of {job.aircraft_id}'s route right now"
            if aircraft_id == job.aircraft_id:
                return f"it is being handed over to {job.taker} right now" if job.state == "running" else f"it is being brought back safely after a {job.NOUN.lower()}"
    return None


def register(job: HandoverJob) -> None:
    for aircraft in (job.aircraft_id, *job.takers):
        reason = busy_reason(aircraft)
        if reason:
            from .operator_control import _error
            raise _error(409, "handover_running", f"{aircraft} cannot be part of a new hand-over: {reason}.")
    with _lock:
        _jobs[job.id] = job
        finished = [key for key, item in _jobs.items() if item.finished_at is not None]
        for key in finished[: max(0, len(_jobs) - JOBS_KEPT)]:
            _jobs.pop(key, None)


def get(job_id: str) -> Optional[HandoverJob]:
    with _lock:
        return _jobs.get(job_id)


def for_deployment(deployment_id: str) -> list[HandoverJob]:
    with _lock:
        return sorted((job for job in _jobs.values() if job.deployment["id"] == deployment_id), key=lambda job: job.created_at, reverse=True)


def reset_for_tests() -> None:
    with _lock:
        _jobs.clear()
