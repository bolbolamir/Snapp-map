const SAMPLE_RATE = 48_000;
const FRAME_SAMPLES = 960;
const FRAME_MICROSECONDS = 20_000;
const BITRATE = 32_000;

const ui = {
  cityBadge: document.querySelector("#cityBadge"),
  mapEmpty: document.querySelector("#mapEmpty"),
  mapNotice: document.querySelector("#mapNotice"),
  mapNoticeText: document.querySelector("#mapNoticeText"),
  mapKeyForm: document.querySelector("#mapKeyForm"),
  mapKeyInput: document.querySelector("#mapKeyInput"),
  sourceLabel: document.querySelector("#sourceLabel"),
  sourceCoords: document.querySelector("#sourceCoords"),
  destinationLabel: document.querySelector("#destinationLabel"),
  destinationCoords: document.querySelector("#destinationCoords"),
  routeState: document.querySelector("#routeState"),
  candidatePanel: document.querySelector("#candidatePanel"),
  candidateTitle: document.querySelector("#candidateTitle"),
  candidateList: document.querySelector("#candidateList"),
  finalCard: document.querySelector("#finalCard"),
  finalIcon: document.querySelector("#finalIcon"),
  finalTitle: document.querySelector("#finalTitle"),
  finalText: document.querySelector("#finalText"),
  currentStep: document.querySelector("#currentStep"),
  messages: document.querySelector("#messages"),
  startCall: document.querySelector("#startCall"),
  muteCall: document.querySelector("#muteCall"),
  endCall: document.querySelector("#endCall"),
  voicePulse: document.querySelector("#voicePulse"),
  voiceStatus: document.querySelector("#voiceStatus"),
  voiceHint: document.querySelector("#voiceHint"),
  micMeter: document.querySelector("#micMeter"),
  micLevel: document.querySelector("#micLevel"),
  packetCount: document.querySelector("#packetCount"),
  toolDot: document.querySelector("#toolDot"),
  toolStatus: document.querySelector("#toolStatus"),
  sessionCode: document.querySelector("#sessionCode"),
};

const state = {
  city: "",
  source: null,
  destination: null,
  candidates: [],
  candidateRole: "source",
  route: [],
  phase: "city",
  completed: null,
};

let map = null;
let mapLayers = [];
let mapSocket = null;
let callSocket = null;
let callSessionId = "";
let mediaStream = null;
let audioContext = null;
let encoder = null;
let decoder = null;
let micSource = null;
let micTap = null;
let micSink = null;
let micCarry = new Float32Array(0);
let micTimestamp = 0;
let decodeTimestamp = 0;
let playAt = 0;
let packetCount = 0;
let micRms = 0;
let meterTimer = null;
let pingTimer = null;
let muted = false;
let ending = false;
const playbackSources = new Set();
const transcriptParts = { ai: [], caller: [] };

function faNumber(value) {
  return Number(value).toLocaleString("fa-IR");
}

function setVoiceState(kind, title, hint = "") {
  ui.voicePulse.dataset.state = kind;
  ui.voiceStatus.textContent = title;
  if (hint) ui.voiceHint.textContent = hint;
}

function setToolStatus(text, live = false) {
  ui.toolStatus.textContent = text;
  ui.toolDot.classList.toggle("live", live);
}

function appendMessage(role, text) {
  const clean = String(text || "").trim();
  if (!clean) return;
  const article = document.createElement("article");
  article.className = `message ${role}`;
  if (role === "assistant") {
    const avatar = document.createElement("span");
    avatar.className = "avatar";
    avatar.textContent = "S";
    article.append(avatar);
  }
  const bubble = document.createElement("div");
  bubble.className = "bubble";
  const paragraph = document.createElement("p");
  paragraph.textContent = clean;
  bubble.append(paragraph);
  article.append(bubble);
  ui.messages.append(article);
  ui.messages.scrollTop = ui.messages.scrollHeight;
}

