const DEFAULT_API_URL = "http://127.0.0.1:8000";
const ASK_TIMEOUT_MS = 25000;
const INITIAL_WAIT_MS = 7000;
const SILENCE_TIMEOUT_MS = 2400;
const WAKE_DEBOUNCE_MS = 1000;
const WAKE_RESTART_DEBOUNCE_MS = 300;
const WATCHDOG_INTERVAL_MS = 2000;
const CAPTION_FADE_MS = 4000;

const WAKE_REGEX_PRIMARY =
  /\b((hey|hi|ok|okay|yo|hello|a)\s+)?(jarvis|jarves|javis|jarvies|jervais|garvis|jar\s*wish|jar\s*vs|jar\s*vis|charvis)\b/i;
const WAKE_REGEX_FALLBACK = /\b(hey|hi|ok|okay)\s+(service|travis|davis)\b/i;

const elements = {
  connDot: document.getElementById("connDot"),
  statusText: document.getElementById("statusText"),
  visionBadge: document.getElementById("visionBadge"),
  visionToggleBtn: document.getElementById("visionToggleBtn"),
  wakeToggleBtn: document.getElementById("wakeToggleBtn"),
  voiceToggleBtn: document.getElementById("voiceToggleBtn"),
  searchToggleBtn: document.getElementById("searchToggleBtn"),
  drawerToggleBtn: document.getElementById("drawerToggleBtn"),
  closeDrawerBtn: document.getElementById("closeDrawerBtn"),
  hudDrawer: document.getElementById("hudDrawer"),
  apiUrlInput: document.getElementById("apiUrlInput"),
  saveApiUrlBtn: document.getElementById("saveApiUrlBtn"),
  sessionIdDisplay: document.getElementById("sessionIdDisplay"),
  refreshHistoryBtn: document.getElementById("refreshHistoryBtn"),
  clearLogBtn: document.getElementById("clearLogBtn"),
  terminalLog: document.getElementById("terminalLog"),
  atomBackCanvas: document.getElementById("atomBackCanvas"),
  atomFrontCanvas: document.getElementById("atomFrontCanvas"),
  reactorBtn: document.getElementById("reactorBtn"),
  liveCaptionBar: document.getElementById("liveCaptionBar"),
  captionSpeaker: document.getElementById("captionSpeaker"),
  captionText: document.getElementById("captionText"),
  confirmBar: document.getElementById("confirmBar"),
  confirmLabel: document.getElementById("confirmLabel"),
  safetyFields: document.getElementById("safetyFields"),
  confirmYesBtn: document.getElementById("confirmYesBtn"),
  confirmNoBtn: document.getElementById("confirmNoBtn"),
  commandForm: document.getElementById("commandForm"),
  promptInput: document.getElementById("promptInput"),
  micBtn: document.getElementById("micBtn"),
  sendBtn: document.getElementById("sendBtn"),
};

// Voice State Machine: IDLE_STOPPED | IDLE_WAKE | ACTIVE_LISTEN | THINKING | SPEAKING
const state = {
  apiUrl: localStorage.getItem("jarvis_api_url") || DEFAULT_API_URL,
  sessionId:
    localStorage.getItem("jarvis_session_id") ||
    `jarvis-${Math.random().toString(36).slice(2, 10)}`,
  visionEnabled: localStorage.getItem("jarvis_vision") !== "false",
  wakeEnabled: localStorage.getItem("jarvis_wake") === "true",
  ttsEnabled: localStorage.getItem("jarvis_tts") !== "false",
  webSearchEnabled: localStorage.getItem("jarvis_search") !== "false",

  voiceMode: "IDLE_STOPPED",
  hudStatus: "idle",
  isRecognitionRunning: false,
  isDispatching: false,
  recognitionLang: "en-IN",
  suppressOnEnd: false,
  wakeRestartTimer: null,
  lastWakeTimestamp: 0,
  commandStartResultIndex: 0,
  stripWakeAtIndex: -1,
  userHasInteracted: false,

  // Shared Web Audio Context & TTS Analyser (NO getUserMedia conflict)
  audioCtx: null,
  ttsAnalyser: null,
  ttsSourceNode: null,
  speechWaveBoost: 0,
  waveFade: 0,
  atomPhase: 0,
  currentSpeedMult: 1.0,

  captionFadeTimer: null,
  commandBuffer: "",
  sessionFinal: "",
  sessionInterim: "",
  initialWaitTimer: null,
  silenceTimer: null,
};

localStorage.setItem("jarvis_session_id", state.sessionId);
if (elements.apiUrlInput) elements.apiUrlInput.value = state.apiUrl;
if (elements.sessionIdDisplay) elements.sessionIdDisplay.textContent = state.sessionId;

// =============================================================================
// Shared AudioContext & First-Gesture Unlock
// =============================================================================
function getSharedAudioContext() {
  const AudioCtx = window.AudioContext || window.webkitAudioContext;
  if (!AudioCtx) return null;
  if (!state.audioCtx) {
    state.audioCtx = new AudioCtx();
  }
  if (state.audioCtx.state === "suspended") {
    state.audioCtx.resume().catch(() => {});
  }
  return state.audioCtx;
}

function handleFirstUserGesture() {
  state.userHasInteracted = true;
  getSharedAudioContext();
  if (
    state.wakeEnabled &&
    state.voiceMode === "IDLE_STOPPED" &&
    !state.isRecognitionRunning
  ) {
    enterIdleWake();
  }
}

document.addEventListener("pointerdown", handleFirstUserGesture, { passive: true });

function base64ToArrayBuffer(base64) {
  const binary = atob(base64);
  const len = binary.length;
  const bytes = new Uint8Array(len);
  for (let i = 0; i < len; i += 1) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes.buffer;
}

// =============================================================================
// Live Captions (Web Page Only)
// =============================================================================
function showLiveCaption(speaker, text, autoFade = false) {
  if (!elements.liveCaptionBar) return;
  if (state.captionFadeTimer) {
    clearTimeout(state.captionFadeTimer);
    state.captionFadeTimer = null;
  }
  elements.captionSpeaker.textContent = `${speaker}:`;
  elements.captionText.textContent = text;
  elements.liveCaptionBar.classList.toggle("user-speaking", speaker === "YOU");
  elements.liveCaptionBar.classList.remove("fade-out");

  if (autoFade) {
    scheduleCaptionFade();
  }
}

