"""Detector evaluation: simple baselines vs the gradient-boosting detector, and multi-speed robustness (synthetic only).

Everything here is SYNTHETIC and software-only. Nothing is real flight evidence, and nothing here is used by the live monitor:
models trained by this module are written under `research_artifacts/detector_eval/` and never replace
`research_artifacts/model.joblib`, `metrics.json` or `model_card.md`.

What it does (one command, see `main`):

1. Data.
   * Standard dataset: the existing `large` profile (`threat_data.generate_dataset`, seed 20261113, 3-17 m/s, split by flight 60/20/20).
     With `--base-dataset` an existing dataset directory is used instead (for example the Windows `dataset_v3`).
   * Extension sets (train/validation only, split by flight 80/20) from a kinematic simulator: the aircraft starts from rest, its
     acceleration is limited (turns are flown, not jumped), and the route is scaled so it is never flown out-and-back. The same
     cells and seeds are generated twice: FAST (3-60 m/s) and SLOW (3-17 m/s, the control). Cells: the six training attack types
     at three strengths, the three hard cases, a slow-drift cell (0.1-0.3 m/s) and attack-free flights.
   * Held-out test set: its own seed namespace, never used to train or to choose anything. Fixed speeds 5, 10, 17, 30, 45, 60 m/s
     and 90 m/s ("extrapolation, synthetic"); attack types jump, offset, drift, slow drift, intermittent loss, consistent drift,
     freeze, noise and velocity inconsistency, plus attack-free flights.

2. Detectors.
   * M0  reproduction of the current detector: the unchanged pipeline (`threat_models.train_pipeline`) on the standard dataset.
         With `--m0-artifact-dir` an existing model is used instead (for example the Windows model d9d7d3e7b267).
   * M0+ control: the same pipeline on standard + SLOW extension (more data, same speeds).
   * M1  multi-speed retrain: the same pipeline on standard + FAST extension (more data, speeds up to 60 m/s, slow drifts).
   * Simple rules: residual threshold (position or velocity residual), moving-window z-score, and CUSUM on the innovation.
     Each rule gets ONE threshold, chosen on a validation split with the same rule as the models: highest recall with at most
     1 sustained false alarm per hour (3 samples in a row). The rules are tuned twice: on M0's validation split ("tuned like M0")
     and on M1's validation split ("tuned like M1"), so each model is compared with rules that saw the same validation data.

3. Metrics on the held-out set, per detector x attack type x speed: detection rate (an alert episode STARTS between the attack
   start and 30 s after its end), false alarms per hour (alert onsets on attack-free rows; per speed), median time to detection,
   ROC-AUC (attacked rows of that type vs attack-free rows at that speed), and for the models the time to Watch / Suspected /
   Confirmed (calibrated probability 0.30 / 0.60 / 0.85, the live monitor's levels). The standard test split is also scored once.

The held-out set and the test split are only scored; no threshold, hyper-parameter, feature set, calibration or model choice
looks at them.
"""
from __future__ import annotations

import argparse
import bisect
import hashlib
import json
import math
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import numpy as np
import pandas as pd
from scipy.stats import chi2
from sklearn.metrics import roc_auc_score

from . import suggestions
from .attacks import AttackConfig, GpsStream, inject
from .threat_data import (DT, RECOVERY_S, SimAircraft, SimFlight, _attack_for_cell, _pattern, _tier_magnitude, flight_features,
                          generate_dataset, scenario_cells)
from .threat_models import (ARTIFACT_DIR, FALSE_ALARM_BUDGET_PER_HOUR, KEYS, SUSTAIN_SAMPLES, ThreatModel, cusum_scores, fast_eval, load_tables,
                            train_pipeline, tune_threshold)

DOCS_DIR = Path(__file__).resolve().parents[2] / "docs"
WORK_DIR = ARTIFACT_DIR / "detector_eval"
STANDARD_SEED = 20261113
EXT_SEED = 20261212
HELDOUT_SEED = 20261299          # its own namespace: no training or validation flight uses it

MAX_ACCEL_MPS2 = 6.0             # about a 31 degree tilt; a quadcopter at cruise
SIM_STEP_S = 0.25
FAST_SPEEDS = (3.0, 60.0)
SLOW_SPEEDS = (3.0, 17.0)
HELDOUT_SPEEDS = (5.0, 10.0, 17.0, 30.0, 45.0, 60.0)
EXTRAPOLATION_SPEEDS = (90.0,)
SLOW_DRIFT_MPS = (0.1, 0.3)      # 0.1 m/s is the smallest drift rate the shared attack schema accepts

# Held-out attack types; "consistent_drift" is reported as "consistent drift" (position AND velocity drift together). It is NOT the
# live decoy-role attack. intermittent_loss and consistent_drift are not in any model's training data.
HELDOUT_TYPES = ("jump", "offset", "drift", "drift_slow", "intermittent_loss", "consistent_drift", "freeze", "noise", "velocity_inconsistency")
TYPE_LABELS = {"jump": "jump", "offset": "offset", "drift": "drift", "drift_slow": "slow drift (0.1-0.3 m/s)",
               "intermittent_loss": "intermittent loss", "consistent_drift": "consistent drift", "freeze": "freeze", "noise": "noise",
               "velocity_inconsistency": "velocity inconsistency"}
NOT_IN_TRAINING = {"intermittent_loss", "consistent_drift"}
HELDOUT_ATTACKED_PER_TYPE = 20
HELDOUT_CLEAN_FLIGHTS = 50
EXT_FLIGHTS_PER_CELL = 20
EXT_WEIGHTS = {"normal": 4, "freeze:low": 3}
LEVELS = (("watch", suggestions.SUGGEST_WATCH), ("suspected", suggestions.SUGGEST_ACT), ("confirmed", suggestions.CONFIRMED_AT))
SYNTHETIC_NOTE = "All numbers are from synthetic, simulated flights (software only). None of them is real flight or real GPS-spoofing evidence."


# --- kinematic simulator ------------------------------------------------------------------------------------------------

