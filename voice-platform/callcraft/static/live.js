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
