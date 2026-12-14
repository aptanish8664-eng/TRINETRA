"""Offline evaluation of the cooperative cross-check (SIMULATED inter-aircraft ranging). Synthetic, software-only.

Question: does the cross-check add detection, and does fusing it with the model raise false alarms?
Arms, all on the same synthetic flights:
  * model only   - the reproduction of the current detector (M0), with the live 30 s hold;
  * cross-check only - the sustained cross-check score on the operator's scale, capped as approved (at most Suspected alone,
    at most Watch with two aircraft);
  * fused        - `cross_check.fuse`: what the live monitor shows when TRINETRA_CROSS_CHECK=on.

Flights: fleets of 2, 3 and 5 aircraft, either in formation (layout and spacing change every 40-80 s) or on independent
routes (pairs can leave the 2 km ranging range); 3-17 m/s; GPS and ranging timing differ by 0-0.5 s and the detector's
estimate of that difference is off by up to 0.1 s.
Attacks: the nine held-out types on px4-1; the same offset or drift on EVERY aircraft (formation-preserving: no distance
changes); and two strong attacks that use the other aircraft's TRUE positions to keep distances: `keep_one_range`
(rotation about px4-2) and `keep_all_ranges` (mirror across the line through px4-2 and px4-3).

Z_WATCH (the sustained score that means Watch) is chosen on the validation split at sigma 1 m only. The test split is scored
once. The ranging noise is then varied (0.3 m and 3 m) with Z_WATCH fixed, as the live system would run.

Run (about 3-5 minutes): python -m app.research.cross_check_eval
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import numpy as np
import pandas as pd

from . import cross_check as cc
from . import suggestions
from .attacks import AttackConfig, AttackTruth, GpsStream
from .detector_eval import (DOCS_DIR, HELDOUT_TYPES, SYNTHETIC_NOTE, TYPE_LABELS, WORK_DIR, _attack, _rel, aircraft_from_xy, alert_onsets,
                            kinematic_track, poisson_upper, scaled_path, score_detectors)
from .threat_data import DT, SimAircraft, SimFlight, _pattern, _tier_magnitude, flight_features, recovery_flags
from .threat_models import FALSE_ALARM_BUDGET_PER_HOUR, ThreatModel, tune_threshold

M0_DIR = WORK_DIR / "models" / "M0_reproduction"
M0_LABEL = "reproduction of the current detector (M0)"
FLIGHT_S = 240.0
FLEET_SIZES = (2, 3, 5)
GEOMETRIES = ("formation", "independent")
SPEED_RANGE = (3.0, 17.0)
FLEET_TYPES = ("fleet_offset", "fleet_drift")
STRONG_TYPES = ("keep_one_range", "keep_all_ranges")
ALL_TYPES = tuple(HELDOUT_TYPES) + FLEET_TYPES + STRONG_TYPES
LABELS = {**TYPE_LABELS, "fleet_offset": "same offset on every aircraft", "fleet_drift": "same drift on every aircraft",
          "keep_one_range": "keeps the distance to px4-2 (strong attacker)", "keep_all_ranges": "keeps all distances it can (strong attacker)"}
SIGMAS = (0.3, 1.0, 3.0)
TUNE_SIGMA = 1.0
HOLD_S = 30.0
TIMING_SPREAD_S = (0.3, 0.2)       # common ranging lag U(0, 0.3) s + per-aircraft GPS sample age U(0, 0.2) s
AGE_ERROR_S = 0.1                  # the detector's estimate of that age is off by U(-0.1, 0.1) s
STRONG_RAMP_S = 10.0
# Slowly varying GPS error added to EVERY aircraft in this experiment (first-order Gauss-Markov, per horizontal axis). The shared sensor
# model has only white GPS noise, which a 3 s minimum averages away; real receivers drift slowly, and that drift is what a cross-check
# threshold must tolerate. The receiver's accuracy figure given to the detector is the total, off by a factor 0.8-1.25.
SLOW_GPS_TAU_S = 60.0
SLOW_GPS_SIGMA_M = (0.2, 1.0)
ACCURACY_FIGURE_ERROR = (0.8, 1.25)
VAL_SEED, TEST_SEED = 20261411, 20261433
SPLITS = {"val": {"seed": VAL_SEED, "clean": 10, "attacked": 4}, "test": {"seed": TEST_SEED, "clean": 14, "attacked": 8}}
QUICK_SPLITS = {"val": {"seed": VAL_SEED, "clean": 2, "attacked": 1}, "test": {"seed": TEST_SEED, "clean": 2, "attacked": 1}}
# The operator's rule: if fusing raises false alarms at all, switch to evidence-only.
LEVEL_THRESHOLDS = (("watch", suggestions.SUGGEST_WATCH), ("suspected", suggestions.SUGGEST_ACT), ("confirmed", suggestions.CONFIRMED_AT))


# --- fleets -------------------------------------------------------------------------------------------------------------------
def _heading(xy: np.ndarray) -> np.ndarray:
    velocity = np.gradient(xy, DT, axis=0)
    kernel = np.ones(11) / 11.0                                       # 5 s smoothing so a formation pivots, not jumps
    smooth = np.column_stack([np.convolve(np.pad(velocity[:, k], 5, mode="edge"), kernel, mode="valid") for k in range(2)])
    return np.arctan2(smooth[:, 0], smooth[:, 1])                    # clockwise from north


def _layout(name: str, n: int, spacing: float) -> np.ndarray:
    """Body-frame (along, lateral) slot of each aircraft; px4-1 is slot 0."""
    k = np.arange(n, dtype=float)
    if name == "abreast":
        return np.column_stack([np.zeros(n), (k - (n - 1) / 2.0) * spacing])
    if name == "trail":
        return np.column_stack([-k * spacing, np.zeros(n)])
    rank = np.ceil(k / 2.0)
    side = np.where(k % 2 == 1, -1.0, 1.0)                           # wedge: leader at the apex, the others alternately left and right behind
    return np.column_stack([-rank * spacing * 0.7, side * rank * spacing * 0.7])


def formation_tracks(rng: np.random.Generator, n: int, speed: float) -> tuple[list[np.ndarray], list[dict[str, Any]]]:
    _kind, points = _pattern(rng)
    base = kinematic_track(scaled_path(points, speed, FLIGHT_S), speed, FLIGHT_S)
    t = np.arange(len(base)) * DT
    heading = _heading(base)
    changes, at = [], 0.0
    while at < FLIGHT_S:
        changes.append({"t": at, "layout": str(rng.choice(["wedge", "abreast", "trail"])), "spacing_m": float(rng.uniform(12.0, 45.0))})
        at += float(rng.uniform(40.0, 80.0))
    slots = np.zeros((len(t), n, 2))
    for i, change in enumerate(changes):
        current = _layout(change["layout"], n, change["spacing_m"])
        previous = _layout(changes[i - 1]["layout"], n, changes[i - 1]["spacing_m"]) if i else current
        mask = t >= change["t"]
        blend = np.clip((t[mask] - change["t"]) / 10.0, 0.0, 1.0)[:, None, None]       # 10 s transition between formations
        slots[mask] = previous[None] * (1 - blend) + current[None] * blend
    cos, sin = np.cos(heading)[:, None], np.sin(heading)[:, None]
    tracks = []
    for k in range(n):
        along, lateral = slots[:, k, 0][:, None], slots[:, k, 1][:, None]
        east = along * sin + lateral * cos
        north = along * cos - lateral * sin
        tracks.append(base + np.column_stack([east[:, 0], north[:, 0]]))
    return tracks, changes


def independent_tracks(rng: np.random.Generator, n: int, speed: float) -> list[np.ndarray]:
    tracks = []
    for k in range(n):
        _kind, points = _pattern(rng)
        own = speed * float(rng.uniform(0.7, 1.3))
        tracks.append(kinematic_track(scaled_path(points, own, FLIGHT_S), own, FLIGHT_S) + np.array([25.0 * k, 8.0 * k]))
    return tracks


def _fleet_attack(attack_type: str, tier: str, rng: np.random.Generator) -> AttackConfig:
    base = "offset" if attack_type == "fleet_offset" else "drift"
    start = float(rng.uniform(30, FLIGHT_S * 0.55))
    return AttackConfig(type=base, start_s=round(start, 1), duration_s=round(float(rng.uniform(20, 50)), 1), magnitude=_tier_magnitude(base, tier),
                        direction_deg=round(float(rng.uniform(0, 359.9)), 1))


def _strong_attack(flight: SimFlight, attack_type: str, rng: np.random.Generator) -> dict[str, Any]:
    """Replace px4-1's GPS with a position chosen from the other aircraft's TRUE positions (an attacker who knows them)."""
    target, anchor = flight.aircraft[0], flight.aircraft[1]
    t = target.t
    start = float(rng.uniform(30, FLIGHT_S * 0.5))
    end = min(start + float(rng.uniform(40, 80)), FLIGHT_S - 5.0)
    mask = (t >= start) & (t < end)
    ramp = np.clip((t - start) / STRONG_RAMP_S, 0.0, 1.0)
    p1, p2 = target.true_position[:, :2], anchor.true_position[:, :2]
    if attack_type == "keep_all_ranges" and len(flight.aircraft) >= 3:
        p3 = flight.aircraft[2].true_position[:, :2]
        u = p3 - p2
        u = u / np.maximum(np.linalg.norm(u, axis=1), 1e-6)[:, None]
        v = p1 - p2
        along = np.sum(v * u, axis=1)[:, None] * u
        goal = p2 + along - (v - along)                                 # mirror image across the line through px4-2 and px4-3
        spoof = p1 + ramp[:, None] * (goal - p1)
    else:                                                               # rotation about px4-2 (keeps that one distance)
        sign = float(rng.choice([-1.0, 1.0]))
        angle = sign * math.radians(60.0) * ramp
        v = p1 - p2
        spoof = p2 + np.column_stack([v[:, 0] * np.cos(angle) - v[:, 1] * np.sin(angle), v[:, 0] * np.sin(angle) + v[:, 1] * np.cos(angle)])
    noise = target.gps.position[:, :2] - p1
    velocity_noise = target.gps.velocity[:, :2] - np.gradient(target.true_position[:, :2], DT, axis=0)
    position = target.gps.position.copy()
    velocity = target.gps.velocity.copy()
    position[mask, :2] = spoof[mask] + noise[mask]
    velocity[mask, :2] = np.gradient(spoof, DT, axis=0)[mask] + velocity_noise[mask]
    labels = np.where(mask, attack_type, "").astype("<U24")
    target.gps = GpsStream(t, position, velocity)
    target.truth = AttackTruth(mask.copy(), np.where(mask, 0, -1), labels)
    displacement = np.linalg.norm(spoof[mask] - p1[mask], axis=1)
    return {"start_s": round(start, 1), "end_s": round(end, 1), "median_displacement_m": round(float(np.median(displacement)), 1) if mask.any() else 0.0}


@dataclass
class FleetFlight:
    flight_id: str
    split: str
    n: int
    geometry: str
    speed: float
    attack_type: str
    flight: SimFlight
    sigma_gps: list[float]
    ranging_offset: np.ndarray                 # (n, N): seconds between each aircraft's GPS sample and the ranging instant (truth)
    age_estimate: np.ndarray                   # (n, N): what the detector believes that offset is
    meta: dict[str, Any] = field(default_factory=dict)


def simulate_fleet(flight_id: str, split: str, seed: int, n: int, geometry: str, attack_type: str, tier: str) -> FleetFlight:
    rng = np.random.default_rng(seed)
    speed = float(rng.uniform(*SPEED_RANGE))
    meta: dict[str, Any] = {}
    if geometry == "formation":
        tracks, changes = formation_tracks(rng, n, speed)
        meta["formation_changes"] = len(changes)
    else:
        tracks = independent_tracks(rng, n, speed)
    attacks: list[list[AttackConfig]] = [[] for _ in range(n)]
    if attack_type in HELDOUT_TYPES:
        attacks[0] = _attack(attack_type, tier, rng, FLIGHT_S)
    elif attack_type in FLEET_TYPES:
        shared = _fleet_attack(attack_type, tier, rng)
        attacks = [[shared] for _ in range(n)]
    aircraft, sigmas = [], []
    for k in range(n):
        record: dict[str, float] = {}
        sim = aircraft_from_xy(rng, f"px4-{k + 1}", "primary" if k == 0 else "standby", tracks[k], attacks[k], seed + 101 * k, record)
        slow_sigma = float(rng.uniform(*SLOW_GPS_SIGMA_M))
        alpha = math.exp(-DT / SLOW_GPS_TAU_S)
        slow = np.zeros((len(sim.t), 2))
        slow[0] = rng.normal(0.0, slow_sigma, 2)
        shocks = rng.normal(0.0, slow_sigma * math.sqrt(1 - alpha ** 2), (len(sim.t), 2))
        for i in range(1, len(sim.t)):
            slow[i] = alpha * slow[i - 1] + shocks[i]
        sim.gps.position[:, :2] += slow
        aircraft.append(sim)
        sigmas.append(math.hypot(record["sigma_gps_m"], slow_sigma) * float(rng.uniform(*ACCURACY_FIGURE_ERROR)))
    flight = SimFlight(flight_id, seed, aircraft, {"n_aircraft": n})
    if attack_type in STRONG_TYPES:
        meta.update(_strong_attack(flight, attack_type, rng))
    samples = len(aircraft[0].t)
    common = rng.uniform(0.0, TIMING_SPREAD_S[0], samples)
    offset = common[None, :] + rng.uniform(0.0, TIMING_SPREAD_S[1], (n, samples))
    estimate = offset + rng.uniform(-AGE_ERROR_S, AGE_ERROR_S, (n, samples))
    return FleetFlight(flight_id, split, n, geometry, speed, attack_type, flight, sigmas, offset, estimate, meta)


# --- the two detectors on one flight --------------------------------------------------------------------------------------------
def _rolling_max(t: np.ndarray, values: np.ndarray, window_s: float) -> np.ndarray:
    w = int(round(window_s / DT))
    return pd.Series(values).rolling(w + 1, min_periods=1).max().to_numpy()


def model_probabilities(model: ThreatModel, fleet: FleetFlight) -> list[np.ndarray]:
    """The model's live probability per aircraft: confidence, held at its maximum over the last 30 s (as `assess_arrays` does)."""
    out = []
    for aircraft, frame in zip(fleet.flight.aircraft, flight_features(fleet.flight)):
        out.append(_rolling_max(aircraft.t, model.confidence(frame), HOLD_S))
    return out


