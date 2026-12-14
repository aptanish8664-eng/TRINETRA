/**
 * Attack Lab and threat-assessment types plus the small amount of text the UI and the assistant need offline.
 * Numeric ranges (magnitude, duration, start, seed, handover battery) are NOT defined here: they are fetched from
 * GET /api/attack-lab/limits so the backend stays the single authority. `backend/tests/test_attack_lab.py` checks
 * that the ids, labels and text below match what the backend serves.
 */
export const ATTACK_LAB_NAME = 'Attack Lab'
export const NOT_EXECUTED_NOTE = 'This defines a simulated, software-only attack. It changes only the software copy of the GPS data that the monitor reads, and only while Implement is switched on and a flight of this exact version is flying; nothing is sent to PX4 or Gazebo.'
export const GROUND_TRUTH_NOTE = 'Ground truth (which samples are attacked, the attack schedule and any labels) is never an input to the detector or the threat engine and is never shown in Mission Control or Scenario Lab. It is revealed only in an evaluation summary after an offline replay ends.'
export const HIDDEN_SCHEDULE_NOTE = 'Operators will not see this schedule while the experiment runs. It is shown only in the evaluation after the run ends.'
export const SOFTWARE_ONLY_NOTE = 'This is a software simulation. It changes only the simulated GPS data the monitor reads; it does not affect the aircraft.'
export const RESPONSE_NOTE = "Presets and experiments define the attack only. An attack never changes an aircraft's role: isolation and handover are the operator's decisions in the Threat Monitor."
export const HANDOVER_BATTERY_NOTE = 'Used later, when the operator considers a handover: an aircraft below this battery level is not offered. It never triggers a handover.'
export const HANDOVER_BATTERY_LABEL = 'Handover eligibility: minimum battery (%)'
export const RUN_AFTER_DEPLOY_NOTE = 'This version is not deployed. You can define the experiment now and run it after the version is deployed.'

export type AttackType = 'offset' | 'jump' | 'drift' | 'freeze' | 'noise' | 'velocity_inconsistency'
export const ATTACK_TYPE_SPECS: { value: AttackType; label: string; summary: string; unit: string; usesDirection: boolean }[] = [
  { value: 'offset', label: 'Position offset', summary: 'The reported position is moved a fixed distance to one side and held there (it slides over in about 3 seconds).', unit: 'm', usesDirection: true },
  { value: 'jump', label: 'Position jump', summary: 'The reported position leaps a fixed distance in one step, usually for a short time.', unit: 'm', usesDirection: true },
  { value: 'drift', label: 'Gradual drift', summary: 'The reported position creeps away at a steady rate, so the error grows slowly.', unit: 'm/s', usesDirection: true },
  { value: 'freeze', label: 'Position freeze', summary: 'The reported position stops updating while the aircraft keeps moving.', unit: '', usesDirection: false },
  { value: 'noise', label: 'Noise burst', summary: 'Random scatter is added to the reported position; it does not pull in one direction.', unit: 'm', usesDirection: false },
  { value: 'velocity_inconsistency', label: 'Velocity inconsistency', summary: 'The reported velocity disagrees with how the aircraft is really moving, by a fixed bias.', unit: 'm/s', usesDirection: true },
]

/** What each experiment field means, in plain words (mirrors `FIELD_HELP` in backend/app/research/attacks.py). */
export const ATTACK_FIELD_HELP = {
  start: 'Seconds of flight time, counted from when the aircraft arms, when the attack begins (a few seconds of take-off come first).',
  duration: 'How long the attack lasts, in seconds. It must end before the route does.',
  magnitude: 'How strong the attack is: a distance in metres, a rate in m/s, or a noise level, depending on the type.',
  direction: 'Compass direction the reported position is pushed (0 = north, 90 = east). Leave it blank for a random direction fixed by the seed.',
  seed: 'A number that fixes every random choice, so the same seed repeats the experiment exactly.',
} as const

