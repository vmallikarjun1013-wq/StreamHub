/*
 * Shared helpers for StreamHub's real WebRTC live broadcasting/viewing.
 * Used by both live.js (broadcaster) and live-viewer.js (viewer).
 */
window.shLiveRTC = (function () {
  let iceConfigPromise = null;

  // Fetches STUN/TURN config from the server (see /api/ice-servers in app.py).
  // Falls back to public Google STUN if the request fails for any reason.
  function getIceConfig() {
    if (!iceConfigPromise) {
      iceConfigPromise = fetch("/api/ice-servers")
        .then((r) => r.json())
        .catch(() => ({ iceServers: [{ urls: "stun:stun.l.google.com:19302" }] }));
    }
    return iceConfigPromise;
  }

  function connectSocket() {
    return io();
  }

  return { getIceConfig, connectSocket };
})();