def cross_scores(fleet: FleetFlight, sigma_r: float, rng: np.random.Generator) -> tuple[list[np.ndarray], list[np.ndarray], list[np.ndarray]]:
    """Per aircraft: instantaneous score (lower median of pair z), attributable flag, sustained score. The ranging is SIMULATED from
    truth; the detector side (`cc.pair_z`) gets only reported GPS, the receiver's accuracy figure, the age estimate and the distance."""
    aircraft = fleet.flight.aircraft
    n, samples = len(aircraft), len(aircraft[0].t)
    config = cc.RangingConfig(sigma_m=sigma_r)
    z = np.full((n, n, samples), np.nan)
    in_range = np.zeros((n, samples), dtype=int)
    for a in range(n):
        for b in range(a + 1, n):
            # --- simulated sensor: true positions at the ranging instant -> one distance per sample (truth stops here)
            true_a = aircraft[a].true_position + np.gradient(aircraft[a].true_position, DT, axis=0) * fleet.ranging_offset[a][:, None]
            true_b = aircraft[b].true_position + np.gradient(aircraft[b].true_position, DT, axis=0) * fleet.ranging_offset[b][:, None]
            measured = cc.measure_series(true_a, true_b, config, rng)
            # --- detector: reported GPS only
            va, vb = aircraft[a].gps.velocity.copy(), aircraft[b].gps.velocity.copy()
            va[:, 2] = vb[:, 2] = 0.0                                    # live GPS gives horizontal velocity only
            pair, _difference, expected, _sigma = cc.pair_z(aircraft[a].gps.position, aircraft[b].gps.position, va, vb, fleet.sigma_gps[a], fleet.sigma_gps[b],
                                                            fleet.age_estimate[a], fleet.age_estimate[b], measured, sigma_r)
            z[a, b] = z[b, a] = pair
            near = np.linalg.norm(aircraft[a].gps.position - aircraft[b].gps.position, axis=1) <= config.max_range_m
            in_range[a] += near
            in_range[b] += near
    scores, attributable, sustained = [], [], []
    t = aircraft[0].t
    for a in range(n):
        rows = np.delete(z[a], a, axis=0)
        ordered = np.sort(rows, axis=0)                                  # NaN sorts last
        count = np.isfinite(rows).sum(axis=0)
        index = np.maximum(count - 1, 0) // 2
        score = np.where(count > 0, ordered[index, np.arange(samples)], np.nan)
        scores.append(score)
        attributable.append(in_range[a] >= 2)
        sustained.append(cc.sustained_scores(t, score))
    return scores, attributable, sustained


