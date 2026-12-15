import { useEffect, useRef, useState } from 'react'
import type { Px4TelemetryVehicle } from '../types'
import type { RuntimeRoute } from '../services/api'
import { countUntil, type MapMarker, type RecordedPath } from './replayMapModel'
import type { Cartesian3, Entity, Viewer } from 'cesium'
import 'cesium/Build/Cesium/Widgets/widgets.css'
import { THRESHOLDS, circleRing, isTelemetryStale, type MissionOverlay } from './missionControlModel'
import { DEFAULT_BASEMAP } from './basemapPreference'
import { ON_DEMAND_RENDER_OPTIONS, SAFE_VIEWER_OPTIONS, attachRenderGuard, hasRenderableSize, watchContextLoss, whenRenderable } from './cesiumRenderGuard'

export type MapLayers = { routes: boolean; geofence: boolean; trails: boolean; labels: boolean }
export type Basemap = 'offline' | 'street' | 'satellite'
export const DEFAULT_LAYERS: MapLayers = { routes: true, geofence: true, trails: true, labels: true }

type Props = {
  vehicles: Px4TelemetryVehicle[]
  selected: string | null
  onSelect: (vehicleId: string) => void
  /** Geometry from the deployed mission plan only (area outline, routes, geofence, drop points). */
  overlay?: MissionOverlay
  layers?: MapLayers
  basemap?: Basemap
  /** The aircraft the camera follows (null: not following). The camera moves with it every rendered frame and keeps the user's zoom and heading. */
  followId?: string | null
  /** Called when the person drags the map while following: following has stopped. */
  onFollowInterrupted?: () => void
  /** Role of each aircraft (primary, decoy, standby) for the short labels. */
  roles?: Record<string, string>
  /** Attacks that are on now: where the (simulated) GPS reports each aircraft, as an east/north offset from its true position. */
  reported?: { aircraft_id: string; offset_east_m: number; offset_north_m: number; offset_m: number }[]
  /** Increment to fit the camera to the mission and aircraft. */
  fitSignal?: number
  /** Routes flown now that are NOT the approved plan's (hand-over, resume from the air): drawn with a short amber dash and a RUNTIME label. */
  runtimeRoutes?: RuntimeRoute[]
  /** An open reallocation PROPOSAL (nothing has been sent): drawn dotted purple and labelled "not approved". */
  proposalRoutes?: RuntimeRoute[]
  /** REPLAY: recorded flown paths, drawn up to `until` (ms). Live Mission Control does not pass these. */
  recorded?: RecordedPath[]
  until?: number
  /** REPLAY: what happened where (level changes, operator actions, attacks). */
  markers?: MapMarker[]
  /** Colour of an aircraft's dot, overriding the link colour, and a word added to its label (its threat level in a replay). */
  tones?: Record<string, { color: string; word: string }>
  /** Draw each position exactly where it is given: no movement between or past samples (a replay is scrubbed, not live). */
  exactPositions?: boolean
  /** Shown instead of the live "waiting for telemetry" line when there is no position to draw. */
  emptyNotice?: string
}

const UAV_ICON = `data:image/svg+xml;charset=UTF-8,${encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><path fill="#a7e8ff" stroke="#07111d" stroke-width="3" d="M32 4 39 27 58 35 57 42 38 38 35 59 29 59 26 38 7 42 6 35 25 27z"/><circle cx="32" cy="32" r="5" fill="#55d9ff" stroke="#07111d" stroke-width="2"/></svg>')}`
const STREET_URL = 'https://services.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer'
const SATELLITE_URL = 'https://services.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer'
const OVERLAY_PREFIX = 'mc:'
const RUNTIME_PREFIX = 'mcrt:'
export const RUNTIME_ROUTE_COLOR = '#ffd166'
const PROPOSAL_PREFIX = 'mcpr:'
const RECORDED_PREFIX = 'mcrec:'
const MARKER_PREFIX = 'mcmk:'
export const PROPOSAL_ROUTE_COLOR = '#c084fc'

/** The map label of a runtime route: it says plainly that this is not the approved plan's route. */
export function runtimeRouteLabel(route: RuntimeRoute): string {
  if (route.kind === 'reallocation' && route.covering) return `RUNTIME ROUTE ${route.aircraft_id} (own route + part of ${route.covering}'s)`
  return route.kind === 'handover' && route.covering ? `RUNTIME ROUTE ${route.aircraft_id} (covering ${route.covering})` : `RUNTIME ROUTE ${route.aircraft_id} (resumed)`
}

function validPosition(vehicle: Px4TelemetryVehicle) {
  const position = vehicle.position
  return Boolean(position)
    && position!.valid === true
    && Number.isFinite(position!.latitude)
    && Number.isFinite(position!.longitude)
    && position!.latitude >= -90 && position!.latitude <= 90
    && position!.longitude >= -180 && position!.longitude <= 180
}

const ROLE_LETTER: Record<string, string> = { primary: 'P', decoy: 'D', standby: 'S' }

/** The last two telemetry samples of an aircraft: between samples (and a short way past the last one) the marker and the camera move along the same line, so nothing steps once per sample. */
type Motion = { p0: Cartesian3; t0: number; p1: Cartesian3; t1: number }
const MAX_EXTRAPOLATE_MS = 2000

function extrapolated(Cesium: typeof import('cesium'), motion: Motion, now: number): Cartesian3 {
  const dt = motion.t1 - motion.t0
  if (dt <= 0 || dt > 4000) return Cesium.Cartesian3.clone(motion.p1)
  const k = Math.min(now - motion.t1, Math.min(dt * 1.5, MAX_EXTRAPOLATE_MS)) / dt
  return new Cesium.Cartesian3(motion.p1.x + (motion.p1.x - motion.p0.x) * k, motion.p1.y + (motion.p1.y - motion.p0.y) * k, motion.p1.z + (motion.p1.z - motion.p0.z) * k)
}

