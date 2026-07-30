/*
 * StreamHub Live — real-time AI background blur / replacement in the browser.
 * Uses MediaPipe Selfie Segmentation (loaded via CDN in live.html / watch_live.html).
 * No physical green screen required.
 */
(function () {
  const PRESET_COLORS = {
    "office": "#e3ded1",
    "classroom": "#d8d0b8",
    "coding-room": "#101820",
    "studio": "#1e1e1e",
    "nature": "#3c9650",
    "beach": "#e6c98a",
    "space": "#05010f",
    "city": "#33414f",
    "library": "#5a4a2c",
    "coffee-shop": "#6b4b3a",
    "green-screen": "#00ff00",
  };

  let camera = null;
  let selfieSeg = null;
  let currentBg = "none";
  let canvasCtx = null;
  let videoEl = null;
  let canvasEl = null;
  let cameraStarted = false;

  // --- WebRTC broadcasting state (fan-out to each connected viewer) ---
  let outboundStream = null;
  let socket = null;
  let iceConfig = { iceServers: [{ urls: "stun:stun.l.google.com:19302" }] };
  const peerConnections = new Map(); // viewerSid -> RTCPeerConnection
  let broadcastStreamId = null;
  let isBroadcasting = false;

  function onResults(results) {
    if (!canvasCtx) return;
    const w = canvasEl.width, h = canvasEl.height;
    canvasCtx.save();
    canvasCtx.clearRect(0, 0, w, h);

    if (currentBg === "none") {
      canvasCtx.drawImage(results.image, 0, 0, w, h);
      canvasCtx.restore();
      return;
    }

    canvasCtx.drawImage(results.segmentationMask, 0, 0, w, h);
    canvasCtx.globalCompositeOperation = "source-in";
    canvasCtx.drawImage(results.image, 0, 0, w, h);

    canvasCtx.globalCompositeOperation = "destination-over";
    if (currentBg === "blur") {
      canvasCtx.filter = "blur(12px)";
      canvasCtx.drawImage(results.image, 0, 0, w, h);
      canvasCtx.filter = "none";
    } else {
      canvasCtx.fillStyle = PRESET_COLORS[currentBg] || "#141414";
      canvasCtx.fillRect(0, 0, w, h);
    }
    canvasCtx.restore();
  }

  async function start(initialBg) {
    currentBg = initialBg || "none";
    videoEl = document.getElementById("inputVideo");
    canvasEl = document.getElementById("outputCanvas");
    canvasEl.width = 960;
    canvasEl.height = 540;
    canvasCtx = canvasEl.getContext("2d");

    if (!selfieSeg) {
      selfieSeg = new SelfieSegmentation({
        locateFile: (file) =>
          `https://cdn.jsdelivr.net/npm/@mediapipe/selfie_segmentation/${file}`,
      });
      selfieSeg.setOptions({ modelSelection: 1 });
      selfieSeg.onResults(onResults);
    }

    if (!camera) {
      camera = new Camera(videoEl, {
        onFrame: async () => {
          await selfieSeg.send({ image: videoEl });
        },
        width: 960,
        height: 540,
      });
    }
    await camera.start();
    cameraStarted = true;
  }

  function setBackground(bg) {
    currentBg = bg;
  }

  function stop() {
    if (camera) camera.stop();
    cameraStarted = false;
  }

  // Opens the signaling socket, grabs the filtered canvas (+ mic audio) as a
  // real MediaStream, and creates one RTCPeerConnection per viewer that joins
  // — that's the piece that was missing before, which is why other viewers
  // only ever saw a placeholder.
  async function broadcast(streamId) {
    try {
      if (!cameraStarted) {
        await start(currentBg);
      }
      broadcastStreamId = streamId;

      outboundStream = canvasEl.captureStream(30);
      try {
        const micStream = await navigator.mediaDevices.getUserMedia({ audio: true });
        micStream.getAudioTracks().forEach((track) => outboundStream.addTrack(track));
      } catch (err) {
        console.warn("StreamHub live: mic unavailable, broadcasting video only.", err);
      }
    } catch (err) {
      console.error("[StreamHub Live] broadcaster: failed to start camera/canvas capture:", err);
      const friendly = (err && err.name === "NotAllowedError")
        ? "Camera/microphone access was blocked. Allow camera access for this site and try again."
        : (err && err.name === "NotFoundError")
          ? "No camera was found. Connect a camera and try again."
          : "Couldn't start the camera feed — check camera permissions and reload.";
      setBroadcastStatus(friendly, "error");
      return;
    }

    iceConfig = await window.shLiveRTC.getIceConfig();
    socket = window.shLiveRTC.connectSocket();
    setBroadcastStatus("Connecting…", "connecting");

    socket.on("connect", () => {
      console.log("[StreamHub Live] broadcaster: socket connected, sid =", socket.id);
      isBroadcasting = true;
      setBroadcastStatus("Live — waiting for viewers", "live");
      socket.emit("join-stream", { stream_id: streamId, role: "broadcaster" });
    });

    socket.on("connect_error", (err) => {
      console.error("[StreamHub Live] broadcaster: socket connect_error:", err && err.message);
      setBroadcastStatus("Signaling server unreachable — viewers can't connect. Check server WebSocket config.", "error");
    });

    socket.on("viewer-joined", async ({ viewer_sid }) => {
      console.log("[StreamHub Live] broadcaster: viewer joined, sid =", viewer_sid);
      const pc = createPeerConnection(viewer_sid);
      outboundStream.getTracks().forEach((track) => pc.addTrack(track, outboundStream));
      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);
      socket.emit("webrtc-offer", { to_sid: viewer_sid, sdp: pc.localDescription });
    });

    socket.on("webrtc-answer", async ({ from_sid, sdp }) => {
      const pc = peerConnections.get(from_sid);
      if (pc) await pc.setRemoteDescription(sdp);
    });

    socket.on("webrtc-ice-candidate", async ({ from_sid, candidate }) => {
      const pc = peerConnections.get(from_sid);
      if (pc && candidate) {
        try {
          await pc.addIceCandidate(candidate);
        } catch (err) {
          console.warn("StreamHub live: failed to add ICE candidate", err);
        }
      }
    });

    socket.on("viewer-left", ({ viewer_sid }) => {
      const pc = peerConnections.get(viewer_sid);
      if (pc) {
        pc.close();
        peerConnections.delete(viewer_sid);
      }
    });

    socket.on("viewer-count", ({ count }) => {
      const el = document.getElementById("liveViewerCount");
      if (el) el.textContent = count;
      setBroadcastStatus(count > 0 ? `Live — ${count} viewer(s) watching` : "Live — waiting for viewers", "live");
    });

    window.addEventListener("beforeunload", (e) => {
      if (socket) socket.emit("leave-stream", { stream_id: broadcastStreamId });
      if (isBroadcasting) {
        e.preventDefault();
        e.returnValue = "You're still live. Leaving this page will end your stream for viewers.";
        return e.returnValue;
      }
    });
  }

  function createPeerConnection(viewerSid) {
    const pc = new RTCPeerConnection(iceConfig);
    pc.onicecandidate = (e) => {
      if (e.candidate && socket) {
        socket.emit("webrtc-ice-candidate", { to_sid: viewerSid, candidate: e.candidate });
      }
    };
    pc.onconnectionstatechange = () => {
      console.log("[StreamHub Live] broadcaster: peer", viewerSid, "connection state =", pc.connectionState);
      if (["failed", "closed", "disconnected"].includes(pc.connectionState)) {
        peerConnections.delete(viewerSid);
      }
    };
    peerConnections.set(viewerSid, pc);
    return pc;
  }

  function setBroadcastStatus(text, state) {
    const el = document.getElementById("broadcastStatus");
    if (el) el.textContent = text;
    const pill = document.getElementById("connectionPill");
    const label = document.getElementById("connectionPillText");
    if (label) label.textContent = text;
    if (pill && state) pill.className = "sh-status-pill is-" + state;
    console.log("[StreamHub Live] broadcaster status:", text);
  }

  function stopBroadcast() {
    isBroadcasting = false;
    peerConnections.forEach((pc) => pc.close());
    peerConnections.clear();
    if (socket) {
      socket.emit("leave-stream", { stream_id: broadcastStreamId });
      socket.disconnect();
      socket = null;
    }
  }

  window.streamHubLive = { start, setBackground, stop, broadcast, stopBroadcast };
})();
