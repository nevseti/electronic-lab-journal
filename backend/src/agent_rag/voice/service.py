"""Голосовой ввод для API: загрузка модели по требованию, одна диктовка за раз, выгрузка после простоя.

Модель занимает ~1,3 ГБ памяти — держать её всегда незачем: грузится, когда
пользователь нажал 🎤 (за ~2 с, пока он говорит), и выгружается после простоя.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import time

import numpy as np
import soundfile as sf

from agent_rag.settings import VoiceSettings
from agent_rag.voice.recognizer import Recognizer
from agent_rag.voice.segment import SAMPLE_RATE
from agent_rag.voice.terms import Terms

log = logging.getLogger(__name__)


class VoiceError(Exception):
    """Ошибка для пользователя; status — код ответа API."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def decode_wav(data: bytes, max_seconds: float) -> np.ndarray:
    """WAV любой частоты → 16 кГц, моно, float32. Окно присылает 16 кГц; другое — пересчитываем."""
    try:
        info = sf.info(io.BytesIO(data))
    except Exception:
        raise VoiceError(422, "запись не читается: нужен WAV") from None
    if info.frames / info.samplerate > max_seconds:
        raise VoiceError(413, f"запись длиннее {max_seconds / 60:g} мин")
    audio, rate = sf.read(io.BytesIO(data), dtype="float32", always_2d=True)
    wav = audio.mean(axis=1)
    if rate != SAMPLE_RATE:
        import torch
        import torchaudio.functional as F

        wav = F.resample(torch.from_numpy(wav), rate, SAMPLE_RATE).numpy()
    return np.ascontiguousarray(wav, dtype=np.float32)


class VoiceService:
    def __init__(self, settings: VoiceSettings, recognizer: Recognizer, terms: Terms):
        self.settings = settings
        self.recognizer = recognizer
        self.terms = terms
        self._lock = asyncio.Lock()  # модель одна: загрузка и распознавание — по очереди
        self._loading: asyncio.Task | None = None
        self._idle: asyncio.Task | None = None
        self.last_error: str | None = None

    def status(self) -> dict:
        return {
            "available": self.recognizer.available,
            "loaded": self.recognizer.loaded,
            "loading": self._loading is not None and not self._loading.done(),
            "model": self.settings.model,
            "max_seconds": self.settings.max_seconds,
            "error": self.last_error,
        }

    def _require_model(self) -> None:
        if not self.recognizer.available:
            raise VoiceError(409, "модели распознавания речи нет в этой сборке")

    async def _load(self) -> None:
        async with self._lock:
            if self.recognizer.loaded:
                return
            try:
                await asyncio.to_thread(self.recognizer.load)
                self.last_error = None
            except Exception as error:
                log.exception("модель речи не загрузилась")
                self.last_error = f"{type(error).__name__}: {error}"
                raise

    def prepare(self) -> None:
        """Начать загрузку в фоне и сразу вернуться: окно зовёт это по нажатию 🎤."""
        self._require_model()
        if self.recognizer.loaded or (self._loading and not self._loading.done()):
            return
        self._loading = asyncio.create_task(self._load())
        # ошибка фоновой загрузки уже в логе и в last_error — не «Task exception was never retrieved»
        self._loading.add_done_callback(lambda t: t.cancelled() or t.exception())
        self._schedule_unload()

    async def transcribe(self, data: bytes) -> dict:
        self._require_model()
        wav = await asyncio.to_thread(decode_wav, data, self.settings.max_seconds)
        audio_s = len(wav) / SAMPLE_RATE
        await self._load()
        started = time.perf_counter()
        async with self._lock:
            raw = await asyncio.to_thread(self.recognizer.transcribe, wav)
        seconds = time.perf_counter() - started
        text = self.terms.apply(raw)
        self._schedule_unload()
        log.info("голос: %.1f с речи → %d симв. за %.2f с", audio_s, len(text), seconds)
        return {"text": text, "audio_s": round(audio_s, 1), "seconds": round(seconds, 2)}

    def _schedule_unload(self) -> None:
        if self._idle:
            self._idle.cancel()
        self._idle = asyncio.create_task(self._unload_later())

    async def _unload_later(self) -> None:
        await asyncio.sleep(self.settings.idle_unload_s)
        async with self._lock:
            await asyncio.to_thread(self.recognizer.unload)

    async def close(self) -> None:
        for task in (self._idle, self._loading):
            if task and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self.recognizer.unload()
