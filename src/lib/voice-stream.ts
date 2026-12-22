/**
 * Browser call straight to the NidahAI voice server, with no phone provider.
 *
 * The voice server already speaks the Media Streams protocol (8 kHz mu-law in
 * JSON WebSocket messages), so the browser uses the same protocol.
 */
const RATE = 8000;
const FRAME = 160; // 20 ms

export function encodeMuLaw(sample: number): number {
  let s = Math.round(Math.max(-1, Math.min(1, sample)) * 32767);
  const sign = s < 0 ? 0x80 : 0;
  if (s < 0) s = -s;
  s = Math.min(s, 32635) + 132;
  let exp = 7;
  for (let mask = 0x4000; (s & mask) === 0 && exp > 0; mask >>= 1) exp--;
  return ~(sign | (exp << 4) | ((s >> (exp + 3)) & 0x0f)) & 0xff;
}

export function decodeMuLaw(byte: number): number {
  const u = ~byte & 0xff;
  const mag = ((((u & 0x0f) << 3) + 132) << ((u >> 4) & 7)) - 132;
  return (u & 0x80 ? -mag : mag) / 32768;
}

export type VoiceStream = { close: () => void; setMuted: (m: boolean) => void };

export async function openVoiceStream(opts: {
  url: string;
  language: string;
  mic: MediaStream;
  audio: AudioContext;
  onLive: () => void;
  onEnd: (reason: "ended" | "failed") => void;
}): Promise<VoiceStream> {
  const { url, language, mic, audio, onLive, onEnd } = opts;
  await audio.resume();
  await audio.audioWorklet.addModule("/vendor/pcm-capture.js");

  const sid = `web-${crypto.randomUUID()}`;
  const ws = new WebSocket(url);
  const playing = new Set<AudioBufferSourceNode>();
  let muted = false;
  let live = false;
  let done = false;
  let playAt = 0;

  const source = audio.createMediaStreamSource(mic);
  const capture = new AudioWorkletNode(audio, "pcm-capture", { numberOfOutputs: 0 });
  source.connect(capture);

  const flush = () => {
    playing.forEach((n) => n.stop());
    playing.clear();
    playAt = 0;
  };
  const finish = (reason: "ended" | "failed") => {
    if (done) return;
    done = true;
    clearTimeout(timeout);
    flush();
    source.disconnect();
    capture.port.onmessage = null;
    ws.close();
    onEnd(reason);
  };
  // Without this, a dead voice server would look like a silent call.
  const timeout = setTimeout(() => finish("failed"), 15000);

  // Average input samples down to 8 kHz, carrying the remainder across blocks.
  const step = audio.sampleRate / RATE;
  let sum = 0;
  let count = 0;
  let phase = 0;
  let frame: number[] = [];
  capture.port.onmessage = (e: MessageEvent<Float32Array>) => {
    if (ws.readyState !== WebSocket.OPEN) return;
    for (const v of e.data) {
      sum += v;
      count++;
      phase++;
      if (phase < step) continue;
      phase -= step;
      frame.push(encodeMuLaw(muted ? 0 : sum / count));
      sum = 0;
      count = 0;
      if (frame.length === FRAME) {
        const payload = btoa(String.fromCharCode(...frame));
        ws.send(JSON.stringify({ event: "media", streamSid: sid, media: { payload } }));
        frame = [];
      }
    }
  };

  ws.onopen = () => {
    ws.send(JSON.stringify({ event: "connected", protocol: "Call", version: "1.0.0" }));
    ws.send(
      JSON.stringify({
        event: "start",
        streamSid: sid,
        start: {
          streamSid: sid,
          callSid: sid,
          accountSid: "web",
          customParameters: { source: "web", language },
        },
      }),
    );
  };
  ws.onmessage = (e) => {
    const msg = JSON.parse(String(e.data)) as { event?: string; media?: { payload: string } };
    if (msg.event === "clear") return flush(); // caller interrupted
    if (msg.event !== "media" || !msg.media) return;
    if (!live) {
      live = true;
      clearTimeout(timeout);
      onLive();
    }
    const raw = atob(msg.media.payload);
    if (!raw.length) return;
    const buf = audio.createBuffer(1, raw.length, RATE);
    const out = buf.getChannelData(0);
    for (let i = 0; i < raw.length; i++) out[i] = decodeMuLaw(raw.charCodeAt(i));
    const node = audio.createBufferSource();
    node.buffer = buf;
    node.connect(audio.destination);
    playAt = Math.max(playAt, audio.currentTime + 0.06);
    node.start(playAt);
    playAt += buf.duration;
    playing.add(node);
    node.onended = () => playing.delete(node);
  };
  ws.onerror = () => finish("failed");
  ws.onclose = () => finish(live ? "ended" : "failed");

  return {
    setMuted: (m) => {
      muted = m;
    },
    close: () => {
      if (ws.readyState === WebSocket.OPEN)
        ws.send(JSON.stringify({ event: "stop", streamSid: sid }));
      finish("ended");
    },
  };
}
