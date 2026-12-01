import { useCallback, useEffect, useRef, useState } from "react";
import { getSpeechStatus, transcribeAudio } from "@/lib/api";

// Dictation level meter — trailing window of mic amplitudes shown as a
// row of bars while recording. Visual only; never affects what's recorded.
export const DICTATION_LEVEL_BARS = 30;

export type DictationState = "idle" | "recording" | "transcribing";

/**
 * Operator voice input shared by chat composers. Records audio, sends it to
 * the configured STT provider, and hands the transcript to `insertTranscript`
 * — nothing auto-sends; the draft stays editable. `onNote` surfaces transient
 * problems (mic denied, empty recording, transcription failure).
 */
export function useDictation({
  insertTranscript,
  onNote,
}: {
  insertTranscript: (transcript: string) => void;
  onNote?: (note: string) => void;
}) {
  const [dictation, setDictation] = useState<DictationState>("idle");
  const [sttReady, setSttReady] = useState(false);
  const [recordSecs, setRecordSecs] = useState(0);
  const [levels, setLevels] = useState<number[]>(() =>
    Array(DICTATION_LEVEL_BARS).fill(0),
  );
  const recorderRef = useRef<MediaRecorder | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const chunksRef = useRef<Blob[]>([]);
  const discardRef = useRef(false);
  const dictTimerRef = useRef<number | null>(null);
  const dictTimeoutRef = useRef<number | null>(null);
  const audioCtxRef = useRef<AudioContext | null>(null);
  const vuTimerRef = useRef<number | null>(null);
  const levelsRef = useRef<number[]>(Array(DICTATION_LEVEL_BARS).fill(0));
  const insertRef = useRef(insertTranscript);
  insertRef.current = insertTranscript;
  const noteRef = useRef(onNote);
  noteRef.current = onNote;

  // Dictation availability — the mic only appears when STT is actually
  // configured (Tools → Speech to Text); no dead controls.
  useEffect(() => {
    getSpeechStatus()
      .then((s) => setSttReady(s.stt.ready))
      .catch(() => setSttReady(false));
  }, []);

  const stopDictationStream = useCallback(() => {
    streamRef.current?.getTracks().forEach((t) => t.stop());
    streamRef.current = null;
    if (dictTimerRef.current) {
      window.clearInterval(dictTimerRef.current);
      dictTimerRef.current = null;
    }
    if (dictTimeoutRef.current) {
      window.clearTimeout(dictTimeoutRef.current);
      dictTimeoutRef.current = null;
    }
    if (vuTimerRef.current) {
      window.clearInterval(vuTimerRef.current);
      vuTimerRef.current = null;
    }
    void audioCtxRef.current?.close().catch(() => {});
    audioCtxRef.current = null;
    levelsRef.current = Array(DICTATION_LEVEL_BARS).fill(0);
    setLevels(levelsRef.current);
  }, []);

  const finishDictation = useCallback(
    async (blob: Blob, mime: string) => {
      if (blob.size === 0) {
        setDictation("idle");
        noteRef.current?.("Nothing was recorded.");
        return;
      }
      setDictation("transcribing");
      try {
        const ext = mime.includes("webm") ? "webm" : mime.includes("mp4") ? "m4a" : "ogg";
        const out = await transcribeAudio(blob, `dictation.${ext}`);
        const t = out.transcript.trim();
        if (t) insertRef.current(t);
        else noteRef.current?.("No speech detected in the recording.");
      } catch (err) {
        noteRef.current?.(
          err instanceof Error ? err.message : "Transcription failed.",
        );
      } finally {
        setDictation("idle");
      }
    },
    [],
  );

  const stopDictation = useCallback(() => {
    const rec = recorderRef.current;
    if (rec && rec.state !== "inactive") rec.stop();
  }, []);

  const cancelDictation = useCallback(() => {
    discardRef.current = true;
    stopDictation();
  }, [stopDictation]);

  const startDictation = useCallback(async () => {
    if (typeof MediaRecorder === "undefined" || !navigator.mediaDevices?.getUserMedia) {
      noteRef.current?.("Voice recording isn't supported in this browser.");
      return;
    }
    const mime = ["audio/webm", "audio/mp4", "audio/ogg"].find((m) =>
      MediaRecorder.isTypeSupported(m),
    );
    if (!mime) {
      noteRef.current?.("No supported recording format in this browser.");
      return;
    }
    let stream: MediaStream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch (err) {
      noteRef.current?.(
        err instanceof DOMException && err.name === "NotAllowedError"
          ? "Microphone access denied — enable it in browser settings."
          : "Microphone unavailable.",
      );
      return;
    }
    streamRef.current = stream;
    chunksRef.current = [];
    discardRef.current = false;
    const rec = new MediaRecorder(stream, { mimeType: mime });
    recorderRef.current = rec;
    rec.ondataavailable = (e) => {
      if (e.data.size > 0) chunksRef.current.push(e.data);
    };
    rec.onstop = () => {
      const blob = new Blob(chunksRef.current, { type: mime });
      chunksRef.current = [];
      stopDictationStream();
      if (discardRef.current) {
        setDictation("idle");
        return;
      }
      void finishDictation(blob, mime);
    };
    rec.start(250);
    setRecordSecs(0);
    setDictation("recording");
    dictTimerRef.current = window.setInterval(() => setRecordSecs((s) => s + 1), 1000);
    // Audio-reactive level bars: RMS energy of the mic stream drives the
    // trailing bars. Visual feedback only — VAD/auto-stop stays out.
    try {
      const ctx = new AudioContext();
      audioCtxRef.current = ctx;
      void ctx.resume().catch(() => {});
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 1024;
      analyser.smoothingTimeConstant = 0.5;
      ctx.createMediaStreamSource(stream).connect(analyser);
      const buf = new Uint8Array(analyser.fftSize);
      vuTimerRef.current = window.setInterval(() => {
        analyser.getByteTimeDomainData(buf);
        let sum = 0;
        for (let i = 0; i < buf.length; i += 4) {
          const s = (buf[i] - 128) / 128;
          sum += s * s;
        }
        const rms = Math.sqrt(sum / (buf.length / 4));
        const next = [...levelsRef.current.slice(1), Math.min(1, rms * 5)];
        levelsRef.current = next;
        setLevels(next);
      }, 80);
    } catch (err) {
      // Level meter unavailable — recording still works, bars stay flat.
      console.warn("dictation level meter unavailable", err);
    }
    // Hard cap — a forgotten mic shouldn't run up unbounded audio.
    dictTimeoutRef.current = window.setTimeout(() => {
      noteRef.current?.("Recording stopped at the 60s limit.");
      stopDictation();
    }, 60_000);
  }, [finishDictation, stopDictation, stopDictationStream]);

  // Unmount — release the mic and discard any in-flight recording.
  useEffect(() => {
    return () => {
      discardRef.current = true;
      recorderRef.current?.stop?.();
      stopDictationStream();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  return {
    dictation,
    sttReady,
    recordSecs,
    levels,
    startDictation,
    stopDictation,
    cancelDictation,
  };
}