function scheduleCaptionFade() {
  if (state.captionFadeTimer) clearTimeout(state.captionFadeTimer);
  state.captionFadeTimer = setTimeout(() => {
    elements.liveCaptionBar?.classList.add("fade-out");
  }, CAPTION_FADE_MS);
}

// =============================================================================
// 60fps High-DPI 360-Degree 3D Holographic Blue Atom + Audio Wave Engine
// =============================================================================
const ORBIT_CONFIGS = [
  // Inner rings tightly hugging jarvis-icon.png (calm cinematic 3D drift)
  { rx: 1.12, ry: 0.34, rz: 0.25, vrx: 0.0012, vry: -0.0009, vrz: 0.0019, speed: 0.38, phase: 0.0, radiusScale: 0.24 },
  { rx: 1.05, ry: -0.62, rz: 1.18, vrx: -0.0011, vry: 0.0014, vrz: -0.0017, speed: -0.42, phase: 1.4, radiusScale: 0.30 },
  { rx: -0.92, ry: 0.68, rz: 2.05, vrx: 0.0015, vry: 0.0009, vrz: 0.0014, speed: 0.44, phase: 2.8, radiusScale: 0.36 },
  // Mid-viewport 3D energy rings
  { rx: 0.55, ry: 1.08, rz: -0.65, vrx: -0.0008, vry: -0.0013, vrz: -0.0015, speed: -0.32, phase: 4.1, radiusScale: 0.50 },
  { rx: -1.18, ry: -0.42, rz: 0.85, vrx: 0.0010, vry: -0.0011, vrz: 0.0013, speed: 0.28, phase: 5.2, radiusScale: 0.64 },
  // Wide outer 360-degree rings sweeping across the entire viewport
  { rx: 0.82, ry: -0.88, rz: -1.42, vrx: -0.0007, vry: 0.0010, vrz: -0.0011, speed: -0.22, phase: 0.9, radiusScale: 0.80 },
  { rx: -0.64, ry: 0.94, rz: 2.65, vrx: 0.0006, vry: -0.0008, vrz: 0.0010, speed: 0.19, phase: 3.6, radiusScale: 0.95 },
];

const QUANTUM_PARTICLES = Array.from({ length: 42 }, (_, idx) => ({
  angle: (idx / 42) * Math.PI * 2,
  radiusRatio: 0.22 + ((idx * 19) % 76) / 100,
  zTilt: (((idx * 37) % 100) - 50) / 50,
  speed: (idx % 2 === 0 ? 1 : -1) * (0.12 + ((idx * 13) % 20) / 100),
  size: 1.1 + ((idx * 7) % 16) / 10,
}));

function sizeCanvasHiDpi(canvas) {
  if (!canvas) return;
  const dpr = window.devicePixelRatio || 1;
  const width = window.innerWidth;
  const height = window.innerHeight;
  if (!width || !height) return;
  canvas.width = Math.round(width * dpr);
  canvas.height = Math.round(height * dpr);
  canvas.getContext("2d").setTransform(dpr, 0, 0, dpr, 0, 0);
}

function resizeAtomCanvases() {
  sizeCanvasHiDpi(elements.atomBackCanvas);
  sizeCanvasHiDpi(elements.atomFrontCanvas);
}

function projectPoint3D(x, y, z, rx, ry, rz, cx, cy, focal) {
  const y1 = y * Math.cos(rx) - z * Math.sin(rx);
  const z1 = y * Math.sin(rx) + z * Math.cos(rx);
  const x2 = x * Math.cos(ry) + z1 * Math.sin(ry);
  const z2 = -x * Math.sin(ry) + z1 * Math.cos(ry);
  const x3 = x2 * Math.cos(rz) - y1 * Math.sin(rz);
  const y3 = x2 * Math.sin(rz) + y1 * Math.cos(rz);
  const scale = focal / Math.max(80, focal - z2);
  return { sx: cx + x3 * scale, sy: cy + y3 * scale, z: z2, scale };
}

