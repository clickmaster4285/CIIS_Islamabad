// Browsers slow page timers to once a minute when the window is minimised; a worker's timer keeps running.
setInterval(() => postMessage(null), 5000)
