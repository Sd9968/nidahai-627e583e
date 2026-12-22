import { useCallback, useEffect, useRef, useState } from "react";
import { openVoiceStream, type VoiceStream } from "./voice-stream";

export type CallStatus = "idle" | "connecting" | "ringing" | "in-call" | "ended" | "error";

export function useVoiceCall(language: string) {
  const [status, setStatus] = useState<CallStatus>("idle");
  const [error, setError] = useState<string | null>(null);
  const [isMuted, setIsMuted] = useState(false);
  const [duration, setDuration] = useState(0);

  const callRef = useRef<VoiceStream | null>(null);
  const audioRef = useRef<AudioContext | null>(null);
  const attemptRef = useRef(0);
  const timerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const startedAtRef = useRef<number | null>(null);
  const micStreamRef = useRef<MediaStream | null>(null);

  const clearTimer = () => {
    if (timerRef.current) {
      clearInterval(timerRef.current);
      timerRef.current = null;
    }
    startedAtRef.current = null;
  };

  const cleanup = useCallback(() => {
    attemptRef.current++; // makes any call still connecting give up
    callRef.current?.close();
    void audioRef.current?.close().catch(() => undefined);
    audioRef.current = null;
    try {
      micStreamRef.current?.getTracks().forEach((t) => t.stop());
    } catch {
      /* noop */
    }
    micStreamRef.current = null;
    callRef.current = null;
    clearTimer();
  }, []);

  useEffect(() => () => cleanup(), [cleanup]);

  const start = useCallback(() => {
    // CRITICAL for iOS Safari / mobile Chrome: start getUserMedia in the same
    // synchronous turn as the tap. Any React setState before this call drops
    // the user-gesture flag and the permission prompt never appears.
    const canCapture = typeof navigator !== "undefined" && !!navigator.mediaDevices?.getUserMedia;
    // Mobile browsers silently refuse mic access outside a secure context
    // (http:// or an iframe without allow="microphone") — no prompt is shown.
    const secure = typeof window === "undefined" || window.isSecureContext !== false;

    const micPromise = !canCapture
      ? Promise.reject(
          Object.assign(new Error("Microphone API unavailable"), {
            name: secure ? "NotSupportedError" : "SecurityError",
          }),
        )
      : navigator.mediaDevices.getUserMedia({
          audio: {
            echoCancellation: true,
            noiseSuppression: true,
            autoGainControl: true,
          },
        });
    // Chrome rejects (and shows no prompt) when the processing constraints
    // can't be satisfied by the selected device. Retry bare audio in that case.
    const micWithFallback = micPromise.catch((err: unknown) => {
      const name = err instanceof Error ? err.name : "";
      if (
        canCapture &&
        (name === "OverconstrainedError" ||
          name === "NotReadableError" ||
          name === "AbortError" ||
          name === "TypeError")
      ) {
        console.warn("Retrying mic with basic constraints after", name);
        return navigator.mediaDevices.getUserMedia({ audio: true });
      }
      throw err;
    });

    // Created in the tap itself, otherwise iOS Safari keeps playback muted.
    const audio = new AudioContext({ latencyHint: "balanced" });
    audioRef.current = audio;
    const attempt = ++attemptRef.current;

    void (async () => {
      setError(null);
      setDuration(0);
      setIsMuted(false);
      setStatus("connecting");

      try {
        // Keep the granted stream alive: releasing it here makes iOS Safari
        // re-request permission from a non-gesture context, which fails silently.
        const mic = await micWithFallback;
        if (attempt !== attemptRef.current) {
          mic.getTracks().forEach((t) => t.stop());
          return;
        }
        micStreamRef.current = mic;

        const call = await openVoiceStream({
          url: `${window.location.origin.replace(/^http/, "ws")}/ws`,
          language,
          mic,
          audio,
          onLive: () => {
            setStatus("in-call");
            startedAtRef.current = Date.now();
            timerRef.current = setInterval(() => {
              if (startedAtRef.current) {
                setDuration(Math.floor((Date.now() - startedAtRef.current) / 1000));
              }
            }, 500);
          },
          onEnd: (reason) => {
            if (attempt !== attemptRef.current) return;
            if (reason === "failed") setError("call_error");
            setStatus(reason === "failed" ? "error" : "ended");
            callRef.current = null;
            cleanup();
          },
        });
        if (attempt !== attemptRef.current) call.close();
        else callRef.current = call;
      } catch (err) {
        if (attempt !== attemptRef.current) return;
        console.error("Call start error", err);
        const name = err instanceof Error ? err.name : "";
        const msg =
          name === "NotAllowedError" || name === "PermissionDeniedError"
            ? "mic_blocked"
            : name === "SecurityError"
              ? "mic_insecure"
              : name === "NotReadableError" || name === "AbortError"
                ? "mic_busy"
                : name === "NotSupportedError" || name === "NotFoundError"
                  ? "mic_unsupported"
                  : "start_failed";
        setError(msg);
        setStatus("error");
        cleanup();
      }
    })();
  }, [cleanup, language]);

  const hangup = useCallback(() => {
    cleanup();
    setStatus("ended");
  }, [cleanup]);

  const toggleMute = useCallback(() => {
    const call = callRef.current;
    if (!call) return;
    const next = !isMuted;
    try {
      call.setMuted(next);
      setIsMuted(next);
    } catch (e) {
      console.warn("mute failed", e);
    }
  }, [isMuted]);

  return { status, error, isMuted, duration, start, hangup, toggleMute };
}

export function formatDuration(sec: number) {
  const m = Math.floor(sec / 60)
    .toString()
    .padStart(2, "0");
  const s = (sec % 60).toString().padStart(2, "0");
  return `${m}:${s}`;
}
