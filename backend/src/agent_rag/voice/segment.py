"""Нарезка записи по паузам.

GigaAM распознаёт за раз не больше 25 секунд (LONGFORM_THRESHOLD в gigaam/model.py).
Их собственная длинная запись — через pyannote и токен HuggingFace; нам это не
нужно: режем сами, по самой тихой паузе, чтобы не разрубить слово пополам.
"""

from __future__ import annotations

import numpy as np

SAMPLE_RATE = 16000


def split_by_pauses(wav: np.ndarray, max_seconds: float = 20.0, *, frame_s: float = 0.03,
                    min_pause_s: float = 0.25, sample_rate: int = SAMPLE_RATE) -> list[tuple[int, int]]:
    """Куски (начало, конец) в отсчётах, каждый не длиннее max_seconds.

    Пауза — кадры тише порога: вдвое громче самых тихих 20 % кадров (шум
    конкретного микрофона), но не громче 30 % от речи (90-й перцентиль) и не
    тише 1e-3. Без верхней границы ровный звук почти без пауз (речь на фоне
    вентилятора) весь оказывался «тишиной» и резался где попало — нашёл тест.
    Режем в середине последней паузы, которая помещается в кусок; пауз нет — по длине.
    """
    frame = int(frame_s * sample_rate)
    frames = len(wav) // frame
    limit = int(max_seconds / frame_s)
    if frames <= limit:
        return [(0, len(wav))]
    rms = np.sqrt(np.mean(wav[: frames * frame].reshape(frames, frame) ** 2, axis=1) + 1e-12)
    noise, speech = np.percentile(rms, [20, 90])
    silent = rms < max(min(float(noise) * 2, float(speech) * 0.3), 1e-3)
    pause_frames = max(int(min_pause_s / frame_s), 1)
    cuts, run = [], 0
    for i, quiet in enumerate(silent):
        run = run + 1 if quiet else 0
        if run == pause_frames:
            cuts.append(i - run // 2)
    pieces, start = [], 0
    while frames - start > limit:
        options = [c for c in cuts if start < c <= start + limit]
        cut = options[-1] if options else start + limit
        pieces.append((start * frame, cut * frame))
        start = cut
    pieces.append((start * frame, len(wav)))
    return pieces
