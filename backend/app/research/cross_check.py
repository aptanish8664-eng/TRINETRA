"""Cooperative cross-check: SIMULATED inter-aircraft ranging compared with the distances implied by reported GPS.

SIMULATED RANGING. READ THIS FIRST.
TRINETRA has no ranging radio. In this software-only simulator the "measured" distance between two aircraft is
SIMULATED: `SimulatedRanging` takes the simulator's true poses (Gazebo when live, the kinematic simulator offline) and
turns them into one noisy number per pair (Gaussian noise, random dropouts, a maximum range). Only those per-pair
distances reach the detector. The detector (`pair_check`, `fleet_check`, `sustained_scores`, `CrossCheckTracker`) never
receives any aircraft's own true position: it compares each simulated distance with the distance between the two
aircraft's REPORTED GPS positions (the monitor's copy, including any Attack Lab change). None of this is real ranging or
real flight evidence.

What the cross-check can and cannot see
* One aircraft whose reported GPS is moved: every distance to it disagrees. Its score (the lower median of its pair
  scores) is high; the others' scores stay low because most of their pairs still agree.
* Two aircraft: one distance. A disagreement cannot be pinned on either, so both are shown and the level is capped at Watch.
* One aircraft: nothing to compare. The cross-check is inactive.
* A parked (disarmed) aircraft with a GPS fix also takes part, as a reference that does not move.
* The whole fleet moved by the same offset: every distance is unchanged, so the cross-check cannot see it.
* An attacker who knows the other aircraft's positions can choose a false position that keeps some or all distances
  (for three aircraft, the mirror image across the line through the other two keeps both). The cross-check cannot see that either.

How it feeds the threat level (decided with the operator; see docs/CROSS_CHECK.md)
* The gradient-boosting model stays the primary detector. The cross-check adds a probability that is fused with it:
  alone it can reach at most Suspected; Confirmed needs the model itself at Watch or above; with two aircraft it is capped at Watch.
* `TRINETRA_CROSS_CHECK`: "evidence" (default: shown, never changes the level), "on" (fused as above), "off" (not computed).
"""
from __future__ import annotations

import math
import os
import threading
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional, Sequence

import numpy as np

from . import suggestions

SIMULATED_RANGING_NOTE = ("Inter-aircraft distances are SIMULATED from the simulator's true poses (Gaussian noise, dropouts, maximum range). "
                          "TRINETRA has no ranging radio. The cross-check never sees an aircraft's own true position: it only compares each "
                          "simulated distance with the distance between the two aircraft's reported GPS positions.")

# --- simulated ranging sensor (approved: sigma 1 m, 2% dropouts, 2 km range; 0.3 m and 3 m are evaluated offline) ---------------------
RANGING_SIGMA_M = 1.0
RANGING_DROPOUT = 0.02
RANGING_MAX_RANGE_M = 2000.0

# --- detector constants ----------------------------------------------------------------------------------------------------------------
TIMING_UNCERTAINTY_S = 0.25       # residual timing error between a GPS sample and the ranging instant after propagation
DEFAULT_GPS_SIGMA_M = 1.0         # live: GPS_RAW_INT "eph" is HDOP x 100 (unitless), so it only scales this per-axis 1-sigma (never below it)
PERSIST_S = 3.0                   # a score counts only once it has held for 3 s (the minimum over the last 3 s)
RESET_GAP_S = 5.0                 # a longer hole in the history starts the 3 s again
POSE_MAX_AGE_S = 1.0              # live: a Gazebo pose older than this is not used to simulate ranging
# Z_WATCH: the sustained score at which the cross-check alone reaches Watch (p = 0.30); Suspected at 2 x Z_WATCH.
# Chosen OFFLINE on the cross-check validation split only (highest detection with at most 1 sustained false alarm per hour on
# attack-free flight, sigma 1 m), see docs/CROSS_CHECK.md. Never tuned on the test split or on live flights.
Z_WATCH = 0.9                     # docs/cross_check_results.json "tuning" (validation, sigma 1 m, 1/h budget)
P_MAX = 0.95
CAP_ALONE = round(suggestions.CONFIRMED_AT - 0.01, 2)     # cross-check alone: at most Suspected
CAP_TWO_AIRCRAFT = round(suggestions.SUGGEST_ACT - 0.01, 2)  # two aircraft (unattributed): at most Watch
MODES = ("on", "evidence", "off")


