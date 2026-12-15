import { useEffect, useRef, useState } from 'react'

/**
 * The pictures of the 02 DETECT and 03 ADAPT cards on the Overview: clean inline SVG (sharp at 1x and 2x), drawn in the card's own palette with thin lines and mono labels.
 * They show what the product does today and are marked as illustrations: nothing in them is live data.
 *
 * Motion: the drift line and the probability trace (DETECT) are drawn in once and the hand-over arrow (ADAPT) fades in once, the first time the card is on screen. Nothing loops.
 * Without animation (reduced motion, no IntersectionObserver, tests) the complete picture is shown, because the draw-in is an animation that starts from an empty
 * line and ends on the normal, fully drawn style: switching animation off leaves the finished drawing.
 */

/** The three tracks and what is marked on them, in the order of the legend. */
export const DETECT_LABELS = {
  tracks: ['SIMULATOR TRUTH', 'PX4 ESTIMATE', 'REPORTED GPS'],
  injection: 'INJECTION STARTS',
  divergence: 'DIVERGENCE',
  probability: 'DETECTOR PROBABILITY',
  watch: 'WATCH',
  act: 'ACT',
  crossed: 'ACT CROSSED',
  illustration: 'ILLUSTRATION',
} as const

/** The aircraft with their roles and the one button of the response, as the Overview draws them. */
export const ADAPT_LABELS = {
  aircraft: [{ id: 'px4-1', role: 'PRIMARY' }, { id: 'px4-2', role: 'DECOY' }, { id: 'px4-3', role: 'STANDBY' }],
  button: 'REASSIGN TO px4-3',
  decides: 'YOU DECIDE',
  handover: 'ROUTE HANDED OVER',
  threat: 'GPS THREAT',
  illustration: 'ILLUSTRATION',
} as const

/** Role colours of Mission Control (ROLE_COLORS in missionControlModel.ts), so the picture matches the product. */
const PRIMARY = '#55d9ff'
const DECOY = '#f5b94c'
const STANDBY = '#d28cff'

/** True once the element has been on screen. Without IntersectionObserver it stays false and the drawing is simply complete. */
function useSeenOnce<T extends Element>() {
  const ref = useRef<T>(null)
  const [seen, setSeen] = useState(false)
  useEffect(() => {
    const element = ref.current
    if (!element || typeof IntersectionObserver === 'undefined') return
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) { setSeen(true); observer.disconnect() }
    }, { threshold: 0.35 })
    observer.observe(element)
    return () => observer.disconnect()
  }, [])
  return [ref, seen] as const
}

/** The TRINETRA arrow (the body of the mark, public/brand/trinetra-mark-*.svg) as a symbol, drawn pointing up in a 200 x 200 box. */
function ArrowSymbol({ id }: { id: string }) {
  return <symbol id={id} viewBox="0 0 200 200"><path d="M100 10 L186 184 L100 146 L14 184 Z" strokeLinejoin="round"/></symbol>
}

function Aircraft({ symbol, x, y, size = 22, angle = 0, colour, hollow = false }: { symbol: string; x: number; y: number; size?: number; angle?: number; colour: string; hollow?: boolean }) {
  return <g transform={`translate(${x} ${y}) rotate(${angle})`}>
    <use href={`#${symbol}`} x={-size / 2} y={-size / 2} width={size} height={size} fill={hollow ? 'rgba(210, 140, 255, .12)' : colour} stroke={colour} strokeWidth={hollow ? 9 : 5}/>
  </g>
}

export function DetectIllustration() {
  const [ref, seen] = useSeenOnce<SVGSVGElement>()
  const title = 'Illustration: the reported GPS drifts away from the simulator truth and the PX4 estimate once an injection starts, and the detector probability rises above the watch and act thresholds.'
  return <svg ref={ref} className={`story-illustration illu-detect ${seen ? 'illu-live' : ''}`} viewBox="0 0 340 170" preserveAspectRatio="xMidYMid meet" role="img" aria-label={title}>
    <title>{title}</title>
    <g className="illu-axes">
      <text x="30" y="11" className="illu-small">POSITION OVER TIME</text>
      <text x="332" y="11" textAnchor="end" className="illu-tag">{DETECT_LABELS.illustration}</text>
      <rect x="30" y="16" width="302" height="84" className="illu-frame"/>
      <path d="M30 40 H332 M30 62 H332 M30 84 H332 M106 16 V100 M181 16 V100 M257 16 V100" className="illu-grid"/>
      <text x="30" y="108" className="illu-small">{DETECT_LABELS.probability}</text>
      <rect x="30" y="112" width="302" height="40" className="illu-frame"/>
      <text x="332" y="165" textAnchor="end" className="illu-small">TIME →</text>
    </g>

    {/* the three tracks: truth and estimate stay together, the reported GPS leaves them at the injection */}
    <path d="M30 82 C86 80 120 74 160 68 S262 56 326 50" className="illu-line illu-truth"/>
    <path d="M30 83.5 C86 82 120 75.5 160 69.5 S262 57.5 326 51.5" className="illu-line illu-estimate"/>
    <path d="M30 82 C86 80 120 74 150 69.5" className="illu-line illu-reported"/>
    <path d="M150 69.5 C190 62 236 38 326 22" pathLength={1} className="illu-line illu-reported illu-draw"/>

    {/* the injection: one marked point, one line through both plots */}
    <path d="M150 16 V152" className="illu-injection"/>
    <path d="M150 65.5 L154 69.5 L150 73.5 L146 69.5 Z" className="illu-marker-injection"/>
    <text x="155" y="96" className="illu-injection-label">{DETECT_LABELS.injection}</text>
    <path d="M318 51 V22 M315 25 L318 21 L321 25 M315 48 L318 52 L321 48" className="illu-divergence"/>
    <text x="326" y="76" textAnchor="end" className="illu-small">{DETECT_LABELS.divergence}</text>

    {/* legend */}
    <g className="illu-legend">
      <path d="M36 26 H48" className="illu-line illu-truth"/><text x="52" y="30">{DETECT_LABELS.tracks[0]}</text>
      <path d="M36 39 H48" className="illu-line illu-estimate"/><text x="52" y="43">{DETECT_LABELS.tracks[1]}</text>
      <path d="M36 52 H48" className="illu-line illu-reported"/><text x="52" y="56">{DETECT_LABELS.tracks[2]}</text>
    </g>

    {/* the probability: flat, then rising across the two thresholds */}
    <path d="M30 128 H332" className="illu-threshold illu-act"/>
    <path d="M30 140 H332" className="illu-threshold illu-watch"/>
    <text x="34" y="125.5" className="illu-act-label">{DETECT_LABELS.act}</text>
    <text x="34" y="137.5" className="illu-watch-label">{DETECT_LABELS.watch}</text>
    <path d="M30 150.5 L60 149.5 L90 150.5 L120 149.5 L150 149" className="illu-line illu-probability"/>
    <path d="M150 149 C172 148 190 140 204 128 S250 117 326 113" pathLength={1} className="illu-line illu-probability illu-draw illu-draw-late"/>
    <circle cx="204" cy="128" r="3.4" className="illu-cross"/>
    <text x="197" y="121" textAnchor="end" className="illu-cross-label">{DETECT_LABELS.crossed}</text>
  </svg>
}