function updateTranscript(message) {
  const role = message.role === "caller" ? "caller" : "ai";
  if (message.final) {
    const text = transcriptParts[role].join("").trim();
    transcriptParts[role] = [];
    if (text) appendMessage(role === "ai" ? "assistant" : "caller", text);
    if (role === "ai" && callSocket?.readyState === WebSocket.OPEN) {
      setVoiceState("live", "میکروفن روشن است", "پاسخ‌تان را بفرمایید.");
    }
  } else if (message.text) {
    transcriptParts[role].push(message.text);
    if (role === "ai") setVoiceState("live", "دستیار در حال صحبت است");
    else setVoiceState("live", "صدای شما دریافت می‌شود");
  }
}

const phaseOrder = ["city", "source", "destination", "route", "done"];
const phaseTitles = {
  city: "شروع تماس و دریافت شهر",
  source: "انتخاب مبدأ روی نقشه",
  destination: "انتخاب مقصد روی نقشه",
  route: "تأیید مبدأ و مقصد",
  done: "نتیجه نهایی سفر",
};

function renderSteps() {
  const current = phaseOrder.indexOf(state.phase);
  document.querySelectorAll("#rideSteps li").forEach((item, index) => {
    item.classList.toggle("complete", index < current);
    item.classList.toggle("active", index === current);
  });
  ui.currentStep.textContent = phaseTitles[state.phase] || phaseTitles.city;
}

function coordinateText(place) {
  return place ? `${place.lat.toFixed(6)}, ${place.lng.toFixed(6)}` : "";
}

function renderSummary() {
  ui.cityBadge.textContent = state.city ? `نقشه ${state.city}` : "نمای ایران";
  ui.sourceLabel.textContent = state.source?.label || "در گفتگو مشخص می‌شود";
  ui.sourceCoords.textContent = coordinateText(state.source);
  ui.destinationLabel.textContent = state.destination?.label || "هنوز انتخاب نشده";
  ui.destinationCoords.textContent = coordinateText(state.destination);

  if (state.completed !== null) {
    ui.routeState.textContent = state.completed ? "ثبت‌شده" : "ثبت‌نشده";
  } else if (state.route.length > 1) {
    ui.routeState.textContent = "منتظر تأیید نهایی";
  } else if (state.source && state.destination) {
    ui.routeState.textContent = "در حال ساخت مسیر";
  } else if (state.source) {
    ui.routeState.textContent = "در انتظار مقصد";
  } else {
    ui.routeState.textContent = "در انتظار مبدأ";
  }

  ui.candidateList.replaceChildren();
  ui.candidatePanel.hidden = state.candidates.length === 0;
  ui.candidateTitle.textContent = state.candidateRole === "destination"
    ? "گزینه‌های مقصد روی نقشه"
    : "گزینه‌های مبدأ روی نقشه";
  state.candidates.forEach((candidate, index) => {
    const card = document.createElement("article");
    card.className = "candidate-card";
    const number = document.createElement("b");
    number.textContent = faNumber(index + 1);
    const label = document.createElement("strong");
    label.textContent = candidate.label;
    const coords = document.createElement("code");
    coords.textContent = coordinateText(candidate);
    card.append(number, label, coords);
    ui.candidateList.append(card);
  });

  ui.finalCard.hidden = state.completed === null;
  ui.finalCard.classList.toggle("rejected", state.completed === false);
  if (state.completed !== null) {
    ui.finalIcon.textContent = state.completed ? "✓" : "×";
    ui.finalTitle.textContent = state.completed ? "سفر با موفقیت ثبت شد" : "سفر ثبت نشد";
    ui.finalText.textContent = state.completed
      ? "مبدأ، مقصد و مسیر نهایی برای ادامه فرایند آماده‌اند."
      : "طبق درخواست مسافر، این مسیر ثبت نشد.";
  }
  renderSteps();
}

function clearMapLayers() {
  if (!map) return;
  mapLayers.forEach((layer) => map.removeLayer(layer));
  mapLayers = [];
}

function addMarker(place, kind, number = "") {
  if (!map || !place) return null;
  const letter = kind === "source" ? "م" : kind === "destination" ? "د" : faNumber(number);
  const size = kind === "candidate" ? [25, 31] : [34, 42];
  const marker = L.marker([place.lat, place.lng], {
    icon: L.divIcon({
      className: "",
      html: `<span class="ride-marker ${kind}"><b>${letter}</b></span>`,
      iconSize: size,
      iconAnchor: kind === "candidate" ? [12, 28] : [17, 39],
    }),
  });
  const tooltip = document.createElement("span");
  tooltip.textContent = place.label;
  marker.bindTooltip(tooltip, { direction: "top", offset: [0, -24] });
  marker.addTo(map);
  mapLayers.push(marker);
  return [place.lat, place.lng];
}

