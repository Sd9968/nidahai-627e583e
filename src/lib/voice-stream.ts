/**
 * Browser call straight to the NidahAI voice server, with no phone provider.
 *
 * Messages follow the Media Streams protocol the server already speaks for phone
 * calls. A call id starting with "web-hd-" switches the audio from phone quality
 * to 16-bit PCM: 16 kHz from the microphone, 24 kHz back.
 */

export type VoiceStream = { close: () => void; setMuted: (m: boolean) => void };

function toBase64(samples: Int16Array): string {
  const bytes = new Uint8Array(samples.buffer, samples.byteOffset, samples.byteLength);
  return btoa(String.fromCharCode(...bytes));
}

function fromBase64(text: string): Int16Array {
  const raw = atob(text);
  const bytes = new Uint8Array(raw.length - (raw.length % 2));
  for (let i = 0; i < bytes.length; i++) bytes[i] = raw.charCodeAt(i);
  return new Int16Array(bytes.buffer);
}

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
  await audio.audioWorklet.addModule("/vendor/voice-audio.js?v=3");

  const sid = `web-hd-${crypto.randomUUID()}`;
  const ws = new WebSocket(url);
  let muted = false;
  let live = false;
  let done = false;

  const source = audio.createMediaStreamSource(mic);
  const capture = new AudioWorkletNode(audio, "mic-capture", { numberOfOutputs: 0 });
  source.connect(capture);
  const player = new AudioWorkletNode(audio, "voice-player", { numberOfInputs: 0 });
  player.connect(audio.destination);

  const finish = (reason: "ended" | "failed") => {
    if (done) return;
    done = true;
    clearTimeout(timeout);
    source.disconnect();
    player.disconnect();
    capture.port.onmessage = null;
    ws.close();
    onEnd(reason);
  };
  // Without this, a dead voice server would look like a silent call.
  const timeout = setTimeout(() => finish("failed"), 15000);

  capture.port.onmessage = (e: MessageEvent<Int16Array>) => {
    if (ws.readyState !== WebSocket.OPEN) return;
    const payload = toBase64(muted ? new Int16Array(e.data.length) : e.data);
    ws.send(JSON.stringify({ event: "media", streamSid: sid, media: { payload } }));
  };
  player.port.onmessage = (e: MessageEvent<string>) => {
    if (e.data === "drained") finish("ended");
    // Tells the call record that the network was too slow for a moment.
    if (e.data === "stall" && ws.readyState === WebSocket.OPEN)
      ws.send(JSON.stringify({ event: "stall", streamSid: sid }));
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
    if (msg.event === "clear") return player.port.postMessage("clear"); // caller interrupted
    if (msg.event !== "media" || !msg.media) return;
    if (!live) {
      live = true;
      clearTimeout(timeout);
      onLive();
    }
    player.port.postMessage(fromBase64(msg.media.payload));
  };
  ws.onerror = () => finish(live ? "ended" : "failed");
  ws.onclose = () => {
    if (done) return;
    if (!live) return finish("failed");
    // The server hangs up once the goodbye is sent; let the caller hear all of it.
    player.port.postMessage("drain");
    setTimeout(() => finish("ended"), 10000);
  };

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