export function AdaptIllustration() {
  const [ref, seen] = useSeenOnce<SVGSVGElement>()
  const title = 'Illustration: px4-1, the primary, has a GPS threat. The operator presses REASSIGN TO px4-3 and the standby px4-3 takes over the remaining route; the decoy px4-2 keeps flying. You decide.'
  return <svg ref={ref} className={`story-illustration illu-adapt ${seen ? 'illu-live' : ''}`} viewBox="0 0 340 170" preserveAspectRatio="xMidYMid meet" role="img" aria-label={title}>
    <title>{title}</title>
    <defs>
      <ArrowSymbol id="illu-trinetra-arrow"/>
      <marker id="illu-head" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0 0 L10 5 L0 10 Z" fill="#56e3b1"/></marker>
    </defs>
    <path d="M20 40 H320 M20 90 H320 M20 140 H320 M70 14 V150 M140 14 V150 M210 14 V150 M280 14 V150" className="illu-grid"/>
    <text x="8" y="11" className="illu-small">FLEET RESPONSE</text>
    <text x="332" y="11" textAnchor="end" className="illu-tag">{ADAPT_LABELS.illustration}</text>

    {/* px4-1, the primary: what it has flown, and the rest of its route */}
    <path d="M18 112 L52 94" className="illu-line illu-flown"/>
    <path d="M52 94 L108 70 L168 80" className="illu-route illu-route-primary"/>
    <path d="M108 70 m-2.5 -2.5 h5 v5 h-5 z" className="illu-waypoint"/>
    <circle cx="52" cy="94" r="17" className="illu-threat-ring"/>
    <Aircraft symbol="illu-trinetra-arrow" x={52} y={94} angle={66} colour={PRIMARY}/>
    <text x="52" y="72" textAnchor="middle" className="illu-threat-label">{ADAPT_LABELS.threat}</text>
    <text x="52" y="125" textAnchor="middle" className="illu-id">{ADAPT_LABELS.aircraft[0].id}</text>
    <text x="52" y="138" textAnchor="middle" className="illu-role" fill={PRIMARY}>{ADAPT_LABELS.aircraft[0].role}</text>

    {/* the hand-over: the rest of the route goes to px4-3, which takes off and flies it */}
    <path d="M168 80 C196 80 214 90 234 106" className="illu-handover illu-fade" markerEnd="url(#illu-head)"/>
    <text x="96" y="52" className="illu-handover-label illu-fade">{ADAPT_LABELS.handover}</text>
    <path d="M252 98 L292 58 L326 48" className="illu-route illu-route-taker"/>
    <path d="M292 58 m-2.5 -2.5 h5 v5 h-5 z" className="illu-waypoint illu-waypoint-taker"/>
    <ellipse cx="252" cy="126" rx="15" ry="4" className="illu-pad"/>
    <Aircraft symbol="illu-trinetra-arrow" x={252} y={112} angle={45} colour={STANDBY} hollow/>
    <text x="272" y="115" className="illu-id">{ADAPT_LABELS.aircraft[2].id}</text>
    <text x="272" y="129" className="illu-role" fill={STANDBY}>{ADAPT_LABELS.aircraft[2].role}</text>

    {/* px4-2, the decoy, keeps its own route */}
    <path d="M168 32 C196 38 232 34 266 31" className="illu-route illu-route-decoy"/>
    <Aircraft symbol="illu-trinetra-arrow" x={280} y={30} angle={88} colour={DECOY} size={20}/>
    <text x="298" y="29" className="illu-id">{ADAPT_LABELS.aircraft[1].id}</text>
    <text x="298" y="43" className="illu-role" fill={DECOY}>{ADAPT_LABELS.aircraft[1].role}</text>

    {/* the response is a button that a person presses */}
    <g className="illu-button">
      <rect x="8" y="146" width="156" height="21" rx="2"/>
      <text x="86" y="161" textAnchor="middle">{ADAPT_LABELS.button}</text>
    </g>
    <text x="172" y="161" className="illu-decides">◂ {ADAPT_LABELS.decides}</text>
  </svg>
}
