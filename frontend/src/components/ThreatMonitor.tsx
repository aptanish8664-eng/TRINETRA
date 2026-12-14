import { useEffect, useMemo, useRef, useState } from 'react'
import { AlertTriangle, ChevronDown, ChevronRight, ShieldAlert } from 'lucide-react'
import { api, type RuntimeRoute, type ThreatSummary } from '../services/api'
import { formatTime } from '../services/format'
import { TIER_COLORS, type ActionId, type CrossCheckBlock, type DecisionRecord, type LiveAircraft, type LiveThreat, type ModelInfo, type Tier } from './attackLabTypes'
import { Sparkline, ThreatCard } from './ThreatCard'
import { audioState, nextSound, onAudioState, playLevel, unlockAudio, type SoundMemory } from './alertSound'
import { AlertsList, AlertsSummary } from './MissionControlPanels'
import { useVisiblePolling } from './MissionControlRedesign'
import type { BeaconLevel, ThreatBeaconState } from './MapFollowAndBeacon'
import { ContinuityPanel } from './ContinuityPanel'
import { findGroundTruthKeys, sessionFreshness, useThreatSession } from './threatSession'
import type { Alert } from './missionControlModel'
import { toast } from './Toasts'
import type { ResponseOption } from './attackLabTypes'
import './threat-panel.css'
import './reallocation.css'

type Props = {
  canRecord: boolean
  /** One entry per tier transition (never per poll); the dashboard merges them into its alerts list. */
  onTierTransitions: (alerts: Alert[]) => void
  onTiers: (tiers: Record<string, Tier>) => void
  /** Opens the page's Restart-at-mission-start dialog (the response "Restart the simulation"). */
  onRestart?: () => void
  /** Mission Control: the deployment whose GPS threat summary heads the section (headline, probability, suggestion and attack story come from the backend). */
  deploymentId?: string | null
  /** The aircraft selected on the page; the detail strip shows it. Clicking a card selects that aircraft. */
  selectedId?: string | null
  onSelect?: (aircraftId: string) => void
  /** The alerts summary sits at the right of the top line; the whole list opens as a row under it. */
  /** Every aircraft of the deployed mission: the ones that are not flying get a card too (on the ground, nothing to assess). */
  fleet?: { id: string; role: string | null }[]
  alerts?: Alert[]
  acknowledgedAlerts?: Set<string>
  onAcknowledgeAlert?: (id: string) => void
  /** The suggested action of the summary opens the page's dialogs (nothing is sent before a confirmation there). */
  onReassign?: (aircraftId: string, taker?: string) => void
  onRespond?: (aircraftId: string, action: 'hold' | 'return_to_launch') => void
  /** The threat level for the warning triangle in the map toolbar (it reads the same state as this section; the alert sound is not touched). */
  onThreatState?: (state: ThreatBeaconState) => void
  /** The runtime routes (hand-over, resume from the air) of the same summary, for the map. */
  onRuntimeRoutes?: (routes: RuntimeRoute[]) => void
  /** Open the reallocation PROPOSAL dialog for an aircraft (nothing is sent until the operator approves it there). */
  onReallocate?: (aircraftId: string) => void
}

const SOUND_KEY = 'trinetra.threatSound'
const readSound = () => { try { return localStorage.getItem(SOUND_KEY) !== 'off' } catch { return true } }
const CLOCK_MS = 5000
/** The server computes at most once a second; the panel asks at the same calm rate. */
/** The detector produces a new result about once a second; two seconds is as quick as a person can read, and half the requests. */
export const LIVE_POLL_MS = 2000
/** The ranked response options of each live aircraft change slowly (they follow the tier), so they are read every 5 s, not every 2 s. */
const RESPONSES_POLL_MS = 5000
const HISTORY_POINTS = 60
/** No answer from the backend for this long: the live values are marked stale instead of left looking current. */
const LIVE_STALE_MS = 5000

const pct = (value: number | null | undefined) => (typeof value === 'number' ? `${Math.round(value * 100)} %` : '—')
const LEVEL_TEXT: Record<string, string> = { clear: 'Clear', watch: 'Watch', suspected: 'Suspected', confirmed: 'Confirmed' }
const rate = (value: number | null | undefined) => (value == null ? '—' : `${value.toFixed(value >= 10 ? 0 : 1)} Hz`)
const age = (seconds: number | null | undefined) => (seconds == null ? 'an unknown time' : seconds < 120 ? `${seconds.toFixed(0)} s` : `${Math.round(seconds / 60)} min`)
/** States with something to show: flying now, lost in flight, or landed a short while ago (the backend drops both after a while). */
const SHOWN_STATES = ['live', 'warming_up', 'inputs_missing', 'model_unavailable', 'link_lost']

/** One live aircraft that has no score to show: collecting data, an input missing, or the link lost. */
function LiveNotice({ item }: { item: LiveAircraft }) {
  const required = item.missing_inputs.filter(entry => entry.required)
  if (item.state === 'warming_up') {
    const collected = item.warming_up?.seconds_collected ?? 0
    const needed = item.warming_up?.seconds_needed ?? 10
    return <p className="threat-live-note" role="status"><b>{item.aircraft_id}</b> Collecting data: {collected.toFixed(0)} of {needed.toFixed(0)} s. The first assessment follows.</p>
  }
  if (item.state === 'inputs_missing') {
    return <div className="threat-live-note amber" role="alert"><b>{item.aircraft_id} · INPUT MISSING</b>
      <ul>{required.map(entry => <li key={entry.input}><b>{entry.title}</b>: {entry.detail}. {entry.meaning}</li>)}</ul></div>
  }
  if (item.state === 'model_unavailable') {
    return <p className="threat-live-note amber" role="alert"><b>{item.aircraft_id}</b> No trained threat model is loaded on the backend, so no score can be computed.</p>
  }
  return null
}