function renderAtomAndWaves() {
  const backCanvas = elements.atomBackCanvas;
  const frontCanvas = elements.atomFrontCanvas;
  if (!backCanvas || !frontCanvas) {
    requestAnimationFrame(renderAtomAndWaves);
    return;
  }

  const w = window.innerWidth;
  const h = window.innerHeight;
  if (!w || !h) {
    requestAnimationFrame(renderAtomAndWaves);
    return;
  }

  const backCtx = backCanvas.getContext("2d");
  const frontCtx = frontCanvas.getContext("2d");
  backCtx.clearRect(0, 0, w, h);
  frontCtx.clearRect(0, 0, w, h);

  let cx = w / 2;
  let cy = h / 2;
  let coreRadius = 88;
  if (elements.reactorBtn) {
    const rect = elements.reactorBtn.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      cx = rect.left + rect.width / 2;
      cy = rect.top + rect.height / 2;
      coreRadius = rect.width * 0.5;
    }
  }

  const fullRadius = Math.hypot(w, h) * 0.48;
  const focal = fullRadius * 2.6;

  const targetSpeedMult =
    state.hudStatus === "thinking"
      ? 1.7
      : state.hudStatus === "speaking"
        ? 1.4
        : state.hudStatus === "listening"
          ? 1.3
          : 1.0;

  state.currentSpeedMult += (targetSpeedMult - state.currentSpeedMult) * 0.05;
  const speedMult = state.currentSpeedMult;

  state.atomPhase += 0.016 * speedMult;
  state.speechWaveBoost *= 0.91;

  const isListening = state.voiceMode === "ACTIVE_LISTEN";
  const isSpeaking = state.voiceMode === "SPEAKING";
  const activeAudio = isSpeaking || isListening;
  state.waveFade += ((activeAudio ? 1 : 0) - state.waveFade) * (activeAudio ? 0.3 : 0.08);

  let freqData = null;
  let audioEnergy = 0;
  if (state.waveFade > 0.01 && isSpeaking && state.ttsAnalyser) {
    freqData = new Uint8Array(state.ttsAnalyser.frequencyBinCount);
    state.ttsAnalyser.getByteFrequencyData(freqData);
    let sum = 0;
    const sampleCount = Math.min(48, freqData.length);
    for (let i = 0; i < sampleCount; i += 1) sum += freqData[i];
    audioEnergy = Math.min(1, (sum / (sampleCount * 255)) * 1.85);
  } else if (isListening) {
    audioEnergy = Math.max(0.14, state.speechWaveBoost);
  }

  // Subtle 360-degree rotating holographic quantum particle field
  QUANTUM_PARTICLES.forEach((p, idx) => {
    const a = p.angle + state.atomPhase * p.speed;
    const r = fullRadius * p.radiusRatio;
    const proj = projectPoint3D(
      Math.cos(a) * r,
      Math.sin(a) * r,
      0,
      p.zTilt,
      p.zTilt * 0.6,
      state.atomPhase * 0.05,
      cx,
      cy,
      focal
    );
    const ctx = proj.z < 0 ? backCtx : frontCtx;
    const alpha = Math.max(0.12, Math.min(0.6, 0.35 + proj.z / (fullRadius * 2)));
    ctx.save();
    ctx.beginPath();
    ctx.arc(proj.sx, proj.sy, p.size * proj.scale, 0, Math.PI * 2);
    ctx.fillStyle = idx % 5 === 0 ? `rgba(160, 248, 255, ${alpha})` : `rgba(0, 210, 255, ${alpha})`;
    ctx.fill();
    ctx.restore();
  });

  // Draw 7 full 360-degree depth-sorted 3D orbital rings + plasma trails + electron nodes
  const steps = 72;
  ORBIT_CONFIGS.forEach((orb) => {
    orb.rx += orb.vrx * speedMult;
    orb.ry += orb.vry * speedMult;
    orb.rz += orb.vrz * speedMult;

    const r = Math.max(coreRadius + 24, fullRadius * orb.radiusScale);
    const spin = state.atomPhase * orb.speed + orb.phase;
    const dynamicRx = orb.rx;
    const dynamicRz = orb.rz;

    const pts = [];
    for (let i = 0; i <= steps; i += 1) {
      const a = (i / steps) * Math.PI * 2;
      pts.push(
        projectPoint3D(Math.cos(a) * r, Math.sin(a) * r, 0, dynamicRx, orb.ry, dynamicRz, cx, cy, focal)
      );
    }

    for (let i = 0; i < steps; i += 1) {
      const p0 = pts[i];
      const p1 = pts[i + 1];
      const avgZ = (p0.z + p1.z) * 0.5;
      const targetCtx = avgZ < 0 ? backCtx : frontCtx;
      const depthAlpha = Math.max(0.1, Math.min(0.75, 0.38 + avgZ / (r * 2)));

      targetCtx.save();
      targetCtx.beginPath();
      targetCtx.moveTo(p0.sx, p0.sy);
      targetCtx.lineTo(p1.sx, p1.sy);
      targetCtx.strokeStyle = isListening
        ? `rgba(0, 240, 255, ${depthAlpha})`
        : `rgba(36, 185, 255, ${depthAlpha})`;
      targetCtx.lineWidth = avgZ >= 0 ? 1.65 : 0.95;
      targetCtx.shadowColor = "rgba(0, 220, 255, 0.6)";
      targetCtx.shadowBlur = avgZ >= 0 ? 10 : 3;
      targetCtx.stroke();
      targetCtx.restore();
    }

    const electronAngle = spin;
    const trailSteps = 14;
    for (let t = 0; t < trailSteps; t += 1) {
      const a0 = electronAngle - t * 0.07 * Math.sign(orb.speed);
      const a1 = electronAngle - (t + 1) * 0.07 * Math.sign(orb.speed);
      const tp0 = projectPoint3D(Math.cos(a0) * r, Math.sin(a0) * r, 0, dynamicRx, orb.ry, dynamicRz, cx, cy, focal);
      const tp1 = projectPoint3D(Math.cos(a1) * r, Math.sin(a1) * r, 0, dynamicRx, orb.ry, dynamicRz, cx, cy, focal);
      const targetCtx = tp0.z < 0 ? backCtx : frontCtx;
      const trailAlpha = (1 - t / trailSteps) * 0.88;

      targetCtx.save();
      targetCtx.beginPath();
      targetCtx.moveTo(tp0.sx, tp0.sy);
      targetCtx.lineTo(tp1.sx, tp1.sy);
      targetCtx.strokeStyle = `rgba(140, 248, 255, ${trailAlpha})`;
      targetCtx.lineWidth = 2.8 * (1 - t / trailSteps);
      targetCtx.shadowColor = "#00f0ff";
      targetCtx.shadowBlur = 12;
      targetCtx.stroke();
      targetCtx.restore();
    }

    const ep = projectPoint3D(
      Math.cos(electronAngle) * r,
      Math.sin(electronAngle) * r,
      0,
      dynamicRx,
      orb.ry,
      dynamicRz,
      cx,
      cy,
      focal
    );
    const nodeCtx = ep.z < 0 ? backCtx : frontCtx;
    nodeCtx.save();
    nodeCtx.beginPath();
    nodeCtx.arc(ep.sx, ep.sy, 3.4 * ep.scale, 0, Math.PI * 2);
    nodeCtx.fillStyle = "#e8ffff";
    nodeCtx.shadowColor = "#00f0ff";
    nodeCtx.shadowBlur = 14;
    nodeCtx.fill();
    nodeCtx.restore();
  });

  // Circular audio waves around center jarvis-icon.png
  if (state.waveFade > 0.01) {
    const wavePoints = 72;
    const now = Date.now() * 0.012;

    backCtx.save();
    backCtx.globalAlpha = state.waveFade;

    backCtx.strokeStyle = "rgba(0, 240, 255, 0.95)";
    backCtx.shadowColor = "rgba(0, 240, 255, 0.85)";
    backCtx.shadowBlur = 16;
    backCtx.lineWidth = 2.4;

    backCtx.beginPath();
    for (let i = 0; i <= wavePoints; i += 1) {
      const angle = (i / wavePoints) * Math.PI * 2;
      const halfIdx = i <= wavePoints / 2 ? i : wavePoints - i;
      const ttsBin = freqData
        ? Math.min(1, (freqData[Math.min(freqData.length - 1, halfIdx)] / 255) * 1.9)
        : 0;
      const speechRipple = isListening
        ? (0.14 + state.speechWaveBoost * 0.86) *
          (0.45 + 0.55 * Math.abs(Math.sin(now + i * 0.42) * Math.cos(now * 0.5 - i * 0.2)))
        : 0;
      const bin = isSpeaking ? Math.max(ttsBin, 0.08) : speechRipple;
      const r = coreRadius + 6 + 36 * bin;
      const x = cx + Math.cos(angle) * r;
      const y = cy + Math.sin(angle) * r;
      if (i === 0) backCtx.moveTo(x, y);
      else backCtx.lineTo(x, y);
    }
    backCtx.closePath();
    backCtx.stroke();

    // Outer harmonic wave
    backCtx.beginPath();
    backCtx.strokeStyle = isSpeaking
      ? "rgba(255, 184, 48, 0.88)"
      : "rgba(92, 225, 255, 0.68)";
    backCtx.shadowColor = isSpeaking ? "rgba(255, 184, 48, 0.75)" : "#00f0ff";
    backCtx.lineWidth = 1.5;
    const baseOuter = coreRadius + 14 + audioEnergy * 24;
    for (let i = 0; i <= wavePoints; i += 1) {
      const angle = (i / wavePoints) * Math.PI * 2;
      const halfIdx = i <= wavePoints / 2 ? i : wavePoints - i;
      const rawBin = freqData
        ? Math.min(1, (freqData[Math.min(freqData.length - 1, (halfIdx + 6) % freqData.length)] / 255) * 1.7)
        : 0.25 + 0.35 * Math.abs(Math.sin(now * 0.8 - i * 0.3));
      const bin = isSpeaking ? Math.max(rawBin, audioEnergy * 0.6) : audioEnergy * rawBin;
      const r = baseOuter + 16 * bin;
      const x = cx + Math.cos(angle) * r;
      const y = cy + Math.sin(angle) * r;
      if (i === 0) backCtx.moveTo(x, y);
      else backCtx.lineTo(x, y);
    }
    backCtx.closePath();
    backCtx.stroke();
    backCtx.restore();
  }

  requestAnimationFrame(renderAtomAndWaves);
}

