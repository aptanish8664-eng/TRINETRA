/**
 * The replay's run picker: a searchable combobox over every mission ever flown, newest first. The server searches and pages the list, so all runs stay
 * reachable however many there are. Keyboard: type to filter, ↑/↓ to move, Enter to open the run, Escape to close.
 */
import { useCallback, useEffect, useId, useRef, useState, type KeyboardEvent, type UIEvent } from 'react'
import { ChevronDown } from 'lucide-react'
import { api, ApiError, type ReplayFlightSummary, type ReplayStatus } from '../services/api'

export const PAGE_SIZE = 30
const SEARCH_DELAY_MS = 200
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
const STATUS_LABEL: Record<ReplayStatus, string> = { completed: 'Completed', partly_completed: 'Partly completed', aborted: 'Aborted', failed: 'Failed', in_progress: 'In progress' }
const two = (value: number) => String(value).padStart(2, '0')

/** "14 Dec 2026, 18:30" in the browser's time zone (the same forms the server's search matches). */
export function flownAt(iso: string): string {
  const date = new Date(iso)
  return Number.isNaN(date.getTime()) ? 'unknown time' : `${date.getDate()} ${MONTHS[date.getMonth()]} ${date.getFullYear()}, ${two(date.getHours())}:${two(date.getMinutes())}`
}
export const runLabel = (title: string | null, iso: string) => `${title ?? 'Mission'}, ${flownAt(iso)}`
export const flightKey = (item: { deployment_id: string; flight: number }) => `${item.deployment_id}#${item.flight}`
const timeZone = () => { try { return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC' } catch { return 'UTC' } }

function listError(cause: unknown): string {
  // A server started before the replay list existed answers 404: say what to do, not "nothing flown yet".
  if (cause instanceof ApiError && cause.status === 404) return 'The running server does not have the replay list: it is older than this page. Restart the backend, then press Refresh.'
  return cause instanceof Error ? cause.message : String(cause)
}

type Props = {
  /** "deployment#flight" of the run shown, and the text that names it. */
  selected: string | null
  selectedLabel: string
  onSelect: (key: string, label: string) => void
  /** The newest run there is (from the unfiltered list): the default selection. */
  onNewest: (key: string, label: string) => void
  /** Bump to fetch the list again. */
  reload: number
}

export function ReplayPicker({ selected, selectedLabel, onSelect, onNewest, reload }: Props) {
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState('')
  const [items, setItems] = useState<ReplayFlightSummary[]>([])
  const [shownQuery, setShownQuery] = useState('')
  const [total, setTotal] = useState(0)
  const [hasMore, setHasMore] = useState(false)
  const [loading, setLoading] = useState(true)
  const [failed, setFailed] = useState('')
  const [nothingFlown, setNothingFlown] = useState(false)
  const [active, setActive] = useState(0)
  const sequence = useRef(0)
  const newestRef = useRef(onNewest)
  newestRef.current = onNewest
  const inputId = useId()
  const listId = `${inputId}-list`

  const fetchPage = useCallback(async (search: string, offset: number) => {
    const mine = ++sequence.current                                   // an answer to an older question is dropped
    setLoading(true)
    setFailed('')
    try {
      const page = await api.replayFlights({ q: search, offset, limit: PAGE_SIZE, tz: timeZone() })
      if (mine !== sequence.current) return
      // A run flown since the previous page shifts the offsets: never show one twice.
      setItems(current => (offset ? [...current, ...page.flights.filter(item => !current.some(have => flightKey(have) === flightKey(item)))] : page.flights))
      setShownQuery(search)
      setTotal(page.total ?? page.flights.length)
      setHasMore(Boolean(page.has_more))
      if (!offset) setActive(0)
      if (!offset && !search) {
        setNothingFlown(!page.flights.length)
        const newest = page.flights[0]
        if (newest) newestRef.current(flightKey(newest), runLabel(newest.title, newest.first_run_at))
      }
    } catch (cause) {
      if (mine === sequence.current) setFailed(listError(cause))
    } finally {
      if (mine === sequence.current) setLoading(false)
    }
  }, [])

  useEffect(() => {
    const search = query.trim()
    if (!search) { void fetchPage('', 0); return }
    const timer = window.setTimeout(() => void fetchPage(search, 0), SEARCH_DELAY_MS)
    return () => window.clearTimeout(timer)
  }, [query, reload, fetchPage])

  const current = shownQuery === query.trim()                          // the list on screen answers what is typed
  const loadMore = () => { if (hasMore && !loading && current) void fetchPage(shownQuery, items.length) }

  useEffect(() => { if (open) document.getElementById(`${listId}-${active}`)?.scrollIntoView?.({ block: 'nearest' }) }, [open, active, listId])

  const openList = () => {
    setOpen(true)
    setQuery('')
    setActive(Math.max(0, items.findIndex(item => flightKey(item) === selected)))
  }
  const close = () => { setOpen(false); setQuery('') }
  const choose = (item: ReplayFlightSummary) => { onSelect(flightKey(item), runLabel(item.title, item.first_run_at)); close() }

  const onKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key === 'ArrowDown') {
      event.preventDefault()
      if (!open) { openList(); return }
      if (active >= items.length - 2) loadMore()
      setActive(Math.min(active + 1, Math.max(0, items.length - 1)))
    } else if (event.key === 'ArrowUp') {
      event.preventDefault()
      if (open) setActive(Math.max(0, active - 1))
    } else if (event.key === 'Enter') {
      if (open && current && items[active]) { event.preventDefault(); choose(items[active]) }
    } else if (event.key === 'Escape' && open) {
      event.preventDefault()
      close()
    }
  }

  const onScroll = (event: UIEvent<HTMLUListElement>) => {
    const list = event.currentTarget
    if (list.scrollHeight - list.scrollTop - list.clientHeight < 48) loadMore()
  }

  return <div className="replay-picker" onBlur={event => { if (!event.currentTarget.contains(event.relatedTarget as Node | null)) close() }}>
    <label className="replay-pick" htmlFor={inputId}>Run to replay</label>
    <div className="replay-combo">
      <input id={inputId} type="text" role="combobox" aria-expanded={open} aria-controls={listId} aria-autocomplete="list"
        aria-activedescendant={open && items[active] ? `${listId}-${active}` : undefined} autoComplete="off" spellCheck={false}
        value={open ? query : selectedLabel} disabled={nothingFlown}
        placeholder={open ? 'Type a mission name or a date' : nothingFlown ? 'No mission flown yet' : loading ? 'Loading runs…' : 'Choose a run'}
        onClick={() => { if (!open) openList() }} onKeyDown={onKeyDown}
        onChange={event => { if (!open) setOpen(true); setQuery(event.target.value) }}/>
      <ChevronDown size={16} aria-hidden="true"/>
    </div>
    {open && <div className="replay-popup" onMouseDown={event => event.preventDefault()}>      {/* a click in the list never takes the focus from the box */}
      <ul id={listId} role="listbox" aria-label="Flown runs, newest first" onScroll={onScroll}>
        {items.map((item, index) => <li key={flightKey(item)} id={`${listId}-${index}`} role="option" aria-selected={flightKey(item) === selected}
          className={`replay-option${index === active ? ' active' : ''}`} onMouseMove={() => setActive(index)} onClick={() => choose(item)}>
          <span className="replay-option-name">{runLabel(item.title, item.first_run_at)}</span>
          <small>
            <span className={`replay-status status-${item.status}`}>{STATUS_LABEL[item.status] ?? 'Flown'}</span>
            {` · ${item.aircraft.length} aircraft`}
            {item.flights_of_mission > 1 ? ` · flight ${item.flight} of ${item.flights_of_mission}` : ''}
            {item.track_samples ? '' : ' · no recorded track'}
          </small>
        </li>)}
      </ul>
      <div className="replay-popup-foot">
        <span role="status">{loading || !current ? 'Loading…' : items.length ? `${items.length} of ${total} run${total === 1 ? '' : 's'}` : `No run matches “${query.trim()}”.`}</span>
        {hasMore && current && <button type="button" className="button-secondary" onClick={loadMore} disabled={loading}>Show more</button>}
      </div>
    </div>}
    {failed && <p className="replay-note error" role="alert">{failed}</p>}
    {nothingFlown && !failed && <p className="replay-note">No mission has been flown yet. A mission appears here as soon as one of its flights starts.</p>}
  </div>
}