/** Presets describe the ATTACK only. `minAircraft` is how many aircraft the attack itself needs. */
export type PresetId = 'baseline' | 'slow_drift' | 'rapid_jump' | 'strong_offset' | 'noise_burst' | 'paired_drift'
export interface PresetSpec { id: PresetId; label: string; does: string; useful: string; summary: string; minAircraft: number; needs: string }
const preset = (id: PresetId, label: string, does: string, useful: string, minAircraft = 1, needs = ''): PresetSpec =>
  ({ id, label, does, useful, summary: `${does} ${useful}`, minAircraft, needs })
export const PRESET_SPECS: PresetSpec[] = [
  preset('baseline', 'Baseline (no attack)', 'No attack: the GPS data is left untouched.', 'Shows how quiet the monitor stays and how many false alarms it raises.'),
  preset('slow_drift', 'Slow drift', "The primary aircraft's reported position creeps away at 0.5 m/s for 40% of the route.", 'The hardest attack to notice: measures how long a gradual error stays hidden.'),
  preset('rapid_jump', 'Rapid jump', "The primary aircraft's reported position leaps 150 m for 10 seconds.", 'The easiest attack to notice: measures the fastest detection time.'),
  preset('strong_offset', 'Strong offset', "The primary aircraft's reported position is held 150 m away for 60% of the route.", 'A sustained, obvious error: measures detection and how the options offered to the operator hold up.'),
  preset('noise_burst', 'Noise burst', "15 m of random scatter is added to the primary aircraft's reported position for 30% of the route.", 'Checks that jitter is told apart from a real displacement.'),
  preset('paired_drift', 'Drift on two aircraft', 'The same 0.5 m/s drift is applied to the primary and to a second aircraft at the same time.', 'The monitor compares aircraft with each other: measures detection when the comparison aircraft is attacked too.', 2, 'It attacks two aircraft at once, so the plan needs a second aircraft.'),
]
/** Presets offered for a plan with `aircraftCount` aircraft, and the ones kept out of the list with the reason. */
export function presetsForPlan(aircraftCount: number): { offered: PresetSpec[]; hidden: PresetSpec[] } {
  return { offered: PRESET_SPECS.filter(item => aircraftCount >= item.minAircraft), hidden: PRESET_SPECS.filter(item => aircraftCount < item.minAircraft) }
}

/** What an experiment measures (shown as a short summary; the stored `measurements` flags all default to on). */
export const MEASUREMENT_SPECS: { key: keyof ExperimentConfig['measurements']; label: string; help: string }[] = [
  { key: 'detection_latency', label: 'Detection latency', help: 'Seconds from the scheduled start of the attack to the first Medium-or-higher assessment, measured in the live run record.' },
  { key: 'false_alarms', label: 'False alarms', help: 'Episodes of a Medium-or-higher assessment while no attack is active, counted in the live run record.' },
  { key: 'position_error', label: 'Position error', help: 'Not measured in live run records (only in an offline replay).' },
  { key: 'mission_completion', label: 'Mission completion', help: 'Not measured: a live run record shows how the flight ended, not a completion percentage.' },
  { key: 'handover_time', label: 'Handover time', help: 'Not measured: operator responses are listed with their times, but no handover time is computed.' },
]

export interface AttackLimits {
  name: string
  types: { type: AttackType; label: string; summary: string; uses_direction: boolean; magnitude: { label: string; unit: string; min: number; max: number; default: number } }[]
  duration_s: { min: number; max: number }
  start_s: { min: number; max: number }
  seed: { min: number; max: number }
  max_attacks: number
  handover: { min_battery_pct: number; roles: string[]; label?: string; note?: string }
  response?: { policy: 'operator_decides'; note: string }
  field_help?: Record<string, string>
  notes?: { hidden_schedule: string; software_only: string }
  presets: { id: PresetId; label: string; summary: string; does?: string; useful?: string; min_aircraft?: number }[]
  executes: boolean
}