def flight_frame(fleet: FleetFlight, p_model: list[np.ndarray], cross: dict[float, tuple[list, list, list]]) -> pd.DataFrame:
    frames = []
    for k, aircraft in enumerate(fleet.flight.aircraft):
        attacked = aircraft.truth.is_attacked.astype(bool)
        data = {"flight_id": fleet.flight_id, "aircraft_id": aircraft.aircraft_id, "t": aircraft.t, "is_attacked": attacked,
                "recovery": recovery_flags(aircraft.t, attacked), "eval_type": fleet.attack_type, "config": f"{fleet.n} aircraft, {fleet.geometry}",
                "fleet_size": fleet.n, "geometry": fleet.geometry, "all": "all", "clean_flight": fleet.attack_type == "clean",
                "target": fleet.attack_type != "clean" and (aircraft.aircraft_id == "px4-1" or fleet.attack_type in FLEET_TYPES),
                "p_model": p_model[k]}
        for sigma, (scores, attributable, sustained) in cross.items():
            data[f"z_{sigma}"] = sustained[k]
            data[f"attr_{sigma}"] = attributable[k]
        frames.append(pd.DataFrame(data))
    return pd.concat(frames, ignore_index=True)


def build_split(name: str, model: ThreatModel, splits: dict[str, dict[str, Any]]) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    plan = splits[name]
    frames, flights = [], []
    index = 0
    for n in FLEET_SIZES:
        for geometry in GEOMETRIES:
            cells = [("clean", "none")] * plan["clean"]
            for attack_type in ALL_TYPES:
                for r in range(plan["attacked"]):
                    cells.append((attack_type, ("low", "mid", "high")[r % 3] if attack_type != "freeze" else "low"))
            for attack_type, tier in cells:
                seed = plan["seed"] * 1000 + index
                fleet = simulate_fleet(f"cc-{name}-{index:05d}", name, seed, n, geometry, attack_type, tier)
                p_model = model_probabilities(model, fleet)
                cross = {sigma: cross_scores(fleet, sigma, np.random.default_rng([seed, int(sigma * 10), 7])) for sigma in SIGMAS}
                frames.append(flight_frame(fleet, p_model, cross))
                flights.append({"flight_id": fleet.flight_id, "split": name, "n": n, "geometry": geometry, "speed_mps": round(fleet.speed, 2),
                                "attack_type": attack_type, "tier": tier, **fleet.meta})
                index += 1
    return pd.concat(frames, ignore_index=True), flights