function startAtomAnimationLoop() {
  resizeAtomCanvases();
  requestAnimationFrame(renderAtomAndWaves);
}

window.addEventListener("resize", resizeAtomCanvases);
if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", startAtomAnimationLoop);
} else {
  startAtomAnimationLoop();
}

// =============================================================================
// UI & State Helpers
// =============================================================================
function syncToggleButtons() {
  elements.visionToggleBtn.setAttribute("aria-pressed", String(state.visionEnabled));
  elements.visionToggleBtn.textContent = `VISION: ${state.visionEnabled ? "ON" : "OFF"}`;
  elements.visionBadge.classList.toggle("off", !state.visionEnabled);
  elements.visionBadge.textContent = state.visionEnabled ? "VISION: ON" : "VISION: OFF";

  elements.wakeToggleBtn.setAttribute("aria-pressed", String(state.wakeEnabled));
  elements.wakeToggleBtn.textContent = `WAKE: ${state.wakeEnabled ? "ON" : "OFF"}`;

  elements.voiceToggleBtn.setAttribute("aria-pressed", String(state.ttsEnabled));
  elements.voiceToggleBtn.textContent = `TTS: ${state.ttsEnabled ? "ON" : "OFF"}`;

  elements.searchToggleBtn.setAttribute("aria-pressed", String(state.webSearchEnabled));
  elements.searchToggleBtn.textContent = `WEB: ${state.webSearchEnabled ? "ON" : "OFF"}`;
}

function setHudState(mode, subtitle) {
  state.hudStatus = mode;
  elements.reactorBtn?.setAttribute("data-state", mode);
  if (elements.statusText) elements.statusText.textContent = subtitle;
}

function appendLog(role, text, sources = []) {
  if (!elements.terminalLog) return;
  const entry = document.createElement("article");
  entry.className = `log-entry ${role}`;

  const meta = document.createElement("div");
  meta.className = "log-meta";
  const prefix =
    role === "user" ? "SIR>" : role === "assistant" ? "J.A.R.V.I.S.>" : "ALERT>";
  const timeStr = new Date().toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
  });
  meta.textContent = `[${timeStr}] ${prefix}`;

  const body = document.createElement("div");
  body.className = "log-body";
  body.textContent = text;
  entry.append(meta, body);

  if (Array.isArray(sources) && sources.length > 0) {
    const sourceRow = document.createElement("div");
    sourceRow.className = "log-sources";
    sources.forEach((src) => {
      const link = document.createElement("a");
      link.className = "source-pill";
      link.href = src.url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = src.title || "Source";
      sourceRow.appendChild(link);
    });
    entry.appendChild(sourceRow);
  }

  elements.terminalLog.appendChild(entry);
  elements.terminalLog.scrollTop = elements.terminalLog.scrollHeight;
}

function addSafetyFieldRow(label, value) {
  if (!elements.safetyFields || !value) return;
  const row = document.createElement("div");
  row.className = "safety-field-row";

  const keyEl = document.createElement("span");
  keyEl.className = "safety-field-key";
  keyEl.textContent = `${label}:`;

  const valEl = document.createElement("span");
  valEl.textContent = String(value);

  row.append(keyEl, valEl);
  elements.safetyFields.appendChild(row);
}

function setConfirmationBar(visible, riskLevel = "safety_protocol", safetyPreview = null) {
  elements.confirmBar.classList.toggle("hidden", !visible);
  if (elements.safetyFields) elements.safetyFields.innerHTML = "";
  if (!visible) return;

  elements.confirmBar.dataset.risk = riskLevel || "safety_protocol";
  elements.confirmLabel.textContent = "SAFETY PROTOCOL ENGAGED";
  elements.confirmYesBtn.textContent = "CONFIRM";
  elements.confirmNoBtn.textContent = "CANCEL";

  if (safetyPreview && typeof safetyPreview === "object") {
    if (safetyPreview.type === "EMAIL") {
      addSafetyFieldRow("To", safetyPreview.to);
      addSafetyFieldRow("Subject", safetyPreview.subject);
      addSafetyFieldRow("Body", safetyPreview.body);
    } else if (safetyPreview.type === "MESSAGE") {
      addSafetyFieldRow("To", safetyPreview.to);
      addSafetyFieldRow("Message", safetyPreview.message);
    } else if (safetyPreview.type === "DELETE") {
      addSafetyFieldRow("Target", safetyPreview.target_path);
    }
  }
}

