// Captures microphone audio, downsamples to 16 kHz mono pcm16, posts ~40 ms chunks.
class MicProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.ratio = sampleRate / 16000;
    this.pos = 0;
    this.out = [];
  }
  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (!ch) return true;
    for (; this.pos < ch.length; this.pos += this.ratio) {
      const s = Math.max(-1, Math.min(1, ch[Math.floor(this.pos)]));
      this.out.push(s < 0 ? s * 0x8000 : s * 0x7fff);
    }
    this.pos -= ch.length;
    if (this.out.length >= 640) {
      this.port.postMessage(Int16Array.from(this.out).buffer, []);
      this.out = [];
    }
    return true;
  }
}
registerProcessor("mic-processor", MicProcessor);