# --- arms and scoring ------------------------------------------------------------------------------------------------------------
def arm_probabilities(frame: pd.DataFrame, sigma: float, z_watch: float) -> dict[str, np.ndarray]:
    p_model = frame["p_model"].to_numpy()
    p_cross = cc.probability_array(frame[f"z_{sigma}"].to_numpy(), z_watch)
    p_cross = np.where(np.isfinite(frame[f"z_{sigma}"].to_numpy()), p_cross, np.nan)
    attributable = frame[f"attr_{sigma}"].to_numpy().astype(bool)
    alone_cap = np.where(attributable, cc.CAP_ALONE, cc.CAP_TWO_AIRCRAFT)
    return {"model_only": p_model, "cross_check_only": np.minimum(np.nan_to_num(p_cross, nan=0.0), alone_cap),
            "fused": cc.fuse_array(p_model, p_cross, attributable)}


def false_blame(frame: pd.DataFrame, probability: np.ndarray, threshold: float) -> dict[str, Any]:
    """Single-aircraft and strong attacks: share of attacked flights in which an INNOCENT aircraft reached the level during the attack (+30 s)."""
    flagged = probability >= threshold
    alert, _onset = alert_onsets(frame, flagged)
    out: dict[str, Any] = {}
    single = frame["eval_type"].isin(list(HELDOUT_TYPES) + list(STRONG_TYPES)).to_numpy()
    for _flight_id, positions in frame[single].groupby("flight_id", sort=False).indices.items():
        rows = np.flatnonzero(single)[positions]
        sub = frame.iloc[rows]
        attacked_rows = rows[sub["is_attacked"].to_numpy().astype(bool)]
        if not len(attacked_rows):
            continue
        start, end = frame["t"].iat[attacked_rows[0]], frame["t"].iat[attacked_rows[-1]] + 30.0
        innocent = rows[(sub["aircraft_id"] != "px4-1").to_numpy() & (sub["t"] >= start).to_numpy() & (sub["t"] <= end).to_numpy()]
        key = str(frame["config"].iat[rows[0]])
        bucket = out.setdefault(key, [0, 0])
        bucket[0] += int(alert[innocent].any())
        bucket[1] += 1
    total = [sum(v[0] for v in out.values()), sum(v[1] for v in out.values())]
    return {"by_config": {k: {"flights": v[1], "innocent_flagged": v[0], "rate": round(v[0] / v[1], 3) if v[1] else None} for k, v in sorted(out.items())},
            "all": {"flights": total[1], "innocent_flagged": total[0], "rate": round(total[0] / total[1], 3) if total[1] else None}}