/** Short label by default (id and role letter); the full detail for the followed, selected or hovered aircraft. */
function shortLabel(vehicle: Px4TelemetryVehicle, role?: string): string {
  return `${vehicle.id}${role && ROLE_LETTER[role] ? ` ${ROLE_LETTER[role]}` : ''}${isTelemetryStale(vehicle) ? ' !' : ''}`
}

function vehicleLabel(vehicle: Px4TelemetryVehicle): string {
  const altitude = vehicle.position?.relative_altitude_m
  const battery = vehicle.battery?.remaining_percent
  return [
    vehicle.id,
    typeof altitude === 'number' ? `${altitude.toFixed(0)} m` : 'alt —',
    typeof battery === 'number' ? `${battery.toFixed(0)}%` : 'batt —',
    isTelemetryStale(vehicle) ? 'STALE' : '',
  ].filter(Boolean).join(' · ')
}

export function proposalRouteLabel(route: RuntimeRoute): string {
  return `PROPOSAL ${route.aircraft_id} (part of ${route.covering}'s route, not approved)`
}

export function CesiumLiveMap({
  vehicles, selected, onSelect, overlay, layers = DEFAULT_LAYERS, basemap = DEFAULT_BASEMAP, followId = null, onFollowInterrupted, roles, reported, fitSignal = 0, runtimeRoutes, proposalRoutes,
  recorded, until = 0, markers, tones, exactPositions = false, emptyNotice,
}: Props) {
  const untilRef = useRef(until)
  untilRef.current = until
  const recordedRef = useRef(recorded)
  recordedRef.current = recorded
  const hostRef = useRef<HTMLDivElement>(null)
  const viewerRef = useRef<Viewer | null>(null)
  const lastFocusedVehicleIdRef = useRef<string | null>(null)
  const onSelectRef = useRef(onSelect)
  onSelectRef.current = onSelect
  const vehiclesRef = useRef(vehicles)
  vehiclesRef.current = vehicles
  const cesiumRef = useRef<typeof import('cesium') | null>(null)
  const motionRef = useRef<Map<string, Motion>>(new Map())
  const hoveredRef = useRef<string | null>(null)
  const labelsRef = useRef<() => void>(() => undefined)
  const rolesRef = useRef(roles)
  rolesRef.current = roles
  const reportedRef = useRef(reported)
  reportedRef.current = reported
  const followRef = useRef<string | null>(followId)
  followRef.current = followId
  const interruptedRef = useRef(onFollowInterrupted)
  interruptedRef.current = onFollowInterrupted
  const trackRef = useRef<{ active: boolean; last: Cartesian3 | null }>({ active: false, last: null })
  const overlayRef = useRef(overlay)
  overlayRef.current = overlay
  const [viewerReady, setViewerReady] = useState(false)
  const [mapError, setMapError] = useState('')
  const [attempt, setAttempt] = useState(0)   // bumped by RETRY and after a lost WebGL context
  const [mapNotice, setMapNotice] = useState('')
  const [renderNotice, setRenderNotice] = useState('')

  // The viewer is created once. Telemetry, overlay and layer changes below only update entities.
  useEffect(() => {
    let cancelled = false
    let viewer: Viewer | null = null
    let clickHandler: import('cesium').ScreenSpaceEventHandler | null = null
    let disposeGuard: (() => void) | null = null
    let disposeLoss: (() => void) | null = null
    const sized = hostRef.current ? whenRenderable(hostRef.current) : null
    setMapError('')

    void (async () => {
      const Cesium = await import('cesium')
      cesiumRef.current = Cesium
      await sized?.promise  // never construct a viewer against a zero-size container
      if (cancelled || !hostRef.current) return
      viewer = new Cesium.Viewer(hostRef.current, {
        baseLayer: false,
        terrainProvider: new Cesium.EllipsoidTerrainProvider(),
        animation: false,
        baseLayerPicker: false,
        fullscreenButton: false,
        geocoder: false,
        homeButton: false,
        infoBox: false,
        navigationHelpButton: false,
        sceneModePicker: false,
        selectionIndicator: false,
        timeline: false,
        shouldAnimate: true,
        scene3DOnly: true,
        ...SAFE_VIEWER_OPTIONS,
        ...ON_DEMAND_RENDER_OPTIONS,
        useDefaultRenderLoop: hasRenderableSize(hostRef.current),
      })
      viewerRef.current = viewer
      disposeGuard = attachRenderGuard(viewer, hostRef.current, { onNotice: setRenderNotice })
      disposeLoss = watchContextLoss(viewer.scene.canvas, () => setAttempt(value => value + 1))
      viewer.camera.setView({
        destination: Cesium.Cartesian3.fromDegrees(74.5, 34.2, 2_500_000),
      })
      clickHandler = new Cesium.ScreenSpaceEventHandler(viewer.scene.canvas)
      clickHandler.setInputAction((event: import('cesium').ScreenSpaceEventHandler.PositionedEvent) => {
        const picked = viewer?.scene.pick(event.position)
        const entity = picked?.id as Entity | undefined
        if (entity?.id && typeof entity.id === 'string' && /^px4-\d+$/.test(entity.id)) onSelectRef.current(entity.id)
      }, Cesium.ScreenSpaceEventType.LEFT_CLICK)
      clickHandler.setInputAction((event: import('cesium').ScreenSpaceEventHandler.MotionEvent) => {
        const picked = viewer?.scene.pick(event.endPosition)
        const id = (picked?.id as Entity | undefined)?.id
        const next = typeof id === 'string' && /^px4-\d+$/.test(id) ? id : null
        if (next !== hoveredRef.current) { hoveredRef.current = next; labelsRef.current(); viewer?.scene.requestRender() }
      }, Cesium.ScreenSpaceEventType.MOUSE_MOVE)
      // Read-only hook for the browser checks (where is an aircraft on the screen, is the camera following): it changes nothing.
      const v = viewer
      ;(window as unknown as { __trinetraMap?: unknown }).__trinetraMap = {
        screen: (id: string) => {
          const motion = motionRef.current.get(id)
          if (!motion || !v || v.isDestroyed()) return null
          const spot = Cesium.SceneTransforms.worldToWindowCoordinates(v.scene, extrapolated(Cesium, motion, performance.now()))
          return spot ? { x: spot.x, y: spot.y, width: v.scene.canvas.clientWidth, height: v.scene.canvas.clientHeight } : null
        },
        following: () => (trackRef.current.active ? followRef.current : null),
        reportedMarker: (id: string) => Boolean(v && !v.isDestroyed() && v.entities.getById(`rep:${id}`)),
        camera: () => { const c = v.camera.positionWC; return [c.x, c.y, c.z] },
      }
      setViewerReady(true)
    })().catch(() => {
      if (!cancelled) setMapError('Cesium could not initialize. Check WebGL support and the local Cesium assets.')
    })

    return () => {
      cancelled = true
      sized?.cancel()
      disposeGuard?.()
      disposeLoss?.()
      clickHandler?.destroy()
      delete (window as unknown as { __trinetraMap?: unknown }).__trinetraMap        // the hook holds the viewer: drop it so the map can be freed
      if (viewer && !viewer.isDestroyed()) viewer.destroy()
      viewerRef.current = null
      motionRef.current.clear()
      setViewerReady(false)
    }
  }, [attempt])

  // Basemap: street by default (DEFAULT_BASEMAP). Offline Natural Earth is the always-available fallback when an online provider fails.
  useEffect(() => {
    const viewer = viewerRef.current
    if (!viewerReady || !viewer || viewer.isDestroyed()) return
    let cancelled = false
    void import('cesium').then(async Cesium => {
      const offline = () => Cesium.TileMapServiceImageryProvider.fromUrl(Cesium.buildModuleUrl('Assets/Textures/NaturalEarthII'))
      let provider: import('cesium').ImageryProvider
      setMapNotice('')
      if (basemap === 'offline') provider = await offline()
      else {
        try {
          provider = await Cesium.ArcGisMapServerImageryProvider.fromUrl(basemap === 'street' ? STREET_URL : SATELLITE_URL)
        } catch {
          if (!cancelled) setMapNotice('The online basemap is unavailable; showing offline imagery.')
          provider = await offline()
        }
      }
      if (cancelled || viewer.isDestroyed()) return
      viewer.imageryLayers.removeAll()
      viewer.imageryLayers.addImageryProvider(provider)
    }).catch(() => setMapError('Cesium could not load basemap imagery.'))
    return () => { cancelled = true }
  }, [basemap, viewerReady])

  // Live aircraft: entities are updated in place from the latest backend telemetry.
  useEffect(() => {
    const viewer = viewerRef.current
    if (!viewerReady || !viewer || viewer.isDestroyed()) return
    void import('cesium').then(Cesium => {
      if (viewer.isDestroyed()) return
      const present = new Set<string>()
      let focusTarget: Entity | undefined
      for (const vehicle of vehicles) {
        if (!validPosition(vehicle) || !vehicle.position) continue
        present.add(vehicle.id)
        const position = vehicle.position
        const height = Math.max(0, position.relative_altitude_m)
        const point = Cesium.Cartesian3.fromDegrees(position.longitude, position.latitude, height)
        const heading = vehicle.attitude?.yaw_rad ?? (position.heading_deg ?? 0) * Math.PI / 180
        const stale = isTelemetryStale(vehicle)
        const tint = Cesium.Color.WHITE.withAlpha(stale ? 0.4 : 1)
        const tone = tones?.[vehicle.id]
        const dot = tone ? Cesium.Color.fromCssColorString(tone.color) : stale ? Cesium.Color.fromCssColorString('#91a4b9').withAlpha(0.6)
          : vehicle.status === 'connected' ? Cesium.Color.fromCssColorString('#56e3b1') : Cesium.Color.fromCssColorString('#f5b94c')
        const emphasised = followRef.current === vehicle.id || selected === vehicle.id
        const size = followRef.current === vehicle.id ? 46 : selected === vehicle.id ? 40 : 34
        const id = vehicle.id
        const now = performance.now()
        const motion = motionRef.current.get(id)
        if (!motion || exactPositions) motionRef.current.set(id, { p0: point, t0: now, p1: point, t1: now })
        else if (Cesium.Cartesian3.distance(motion.p1, point) > 0.02) motionRef.current.set(id, { p0: motion.p1, t0: motion.t1, p1: point, t1: now })
        let entity = viewer.entities.getById(id)
        if (!entity) {
          entity = viewer.entities.add({
            id,
            position: new Cesium.CallbackProperty(() => { const m = motionRef.current.get(id); return m ? extrapolated(Cesium, m, performance.now()) : point }, false) as unknown as import('cesium').PositionProperty,
            billboard: {
              image: UAV_ICON, width: size, height: size, rotation: -heading, color: tint,
              alignedAxis: Cesium.Cartesian3.UNIT_Z, disableDepthTestDistance: Number.POSITIVE_INFINITY,
            },
            label: {
              text: shortLabel(vehicle, rolesRef.current?.[vehicle.id]),
              font: '12px sans-serif',
              fillColor: Cesium.Color.fromCssColorString('#e8f7ff'),
              outlineColor: Cesium.Color.fromCssColorString('#06101b'),
              outlineWidth: 3,
              style: Cesium.LabelStyle.FILL_AND_OUTLINE,
              pixelOffset: new Cesium.Cartesian2(0, -26),
              distanceDisplayCondition: new Cesium.DistanceDisplayCondition(0, 50000),
              show: layers.labels,
            },
            point: {
              pixelSize: followRef.current === vehicle.id ? 16 : selected === vehicle.id ? 13 : 8, color: dot,
              outlineColor: Cesium.Color.fromCssColorString(followRef.current === vehicle.id ? '#55d9ff' : '#07111d'), outlineWidth: followRef.current === vehicle.id ? 3 : 2,
              disableDepthTestDistance: Number.POSITIVE_INFINITY,
            },
          })
        } else {
          if (entity.billboard) {
            entity.billboard.rotation = new Cesium.ConstantProperty(-heading)
            entity.billboard.width = new Cesium.ConstantProperty(size)
            entity.billboard.height = new Cesium.ConstantProperty(size)
            entity.billboard.color = new Cesium.ConstantProperty(tint)
          }
          if (entity.point) {
            entity.point.pixelSize = new Cesium.ConstantProperty(followRef.current === vehicle.id ? 16 : selected === vehicle.id ? 13 : 8)
            entity.point.color = new Cesium.ConstantProperty(dot)
            entity.point.outlineColor = new Cesium.ConstantProperty(Cesium.Color.fromCssColorString(followRef.current === vehicle.id ? '#55d9ff' : '#07111d'))
            entity.point.outlineWidth = new Cesium.ConstantProperty(followRef.current === vehicle.id ? 3 : 2)
          }
        }
        const trailId = `${id}-trail`
        const trail = vehicle.flight_trail
          .slice(-THRESHOLDS.trailLimit)
          .filter(item => Number.isFinite(item.latitude) && Number.isFinite(item.longitude)
            && item.latitude >= -90 && item.latitude <= 90
            && item.longitude >= -180 && item.longitude <= 180)
          .map(item => Cesium.Cartesian3.fromDegrees(item.longitude, item.latitude, Math.max(0, item.altitude_m)))
        const path = viewer.entities.getById(trailId)
        if (trail.length > 1) {
          if (path) {
            path.polyline!.positions = new Cesium.ConstantProperty(trail)
            path.show = layers.trails
          } else viewer.entities.add({
            id: trailId,
            show: layers.trails,
            polyline: {
              positions: trail,
              width: selected === vehicle.id ? 3 : 2,
              material: Cesium.Color.fromCssColorString('#55d9ff').withAlpha(0.72),
              clampToGround: false,
            },
          })
        } else if (path) {
          viewer.entities.remove(path)
        }
        if (!focusTarget && selected === vehicle.id) focusTarget = entity
        void emphasised
      }
      for (const entity of viewer.entities.values.slice()) {
        if (/^px4-\d+$/.test(entity.id) && !present.has(entity.id)) {
          viewer.entities.remove(entity)
          const path = viewer.entities.getById(`${entity.id}-trail`)
          if (path) viewer.entities.remove(path)
        }
      }
      labelsRef.current = () => {
        const near = (a: Px4TelemetryVehicle, b: Px4TelemetryVehicle) => Math.hypot((a.position!.latitude - b.position!.latitude) * 111_320, (a.position!.longitude - b.position!.longitude) * 111_320 * Math.cos(a.position!.latitude * Math.PI / 180)) < 120
        const placed = vehicles.filter(item => validPosition(item)).sort((a, b) => a.id.localeCompare(b.id, undefined, { numeric: true }))
        for (const item of placed) {
          const entity = viewer.entities.getById(item.id)
          if (!entity?.label) continue
          const rank = placed.filter(other => other.id < item.id && near(item, other)).length          // close aircraft (a decoy beside its primary) are stacked, not piled
          const full = followRef.current === item.id || selected === item.id || hoveredRef.current === item.id
          const word = tones?.[item.id]?.word
          entity.label.text = new Cesium.ConstantProperty(`${full ? vehicleLabel(item) : shortLabel(item, rolesRef.current?.[item.id])}${word ? ` · ${word}` : ''}`)
          entity.label.font = new Cesium.ConstantProperty(full ? 'bold 13px sans-serif' : '12px sans-serif')
          entity.label.pixelOffset = new Cesium.ConstantProperty(new Cesium.Cartesian2(rank % 2 ? 22 : -22 * (rank > 0 ? 1 : 0), -26 - 15 * Math.floor((rank + 1) / 2)))
          entity.label.show = new Cesium.ConstantProperty(layers.labels || followRef.current === item.id)
        }
      }
      labelsRef.current()
      if (!followRef.current && focusTarget && lastFocusedVehicleIdRef.current !== focusTarget.id) {
        lastFocusedVehicleIdRef.current = focusTarget.id
        void viewer.flyTo(focusTarget, { duration: 0.8 })
      }
    }).catch(() => setMapError('Cesium could not update the live vehicle layer.'))
  }, [vehicles, selected, viewerReady, layers.labels, layers.trails, followId, roles, tones, exactPositions])

  // "Reported GPS": only while an attack is on. The true marker stays where the aircraft really is; this hollow red one shows what the monitor's GPS copy says.
  const reportedKey = (reported ?? []).map(item => item.aircraft_id).join(',')
  useEffect(() => {
    const viewer = viewerRef.current
    const Cesium = cesiumRef.current
    if (!viewerReady || !viewer || viewer.isDestroyed() || !Cesium || !reportedKey) return
    const added: string[] = []
    for (const [index, id] of reportedKey.split(',').entries()) {
      const truth = () => { const motion = motionRef.current.get(id); return motion ? extrapolated(Cesium, motion, performance.now()) : undefined }
      const shown = () => {
        const at = truth()
        const item = reportedRef.current?.find(entry => entry.aircraft_id === id)
        if (!at || !item) return undefined
        return Cesium.Matrix4.multiplyByPoint(Cesium.Transforms.eastNorthUpToFixedFrame(at), new Cesium.Cartesian3(item.offset_east_m, item.offset_north_m, 0), new Cesium.Cartesian3())
      }
      viewer.entities.add({
        id: `rep:${id}`,
        position: new Cesium.CallbackProperty(shown, false) as unknown as import('cesium').PositionProperty,
        point: { pixelSize: 16, color: Cesium.Color.RED.withAlpha(0.01), outlineColor: Cesium.Color.fromCssColorString('#ff3b47'), outlineWidth: 3, disableDepthTestDistance: Number.POSITIVE_INFINITY },
        label: {
          text: new Cesium.CallbackProperty(() => { const item = reportedRef.current?.find(entry => entry.aircraft_id === id); return item ? `${id} Reported GPS · ${Math.round(item.offset_m)} m off` : '' }, false),
          font: 'bold 12px sans-serif', fillColor: Cesium.Color.fromCssColorString('#ff8a90'), outlineColor: Cesium.Color.fromCssColorString('#06101b'), outlineWidth: 3,
          style: Cesium.LabelStyle.FILL_AND_OUTLINE, pixelOffset: new Cesium.Cartesian2(0, 22 + 16 * index), disableDepthTestDistance: Number.POSITIVE_INFINITY,
        },
      })
      viewer.entities.add({
        id: `rep:${id}:line`,
        polyline: { positions: new Cesium.CallbackProperty(() => { const a = truth(), b = shown(); return a && b ? [a, b] : [] }, false), width: 1.5, material: Cesium.Color.fromCssColorString('#ff3b47') },
      })
      added.push(`rep:${id}`, `rep:${id}:line`)
    }
    let raf = 0
    const draw = () => { viewer.scene.requestRender?.(); raf = requestAnimationFrame(draw) }
    raf = requestAnimationFrame(draw)
    return () => {
      cancelAnimationFrame(raf)
      if (!viewer.isDestroyed()) { for (const key of added) viewer.entities.removeById(key); viewer.scene.requestRender?.() }
    }
  }, [reportedKey, viewerReady])

  // Following: every rendered frame the camera moves by the aircraft's own movement (no lag), and the remaining distance to "the aircraft in the middle of the view" shrinks smoothly
  // (time constant 0.4 s). The person's zoom and heading are kept; the first press, a new target and a resume all use the same smooth approach. A drag takes the camera back.
  useEffect(() => {
    const viewer = viewerRef.current
    const Cesium = cesiumRef.current
    const track = trackRef.current
    track.active = false
    if (!viewerReady || !viewer || viewer.isDestroyed() || !Cesium || !followId) { track.last = null; return }
    const camera = viewer.camera, scene = viewer.scene
    let disposed = false, raf = 0, started = false, refresh = false, previousFrame = performance.now()
    let direction = Cesium.Cartesian3.clone(camera.directionWC), range = 1500
    let lastTarget: Cartesian3 | null = null, pressed: { x: number; y: number } | null = null, placed: Cartesian3 | null = null, lastWheel = 0
    const where = () => { const m = motionRef.current.get(followId); return m ? extrapolated(Cesium, m, performance.now()) : null }
    const onPre = () => {
      if (disposed) return
      const target = where()
      if (!target) return
      const now = performance.now(), dt = Math.min(0.1, Math.max(0.001, (now - previousFrame) / 1000))
      previousFrame = now
      if (!started) {
        started = true
        direction = Cesium.Cartesian3.clone(camera.directionWC)
        const gap = Cesium.Cartesian3.distance(camera.positionWC, target)
        range = track.last ? Math.max(30, Math.min(gap, 4000)) : gap > 4000 ? 1500 : Math.max(gap, 120)        // keep the zoom of a follow in progress; from far away come in to 1.5 km
      }
      if (refresh) { refresh = false; direction = Cesium.Cartesian3.clone(camera.directionWC); range = Math.max(30, Cesium.Cartesian3.distance(camera.positionWC, target)) }      // the person zoomed
      // Where the camera is now against where this code left it: when the person moved it (a drag, a tilt) following stops. A scroll zoom is the person's zoom: it is kept.
      if (placed && now - lastWheel > 400 && Cesium.Cartesian3.distance(camera.positionWC, placed) > 2 + range * 0.003) {
        disposed = true; track.active = false; cancelAnimationFrame(raf); interruptedRef.current?.(); return
      }
      let position = Cesium.Cartesian3.clone(camera.positionWC)
      if (lastTarget) position = Cesium.Cartesian3.add(position, Cesium.Cartesian3.subtract(target, lastTarget, new Cesium.Cartesian3()), position)      // move with the aircraft
      const wanted = Cesium.Cartesian3.subtract(target, Cesium.Cartesian3.multiplyByScalar(direction, range, new Cesium.Cartesian3()), new Cesium.Cartesian3())
      const alpha = 1 - Math.exp(-dt / 0.4)
      position = Cesium.Cartesian3.add(position, Cesium.Cartesian3.multiplyByScalar(Cesium.Cartesian3.subtract(wanted, position, new Cesium.Cartesian3()), alpha, new Cesium.Cartesian3()), position)
      camera.position = position
      placed = Cesium.Cartesian3.clone(position)
      lastTarget = target
      track.last = target
      track.active = true
    }
    const loop = () => { if (disposed) return; scene.requestRender?.(); raf = requestAnimationFrame(loop) }
    const canvas = scene.canvas
    const down = (event: PointerEvent) => { pressed = { x: event.clientX, y: event.clientY } }
    const move = (event: PointerEvent) => {
      if (!pressed || !event.buttons || !track.active) return
      if (Math.hypot(event.clientX - pressed.x, event.clientY - pressed.y) > 4) {        // a drag (pan, rotate or tilt) takes the camera back
        pressed = null; track.active = false; disposed = true; cancelAnimationFrame(raf)
        interruptedRef.current?.()
      }
    }
    const up = () => { pressed = null }
    const wheel = () => { refresh = true; lastWheel = performance.now() }
    canvas?.addEventListener?.('pointerdown', down); canvas?.addEventListener?.('pointermove', move); canvas?.addEventListener?.('wheel', wheel, { passive: true }); window.addEventListener('pointerup', up)
    scene.preRender?.addEventListener?.(onPre)
    raf = requestAnimationFrame(loop)
    return () => {
      disposed = true; track.active = false; cancelAnimationFrame(raf)
      scene.preRender?.removeEventListener?.(onPre)
      canvas?.removeEventListener?.('pointerdown', down); canvas?.removeEventListener?.('pointermove', move); canvas?.removeEventListener?.('wheel', wheel); window.removeEventListener('pointerup', up)
    }
  }, [followId, viewerReady])

  // Mission geometry: rebuilt only when the plan, selection or layers change (never on telemetry ticks).
  useEffect(() => {
    const viewer = viewerRef.current
    if (!viewerReady || !viewer || viewer.isDestroyed()) return
    void import('cesium').then(Cesium => {
      if (viewer.isDestroyed()) return
      for (const entity of viewer.entities.values.slice()) if (entity.id.startsWith(OVERLAY_PREFIX)) viewer.entities.remove(entity)
      if (!overlay) return
      const color = (css: string, alpha = 1) => Cesium.Color.fromCssColorString(css).withAlpha(alpha)
      const cart = (point: { latitude: number; longitude: number }, height = 0) => Cesium.Cartesian3.fromDegrees(point.longitude, point.latitude, height)
      if (overlay.areaOutline.length > 2) {
        viewer.entities.add({
          id: `${OVERLAY_PREFIX}area`,
          polyline: { positions: [...overlay.areaOutline, overlay.areaOutline[0]].map(point => cart(point)), width: 2, material: color('#55d9ff', 0.85), clampToGround: false },
        })
      }
      for (const route of overlay.routes) {
        const emphasis = selected === route.uavId
        if (layers.geofence && route.geofence) {
          viewer.entities.add({
            id: `${OVERLAY_PREFIX}${route.uavId}:geofence`,
            polyline: {
              positions: circleRing(route.geofence.centre, route.geofence.radius_m).map(point => cart(point)), width: 1.5,
              material: new Cesium.PolylineDashMaterialProperty({ color: color('#ff4d5a', 0.7), dashLength: 18 }),
            },
          })
        }
        if (!layers.routes) continue
        const path = (points: { latitude: number; longitude: number }[], heights: number[], alpha: number, idSuffix: string) => {
          if (points.length < 2) return
          viewer.entities.add({
            id: `${OVERLAY_PREFIX}${route.uavId}:${idSuffix}`,
            polyline: {
              positions: points.map((point, index) => cart(point, heights[index] ?? 0)), width: emphasis ? 4 : 2,
              material: new Cesium.PolylineDashMaterialProperty({ color: color(route.color, emphasis ? 1 : alpha), dashLength: 14 }),
            },
          })
        }
        const heights = route.waypoints.map(item => item.altitude_m)
        path(route.outbound, heights, 0.85, 'outbound')
        path(route.returnPath, heights.slice(Math.max(0, route.outbound.length - 1)), 0.5, 'return')
        if (route.home) {
          viewer.entities.add({
            id: `${OVERLAY_PREFIX}${route.uavId}:home`, position: cart(route.home),
            point: { pixelSize: 10, color: color(route.color), outlineColor: color('#07111d'), outlineWidth: 2, disableDepthTestDistance: Number.POSITIVE_INFINITY },
            label: { text: `HOME ${route.uavId}`, font: '13px sans-serif', fillColor: color('#e8f7ff'), outlineColor: color('#06101b'), outlineWidth: 3, style: Cesium.LabelStyle.FILL_AND_OUTLINE, pixelOffset: new Cesium.Cartesian2(0, 16), show: layers.labels },
          })
        }
        const labelled = route.waypoints.length <= 60
        for (const waypoint of route.waypoints) {
          if (waypoint.action === 'takeoff' || waypoint.action === 'land') continue
          viewer.entities.add({
            id: `${OVERLAY_PREFIX}${route.uavId}:wp:${waypoint.seq}`, position: cart(waypoint, waypoint.altitude_m),
            point: { pixelSize: 6, color: color(route.color), outlineColor: color('#07111d'), outlineWidth: 1 },
            label: { text: String(waypoint.seq), font: '12px sans-serif', fillColor: color('#e8f7ff'), outlineColor: color('#06101b'), outlineWidth: 2, style: Cesium.LabelStyle.FILL_AND_OUTLINE, pixelOffset: new Cesium.Cartesian2(0, -12), show: layers.labels && labelled, distanceDisplayCondition: new Cesium.DistanceDisplayCondition(0, 20000) },
          })
        }
        for (const drop of route.dropPoints) {
          viewer.entities.add({
            id: `${OVERLAY_PREFIX}${route.uavId}:drop:${drop.seq}`, position: cart(drop, route.waypoints.find(item => item.seq === drop.seq)?.altitude_m ?? 0),
            point: { pixelSize: 11, color: color('#f5b94c'), outlineColor: color('#07111d'), outlineWidth: 2, disableDepthTestDistance: Number.POSITIVE_INFINITY },
            label: { text: `DROP POINT ${route.uavId} (simulated)`, font: '13px sans-serif', fillColor: color('#f5b94c'), outlineColor: color('#06101b'), outlineWidth: 3, style: Cesium.LabelStyle.FILL_AND_OUTLINE, pixelOffset: new Cesium.Cartesian2(0, -18), show: layers.labels },
          })
        }
      }
    }).catch(() => setMapError('Cesium could not draw the mission layer.'))
  }, [overlay, selected, layers.routes, layers.geofence, layers.labels, viewerReady])

  // Runtime routes (a hand-over or a resume from the air): a separate layer so the approved plan's routes above are never redrawn or changed by it.
  const runtimeKey = JSON.stringify(runtimeRoutes ?? [])
  useEffect(() => {
    const viewer = viewerRef.current
    if (!viewerReady || !viewer || viewer.isDestroyed()) return
    void import('cesium').then(Cesium => {
      if (viewer.isDestroyed()) return
      for (const entity of viewer.entities.values.slice()) if (entity.id.startsWith(RUNTIME_PREFIX)) viewer.entities.remove(entity)
      if (!layers.routes) return
      const color = Cesium.Color.fromCssColorString(RUNTIME_ROUTE_COLOR)
      for (const route of (JSON.parse(runtimeKey) as RuntimeRoute[])) {
        const points = route.waypoints
        if (points.length < 2) continue
        viewer.entities.add({
          id: `${RUNTIME_PREFIX}${route.aircraft_id}:path`,
          polyline: { positions: points.map(point => Cesium.Cartesian3.fromDegrees(point.longitude, point.latitude, point.altitude_m)), width: selected === route.aircraft_id ? 5 : 3,
            material: new Cesium.PolylineDashMaterialProperty({ color, gapColor: Cesium.Color.fromCssColorString('#07111d').withAlpha(0.6), dashLength: 8 }) },
        })
        const anchor = points.find(point => point.action !== 'takeoff') ?? points[0]
        viewer.entities.add({
          id: `${RUNTIME_PREFIX}${route.aircraft_id}:label`, position: Cesium.Cartesian3.fromDegrees(anchor.longitude, anchor.latitude, anchor.altitude_m),
          label: { text: runtimeRouteLabel(route), font: '12px sans-serif', fillColor: color, outlineColor: Cesium.Color.fromCssColorString('#06101b'), outlineWidth: 3,
            style: Cesium.LabelStyle.FILL_AND_OUTLINE, pixelOffset: new Cesium.Cartesian2(0, -22), show: layers.labels, disableDepthTestDistance: Number.POSITIVE_INFINITY },
        })
      }
    }).catch(() => setMapError('Cesium could not draw the runtime route layer.'))
  }, [runtimeKey, selected, layers.routes, layers.labels, viewerReady])

  // Proposal preview: its own layer, removed as soon as the proposal dialog closes or the proposal is approved.
  const proposalKey = JSON.stringify(proposalRoutes ?? [])
  useEffect(() => {
    const viewer = viewerRef.current
    if (!viewerReady || !viewer || viewer.isDestroyed()) return
    void import('cesium').then(Cesium => {
      if (viewer.isDestroyed()) return
      for (const entity of viewer.entities.values.slice()) if (entity.id.startsWith(PROPOSAL_PREFIX)) viewer.entities.remove(entity)
      const color = Cesium.Color.fromCssColorString(PROPOSAL_ROUTE_COLOR)
      for (const route of (JSON.parse(proposalKey) as RuntimeRoute[])) {
        const points = route.waypoints
        if (points.length < 2) continue
        viewer.entities.add({
          id: `${PROPOSAL_PREFIX}${route.aircraft_id}:path`,
          polyline: { positions: points.map(point => Cesium.Cartesian3.fromDegrees(point.longitude, point.latitude, point.altitude_m)), width: 3,
            material: new Cesium.PolylineDashMaterialProperty({ color, dashLength: 4, dashPattern: 0x1111 }) },
        })
        const anchor = points.find(point => point.action !== 'takeoff') ?? points[0]
        viewer.entities.add({
          id: `${PROPOSAL_PREFIX}${route.aircraft_id}:label`, position: Cesium.Cartesian3.fromDegrees(anchor.longitude, anchor.latitude, anchor.altitude_m),
          label: { text: proposalRouteLabel(route), font: '12px sans-serif', fillColor: color, outlineColor: Cesium.Color.fromCssColorString('#06101b'), outlineWidth: 3,
            style: Cesium.LabelStyle.FILL_AND_OUTLINE, pixelOffset: new Cesium.Cartesian2(0, -36), disableDepthTestDistance: Number.POSITIVE_INFINITY },
        })
      }
    }).catch(() => setMapError('Cesium could not draw the proposal layer.'))
  }, [proposalKey, viewerReady])

  // REPLAY: the recorded paths. One entity per unbroken segment, built once per flight; only the number of points shown changes as time moves.
  useEffect(() => {
    const viewer = viewerRef.current
    const Cesium = cesiumRef.current
    if (!viewerReady || !viewer || viewer.isDestroyed() || !Cesium || !recorded?.length) return
    const added: string[] = []
    for (const path of recorded) {
      path.segments.forEach((segment, index) => {
        const points = segment.map(p => Cesium.Cartesian3.fromDegrees(p.longitude, p.latitude, p.altitude_m))
        let shownCount = -1, shown: Cartesian3[] = []
        const positions = () => {
          const count = countUntil(segment, untilRef.current)
          if (count !== shownCount) { shownCount = count; shown = count > 1 ? points.slice(0, count) : [] }
          return shown
        }
        const id = `${RECORDED_PREFIX}${path.id}:${index}`
        // ArcType.NONE: recorded points are metres apart, and curving 2000 of them onto the globe again on every clock tick is what made a long flight heavy.
        viewer.entities.add({ id, polyline: { positions: new Cesium.CallbackProperty(positions, false), width: 3, arcType: Cesium.ArcType.NONE, material: Cesium.Color.fromCssColorString(path.color) } })
        added.push(id)
      })
    }
    viewer.scene.requestRender?.()
    return () => { if (!viewer.isDestroyed()) for (const id of added) viewer.entities.removeById(id) }
  }, [recorded, viewerReady])

  useEffect(() => {
    const viewer = viewerRef.current
    if (viewerReady && viewer && !viewer.isDestroyed()) viewer.scene.requestRender?.()
  }, [until, viewerReady])

  // REPLAY: event markers, rebuilt only when the set of markers changes (not on every step of the timeline).
  const markerKey = JSON.stringify(markers ?? [])
  const drawnMarkersRef = useRef<{ viewer: unknown; drawn: Map<string, string> }>({ viewer: null, drawn: new Map() })
  useEffect(() => {
    const viewer = viewerRef.current
    const Cesium = cesiumRef.current
    if (!viewerReady || !viewer || viewer.isDestroyed() || !Cesium) return
    if (drawnMarkersRef.current.viewer !== viewer) drawnMarkersRef.current = { viewer, drawn: new Map() }
    const drawn = drawnMarkersRef.current.drawn
    const wanted = new Map((JSON.parse(markerKey) as MapMarker[]).map(marker => [`${MARKER_PREFIX}${marker.id}`, marker]))
    let changed = false
    for (const [id, signature] of drawn) {
      const next = wanted.get(id)
      if (!next || JSON.stringify([next, layers.labels]) !== signature) { viewer.entities.removeById(id); drawn.delete(id); changed = true }
    }
    for (const [id, marker] of wanted) {
      if (drawn.has(id)) continue
      const color = Cesium.Color.fromCssColorString(marker.color)
      viewer.entities.add({
        id, position: Cesium.Cartesian3.fromDegrees(marker.longitude, marker.latitude, marker.altitude_m),
        point: { pixelSize: 13, color, outlineColor: Cesium.Color.fromCssColorString('#06101b'), outlineWidth: 3, disableDepthTestDistance: Number.POSITIVE_INFINITY },
        label: { text: marker.label, font: '13px sans-serif', fillColor: color, outlineColor: Cesium.Color.fromCssColorString('#06101b'), outlineWidth: 4, style: Cesium.LabelStyle.FILL_AND_OUTLINE,
          pixelOffset: new Cesium.Cartesian2(0, 18), disableDepthTestDistance: Number.POSITIVE_INFINITY, show: layers.labels && !marker.quiet, distanceDisplayCondition: new Cesium.DistanceDisplayCondition(0, 30000) },
      })
      drawn.set(id, JSON.stringify([marker, layers.labels]))
      changed = true
    }
    if (changed) viewer.scene.requestRender?.()
  }, [markerKey, layers.labels, viewerReady])

  // Fit to mission: runs only when the toolbar button increments `fitSignal`.
  useEffect(() => {
    const viewer = viewerRef.current
    if (!fitSignal || !viewerReady || !viewer || viewer.isDestroyed()) return
    void import('cesium').then(Cesium => {
      if (viewer.isDestroyed()) return
      const points: { latitude: number; longitude: number }[] = []
      const mission = overlayRef.current
      if (mission) {
        points.push(...mission.areaOutline)
        for (const route of mission.routes) {
          points.push(...route.waypoints)
          if (route.home) points.push(route.home)
          if (route.geofence) points.push(...circleRing(route.geofence.centre, route.geofence.radius_m, 16))
        }
      }
      for (const vehicle of vehiclesRef.current) if (validPosition(vehicle) && vehicle.position) points.push(vehicle.position)
      for (const path of recordedRef.current ?? []) for (const segment of path.segments) points.push(...segment)
      if (!points.length) return
      const pad = 0.002
      const west = Math.min(...points.map(item => item.longitude)) - pad
      const east = Math.max(...points.map(item => item.longitude)) + pad
      const south = Math.min(...points.map(item => item.latitude)) - pad
      const north = Math.max(...points.map(item => item.latitude)) + pad
      viewer.trackedEntity = undefined
      void viewer.camera.flyTo({ destination: Cesium.Rectangle.fromDegrees(west, south, east, north), duration: 0.8 })
    }).catch(() => setMapError('Cesium could not fit the camera to the mission.'))
  }, [fitSignal, viewerReady])

  return <div className="cesium-live-map" aria-label="Live PX4 geographic map">
    <div className="cesium-live-map-host" ref={hostRef}/>
    {mapError && <div className="cesium-map-error" role="alert">{mapError} <button type="button" className="button-secondary" onClick={() => setAttempt(value => value + 1)}>RETRY</button></div>}
    {mapNotice && !mapError && <div className="cesium-map-notice" role="status">{mapNotice}</div>}
    {renderNotice && !mapError && <div className="cesium-map-notice render" role="status">{renderNotice}</div>}
    {!mapError && !vehicles.some(validPosition) && <div className="cesium-map-waiting" role="status">{emptyNotice ?? 'Waiting for valid PX4 position telemetry'}</div>}
    <div className="cesium-map-scale">WGS84 · ellipsoid view · height shown relative to home</div>
  </div>
}