// =============================================================================
// Audio Output: decodeAudioData -> AudioBufferSourceNode -> AnalyserNode
// =============================================================================
function stopAllAudioOutput() {
  if (state.ttsSourceNode) {
    try {
      state.ttsSourceNode.onended = null;
      state.ttsSourceNode.stop();
      state.ttsSourceNode.disconnect();
    } catch {}
    state.ttsSourceNode = null;
  }
  state.ttsAnalyser = null;
  window.speechSynthesis?.cancel();
  if (state.voiceMode === "SPEAKING") {
    state.voiceMode = state.wakeEnabled ? "IDLE_WAKE" : "IDLE_STOPPED";
  }
}

function playWakeChime() {
  try {
    const ctx = getSharedAudioContext();
    if (!ctx) return;
    const now = ctx.currentTime;
    [660, 990].forEach((freq, idx) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(freq, now + idx * 0.08);
      gain.gain.setValueAtTime(0.001, now + idx * 0.08);
      gain.gain.exponentialRampToValueAtTime(0.11, now + idx * 0.08 + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.001, now + idx * 0.08 + 0.16);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now + idx * 0.08);
      osc.stop(now + idx * 0.08 + 0.18);
    });
  } catch {}
}

function handleAfterJarvisSpeaks(autoListen = false) {
  state.ttsSourceNode = null;
  state.ttsAnalyser = null;
  scheduleCaptionFade();

  if (autoListen) {
    playWakeChime();
    setTimeout(() => {
      enterActiveListen();
    }, 150);
    return;
  }

  if (state.wakeEnabled) {
    enterIdleWake();
  } else {
    state.voiceMode = "IDLE_STOPPED";
    setHudState("idle", "STANDBY");
  }
}

function speakWithBrowserFallback(text, autoListen = false) {
  if (!("speechSynthesis" in window)) {
    handleAfterJarvisSpeaks(autoListen);
    return;
  }
  window.speechSynthesis.cancel();
  const utterance = new SpeechSynthesisUtterance(text);
  utterance.rate = 1.04;
  utterance.pitch = 0.95;
  const voices = window.speechSynthesis.getVoices();
  const preferred =
    voices.find((v) => /en-GB/i.test(v.lang)) ||
    voices.find((v) => /en/i.test(v.lang));
  if (preferred) utterance.voice = preferred;

  utterance.onstart = () => {
    state.voiceMode = "SPEAKING";
    setHudState("speaking", "SPEAKING");
  };
  utterance.onend = () => handleAfterJarvisSpeaks(autoListen);
  utterance.onerror = () => handleAfterJarvisSpeaks(autoListen);
  window.speechSynthesis.speak(utterance);
}

async function speakText(text, audioBase64 = null, autoListen = false) {
  stopRecognitionCleanly();
  stopAllAudioOutput();
  showLiveCaption("J.A.R.V.I.S.", text, false);

  if (!state.ttsEnabled) {
    handleAfterJarvisSpeaks(autoListen);
    return;
  }

  try {
    const ctx = getSharedAudioContext();
    if (!ctx) {
      speakWithBrowserFallback(text, autoListen);
      return;
    }

    let arrayBuffer = null;
    if (audioBase64) {
      arrayBuffer = base64ToArrayBuffer(audioBase64);
    } else {
      const baseUrl = state.apiUrl.replace(/\/$/, "");
      const res = await fetch(`${baseUrl}/tts`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text }),
      });
      if (res.ok) {
        arrayBuffer = await res.arrayBuffer();
      }
    }

    if (!arrayBuffer) {
      speakWithBrowserFallback(text, autoListen);
      return;
    }

    const audioBuffer = await ctx.decodeAudioData(arrayBuffer);
    const analyser = ctx.createAnalyser();
    analyser.fftSize = 256;
    analyser.smoothingTimeConstant = 0.8;

    const source = ctx.createBufferSource();
    source.buffer = audioBuffer;
    source.connect(analyser);
    analyser.connect(ctx.destination);

    state.ttsAnalyser = analyser;
    state.ttsSourceNode = source;
    state.voiceMode = "SPEAKING";
    setHudState("speaking", "SPEAKING");

    source.onended = () => {
      if (state.ttsSourceNode === source) {
        handleAfterJarvisSpeaks(autoListen);
      }
    };

    source.start(0);
  } catch {
    speakWithBrowserFallback(text, autoListen);
  }
}

// =============================================================================
// Backend Communication & History
// =============================================================================
async function checkBackendHealth() {
  try {
    const res = await fetch(`${state.apiUrl.replace(/\/$/, "")}/health`);
    if (!res.ok) throw new Error();
    elements.connDot?.classList.remove("offline");
    if (state.voiceMode === "IDLE_STOPPED") setHudState("idle", "ONLINE");
  } catch {
    elements.connDot?.classList.add("offline");
    if (state.voiceMode === "IDLE_STOPPED") setHudState("idle", "OFFLINE");
  }
}

async function loadHistoryDrawer() {
  if (!elements.terminalLog) return;
  try {
    const baseUrl = state.apiUrl.replace(/\/$/, "");
    const res = await fetch(`${baseUrl}/history?limit=40`);
    if (!res.ok) return;
    const data = await res.json();
    const messages = data.messages || [];
    elements.terminalLog.innerHTML = "";
    messages.forEach((msg) => appendLog(msg.role, msg.content));
  } catch {}
}