function renderMap() {
  if (!map) return;
  clearMapLayers();
  const bounds = [];
  const sourcePoint = addMarker(state.source, "source");
  if (sourcePoint) bounds.push(sourcePoint);
  const destinationPoint = addMarker(state.destination, "destination");
  if (destinationPoint) bounds.push(destinationPoint);
  state.candidates.forEach((candidate, index) => {
    const point = addMarker(candidate, "candidate", index + 1);
    if (point) bounds.push(point);
  });
  if (state.route.length > 1) {
    const points = state.route.map((point) => [point.lat, point.lng]);
    const shadow = L.polyline(points, {
      color: "#fff", weight: 10, opacity: .82, lineCap: "round", lineJoin: "round",
    }).addTo(map);
    const route = L.polyline(points, {
      color: "#00b862", weight: 6, opacity: .96, lineCap: "round", lineJoin: "round",
    }).addTo(map);
    mapLayers.push(shadow, route);
    bounds.push(...points);
  }
  ui.mapEmpty.hidden = bounds.length > 0;
  if (bounds.length > 1) map.fitBounds(bounds, { padding: [70, 70], maxZoom: 16 });
  else if (bounds.length === 1) map.setView(bounds[0], 16);
  else map.setView([32.4279, 53.688], 5, { animate: false });
}

function handleMapEvent(event) {
  if (event.type === "candidates") {
    state.city = event.city || state.city;
    state.candidateRole = event.role === "destination" ? "destination" : "source";
    state.candidates = event.candidates || [];
    state.phase = state.candidateRole;
    setToolStatus(`${faNumber(state.candidates.length)} گزینه آدرس پیدا شد`, true);
  } else if (event.type === "selected") {
    const selected = {
      id: event.id,
      label: event.label,
      provider: event.provider,
      lat: Number(event.lat),
      lng: Number(event.lng),
    };
    if (event.role === "destination") {
      state.destination = selected;
      state.phase = "route";
      setToolStatus("مقصد نهایی انتخاب شد", true);
    } else {
      state.source = selected;
      state.phase = "destination";
      setToolStatus("مبدأ نهایی انتخاب شد", true);
    }
    state.candidates = [];
  } else if (event.type === "route") {
    state.route = event.path || [];
    state.phase = "route";
    setToolStatus("مسیر رانندگی روی نقشه آماده است", true);
  } else if (event.type === "completed") {
    state.completed = Boolean(event.accepted);
    state.phase = "done";
    setToolStatus(state.completed ? "فرایند ثبت سفر کامل شد" : "سفر طبق درخواست ثبت نشد", true);
  }
  renderSummary();
  renderMap();
}

function showMapSetup(message) {
  ui.mapNoticeText.textContent = message;
  ui.mapNotice.hidden = false;
}

async function initMap(enteredKey = "") {
  try {
    const response = await fetch("/api/config");
    const config = await response.json();
    const stored = localStorage.getItem("neshanWebMapKey") || "";
    const key = enteredKey || config.neshanMapKey || stored;
    if (!key.startsWith("web.")) {
      showMapSetup("برای نمایش نقشه، NESHAN_MAP_KEY باید از نوع web.* باشد.");
      return;
    }
    if (!window.L) throw new Error("کتابخانه نقشه نشان بارگذاری نشد.");
    map?.remove();
    map = new L.Map("map", {
      key,
      maptype: "neshan",
      poi: true,
      traffic: false,
      center: [32.4279, 53.688],
      zoom: 5,
      zoomControl: true,
    });
    localStorage.setItem("neshanWebMapKey", key);
    ui.mapNotice.hidden = true;
    renderMap();
  } catch (error) {
    showMapSetup(`${error.message} یک کلید web.* معتبر وارد کنید.`);
  }
}

