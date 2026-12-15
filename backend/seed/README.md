# Sample data for a fresh install

`trinetra_seed.json` holds saved missions and Attack Lab data, so that a freshly cloned repository has something to show.

## When it is loaded

Only by first-time setup (`POST /api/auth/first-run-setup`), and only if the mission and Attack Lab tables are empty.
It is never loaded at ordinary startup or into a database that already has data. If loading fails, the General account is still created and the seed part is rolled back.

## Contents

| Table | Rows |
| --- | --- |
| scenarios | 8 |
| scenario_versions | 9 |
| scenario_version_intent | 9 |
| scenario_approval_requests | 0 |
| mission_deployments | 1 |
| mission_executions | 38 |
| mission_execution_events | 747 |
| attack_experiments | 32 |
| experiment_results | 12 |
| operator_state | 40 |
| research_decisions | 5 |
| flight_track_samples | 534 |

Not included: user accounts, sessions and the audit log.

References to a user are stored as `@GENERAL_ID@`, `@GENERAL_NAME@` and `@GENERAL_USERNAME@` and are filled in with the new General account at load time.
All other ids, timestamps and scenario version hashes (SHA-256) are as they were.

The data comes from software simulation only. It is not evidence of real flight.

## Changing it

Never put accounts, password hashes, tokens, email addresses or keys in this file.