async function sendPrompt(promptText) {
  const trimmed = promptText.trim();
  if (!trimmed || state.voiceMode === "THINKING") return;

  stopRecognitionCleanly();
  stopAllAudioOutput();
  setConfirmationBar(false);

  state.voiceMode = "THINKING";
  if (elements.sendBtn) elements.sendBtn.disabled = true;
  appendLog("user", trimmed);
  showLiveCaption("YOU", trimmed, false);
  if (elements.promptInput) elements.promptInput.value = "";
  setHudState("thinking", "PROCESSING");

  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), ASK_TIMEOUT_MS);

  try {
    const baseUrl = state.apiUrl.replace(/\/$/, "");
    const response = await fetch(`${baseUrl}/ask`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      signal: controller.signal,
      body: JSON.stringify({
        prompt: trimmed,
        session_id: state.sessionId,
        use_search: state.webSearchEnabled,
        include_audio: state.ttsEnabled,
        include_screen: state.visionEnabled,
      }),
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      throw new Error(errData.detail || `Server error (${response.status})`);
    }

    const data = await response.json();
    elements.connDot?.classList.remove("offline");
    appendLog("assistant", data.reply, data.sources || []);

    const needsConfirm = Boolean(data.needs_confirmation);
    setConfirmationBar(
      needsConfirm,
      data.risk_level || "safety_protocol",
      data.safety_preview || null
    );

    const autoListen = needsConfirm || data.reply.trim().endsWith("?");

    if (elements.sendBtn) elements.sendBtn.disabled = false;
    await speakText(data.reply, data.audio_base64 || null, autoListen);
  } catch (err) {
    if (elements.sendBtn) elements.sendBtn.disabled = false;
    elements.connDot?.classList.add("offline");
    const errMsg =
      err.name === "AbortError"
        ? "Request timed out after 25 seconds, Sir."
        : err.message;
    appendLog("system", errMsg);
    showLiveCaption("J.A.R.V.I.S.", errMsg, true);
    state.voiceMode = state.wakeEnabled ? "IDLE_WAKE" : "IDLE_STOPPED";
    setHudState("idle", err.name === "AbortError" ? "TIMEOUT" : "LINK ERROR");
    if (state.wakeEnabled) scheduleWakeRestart();
  } finally {
    clearTimeout(timeoutId);
  }
}

// =============================================================================
// Single-Instance SpeechRecognition + Fuzzy Wake-Word + 2s Watchdog
// (NO getUserMedia calls — avoids Windows/Chrome mic lock)
// =============================================================================
const SpeechRecognition =
  window.SpeechRecognition || window.webkitSpeechRecognition;
let recognition = null;

function clearAllListenTimers() {
  if (state.initialWaitTimer !== null) {
    clearTimeout(state.initialWaitTimer);
    state.initialWaitTimer = null;
  }
  if (state.silenceTimer !== null) {
    clearTimeout(state.silenceTimer);
    state.silenceTimer = null;
  }
}

function clearWakeRestartTimer() {
  if (state.wakeRestartTimer !== null) {
    clearTimeout(state.wakeRestartTimer);
    state.wakeRestartTimer = null;
  }
}

function resetTranscriptBuffers() {
  state.commandBuffer = "";
  state.sessionFinal = "";
  state.sessionInterim = "";
  state.commandStartResultIndex = 0;
  state.stripWakeAtIndex = -1;
}

function cleanPhoneticText(text) {
  if (!text) return "";
  return text
    .replace(/\b(jarves|javis|jarvies|jervais|garvis|charvis|jar\s+vis|jar\s+wish|jar\s+vs)\b/gi, "Jarvis")
    .replace(/\b(exal|exel)\b/gi, "Excel")
    .replace(/\bcrome\b/gi, "Chrome")
    .replace(/\bnot\s+pad\b/gi, "Notepad")
    .replace(/\bwhats\s+app\b/gi, "WhatsApp")
    .replace(/\bvs\s+coad\b/gi, "VS Code")
    .replace(/\s+/g, " ")
    .trim();
}

function getFullCommand() {
  return cleanPhoneticText(
    [state.commandBuffer, state.sessionFinal, state.sessionInterim]
      .filter(Boolean)
      .join(" ")
  );
}

function commitSessionToBuffer() {
  state.commandBuffer = getFullCommand();
  state.sessionFinal = "";
  state.sessionInterim = "";
  state.commandStartResultIndex = 0;
  state.stripWakeAtIndex = -1;
}