/** Mission picker rows from GET /api/attack-lab/missions: saved schema-2 scenarios and their versions. */
export interface PickerAircraft { uav_id: string; role: string | null; reassignable: boolean; duration_s: number | null; route_end_s?: number | null }
export interface PickerVersion {
  id: string; version_number: number; config_hash: string; created_at: string
  latest: boolean; superseded: boolean; deployed: boolean; deployed_at: string | null; in_mission_control: boolean
  aircraft: PickerAircraft[]; estimated_duration_s: number | null; area_summary: string; objectives: string[]
  presets: { presets: { id: PresetId }[]; hidden: { id: PresetId; label: string; reason: string }[] }
}
export interface PickerMission { scenario_id: string; title: string; versions: PickerVersion[] }

export interface ExperimentAttack {
  target_aircraft: string
  type: AttackType
  start_s: number
  duration_s: number
  magnitude: number
  direction_deg: number | null
}
export interface ExperimentConfig {
  attacks: ExperimentAttack[]
  /** Always `operator_decides`: kept only because stored experiments carry the field. Nothing scripts a response. */
  response_policy: 'operator_decides'
  /** Eligibility settings for the operator's later handover choice; they never trigger a handover. */
  handover: { min_battery_pct: number; candidate_roles: ('standby' | 'decoy')[] }
  measurements: { detection_latency: boolean; false_alarms: boolean; position_error: boolean; mission_completion: boolean; handover_time: boolean }
  allow_overlap: boolean
}
export interface ExperimentInput {
  name: string
  scenario_id: string
  scenario_version_id: string
  preset_id: PresetId | null
  seed: number
  config: ExperimentConfig
  status: 'draft' | 'ready' | 'implemented'
}
export interface Experiment extends ExperimentInput {
  /** What is happening now: ready, armed (waiting for a flight or its start), running, completed. */
  run?: { state: 'ready' | 'armed' | 'running' | 'completed'; remaining_s?: number; starts_in_s?: number | null; in_flight?: boolean }
  /** The backend's plain answer to Implement or Re-arm. */
  message?: string

  id: string
  owner_user_id: string
  config_hash: string
  superseded: boolean
  executed: false
  note: string
  created_at: string
  updated_at: string
  /** Result storage rules, computed by the backend. */
  latest_version_id?: string | null
  result_count?: number
  has_results?: boolean
  edit_mode?: 'in_place' | 'copy'
  delete_keeps_results?: boolean
  /** True while the Implement switch is on: the experiment runs automatically in flights of its exact version. */
  implemented?: boolean
  implement_note?: string
}

export interface Reconfiguration {
  id: string; kind: 'handover' | 'switch_primary'; previous_primary: string; new_primary: string; started_at: string; finished_at: string | null
  status: 'verifying' | 'completed' | 'degraded' | 'failed'; notes: string[]
  checks: Record<'new_primary_flying' | 'previous_aircraft_safe' | 'mission_progressing', { ok: boolean; detail: string } | null>
}

/** What Mission Control may know about experiments: a count, never the schedule. */
export interface LiveExperimentStatus { armed: number; run_active: boolean; experiments_in_run: number; note: string }

export interface RunAttack {
  target_aircraft: string; type: string; start_s: number; duration_s: number; magnitude: number; direction_deg: number | null
  reached: boolean; fully_run: boolean; outcome: 'detected' | 'missed' | 'not_reached' | 'unclear'
  first_reaction_s: number | null; first_reaction_tier: string | null; latency_s: number | null
  first_alert_s: number | null; first_alert_latency_s: number | null; peak_score: number | null; peak_tier: string | null
}
export interface RunTimelinePoint { t: number; score: number; tier: string; attacked: boolean }
export interface RunOperatorResponse { at: string; after_run_start_s: number; aircraft_id: string; action: string; tier: string | null; threat_score: number | null; by: string }
export interface LiveRunRecord {
  kind: 'live_run'; execution_id: string; started_at: string; ended_at: string; run_seconds: number; end_reason: string
  reconfigurations?: Reconfiguration[]
  attacks: RunAttack[]; false_alarms: number; outcome: 'detected' | 'missed' | 'not_reached' | 'no_attack' | 'unclear'
  operator_responses: RunOperatorResponse[]; timeline: Record<string, RunTimelinePoint[]>; caveats: string[]; assessments_recorded: number
}
export interface StoredResult {
  id: string; experiment_id: string; experiment_name: string; scenario_version_id: string; created_at: string
  from_deleted_experiment: boolean; result: LiveRunRecord | Record<string, unknown>
}
export interface ExperimentIssue { code: string; message: string; field?: string | null }

