import { afterEach, describe, expect, it, vi } from 'vitest'
import { runWhileOnScreen } from './renderLoop'

describe('runWhileOnScreen', () => {
  afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks() })

  it('renders only while the canvas is on screen, never starts a second loop, and stops for good when asked', () => {
    let report: (entries: { isIntersecting: boolean }[]) => void = () => undefined
    const disconnect = vi.fn()
    vi.stubGlobal('IntersectionObserver', class { constructor(callback: typeof report) { report = callback } observe() {} disconnect = disconnect })
    const queued = new Map<number, FrameRequestCallback>()
    let next = 0
    vi.spyOn(window, 'requestAnimationFrame').mockImplementation(callback => { queued.set(++next, callback); return next })
    vi.spyOn(window, 'cancelAnimationFrame').mockImplementation(id => { queued.delete(id) })
    const tick = () => { const due = [...queued.values()]; queued.clear(); due.forEach(callback => callback(0)) }
    const render = vi.fn()

    const stop = runWhileOnScreen(document.createElement('div'), render)
    tick(); tick()
    expect(render).toHaveBeenCalledTimes(3)
    report([{ isIntersecting: false }])
    tick(); tick()
    expect(render).toHaveBeenCalledTimes(4)          // the frame already queued, then nothing
    report([{ isIntersecting: true }])
    expect(render).toHaveBeenCalledTimes(5)
    report([{ isIntersecting: true }])
    expect(queued.size).toBe(1)
    stop()
    tick()
    expect(render).toHaveBeenCalledTimes(5)
    expect(disconnect).toHaveBeenCalled()
  })
})