def level_false_alarms(frame: pd.DataFrame, probability: np.ndarray) -> dict[str, Any]:
    """Sustained level alarms per hour on attack-free time (not attacked, not recovering), at each level."""
    normal = ~frame["is_attacked"].to_numpy().astype(bool) & ~frame["recovery"].to_numpy().astype(bool)
    hours = float(normal.sum() * DT / 3600.0)
    out = {"attack_free_hours": round(hours, 2)}
    for level, threshold in LEVEL_THRESHOLDS:
        _alert, onset = alert_onsets(frame, probability >= threshold)
        events = int((onset & normal).sum())
        out[level] = {"false_alarms": events, "per_hour": round(events / hours, 2) if hours else None, "per_hour_upper95": poisson_upper(events, hours)}
    return out


def scored_rows(frame: pd.DataFrame) -> pd.DataFrame:
    """Attack-free flights plus the attacked aircraft. Innocent aircraft in attacked flights are scored separately (false blame):
    with two aircraft the innocent one shares the single disagreeing distance BY DESIGN (shown at Watch, unattributed)."""
    keep = frame["clean_flight"].to_numpy().astype(bool) | frame["target"].to_numpy().astype(bool)
    return frame[keep].reset_index(drop=True)


def tune_z_watch(val: pd.DataFrame, budget: float) -> dict[str, Any]:
    rows = scored_rows(val)
    score = np.nan_to_num(rows[f"z_{TUNE_SIGMA}"].to_numpy(), nan=0.0)
    threshold = float(tune_threshold(rows, score, budget))
    return {"z_watch": round(threshold, 2), "tuned_on": f"validation split (attack-free flights and attacked aircraft), sigma {TUNE_SIGMA} m, "
                                                         f"highest recall with at most {budget}/h sustained (3 samples) false alarms"}


