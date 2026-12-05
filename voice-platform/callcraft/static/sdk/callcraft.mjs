// JavaScript client for the speech and agent APIs. Works in browsers and Node 18+.
//
//   import { Client } from "https://<your-host>/static/sdk/callcraft.mjs";
//   const client = new Client({ apiKey, baseUrl: "https://<your-host>" });
//
// Keep API keys on your server. In a browser, call your own backend, which uses this
// client, or open realtime sessions from tickets your backend creates.

export class ApiError extends Error {
  constructor(status, detail) {
    super(`${status}: ${typeof detail === "string" ? detail : JSON.stringify(detail)}`);
    this.status = status;
    this.detail = detail;
  }
}

export class Client {
  constructor({ apiKey, baseUrl }) {
    this.apiKey = apiKey;
    this.baseUrl = baseUrl.replace(/\/$/, "");
  }

  async _fetch(path, init = {}) {
    const r = await fetch(this.baseUrl + path, {
      ...init,
      headers: { Authorization: `Bearer ${this.apiKey}`, ...(init.headers || {}) },
    });
    if (!r.ok) {
      let detail = await r.text();
      try { detail = JSON.parse(detail).detail ?? detail; } catch {}
      throw new ApiError(r.status, detail);
    }
    return r;
  }

  /** Transcribe a Blob/File. Returns {text, language, dialect, segments, words, credits}. */
  async transcribe(file, { language = "auto", wordTimestamps = false } = {}) {
    const fd = new FormData();
    fd.append("file", file, file.name || "audio.wav");
    fd.append("language", language);
    fd.append("word_timestamps", String(wordTimestamps));
    return (await this._fetch("/v1/speech/transcriptions", { method: "POST", body: fd })).json();
  }

  /** Text to speech. Returns an ArrayBuffer (WAV, or raw pcm16 with format "pcm"). */
  async synthesize(text, { voice = "", language = "", format = "wav" } = {}) {
    const r = await this._fetch("/v1/speech/synthesis", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text, voice, language, format }),
    });
    return r.arrayBuffer();
  }

  /** Streamed text to speech: yields pcm16 (16 kHz mono) chunks as each sentence is ready. */
  async *synthesizeStream(text, { voice = "", language = "" } = {}) {
    const r = await this._fetch("/v1/speech/synthesis", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text, voice, language, stream: true }),
    });
    const reader = r.body.getReader();
    for (;;) {
      const { done, value } = await reader.read();
      if (done) return;
      yield value;
    }
  }

  async voices() {
    return (await this._fetch("/v1/speech/voices")).json();
  }

  /** Realtime transcription. Send 16 kHz mono pcm16 with send(); events arrive in
   *  onEvent: speech_started, partial, final, done. stop() resolves after "done". */
  async realtime({ language = "auto", onEvent = () => {} } = {}) {
    const r = await this._fetch(`/v1/speech/realtime?language=${encodeURIComponent(language)}`, { method: "POST" });
    const ticket = await r.json();
    const ws = new WebSocket(this.baseUrl.replace(/^http/, "ws") + ticket.ws_path);
    ws.binaryType = "arraybuffer";
    let finished;
    const done = new Promise((ok) => (finished = ok));
    ws.onmessage = (m) => {
      const e = JSON.parse(m.data);
      onEvent(e);
      if (e.type === "done") { finished(e); ws.close(); }
    };
    ws.onclose = () => finished(null);
    await new Promise((ok, fail) => { ws.onopen = ok; ws.onerror = fail; });
    return {
      send: (pcm) => ws.readyState === 1 && ws.send(pcm),
      stop: () => { if (ws.readyState === 1) ws.send(JSON.stringify({ type: "stop" })); return done; },
    };
  }

  // --- voice agents ---
  async agents() { return (await this._fetch("/v1/agents")).json(); }

  async createAgent(agent) {
    return (await this._fetch("/v1/agents", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(agent),
    })).json();
  }

  /** Ticket for a live voice session with an agent: {call_id, token, ws_path}. */
  async liveSession(agentId) {
    return (await this._fetch(`/v1/agents/${agentId}/live`, { method: "POST" })).json();
  }

  async billing() { return (await this._fetch("/v1/billing")).json(); }
}
