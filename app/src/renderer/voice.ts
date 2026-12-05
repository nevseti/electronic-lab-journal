// Голосовой ввод: 🎤 — запись, ещё раз 🎤 — распознать, Esc — отменить.
//
// Звук пишется сырым (AudioWorklet), собирается в WAV 16 кГц и уходит бэкенду:
// MediaRecorder дал бы сжатый webm/opus, а его без ffmpeg не прочитать.
// Модель на бэкенде начинает грузиться по нажатию (~2 с) — пока человек говорит.
// Текст встаёт в поле сообщения и НЕ отправляется: ошибки в числах («0,2» → «2»)
// человек должен успеть увидеть (Dev/MEASUREMENTS.md, «Голос»).

import { useCallback, useEffect, useRef, useState } from "react";

import type { Api, VoiceStatus } from "./api";
// no-inline: маленький файл Vite иначе вшил бы как data:-ссылку, а CSP окна
// (script-src 'self') такие скрипты не пускает — запись не начиналась бы
import workletUrl from "./recorder-worklet.js?url&no-inline";

export type VoiceState = "off" | "idle" | "starting" | "recording" | "recognizing";

const SAMPLE_RATE = 16000; // на такой частоте обучена модель

type Recording = { stop: () => Blob; abort: () => void };

function encodeWav(chunks: Float32Array[], rate: number): Blob {
  const samples = chunks.reduce((n, c) => n + c.length, 0);
  const buffer = new ArrayBuffer(44 + samples * 2);
  const view = new DataView(buffer);
  const text = (offset: number, s: string) => [...s].forEach((ch, i) => view.setUint8(offset + i, ch.charCodeAt(0)));
  text(0, "RIFF");
  view.setUint32(4, 36 + samples * 2, true);
  text(8, "WAVE");
  text(12, "fmt ");
  view.setUint32(16, 16, true); // размер блока fmt
  view.setUint16(20, 1, true); // PCM
  view.setUint16(22, 1, true); // моно
  view.setUint32(24, rate, true);
  view.setUint32(28, rate * 2, true); // байт в секунду
  view.setUint16(32, 2, true); // байт на отсчёт
  view.setUint16(34, 16, true); // бит на отсчёт
  text(36, "data");
  view.setUint32(40, samples * 2, true);
  let offset = 44;
  for (const chunk of chunks) {
    for (const v of chunk) {
      const s = Math.max(-1, Math.min(1, v));
      view.setInt16(offset, s < 0 ? s * 0x8000 : s * 0x7fff, true);
      offset += 2;
    }
  }
  return new Blob([buffer], { type: "audio/wav" });
}

async function startRecording(): Promise<Recording> {
  // Без шумоподавления и автоусиления: модель проверяли на сыром звуке микрофона
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: { channelCount: 1, echoCancellation: false, noiseSuppression: false, autoGainControl: false },
  });
  let ctx: AudioContext;
  try {
    ctx = new AudioContext({ sampleRate: SAMPLE_RATE }); // Chromium сам пересчитает частоту микрофона
  } catch {
    ctx = new AudioContext(); // не вышло — пишем как есть, бэкенд пересчитает
  }
  const release = () => {
    stream.getTracks().forEach((t) => t.stop());
    void ctx.close();
  };
  try {
    await ctx.audioWorklet.addModule(workletUrl);
  } catch (error) {
    release();
    throw error;
  }
  const source = ctx.createMediaStreamSource(stream);
  const node = new AudioWorkletNode(ctx, "recorder");
  const chunks: Float32Array[] = [];
  node.port.onmessage = (event: MessageEvent<Float32Array>) => chunks.push(event.data);
  source.connect(node);
  node.connect(ctx.destination); // выход обработчика — тишина; связь нужна, чтобы граф звука работал
  const finish = () => {
    source.disconnect();
    node.disconnect();
    release();
  };
  return {
    stop: () => {
      finish();
      return encodeWav(chunks, ctx.sampleRate);
    },
    abort: finish,
  };
}

function describeMicError(error: unknown): string {
  const name = (error as DOMException)?.name;
  if (name === "NotAllowedError") return "Нет доступа к микрофону — разрешите его в настройках Windows (Конфиденциальность → Микрофон)";
  if (name === "NotFoundError") return "Микрофон не найден";
  if (name === "NotReadableError") return "Микрофон занят другой программой";
  return `Запись не началась: ${(error as Error)?.message ?? error}`;
}

/** Состояние кнопки 🎤 и действия над ней. onText — распознанный текст для поля сообщения. */
export function useVoice(api: Api, onText: (text: string) => void) {
  const [status, setStatus] = useState<VoiceStatus | null>(null);
  const [state, setState] = useState<VoiceState>("off");
  const [elapsed, setElapsed] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const recording = useRef<Recording | null>(null);
  const startedAt = useRef(0);
  const onTextRef = useRef(onText);
  onTextRef.current = onText;

  useEffect(() => {
    let alive = true;
    api
      .voiceStatus()
      .then((s) => {
        if (!alive) return;
        setStatus(s);
        setState(s.available ? "idle" : "off"); // модели нет в сборке — кнопки нет
      })
      .catch(() => alive && setState("off"));
    return () => {
      alive = false;
      recording.current?.abort();
    };
  }, [api]);

  const start = useCallback(async () => {
    setError(null);
    setState("starting");
    api.voicePrepare().catch(() => undefined); // загрузка модели — пока человек говорит
    try {
      recording.current = await startRecording();
    } catch (err) {
      setError(describeMicError(err));
      setState("idle");
      return;
    }
    startedAt.current = performance.now();
    setElapsed(0);
    setState("recording");
  }, [api]);

  const stop = useCallback(async () => {
    const rec = recording.current;
    if (!rec) return;
    recording.current = null;
    const wav = rec.stop();
    setState("recognizing");
    try {
      const result = await api.voiceTranscribe(wav);
      if (result.text.trim()) onTextRef.current(result.text.trim());
      else setError("Ничего не распознано — попробуйте ещё раз, говорите ближе к микрофону");
    } catch (err) {
      setError(`Не распознано: ${(err as Error).message}`);
    } finally {
      setState("idle");
    }
  }, [api]);

  const cancel = useCallback(() => {
    recording.current?.abort();
    recording.current = null;
    setState("idle");
  }, []);

  const toggle = useCallback(() => {
    if (state === "idle") void start();
    else if (state === "recording") void stop();
  }, [state, start, stop]);

  // Таймер и предел длины записи
  useEffect(() => {
    if (state !== "recording") return;
    const max = status?.max_seconds ?? 300;
    const timer = window.setInterval(() => {
      const seconds = (performance.now() - startedAt.current) / 1000;
      setElapsed(seconds);
      if (seconds >= max) void stop();
    }, 250);
    return () => window.clearInterval(timer);
  }, [state, status, stop]);

  // Esc во время записи — отмена
  useEffect(() => {
    if (state !== "recording") return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") cancel();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [state, cancel]);

  return { state, elapsed, error, clearError: () => setError(null), toggle, maxSeconds: status?.max_seconds ?? 300 };
}

export function formatElapsed(seconds: number): string {
  const s = Math.floor(seconds);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}