def score_split(frame: pd.DataFrame, sigma: float, z_watch: float, group: str) -> dict[str, Any]:
    """Detection on the attacked aircraft; false alarms on attack-free flights only; false blame on innocent aircraft during attacks."""
    rows = scored_rows(frame)
    clean = frame[frame["clean_flight"].to_numpy().astype(bool)].reset_index(drop=True)
    arms_rows, arms_all, arms_clean = (arm_probabilities(part, sigma, z_watch) for part in (rows, frame, clean))
    out: dict[str, Any] = {}
    for arm in arms_rows:
        detectors = {level: {"score": arms_rows[arm], "threshold": threshold, "confidence": arms_rows[arm]} for level, threshold in LEVEL_THRESHOLDS}
        out[arm] = {"levels": score_detectors(rows, detectors, group), "level_false_alarms": level_false_alarms(clean, arms_clean[arm]),
                    "level_false_alarms_by_config": {str(config): level_false_alarms(clean[(clean["config"] == config).to_numpy()].reset_index(drop=True),
                                                                                    arms_clean[arm][(clean["config"] == config).to_numpy()])
                                                     for config in sorted(clean["config"].unique())} if group == "config" else None,
                    "false_blame_watch": false_blame(frame, arms_all[arm], suggestions.SUGGEST_WATCH),
                    "false_blame_suspected": false_blame(frame, arms_all[arm], suggestions.SUGGEST_ACT)}
    return out


def run(model_dir: Path, budget: float, quick: bool = False) -> dict[str, Any]:
    started = time.time()
    model = ThreatModel(model_dir)
    splits = QUICK_SPLITS if quick else SPLITS
    val, val_flights = build_split("val", model, splits)
    tuned = tune_z_watch(val, budget)
    z_watch = tuned["z_watch"]
    val_clean = val[val["clean_flight"].to_numpy().astype(bool)].reset_index(drop=True)
    validation = {str(sigma): {"all": {arm: level_false_alarms(val_clean, p) for arm, p in arm_probabilities(val_clean, sigma, z_watch).items()}} for sigma in (TUNE_SIGMA,)}
    model_fa = validation[str(TUNE_SIGMA)]["all"]["model_only"]["watch"]["per_hour"] or 0.0
    fused_fa = validation[str(TUNE_SIGMA)]["all"]["fused"]["watch"]["per_hour"] or 0.0
    decision = {"rule": "switch to evidence-only if fusing adds any sustained Watch alarms on attack-free validation flights",
                "model_only_watch_fa_per_h": model_fa, "fused_watch_fa_per_h": fused_fa, "extra_per_h": round(fused_fa - model_fa, 2),
                "evidence_only": bool(fused_fa > model_fa)}
    test, test_flights = build_split("test", model, splits)
    results: dict[str, Any] = {
        "note": SYNTHETIC_NOTE + " The inter-aircraft distances are SIMULATED from the simulator's true positions; the cross-check never sees an aircraft's own true position.",
        "model": {"dir": _rel(model_dir), "model_id": model.model_id, "label": M0_LABEL},
        "setup": {"flight_s": FLIGHT_S, "fleet_sizes": FLEET_SIZES, "geometries": GEOMETRIES, "speed_range_mps": SPEED_RANGE, "sigmas_m": SIGMAS,
                  "dropout": cc.RANGING_DROPOUT, "max_range_m": cc.RANGING_MAX_RANGE_M, "timing_spread_s": TIMING_SPREAD_S, "age_error_s": AGE_ERROR_S,
                  "persist_s": cc.PERSIST_S, "hold_s": HOLD_S, "splits": {k: {kk: vv for kk, vv in v.items() if kk != "seed"} for k, v in splits.items()},
                  "flights": {"val": len(val_flights), "test": len(test_flights)}, "quick": quick, "attack_labels": LABELS},
        "tuning": tuned, "decision": decision, "validation": validation,
        "test": {str(sigma): {group: score_split(test, sigma, z_watch, group) for group in ("all", "config")} for sigma in SIGMAS},
        "strong_attack_displacement_m": _displacements(test_flights),
        "runtime_s": None,
    }
    results["runtime_s"] = round(time.time() - started, 1)
    return results