function openMapSocket(sessionId) {
  const scheme = location.protocol === "https:" ? "wss" : "ws";
  mapSocket = new WebSocket(`${scheme}://${location.host}/api/map/${encodeURIComponent(sessionId)}`);
  mapSocket.addEventListener("message", ({ data }) => {
    try { handleMapEvent(JSON.parse(data)); }
    catch (error) { console.error("Invalid map event", error); }
  });
  mapSocket.addEventListener("error", () => setToolStatus("ارتباط نقشه قطع شد"));
  return new Promise((resolve, reject) => {
    mapSocket.addEventListener("open", resolve, { once: true });
    mapSocket.addEventListener("error", () => reject(new Error("اتصال نقشه برقرار نشد")), { once: true });
  });
}

function stopPlayback() {
  playbackSources.forEach((source) => {
    try { source.stop(); } catch {}
    source.disconnect();
  });
  playbackSources.clear();
  playAt = audioContext?.currentTime || 0;
}

async function prepareAudio() {
  if (!globalThis.AudioEncoder || !globalThis.AudioDecoder || !globalThis.AudioData) {
    throw new Error("این مرورگر WebCodecs و Opus را پشتیبانی نمی‌کند؛ از Chrome جدید استفاده کنید.");
  }
  mediaStream = await navigator.mediaDevices.getUserMedia({
    audio: {
      channelCount: 1,
      sampleRate: SAMPLE_RATE,
      echoCancellation: true,
      noiseSuppression: true,
      autoGainControl: true,
    },
  });
  audioContext = new AudioContext({ sampleRate: SAMPLE_RATE, latencyHint: "interactive" });
  await audioContext.resume();

  decoder = new AudioDecoder({
    output: (frame) => {
      const buffer = audioContext.createBuffer(1, frame.numberOfFrames, frame.sampleRate);
      const pcm = new Float32Array(frame.numberOfFrames);
      frame.copyTo(pcm, { planeIndex: 0, format: "f32-planar" });
      buffer.copyToChannel(pcm, 0);
      const source = audioContext.createBufferSource();
      source.buffer = buffer;
      source.connect(audioContext.destination);
      const at = Math.max(playAt, audioContext.currentTime + .025);
      source.start(at);
      playAt = at + buffer.duration;
      playbackSources.add(source);
      source.addEventListener("ended", () => {
        playbackSources.delete(source);
        source.disconnect();
      });
      frame.close();
    },
    error: (error) => console.warn("Opus decode failed", error),
  });
  decoder.configure({ codec: "opus", sampleRate: SAMPLE_RATE, numberOfChannels: 1 });

  const config = {
    codec: "opus",
    sampleRate: SAMPLE_RATE,
    numberOfChannels: 1,
    bitrate: BITRATE,
    opus: { frameDuration: FRAME_MICROSECONDS },
  };
  const support = await AudioEncoder.isConfigSupported(config);
  if (!support.supported) throw new Error("رمزگذاری Opus در این مرورگر فعال نیست.");
  encoder = new AudioEncoder({
    output: (chunk) => {
      if (callSocket?.readyState !== WebSocket.OPEN || muted) return;
      const bytes = new Uint8Array(chunk.byteLength);
      chunk.copyTo(bytes);
      callSocket.send(bytes);
      packetCount += 1;
    },
    error: (error) => setVoiceState("error", "خطای ارسال صدا", error.message),
  });
  encoder.configure(config);

  micSource = audioContext.createMediaStreamSource(mediaStream);
  micTap = audioContext.createScriptProcessor(4096, 1, 1);
  micSink = audioContext.createGain();
  micSink.gain.value = 0;
  micTap.onaudioprocess = ({ inputBuffer }) => {
    const input = inputBuffer.getChannelData(0);
    const pending = new Float32Array(micCarry.length + input.length);
    pending.set(micCarry);
    pending.set(input, micCarry.length);
    let offset = 0;
    for (; offset + FRAME_SAMPLES <= pending.length; offset += FRAME_SAMPLES) {
      const slice = new Float32Array(pending.subarray(offset, offset + FRAME_SAMPLES));
      const data = new AudioData({
        format: "f32-planar",
        sampleRate: SAMPLE_RATE,
        numberOfFrames: FRAME_SAMPLES,
        numberOfChannels: 1,
        timestamp: micTimestamp,
        data: slice.buffer,
      });
      micTimestamp += FRAME_MICROSECONDS;
      try { if (!muted) encoder.encode(data); }
      finally { data.close(); }
    }
    micCarry = pending.slice(offset);
    let sum = 0;
    for (let index = 0; index < input.length; index += 1) sum += input[index] ** 2;
    micRms = Math.sqrt(sum / input.length);
  };
  micSource.connect(micTap);
  micTap.connect(micSink);
  micSink.connect(audioContext.destination);
  ui.micMeter.hidden = false;
  meterTimer = setInterval(() => {
    ui.micLevel.style.width = `${Math.min(100, micRms * 650)}%`;
    ui.packetCount.textContent = `${faNumber(packetCount)} بسته`;
  }, 150);
}