export const DEFAULT_CONFIG: ExperimentConfig = {
  attacks: [], response_policy: 'operator_decides',
  handover: { min_battery_pct: 40, candidate_roles: ['standby', 'decoy'] },
  measurements: { detection_latency: true, false_alarms: true, position_error: true, mission_completion: true, handover_time: true },
  allow_overlap: false,
}

// --- threat assessment ---------------------------------------------------------------------------------------

export type Tier = 'Low' | 'Medium' | 'High' | 'Critical'
export const TIERS: Tier[] = ['Low', 'Medium', 'High', 'Critical']
export type ActionId = 'continue_monitor' | 'increase_monitoring' | 'dead_reckoning_fallback' | 'isolate_aircraft' | 'handover_to_standby' | 'return_to_launch'
/** One real single-aircraft response (simulator only) with the exact reason when it is disabled. */
export interface ResponseOption { action: string; label: string; meaning: string; enabled: boolean; reason: string | null; runs_in_ui?: boolean; multi_aircraft?: boolean
  candidates?: Array<{ aircraft_id: string; role: string | null; battery_pct: number | null; eligible: boolean; reason: string | null }> }
export interface ResponseOptions { aircraft_id: string; options: ResponseOption[]; simulation_only: boolean; note: string }
export interface ThreatResponseResult {
  aircraft_id: string; action: string; outcome: 'executed' | 'acknowledged'; executed: boolean; message: string
  tier: Tier | null; threat_score: number | null; evidence: string[]; simulation_only: boolean; decision?: DecisionRecord
}
export interface ActionRow { action: ActionId; label: string; reason: string; tradeoff: string; eligible: boolean; rank: number; rank_score: number }
export interface HandoverCandidate {
  aircraft_id: string
  /** null = unavailable. Live telemetry has no source for the distance to the task or the workload, and may lack a battery or role. */
  role: string | null; battery_pct: number | null; distance_to_task_m: number | null; workload: number | null
  eligible: boolean; ineligible_reason: string | null; score: number
  battery_known?: boolean; distance_known?: boolean; workload_known?: boolean; role_known?: boolean
}
export interface EvidenceItem { feature: string; value: number; reference: number; unit: string; times_normal: number; text: string }
export interface Assessment {
  aircraft_id: string
  anomaly_confidence: number
  /** The probability the levels use: the model fused with the cooperative cross-check. Absent on older backends and in replays. */
  monitor_probability?: number | null; model_probability?: number; probability_source?: 'model' | 'cross_check'; cross_check?: CrossCheckBlock | null
  severity: number
  mission_impact: number
  threat_score: number
  tier: Tier
  threat_score_is_probability: false
  evidence: EvidenceItem[]
  actions: ActionRow[]
  handover_candidates: HandoverCandidate[]
  t: number
  model_id: string
  held?: boolean
  hold_s?: number
  /** Live assessments only. */
  source?: 'live_telemetry'
  computed_at?: string
  px4_time_s?: number
  flight_time_s?: number
}
export interface DecisionRecord {
  id: string; username: string; aircraft_id: string; action: ActionId | string; handover_candidate: string | null
  source: 'live_telemetry' | 'offline_replay'; source_name: string | null; tier: Tier | null; threat_score: number | null; created_at: string; executed: boolean
}
export interface ReplayAircraft {
  aircraft_id: string; role: 'primary' | 'standby' | 'decoy' | null; reassignable: boolean
  t: number[]; gps_position: number[][]; gps_velocity: number[][]; imu_velocity: number[][]; battery_pct: number[]
}
export interface Replay {
  replay_id: string; experiment_name: string; experiment_id: string; hz: number; duration_s: number
  aircraft: ReplayAircraft[]; min_battery_pct: number; candidate_roles: string[]; source: 'offline_replay'
}
export interface ReplayEvaluation {
  experiment_name: string
  attacks: ExperimentAttack[]
  aircraft: {
    aircraft_id: string; role: string; attacked: boolean; attack_start_s: number | null; detection_latency_s: number | null; detected: boolean | null
    false_alarms: number; false_alarms_per_hour: number; max_gps_position_error_m: number; mean_gps_position_error_m: number; max_tier: Tier
    mission_completion_pct: number | null; handover_time_s: number | null
  }[]
  not_measured: Record<string, string>
}
/** The handover battery rule. The backend enforces it when a decision is recorded; the UI only shows it. */
export interface HandoverRule { min_battery_pct: number; enforced_by: 'server'; message: string }
export interface MissingInput { input: string; title: string; meaning: string; detail: string; required: boolean }
/** landed: disarmed after an assessed flight (last assessment with its age). link_lost: the link dropped in flight. offline: nothing to show. */
export type LiveState = 'idle' | 'warming_up' | 'live' | 'inputs_missing' | 'link_lost' | 'landed' | 'offline' | 'model_unavailable'
export interface LiveDataQuality {
  clock: string; sample_hz: number; gps_delay_s: number; velocity: string; window_samples: number; window_seconds: number
  velocity_reference: string; velocity_reference_note: string; flags: string[]
  estimator: { velocity_test_ratio: number | null; horizontal_position_test_ratio: number | null; horizontal_position_accuracy_m: number | null; flags: number } | null
  vibration: { vibration_m_s2: (number | null)[]; accelerometer_clipping: number[] } | null
}
/** The cooperative cross-check of one aircraft: SIMULATED inter-aircraft ranging against the distances implied by the reported GPS. */
export interface CrossCheckPair { peer: string; measured_m: number; gps_implied_m: number; difference_m: number; z: number }
export interface CrossCheckBlock {
  state: 'active' | 'warming_up' | 'inactive' | 'no_ranging'; mode: 'on' | 'evidence' | 'off'; simulated_ranging: true; note: string
  fleet_size: number; attributable?: boolean; score: number | null; probability: number | null; reason: string | null; inactive_reason?: string
  pairs: CrossCheckPair[]; cap?: 'two_aircraft' | 'model_below_watch' | null; capped?: boolean
}
export interface LiveAircraft {
  cross_check?: CrossCheckBlock | null
  aircraft_id: string; armed: boolean; role: string; role_source: 'deployed_plan' | 'assumed_primary'; state: LiveState
  link: { status: 'connected' | 'stale' | 'disconnected'; telemetry_age_s: number | null; heartbeat_age_s: number | null }
  flight_mode: string | null; rates_hz: Record<string, number | null>; missing_inputs: MissingInput[]
  assessment: Assessment | null; assessment_age_s: number | null; landed_age_s?: number | null; battery_pct?: number | null
  warming_up: { seconds_collected: number; seconds_needed: number } | null; data_quality: LiveDataQuality | null
}
/** GET /api/research/live: computed on the backend from its own telemetry buffer (the request has no body). */
export interface LiveThreat {
  source: 'live_telemetry'; generated_at: string; model_available: boolean; flight_running: boolean; update_interval_s: number
  handover_rule: HandoverRule; aircraft: LiveAircraft[]; input_help?: MissingInput[]; unavailable_reason?: string
}

