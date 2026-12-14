# Detector evaluation: simple baselines and speed robustness (2026-12-12)

**Every number in this document comes from synthetic, simulated flights (software only). None of it is real flight evidence or real GPS-spoofing evidence.** The live monitor is unchanged by this work: the models trained here are kept in `research_artifacts/detector_eval/` and do not replace `research_artifacts/model.joblib`.

Code: `app/research/detector_eval.py`. Tests: `tests/test_detector_eval.py`.

Results:
- `docs/detector_eval_results.json`: everything.
- `docs/detector_eval_results.csv`: one row per detector x speed x attack type.
- `docs/detector_eval_results_tables.md`: the full tables, including time to each threat level.

## 1. Questions

- **A.** Does the gradient-boosting detector beat simple rules on the same data, per attack type?
- **B.** The detector was trained at 3-17 m/s, but missions can be planned up to 90 m/s. How does it behave at higher speeds, and does retraining on a mix of speeds (plus slow drifts) help?

## 2. Set-up

### Data (all split by flight; no flight appears in two splits)

| set | what | used for |
|---|---|---|
| Standard dataset | The existing `large` profile (seed 20261113): 1,250 flights, 3-17 m/s, constant speed. Split 750 / 250 / 250. | Training M0; validation for M0 and the "tuned like M0" rules; the standard test split, scored once |
| Extension FAST | 520 flights at 3-60 m/s from a **kinematic simulator** (details below). Split 80/20 train/validation. Cells: the six training attack types at three strengths, the three hard cases, slow drift (0.1-0.3 m/s for 60-100 s) and attack-free flights | Training and validation for M1 |
| Extension SLOW | The **same 520 flights** (same seeds, routes and attacks), but at 3-17 m/s | Training and validation for the control M0+ |
| **Held-out set** | 1,610 flights from their own seed namespace, at fixed speeds 5, 10, 17, 30, 45 and 60 m/s, plus 90 m/s as an extrapolation row (synthetic). Per speed: 20 attacked flights for each of 9 attack types and 50 attack-free flights (about 10 h of attack-free flight per speed) | **Scoring only.** Nothing is trained, tuned or chosen on it |

**The kinematic simulator:**
- The aircraft starts from rest, its acceleration is limited to 6 m/s², and it rounds corners instead of jumping.
- Routes are scaled so they are never flown out-and-back. The old generator reverses direction instantly at the end of a short route, which is unphysical at 60 m/s.
- The sensor model (GPS noise, IMU bias, wind gusts) is the same as before.
- Measured median ground speed on attack-free held-out flights: 5.0, 9.9, 16.9, 29.7, 44.4 and 58.5 m/s. At 90 m/s it is only 77.5 m/s, because the aircraft slows in turns.

**Attack types:**
- jump, offset, drift, slow drift, intermittent loss, consistent drift, freeze, noise, velocity inconsistency.
- **"Consistent drift"** is the attack type `consistent_drift`, where position and velocity drift together. **It is not the live decoy-role attack.**
- No model was trained on intermittent loss or consistent drift (marked * in the tables). Slow drift is in M1's and M0+'s training data, not M0's.

### Detectors

| name | what |
|---|---|
| **M0** | **Reproduction of the current detector.** The unchanged pipeline (`threat_models.train_pipeline`) on the standard dataset. Model `ff2abbf3593d`: gradient boosting with the 90/120 s window features. It is **not** the deployed Windows model `d9d7d3e7b267`, whose 25 live SITL clean flights are not on this Mac (section 7 has the rerun command). |
| M0+ | Control: the same pipeline on standard + SLOW extension. This is more data at the old speeds. Model `e9482751075f`. |
| **M1** | Multi-speed retrain: the same pipeline on standard + FAST extension, at speeds up to 60 m/s plus slow drifts. Model `798866d8638d`. |
| residual rule | max(10 s position residual / its p99, velocity residual / its p99). The p99 values come from attack-free training rows. |
| z-score rule | Each residual compared with its own mean and spread over the previous 60 s (excluding the last 5 s); takes the max of position and velocity. |
| CUSUM rule | CUSUM on the normalised innovation. k is chosen on validation, exactly as the pipeline's own baseline does. |

### What makes the comparison fair

**Done:**
- **Same thresholding for every detector.** Each detector has one threshold, chosen on a validation split with the same rule: highest recall with at most 1 sustained false alarm per hour, where "sustained" means 3 flagged samples in a row.
- **Rules tuned on the same data as the model they're compared with.** The rules are tuned twice:
  - on M0's validation split ("@M0val"), for comparison with M0;
  - on M1's validation split ("@M1val"), for comparison with M1.