function handleCallMessage(event) {
  if (typeof event.data !== "string") {
    if (decoder?.state === "configured") {
      decoder.decode(new EncodedAudioChunk({
        type: "key",
        timestamp: decodeTimestamp,
        duration: FRAME_MICROSECONDS,
        data: event.data,
      }));
      decodeTimestamp += FRAME_MICROSECONDS;
    }
    return;
  }
  let message;
  try { message = JSON.parse(event.data); }
  catch { return; }
  if (message.type === "transcript") updateTranscript(message);
  else if (message.type === "tool") {
    const names = {
      search_address: "جست‌وجوی آدرس روی نقشه",
      select_candidate: "ثبت نقطه انتخاب‌شده",
      complete_ride: "نهایی‌کردن درخواست سفر",
    };
    setToolStatus(`${names[message.name] || message.name} · ${message.status || "در حال اجرا"}`, true);
  } else if (message.type === "interrupt") {
    stopPlayback();
    setVoiceState("live", "صحبت دستیار متوقف شد", "ادامه دهید؛ صدای شما دریافت می‌شود.");
  }
}

async function cleanupCall() {
  clearInterval(pingTimer);
  clearInterval(meterTimer);
  pingTimer = null;
  meterTimer = null;
  stopPlayback();
  micTap?.disconnect();
  micSource?.disconnect();
  micSink?.disconnect();
  micTap = micSource = micSink = null;
  encoder?.close();
  decoder?.close();
  encoder = decoder = null;
  mediaStream?.getTracks().forEach((track) => track.stop());
  mediaStream = null;
  if (audioContext && audioContext.state !== "closed") await audioContext.close();
  audioContext = null;
  mapSocket?.close();
  mapSocket = null;
  callSocket = null;
  ui.micMeter.hidden = true;
  ui.muteCall.hidden = true;
  ui.endCall.hidden = true;
  ui.startCall.hidden = false;
  ui.startCall.disabled = false;
  muted = false;
}

async function startCall() {
  if (callSocket || ui.startCall.disabled) return;
  ui.startCall.disabled = true;
  setVoiceState("live", "در حال آماده‌سازی تماس…", "توکن امن و کانال نقشه ساخته می‌شود.");
  try {
    const clientSessionId = crypto.randomUUID();
    const response = await fetch("/api/call/session", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ clientSessionId }),
    });
    const session = await response.json();
    if (!response.ok) throw new Error(session.detail || "ساخت تماس Zoip ممکن نشد.");
    callSessionId = session.sessionId;
    ui.sessionCode.textContent = callSessionId;
    await openMapSocket(callSessionId);
    setToolStatus("کانال نقشه به تماس متصل شد", true);
    await prepareAudio();

    const relayScheme = location.protocol === "https:" ? "wss" : "ws";
    const relayUrl = session.wsUrl.startsWith("ws")
      ? session.wsUrl
      : `${relayScheme}://${location.host}${session.wsUrl}`;
    callSocket = new WebSocket(relayUrl);
    callSocket.binaryType = "arraybuffer";
    await new Promise((resolve, reject) => {
      callSocket.addEventListener("open", resolve, { once: true });
      callSocket.addEventListener("error", () => reject(new Error("اتصال صوتی Zoip پذیرفته نشد.")), { once: true });
    });
    callSocket.addEventListener("message", handleCallMessage);
    callSocket.addEventListener("close", async () => {
      if (!ending) appendMessage("system", "تماس پایان یافت.");
      await cleanupCall();
      setVoiceState("idle", "تماس پایان یافت", "برای یک سفر جدید، تماس دیگری شروع کنید.");
      ending = false;
    });
    callSocket.addEventListener("error", () => setVoiceState("error", "ارتباط صوتی دچار خطا شد"));
    pingTimer = setInterval(() => {
      if (callSocket?.readyState === WebSocket.OPEN) callSocket.send(JSON.stringify({ type: "ping" }));
    }, 15_000);
    ui.startCall.hidden = true;
    ui.muteCall.hidden = false;
    ui.endCall.hidden = false;
    setVoiceState("live", `متصل به ${session.agentName || "دستیار اسنپ"}`, "صحبت کنید؛ رونوشت و نقشه زنده نمایش داده می‌شوند.");
  } catch (error) {
    console.error("Call startup failed", error);
    appendMessage("system", error.message || "تماس برقرار نشد.");
    await cleanupCall();
    setVoiceState("error", "تماس برقرار نشد", error.message || "تنظیمات Zoip را بررسی کنید.");
  }
}

