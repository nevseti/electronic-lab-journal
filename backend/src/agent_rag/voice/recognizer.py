"""Распознаватель речи: интерфейс и локальная реализация на GigaAM.

Интерфейс один — «звук 16 кГц → текст»: окно и API не знают, где работает
модель. Сейчас — на компьютере (решение руководства 06.10); если понадобится
распознавание на сервере, рядом встанет ещё одна реализация с тем же интерфейсом.

Все методы синхронные и долгие (секунды) — их зовут из отдельного потока.
"""

from __future__ import annotations

import gc
import logging
import time
from pathlib import Path
from typing import Protocol

import numpy as np

from agent_rag.voice.segment import SAMPLE_RATE, split_by_pauses

log = logging.getLogger(__name__)

MIN_PIECE_S = 0.25  # кусок короче — нечего распознавать (щелчок кнопки, вдох)


class Recognizer(Protocol):
    @property
    def available(self) -> bool: ...  # модель на месте — можно грузить

    @property
    def loaded(self) -> bool: ...

    def load(self) -> None: ...

    def unload(self) -> None: ...

    def transcribe(self, wav: np.ndarray) -> str: ...  # 16 кГц, моно, float32


class LocalGigaAM:
    """GigaAM на процессоре. Модель — файлы в model_dir (их кладёт build/make_runtime.py, шаг models).

    gigaam.load_model, не найдя файла, сам качает его из интернета — поэтому
    наличие файлов проверяем до вызова: программа без сети не должна никуда ходить.
    """

    def __init__(self, model_dir: Path | None, model: str, threads: int, chunk_seconds: float):
        self.model_dir = model_dir
        self.model_name = model
        self.threads = threads
        self.chunk_seconds = chunk_seconds
        self._model = None

    def _files(self) -> list[Path]:
        assert self.model_dir is not None
        files = [self.model_dir / f"{self.model_name}.ckpt"]
        if "e2e" in self.model_name:  # e2e-модели с пунктуацией — со своим токенизатором
            files.append(self.model_dir / f"{self.model_name}_tokenizer.model")
        return files

    @property
    def available(self) -> bool:
        return self.model_dir is not None and all(f.is_file() for f in self._files())

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def load(self) -> None:
        if self._model is not None:
            return
        if not self.available:
            raise FileNotFoundError(f"нет модели распознавания речи {self.model_name} в {self.model_dir}")
        started = time.perf_counter()
        import gigaam  # импорт — только когда нужен: torch и hydra грузятся ~1 с
        import torch

        # 4 потока — по замеру быстрее 8 и 14: работа остаётся на производительных ядрах.
        # docling работает отдельным процессом, эта настройка его не касается.
        torch.set_num_threads(self.threads)
        # fp16 на процессоре GigaAM всё равно не включает; явно — чтобы не гадать
        self._model = gigaam.load_model(self.model_name, fp16_encoder=False, device="cpu",
                                        download_root=str(self.model_dir))
        log.info("модель речи %s загружена за %.1f с", self.model_name, time.perf_counter() - started)

    def unload(self) -> None:
        if self._model is not None:
            self._model = None
            gc.collect()
            log.info("модель речи выгружена после простоя")

    def transcribe(self, wav: np.ndarray) -> str:
        import torch

        self.load()
        texts = []
        with torch.inference_mode():
            for start, end in split_by_pauses(wav, self.chunk_seconds):
                if end - start < MIN_PIECE_S * SAMPLE_RATE:
                    continue
                piece = torch.from_numpy(np.ascontiguousarray(wav[start:end])).unsqueeze(0)
                length = torch.full([1], piece.shape[-1])
                # forward + _decode — то же, что model.transcribe(путь), но без чтения файла
                # через ffmpeg: звук уже у нас в памяти. _decode — внутренний метод GigaAM,
                # версия закреплена в requirements.txt коммитом.
                encoded, encoded_len = self._model.forward(piece, length)
                text = self._model._decode(encoded, encoded_len, length)[0][0].strip()
                if text:
                    texts.append(text)
        return " ".join(texts)
