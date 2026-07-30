/*
 * StreamHub Live — viewer side. Joins the signaling room for a stream,
 * accepts the broadcaster's WebRTC offer, and plays the real incoming
 * video/audio on the <video id="remoteVideo"> element. Also drives the
 * small connection-status pill and retries automatically if the peer
 * connection drops.
 */
(function () {
  let pc = null;
  let socket = null;
  let streamIdRef = null;
  let reconnectAttempts = 0;
  const MAX_RECONNECT_ATTEMPTS = 5;
  let reconnectTimer = null;
  let manuallyEnded = false;

  function setStatus(text, show) {
    const overlay = document.getElementById("liveStatusOverlay");
    if (!overlay) return;
    if (text) {
      const label = overlay.querySelector(".status-text");
      if (label) label.textContent = text;
    }
    overlay.classList.toggle("d-none", !show);
  }

  function setPill(text, state) {
    const pill = document.getElementById("connectionPill");
    const label = document.getElementById("connectionPillText");
    if (label) label.textContent = text;
    if (pill) pill.className = "sh-status-pill is-" + state;
  }

  function scheduleReconnect() {
    if (manuallyEnded || reconnectAttempts >= MAX_RECONNECT_ATTEMPTS) {
      if (reconnectAttempts >= MAX_RECONNECT_ATTEMPTS) {
        setStatus("Couldn't reconnect to the stream. Reload the page to try again.", true);
        setPill("Connection lost", "error");
      }
      return;
    }
    reconnectAttempts += 1;
    setStatus(`Reconnecting… (attempt ${reconnectAttempts}/${MAX_RECONNECT_ATTEMPTS})`, true);
    setPill("Reconnecting", "connecting");
    clearTimeout(reconnectTimer);
    reconnectTimer = setTimeout(() => {
      if (socket && socket.connected && streamIdRef != null) {
        console.log("[StreamHub Live] viewer: requesting a fresh offer (reconnect attempt", reconnectAttempts, ")");
        socket.emit("join-stream", { stream_id: streamIdRef, role: "viewer" });
      }
    }, 1500 * reconnectAttempts);
  }

  async function watch(streamId) {
    streamIdRef = streamId;
    const remoteVideo = document.getElementById("remoteVideo");

    if (typeof io === "undefined") {
      console.error("[StreamHub Live] Socket.IO client failed to load (cdn.socket.io blocked?).");
      setStatus("Couldn't load the live-video library. Check your network/ad-blocker and reload.", true);
      setPill("Error", "error");
      return;
    }

    const iceConfig = await window.shLiveRTC.getIceConfig();
    socket = window.shLiveRTC.connectSocket();

    setStatus("Connecting to stream…", true);
    setPill("Connecting", "connecting");
    console.log("[StreamHub Live] viewer: opening signaling socket…");

    let gotResponse = false;
    const stallTimer = setTimeout(() => {
      if (!gotResponse) {
        console.warn("[StreamHub Live] viewer: no response from server after 8s — signaling likely isn't reaching it.");
        setStatus(
          "Still connecting — the live server isn't responding. If this keeps happening, the site owner needs to check that the server is running with WebSocket support (see README).",
          true
        );
        setPill("No response", "error");
      }
    }, 8000);

    socket.on("connect", () => {
      console.log("[StreamHub Live] viewer: socket connected, sid =", socket.id);
      socket.emit("join-stream", { stream_id: streamId, role: "viewer" });
    });

    socket.on("connect_error", (err) => {
      console.error("[StreamHub Live] viewer: socket connect_error:", err && err.message);
      setStatus("Can't reach the live server (connection error). Try reloading in a moment.", true);
      setPill("Connection error", "error");
    });

    socket.on("broadcaster-unavailable", () => {
      gotResponse = true;
      clearTimeout(stallTimer);
      console.log("[StreamHub Live] viewer: server says broadcaster isn't connected yet.");
      setStatus("Waiting for the streamer to come online…", true);
      setPill("Waiting for streamer", "connecting");
    });

    socket.on("webrtc-offer", async ({ from_sid, sdp }) => {
      gotResponse = true;
      clearTimeout(stallTimer);
      console.log("[StreamHub Live] viewer: got offer from broadcaster, negotiating…");
      if (pc) pc.close();
      pc = new RTCPeerConnection(iceConfig);

      pc.ontrack = (e) => {
        console.log("[StreamHub Live] viewer: received remote track — attaching to <video>.");
        remoteVideo.srcObject = e.streams[0];
        setStatus(null, false);
        setPill("Live", "live");
        reconnectAttempts = 0;
      };
      pc.onicecandidate = (e) => {
        if (e.candidate) {
          socket.emit("webrtc-ice-candidate", { to_sid: from_sid, candidate: e.candidate });
        }
      };
      pc.onconnectionstatechange = () => {
        console.log("[StreamHub Live] viewer: peer connection state =", pc.connectionState);
        if (pc.connectionState === "failed" || pc.connectionState === "disconnected") {
          if (!manuallyEnded) {
            setStatus("Connection interrupted — reconnecting…", true);
            scheduleReconnect();
          }
        }
      };

      await pc.setRemoteDescription(sdp);
      const answer = await pc.createAnswer();
      await pc.setLocalDescription(answer);
      socket.emit("webrtc-answer", { to_sid: from_sid, sdp: pc.localDescription });
    });

    socket.on("webrtc-ice-candidate", async ({ candidate }) => {
      if (pc && candidate) {
        try {
          await pc.addIceCandidate(candidate);
        } catch (err) {
          console.warn("StreamHub live: failed to add ICE candidate", err);
        }
      }
    });

    socket.on("broadcaster-left", () => {
      manuallyEnded = true;
      clearTimeout(reconnectTimer);
      setStatus("The stream has ended.", true);
      setPill("Ended", "ended");
      if (pc) {
        pc.close();
        pc = null;
      }
      remoteVideo.srcObject = null;
    });

    socket.on("viewer-count", ({ count }) => {
      const el = document.getElementById("liveViewerCount");
      if (el) el.textContent = count;
    });

    window.addEventListener("beforeunload", () => {
      socket.emit("leave-stream", { stream_id: streamId });
    });
  }

  window.streamHubWatch = { watch };
})();