def _displacements(flights: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for attack_type in STRONG_TYPES:
        for n in FLEET_SIZES:
            values = [f["median_displacement_m"] for f in flights if f["attack_type"] == attack_type and f["n"] == n and "median_displacement_m" in f]
            if values:
                out[f"{attack_type}, {n} aircraft"] = {"flights": len(values), "median_m": round(float(np.median(values)), 1),
                                                         "min_m": round(float(np.min(values)), 1), "max_m": round(float(np.max(values)), 1)}
    return out


# --- report -----------------------------------------------------------------------------------------------------------------------
def _pct(value: Optional[float]) -> str:
    return "-" if value is None else f"{100 * value:.0f}%"


def _num(value: Any, digits: int = 2) -> str:
    return "-" if value is None else f"{value:.{digits}f}" if isinstance(value, float) else str(value)


def markdown_tables(results: dict[str, Any]) -> str:
    lines = [f"# Cross-check evaluation tables (generated by `python -m app.research.cross_check_eval`)", "", results["note"], "",
             f"Model: {results['model']['label']} (`{results['model']['model_id']}`). Z_WATCH = {results['tuning']['z_watch']} ({results['tuning']['tuned_on']}).", ""]
    d = results["decision"]
    lines += ["## Decision (validation, sigma 1 m)", "", f"- Rule: {d['rule']}.",
              f"- Sustained Watch alarms per hour on attack-free validation flight: model only {d['model_only_watch_fa_per_h']}, fused {d['fused_watch_fa_per_h']} (extra {d['extra_per_h']}).",
              f"- Outcome: {'EVIDENCE-ONLY (fusion raised false alarms; the default is TRINETRA_CROSS_CHECK=evidence)' if d['evidence_only'] else 'fusion kept (TRINETRA_CROSS_CHECK=on)'}.", ""]
    for sigma in [str(s) for s in SIGMAS]:
        block = results["test"][sigma]["all"]
        lines += [f"## Test split, ranging sigma {sigma} m: detection (level reached during the attack or within 30 s after), all fleets", "",
                  "| attack | flights | model: Watch | model: Suspected | cross-check only: Watch | cross-check only: Suspected | fused: Watch | fused: Suspected | fused: Confirmed |",
                  "|---|---|---|---|---|---|---|---|---|"]
        types = [t for t in ALL_TYPES if t in block["model_only"]["levels"]["watch"]["all"]["by_type"]] + ["all"]
        for attack_type in types:
            cells = []
            for arm in ("model_only", "cross_check_only", "fused"):
                levels = ("watch", "suspected", "confirmed") if arm == "fused" else ("watch", "suspected")
                for level in levels:
                    entry = block[arm]["levels"][level]["all"]["by_type"].get(attack_type)
                    cells.append(_pct(entry["detection_rate"]) if entry else "-")
            flights = block["model_only"]["levels"]["watch"]["all"]["by_type"][attack_type]["flights"]
            lines.append(f"| {LABELS.get(attack_type, attack_type)} | {flights} | " + " | ".join(cells) + " |")
        lines += ["", f"False alarms per hour on attack-free flights (sustained level alarms, every aircraft) and innocent aircraft flagged during attacks on px4-1, sigma {sigma} m:", "",
                  "| arm | hours | Watch | Suspected | Confirmed | innocent aircraft flagged at Watch | at Suspected |", "|---|---|---|---|---|---|---|"]
        for arm in ("model_only", "cross_check_only", "fused"):
            fa = block[arm]["level_false_alarms"]
            fb, fs = block[arm]["false_blame_watch"]["all"], block[arm]["false_blame_suspected"]["all"]
            lines.append(f"| {arm.replace('_', ' ')} | {fa['attack_free_hours']} | {fa['watch']['per_hour']} (95% up {fa['watch']['per_hour_upper95']}) | "
                         f"{fa['suspected']['per_hour']} | {fa['confirmed']['per_hour']} | {fb['innocent_flagged']}/{fb['flights']} | {fs['innocent_flagged']}/{fs['flights']} |")
        lines.append("")
    block = results["test"]["1.0"]["config"]
    lines += ["## Test split, sigma 1 m, per fleet (fused arm): Watch detection on single-aircraft attacks, false alarms, false blame", "",
              "| fleet | single-aircraft attacks detected (Watch) | same offset on every aircraft | keeps one distance | keeps all distances | false alarms/h at Watch | innocent flagged (Watch) |",
              "|---|---|---|---|---|---|---|"]
    for config in sorted(block["fused"]["levels"]["watch"]):
        by_type = block["fused"]["levels"]["watch"][config]["by_type"]
        single = [by_type[t] for t in HELDOUT_TYPES if t in by_type]
        detected = sum(e["detected"] for e in single)
        total = sum(e["flights"] for e in single)
        fa = block["fused"]["level_false_alarms_by_config"].get(config, {}).get("watch", {})
        model_fa = block["model_only"]["level_false_alarms_by_config"].get(config, {}).get("watch", {})
        blame = block["fused"]["false_blame_watch"]["by_config"].get(config, {})
        model_single = sum(block["model_only"]["levels"]["watch"][config]["by_type"][t]["detected"] for t in HELDOUT_TYPES if t in block["model_only"]["levels"]["watch"][config]["by_type"])
        lines.append(f"| {config} | {detected}/{total} (model only {model_single}/{total}) | {_pct((by_type.get('fleet_offset') or {}).get('detection_rate'))} | "
                     f"{_pct((by_type.get('keep_one_range') or {}).get('detection_rate'))} | {_pct((by_type.get('keep_all_ranges') or {}).get('detection_rate'))} | "
                     f"{fa.get('per_hour', '-')} (model only {model_fa.get('per_hour', '-')}) | {blame.get('innocent_flagged', '-')}/{blame.get('flights', '-')} |")
    lines += ["", "## Test split, sigma 1 m: what fusing adds on top of the model (all fleets)", "",
              "Share of attacked aircraft that reached each level during the attack (+30 s), and the median time to Suspected. "
              "\"Watch before\": share in which the MODEL was already at Watch in the 10 s before the attack began (its attack-free alarms).", "",
              "| attack | Watch: model / fused | Suspected: model / fused | Confirmed: model / fused | time to Suspected (s): model / fused | Watch before |",
              "|---|---|---|---|---|---|"]
    a = results["test"]["1.0"]["all"]
    for attack_type in [t for t in ALL_TYPES if t in a["model_only"]["levels"]["watch"]["all"]["by_type"]] + ["all"]:
        cells = []
        for level in ("watch", "suspected", "confirmed"):
            m, f = a["model_only"]["levels"][level]["all"]["by_type"][attack_type], a["fused"]["levels"][level]["all"]["by_type"][attack_type]
            cells.append(f"{_pct(m['detection_rate'])} / {_pct(f['detection_rate'])}")
        m, f = a["model_only"]["levels"]["suspected"]["all"]["by_type"][attack_type], a["fused"]["levels"]["suspected"]["all"]["by_type"][attack_type]
        before = a["model_only"]["levels"]["watch"]["all"]["by_type"][attack_type].get("watch_already_before_attack")
        lines.append(f"| {LABELS.get(attack_type, attack_type)} | " + " | ".join(cells) + f" | {_num(m['ttd_median_s'], 1)} / {_num(f['ttd_median_s'], 1)} | {_pct(before)} |")
    lines += ["", "## Test split, sigma 1 m, per fleet (cross-check only): where it works and where it cannot", "",
              "| fleet | single-aircraft attacks (Watch) | same offset on every aircraft | keeps one distance | keeps all distances | innocent aircraft flagged at Watch |",
              "|---|---|---|---|---|---|"]
    xc = results["test"]["1.0"]["config"]["cross_check_only"]
    for config in sorted(xc["levels"]["watch"]):
        by_type = xc["levels"]["watch"][config]["by_type"]
        single = [by_type[t] for t in HELDOUT_TYPES if t in by_type]
        blame = xc["false_blame_watch"]["by_config"].get(config, {})
        cell = lambda t: f"{by_type[t]['detected']}/{by_type[t]['flights']}" if t in by_type else "-"
        lines.append(f"| {config} | {sum(e['detected'] for e in single)}/{sum(e['flights'] for e in single)} | {cell('fleet_offset')} | {cell('keep_one_range')} | "
                     f"{cell('keep_all_ranges')} | {blame.get('innocent_flagged', '-')}/{blame.get('flights', '-')} |")
    lines += ["", "Strong-attack displacement achieved (median distance between reported and true position during the attack):", ""]
    for key, value in results["strong_attack_displacement_m"].items():
        lines.append(f"- {key}: median {value['median_m']} m (min {value['min_m']}, max {value['max_m']}, {value['flights']} flights)")
    lines.append("")
    return "\n".join(lines)


def write_outputs(results: dict[str, Any], prefix: Path) -> list[Path]:
    prefix.parent.mkdir(parents=True, exist_ok=True)
    json_path = prefix.with_name(prefix.name + ".json")
    md_path = prefix.with_name(prefix.name + "_tables.md")
    json_path.write_text(json.dumps(results, indent=1, default=float), encoding="utf-8")
    md_path.write_text(markdown_tables(results), encoding="utf-8")
    return [json_path, md_path]


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model-dir", type=Path, default=M0_DIR, help="threat model to fuse with (default: the M0 reproduction)")
    parser.add_argument("--out", type=Path, default=DOCS_DIR / "cross_check_results")
    parser.add_argument("--budget", type=float, default=FALSE_ALARM_BUDGET_PER_HOUR)
    parser.add_argument("--quick", action="store_true", help="tiny run for a smoke test")
    parser.add_argument("--report-only", action="store_true", help="rewrite the tables from an existing results JSON (no simulation)")
    args = parser.parse_args(argv)
    if args.report_only:
        results = json.loads(args.out.with_name(args.out.name + ".json").read_text(encoding="utf-8"))
        args.out.with_name(args.out.name + "_tables.md").write_text(markdown_tables(results), encoding="utf-8")
        return 0
    if not (args.model_dir / "model.joblib").exists():
        print(f"No model at {args.model_dir}. Run python -m app.research.detector_eval first (it trains the M0 reproduction).", file=sys.stderr)
        return 2
    results = run(args.model_dir, args.budget, args.quick)
    for path in write_outputs(results, args.out):
        print(path)
    print(f"Z_WATCH {results['tuning']['z_watch']}; decision: {results['decision']}; {results['runtime_s']} s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
