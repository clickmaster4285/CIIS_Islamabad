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
