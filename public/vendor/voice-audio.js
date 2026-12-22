// Audio-thread half of a browser call: microphone capture and gap-free playback.
// Rates: 16 kHz up, 24 kHz down (what the voice model hears and speaks).

const PHASES = 256;

/** Streaming band-limited resampler. Linear interpolation adds an audible metallic buzz. */
class Resampler {
  constructor(from, to) {
    this.step = from / to;
    const cut = Math.min(1, to / from) * 0.94;
    this.half = Math.ceil(14 / cut);
    this.table = [];
    for (let p = 0; p <= PHASES; p++) {
      const taps = new Float32Array(this.half * 2);
      let sum = 0;
      for (let i = 0; i < taps.length; i++) {
        const x = i - this.half + 1 - p / PHASES;
        const w = 0.5 + 0.5 * Math.cos((Math.PI * x) / this.half);
        const a = Math.PI * x * cut;
        taps[i] = Math.abs(x) >= this.half ? 0 : w * (Math.abs(a) < 1e-9 ? 1 : Math.sin(a) / a);
        sum += taps[i];
      }
      for (let i = 0; i < taps.length; i++) taps[i] /= sum;
      this.table.push(taps);
    }
    this.reset();
  }
  reset() {
    this.buf = new Float32Array(this.half - 1); // silence before the first sample
    this.pos = this.half - 1;
  }
  push(input) {
    const buf = new Float32Array(this.buf.length + input.length);
    buf.set(this.buf);
    buf.set(input, this.buf.length);
    const out = [];
    while (this.pos + this.half < buf.length) {
      const base = Math.floor(this.pos);
      const taps = this.table[Math.round((this.pos - base) * PHASES)];
      let v = 0;
      for (let i = 0, j = base - this.half + 1; i < taps.length; i++, j++) v += taps[i] * buf[j];
      out.push(v);
      this.pos += this.step;
    }
    const drop = Math.max(0, Math.floor(this.pos) - this.half + 1);
    this.buf = buf.slice(drop);
    this.pos -= drop;
    return out;
  }
}

/** Sends 20 ms blocks of 16 kHz, 16-bit microphone audio to the page. */
class MicCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.resampler = new Resampler(sampleRate, 16000);
    this.block = new Int16Array(320);
    this.n = 0;
  }
  process(inputs) {
    const ch = inputs[0]?.[0];
    if (!ch) return true;
    for (const v of this.resampler.push(ch)) {
      this.block[this.n++] = Math.max(-1, Math.min(1, v)) * 32767;
      if (this.n === this.block.length) {
        this.port.postMessage(this.block.slice());
        this.n = 0;
      }
    }
    return true;
  }
}

/** Plays 24 kHz audio as one continuous stream, holding a small reserve for slow networks. */
class VoicePlayer extends AudioWorkletProcessor {
  constructor() {
    super();
    this.resampler = new Resampler(24000, sampleRate);
    this.reserve = 0.25; // seconds to collect before speaking; grows if the network stalls
    this.clear();
    this.emptyAt = -1;
    this.draining = false;
    this.port.onmessage = ({ data }) => {
      if (data === "clear") this.clear();
      else if (data === "drain") this.draining = true;
      else this.add(data);
    };
  }
  clear() {
    this.queue = [];
    this.head = 0;
    this.length = 0;
    this.playing = false;
    this.gain = 0;
    this.waited = 0;
    this.resampler.reset();
  }
  add(pcm) {
    // More speech right after running dry means the network stalled mid-sentence.
    if (this.emptyAt >= 0 && currentTime - this.emptyAt < 0.6) {
      this.reserve = Math.min(0.5, this.reserve + 0.1);
      this.port.postMessage("stall");
    }
    this.emptyAt = -1;
    const input = new Float32Array(pcm.length);
    for (let i = 0; i < pcm.length; i++) input[i] = pcm[i] / 32768;
    const out = Float32Array.from(this.resampler.push(input));
    this.queue.push(out);
    this.length += out.length;
  }
  process(_, outputs) {
    const out = outputs[0][0];
    if (!this.playing && this.length) {
      this.waited += out.length;
      const need = this.reserve * sampleRate;
      if (this.length >= need || this.waited >= need * 2 || this.draining) {
        this.playing = true;
        this.waited = 0;
      }
    }
    if (this.playing) {
      const ramp = 1 / (0.004 * sampleRate); // 4 ms fades, so starts and stops never click
      for (let i = 0; i < out.length; i++) {
        if (!this.length) break;
        const chunk = this.queue[0];
        const target = this.length <= 0.004 * sampleRate ? 0 : 1;
        this.gain += Math.max(-ramp, Math.min(ramp, target - this.gain));
        out[i] = chunk[this.head++] * this.gain;
        this.length--;
        if (this.head === chunk.length) {
          this.queue.shift();
          this.head = 0;
        }
      }
      if (!this.length) {
        this.playing = false;
        this.gain = 0;
        this.emptyAt = currentTime;
      }
    }
    for (let c = 1; c < outputs[0].length; c++) outputs[0][c].set(out);
    if (this.draining && !this.length) {
      this.draining = false;
      this.port.postMessage("drained");
    }
    return true;
  }
}

registerProcessor("mic-capture", MicCapture);
registerProcessor("voice-player", VoicePlayer);
