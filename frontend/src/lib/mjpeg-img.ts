const BLANK_GIF = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"

/**
 * Ref callback for an <img> showing an endless MJPEG stream.
 *
 * Browsers do not reliably cancel a multipart image request when the <img> is removed,
 * so the connection (and its server-side stream slot) stays open after leaving the page.
 * Swapping the src for a tiny inline image on unmount aborts it immediately.
 */
export function mjpegImgRef(target?: { current: HTMLImageElement | null }) {
  return (el: HTMLImageElement | null) => {
    if (target) target.current = el
    if (!el) return
    return () => {
      if (target && target.current === el) target.current = null
      el.src = BLANK_GIF
    }
  }
}

/** Endless multipart streams: ML live MJPEG, NVR preview MJPEG, ops /view/ relay. */
const STREAM_SRC = /\/mjpeg(\/|\?|$)|\/preview\/mjpeg\/|\/api\/sync\/v1\/view\//i

export function isMjpegStreamSrc(src: string | null | undefined): boolean {
  return Boolean(src) && !String(src).startsWith("data:") && STREAM_SRC.test(String(src))
}

function abortIfStream(img: HTMLImageElement) {
  if (img.isConnected) return
  if (isMjpegStreamSrc(img.getAttribute("src"))) img.src = BLANK_GIF
}

let reaperInstalled = false

/**
 * App-wide: when ANY <img> showing an MJPEG stream leaves the page, swap its src so the
 * browser closes the connection. Without this every camera tile ever opened kept its stream
 * (and one of the browser's 6 connections per site) until the tab closed, so ordinary pages
 * (Employees, photos, API calls) queued behind dead streams for tens of seconds.
 */
export function installMjpegStreamReaper(root: Node = document.body): () => void {
  if (reaperInstalled || typeof MutationObserver === "undefined") return () => {}
  reaperInstalled = true
  const observer = new MutationObserver((mutations) => {
    for (const m of mutations) {
      m.removedNodes.forEach((node) => {
        if (node instanceof HTMLImageElement) abortIfStream(node)
        else if (node instanceof Element) node.querySelectorAll("img").forEach(abortIfStream)
      })
    }
  })
  observer.observe(root, { childList: true, subtree: true })
  return () => {
    observer.disconnect()
    reaperInstalled = false
  }
}
