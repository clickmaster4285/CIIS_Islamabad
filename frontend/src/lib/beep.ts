const LAST_KEY = "ciis.access-notify.last-beep"

let ctx: AudioContext | null = null

/** Browsers allow sound only after the user has clicked or typed on the page. Returns a clean-up. */
export function prepareBeep(): () => void {
  const wake = () => {
    try {
      ctx ??= new AudioContext()
      if (ctx.state !== "running") void ctx.resume().catch(() => {})
    } catch {
      // No sound on this computer; the notifications still appear.
    }
  }
  wake()
  window.addEventListener("pointerdown", wake)
  window.addEventListener("keydown", wake)
  return () => {
    window.removeEventListener("pointerdown", wake)
    window.removeEventListener("keydown", wake)
  }
}

/** Two short tones, once per event even with several tabs open. False when the browser blocks sound. */
export function beepOnce(key: string): boolean {
  if (localStorage.getItem(LAST_KEY) === key) return true
  if (!ctx || ctx.state !== "running") return false
  localStorage.setItem(LAST_KEY, key)
  for (const [delay, frequency] of [[0, 880], [0.2, 1175]]) {
    const start = ctx.currentTime + delay
    const tone = ctx.createOscillator()
    const volume = ctx.createGain()
    tone.frequency.value = frequency
    volume.gain.setValueAtTime(0.0001, start)
    volume.gain.exponentialRampToValueAtTime(0.4, start + 0.01)
    volume.gain.exponentialRampToValueAtTime(0.0001, start + 0.17)
    tone.connect(volume).connect(ctx.destination)
    tone.start(start)
    tone.stop(start + 0.18)
  }
  return true
}
