# Task reallocation (proposal, then operator approval)

**Status:** implemented and unit-tested; compared offline with hand-over on synthetic cases; see "Live run" for what was flown in the VM. Software-only research simulator (PX4 SITL).

## What it does

When an aircraft is Suspected or Confirmed, or in hold or returning, TRINETRA can **propose** sharing its remaining waypoints among healthy aircraft. The proposal shows a map preview, which aircraft takes which waypoints, and the extra distance and time.

**Nothing is sent to any aircraft until an operator approves it.** Approval needs the proposal's fingerprint and a confirmation. If the situation changed since the proposal was shown, nothing happens and the new proposal is returned.

## Rules

1. Tasks are the lost aircraft's remaining waypoints, without take-off and landing. A payload release point is never reassigned.
2. Takers are ready aircraft only: standby first, then primary or decoy aircraft whose plan allows reassignment; nearest first; at most 3. An aircraft at Suspected or above is excluded, with the reason shown.
3. The waypoints are cut into up to 3 consecutive runs. Each goes to the taker for which it adds the least distance.
4. Takers keep their own waypoints and landing. Inserted waypoints are flown at the taker's own altitude and speed.
5. A run is not given to a taker if the new route would exceed the mission item limit, the planning distance, or its **endurance estimate** (battery % x planning endurance; not a battery model).
6. Spacing is checked statically (30 m horizontally, 5 m vertically). **It is a warning only, not collision avoidance.**

## After approval

A background job with visible steps (the hand-over job): checks, release and start each taker, command the lost aircraft (hold, return to launch, land, or leave as it is), update roles, confirm the lost aircraft is safe. If a taker fails to start, the job stops and the lost aircraft is not commanded.

The approved plan version is never changed: each taker gets a runtime copy of its route. Approval, refusal and result are audit-logged.

## Interface

- `GET /api/mission-control/aircraft/{id}/reallocation-proposal?deployment_id=` (read-only)
- `POST /api/mission-control/aircraft/{id}/reallocation` (execute permission and CSRF)
- `TRINETRA_REALLOCATION` = `on` (default) or `off`
- UI: the offer in the threat panel, then a dialog with the preview and **APPROVE AND REALLOCATE**

## When it helps, and when it does not

Synthetic comparison (400 random cases per row; straight legs, 8 m/s, no wind or battery model). Full table: [reallocation_results_tables.md](reallocation_results_tables.md).

| Situation | Result compared with a hand-over to one standby |
|---|---|
| Other aircraft all on standby | Same coverage (100 %), about the same completion time. Little reason to prefer either. |
| One standby, the rest flying their own routes | **Reallocation is usually worse on time:** slower in 73-79 % of cases (median 138-153 s against 96-100 s) and it delays the takers' own work by a median 52-84 s. It adds less extra distance. |
| No standby | Hand-over is impossible (about 41 % of the lost waypoints get flown by nobody else); reallocation covers 100 %. |

## Live run in the VM (2026-12-12)

One run: px4-1 (primary) was held at waypoint 2; px4-2 (decoy) was flying its own parallel route and px4-3 (standby) was on the ground. A script acting as the operator approved one proposal. No GPS fault was injected.

- **Before approval nothing changed:** same runs, no job, stored plans identical (observed for about 6 s).
- **Proposal:** px4-2 takes waypoints 3-6, +80 m. px4-3 was considered and given nothing, because it would have had to fly there from the ground.
- **Job:** completed. px4-2 was flying the merged route 6 s after approval. px4-1 returned, landed and disarmed 199 s after the command.
- **Plan:** the approved plan rows were unchanged afterwards.

| | Without reallocation | With reallocation |
|---|---|---|
| px4-1's remaining waypoints flown | 0 of 4 (by construction: px4-1 returned) | 4 of 4 |
| Distance px4-2 flew | 1737 m (flight 1) | 1744 m: +7 m measured, +80 m proposed |
| Time px4-2 was on its mission | 535 s (flight 1) | 646 s: **+111 s measured, +7 s proposed** |

The "without" column for px4-2 comes from a separate flight of the same mission, one run each, so treat the differences as indicative.

- **Closest pass to the four reassigned waypoints:** 2.2 m, 2.6 m, 15.9 m, 16.0 m. px4-1 passed its own waypoints at 6-9 m, so two of these were wider than usual. PX4 appears to cut the short leg where the inserted block starts; not verified.
- **The time figures in the proposal are cruise-only and badly optimistic.** It estimated 120 s for the longest new route; flying it took about 420 s. Climb, braking at turns and landing are not modelled. The screen now says so.
- **No aircraft is listed as primary afterwards:** px4-1 became standby and px4-2 stayed a decoy while flying the primary's waypoints.

**Not flown live:** a hand-over for comparison, more than one taker, a standby taker, a taker that fails to start, the "land" and "leave it" choices.

## Limitations

- The planner is a simple greedy rule, not an optimiser.
- Endurance is an estimate; routes of a few kilometres never reach the limit, so only unit tests exercise it.
- Spacing warnings are static and do not account for timing.
- Route times, "extra time" and the endurance rule all use straight flight at cruise speed, so they are optimistic (see the live run).
- A decoy that takes over a primary's waypoints keeps the role "decoy". Whether it should become primary has not been decided.
- The detector can false-alarm during a Hold or Return ([DETECTOR_EVAL.md](DETECTOR_EVAL.md) section 8), which can trigger the offer or exclude a healthy taker.