function normalizeForWake(text) {
  return text
    .toLowerCase()
    .replace(/[^\w\s]/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

function matchWakePhrase(rawText) {
  const normalized = normalizeForWake(rawText);
  if (!normalized) return null;

  let match = normalized.match(WAKE_REGEX_PRIMARY);
  if (!match) {
    match = normalized.match(WAKE_REGEX_FALLBACK);
  }
  if (!match) return null;

  const afterMatch = normalized.slice(match.index + match[0].length).trim();
  return { matched: match[0], remainder: afterMatch };
}

function stripWakePrefixFromRaw(rawText) {
  const cleanPunct = rawText.replace(/^[\s,.:;!?-]+/, "");
  const primary = cleanPunct.match(WAKE_REGEX_PRIMARY);
  if (primary) {
    return cleanPunct.slice(primary.index + primary[0].length).replace(/^[\s,.:;!?-]+/, "").trim();
  }
  const fallback = cleanPunct.match(WAKE_REGEX_FALLBACK);
  if (fallback) {
    return cleanPunct.slice(fallback.index + fallback[0].length).replace(/^[\s,.:;!?-]+/, "").trim();
  }
  return cleanPunct.trim();
}

function stopRecognitionCleanly() {
  clearAllListenTimers();
  clearWakeRestartTimer();
  resetTranscriptBuffers();
  elements.micBtn?.classList.remove("active");

  if (recognition && state.isRecognitionRunning) {
    state.suppressOnEnd = true;
    try {
      recognition.abort();
    } catch (_) {
      state.isRecognitionRunning = false;
    }
  }
}

function startRecognitionSafe() {
  if (!recognition || state.isRecognitionRunning) return;
  try {
    recognition.lang = state.recognitionLang;
    recognition.start();
  } catch (_) {
    // Ignore InvalidStateError if already starting
  }
}

function scheduleWakeRestart() {
  clearWakeRestartTimer();
  if (!state.wakeEnabled || state.voiceMode !== "IDLE_WAKE") return;
  state.wakeRestartTimer = setTimeout(() => {
    if (state.wakeEnabled && state.voiceMode === "IDLE_WAKE" && !state.isRecognitionRunning) {
      startRecognitionSafe();
    }
  }, WAKE_RESTART_DEBOUNCE_MS);
}

function enterIdleWake() {
  if (!recognition || !state.wakeEnabled) return;
  stopRecognitionCleanly();
  state.isDispatching = false;
  state.voiceMode = "IDLE_WAKE";
  setHudState("idle", "WAKE ARMED");
  scheduleWakeRestart();
}

function startInitialWaitTimer() {
  clearAllListenTimers();
  state.initialWaitTimer = setTimeout(() => {
    if (state.voiceMode !== "ACTIVE_LISTEN") return;
    const captured = getFullCommand();
    if (captured) {
      finalizeAndSendActiveVoice();
    } else {
      scheduleCaptionFade();
      if (state.wakeEnabled) {
        enterIdleWake();
      } else {
        stopRecognitionCleanly();
        state.voiceMode = "IDLE_STOPPED";
        setHudState("idle", "STANDBY");
      }
    }
  }, INITIAL_WAIT_MS);
}

function scheduleSilenceAutoSend() {
  clearAllListenTimers();
  state.silenceTimer = setTimeout(() => {
    if (state.voiceMode === "ACTIVE_LISTEN") {
      finalizeAndSendActiveVoice();
    }
  }, SILENCE_TIMEOUT_MS);
}

function enterActiveListen() {
  if (!recognition) {
    appendLog("system", "Web Speech API is not supported in this browser.");
    return;
  }
  stopRecognitionCleanly();
  stopAllAudioOutput();
  state.isDispatching = false;
  state.voiceMode = "ACTIVE_LISTEN";
  state.suppressOnEnd = false;
  if (elements.promptInput) elements.promptInput.value = "";
  elements.micBtn?.classList.add("active");
  showLiveCaption("YOU", "Listening...", false);
  setHudState("listening", "LISTENING");
  state.speechWaveBoost = 0.45;
  startInitialWaitTimer();
  setTimeout(() => {
    if (state.voiceMode === "ACTIVE_LISTEN" && !state.isRecognitionRunning) {
      startRecognitionSafe();
    }
  }, 60);
}

function finalizeAndSendActiveVoice() {
  if (state.isDispatching) return;
  clearAllListenTimers();
  const fullCommand =
    getFullCommand() || (elements.promptInput ? elements.promptInput.value.trim() : "");

  if (fullCommand) {
    state.isDispatching = true;
    stopRecognitionCleanly();
    sendPrompt(fullCommand).finally(() => {
      state.isDispatching = false;
    });
  } else {
    stopRecognitionCleanly();
    if (elements.promptInput) elements.promptInput.value = "";
    scheduleCaptionFade();
    if (state.wakeEnabled) {
      enterIdleWake();
    } else {
      state.voiceMode = "IDLE_STOPPED";
      setHudState("idle", "STANDBY");
    }
  }
}

if (SpeechRecognition) {
  recognition = new SpeechRecognition();
  recognition.lang = state.recognitionLang;
  recognition.continuous = true;
  recognition.interimResults = true;
  recognition.maxAlternatives = 5;

  recognition.onstart = () => {
    state.isRecognitionRunning = true;
    state.suppressOnEnd = false;
  };

  recognition.onsoundstart = () => {
    if (state.voiceMode === "ACTIVE_LISTEN") {
      state.speechWaveBoost = Math.max(state.speechWaveBoost, 0.55);
    }
  };

  recognition.onspeechstart = () => {
    if (state.voiceMode === "ACTIVE_LISTEN") {
      state.speechWaveBoost = Math.max(state.speechWaveBoost, 0.75);
    }
  };

  recognition.onresult = (event) => {
    if (state.voiceMode === "IDLE_WAKE") {
      let wakeHit = null;
      let matchedRawText = "";

      for (let i = event.resultIndex; i < event.results.length; i += 1) {
        const result = event.results[i];
        const topAlt = (result[0]?.transcript || "").trim();
        if (topAlt) {
          console.log("[WAKE HEARD]:", topAlt);
        }
        // Multi-alternative wake check (0 to result.length - 1)
        for (let alt = 0; alt < result.length; alt += 1) {
          const altText = (result[alt]?.transcript || "").trim();
          if (!altText) continue;
          const hit = matchWakePhrase(altText);
          if (hit) {
            wakeHit = hit;
            matchedRawText = altText;
            break;
          }
        }
        if (wakeHit) break;
      }

      if (!wakeHit) return;

      const now = Date.now();
      if (now - state.lastWakeTimestamp < WAKE_DEBOUNCE_MS) return;
      state.lastWakeTimestamp = now;

      playWakeChime();

      // Zero-gap transition: keep the SAME live recognition stream running!
      resetTranscriptBuffers();
      state.voiceMode = "ACTIVE_LISTEN";
      const lastIdx = Math.max(0, event.results.length - 1);
      const lastResult = event.results[lastIdx];

      if (lastResult && lastResult.isFinal) {
        state.commandStartResultIndex = event.results.length;
        state.stripWakeAtIndex = -1;
        state.commandBuffer = cleanPhoneticText(stripWakePrefixFromRaw(matchedRawText));
      } else {
        state.commandStartResultIndex = lastIdx;
        state.stripWakeAtIndex = lastIdx;
      }

      elements.micBtn?.classList.add("active");
      setHudState("listening", "LISTENING");
      state.speechWaveBoost = 0.85;

      const initialText = getFullCommand() || cleanPhoneticText(wakeHit.remainder);
      if (initialText) {
        if (elements.promptInput) elements.promptInput.value = initialText;
        showLiveCaption("YOU", initialText, false);
        scheduleSilenceAutoSend();
      } else {
        showLiveCaption("YOU", "Listening...", false);
        startInitialWaitTimer();
      }
      return;
    }

    if (state.voiceMode === "ACTIVE_LISTEN") {
      let sessionFinal = "";
      let sessionInterim = "";

      for (let i = state.commandStartResultIndex; i < event.results.length; i += 1) {
        const result = event.results[i];
        let transcript = result[0]?.transcript || "";
        if (i === state.stripWakeAtIndex) {
          transcript = stripWakePrefixFromRaw(transcript);
        }
        if (!transcript) continue;
        if (result.isFinal) {
          sessionFinal += `${transcript} `;
        } else {
          sessionInterim += `${transcript} `;
        }
      }

      state.sessionFinal = sessionFinal.trim();
      state.sessionInterim = sessionInterim.trim();
      const fullCommand = getFullCommand();

      if (elements.promptInput) elements.promptInput.value = fullCommand;
      if (fullCommand) {
        state.speechWaveBoost = 0.92;
        showLiveCaption("YOU", fullCommand, false);
        scheduleSilenceAutoSend();
      }
    }
  };

  recognition.onerror = (event) => {
    if (event.error === "language-not-supported" && state.recognitionLang === "en-IN") {
      state.recognitionLang = "en-US";
      state.isRecognitionRunning = false;
      return;
    }
    if (event.error === "no-speech" || event.error === "aborted") {
      if (event.error === "no-speech" && state.voiceMode === "IDLE_WAKE") {
        state.isRecognitionRunning = false;
        scheduleWakeRestart();
      }
      return;
    }

    state.isRecognitionRunning = false;
    appendLog("system", `Voice error: ${event.error}`);
    if (event.error === "not-allowed" || event.error === "service-not-allowed") {
      state.wakeEnabled = false;
      localStorage.setItem("jarvis_wake", "false");
      syncToggleButtons();
      state.voiceMode = "IDLE_STOPPED";
      setHudState("idle", "MIC DENIED");
    }
  };

  recognition.onend = () => {
    state.isRecognitionRunning = false;

    if (state.suppressOnEnd) {
      state.suppressOnEnd = false;
      return;
    }

    // CRITICAL: NEVER send the command inside onend. Commit to commandBuffer & restart seamlessly!
    if (state.voiceMode === "ACTIVE_LISTEN" && !state.isDispatching) {
      commitSessionToBuffer();
      startRecognitionSafe();
      return;
    }

    if (state.voiceMode === "IDLE_WAKE" && state.wakeEnabled) {
      scheduleWakeRestart();
    }
  };
}

// 2-Second Watchdog: keeps IDLE_WAKE alive permanently
setInterval(() => {
  if (
    state.wakeEnabled &&
    state.voiceMode === "IDLE_WAKE" &&
    !state.isRecognitionRunning &&
    state.userHasInteracted
  ) {
    try {
      recognition?.start();
    } catch (_) {}
  }
}, WATCHDOG_INTERVAL_MS);

async function handleCoreClick() {
  handleFirstUserGesture();
  if (state.voiceMode === "SPEAKING") {
    // Instant barge-in: stop J.A.R.V.I.S. speech and switch immediately to ACTIVE_LISTEN
    stopAllAudioOutput();
    enterActiveListen();
    return;
  }
  await toggleVoiceInput();
}

document.addEventListener("keydown", (e) => {
  if (e.code !== "Space" || e.repeat) return;
  const tag = document.activeElement?.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA") return;
  if (state.voiceMode === "SPEAKING") {
    e.preventDefault();
    handleFirstUserGesture();
    stopAllAudioOutput();
    enterActiveListen();
  }
});

async function toggleVoiceInput() {
  handleFirstUserGesture();
  if (!recognition) {
    appendLog("system", "Web Speech API is not supported in this browser.");
    return;
  }
  if (state.voiceMode === "ACTIVE_LISTEN") {
    finalizeAndSendActiveVoice();
    return;
  }
  if (state.voiceMode === "THINKING") return;
  enterActiveListen();
}

async function toggleWakeMode() {
  state.userHasInteracted = true;
  getSharedAudioContext();
  if (!recognition) return;

  state.wakeEnabled = !state.wakeEnabled;
  localStorage.setItem("jarvis_wake", String(state.wakeEnabled));
  syncToggleButtons();

  if (state.wakeEnabled) {
    enterIdleWake();
  } else if (state.voiceMode === "IDLE_WAKE") {
    stopRecognitionCleanly();
    state.voiceMode = "IDLE_STOPPED";
    setHudState("idle", "STANDBY");
  }
}

// =============================================================================
// Event Listeners
// =============================================================================
elements.reactorBtn?.addEventListener("click", handleCoreClick);

elements.commandForm?.addEventListener("submit", (e) => {
  e.preventDefault();
  handleFirstUserGesture();
  sendPrompt(elements.promptInput.value);
});

elements.micBtn?.addEventListener("click", toggleVoiceInput);
elements.wakeToggleBtn?.addEventListener("click", toggleWakeMode);

elements.visionToggleBtn?.addEventListener("click", () => {
  state.visionEnabled = !state.visionEnabled;
  localStorage.setItem("jarvis_vision", String(state.visionEnabled));
  syncToggleButtons();
});

elements.voiceToggleBtn?.addEventListener("click", () => {
  state.ttsEnabled = !state.ttsEnabled;
  localStorage.setItem("jarvis_tts", String(state.ttsEnabled));
  if (!state.ttsEnabled) stopAllAudioOutput();
  syncToggleButtons();
});

elements.searchToggleBtn?.addEventListener("click", () => {
  state.webSearchEnabled = !state.webSearchEnabled;
  localStorage.setItem("jarvis_search", String(state.webSearchEnabled));
  syncToggleButtons();
});

elements.drawerToggleBtn?.addEventListener("click", () => {
  const isHidden = elements.hudDrawer.classList.toggle("hidden");
  elements.drawerToggleBtn.setAttribute("aria-expanded", String(!isHidden));
  if (!isHidden) loadHistoryDrawer();
});

elements.closeDrawerBtn?.addEventListener("click", () => {
  elements.hudDrawer.classList.add("hidden");
  elements.drawerToggleBtn?.setAttribute("aria-expanded", "false");
});

elements.refreshHistoryBtn?.addEventListener("click", loadHistoryDrawer);
elements.clearLogBtn?.addEventListener("click", () => {
  if (elements.terminalLog) elements.terminalLog.innerHTML = "";
});

elements.confirmYesBtn?.addEventListener("click", () => sendPrompt("confirm"));
elements.confirmNoBtn?.addEventListener("click", () => sendPrompt("cancel"));

elements.saveApiUrlBtn?.addEventListener("click", () => {
  const nextUrl = elements.apiUrlInput.value.trim() || DEFAULT_API_URL;
  state.apiUrl = nextUrl;
  localStorage.setItem("jarvis_api_url", nextUrl);
  checkBackendHealth();
});

// Initialize
syncToggleButtons();
checkBackendHealth();
