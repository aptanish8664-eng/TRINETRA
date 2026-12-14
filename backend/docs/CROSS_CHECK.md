# Cooperative cross-check (fleet-level detection signal)

**Status:** implemented and unit-tested; evaluated offline on synthetic flights; flown live in the VM with **no GPS fault injected**. Software-only research simulator. None of the numbers here is real flight or real spoofing evidence.

## What it does

For every aircraft with a usable reported position, each tick:

1. Take the distance to each other aircraft as a ranging radio would measure it.
2. Compare it with the distance between the two aircraft's **reported** GPS positions.
3. Scale the difference by the expected noise. The aircraft's score is the lower median over its peers, and it has to persist for 3 s.
4. A score at `Z_WATCH` (0.9) maps to probability 0.30 (Watch); twice that maps to 0.60 (Suspected).

The reason is shown in words, for example *"distance to px4-2 differs by 38 m from its GPS-implied value"*.

## What is simulated

- **The ranging is simulated.** TRINETRA has no ranging radio. Distances come from Gazebo's true poses with 1 m Gaussian noise, 2 % dropouts and a 2 km range.
- **The detector never sees an aircraft's own true position.** Truth is used in one place only (`SimulatedRanging.measure`), and only per-pair distances leave it.
- The reported position is the monitor's software copy of the GPS stream, the same input the model gets.
- A parked aircraft with a GPS fix takes part as a non-moving reference.

## How it changes the threat level

**By default it does not.** The default is evidence-only: the finding is shown with its reason, and the level is the model's alone. The rule for this work was to fall back to evidence-only if fusing raised false alarms in the offline evaluation, and it did.

With `TRINETRA_CROSS_CHECK=on` it is fused as follows:

| Situation | Effect |
|---|---|
| Any | The model's probability is never lowered. |
| Cross-check alone | At most Suspected (0.84). Confirmed needs the model at Watch or above. |
| Only two usable aircraft | It cannot say which one is wrong, so it is capped at Watch (0.59). |
| Fewer than two usable aircraft, pose older than 1 s, or no link | Inactive, with the reason shown. |

It commands nothing. Switch: `TRINETRA_CROSS_CHECK` = `evidence` (default), `on` (fused) or `off`.

**It needs a detector model.** Without one there is no assessment, so no threat level, even though the cross-check values are still computed. On this Mac no model loads by default; point `TRINETRA_THREAT_MODEL_DIR` at one.

## Offline results (synthetic)

Model: **reproduction of the current detector (M0)**. Full tables: [cross_check_results_tables.md](cross_check_results_tables.md). Regenerate with `python -m app.research.cross_check_eval`.

Test split, ranging noise 1 m, 848 flights with a fault:

| | Model alone | Model + cross-check |
|---|---|---|
| Detected at Watch | 76 % | 76 % |
| Detected at Suspected | 79 % | 79 % |
| Detected at Confirmed | 76 % | 76 % |
| False Watch alarms per hour (fault-free flights) | 18.96 | 19.18 |
| Unaffected aircraft flagged at Watch (of 528) | 339 | 394 |

Median time to detection did not change overall (2.5 s at Watch, 2.0 s at Suspected). The one clear gain: a slow drift reached Suspected in 42 s instead of 51 s.

By ranging noise (all fleets, same 848 flights):

| Ranging noise | Cross-check alone, Watch / Suspected | Model + cross-check, Watch / Suspected / Confirmed | False Watch per hour: cross-check alone / fused |
|---|---|---|---|
| model only | - | 75.5 % / 78.9 % / 75.9 % | - / 18.96 |
| 0.3 m | 35.3 % / 20.3 % | 76.2 % / 79.0 % / 75.9 % | 0.21 / 19.18 |
| 1 m | 33.7 % / 19.8 % | 75.9 % / 79.0 % / 75.9 % | 0.21 / 19.18 |
| 3 m | 29.0 % / 16.7 % | 75.6 % / 78.9 % / 75.9 % | 0.32 / 19.23 |

The cross-check alone never reaches Confirmed (by design).

- **The cross-check adds very little on top of the model** in this evaluation. It is mainly a second, independent and explainable piece of evidence.
- **It makes one thing worse:** more unaffected aircraft reach Watch, mostly in two-aircraft fleets.
- **This is why the default is evidence-only:** fusing added 0.45 false Watch alarms per hour on the validation split (17.1 to 17.55) and 0.22 on the test split, for almost no gain in detection.
- The model's own false-alarm rate on multi-aircraft flights is high (about 19 Watch per hour). That is a weakness of the current model that the cross-check does not fix.

## What it cannot see

- **A change that is the same on every aircraft** leaves all distances unchanged. Cross-check detection was 0 % (1 % at 3 m noise). The model alone still reached Watch on 72-74 % of those flights.
- Some coordinated position errors that keep inter-aircraft distances unchanged are also invisible to it, especially in small fleets.
- Its value depends on ranging quality: alone, it detects 34 % at 1 m noise and 29 % at 3 m.

## Live runs in the VM (2026-12-12)

Three aircraft (primary, decoy, standby on the ground), PX4 SITL and Gazebo, M0 reproduction. **No fault was injected, so these runs measure false alarms only.** They were flown with fusion `on`, before the default changed to evidence-only; evidence-only has not been flown.

| Flight | Recorded | Polls | Level on screen | Aircraft-polls with cross-check score above 0.9 |
|---|---|---|---|---|
| 1, full mission | 9 min | 344 | Clear 343, Watch 1 | 2 of 975 (max 1.09) |
| 2, stopped by a bug in the test script about 10 s after a Hold | 3 min | 115 | Clear 115 | 0 of 290 (max 0.51) |
| 3, Hold, then reallocation | 11 min | 423 | Clear 341, Watch 9, Suspected 29, Confirmed 44 | 1 of 1198 (max 1.03) |

- Simulated distance against GPS-implied distance differed by a median 0.7-0.8 m and about 3 m at the 99th percentile. The largest was 10.4 m (flight 3); it did not last long enough to count.
- **The cross-check caused two brief Watch polls** (one in flight 1, one in flight 3). Each had cleared by the next poll. With the current default they would not have changed the level.
- All the Suspected and Confirmed time in flight 3 came from the model, during a Hold and Return to launch, not from the cross-check. See [DETECTOR_EVAL.md](DETECTOR_EVAL.md) section 8.
- The cross-check is inactive or warming up for about the first half minute of a flight.

**Not tested live:** detection of any GPS fault, more than three aircraft, loss of one aircraft's ranging.