export interface ModelInfo {
  available: boolean
  reason?: string
  model_id?: string
  tiers?: { medium: number; high: number; critical: number }
  formula: string
  test_metrics?: Record<string, number | null>
  limits?: string[]
  live_residual_inputs_available?: boolean
  handover_rule?: HandoverRule
  min_battery_pct_default?: number
  sample_hz?: number
}

/** Tier colours are paired with the tier name everywhere; colour is never the only signal. */
export const TIER_COLORS: Record<Tier, string> = { Low: '#56e3b1', Medium: '#f5b94c', High: '#ff9d5c', Critical: '#ff4d5a' }

/**
 * Threat Monitor help, shared by the assistant and the docs. The input names and meanings mirror `INPUT_LABELS` / `INPUT_MEANINGS` in
 * backend/app/research/live_inputs.py (the backend also serves them in GET /api/research/live as `input_help`; a backend test checks they match).
 */
export const THREAT_MONITOR_INPUTS: { input: string; title: string; required: boolean; meaning: string }[] = [
  { input: 'gps_position', title: 'GPS position (GPS_RAW_INT)', required: true, meaning: 'No fresh GPS fix is arriving, so there is no position to check. No score is shown.' },
  { input: 'gps_velocity', title: 'GPS speed and course (GPS_RAW_INT vel/cog)', required: true, meaning: 'The receiver is not reporting speed or course, so GPS velocity cannot be compared with the estimator. No score is shown.' },
  { input: 'estimator_velocity', title: 'Estimator velocity (LOCAL_POSITION_NED)', required: true, meaning: "PX4's velocity estimate is not arriving, so GPS cannot be compared with an inertial reference. No score is shown." },
  { input: 'imu', title: 'IMU (HIGHRES_IMU)', required: false, meaning: 'Raw IMU samples are not arriving. The score is still computed, but IMU data quality cannot be reported.' },
  { input: 'estimator_status', title: 'Estimator status (ESTIMATOR_STATUS)', required: false, meaning: "PX4's estimator health report is not arriving. The score is still computed, without the estimator's own test ratios." },
  { input: 'vibration', title: 'Vibration (VIBRATION)', required: false, meaning: "PX4's vibration report is not arriving. The score is still computed, without the vibration check." },
  { input: 'battery', title: 'Battery (SYS_STATUS / BATTERY_STATUS)', required: false, meaning: 'No battery reading. The score is still computed; mission impact assumes a full battery.' },
]
export const THREAT_MONITOR_STATES: { state: string; text: string }[] = [
  { state: 'Waiting for a flight', text: 'No aircraft is armed. The monitor is one slim line (with a link to the last offline replay, if there is one) and shows no score.' },
  { state: 'Collecting data', text: 'An aircraft is flying but the first 10 seconds of aligned data are still being collected.' },
  { state: 'Live', text: 'The backend scores each flying aircraft about once a second from PX4 telemetry: threat score (0-100, not a probability), tier (Low, Medium, High, Critical), spoofing confidence, severity, mission impact and the signals that contributed. With no attack the tier stays Low.' },
  { state: 'Input missing (amber)', text: 'A required input has stopped arriving. The monitor names it and shows no score rather than guessing.' },
  { state: 'Link lost', text: 'No telemetry from the aircraft. It is marked STALE with the age of the last assessment, and that number is not updated.' },
]
export const THREAT_MONITOR_START_STEPS = 'To get a live assessment: save a mission in Scenario Lab, deploy it to Mission Control, make sure the simulated fleet is verified, then press START IN SIMULATION in Mission Control. The Threat Monitor switches from "Waiting for a flight" to collecting data (about 10 s) and then to live scores. Attack Lab experiments are not run yet, so no attack is applied to a live flight.'

/** An attack that is on right now (GET /api/attack-lab/active): used for the "Reported GPS" marker and the mission screen. */
export interface ActiveAttack {
  aircraft_id: string; type: string; label: string; experiment_id: string
  offset_east_m: number; offset_north_m: number; offset_m: number; remaining_s: number; flight_time_s: number
}