/** Mission Control threat monitor: live assessments computed by the backend from PX4 SITL telemetry, or an offline replay. It never invents values. */
/** The cooperative cross-check of the selected aircraft. The inter-aircraft distances are SIMULATED and the panel says so. */
export function CrossCheckPanel({ block }: { block: CrossCheckBlock | null }) {
  if (!block) return null
  const worst = block.pairs.slice(0, 4)
  return <div className="mc-crosscheck" aria-label="Cross-check (simulated ranging)" data-state={block.state}>
    <p><b>Cross-check</b> <span className="mc-crosscheck-sim">SIMULATED ranging</span>{block.mode === 'evidence' ? ' · evidence only, it does not change the level' : ''}{' · '}
      {block.state === 'inactive' || block.state === 'no_ranging' ? `inactive: ${block.inactive_reason ?? 'no distance this moment'}`
        : block.state === 'warming_up' ? 'collecting 3 s of distances'
          : block.reason ?? 'the distances agree with the GPS positions'}
      {block.cap === 'two_aircraft' && block.reason ? ' (two aircraft: capped at Watch)' : ''}
      {block.cap === 'model_below_watch' && block.capped ? ' (capped at Suspected: the model is below Watch)' : ''}</p>
    {worst.length > 0 && <table><thead><tr><th>Other aircraft</th><th>Simulated range</th><th>From GPS</th><th>Difference</th></tr></thead>
      <tbody>{worst.map(pair => <tr key={pair.peer}><td>{pair.peer}</td><td>{pair.measured_m.toFixed(0)} m</td><td>{pair.gps_implied_m.toFixed(0)} m</td><td>{pair.difference_m > 0 ? '+' : ''}{pair.difference_m.toFixed(0)} m</td></tr>)}</tbody></table>}
  </div>
}