- **Models chosen the same way.** M0, M0+ and M1 go through the identical pipeline: the same hyper-parameter grid, feature-set trial, selection rule and calibration, all on their own validation split.
- **M0+ isolates the effect of speed.** It has the same amount of extra data as M1 and differs only in speed.
- **Every detector scores the same held-out flights once.**

**Not done, because it would be unfair:**
- tuning anything on the held-out set or the test split;
- giving the rules default thresholds while the model gets a tuned one;
- comparing time to detection between detectors running at very different false-alarm rates (see the caveat in 3.2);
- reporting threat levels for the rules, which have no calibrated probability. Levels are reported for the models only.

### Metrics

| metric | definition |
|---|---|
| Detection rate | An alert episode (3 flagged samples in a row) **starts** between the attack start and 30 s after the attack ends. An alert already running before the attack does not count. This is stricter than the old pipeline's "any alert after the attack start". 95% Wilson interval. |
| False alarms per hour (FA/h) | Alert onsets on attack-free rows, per hour of attack-free flight at that speed. The 30 s after an attack ends is excluded. 95% upper bound from the Poisson (Garwood) interval; with 0 events this is about 3 / hours. |
| TTD | Median time from attack start to the alert onset, over detected attacks. 1.0 s is the minimum possible (3 samples at 2 Hz). |
| ROC-AUC | Attacked rows of that type vs attack-free rows at that speed. Does not depend on the threshold. |
| Time to Watch / Suspected / Confirmed | Models only. First sample with calibrated probability ≥ 0.30 / 0.60 / 0.85 (the live monitor's levels), with no persistence. Also reported: the share of attacks where Watch was already showing in the 10 s **before** the attack. |

## 3. Results

### 3.1 Summary table (held-out set)

Detection rate per attack type; then, pooled over all attack types: detection rate, FA/h, TTD and ROC-AUC. In this summary FA/h, TTD and AUC are pooled. The per-type TTD and AUC values are in `detector_eval_results_tables.md` and the CSV.

| detector | speed m/s | jump | offset | drift | slow drift | interm. loss* | consist. drift* | freeze | noise | vel. incons. | all types [95% CI] | FA/h [upper 95%] | TTD median s | ROC-AUC |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| M0 | 5 | 1.00 | 0.65 | 0.65 | 0.75 | 1.00 | 0.60 | 1.00 | 0.70 | 0.70 | 0.78 [0.72, 0.84] | 0.00 [0.30] | 1.0 | 0.920 |
| M0 | 10 | 1.00 | 0.70 | 0.50 | 0.85 | 1.00 | 0.50 | 1.00 | 0.65 | 0.65 | 0.76 [0.69, 0.82] | 0.30 [0.78] | 1.0 | 0.905 |
| M0 | 17 | 0.90 | 0.65 | 0.55 | 0.75 | 1.00 | 0.45 | 1.00 | 0.65 | 0.65 | 0.73 [0.66, 0.79] | 0.20 [0.64] | 1.0 | 0.880 |
| M0 | 30 | 0.80 | 0.75 | 0.55 | 0.85 | 1.00 | 0.65 | 0.95 | 0.70 | 0.65 | 0.77 [0.70, 0.82] | 10.80 [12.72] | 1.0 | 0.853 |
| M0 | 45 | 0.90 | 0.85 | 0.85 | 1.00 | 1.00 | 0.90 | 0.95 | 0.90 | 1.00 | 0.93 [0.88, 0.96] | 81.72 [86.63] | 3.0 | 0.834 |
| M0 | 60 | 0.95 | 0.85 | 0.85 | 0.95 | 1.00 | 0.80 | 0.85 | 0.90 | 1.00 | 0.91 [0.85, 0.94] | 129.49 [135.57] | 5.0 | 0.825 |
| M0 | 90 (extrapolation) | 0.85 | 0.85 | 0.80 | 1.00 | 0.95 | 0.90 | 0.95 | 1.00 | 0.95 | 0.92 [0.87, 0.95] | 160.75 [167.46] | 10.5 | 0.812 |
| M0plus | 5 | 1.00 | 0.65 | 0.65 | 0.75 | 1.00 | 0.60 | 1.00 | 0.70 | 0.70 | 0.78 [0.72, 0.84] | 0.00 [0.30] | 1.0 | 0.915 |
| M0plus | 10 | 1.00 | 0.65 | 0.50 | 0.85 | 1.00 | 0.50 | 1.00 | 0.65 | 0.65 | 0.76 [0.69, 0.81] | 0.40 [0.92] | 1.0 | 0.897 |
| M0plus | 17 | 0.85 | 0.65 | 0.55 | 0.80 | 1.00 | 0.45 | 1.00 | 0.70 | 0.65 | 0.74 [0.67, 0.80] | 0.10 [0.48] | 1.0 | 0.870 |
| M0plus | 30 | 0.80 | 0.75 | 0.60 | 1.00 | 1.00 | 0.75 | 0.95 | 0.75 | 0.60 | 0.80 [0.74, 0.85] | 26.59 [29.50] | 1.0 | 0.842 |
| M0plus | 45 | 0.75 | 0.85 | 0.90 | 1.00 | 0.85 | 0.95 | 0.85 | 0.90 | 0.80 | 0.87 [0.82, 0.91] | 95.46 [100.75] | 3.0 | 0.819 |
| M0plus | 60 | 0.90 | 0.85 | 0.90 | 1.00 | 0.85 | 0.85 | 0.75 | 0.90 | 0.90 | 0.88 [0.82, 0.92] | 132.19 [138.33] | 4.5 | 0.816 |
| M0plus | 90 (extrapolation) | 0.80 | 0.80 | 0.70 | 1.00 | 0.95 | 0.90 | 0.70 | 0.90 | 0.75 | 0.83 [0.77, 0.88] | 167.96 [174.82] | 4.8 | 0.793 |
| M1 | 5 | 1.00 | 0.65 | 0.65 | 0.75 | 1.00 | 0.60 | 1.00 | 0.75 | 0.70 | 0.79 [0.72, 0.84] | 0.10 [0.48] | 1.0 | 0.910 |
| M1 | 10 | 0.85 | 0.65 | 0.50 | 0.90 | 1.00 | 0.45 | 1.00 | 0.65 | 0.65 | 0.74 [0.67, 0.80] | 0.20 [0.64] | 1.0 | 0.894 |
| M1 | 17 | 0.80 | 0.65 | 0.40 | 0.70 | 1.00 | 0.40 | 1.00 | 0.70 | 0.65 | 0.70 [0.63, 0.76] | 0.00 [0.30] | 1.0 | 0.884 |
| M1 | 30 | 0.80 | 0.65 | 0.40 | 0.75 | 1.00 | 0.45 | 1.00 | 0.70 | 0.75 | 0.72 [0.65, 0.78] | 0.10 [0.49] | 1.0 | 0.869 |
| M1 | 45 | 0.85 | 0.65 | 0.50 | 0.75 | 1.00 | 0.45 | 1.00 | 0.70 | 0.75 | 0.74 [0.67, 0.80] | 0.20 [0.64] | 1.0 | 0.874 |
| M1 | 60 | 0.85 | 0.60 | 0.45 | 0.50 | 1.00 | 0.50 | 1.00 | 0.65 | 0.65 | 0.69 [0.62, 0.75] | 0.30 [0.78] | 1.0 | 0.870 |
| M1 | 90 (extrapolation) | 0.75 | 0.70 | 0.50 | 0.75 | 1.00 | 0.50 | 1.00 | 0.65 | 0.65 | 0.72 [0.65, 0.78] | 1.97 [2.87] | 1.0 | 0.857 |
| rule_residual@M0val | 5 | 0.85 | 0.65 | 0.55 | 0.65 | 1.00 | 0.50 | 1.00 | 0.35 | 0.70 | 0.69 [0.62, 0.76] | 0.00 [0.30] | 1.0 | 0.726 |
| rule_residual@M0val | 10 | 0.85 | 0.65 | 0.45 | 0.70 | 1.00 | 0.35 | 1.00 | 0.30 | 0.65 | 0.66 [0.59, 0.73] | 0.00 [0.30] | 1.0 | 0.729 |
| rule_residual@M0val | 17 | 1.00 | 0.80 | 0.60 | 0.80 | 1.00 | 0.50 | 1.00 | 0.50 | 0.70 | 0.77 [0.70, 0.82] | 0.41 [0.93] | 1.0 | 0.724 |
| rule_residual@M0val | 30 | 1.00 | 0.95 | 0.80 | 0.95 | 1.00 | 0.95 | 1.00 | 0.90 | 1.00 | 0.95 [0.91, 0.97] | 85.91 [90.99] | 1.0 | 0.725 |
| rule_residual@M0val | 45 | 1.00 | 1.00 | 0.95 | 1.00 | 0.95 | 1.00 | 0.95 | 1.00 | 0.95 | 0.98 [0.94, 0.99] | 177.39 [184.54] | 3.8 | 0.741 |
| rule_residual@M0val | 60 | 1.00 | 1.00 | 0.90 | 1.00 | 1.00 | 1.00 | 0.90 | 1.00 | 0.85 | 0.96 [0.92, 0.98] | 227.56 [235.57] | 4.5 | 0.732 |
| rule_residual@M0val | 90 (extrapolation) | 0.95 | 0.95 | 0.80 | 1.00 | 0.90 | 0.95 | 0.65 | 1.00 | 0.95 | 0.91 [0.85, 0.94] | 212.00 [219.68] | 8.5 | 0.711 |
| rule_zscore@M0val | 5 | 0.70 | 0.55 | 0.25 | 0.30 | 1.00 | 0.30 | 1.00 | 0.25 | 0.45 | 0.53 [0.46, 0.60] | 0.00 [0.30] | 1.0 | 0.698 |
| rule_zscore@M0val | 10 | 0.60 | 0.45 | 0.15 | 0.00 | 1.00 | 0.30 | 1.00 | 0.20 | 0.50 | 0.47 [0.40, 0.54] | 0.00 [0.30] | 1.0 | 0.684 |
| rule_zscore@M0val | 17 | 0.40 | 0.30 | 0.05 | 0.10 | 1.00 | 0.30 | 1.00 | 0.30 | 0.40 | 0.43 [0.36, 0.50] | 0.00 [0.30] | 1.0 | 0.677 |
| rule_zscore@M0val | 30 | 0.35 | 0.30 | 0.00 | 0.00 | 1.00 | 0.30 | 1.00 | 0.15 | 0.35 | 0.38 [0.32, 0.46] | 0.21 [0.65] | 1.0 | 0.677 |
| rule_zscore@M0val | 45 | 0.30 | 0.30 | 0.05 | 0.00 | 1.00 | 0.30 | 1.00 | 0.05 | 0.45 | 0.38 [0.32, 0.46] | 0.10 [0.48] | 1.0 | 0.683 |
| rule_zscore@M0val | 60 | 0.30 | 0.30 | 0.10 | 0.00 | 1.00 | 0.30 | 1.00 | 0.05 | 0.40 | 0.38 [0.32, 0.46] | 0.10 [0.47] | 1.0 | 0.683 |
| rule_zscore@M0val | 90 (extrapolation) | 0.30 | 0.30 | 0.10 | 0.05 | 1.00 | 0.30 | 1.00 | 0.00 | 0.35 | 0.38 [0.31, 0.45] | 0.00 [0.30] | 1.0 | 0.685 |
| rule_cusum@M0val | 5 | 0.65 | 0.65 | 0.55 | 0.65 | 0.65 | 0.45 | 1.00 | 0.50 | 0.00 | 0.57 [0.49, 0.64] | 0.00 [0.30] | 5.0 | 0.683 |
| rule_cusum@M0val | 10 | 0.80 | 0.65 | 0.40 | 0.75 | 1.00 | 0.35 | 1.00 | 0.60 | 0.00 | 0.62 [0.54, 0.69] | 0.00 [0.30] | 3.5 | 0.701 |
| rule_cusum@M0val | 17 | 0.90 | 0.70 | 0.45 | 0.75 | 1.00 | 0.40 | 1.00 | 0.65 | 0.00 | 0.65 [0.58, 0.72] | 0.00 [0.30] | 2.5 | 0.697 |
| rule_cusum@M0val | 30 | 0.65 | 0.80 | 0.70 | 0.85 | 1.00 | 0.80 | 0.90 | 0.75 | 0.25 | 0.74 [0.68, 0.80] | 9.56 [11.37] | 2.8 | 0.743 |
| rule_cusum@M0val | 45 | 0.60 | 0.40 | 0.50 | 0.80 | 0.40 | 0.65 | 0.50 | 0.50 | 0.50 | 0.54 [0.47, 0.61] | 33.58 [36.79] | 2.5 | 0.731 |
| rule_cusum@M0val | 60 | 0.30 | 0.35 | 0.40 | 0.35 | 0.20 | 0.40 | 0.55 | 0.20 | 0.10 | 0.32 [0.25, 0.39] | 32.22 [35.34] | 2.0 | 0.721 |
| rule_cusum@M0val | 90 (extrapolation) | 0.35 | 0.05 | 0.25 | 0.35 | 0.20 | 0.20 | 0.15 | 0.10 | 0.30 | 0.22 [0.16, 0.28] | 44.53 [48.14] | 4.0 | 0.698 |
| rule_residual@M1val | 5 | 0.65 | 0.40 | 0.30 | 0.35 | 1.00 | 0.30 | 1.00 | 0.30 | 0.65 | 0.55 [0.48, 0.62] | 0.00 [0.30] | 1.0 | 0.711 |
| rule_residual@M1val | 10 | 0.65 | 0.55 | 0.30 | 0.45 | 1.00 | 0.30 | 1.00 | 0.30 | 0.65 | 0.58 [0.51, 0.65] | 0.00 [0.30] | 1.0 | 0.715 |
| rule_residual@M1val | 17 | 0.65 | 0.55 | 0.35 | 0.35 | 1.00 | 0.30 | 1.00 | 0.30 | 0.65 | 0.57 [0.50, 0.64] | 0.00 [0.30] | 1.0 | 0.718 |
| rule_residual@M1val | 30 | 0.75 | 0.50 | 0.40 | 0.45 | 1.00 | 0.45 | 1.00 | 0.30 | 0.75 | 0.62 [0.55, 0.69] | 0.00 [0.31] | 1.0 | 0.719 |
| rule_residual@M1val | 45 | 0.90 | 0.70 | 0.35 | 0.65 | 1.00 | 0.45 | 1.00 | 0.50 | 0.75 | 0.70 [0.63, 0.76] | 1.02 [1.73] | 1.0 | 0.737 |
| rule_residual@M1val | 60 | 0.85 | 0.80 | 0.60 | 0.60 | 1.00 | 0.60 | 1.00 | 0.60 | 0.65 | 0.74 [0.68, 0.80] | 4.70 [6.00] | 1.0 | 0.734 |
| rule_residual@M1val | 90 (extrapolation) | 0.80 | 0.90 | 0.60 | 0.75 | 1.00 | 0.65 | 1.00 | 0.65 | 0.70 | 0.78 [0.72, 0.84] | 8.89 [10.59] | 1.0 | 0.712 |
| rule_zscore@M1val | 5 | 0.75 | 0.55 | 0.30 | 0.30 | 1.00 | 0.30 | 1.00 | 0.25 | 0.45 | 0.54 [0.47, 0.62] | 0.00 [0.30] | 1.0 | 0.698 |
| rule_zscore@M1val | 10 | 0.60 | 0.50 | 0.15 | 0.05 | 1.00 | 0.30 | 1.00 | 0.20 | 0.50 | 0.48 [0.41, 0.55] | 0.00 [0.30] | 1.0 | 0.684 |
| rule_zscore@M1val | 17 | 0.45 | 0.30 | 0.10 | 0.30 | 1.00 | 0.30 | 1.00 | 0.30 | 0.40 | 0.46 [0.39, 0.53] | 0.00 [0.30] | 1.0 | 0.677 |
| rule_zscore@M1val | 30 | 0.35 | 0.30 | 0.00 | 0.00 | 1.00 | 0.30 | 1.00 | 0.15 | 0.40 | 0.39 [0.32, 0.46] | 0.31 [0.81] | 1.0 | 0.677 |
| rule_zscore@M1val | 45 | 0.35 | 0.30 | 0.05 | 0.00 | 1.00 | 0.30 | 1.00 | 0.05 | 0.45 | 0.39 [0.32, 0.46] | 0.10 [0.48] | 1.0 | 0.683 |
| rule_zscore@M1val | 60 | 0.30 | 0.30 | 0.10 | 0.00 | 1.00 | 0.30 | 1.00 | 0.05 | 0.40 | 0.38 [0.32, 0.46] | 0.10 [0.47] | 1.0 | 0.683 |
| rule_zscore@M1val | 90 (extrapolation) | 0.30 | 0.30 | 0.10 | 0.05 | 1.00 | 0.30 | 1.00 | 0.00 | 0.35 | 0.38 [0.31, 0.45] | 0.00 [0.30] | 1.0 | 0.685 |
| rule_cusum@M1val | 5 | 0.65 | 0.30 | 0.30 | 0.20 | 0.35 | 0.30 | 1.00 | 0.30 | 0.00 | 0.38 [0.31, 0.45] | 0.00 [0.30] | 7.0 | 0.683 |
| rule_cusum@M1val | 10 | 0.65 | 0.50 | 0.30 | 0.20 | 0.70 | 0.30 | 1.00 | 0.30 | 0.00 | 0.44 [0.37, 0.51] | 0.00 [0.30] | 4.5 | 0.701 |
| rule_cusum@M1val | 17 | 0.65 | 0.45 | 0.30 | 0.25 | 1.00 | 0.30 | 1.00 | 0.35 | 0.00 | 0.48 [0.41, 0.55] | 0.00 [0.30] | 3.0 | 0.697 |
| rule_cusum@M1val | 30 | 0.70 | 0.60 | 0.30 | 0.25 | 1.00 | 0.40 | 1.00 | 0.45 | 0.00 | 0.52 [0.45, 0.59] | 0.31 [0.81] | 2.5 | 0.743 |
| rule_cusum@M1val | 45 | 0.85 | 0.75 | 0.60 | 0.75 | 1.00 | 0.70 | 0.95 | 0.70 | 0.35 | 0.74 [0.67, 0.80] | 11.81 [13.77] | 6.0 | 0.731 |
| rule_cusum@M1val | 60 | 0.75 | 0.80 | 0.85 | 0.95 | 0.95 | 0.80 | 0.80 | 0.60 | 0.65 | 0.79 [0.73, 0.85] | 15.81 [18.04] | 4.5 | 0.721 |
| rule_cusum@M1val | 90 (extrapolation) | 0.60 | 0.45 | 0.40 | 0.90 | 0.35 | 0.60 | 0.65 | 0.35 | 0.45 | 0.53 [0.46, 0.60] | 23.60 [26.27] | 4.5 | 0.698 |

### 3.2 Standard test split (3-17 m/s, old constant-speed simulator, 250 flights, 11.3 h attack-free, scored once)

| detector | detection rate | FA/h [upper 95%] | TTD median s | ROC-AUC | sample recall |
|---|---|---|---|---|---|
| M0 (reproduction) | **0.790** | **0.00 [0.26]** | 1.0 | **0.936** | **0.630** |
| M0+ | 0.781 | 0.18 [0.56] | 1.0 | 0.932 | 0.618 |
| M1 | 0.776 | 0.00 [0.26] | 1.0 | 0.929 | 0.608 |
| residual rule @M0val | 0.700 | 0.53 [1.05] | 1.0 | 0.758 | 0.434 |
| CUSUM rule @M0val | 0.586 | 0.35 [0.81] | 2.5 | 0.732 | 0.447 |
| z-score rule @M0val | 0.476 | 0.09 [0.42] | 1.0 | 0.701 | 0.097 |

M0's sample recall (0.630) and ROC-AUC (0.936) are the same as the pipeline's own report for the same model, which cross-checks the evaluation code.

**Caveat for the summary table:** wherever FA/h is far above the budget, the detection rate and TTD in that row **are not meaningful**. For example, M0 at 45-90 m/s and the "@M0val" rules at 30 m/s and above alarm every 20-45 s on attack-free flight, so an alarm starts inside a 50-110 s attack window by chance.

## 4. What the numbers show (plain language)

### A. Gradient boosting vs simple rules

1. **At the speeds it was trained for, the model beats the rules overall.**
   - Standard test: 79% of attacked flights detected with no false alarms, against 70% for the best rule (residual threshold) with 0.5 false alarms per hour.
   - Its ROC-AUC is 0.94 on the standard test (0.88-0.92 on the held-out set at 5-17 m/s), against 0.70-0.76 for the rules.
2. **Where a simple rule matches or wins:**
   - At 17 m/s on the held-out set, the residual rule detects 77% against M0's 73%. That is within the confidence intervals, so it's a tie, not a win. The rule is ahead there on jump (1.00 vs 0.90), offset (0.80 vs 0.65) and slow drift (0.80 vs 0.75), at a slightly higher false-alarm rate (0.41 vs 0.20 per hour).
   - Freeze is caught 100% of the time at 5-17 m/s by every detector. Intermittent loss is too, except by CUSUM (35-70% at 5-10 m/s). The z-score rule catches both with almost no false alarms.
   - The z-score rule keeps few false alarms at every speed (at most 0.31 per hour, even at 90 m/s), but detects only 38-54% of attacks.
3. **Where the rules clearly lose:**
   - Noise bursts: the residual rule detects 30-50% at 5-17 m/s against 65-70% for M0.
   - CUSUM never detects velocity inconsistency at 5-17 m/s (0%), because it only looks at the position innovation.
4. **Time to detection is not what separates them.**
   - Instant attacks (jump, freeze, intermittent loss, velocity inconsistency) are caught by M0 and by the residual rule in the minimum 1 s at 5-17 m/s. CUSUM catches a jump in 1 s, but takes 2.5-5 s for freeze and intermittent loss.
   - Slow drifts take 70-86 s for every detector at 5-17 m/s.

### B. Speed

1. **The current detector does not work above its training speeds.** M0 keeps the false-alarm budget up to 17 m/s (0-0.3 per hour), then:

   | speed | false alarms per hour | attack-free time at Watch or above |
   |---|---|---|
   | 5-17 m/s | 0-0.3 | at most 1.7% |
   | 30 m/s | 10.8 | 17% |
   | 45 m/s | 82 | 40% |
   | 60 m/s | 129 | 56% |
   | 90 m/s | 161 | 75% |

   - Its apparently high detection rates at 45-90 m/s come from these constant false alarms.
   - Its threshold-free ROC-AUC falls from 0.92 at 5 m/s to 0.83 at 60 m/s.
2. **Retraining on a mix of speeds fixes the false alarms up to 60 m/s.**
   - M1 has 0.0-0.3 false alarms per hour at every speed from 5 to 60 m/s. The upper bounds are 0.30-0.78 per hour over about 10 h of attack-free flight per speed.
   - It spends 1.2-3.4% of attack-free time at Watch or above.
   - It detects 69-79% of attacked flights at every speed, and its AUC at 30-60 m/s is 0.87, against 0.83-0.85 for M0.
3. **More data alone does not fix it; the speed coverage does.** The control M0+ has the same extra flights at the old speeds, and it still alarms 27-168 times per hour at 30-90 m/s.
4. **Retraining does not help at low speed, and costs a little.**
   - At 5/10/17 m/s, M1 detects 79/74/70% against M0's 78/76/73%. On the standard test it detects 0.776 against 0.790, with AUC 0.929 against 0.936.
   - These differences are within the confidence intervals. But jump detection at 10 m/s drops from 1.00 to 0.85 (20 flights).
5. **Slow and stealthy attacks remain the weak spot for every detector at honest false-alarm rates.**
   - M1 detects drift on 40-65% of flights and consistent drift on 40-60%.
   - Slow drift at 60 m/s: 50%.
   - When slow drift is detected, it takes 65-85 s.
6. **90 m/s is outside what M1 learned.** At 90 m/s (extrapolation, synthetic) M1 has 1.97 false alarms per hour (upper bound 2.87), above the 1-per-hour budget. So M1 has not been shown to work above 60 m/s.
7. **Re-tuning a rule on mixed-speed data is not enough.**
   - The residual rule tuned on M1's validation data keeps the budget only up to 30 m/s; it has 1.0, 4.7 and 8.9 false alarms per hour at 45, 60 and 90 m/s.
   - It detects 55-78%.
   - M1 has fewer false alarms and a higher AUC at every speed.

### C. Time to threat level (models; first sample at or above the level, no persistence)

At 10 m/s:
- M1 reaches Watch on 92% of attacks, Suspected on 89% and Confirmed on 81%.
- The median is 0 s for instant attacks.
- For slow drift: Watch after 29.5 s, Suspected after 56 s, Confirmed after 71 s.
- M0 is similar: Watch 91%, Suspected 86%, Confirmed 80%.

Caveat: even on attack-free flight a single sample sometimes reaches Watch. At 5-17 m/s, 7-19% of attacks already had Watch showing in the 10 s before they started (M0 and M1 alike). For M0 at 30-90 m/s this rises to 62-99%, so its time-to-level numbers there are meaningless.

## 5. What this does not show

- **Synthetic only.** It is not PX4 SITL and not a real aircraft.
- **No holds or returns.** The flights here never stop. A live run later showed false alarms during exactly those manoeuvres: see section 8.
- **A simple simulator.** The kinematic simulator is a point mass with an acceleration limit. It has no PX4 controller, no climb or landing phases and no wind-speed dependence, and its GPS noise does not change with speed. Real behaviour at 30-60 m/s may differ.
- **Small samples per attack type.** 20 flights per attack type per speed gives wide intervals (for example 0.65 has a 95% interval of about 0.43-0.82). Differences of less than about 0.2 between detectors for one attack type and speed are not evidence of a difference.
- **M0 is a reproduction, not the deployed model.** The deployed model d9d7d3e7b267, trained with live clean flights, was not evaluated here.
- **M1 is not deployed.** Whether it should replace the live model needs a live SITL check at higher speeds first.
- **Two attack types are out of training.** Intermittent loss and consistent drift are not in any training set; their numbers show how each detector generalises, not tuned performance.

## 6. Run time on this Mac (MacBook Air M5)

| step | time |
|---|---|
| Whole run | about 3.2 minutes (`time`: 195 s wall, 556 s CPU) |
| Generate standard / extension / held-out sets | 18 s / 16 s / 25 s |
| Train M0 / M0+ / M1 | 26 s / 42 s / 46 s |
| Tune the rules | 7 s |
| Score | 15 s |

Disk: about 1.5 GB in `research_artifacts/detector_eval/` (git-ignored). The run is deterministic: two runs gave the same three model ids.

## 7. Reproduce

On this Mac, from `~/Trinetra_Mac/backend`:

```
../.venv/bin/python -m app.research.detector_eval                       # everything: data, M0 reproduction, M0+, M1, rules, scoring
../.venv/bin/python -m app.research.detector_eval --quick --work-dir /tmp/deval_quick --out /tmp/deval_quick/out   # smoke run, meaningless numbers
../.venv/bin/python -m app.research.detector_eval --report-only docs/detector_eval_results.json   # rebuild CSV and tables from the JSON
../.venv/bin/python -m pytest -q tests/test_detector_eval.py
```

**Against the Windows model d9d7d3e7b267** (after copying `model.joblib`, its matching `metrics.json` and the `dataset_v3/` folder from the Windows `backend/research_artifacts/` into `~/Trinetra_Mac/backend/research_artifacts/`):

```
cd ~/Trinetra_Mac/backend
../.venv/bin/python -m app.research.detector_eval --base-dataset research_artifacts/dataset_v3 --m0-artifact-dir research_artifacts --work-dir research_artifacts/detector_eval_d9d7 --out docs/detector_eval_results_d9d7d3e7b267
```

On Windows, from `D:\TRINETRA\backend`:

```
..\.venv\Scripts\python.exe -m app.research.detector_eval --base-dataset research_artifacts\dataset_v3 --m0-artifact-dir research_artifacts --work-dir research_artifacts\detector_eval_d9d7 --out docs\detector_eval_results_d9d7d3e7b267
```

What this rerun does:
- M0 becomes the deployed model, and its hash is checked against `metrics.json` before loading.
- M0+ and M1 are retrained on `dataset_v3` (which contains the live clean flights) plus the extensions.
- The "@M0val" rules are tuned on `dataset_v3`'s validation split.
- Existing files are copied to `<work-dir>/baseline_copies/` first, and nothing in `research_artifacts/` is written.
- The command refuses `--work-dir research_artifacts`.
- **Not tested:** whether `dataset_v3`'s column layout matches the extension's. If it doesn't, `combine_datasets` stops with a "column layout differs" error.

## 8. Limitation seen live: false alarms during Hold and Return to launch

Added 2026-12-12, from a live PX4 SITL run in the VM **with no GPS fault injected** (model: the M0 reproduction). This is a limitation of the current detector. **It has not been fixed.**

The operator held px4-1, then had it return to launch. The threat level shown, in seconds after the Hold command:

| Time after Hold | px4-1 level | What px4-1 was doing |
|---|---|---|
| +11 s | Watch | holding |
| +13 to +43 s | Suspected | holding, then returning (from about +22 s) |
| +44 to +112 s | **Confirmed** | returning |
| +113 to +126 s | Suspected | returning |
| +128 to +137 s | Watch | returning |

- The model's probability reached 0.97. The alarm came from the model: the cross-check scores stayed below its threshold throughout.
- px4-2 reached Watch (0.47) while it started its new route in the same run.
- While flying normally (including take-off and landing) in the same and two other unattacked runs, the model's probability never went above 0.28. One of those runs was held too, but recording stopped about 10 s after the Hold, before this alarm would have shown.
- **Likely cause, not verified:** the training flights move at a constant speed along their route and never stop, so hovering and returning are outside what the model has seen.
- **Scope:** seen in one run (one Hold, one Return), on the reproduction. The Windows model was not tested.
- **Effect:** a Hold or Return that the operator commanded can raise the level on a healthy aircraft and offer responses, including reallocation. A healthy aircraft at Suspected would also be left out as a taker.
- A fix would need training and validation flights that include holds and returns, then a new evaluation.