def mode() -> str:
    """`TRINETRA_CROSS_CHECK`: evidence (default) | on | off. Anything unrecognised falls back to "evidence", which never changes a level.
    The default follows the operator's rule: the offline evaluation showed that fusing raises false alarms, so it is opt-in."""
    value = os.environ.get("TRINETRA_CROSS_CHECK", "evidence").strip().lower()
    if value in ("0", "false", "no", "off", "disabled"):
        return "off"
    if value in ("on", "1", "true", "yes", "fused"):
        return "on"
    return "evidence"


# --- the simulated sensor: the ONLY place that touches true positions ----------------------------------------------------------------------
@dataclass(frozen=True)
class RangingConfig:
    sigma_m: float = RANGING_SIGMA_M
    dropout: float = RANGING_DROPOUT
    max_range_m: float = RANGING_MAX_RANGE_M


@dataclass
class RangeSet:
    """What the simulated radio delivered at one instant: one distance per pair, and why the other pairs have none."""
    ranges: dict[tuple[str, str], float]
    missing: dict[tuple[str, str], str]


def pair_key(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a < b else (b, a)


class SimulatedRanging:
    """SIMULATED inter-aircraft ranging. Takes true positions, returns only per-pair distances (noise, dropouts, max range)."""

    def __init__(self, config: RangingConfig = RangingConfig(), seed: Optional[int] = None):
        self.config = config
        self.rng = np.random.default_rng(seed)
        self._lock = threading.Lock()

    def measure(self, true_positions: Mapping[str, Sequence[float]]) -> RangeSet:
        ids = sorted(true_positions)
        ranges: dict[tuple[str, str], float] = {}
        missing: dict[tuple[str, str], str] = {}
        with self._lock:
            for i, a in enumerate(ids):
                for b in ids[i + 1:]:
                    truth = float(np.linalg.norm(np.asarray(true_positions[a], dtype=float) - np.asarray(true_positions[b], dtype=float)))
                    if truth > self.config.max_range_m:
                        missing[(a, b)] = "out_of_range"
                    elif self.rng.random() < self.config.dropout:
                        missing[(a, b)] = "dropout"
                    else:
                        ranges[(a, b)] = max(0.0, truth + float(self.rng.normal(0.0, self.config.sigma_m)))
        return RangeSet(ranges, missing)


def measure_series(true_a: np.ndarray, true_b: np.ndarray, config: RangingConfig, rng: np.random.Generator) -> np.ndarray:
    """Offline: simulated ranges for one pair over a whole flight (NaN where the radio delivered nothing)."""
    truth = np.linalg.norm(true_a - true_b, axis=1)
    measured = np.maximum(0.0, truth + rng.normal(0.0, config.sigma_m, len(truth)))
    measured[rng.random(len(truth)) < config.dropout] = np.nan
    measured[truth > config.max_range_m] = np.nan
    return measured


# --- the detector: reported GPS and simulated distances only --------------------------------------------------------------------------
@dataclass(frozen=True)
class Reported:
    """One aircraft as the monitor knows it: REPORTED GPS in a frame shared by the fleet (metres), its velocity, its accuracy,
    and how much older this GPS sample is than the ranging instant (positive = older; it is propagated forward)."""
    position: np.ndarray
    velocity: np.ndarray
    sigma_m: float
    age_s: float = 0.0


def pair_z(pa: np.ndarray, pb: np.ndarray, va: np.ndarray, vb: np.ndarray, sigma_a: Any, sigma_b: Any, age_a: Any, age_b: Any,
           measured: np.ndarray, sigma_r: float) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Vectorised over samples: (z, difference = measured - expected, expected, sigma). Positions/velocities are (N, 3) or (3,)."""
    pa = np.atleast_2d(pa) + np.atleast_2d(va) * np.atleast_1d(age_a)[:, None]
    pb = np.atleast_2d(pb) + np.atleast_2d(vb) * np.atleast_1d(age_b)[:, None]
    delta = pa - pb
    expected = np.linalg.norm(delta, axis=1)
    unit = delta / np.maximum(expected, 1e-6)[:, None]
    range_rate = np.abs(np.sum(unit * (np.atleast_2d(va) - np.atleast_2d(vb)), axis=1))
    sigma = np.sqrt(sigma_r ** 2 + np.asarray(sigma_a, dtype=float) ** 2 + np.asarray(sigma_b, dtype=float) ** 2 + (range_rate * TIMING_UNCERTAINTY_S) ** 2)
    difference = np.asarray(measured, dtype=float) - expected
    return np.abs(difference) / sigma, difference, expected, sigma


def pair_check(a: Reported, b: Reported, measured: float, sigma_r: float = RANGING_SIGMA_M) -> dict[str, float]:
    z, difference, expected, sigma = pair_z(a.position, b.position, a.velocity, b.velocity, a.sigma_m, b.sigma_m, a.age_s, b.age_s,
                                             np.array([measured]), sigma_r)
    return {"z": float(z[0]), "difference_m": float(difference[0]), "gps_implied_m": float(expected[0]), "measured_m": float(measured), "sigma_m": float(sigma[0])}


def median_low(values: Sequence[float]) -> float:
    ordered = sorted(values)
    return float(ordered[(len(ordered) - 1) // 2])


def reason_text(aircraft_id: str, pair: Mapping[str, Any], attributable: bool) -> str:
    text = (f"distance to {pair['peer']} differs by {abs(pair['difference_m']):.0f} m from its GPS-implied value "
            f"(simulated ranging {pair['measured_m']:.0f} m, GPS {pair['gps_implied_m']:.0f} m)")
    if not attributable:
        text += f"; with only {aircraft_id} and {pair['peer']} in range the cross-check cannot tell which of the two is wrong"
    return text


def peers_in_range(reported: Mapping[str, Reported], max_range_m: float = RANGING_MAX_RANGE_M) -> dict[str, int]:
    """How many other aircraft each one should be able to range, judged from REPORTED positions (the detector knows nothing else)."""
    ids = sorted(reported)
    count = {aircraft: 0 for aircraft in ids}
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            if float(np.linalg.norm(np.asarray(reported[a].position) - np.asarray(reported[b].position))) <= max_range_m:
                count[a] += 1
                count[b] += 1
    return count


def fleet_check(reported: Mapping[str, Reported], ranges: RangeSet, sigma_r: float = RANGING_SIGMA_M,
                max_range_m: float = RANGING_MAX_RANGE_M) -> dict[str, Optional[dict[str, Any]]]:
    """Per aircraft at one instant: its pairs (worst first), its score (lower median of its pair z), and whether it is attributable
    (at least two peers within ranging distance, so a disagreement can be pinned on one aircraft)."""
    in_range = peers_in_range(reported, max_range_m)
    pairs: dict[str, list[dict[str, Any]]] = {aircraft: [] for aircraft in reported}
    for (a, b), measured in ranges.ranges.items():
        if a not in reported or b not in reported:
            continue
        check = pair_check(reported[a], reported[b], measured, sigma_r)
        pairs[a].append({"peer": b, **check})
        pairs[b].append({"peer": a, **check})
    out: dict[str, Optional[dict[str, Any]]] = {}
    for aircraft, items in pairs.items():
        if not items:
            out[aircraft] = None
            continue
        score = median_low([item["z"] for item in items])
        items.sort(key=lambda item: -item["z"])
        # the pair that sets the score: the strongest pair at or below the lower median (what the score actually rests on)
        headline = next(item for item in items if item["z"] <= score + 1e-12)
        attributable = in_range[aircraft] >= 2
        out[aircraft] = {"score": score, "pairs": items, "headline": headline, "attributable": attributable,
                         "missing": sorted(f"{peer} ({why})" for (x, y), why in ranges.missing.items() for peer in ((y,) if x == aircraft else (x,) if y == aircraft else ())
                                           if peer in reported)}
    return out


def sustained_scores(t: np.ndarray, score: np.ndarray, persist_s: float = PERSIST_S) -> np.ndarray:
    """Minimum score over the last `persist_s` seconds (NaN = no score that instant). NaN until the history covers `persist_s`
    or after a hole longer than RESET_GAP_S (the history restarts). Shared by the offline evaluation and the live tracker."""
    t = np.asarray(t, dtype=float)
    score = np.asarray(score, dtype=float)
    out = np.full(len(t), np.nan)
    start = 0
    for i in range(len(t)):
        if i > 0 and t[i] - t[i - 1] > RESET_GAP_S:
            start = i
        if t[i] - t[start] < persist_s - 1e-6:
            continue
        lo = start + int(np.searchsorted(t[start:i + 1], t[i] - persist_s - 1e-6))
        window = score[lo:i + 1]
        window = window[np.isfinite(window)]
        if len(window) >= 2:
            out[i] = float(window.min())
    return out


def probability(z: Optional[float], z_watch: float = Z_WATCH) -> Optional[float]:
    """Sustained score to a probability on the operator's scale: Watch (0.30) at z_watch, Suspected (0.60) at 2 x z_watch, then
    towards P_MAX. A display scale anchored on the validation threshold, NOT a calibrated probability."""
    if z is None or not math.isfinite(z):
        return None
    z = max(0.0, float(z))
    if z < z_watch:
        return round(suggestions.SUGGEST_WATCH * z / z_watch, 4)
    if z < 2 * z_watch:
        return round(suggestions.SUGGEST_WATCH + (suggestions.SUGGEST_ACT - suggestions.SUGGEST_WATCH) * (z - z_watch) / z_watch, 4)
    return round(suggestions.SUGGEST_ACT + (P_MAX - suggestions.SUGGEST_ACT) * (1.0 - math.exp(-(z - 2 * z_watch) / z_watch)), 4)


def probability_array(z: np.ndarray, z_watch: float = Z_WATCH) -> np.ndarray:
    z = np.maximum(0.0, np.nan_to_num(np.asarray(z, dtype=float), nan=0.0))
    watch, act = suggestions.SUGGEST_WATCH, suggestions.SUGGEST_ACT
    low = watch * z / z_watch
    mid = watch + (act - watch) * (z - z_watch) / z_watch
    high = act + (P_MAX - act) * (1.0 - np.exp(-(z - 2 * z_watch) / z_watch))
    return np.where(z < z_watch, low, np.where(z < 2 * z_watch, mid, high))


def cap_for(p_model: Optional[float], attributable: bool) -> tuple[float, Optional[str]]:
    if not attributable:
        return CAP_TWO_AIRCRAFT, "two_aircraft"
    if p_model is None or p_model < suggestions.SUGGEST_WATCH:
        return CAP_ALONE, "model_below_watch"
    return P_MAX, None


def fuse(p_model: Optional[float], p_cross: Optional[float], attributable: bool, current_mode: Optional[str] = None) -> dict[str, Any]:
    """The probability the threat level uses. Model first; the cross-check can raise it, within the approved caps:
    alone at most Suspected, Confirmed only with the model at Watch or above, two aircraft at most Watch. "evidence" mode never changes it."""
    current_mode = current_mode or mode()
    if current_mode != "on" or p_cross is None:
        return {"probability": p_model, "source": "model", "cap": None, "capped": False}
    cap, why = cap_for(p_model, attributable)
    contribution = min(float(p_cross), cap)
    if p_model is not None and p_model >= contribution:
        return {"probability": p_model, "source": "model", "cap": why, "capped": p_cross > cap}
    return {"probability": round(contribution, 4), "source": "cross_check", "cap": why, "capped": p_cross > cap}


def fuse_array(p_model: np.ndarray, p_cross: np.ndarray, attributable: np.ndarray) -> np.ndarray:
    """Offline: `fuse` over arrays (p_cross NaN = no cross-check)."""
    p_model = np.asarray(p_model, dtype=float)
    cap = np.where(~np.asarray(attributable, dtype=bool), CAP_TWO_AIRCRAFT, np.where(p_model < suggestions.SUGGEST_WATCH, CAP_ALONE, P_MAX))
    contribution = np.minimum(np.nan_to_num(np.asarray(p_cross, dtype=float), nan=0.0), cap)
    return np.maximum(p_model, contribution)


# --- live glue: reported state from the monitor's window, ranging from Gazebo poses, history per aircraft ----------------------------------
EARTH_RADIUS_M = 6_378_137.0


def model_name_for(aircraft_id: str) -> Optional[str]:
    """px4-N is Gazebo model x500_{N-1} (the same mapping the fleet check uses)."""
    if not aircraft_id.startswith("px4-") or not aircraft_id[4:].isdigit():
        return None
    return f"x500_{int(aircraft_id[4:]) - 1}"


def origin_offset(origin: tuple[float, float, float], reference: tuple[float, float, float]) -> np.ndarray:
    """East/north/up of one aircraft's detector origin from the fleet reference origin (flat earth, as the detector window uses)."""
    lat0, lon0, alt0 = reference
    lat, lon, alt = origin
    return np.array([math.radians(lon - lon0) * EARTH_RADIUS_M * math.cos(math.radians(lat0)), math.radians(lat - lat0) * EARTH_RADIUS_M, alt - alt0])


def gps_sigma(gps_raw: Optional[Mapping[str, Any]]) -> float:
    hdop = (gps_raw or {}).get("eph_m")
    return DEFAULT_GPS_SIGMA_M * max(1.0, float(hdop)) if isinstance(hdop, (int, float)) and math.isfinite(hdop) else DEFAULT_GPS_SIGMA_M * 2.0


class CrossCheckTracker:
    """Per-aircraft score history (wall clock) for the 3 s persistence. Thread-safe; bounded."""

    def __init__(self, persist_s: float = PERSIST_S):
        self.persist_s = persist_s
        self._lock = threading.Lock()
        self._history: dict[str, list[tuple[float, float]]] = {}

    def add(self, aircraft_id: str, now: float, score: Optional[float]) -> Optional[float]:
        with self._lock:
            history = self._history.setdefault(aircraft_id, [])
            if history and now - history[-1][0] > RESET_GAP_S:
                history.clear()
            if history and now <= history[-1][0]:
                return self._sustained(history)
            history.append((now, math.nan if score is None else float(score)))
            while len(history) > 2 and history[1][0] <= now - self.persist_s - 2.0:
                history.pop(0)
            return self._sustained(history)

    def _sustained(self, history: list[tuple[float, float]]) -> Optional[float]:
        t = np.array([item[0] for item in history])
        s = np.array([item[1] for item in history])
        value = sustained_scores(t, s, self.persist_s)[-1] if len(t) else math.nan
        return None if not math.isfinite(value) else float(value)

    def forget_except(self, keep: Iterable[str]) -> None:
        keep = set(keep)
        with self._lock:
            for key in [key for key in self._history if key not in keep]:
                self._history.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._history.clear()


def inactive(reason: str, current_mode: str, fleet_size: int = 0) -> dict[str, Any]:
    return {"state": "inactive", "mode": current_mode, "simulated_ranging": True, "note": SIMULATED_RANGING_NOTE, "inactive_reason": reason,
            "fleet_size": fleet_size, "probability": None, "score": None, "reason": None, "pairs": []}


def live_check(entries: Mapping[str, dict[str, Any]], pose_models: Mapping[str, Mapping[str, Any]], ranging: SimulatedRanging,
               tracker: CrossCheckTracker, now: float, current_mode: Optional[str] = None) -> dict[str, dict[str, Any]]:
    """One live tick. `entries[aircraft_id]` = {"reported": Reported in the fleet frame, or None + "why"} built from the monitor's
    GPS window only. `pose_models[model_name]` = the Gazebo snapshot model (status, telemetry_age_seconds, position_m): used ONLY
    to simulate the ranging. Returns the cross-check block for every aircraft in `entries`."""
    current_mode = current_mode or mode()
    out: dict[str, dict[str, Any]] = {}
    usable: dict[str, Reported] = {}
    truths: dict[str, tuple[float, float, float]] = {}
    for aircraft_id, entry in entries.items():
        pose = pose_models.get(model_name_for(aircraft_id) or "")
        if entry.get("reported") is None:
            out[aircraft_id] = inactive(entry.get("why") or "no reported GPS window", current_mode)
        elif pose is None:
            out[aircraft_id] = inactive("no simulator pose for this aircraft, so no simulated ranging", current_mode)
        elif pose.get("status") != "connected" or float(pose.get("telemetry_age_seconds") or 0.0) > POSE_MAX_AGE_S:
            out[aircraft_id] = inactive(f"simulated ranging link stale (pose {float(pose.get('telemetry_age_seconds') or 0.0):.1f} s old)", current_mode)
        else:
            reported = entry["reported"]
            age = float(pose.get("telemetry_age_seconds") or 0.0)
            # bring the GPS sample to the instant of the pose the ranging was simulated from
            usable[aircraft_id] = Reported(reported.position, reported.velocity, reported.sigma_m, reported.age_s - age)
            position = pose["position_m"]
            truths[aircraft_id] = (float(position["x"]), float(position["y"]), float(position["z"]))
    if len(usable) < 2:
        for aircraft_id in usable:
            out[aircraft_id] = inactive("needs at least two aircraft with a live link and a fresh pose", current_mode, len(usable))
        for aircraft_id in out:
            tracker.add(aircraft_id, now, None)
        return out
    ranges = ranging.measure(truths)               # truth stops here: only per-pair distances go on
    checks = fleet_check(usable, ranges, ranging.config.sigma_m, ranging.config.max_range_m)
    for aircraft_id in out:
        tracker.add(aircraft_id, now, None)
    for aircraft_id, check in checks.items():
        sustained = tracker.add(aircraft_id, now, None if check is None else check["score"])
        if check is None:
            out[aircraft_id] = {**inactive("no simulated distance this tick (dropout or out of range)", current_mode, len(usable)), "state": "no_ranging"}
            continue
        p = probability(sustained)
        attributable = check["attributable"]
        pairs = [{"peer": item["peer"], "measured_m": round(item["measured_m"], 1), "gps_implied_m": round(item["gps_implied_m"], 1),
                  "difference_m": round(item["difference_m"], 1), "z": round(item["z"], 2)} for item in check["pairs"]]
        out[aircraft_id] = {
            "state": "active" if sustained is not None else "warming_up", "mode": current_mode, "simulated_ranging": True, "note": SIMULATED_RANGING_NOTE,
            "fleet_size": len(usable), "attributable": attributable, "score_now": round(check["score"], 2),
            "score": None if sustained is None else round(sustained, 2), "probability": p, "z_watch": Z_WATCH,
            "reason": reason_text(aircraft_id, check["headline"], attributable) if p is not None and p >= suggestions.SUGGEST_WATCH else None,
            "pairs": pairs, "missing_pairs": check["missing"],
            "ranging": {"sigma_m": ranging.config.sigma_m, "dropout": ranging.config.dropout, "max_range_m": ranging.config.max_range_m},
        }
    return out