export function ThreatMonitor({ canRecord, onTierTransitions, onTiers, onRestart, deploymentId = null, selectedId = null, onSelect, fleet = [], alerts = [], acknowledgedAlerts, onAcknowledgeAlert, onReassign, onRespond: onSuggestRespond, onThreatState, onRuntimeRoutes, onReallocate }: Props) {
  const [soundOn, setSoundOn] = useState(readSound)
  const soundRef = useRef(soundOn)
  soundRef.current = soundOn
  const [responses, setResponses] = useState<Record<string, ResponseOption[]>>({})
  const session = useThreatSession()
  const [model, setModel] = useState<ModelInfo | null>(null)
  const [live, setLive] = useState<LiveThreat | null>(null)
  const [liveAt, setLiveAt] = useState(0)
  const [decisions, setDecisions] = useState<DecisionRecord[]>([])
  const [now, setNow] = useState(() => Date.now())
  const [acknowledged, setAcknowledged] = useState<Record<string, boolean>>({})
  const [showReplay, setShowReplay] = useState(false)
  const previousTiers = useRef<Record<string, Tier>>({})
  const history = useRef<Record<string, number[]>>({})
  const lastComputed = useRef<Record<string, string>>({})

  useEffect(() => {
    let active = true
    void api.researchModelInfo().then(info => { if (active) setModel(info) }).catch(() => undefined)
    void api.researchDecisions().then(list => { if (active) setDecisions(list) }).catch(() => undefined)
    const timer = window.setInterval(() => setNow(Date.now()), CLOCK_MS)
    return () => { active = false; window.clearInterval(timer) }
  }, [])

  // Live assessments: one request a second, the previous answer stays on screen until the next one arrives (no flicker).
  useEffect(() => {
    let active = true
    let busy = false
    const poll = async () => {
      if (busy || (typeof document !== 'undefined' && document.hidden)) return     // a hidden tab asks for nothing
      busy = true
      try {
        const payload = await api.researchLive()
        if (!active) return
        if (findGroundTruthKeys(payload).length) return   // never show data that carries ground truth
        for (const item of payload.aircraft) {
          const stamp = item.assessment?.computed_at
          if (item.state === 'live' && item.assessment && stamp && lastComputed.current[item.aircraft_id] !== stamp) {
            lastComputed.current[item.aircraft_id] = stamp
            history.current[item.aircraft_id] = [...(history.current[item.aircraft_id] ?? []), item.assessment.threat_score].slice(-HISTORY_POINTS)
          }
          if (!item.armed) { delete history.current[item.aircraft_id]; delete lastComputed.current[item.aircraft_id] }
        }
        setLive(payload); setLiveAt(Date.now())
      } catch { /* keep the last answer; it is marked stale by age below */ } finally { busy = false }
    }
    void poll()
    const timer = window.setInterval(() => void poll(), LIVE_POLL_MS)
    const onVisible = () => { if (!document.hidden) void poll() }
    document.addEventListener('visibilitychange', onVisible)
    return () => { active = false; window.clearInterval(timer); document.removeEventListener('visibilitychange', onVisible) }
  }, [])

  const leaked = useMemo(() => (session ? findGroundTruthKeys(session) : []), [session])
  const freshness = sessionFreshness(leaked.length ? null : session, now)
  const replayCards = useMemo(() => (leaked.length || !session ? [] : Object.values(session.aircraft)
    .sort((a, b) => (b.assessment?.threat_score ?? -1) - (a.assessment?.threat_score ?? -1))), [session, leaked])

  const flying = useMemo(() => (live?.aircraft ?? []).filter(item => SHOWN_STATES.includes(item.state) || (item.state === 'landed' && item.assessment)), [live])
  const flightRunning = flying.length > 0
  const liveStale = flightRunning && liveAt > 0 && now - liveAt > LIVE_STALE_MS
  const replayActive = !flightRunning && replayCards.length > 0 && (freshness === 'ok' || showReplay)

  // tier transitions (one alert per change) for whichever source is on screen
  useEffect(() => {
    const alerts: Alert[] = []
    const tiers: Record<string, Tier> = {}
    const seen = (id: string, tier: Tier, score: number, stamp: string | number) => {
      tiers[id] = tier
      const before = previousTiers.current[id]
      if (before && before !== tier) {
        alerts.push({ id: `threat:${id}:${before}>${tier}:${stamp}`, severity: tier === 'Critical' ? 'critical' : tier === 'High' || tier === 'Medium' ? 'warning' : 'info',
          source: 'threat monitor', message: `${id} threat tier ${before} → ${tier} (score ${score.toFixed(0)}).` })
        if (tier !== 'Critical') setAcknowledged(current => ({ ...current, [id]: false }))
      }
      previousTiers.current[id] = tier
    }
    if (flightRunning) {
      for (const item of flying) if (item.state === 'live' && item.assessment) seen(item.aircraft_id, item.assessment.tier, item.assessment.threat_score, item.assessment.computed_at ?? '')
    } else if (session && !leaked.length) {
      for (const item of Object.values(session.aircraft)) if (item.assessment) seen(item.aircraftId, item.assessment.tier, item.assessment.threat_score, session.updatedAt)
    }
    onTiers(tiers)
    if (alerts.length) onTierTransitions(alerts)
  }, [flying, flightRunning, session, leaked, onTierTransitions, onTiers])

  // The response options (real single-aircraft actions with their enabled state and reasons) for the aircraft with a live assessment.
  const tierById = useRef<Record<string, string>>({})
  tierById.current = Object.fromEntries(flying.map(item => [item.aircraft_id, item.assessment?.tier ?? 'Low']))
  const liveIds = flying.filter(item => item.state === 'live' && item.assessment).map(item => item.aircraft_id).join(',')
  useEffect(() => {
    if (!liveIds) { setResponses({}); return }
    let stopped = false
    let round = 0
    const read = () => {
      if (typeof document !== 'undefined' && document.hidden) return
      const calm = round++ % 4 !== 0                      // an aircraft at the Low tier has slowly changing options: it is read every 20 s, the others every 5 s
      liveIds.split(',').forEach(id => {
      if (calm && (tierById.current[id] ?? 'Low') === 'Low') return
      void Promise.resolve().then(() => api.threatResponseOptions(id)).then(value => { if (!stopped) setResponses(current => ({ ...current, [id]: value.options })) }).catch(() => undefined)
    }) }
    read()
    const timer = window.setInterval(read, RESPONSES_POLL_MS)
    return () => { stopped = true; window.clearInterval(timer) }
  }, [liveIds])
  const respond = async (aircraftId: string, action: string, candidate?: string) => {
    const result = await api.respondToThreat({ aircraft_id: aircraftId, action, confirm: true, ...(candidate ? { candidate } : {}) })
    if (result.decision) setDecisions(current => [result.decision as DecisionRecord, ...current].slice(0, 50))
    const options = await api.threatResponseOptions(aircraftId).catch(() => null)
    if (options) setResponses(current => ({ ...current, [aircraftId]: options.options }))
    return `${result.message}${result.tier ? ` (${result.tier}, score ${result.threat_score?.toFixed(0)})` : ''} Recorded with the evidence shown.`
  }
  const rule = live?.handover_rule?.message ?? model?.handover_rule?.message
  const recordLive = async (aircraftId: string, action: ActionId, candidate: string | null) => {
    const assessment = flying.find(item => item.aircraft_id === aircraftId)?.assessment
    // The server logs its own score and tier for a live decision; the values here are only what the operator was looking at.
    const saved = await api.recordDecision({ aircraft_id: aircraftId, action, handover_candidate: candidate, source: 'live_telemetry', source_name: 'PX4 SITL',
      tier: assessment?.tier ?? null, threat_score: assessment?.threat_score ?? null })
    setDecisions(current => [saved, ...current].slice(0, 50))
  }
  const recordReplay = async (aircraftId: string, action: ActionId, candidate: string | null) => {
    const assessment = session?.aircraft[aircraftId]?.assessment
    const saved = await api.recordDecision({
      aircraft_id: aircraftId, action, handover_candidate: candidate, source: 'offline_replay', source_name: session?.sourceName ?? null,
      tier: assessment?.tier ?? null, threat_score: assessment?.threat_score ?? null,
      ...(session?.replayId ? { replay_id: session.replayId, replay_t_s: session.clockS ?? 0 } : {}),
    })
    setDecisions(current => [saved, ...current].slice(0, 50))
  }

  const liveTop = [...flying].filter(item => item.state === 'live' && item.assessment).sort((a, b) => b.assessment!.threat_score - a.assessment!.threat_score)[0]
  const replayTop = replayCards.find(item => item.assessment)
  const top = flightRunning ? (liveTop ? { id: liveTop.aircraft_id, tier: liveTop.assessment!.tier } : null)
    : replayActive && replayTop?.assessment ? { id: replayTop.aircraftId, tier: replayTop.assessment.tier } : null
  const critical = flightRunning ? flying.filter(item => item.state === 'live' && (item.assessment?.tier === 'Critical' || item.assessment?.tier === 'High') && !acknowledged[item.aircraft_id]).map(item => item.aircraft_id)
    : replayActive ? replayCards.filter(item => (item.assessment?.tier === 'Critical' || item.assessment?.tier === 'High') && !acknowledged[item.aircraftId]).map(item => item.aircraftId) : []
  const replayLine = session
    ? `Source: offline replay (${session.sourceName}) · last update ${new Date(session.updatedAt).toLocaleTimeString()}${session.state === 'finished' ? ' · replay ended' : ''}`
    : 'Source: none'
  const idle = !flightRunning && !replayActive

  // ---- the summary of the backend's GPS threat monitor (headline, probability, suggestion, story) heads the section
  const { value: summary, error: summaryError, refresh: refreshSummary } = useVisiblePolling<ThreatSummary>(deploymentId ? () => api.threatSummary(deploymentId) : null, 4000)
  const [busy, setBusy] = useState(false)
  const [logOpen, setLogOpen] = useState(false)
  const [alertsOpen, setAlertsOpen] = useState(false)
  const [stripChoice, setStripChoice] = useState<{ level: string; open: boolean } | null>(null)
  const noAcks = useMemo(() => new Set<string>(), [])
  const acked = acknowledgedAlerts ?? noAcks
  const level = summary?.level ?? 'clear'
  const affectedId = summary?.aircraft_id ?? top?.id ?? null
  const suggestion = summary?.suggestion ?? null
  const keepMonitoring = async () => {
    if (!deploymentId || !summary?.aircraft_id) return
    setBusy(true)
    try { const result = await api.continueMonitoring(summary.aircraft_id, deploymentId); toast('success', result.message); refreshSummary() } catch (cause) { toast('error', cause instanceof Error ? cause.message : String(cause)) } finally { setBusy(false) }
  }
  const act = () => {
    if (!suggestion || !summary?.aircraft_id) return
    if (suggestion.action === 'continue_monitoring') void keepMonitoring()
    else if (suggestion.action === 'reassign') onReassign?.(summary.aircraft_id, suggestion.taker)
    else onSuggestRespond?.(summary.aircraft_id, suggestion.action)
  }
  const liveItems = flying.filter(item => item.state === 'live' || item.state === 'link_lost' || item.state === 'landed')
  const stripItem = liveItems.find(item => item.aircraft_id === selectedId && item.state === 'live') ?? liveItems.find(item => item.aircraft_id === affectedId) ?? liveItems.find(item => item.state === 'live') ?? liveItems[0] ?? null
  // The detail strip is collapsed while everything is Clear and open while a threat is active (or the aircraft shown has no live score), until the person chooses.
  const threatActive = level !== 'clear' || flying.some(item => item.state === 'live' && item.assessment && item.assessment.tier !== 'Low') || Boolean(stripItem && stripItem.state !== 'live')
  const stateKey = threatActive ? 'active' : 'clear'
  const stripOpen = stripChoice && stripChoice.level === stateKey ? stripChoice.open : threatActive
  const chipFor = (item: LiveAircraft): { text: string; tone: string } => {
    if (item.state === 'warming_up') return { text: 'WARMING UP', tone: 'muted' }
    if (item.state === 'inputs_missing') return { text: 'NO INPUT', tone: 'amber' }
    if (item.state === 'model_unavailable') return { text: 'NO MODEL', tone: 'amber' }
    if (item.state === 'link_lost') return { text: 'LINK LOST', tone: 'muted' }
    if (item.state === 'landed' || !item.assessment) return { text: item.state === 'landed' ? 'LANDED' : 'NO DATA', tone: 'muted' }
    const tier = item.assessment.tier
    if (tier === 'Critical') return { text: 'CRITICAL', tone: 'critical' }
    if (summary?.level === 'confirmed' && item.aircraft_id === summary.aircraft_id) return { text: 'CONFIRMED', tone: 'critical' }
    // The cross-check (simulated ranging) can raise the level above what the model's tier shows: the chip says so.
    if (item.assessment.probability_source === 'cross_check') {
      const p = item.assessment.monitor_probability ?? 0
      const cut = summary?.thresholds ?? { watch: 0.3, act: 0.6 }
      if (p >= cut.act) return { text: 'SUSPECTED', tone: 'high' }
      if (p >= cut.watch) return { text: 'WATCH', tone: 'medium' }
    }
    return tier === 'High' ? { text: 'SUSPECTED', tone: 'high' } : tier === 'Medium' ? { text: 'WATCH', tone: 'medium' } : { text: 'CLEAR', tone: 'low' }
  }
  const fleetRole = new Map(fleet.map(entry => [entry.id, entry.role]))
  const cardIds = [...new Set([...fleet.map(entry => entry.id), ...flying.map(entry => entry.aircraft_id)])].sort((x, y) => x.localeCompare(y, undefined, { numeric: true }))
  const hasCritical = flying.some(item => item.assessment?.tier === 'Critical' && item.state === 'live')
  const outcomeOf = (item: DecisionRecord) => item.executed ? 'accepted · executed in the simulator' : item.source_name?.startsWith('acknowledged') ? 'accepted · acknowledged'
    : item.source_name?.startsWith('refused') ? `refused · ${item.source_name.replace(/^refused:\s*/, '') || 'no reason was recorded'}` : 'recorded, not executed'
  const suggestionNode = suggestion && deploymentId ? <div className="mc-threat-suggest" role="group" aria-label="Suggested action"><span><b>Suggested:</b> {suggestion.reason}</span>
    <span className="mc-threat-buttons"><button type="button" className="button-primary" disabled={busy} onClick={act}>{suggestion.label.toUpperCase()}</button>
      {suggestion.action !== 'continue_monitoring' && <button type="button" className="button-quiet" disabled={busy} onClick={() => void keepMonitoring()}>KEEP MONITORING</button>}</span>
    <small>Only a suggestion: nothing is pressed for you. Every action stays available.</small></div> : null
  const reallocatable = summary?.reallocation?.aircraft ?? []
  const reallocationNode = onReallocate && deploymentId && reallocatable.length > 0 ? <div className="mc-threat-suggest realloc-offer" role="group" aria-label="Task reallocation"><span><b>Reallocation:</b> {reallocatable.map(item => `${item.aircraft_id} (${item.why})`).join(', ')}: its remaining waypoints can be shared among other aircraft.</span>
    <span className="mc-threat-buttons">{reallocatable.map(item => <button key={item.aircraft_id} type="button" className="button-secondary" onClick={() => onReallocate(item.aircraft_id)}>PROPOSE REALLOCATION · {item.aircraft_id}</button>)}</span>
    <small>A proposal only: nothing is sent until you approve it.</small></div> : null
  // ---- the beacon: Watch is amber; Suspected, Confirmed and critical states (a Critical tier, a lost link in flight) flash red; acknowledged keeps it steady red
  const criticalItem = flying.find(item => item.state === 'live' && item.assessment?.tier === 'Critical') ?? null
  const lostItem = flightRunning ? flying.find(item => item.state === 'link_lost') ?? null : null
  const beaconLevel: BeaconLevel = criticalItem || lostItem ? 'critical' : (summary?.level ?? 'clear')
  const beaconAircraft = criticalItem?.aircraft_id ?? lostItem?.aircraft_id ?? (beaconLevel === 'clear' ? null : summary?.aircraft_id ?? null)
  const beaconDetail = lostItem && !criticalItem ? 'link lost in flight' : criticalItem ? 'critical threat tier' : summary?.tier ? `tier ${summary.tier}` : ''
  const beaconAck = Boolean(summary?.acknowledged) && !summary?.raised_again && beaconLevel !== 'critical'
  const beaconSince = useRef<number | null>(null)
  if (beaconLevel === 'clear') beaconSince.current = null
  else if (beaconSince.current === null) beaconSince.current = Date.now()
  const reportedBeacon = useRef(onThreatState)
  reportedBeacon.current = onThreatState
  useEffect(() => {
    reportedBeacon.current?.({ level: beaconLevel, aircraftId: beaconAircraft, detail: beaconDetail, since: beaconSince.current, acknowledged: beaconAck })
  }, [beaconLevel, beaconAircraft, beaconDetail, beaconAck])
  const reportedRoutes = useRef(onRuntimeRoutes)
  reportedRoutes.current = onRuntimeRoutes
  const runtimeKey = JSON.stringify(summary?.runtime_routes ?? [])
  useEffect(() => { reportedRoutes.current?.(JSON.parse(runtimeKey) as RuntimeRoute[]) }, [runtimeKey])
  // ---- the alert sound: once when an aircraft first rises to Watch, and again only when it rises higher (Suspected, Confirmed, Critical)
  const soundMemory = useRef<SoundMemory>({})
  const [audio, setAudio] = useState(audioState)
  useEffect(() => onAudioState(() => setAudio(audioState())), [])
  const thresholds = summary?.thresholds ?? { watch: 0.3, act: 0.6, confirmed: 0.85 }
  useEffect(() => {
    if (!flightRunning) { soundMemory.current = {}; return }
    for (const item of flying) {
      if (item.state !== 'live' || !item.assessment) continue
      const level = nextSound(soundMemory.current, item.aircraft_id, { probability: item.assessment.monitor_probability ?? item.assessment.anomaly_confidence, tier: item.assessment.tier }, thresholds, Date.now())
      if (level && soundRef.current) playLevel(level, item.aircraft_id)
    }
  }, [live])      // eslint-disable-line react-hooks/exhaustive-deps -- one decision per new answer from the backend
  const levelClass = summary ? `level-${summary.level} ${summary.threat_active ? 'band' : ''} ${hasCritical ? 'has-critical' : ''}` : 'level-clear'

  return <section className={`panel mc-panel threat-monitor mc-threat ${levelClass} ${idle ? 'idle' : ''}`} aria-label="GPS threat assessment" data-level={summary?.level} data-mc-panel="threat">
    <div className="mc-threat-top">
      <span className="eyebrow mc-threat-eyebrow"><ShieldAlert size={13}/> GPS THREAT ASSESSMENT</span>
      {deploymentId && !summary && (summaryError
        ? <p className="mc-threat-explain" role="alert"><AlertTriangle size={14}/> The threat summary could not be read: {summaryError} <button type="button" className="button-quiet" onClick={refreshSummary}>RETRY</button></p>
        : <p className="mc-threat-explain" aria-busy="true">Reading the GPS threat monitor…</p>)}
      {!deploymentId && <p className="mc-threat-explain">Deploy a mission to start the GPS threat monitor.</p>}
      {summary && <>
        <b className="mc-threat-headline" role="status">{LEVEL_TEXT[summary.level] ?? summary.headline}</b>
        <span className="mc-threat-stat" title="The detector's probability for the most suspicious aircraft"><small>PROBABILITY</small><b>{pct(summary.probability)}</b></span>
        {summary.probability_source === 'cross_check' && <span className="mc-threat-stat" title="The cooperative cross-check (SIMULATED inter-aircraft ranging) raised this; the model alone is lower"><small>FROM CROSS-CHECK · MODEL</small><b>{pct(summary.model_probability ?? null)}</b></span>}
        <span className="mc-threat-stat"><small>AIRCRAFT</small><b>{summary.aircraft_id ?? '—'}</b></span>
        <span className="mc-threat-stat"><small>TIER</small><b>{summary.tier ?? '—'}</b></span>
        <p className="mc-threat-explain">{summary.monitor_ready ? summary.explanation[summary.level] : 'The monitor needs about 10 s of flight data before it can assess an aircraft.'}</p></>}
      <span className="mc-sound">
      <label className="threat-sound" title="A tone when an aircraft first reaches Watch, and a stronger one for Suspected, Confirmed or Critical"><input type="checkbox" checked={soundOn} aria-label="Alert sound"
        onChange={event => { setSoundOn(event.target.checked); try { localStorage.setItem(SOUND_KEY, event.target.checked ? 'on' : 'off') } catch { /* private window */ } }}/> Alert sound</label>
      <small className="mc-sound-state" role="status">{!soundOn ? 'OFF' : audio === 'ready' ? 'ON' : audio === 'locked' ? 'ON · click the page once to enable' : 'not available in this browser'}</small>
      <button type="button" className="button-quiet mc-sound-test" onClick={() => { unlockAudio(); window.setTimeout(() => playLevel('confirmed', 'test'), 60) }}>TEST SOUND</button>
      </span>
      {onAcknowledgeAlert && <AlertsSummary alerts={alerts} acknowledged={acked} expanded={alertsOpen} onToggle={() => setAlertsOpen(value => !value)}/>}
    </div>
    {alertsOpen && onAcknowledgeAlert && alerts.length > 0 && <AlertsList alerts={alerts} acknowledged={acked} onAcknowledge={onAcknowledgeAlert}/>}
    {summary?.raised_again && <p className="mc-threat-raised" role="alert"><ShieldAlert size={14}/> Raised again: the probability reached the reminder you set.</p>}
    {reallocationNode}
    {summary && !suggestion && summary.acknowledged && <p className="mc-threat-ack">Acknowledged by {summary.acknowledged.by}: keep flying and keep monitoring. It is raised again at {pct(summary.acknowledged.reminder_probability)}.</p>}
    {idle && <p className="threat-waiting" role="status">
      <span>Waiting for a flight.</span>
      {live?.unavailable_reason ? <small>{live.unavailable_reason}</small> : live && !live.model_available ? <small>No trained threat model is loaded on the backend.</small>
        : <small>Live assessment starts when an aircraft is armed.</small>}
      {replayCards.length > 0 && session && <button type="button" className="button-quiet" onClick={() => setShowReplay(true)}>Last offline replay: {session.sourceName}{freshness === 'ended' ? ' (ended)' : freshness === 'stale' ? ' (stopped)' : ''} · VIEW</button>}
    </p>}
    {critical.length > 0 && <div className="threat-banner" role="alert"><b>{flying.some(item => item.assessment?.tier === 'Critical' && critical.includes(item.aircraft_id)) || replayCards.some(item => item.assessment?.tier === 'Critical' && critical.includes(item.aircraftId)) ? 'CRITICAL' : 'HIGH'}</b><span>{critical.join(', ')}: threat tier {flying.some(item => item.assessment?.tier === 'Critical' && critical.includes(item.aircraft_id)) || replayCards.some(item => item.assessment?.tier === 'Critical' && critical.includes(item.aircraftId)) ? 'Critical' : 'High'}. Review the response options below.</span>
      <button type="button" className="button-secondary" onClick={() => setAcknowledged(current => ({ ...current, ...Object.fromEntries(critical.map(id => [id, true])) }))}>ACKNOWLEDGE</button></div>}
    <ContinuityPanel/>
    {leaked.length > 0 && <p role="alert" className="scenario-library-error">Threat data was rejected because it contained ground-truth fields.</p>}

    {flightRunning && <>
      <div className="mc-tcards" style={{ ['--cols' as string]: Math.min(8, Math.max(1, cardIds.length)) }} role="list" aria-label="Threat by aircraft">{cardIds.map(id => {
        const item = flying.find(entry => entry.aircraft_id === id)
        if (!item) return <div key={id} role="listitem" className="mc-tcard-cell"><div className="mc-tcard tone-muted ground" aria-label={`Aircraft ${id}, on the ground`}>
          <span className="mc-tcard-name"><b>{id}</b>{fleetRole.get(id) && <small>{fleetRole.get(id)}</small>}<span className="mc-tcard-chip muted">ON GROUND</span></span>
          <span className="mc-tcard-note">Not flying: nothing to assess until it is armed.</span></div></div>
        const chip = chipFor(item)
        const shown = item.state === 'live' && item.assessment
        const isAffected = item.aircraft_id === affectedId && (summary?.threat_active ?? chip.tone !== 'low') && Boolean(shown)
        const selected = stripItem?.aircraft_id === item.aircraft_id
        return <div key={item.aircraft_id} role="listitem" className="mc-tcard-cell"><button type="button" className={`mc-tcard tone-${chip.tone} ${isAffected ? 'affected' : ''} ${selected ? 'selected' : ''}`} aria-pressed={selected}
          aria-label={`Select aircraft ${item.aircraft_id}, threat ${chip.text.toLowerCase()}`} onClick={() => onSelect?.(item.aircraft_id)}>
          <span className="mc-tcard-name"><b>{item.aircraft_id}</b>{item.role && <small>{item.role}</small>}<span className={`mc-tcard-chip ${chip.tone}`}>{chip.text}</span></span>
          {shown ? <>
            <span className="mc-tcard-score"><span className="mc-tcard-bar" role="meter" aria-label={`Threat score ${item.assessment!.threat_score.toFixed(0)} of 100`} aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(item.assessment!.threat_score)}><i style={{ width: `${Math.max(2, item.assessment!.threat_score)}%`, background: TIER_COLORS[item.assessment!.tier] }}/></span>
              <strong>{item.assessment!.threat_score.toFixed(0)}</strong><span style={{ color: TIER_COLORS[item.assessment!.tier] }}><Sparkline values={history.current[item.aircraft_id] ?? []}/></span></span>
            <span className="mc-tcard-facts"><span>Severity <b>{(item.assessment!.severity * 100).toFixed(0)}%</b></span><span>Mission impact <b>{(item.assessment!.mission_impact * 100).toFixed(0)}%</b></span></span></>
            : <span className="mc-tcard-note">{item.state === 'warming_up' ? `Collecting data: ${(item.warming_up?.seconds_collected ?? 0).toFixed(0)} of ${(item.warming_up?.seconds_needed ?? 10).toFixed(0)} s` : item.state === 'link_lost' ? 'No telemetry in flight' : item.state === 'landed' ? 'On the ground' : item.state === 'inputs_missing' ? 'A required input is missing' : item.state === 'model_unavailable' ? 'No trained model loaded' : 'No assessment yet'}</span>}
        </button></div>
      })}</div>
      {flying.filter(item => !['live', 'link_lost', 'landed'].includes(item.state)).map(item => <LiveNotice key={item.aircraft_id} item={item}/>)}

      {(stripItem && flightRunning || summary || decisions.length > 0) && <div className="mc-tbar">
      {flightRunning && stripItem && <button type="button" className="mc-story-toggle mc-strip-toggle" aria-expanded={stripOpen} onClick={() => setStripChoice({ level: stateKey, open: !stripOpen })}>
        {stripOpen ? <ChevronDown size={13}/> : <ChevronRight size={13}/>} DETAILS AND RESPONSES · {stripItem.aircraft_id}{stripItem.aircraft_id === affectedId && summary?.threat_active ? ' · AFFECTED' : ''}</button>}
      {(summary || decisions.length > 0) && <button type="button" className="mc-story-toggle" aria-expanded={logOpen} onClick={() => setLogOpen(value => !value)}>{logOpen ? <ChevronDown size={13}/> : <ChevronRight size={13}/>} ATTACK STORY · {summary?.story.length ?? 0} {summary?.story.length === 1 ? 'EVENT' : 'EVENTS'} · RESPONSE LOG · {Math.min(decisions.length, 8)}</button>}
      {flightRunning && <span className="mc-tbar-source" role="status">Source: live telemetry (PX4 SITL), computed on the backend about once a second{liveStale ? ` · STALE: no answer from the backend for ${Math.round((now - liveAt) / 1000)} s` : ''}</span>}
    </div>}
      {stripItem && <div className="mc-tstrip">
        {stripOpen && <>
          {stripItem.aircraft_id !== affectedId && affectedId && summary?.threat_active && <p className="mc-note">The affected aircraft is {affectedId}. <button type="button" className="button-quiet" onClick={() => onSelect?.(affectedId)}>SHOW {affectedId}</button></p>}
          {(() => {
            const item = stripItem
            const optional = item.missing_inputs.filter(entry => !entry.required)
            const quality = item.data_quality
            const sourceLine = `Source: live telemetry · ${item.assessment?.computed_at ? `computed ${new Date(item.assessment.computed_at).toLocaleTimeString()}` : 'no assessment yet'}`
              + (quality ? ` · window ${quality.window_seconds.toFixed(0)} s` : '')
              + ` · GPS ${rate(item.rates_hz.GPS_RAW_INT)} · velocity ${rate(item.rates_hz.LOCAL_POSITION_NED)} · IMU ${rate(item.rates_hz.HIGHRES_IMU)}`
            const lost = item.state === 'link_lost'
            const landed = item.state === 'landed'
            const lastText = item.assessment ? `The last assessment (${item.assessment.tier}, score ${item.assessment.threat_score.toFixed(0)}) is ${age(item.assessment_age_s)} old and is not updating.` : 'No assessment had been computed yet.'
            const staleNote = landed ? `Landed ${age(item.landed_age_s)} ago${item.link.status === 'connected' ? '' : ' (the link has since dropped)'}. ${lastText}`
              : lost ? `Link lost in flight: no telemetry for ${age(item.link.telemetry_age_s)}. ${lastText}` : 'The backend stopped answering; the last number is hidden because it is stale.'
            return <div className="threat-live-item">
              <ThreatCard variant="strip" key={item.aircraft_id} aircraftId={item.aircraft_id} role={item.role} assessment={item.assessment} state={landed ? 'landed' : lost || liveStale ? 'stale' : 'ok'} staleNote={staleNote}
                history={history.current[item.aircraft_id] ?? []} sourceLine={sourceLine} canRecord={canRecord && !lost && !landed} decisions={decisions} handoverRule={rule}
                responses={!lost && !landed ? responses[item.aircraft_id] : undefined} onRespond={(action, candidate) => respond(item.aircraft_id, action, candidate)} onRestart={onRestart} onReassign={onReassign ? () => onReassign(item.aircraft_id) : undefined}
                suggestion={item.aircraft_id === affectedId ? suggestionNode : null}
                highlighted={!lost && !landed && item.assessment?.tier !== undefined && item.assessment.tier !== 'Low'} onConfirm={(action, candidate) => recordLive(item.aircraft_id, action, candidate)}/>
              <CrossCheckPanel block={item.assessment?.cross_check ?? item.cross_check ?? null}/>
              {item.state === 'live' && optional.length > 0 && <p className="threat-live-note amber" role="status"><b>Input missing (score still computed):</b> {optional.map(entry => `${entry.title} — ${entry.meaning}`).join(' ')}</p>}
              {item.state === 'live' && quality && quality.flags.length > 0 && <p className="threat-live-note" role="status">{quality.flags.join(' ')}</p>}
            </div>
          })()}
        </>}
      </div>}
      {!stripItem && suggestionNode}
    </>}
    {!flightRunning && suggestionNode}
    {!flightRunning && (summary || decisions.length > 0) && <div className="mc-tbar"><button type="button" className="mc-story-toggle" aria-expanded={logOpen} onClick={() => setLogOpen(value => !value)}>{logOpen ? <ChevronDown size={13}/> : <ChevronRight size={13}/>} ATTACK STORY · {summary?.story.length ?? 0} {summary?.story.length === 1 ? 'EVENT' : 'EVENTS'} · RESPONSE LOG · {Math.min(decisions.length, 8)}</button></div>}

    {replayActive && <>
      <p className="mc-note" role="status">{replayLine}{freshness === 'stale' ? ' · STALE: no recent update' : ''}
        {showReplay && freshness !== 'ok' && <button type="button" className="button-quiet threat-hide" onClick={() => setShowReplay(false)}>HIDE</button>}</p>
      <div className="threat-cards">{replayCards.map(item => <ThreatCard key={item.aircraftId} aircraftId={item.aircraftId} role={item.role} assessment={item.assessment}
        state={!item.assessment ? 'no_data' : freshness === 'stale' ? 'stale' : 'ok'} history={item.history} sourceLine={replayLine} canRecord={canRecord} decisions={decisions} handoverRule={rule}
        highlighted={item.assessment?.tier !== undefined && item.assessment.tier !== 'Low'} onConfirm={(action, candidate) => recordReplay(item.aircraftId, action, candidate)}/>)}</div>
    </>}

    {(summary || decisions.length > 0) && <div className="mc-tlog">
      {logOpen && <div className="mc-tlog-body">
        <div><h4>Attack story</h4><ol className="mc-story" aria-label="Attack story">{!summary || summary.story.length === 0 ? <li className="empty">Nothing has happened yet. Events appear here as the monitor and the operator act.</li>
          : summary.story.map((event, index) => <li key={`${event.at}-${index}`} className={event.kind}><time dateTime={event.at}>{formatTime(event.at, true)}</time><span>{event.text}</span></li>)}</ol></div>
        <div><h4>Response log</h4>{decisions.length === 0 ? <p className="mc-note">No response has been recorded yet.</p>
          : <ul className="threat-history mc-response-log" aria-label="Response log">{decisions.slice(0, 8).map(item => <li key={item.id}><time>{new Date(item.created_at).toLocaleTimeString()}</time> <b>{item.aircraft_id}</b> {item.username}: {item.action.replace(/^response_/, '').replace(/_/g, ' ')}{item.handover_candidate ? ` → ${item.handover_candidate}` : ''} <small>({outcomeOf(item)})</small></li>)}</ul>}</div>
      </div>}
    </div>}
  </section>
}
