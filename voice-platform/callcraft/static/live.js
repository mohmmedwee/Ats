// Browser client for live voice sessions. Used by the website demo and the dashboard.
//   const call = new LiveCall({ onEvent: (e) => ... });
//   await call.start(() => fetch(...).then(r => r.json()));   // returns {ws_path}
//   call.stop();
export class LiveCall {
  constructor({ onEvent = () => {}, onLevel = () => {} } = {}) {
    this.onEvent = onEvent;
    this.onLevel = onLevel;
    this.sources = new Set();
    this.nextTime = 0;
    this.active = false;
  }

  async start(getTicket) {
    this.ctx = new AudioContext();
    this.stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
    const ticket = await getTicket();
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    this.ws = new WebSocket(`${proto}//${location.host}${ticket.ws_path}`);
    this.ws.binaryType = "arraybuffer";
    this.ws.onmessage = (m) => (typeof m.data === "string" ? this._event(JSON.parse(m.data)) : this._play(m.data));
    this.ws.onclose = () => this._teardown();
    await new Promise((ok, fail) => { this.ws.onopen = ok; this.ws.onerror = fail; });

    await this.ctx.audioWorklet.addModule("/static/mic-worklet.js");
    this.mic = this.ctx.createMediaStreamSource(this.stream);
    this.node = new AudioWorkletNode(this.ctx, "mic-processor");
    this.node.port.onmessage = (e) => {
      if (this.ws?.readyState === WebSocket.OPEN) this.ws.send(e.data);
      const pcm = new Int16Array(e.data);
      let sum = 0;
      for (const v of pcm) sum += v * v;
      this.onLevel(Math.min(1, Math.sqrt(sum / pcm.length) / 6000));
    };
    this.mic.connect(this.node);
    this.active = true;
    this.onEvent({ type: "connected", call_id: ticket.call_id });
  }

  stop() {
    if (this.ws?.readyState === WebSocket.OPEN) this.ws.send(JSON.stringify({ type: "end" }));
    setTimeout(() => this.ws?.close(), 300);
  }

  _event(e) {
    if (e.type === "clear") return this._clear();
    this.onEvent(e);
    if (e.type === "ended") setTimeout(() => this.ws?.close(), 1500);
  }

  _play(data) {
    const pcm = new Int16Array(data);
    const buf = this.ctx.createBuffer(1, pcm.length, 16000);
    const ch = buf.getChannelData(0);
    for (let i = 0; i < pcm.length; i++) ch[i] = pcm[i] / 0x8000;
    const src = this.ctx.createBufferSource();
    src.buffer = buf;
    src.connect(this.ctx.destination);
    const at = Math.max(this.ctx.currentTime + 0.02, this.nextTime);
    src.start(at);
    this.nextTime = at + buf.duration;
    this.sources.add(src);
    src.onended = () => {
      this.sources.delete(src);
      if (!this.sources.size) this.onEvent({ type: "agent_quiet" });
    };
    this.onEvent({ type: "agent_speaking" });
  }

  _clear() {
    for (const s of this.sources) { try { s.stop(); } catch {} }
    this.sources.clear();
    this.nextTime = 0;
  }

  _teardown() {
    if (!this.active) return;
    this.active = false;
    this._clear();
    this.node?.disconnect();
    this.mic?.disconnect();
    this.stream?.getTracks().forEach((t) => t.stop());
    this.ctx?.close();
    this.onEvent({ type: "closed" });
  }
}

// Microphone capture as 16 kHz mono pcm16, for the speech playground and SDK demos.
//   const rec = new MicRecorder({ onChunk: (buf) => ws.send(buf), onLevel });
//   await rec.start(); ...; const pcm = rec.stop();   // Int16Array of everything
export class MicRecorder {
  constructor({ onChunk = () => {}, onLevel = () => {} } = {}) {
    this.onChunk = onChunk;
    this.onLevel = onLevel;
    this.chunks = [];
  }

  async start() {
    this.ctx = new AudioContext();
    this.stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
    await this.ctx.audioWorklet.addModule("/static/mic-worklet.js");
    this.mic = this.ctx.createMediaStreamSource(this.stream);
    this.node = new AudioWorkletNode(this.ctx, "mic-processor");
    this.node.port.onmessage = (e) => {
      const pcm = new Int16Array(e.data);
      this.chunks.push(pcm);
      this.onChunk(e.data);
      let sum = 0;
      for (const v of pcm) sum += v * v;
      this.onLevel(Math.min(1, Math.sqrt(sum / pcm.length) / 6000));
    };
    this.mic.connect(this.node);
  }

  stop() {
    this.node?.disconnect();
    this.mic?.disconnect();
    this.stream?.getTracks().forEach((t) => t.stop());
    this.ctx?.close();
    const out = new Int16Array(this.chunks.reduce((n, c) => n + c.length, 0));
    let at = 0;
    for (const c of this.chunks) { out.set(c, at); at += c.length; }
    this.chunks = [];
    return out;
  }
}

// Wrap pcm16 samples in a WAV container.
export function pcmToWav(samples, rate = 16000) {
  const buf = new ArrayBuffer(44 + samples.length * 2);
  const v = new DataView(buf);
  const str = (o, s) => [...s].forEach((c, i) => v.setUint8(o + i, c.charCodeAt(0)));
  str(0, "RIFF"); v.setUint32(4, 36 + samples.length * 2, true); str(8, "WAVE");
  str(12, "fmt "); v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
  v.setUint32(24, rate, true); v.setUint32(28, rate * 2, true); v.setUint16(32, 2, true); v.setUint16(34, 16, true);
  str(36, "data"); v.setUint32(40, samples.length * 2, true);
  new Int16Array(buf, 44).set(samples);
  return new Blob([buf], { type: "audio/wav" });
}