def kinematic_track(path: np.ndarray, speed: float, total_s: float, max_accel: float = MAX_ACCEL_MPS2, step_s: float = SIM_STEP_S) -> np.ndarray:
    """Horizontal positions at DT for a point mass that starts at rest and follows `path` at `speed` with |acceleration| <= max_accel.

    A carrot moves along the path at `speed` but never more than `lookahead` ahead of the aircraft, so corners are cut smoothly
    and the aircraft slows where the carrot has to wait. The path must be long enough for the flight (see `scaled_path`).
    """
    seg = np.linalg.norm(np.diff(path, axis=0), axis=1)
    cumulative = [0.0, *np.cumsum(seg).tolist()]
    length = cumulative[-1]
    px, py = path[:, 0].tolist(), path[:, 1].tolist()

    def at(s: float) -> tuple[float, float]:
        s = min(max(s, 0.0), length)
        i = min(max(bisect.bisect_right(cumulative, s) - 1, 0), len(seg) - 1)
        f = (s - cumulative[i]) / seg[i] if seg[i] > 0 else 0.0
        return px[i] + f * (px[i + 1] - px[i]), py[i] + f * (py[i + 1] - py[i])

    lookahead = max(speed * speed / max_accel, 2.0 * speed, 20.0)      # about one turn radius at full speed: corners are rounded, not braked for
    x, y = px[0], py[0]
    vx = vy = 0.0
    carrot_s = 0.0
    out_every = int(round(DT / step_s))
    n_out = int(round(total_s / DT))
    out = np.zeros((n_out, 2))
    dv_max = max_accel * step_s
    for k in range(n_out * out_every):
        if k % out_every == 0:
            out[k // out_every] = (x, y)
        cx, cy = at(carrot_s + speed * step_s)
        if math.hypot(cx - x, cy - y) <= lookahead:
            carrot_s = min(carrot_s + speed * step_s, length)
        cx, cy = at(carrot_s)
        dx, dy = cx - x, cy - y
        distance = math.hypot(dx, dy)
        want_x, want_y = (speed * dx / distance, speed * dy / distance) if distance > 1e-6 else (0.0, 0.0)
        ax, ay = want_x - vx, want_y - vy
        norm = math.hypot(ax, ay)
        if norm > dv_max:
            ax, ay = ax * dv_max / norm, ay * dv_max / norm
        vx, vy = vx + ax, vy + ay
        x, y = x + vx * step_s, y + vy * step_s
    return out


def scaled_path(points: list[tuple[float, float]], speed: float, total_s: float) -> np.ndarray:
    """Route from the start through the pattern; scaled up so the aircraft never reaches its end (no out-and-back reversals)."""
    path = np.array([(0.0, 0.0), *points, (0.0, 0.0)])
    length = float(np.linalg.norm(np.diff(path, axis=0), axis=1).sum())
    needed = speed * total_s * 1.15 + 100.0
    return path * max(1.0, needed / max(length, 1.0))


def simulate_kinematic_aircraft(rng: np.random.Generator, aircraft_id: str, role: str, path: np.ndarray, attacks: list[AttackConfig], seed: int,
                                total_s: float, speed: float, offset: tuple[float, float]) -> SimAircraft:
    """Same sensor model as `threat_data.simulate_aircraft` (wind gusts, GPS noise, IMU bias); only the trajectory differs."""
    return aircraft_from_xy(rng, aircraft_id, role, kinematic_track(path, speed, total_s) + np.array(offset), attacks, seed)


def aircraft_from_xy(rng: np.random.Generator, aircraft_id: str, role: str, xy: np.ndarray, attacks: list[AttackConfig], seed: int,
                     record: Optional[dict[str, float]] = None) -> SimAircraft:
    """Sensors (wind gusts, GPS noise, IMU bias, battery) and attacks for a given horizontal track sampled at DT.
    `record`, when given, receives the GPS receiver's per-axis noise (its own accuracy figure); the random draws are unchanged."""
    n = len(xy)
    gust = float(rng.uniform(0.0, 1.2))
    wind = np.zeros((n, 2))
    for i in range(1, n):
        wind[i] = wind[i - 1] * 0.97 + rng.normal(0, gust * 0.25, 2)
    true_pos = np.column_stack([xy + np.cumsum(wind * DT, axis=0), np.full(n, 30.0)])
    true_vel = np.gradient(true_pos, DT, axis=0)
    sigma_gps = float(rng.uniform(0.6, 2.0))
    if record is not None:
        record["sigma_gps_m"] = sigma_gps
    gps_pos = true_pos + rng.normal(0, sigma_gps, true_pos.shape) * np.array([1, 1, 0.5])
    gps_vel = true_vel + rng.normal(0, float(rng.uniform(0.08, 0.25)), true_vel.shape)
    bias = np.cumsum(rng.normal(0, 0.004, (n, 3)), axis=0)
    imu_vel = true_vel + bias + rng.normal(0, float(rng.uniform(0.05, 0.2)), true_vel.shape)
    t = np.arange(n) * DT
    battery = np.clip(float(rng.uniform(65, 100)) - float(rng.uniform(0.015, 0.04)) * t + rng.normal(0, 0.05, n).cumsum() * 0.02, 0, 100)
    injected = inject(GpsStream(t, gps_pos, gps_vel), attacks, seed)
    return SimAircraft(aircraft_id, role, t, true_pos, injected.stream, imu_vel, battery, injected.truth, float(t[-1]))


def simulate_kinematic_flight(flight_id: str, seed: int, attacks: list[AttackConfig], n_aircraft: int, total_s: float, speed: float) -> SimFlight:
    rng = np.random.default_rng(seed)
    kind, points = _pattern(rng)
    path = scaled_path(points, speed, total_s)
    aircraft = [simulate_kinematic_aircraft(rng, f"px4-{i + 1}", "primary" if i == 0 else "standby", path, attacks if i == 0 else [],
                                            seed + 101 * i, total_s, speed, (25.0 * i, 8.0 * i)) for i in range(n_aircraft)]
    return SimFlight(flight_id, seed, aircraft, {"pattern": kind, "duration_s": total_s, "n_aircraft": n_aircraft, "speed_mps": speed})


# --- datasets -----------------------------------------------------------------------------------------------------------

def _attack(attack_type: str, tier: str, rng: np.random.Generator, duration: float) -> list[AttackConfig]:
    """One attack for a cell. `drift_slow` is a drift at 0.1-0.3 m/s held for 60-100 s (bounded by the flight)."""
    if attack_type == "drift_slow":
        start = float(rng.uniform(30, max(31.0, duration * 0.4)))
        length = min(float(rng.uniform(60, 100)), duration - start - 5.0)
        return [AttackConfig(type="drift", start_s=round(start, 1), duration_s=round(max(length, 20.0), 1),
                             magnitude=round(float(rng.uniform(*SLOW_DRIFT_MPS)), 3), direction_deg=None)]
    if attack_type in ("intermittent_loss", "consistent_drift"):
        start = float(rng.uniform(30, max(31.0, duration * 0.55)))
        return [AttackConfig(type=attack_type, start_s=round(start, 1), duration_s=round(float(rng.uniform(20, 50)), 1),
                             magnitude=_tier_magnitude(attack_type, tier), direction_deg=None)]
    return _attack_for_cell({"kind": "attack", "attack_type": attack_type, "tier": tier}, rng, duration)


def _flight_tables(flight: SimFlight) -> tuple[list[pd.DataFrame], list[pd.DataFrame]]:
    """Feature and hidden-label frames in exactly the column layout `threat_data.generate_dataset` writes."""
    features, labels = [], []
    for aircraft, frame in zip(flight.aircraft, flight_features(flight)):
        frame = frame.copy()
        frame.insert(0, "t", aircraft.t)
        frame.insert(0, "aircraft_id", aircraft.aircraft_id)
        frame.insert(0, "flight_id", flight.flight_id)
        frame["battery_pct"] = aircraft.battery_pct
        frame["role"] = aircraft.role
        frame["remaining_fraction"] = 1.0 - aircraft.t / max(aircraft.total_s, 1.0)
        frame["position_error_m"] = np.linalg.norm((aircraft.gps.position - aircraft.true_position)[:, :2], axis=1)
        features.append(frame)
        labels.append(pd.DataFrame({"flight_id": flight.flight_id, "aircraft_id": aircraft.aircraft_id, "t": aircraft.t,
                                    "is_attacked": aircraft.truth.is_attacked, "attack_type": aircraft.truth.attack_type}))
    return features, labels


def _write(out_dir: Path, features: list[pd.DataFrame], labels: list[pd.DataFrame], flights: list[dict[str, Any]], manifest: dict[str, Any]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    pd.concat(features, ignore_index=True).to_csv(out_dir / "features.csv", index=False)
    pd.concat(labels, ignore_index=True).to_csv(out_dir / "labels_HIDDEN.csv", index=False)
    pd.DataFrame(flights).to_csv(out_dir / "flights.csv", index=False)
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def extension_cells() -> list[dict[str, Any]]:
    return scenario_cells() + [{"cell": "drift_slow:slow", "kind": "attack", "attack_type": "drift_slow", "tier": "slow", "hard": False}]


def generate_extension(out_dir: Path, speeds: tuple[float, float], prefix: str, seed: int = EXT_SEED,
                       flights_per_cell: int = EXT_FLIGHTS_PER_CELL) -> dict[str, Any]:
    """Train/validation extension (80/20 by flight). FAST and SLOW use the SAME seeds, cells and attacks; only the speed range differs."""
    features, labels, flights = [], [], []
    for cell_index, cell in enumerate(extension_cells()):
        for rep in range(flights_per_cell * int(EXT_WEIGHTS.get(cell["cell"], 1))):
            flight_seed = int(np.random.default_rng([seed, cell_index, rep]).integers(1, 2**31 - 1))
            rng = np.random.default_rng([seed, cell_index, rep, 5])
            duration = float(rng.uniform(110, 200))
            u = float(rng.uniform())
            speed = round(speeds[0] + u * (speeds[1] - speeds[0]), 2)
            attacks = [] if cell["kind"] == "normal" else (
                _attack("drift_slow", "slow", rng, duration) if cell["attack_type"] == "drift_slow" else _attack_for_cell(cell, rng, duration))
            n_aircraft = 2 if rep % 3 == 0 else 1
            split = "train" if rep % 10 < 8 else "val"
            flight_id = f"{prefix}{cell_index:02d}{rep:03d}"
            flight = simulate_kinematic_flight(flight_id, flight_seed, attacks, n_aircraft, duration, speed)
            f, l = _flight_tables(flight)
            features += f
            labels += l
            flights.append({"flight_id": flight_id, "seed": flight_seed, "split": split, "cell": cell["cell"],
                            "attack_type": "drift" if cell["attack_type"] == "drift_slow" else cell["attack_type"], "tier": cell["tier"],
                            "hard_case": cell["hard"], "n_aircraft": n_aircraft, "duration_s": round(duration, 1), "speed_mps": speed,
                            "attack": json.loads(attacks[0].model_dump_json()) if attacks else None})
    manifest = {"seed": seed, "kind": "extension", "speed_range_mps": list(speeds), "simulator": "kinematic (from rest, |a| <= 6 m/s2, scaled route)",
                "total_flights": len(flights), "total_rows": int(sum(len(x) for x in features)), "note": SYNTHETIC_NOTE}
    _write(out_dir, features, labels, flights, manifest)
    return manifest


def generate_heldout(out_dir: Path, seed: int = HELDOUT_SEED, attacked_per_type: int = HELDOUT_ATTACKED_PER_TYPE,
                     clean_flights: int = HELDOUT_CLEAN_FLIGHTS, speeds: tuple[float, ...] = HELDOUT_SPEEDS + EXTRAPOLATION_SPEEDS) -> dict[str, Any]:
    """Held-out test flights at fixed speeds. Scored only: nothing is trained, tuned or chosen on them."""
    features, labels, flights = [], [], []
    tiers = ("low", "mid", "high")
    for speed_index, speed in enumerate(speeds):
        jobs = [("normal", None, rep) for rep in range(clean_flights)]
        jobs += [("attack", attack_type, rep) for attack_type in HELDOUT_TYPES for rep in range(attacked_per_type)]
        for kind, attack_type, rep in jobs:
            type_index = -1 if attack_type is None else HELDOUT_TYPES.index(attack_type)
            flight_seed = int(np.random.default_rng([seed, 7, speed_index, type_index + 1, rep]).integers(1, 2**31 - 1))
            rng = np.random.default_rng([seed, 7, speed_index, type_index + 1, rep, 5])
            duration = float(rng.uniform(110, 200))
            tier = "slow" if attack_type == "drift_slow" else ("low" if attack_type == "freeze" else tiers[rep % 3]) if attack_type else None
            attacks = _attack(attack_type, tier, rng, duration) if attack_type else []
            n_aircraft = 2 if rep % 3 == 0 else 1
            flight_id = f"H{int(speed):02d}{type_index + 1:02d}{rep:03d}"
            flight = simulate_kinematic_flight(flight_id, flight_seed, attacks, n_aircraft, duration, speed)
            f, l = _flight_tables(flight)
            features += f
            labels += l
            flights.append({"flight_id": flight_id, "seed": flight_seed, "split": "heldout", "cell": f"{attack_type or 'normal'}:{tier or ''}",
                            "attack_type": attack_type, "tier": tier, "hard_case": False, "n_aircraft": n_aircraft, "duration_s": round(duration, 1),
                            "speed_mps": speed, "extrapolation": speed in EXTRAPOLATION_SPEEDS,
                            "attack": json.loads(attacks[0].model_dump_json()) if attacks else None})
    manifest = {"seed": seed, "kind": "heldout", "speeds_mps": list(speeds), "extrapolation_speeds_mps": list(EXTRAPOLATION_SPEEDS),
                "attack_types": list(HELDOUT_TYPES), "attacked_flights_per_type_per_speed": attacked_per_type, "clean_flights_per_speed": clean_flights,
                "total_flights": len(flights), "total_rows": int(sum(len(x) for x in features)), "note": SYNTHETIC_NOTE}
    _write(out_dir, features, labels, flights, manifest)
    return manifest


def combine_datasets(base: Path, extension: Path, out_dir: Path) -> dict[str, Any]:
    """Base dataset (all splits) + extension (train/val). The base test split stays the test split. Files are appended, not re-parsed."""
    out_dir.mkdir(parents=True, exist_ok=True)
    for name in ("features.csv", "labels_HIDDEN.csv"):
        with (out_dir / name).open("wb") as target:
            with (base / name).open("rb") as source:
                shutil.copyfileobj(source, target, 1 << 24)
            with (extension / name).open("rb") as source:
                header = source.readline()
                base_header = (base / name).open("rb").readline()
                if header != base_header:
                    raise ValueError(f"{name}: column layout differs between {base} and {extension}")
                shutil.copyfileobj(source, target, 1 << 24)
    base_flights, ext_flights = pd.read_csv(base / "flights.csv"), pd.read_csv(extension / "flights.csv")
    if set(base_flights.flight_id) & set(ext_flights.flight_id):
        raise ValueError("flight ids collide between the base dataset and the extension")
    flights = pd.concat([base_flights, ext_flights], ignore_index=True)
    flights.to_csv(out_dir / "flights.csv", index=False)
    base_manifest = json.loads((base / "manifest.json").read_text(encoding="utf-8"))
    ext_manifest = json.loads((extension / "manifest.json").read_text(encoding="utf-8"))
    manifest = {"seed": base_manifest.get("seed"), "profile": f"{base_manifest.get('profile', 'legacy')}+{ext_manifest['speed_range_mps']}",
                "config_hash": hashlib.sha256(json.dumps([base_manifest.get("config_hash"), ext_manifest], sort_keys=True, default=str).encode()).hexdigest(),
                "splits": {split: {"flights": int((flights.split == split).sum())} for split in ("train", "val", "test")},
                "total_flights": int(len(flights)), "total_rows": int(base_manifest.get("total_rows", 0)) + int(ext_manifest["total_rows"]),
                "base": str(base), "extension": str(extension), "note": SYNTHETIC_NOTE}
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


# --- simple rules -------------------------------------------------------------------------------------------------------

@dataclass
class Rule:
    """A simple detector: a score from a few features and one threshold chosen on validation."""
    name: str
    label: str
    score: Callable[[pd.DataFrame], np.ndarray]
    parameters: dict[str, Any]
    threshold: float = float("nan")


def residual_rule(train_normal: pd.DataFrame) -> Rule:
    """max(position residual / its p99, velocity residual / its p99); the p99 scales come from attack-free TRAINING rows."""
    pos = float(train_normal["res_pos_w10"].quantile(0.99))
    vel = float(train_normal["res_vel"].quantile(0.99))
    score = lambda frame: np.maximum(frame["res_pos_w10"].to_numpy() / pos, frame["res_vel"].to_numpy() / vel)
    return Rule("rule_residual", "Residual threshold (10 s position residual or velocity residual)", score,
                {"res_pos_w10_p99_m": round(pos, 3), "res_vel_p99_mps": round(vel, 3)})


Z_SKIP_S, Z_WINDOW_S = 5.0, 60.0


def zscore_scores(frame: pd.DataFrame) -> np.ndarray:
    """Causal moving-window z-score: each residual against its own mean/std over [t-65 s, t-5 s] of the same aircraft; max of position and velocity."""
    skip, window = int(round(Z_SKIP_S / DT)), int(round(Z_WINDOW_S / DT))
    out = np.zeros(len(frame))
    for _, positions in frame.groupby(KEYS, sort=False).indices.items():
        best = np.zeros(len(positions))
        for column, floor in (("res_pos_w10", 0.5), ("res_vel", 0.05)):
            series = pd.Series(frame[column].to_numpy()[positions])
            past = series.shift(skip).rolling(window, min_periods=20)
            mean, std = past.mean(), past.std()
            z = ((series - mean) / np.maximum(std.fillna(np.inf), floor)).fillna(0.0).to_numpy()
            best = np.maximum(best, z)
        out[positions] = best
    return out


def zscore_rule() -> Rule:
    return Rule("rule_zscore", "Moving-window z-score (residual vs its own last 60 s)", zscore_scores,
                {"window_s": Z_WINDOW_S, "skip_last_s": Z_SKIP_S, "floors": {"res_pos_w10_m": 0.5, "res_vel_mps": 0.05}})


def cusum_rule(val: pd.DataFrame, budget: float) -> Rule:
    """CUSUM on the normalised innovation; k chosen on validation exactly as the pipeline's own baseline does."""
    best = None
    for k in (2.0, 4.0, 8.0, 16.0):
        score = cusum_scores(val, k)
        threshold = tune_threshold(val, score, budget)
        summary = fast_eval(val).summary(score, threshold)
        if best is None or (summary["recall"], summary["detection_rate"]) > best[0]:
            best = ((summary["recall"], summary["detection_rate"]), k, threshold)
    _, k, threshold = best
    rule = Rule("rule_cusum", "CUSUM on the normalised innovation", lambda frame, k=k: cusum_scores(frame, k), {"k": k})
    rule.threshold = threshold
    return rule


def tune_rules(train: pd.DataFrame, val: pd.DataFrame, budget: float) -> list[Rule]:
    """Every rule gets one threshold from `val` (recall-maximising at <= budget sustained false alarms per hour). Nothing else is looked at."""
    normal_train = train[~train["is_attacked"].astype(bool) & ~train["recovery"].astype(bool)]
    rules = [residual_rule(normal_train), zscore_rule()]
    for rule in rules:
        rule.threshold = tune_threshold(val, rule.score(val), budget)
    rules.append(cusum_rule(val, budget))
    return rules


# --- evaluation ---------------------------------------------------------------------------------------------------------

def alert_onsets(frame: pd.DataFrame, flag: np.ndarray, sustain: int = SUSTAIN_SAMPLES) -> tuple[np.ndarray, np.ndarray]:
    """Sustained alerts (`sustain` flagged samples in a row, per aircraft) and their onsets. Rows sorted by flight, aircraft, time."""
    gid = frame.groupby(KEYS, sort=False).ngroup().to_numpy()
    n = len(frame)
    idx = np.arange(n)
    start = np.zeros(gid.max() + 1 if n else 0, dtype=int)
    start[gid[::-1]] = idx[::-1]
    g0 = start[gid] if n else idx
    last_bad = np.maximum(np.maximum.accumulate(np.where(flag, -1, idx)), g0 - 1)
    alert = (idx - last_bad) >= sustain
    previous = np.concatenate([[False], alert[:-1]])
    return alert, alert & (~previous | (idx == g0))


def wilson(successes: int, total: int) -> Optional[list[float]]:
    if not total:
        return None
    z, p = 1.96, successes / total
    centre = (p + z * z / (2 * total)) / (1 + z * z / total)
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / (1 + z * z / total)
    return [round(max(0.0, centre - half), 3), round(min(1.0, centre + half), 3)]


def poisson_upper(events: int, hours: float) -> Optional[float]:
    """One-sided 95% upper bound of an event rate (Garwood); 0 events gives about 3 / hours (the rule of three)."""
    return round(float(chi2.ppf(0.95, 2 * (events + 1)) / 2 / hours), 2) if hours > 0 else None


def score_detectors(frame: pd.DataFrame, detectors: dict[str, dict[str, Any]], group_column: str) -> dict[str, Any]:
    """Per detector x group (speed) x attack type metrics. `frame` carries is_attacked, recovery, attack type and the group column."""
    attacked = frame["is_attacked"].to_numpy().astype(bool)
    recovery = frame["recovery"].to_numpy().astype(bool)
    normal = ~attacked & ~recovery
    t = frame["t"].to_numpy()
    groups = frame[group_column].to_numpy()
    cell_type = frame["eval_type"].to_numpy()
    # one row per attacked aircraft-flight: [first attacked row, last attacked row]
    windows = []
    for (flight_id, aircraft_id), positions in frame.groupby(KEYS, sort=False).indices.items():
        hit = positions[attacked[positions]]
        if len(hit):
            windows.append((positions, int(hit[0]), int(hit[-1])))
    out: dict[str, Any] = {}
    for name, detector in detectors.items():
        score = detector["score"]
        flag = score >= detector["threshold"]
        alert, onset = alert_onsets(frame, flag)
        confidence = detector.get("confidence")
        per_group: dict[str, Any] = {}
        for group in sorted(set(groups), key=_group_order):
            in_group = groups == group
            hours = float((normal & in_group).sum() * DT / 3600.0)
            false_alarms = int((onset & normal & in_group).sum())
            group_out: dict[str, Any] = {"false_alarms": false_alarms, "attack_free_hours": round(hours, 2),
                                         "false_alarms_per_hour": round(false_alarms / hours, 2) if hours else None,
                                         "false_alarms_per_hour_upper95": poisson_upper(false_alarms, hours), "by_type": {}}
            if confidence is not None and (normal & in_group).any():
                # what an operator would see on attack-free flight: share of attack-free time at or above each live level
                group_out["attack_free_time_share_at_or_above"] = {level: round(float((confidence[normal & in_group] >= value).mean()), 4) for level, value in LEVELS}
            present = set(cell_type[in_group & attacked])
            for attack_type in [x for x in HELDOUT_TYPES if x in present] + sorted(present - set(HELDOUT_TYPES)) + ["all"]:
                selected = [w for w in windows if groups[w[1]] == group and (attack_type == "all" or cell_type[w[1]] == attack_type)]
                if not selected:
                    continue
                latencies, levels, already = [], {level: [] for level, _ in LEVELS}, []
                for positions, first, last in selected:
                    end_t = t[last] + RECOVERY_S
                    window = positions[(t[positions] >= t[first]) & (t[positions] <= end_t)]
                    hits = window[onset[window]]
                    latencies.append(float(t[hits[0]] - t[first]) if len(hits) else None)
                    if confidence is not None:
                        before = positions[(t[positions] >= t[first] - 10.0) & (t[positions] < t[first])]
                        already.append(bool(len(before)) and bool((confidence[before] >= LEVELS[0][1]).any()))
                        for level, value in LEVELS:
                            reached = window[confidence[window] >= value]
                            levels[level].append(float(t[reached[0]] - t[first]) if len(reached) else None)
                detected = [x for x in latencies if x is not None]
                rows = in_group & ((cell_type == attack_type) if attack_type != "all" else attacked) & attacked
                auc_rows = rows | (normal & in_group)
                entry = {"flights": len(selected), "detected": len(detected), "detection_rate": round(len(detected) / len(selected), 3),
                         "detection_rate_ci95": wilson(len(detected), len(selected)),
                         "ttd_median_s": round(float(np.median(detected)), 1) if detected else None,
                         "ttd_p90_s": round(float(np.percentile(detected, 90)), 1) if detected else None,
                         "sample_recall": round(float(flag[rows].mean()), 3) if rows.any() else None,
                         "roc_auc": round(float(roc_auc_score(attacked[auc_rows], score[auc_rows])), 4) if rows.any() and (normal & in_group).any() else None}
                if confidence is not None:
                    entry["watch_already_before_attack"] = round(sum(already) / len(selected), 3)
                    for level, _ in LEVELS:
                        reached = [x for x in levels[level] if x is not None]
                        entry[f"{level}_reached"] = round(len(reached) / len(selected), 3)
                        entry[f"{level}_median_s"] = round(float(np.median(reached)), 1) if reached else None
                group_out["by_type"][attack_type] = entry
            per_group[str(group)] = group_out
        out[name] = per_group
    return out


def _group_order(group: Any) -> tuple[int, float, str]:
    try:
        return (0, float(group), "")
    except (TypeError, ValueError):
        return (1, 0.0, str(group))


def model_raw_scores(model: ThreatModel, frame: pd.DataFrame) -> np.ndarray:
    """The model's raw detector score. CUSUM-based detectors carry state, so they are scored per aircraft (rows sorted by time)."""
    if model.detector == "hist_gradient_boosting":
        return model.raw_score(frame)
    out = np.zeros(len(frame))
    for _, positions in frame.groupby(KEYS, sort=False).indices.items():
        out[positions] = model.raw_score(frame.iloc[positions])
    return out


def _with_eval_columns(frame: pd.DataFrame, flights: pd.DataFrame) -> pd.DataFrame:
    """Adds the held-out reporting columns (attack type of the cell, speed); labels stay evaluation-side only."""
    meta = flights.set_index("flight_id")
    frame = frame.copy()
    cell_type = frame["flight_id"].map(meta["cell"]).astype(str).str.split(":").str[0]
    frame["eval_type"] = np.where(frame["is_attacked"].astype(bool), cell_type, "")
    if "speed_mps" in meta:
        frame["speed_group"] = frame["flight_id"].map(meta["speed_mps"]).map(lambda s: f"{s:g}")
    else:
        frame["speed_group"] = "standard (3-17)"
    return frame


def _standard_eval_columns(frame: pd.DataFrame) -> pd.DataFrame:
    frame = frame.copy()
    cell = frame["cell"].astype(str)
    kind = np.where(cell.str.startswith("hard:"), "hard_case", cell.str.split(":").str[0])
    frame["eval_type"] = np.where(frame["is_attacked"].astype(bool), kind, "")
    frame["speed_group"] = "standard test (3-17 m/s)"
    return frame


# --- orchestration ------------------------------------------------------------------------------------------------------

def _rel(path: Path) -> str:
    """Path as stored in the results: relative to backend/ when inside it (no machine-specific prefixes in committed files)."""
    try:
        return str(Path(path).resolve().relative_to(ARTIFACT_DIR.parent.resolve()))
    except ValueError:
        return str(path)


def _sha(path: Path) -> Optional[str]:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def keep_baseline_copies(work: Path) -> dict[str, Any]:
    """Copies of the existing model card and metrics files (they are never written by this module); hashes go in the results."""
    target = work / "baseline_copies"
    target.mkdir(parents=True, exist_ok=True)
    out = {}
    for source in [ARTIFACT_DIR / "metrics.json", ARTIFACT_DIR / "model_card.md", ARTIFACT_DIR / "model.joblib", *sorted(DOCS_DIR.glob("metrics_*.json"))]:
        if source.exists():
            shutil.copy2(source, target / f"{source.parent.name}__{source.name}")
            out[str(source.relative_to(ARTIFACT_DIR.parent))] = _sha(source)
    return out


def _model_detector(model: ThreatModel, frame: pd.DataFrame, label: str) -> dict[str, Any]:
    raw = model_raw_scores(model, frame)
    return {"label": label, "score": raw, "threshold": float(model.bundle["detector_threshold"]), "confidence": model.bundle["final_iso"].predict(raw),
            "model_id": model.model_id, "selected": model.detector}


def _rule_detector(rule: Rule, frame: pd.DataFrame, suffix: str, tuned_on: str) -> dict[str, Any]:
    return {"label": f"{rule.label} [tuned like {tuned_on}]", "score": rule.score(frame), "threshold": float(rule.threshold),
            "parameters": rule.parameters, "tuned_on": tuned_on, "name": f"{rule.name}{suffix}"}


def run(work: Path, base_dataset: Optional[Path], m0_artifact_dir: Optional[Path], budget: float, quick: bool = False) -> dict[str, Any]:
    timings: dict[str, float] = {}
    clock = time.time()

    def lap(name: str) -> None:
        nonlocal clock
        timings[name] = round(time.time() - clock, 1)
        clock = time.time()

    work.mkdir(parents=True, exist_ok=True)
    copies = keep_baseline_copies(work)
    data = work / "data"
    fpc = 2 if quick else EXT_FLIGHTS_PER_CELL
    if base_dataset is None:
        base_dataset = data / "standard"
        generate_dataset(base_dataset, STANDARD_SEED, 8 if quick else None, "legacy" if quick else "large")
    lap("generate_standard")
    generate_extension(data / "ext_fast", FAST_SPEEDS, "XF", flights_per_cell=fpc)
    generate_extension(data / "ext_slow", SLOW_SPEEDS, "XS", flights_per_cell=fpc)
    lap("generate_extensions")
    generate_heldout(data / "heldout", attacked_per_type=2 if quick else HELDOUT_ATTACKED_PER_TYPE, clean_flights=3 if quick else HELDOUT_CLEAN_FLIGHTS)
    lap("generate_heldout")
    combine_datasets(base_dataset, data / "ext_fast", data / "m1_fast")
    combine_datasets(base_dataset, data / "ext_slow", data / "m0plus_slow")
    lap("combine")

    models_dir = work / "models"
    if m0_artifact_dir is None:
        m0_artifact_dir = models_dir / "M0_reproduction"
        train_pipeline(base_dataset, m0_artifact_dir, STANDARD_SEED, evaluate_test=True, budget=budget)
    lap("train_M0")
    train_pipeline(data / "m0plus_slow", models_dir / "M0plus_control", STANDARD_SEED, evaluate_test=True, budget=budget)
    lap("train_M0plus")
    train_pipeline(data / "m1_fast", models_dir / "M1_multispeed", STANDARD_SEED, evaluate_test=True, budget=budget)
    lap("train_M1")
    models = {"M0": ThreatModel(m0_artifact_dir), "M0plus": ThreatModel(models_dir / "M0plus_control"), "M1": ThreatModel(models_dir / "M1_multispeed")}

    # Rules: tuned on M0's validation split and, separately, on M1's validation split (never on test or held-out data).
    base = load_tables(base_dataset)
    m1_frame = load_tables(data / "m1_fast")
    rules_m0 = tune_rules(base[base.split == "train"].reset_index(drop=True), base[base.split == "val"].reset_index(drop=True), budget)
    rules_m1 = tune_rules(m1_frame[m1_frame.split == "train"].reset_index(drop=True), m1_frame[m1_frame.split == "val"].reset_index(drop=True), budget)
    standard_test = _standard_eval_columns(base[base.split == "test"].reset_index(drop=True))
    del m1_frame
    lap("tune_rules")

    heldout = _with_eval_columns(load_tables(data / "heldout"), pd.read_csv(data / "heldout" / "flights.csv"))
    labels = {"M0": "reproduction of the current detector (M0)" if "M0_reproduction" in str(m0_artifact_dir) else f"current detector (M0, {models['M0'].model_id})",
              "M0plus": "control: more data, old speeds 3-17 m/s (M0+)", "M1": "multi-speed retrain, 3-60 m/s + slow drift (M1)"}

    def detectors_for(frame: pd.DataFrame) -> dict[str, dict[str, Any]]:
        out = {name: _model_detector(model, frame, labels[name]) for name, model in models.items()}
        for rule in rules_m0:
            item = _rule_detector(rule, frame, "@M0val", "M0")
            out[item["name"]] = item
        for rule in rules_m1:
            item = _rule_detector(rule, frame, "@M1val", "M1")
            out[item["name"]] = item
        return out

    clean_rows = ~heldout["is_attacked"].astype(bool) & ~heldout["recovery"].astype(bool) & (heldout["t"] > 20.0)
    ground_speed = {str(k): round(float(v), 1) for k, v in heldout[clean_rows].groupby("speed_group")["speed"].median().items()}
    held_detectors = detectors_for(heldout)
    held = score_detectors(heldout, held_detectors, "speed_group")
    lap("score_heldout")
    std_detectors = detectors_for(standard_test)
    std = score_detectors(standard_test, std_detectors, "speed_group")
    lap("score_standard_test")

    describe = lambda d: {name: {k: v for k, v in item.items() if k not in ("score", "confidence")} for name, item in d.items()}
    model_metrics = {name: json.loads((Path(model_dir) / "metrics.json").read_text(encoding="utf-8")) for name, model_dir in
                     (("M0", m0_artifact_dir), ("M0plus", models_dir / "M0plus_control"), ("M1", models_dir / "M1_multispeed"))}
    results = {
        "note": SYNTHETIC_NOTE,
        "consistent_drift_note": "'consistent drift' = position AND velocity drift together (attack type consistent_drift). It is not the live decoy-role attack.",
        "not_in_training": sorted(NOT_IN_TRAINING), "extrapolation_speeds_mps": list(EXTRAPOLATION_SPEEDS),
        "false_alarm_budget_per_hour": budget, "sustain_samples": SUSTAIN_SAMPLES, "recovery_s": RECOVERY_S,
        "detection_definition": "an alert episode (3 flagged samples in a row) STARTS between the attack start and 30 s after the attack ends",
        "levels": {level: value for level, value in LEVELS},
        "detectors": describe(held_detectors),
        "models": {name: {"model_id": m["model_id"], "selected_model": m["selected_model"], "feature_set": m["feature_set_trial"].get("chosen_feature_set"),
                          "train_flights": m["dataset"]["splits"]["train"]["flights"], "val_flights": m["dataset"]["splits"]["val"]["flights"],
                          "artifact_dir": _rel(d)} for (name, m), d in zip(model_metrics.items(), (m0_artifact_dir, models_dir / "M0plus_control", models_dir / "M1_multispeed"))},
        "heldout_median_ground_speed_mps": ground_speed,
        "heldout": held, "standard_test": std, "timings_s": timings, "baseline_copies_sha256": copies,
        "datasets": {"base": _rel(base_dataset), "heldout_manifest": json.loads((data / "heldout" / "manifest.json").read_text(encoding="utf-8")),
                     "ext_fast_manifest": json.loads((data / "ext_fast" / "manifest.json").read_text(encoding="utf-8")),
                     "ext_slow_manifest": json.loads((data / "ext_slow" / "manifest.json").read_text(encoding="utf-8"))},
        "quick": quick,
    }
    return results


# --- reporting ----------------------------------------------------------------------------------------------------------

def _fmt(value: Any, digits: int = 2) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def results_rows(results: dict[str, Any], section: str = "heldout") -> list[dict[str, Any]]:
    rows = []
    for name, per_group in results[section].items():
        for group, group_out in per_group.items():
            for attack_type, entry in group_out["by_type"].items():
                rows.append({"detector": name, "detector_label": results["detectors"].get(name, {}).get("label", name), "speed_mps": group,
                             "extrapolation": group in {f"{s:g}" for s in EXTRAPOLATION_SPEEDS}, "attack_type": TYPE_LABELS.get(attack_type, attack_type),
                             "not_in_training": attack_type in NOT_IN_TRAINING, "flights": entry["flights"], "detection_rate": entry["detection_rate"],
                             "detection_rate_ci95": entry["detection_rate_ci95"], "false_alarms_per_hour": group_out["false_alarms_per_hour"],
                             "false_alarms_per_hour_upper95": group_out["false_alarms_per_hour_upper95"], "attack_free_hours": group_out["attack_free_hours"],
                             "ttd_median_s": entry["ttd_median_s"], "ttd_p90_s": entry["ttd_p90_s"], "roc_auc": entry["roc_auc"], "sample_recall": entry["sample_recall"],
                             "watch_already_before_attack": entry.get("watch_already_before_attack"),
                             "attack_free_time_at_watch_or_above": (group_out.get("attack_free_time_share_at_or_above") or {}).get("watch"),
                             **{k: entry.get(k) for k in ("watch_reached", "watch_median_s", "suspected_reached", "suspected_median_s", "confirmed_reached", "confirmed_median_s")}})
    return rows


SUMMARY_TYPES = ("jump", "offset", "drift", "drift_slow", "intermittent_loss", "consistent_drift", "freeze", "noise", "velocity_inconsistency")
SHORT_TYPES = {"jump": "jump", "offset": "offset", "drift": "drift", "drift_slow": "slow drift", "intermittent_loss": "interm. loss*",
               "consistent_drift": "consist. drift*", "freeze": "freeze", "noise": "noise", "velocity_inconsistency": "vel. incons."}


def summary_table(results: dict[str, Any]) -> list[str]:
    """One table: detector x speed rows; detection rate per attack type, then pooled false alarms, time to detection and ROC-AUC."""
    lines = ["## Summary table (held-out set; detection rate per attack type, pooled FA/h, TTD and AUC)", "",
             "| detector | speed m/s | " + " | ".join(SHORT_TYPES[x] for x in SUMMARY_TYPES) + " | all types [95% CI] | FA/h [upper 95%] | TTD median s | ROC-AUC |",
             "|---|---|" + "---|" * (len(SUMMARY_TYPES) + 4)]
    for name, per_group in results["heldout"].items():
        for group in sorted(per_group, key=_group_order):
            out = per_group[group]
            by = out["by_type"]
            pooled = by["all"]
            speed = f"{group} (extrapolation)" if group in {f"{s:g}" for s in EXTRAPOLATION_SPEEDS} else group
            ci = pooled["detection_rate_ci95"]
            lines.append(f"| {name} | {speed} | " + " | ".join(_fmt(by.get(x, {}).get("detection_rate")) for x in SUMMARY_TYPES)
                         + f" | {_fmt(pooled['detection_rate'])} [{_fmt(ci[0])}, {_fmt(ci[1])}] | {_fmt(out['false_alarms_per_hour'])} [{_fmt(out['false_alarms_per_hour_upper95'])}]"
                         + f" | {_fmt(pooled['ttd_median_s'], 1)} | {_fmt(pooled['roc_auc'], 3)} |")
    return lines + [""]


def markdown_tables(results: dict[str, Any]) -> str:
    lines = [f"# Detector evaluation tables (generated)", "", f"**{SYNTHETIC_NOTE}**", "",
             "Detection = an alert episode starts between attack start and 30 s after it ends. FA/h = false-alarm episodes per hour of attack-free flight "
             "at that speed (95% upper bound in brackets). TTD = median time to detection of detected attacks. AUC = ROC-AUC of attacked rows of that type vs "
             "attack-free rows at that speed. '*' = attack type not in any model's training data. Speed 90 = extrapolation, synthetic.", ""]
    lines += summary_table(results)
    for section, title in (("heldout", "Held-out set (kinematic simulator, never used for training or tuning)"), ("standard_test", "Standard test split (scored once)")):
        lines += [f"## {title}", "", "| detector | speed m/s | attack type | flights | detection rate [95% CI] | FA/h [upper] | TTD median s | AUC |", "|---|---|---|---|---|---|---|---|"]
        for row in results_rows(results, section):
            ci = row["detection_rate_ci95"]
            star = "*" if row["not_in_training"] else ""
            speed = f"{row['speed_mps']} (extrapolation)" if row["extrapolation"] else row["speed_mps"]
            lines.append(f"| {row['detector']} | {speed} | {row['attack_type']}{star} | {row['flights']} | {_fmt(row['detection_rate'])} [{_fmt(ci[0]) if ci else '-'}, {_fmt(ci[1]) if ci else '-'}] | "
                         f"{_fmt(row['false_alarms_per_hour'])} [{_fmt(row['false_alarms_per_hour_upper95'])}] | {_fmt(row['ttd_median_s'], 1)} | {_fmt(row['roc_auc'], 3)} |")
        lines.append("")
    lines += ["## Time to threat level (models only; calibrated probability >= 0.30 Watch, 0.60 Suspected, 0.85 Confirmed; first sample, no persistence)", "",
              "'Already at Watch' = share of these attacks where the level was already Watch or higher in the 10 s BEFORE the attack started; where it is high, "
              "the time to level is not meaningful. 'Attack-free time at Watch+' = share of attack-free flight time at that speed spent at Watch or higher.", "",
              "| detector | speed m/s | attack type | Watch reached / median s | Suspected reached / median s | Confirmed reached / median s | already at Watch | attack-free time at Watch+ |",
              "|---|---|---|---|---|---|---|---|"]
    for row in results_rows(results, "heldout"):
        if row["watch_reached"] is None:
            continue
        cells = [f"{_fmt(row[f'{lvl}_reached'])} / {_fmt(row[f'{lvl}_median_s'], 1)}" for lvl in ("watch", "suspected", "confirmed")]
        lines.append(f"| {row['detector']} | {row['speed_mps']} | {row['attack_type']} | " + " | ".join(cells)
                     + f" | {_fmt(row['watch_already_before_attack'])} | {_fmt(row['attack_free_time_at_watch_or_above'], 3)} |")
    return "\n".join(lines) + "\n"


def write_outputs(results: dict[str, Any], out_prefix: Path) -> list[Path]:
    out_prefix.parent.mkdir(parents=True, exist_ok=True)
    paths = [out_prefix.with_suffix(".json"), out_prefix.with_suffix(".csv"), out_prefix.parent / (out_prefix.name + "_tables.md")]
    paths[0].write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
    pd.DataFrame(results_rows(results, "heldout") + [dict(r, speed_mps="standard test") for r in results_rows(results, "standard_test")]).to_csv(paths[1], index=False)
    paths[2].write_text(markdown_tables(results), encoding="utf-8")
    return paths


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--work-dir", type=Path, default=WORK_DIR, help="datasets and new models go here (git-ignored)")
    parser.add_argument("--base-dataset", type=Path, default=None, help="use an existing dataset directory (e.g. research_artifacts/dataset_v3) instead of generating the standard one")
    parser.add_argument("--m0-artifact-dir", type=Path, default=None, help="use an existing model (model.joblib + matching metrics.json) as M0 instead of the reproduction")
    parser.add_argument("--out", type=Path, default=DOCS_DIR / "detector_eval_results", help="results prefix: .json, .csv and _tables.md are written")
    parser.add_argument("--budget", type=float, default=FALSE_ALARM_BUDGET_PER_HOUR)
    parser.add_argument("--quick", action="store_true", help="tiny smoke run (minutes -> seconds); numbers are meaningless")
    parser.add_argument("--report-only", type=Path, default=None, help="rewrite the .csv and _tables.md from an existing results .json (no data, no training)")
    args = parser.parse_args(argv)
    if args.report_only is not None:
        results = json.loads(args.report_only.read_text(encoding="utf-8"))
        for path in write_outputs(results, args.report_only.with_suffix("")):
            print("wrote", path)
        return 0
    for protected in (ARTIFACT_DIR, ARTIFACT_DIR / "dataset", ARTIFACT_DIR / "dataset_v3"):
        if args.work_dir.resolve() == protected.resolve():
            parser.error(f"--work-dir must not be {protected}: existing models and datasets are never overwritten")
    started = time.time()
    results = run(args.work_dir, args.base_dataset, args.m0_artifact_dir, args.budget, args.quick)
    for path in write_outputs(results, args.out):
        print("wrote", path)
    print("timings", json.dumps(results["timings_s"]), f"total {time.time() - started:.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
