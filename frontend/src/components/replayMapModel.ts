/**
 * Pure derivations for the replay's CesiumJS map: stored flight data in, map inputs out. Nothing is invented: positions come from the recorded
 * track (a gap stays a gap), planned routes are passed on as planned routes, and markers sit where the aircraft was recorded at that moment.
 */
import type { ReplayFlight, ReplayLevel, RuntimeRoute } from '../services/api'
import type { Px4TelemetryVehicle } from '../types'
import type { MissionOverlay } from './missionControlModel'

export type TrackPoint = { t: number; lat: number; lon: number; alt: number | null }
export type RecordedPoint = { t: number; latitude: number; longitude: number; altitude_m: number }
export type RecordedPath = { id: string; color: string; segments: RecordedPoint[][] }
export type MapMarker = { id: string; latitude: number; longitude: number; altitude_m: number; color: string; label: string; quiet?: boolean }

export const GAP_MS = 5000
/** Points drawn per aircraft: a long flight is thinned for drawing only (the marker still uses every recorded sample). */
export const MAX_DRAWN_POINTS = 2000
export const LEVEL_COLORS: Record<Exclude<ReplayLevel, 'clear'>, string> = { watch: '#f0c04a', suspected: '#ff8c42', confirmed: '#ff3b47' }
const ACTION_COLOR = '#55d9ff'
const ATTACK_COLOR = '#ff5d7a'

/** The recorded track split at gaps and thinned to at most about MAX_DRAWN_POINTS; every segment keeps its first and last sample. */
export function recordedSegments(track: TrackPoint[], maxPoints = MAX_DRAWN_POINTS): RecordedPoint[][] {
  const stride = Math.max(1, Math.ceil(track.length / maxPoints))
  const segments: RecordedPoint[][] = []
  let current: TrackPoint[] = []
  const close = () => {
    if (!current.length) return
    const kept = current.filter((_, index) => index % stride === 0 || index === current.length - 1)
    segments.push(kept.map(p => ({ t: p.t, latitude: p.lat, longitude: p.lon, altitude_m: Math.max(0, p.alt ?? 0) })))
    current = []
  }
  for (const point of track) {
    if (current.length && point.t - current[current.length - 1].t > GAP_MS) close()
    current.push(point)
  }
  close()
  return segments
}

/** How many points of a time-ordered segment were recorded at or before `until`. */
export function countUntil(points: { t: number }[], until: number): number {
  let lo = 0, hi = points.length
  while (lo < hi) { const mid = (lo + hi) >> 1; if (points[mid].t <= until) lo = mid + 1; else hi = mid }
  return lo
}

export function headingDeg(from: { lat: number; lon: number }, to: { lat: number; lon: number }): number {
  const east = (to.lon - from.lon) * Math.cos((from.lat * Math.PI) / 180), north = to.lat - from.lat
  return (Math.atan2(east, north) * 180 / Math.PI + 360) % 360
}

/** The approved plan's routes as the map's (dashed) mission overlay. */
export function replayOverlay(flight: ReplayFlight, colors: Map<string, string>): MissionOverlay {
  return {
    areaOutline: [],
    routes: flight.aircraft.filter(item => item.planned_route.length > 1).map(item => {
      const waypoints = item.planned_route.map((w, seq) => ({ seq, latitude: w.latitude, longitude: w.longitude, altitude_m: w.altitude_m ?? 0, action: w.action ?? 'waypoint' }))
      return {
        uavId: item.aircraft_id, role: (item.planned_role as 'primary' | 'decoy' | 'standby' | null) ?? null, color: colors.get(item.aircraft_id) ?? '#91a4b9', home: null, waypoints,
        outbound: waypoints.map(w => ({ latitude: w.latitude, longitude: w.longitude })), returnPath: [], dropPoints: [], geofence: null,
      }
    }),
  }
}

/** Routes assigned at run time (hand-over, resume, reallocation) appear from the moment their run started. */
export function runtimeRoutesAt(flight: ReplayFlight, now: number): RuntimeRoute[] {
  const started = new Map(flight.aircraft.flatMap(item => item.runs.map(run => [run.id, Date.parse(run.started_at)] as const)))
  return flight.runtime_routes.filter(route => (started.get(route.run_id) ?? 0) <= now).map(route => ({
    aircraft_id: route.aircraft_id, run_id: route.run_id, covering: route.covering,
    kind: flight.actions.some(a => a.kind === 'reallocation') ? 'reallocation' : route.covering ? 'handover' : 'resume',
    waypoints: route.waypoints.map(w => ({ latitude: w.latitude, longitude: w.longitude, altitude_m: w.altitude_m ?? 0, action: w.action ?? 'waypoint' })),
  }))
}

/** A recorded position in the shape the live map draws. Only what was recorded is filled in: no battery, attitude or link data. */
export function replayVehicle(id: string, here: TrackPoint, before: TrackPoint | null): Px4TelemetryVehicle {
  return {
    id, system_id: Number(id.replace(/\D/g, '')) || 0, status: 'connected', telemetry_age_seconds: 0, flight_trail: [], attitude: null, battery: null,
    position: { valid: true, latitude: here.lat, longitude: here.lon, relative_altitude_m: here.alt ?? 0, heading_deg: before ? headingDeg(before, here) : 0 },
  } as unknown as Px4TelemetryVehicle
}

/** Markers for level changes, operator actions and attack start/end that have happened by `now`, at the recorded position of that moment. */
export function replayMarkers(flight: ReplayFlight, at: (aircraftId: string, t: number) => TrackPoint | null, now: number, actionLabel: (kind: string) => string): MapMarker[] {
  const out: (MapMarker & { owner: string; t: number })[] = []
  const add = (id: string, aircraftId: string | null, when: string, color: string, label: string) => {
    const t = Date.parse(when)
    if (!aircraftId || t > now) return
    const point = at(aircraftId, t)
    if (point) out.push({ owner: aircraftId, t, id, latitude: point.lat, longitude: point.lon, altitude_m: Math.max(0, point.alt ?? 0), color, label: `${aircraftId}: ${label}` })
  }
  flight.levels.forEach((item, i) => { if (item.level !== 'clear') add(`level-${i}`, item.aircraft_id, item.at, LEVEL_COLORS[item.level], item.level[0].toUpperCase() + item.level.slice(1)) })
  flight.actions.forEach((item, i) => add(`action-${i}`, item.aircraft_id, item.at, ACTION_COLOR, actionLabel(item.kind)))
  flight.attacks.forEach((item, i) => {
    add(`attack-${i}`, item.aircraft_id, item.start_at, ATTACK_COLOR, 'attack starts')
    if (item.end_at) add(`attack-end-${i}`, item.aircraft_id, item.end_at, ATTACK_COLOR, 'attack ends')
  })
  // Markers pile up where an aircraft was launched or attacked: only each aircraft's newest one is named, the older ones stay as dots.
  const newest = new Map<string, number>()
  out.forEach(item => newest.set(item.owner, Math.max(newest.get(item.owner) ?? 0, item.t)))
  return out.map(({ owner, t, ...marker }) => ({ ...marker, quiet: t < (newest.get(owner) ?? 0) }))
}
