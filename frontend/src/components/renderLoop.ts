/** A requestAnimationFrame loop for a 3D canvas that runs only while the canvas is on screen (the browser already stops it in a hidden tab).
 * Returns the function that stops it. Without IntersectionObserver it simply always runs. */
export function runWhileOnScreen(element: Element, render: () => void): () => void {
  let frame = 0
  let onScreen = true
  const step = () => { render(); frame = onScreen ? window.requestAnimationFrame(step) : 0 }
  const observer = typeof IntersectionObserver === 'undefined' ? null : new IntersectionObserver(entries => {
    onScreen = entries.some(entry => entry.isIntersecting)
    if (onScreen && !frame) step()
  })
  observer?.observe(element)
  step()
  return () => { onScreen = false; observer?.disconnect(); window.cancelAnimationFrame(frame) }
}