function toggleMute() {
  if (!callSocket) return;
  muted = !muted;
  mediaStream?.getAudioTracks().forEach((track) => { track.enabled = !muted; });
  if (callSocket.readyState === WebSocket.OPEN) callSocket.send(JSON.stringify({ type: "mute" }));
  ui.muteCall.textContent = muted ? "روشن‌کردن میکروفن" : "قطع میکروفن";
  setVoiceState("live", muted ? "میکروفن قطع است" : "میکروفن روشن است");
}

function endCall() {
  if (!callSocket) return;
  ending = true;
  if (callSocket.readyState === WebSocket.OPEN) {
    callSocket.send(JSON.stringify({ type: "hangup" }));
    callSocket.close(1000, "passenger ended call");
  } else {
    callSocket.close();
  }
}

ui.startCall.addEventListener("click", startCall);
ui.muteCall.addEventListener("click", toggleMute);
ui.endCall.addEventListener("click", endCall);
ui.mapKeyForm.addEventListener("submit", (event) => {
  event.preventDefault();
  const key = ui.mapKeyInput.value.trim();
  if (!key.startsWith("web.")) showMapSetup("کلید Web SDK نشان باید با web. شروع شود.");
  else initMap(key);
});
addEventListener("pagehide", () => {
  if (callSocket?.readyState === WebSocket.OPEN) callSocket.send(JSON.stringify({ type: "hangup" }));
  callSocket?.close();
  mapSocket?.close();
});

function loadVisualPreview() {
  const preview = new URLSearchParams(location.search).get("preview");
  if (!preview) return;
  handleMapEvent({
    type: "candidates",
    role: "source",
    city: "تهران",
    candidates: [
      { id: "src-1", label: "میدان ونک، خیابان ولیعصر", provider: "parsimap", lat: 35.7575, lng: 51.4099 },
      { id: "src-2", label: "میدان ونک، خیابان ملاصدرا", provider: "neshan", lat: 35.7564, lng: 51.4121 },
      { id: "src-3", label: "بوستان آب و آتش، ونک", provider: "digikala", lat: 35.7547, lng: 51.4178 },
    ],
  });
  if (preview !== "final") return;
  handleMapEvent({ type: "selected", role: "source", id: "src-1", label: "میدان ونک، خیابان ولیعصر", provider: "parsimap", lat: 35.7575, lng: 51.4099 });
  handleMapEvent({
    type: "candidates",
    role: "destination",
    city: "تهران",
    candidates: [
      { id: "dst-1", label: "میدان آزادی، برج آزادی", provider: "neshan", lat: 35.6997, lng: 51.3376 },
      { id: "dst-2", label: "پایانه آزادی، ورودی شرقی", provider: "parsimap", lat: 35.7008, lng: 51.3344 },
    ],
  });
  handleMapEvent({ type: "selected", role: "destination", id: "dst-1", label: "میدان آزادی، برج آزادی", provider: "neshan", lat: 35.6997, lng: 51.3376 });
  handleMapEvent({
    type: "route",
    path: [
      { lat: 35.7575, lng: 51.4099 }, { lat: 35.7445, lng: 51.3980 },
      { lat: 35.7310, lng: 51.3820 }, { lat: 35.7170, lng: 51.3570 },
      { lat: 35.6997, lng: 51.3376 },
    ],
  });
  handleMapEvent({ type: "completed", accepted: true });
}

renderSummary();
loadVisualPreview();
addEventListener("load", () => initMap());
