"""Голосовой ввод: нарезка по паузам, словарь замен, чтение WAV, API на подделке и на настоящей модели.

Распознаватель в тестах API — подделка: проверяется канал (адреса, коды, загрузка
по требованию, выгрузка после простоя), а не качество модели. Настоящая модель —
один медленный тест на синтезированной фразе (eval/voice/posev.wav), пропускается,
если модели нет в build/runtime.
"""

import asyncio
import io
import os
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf
from fastapi.testclient import TestClient

from agent_rag.desktop.server import create_app
from agent_rag.settings import Settings
from agent_rag.voice.segment import SAMPLE_RATE, split_by_pauses
from agent_rag.voice.service import VoiceError, decode_wav
from agent_rag.voice.terms import DEFAULT, Terms, parse, propose

ROOT = Path(__file__).resolve().parents[2]
SPEECH = ROOT / "eval" / "voice" / "posev.wav"  # голос Windows «Irina»: «Посев образцов три, четыре, пять и шесть на среду LB.»
GIGAAM_DIR = ROOT / "build" / "runtime" / "models" / "gigaam"
TOKEN = "t" * 43
AUTH = {"Authorization": f"Bearer {TOKEN}"}
WAV = {"Content-Type": "application/octet-stream"}


def tone(seconds: float, rate: int = SAMPLE_RATE) -> np.ndarray:
    t = np.arange(int(seconds * rate)) / rate
    return (0.3 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)


def silence(seconds: float, rate: int = SAMPLE_RATE) -> np.ndarray:
    return np.zeros(int(seconds * rate), dtype=np.float32)


def wav_bytes(audio: np.ndarray, rate: int = SAMPLE_RATE) -> bytes:
    buf = io.BytesIO()
    sf.write(buf, audio, rate, format="WAV", subtype="PCM_16")
    return buf.getvalue()


# --- нарезка по паузам ---


def test_short_recording_is_one_piece():
    wav = tone(12)
    assert split_by_pauses(wav, 20) == [(0, len(wav))]


def test_long_recording_is_cut_in_pauses_not_in_words():
    # «фразы» по 8 с, между ними паузы по 0,5 с: всего ~42 с
    parts = []
    for i in range(5):
        if i:
            parts.append(silence(0.5))
        parts.append(tone(8))
    wav = np.concatenate(parts)
    pieces = split_by_pauses(wav, 20)

    assert pieces[0][0] == 0 and pieces[-1][1] == len(wav)
    assert all(a == b for (_, a), (b, _) in zip(pieces, pieces[1:]))  # без дыр и наложений
    assert all((end - start) / SAMPLE_RATE <= 20 for start, end in pieces)
    for _, end in pieces[:-1]:  # каждый разрез — внутри паузы, а не в «слове»
        assert np.abs(wav[end - 160:end + 160]).max() == 0


def test_without_pauses_cut_by_length():
    wav = tone(50)
    pieces = split_by_pauses(wav, 20)
    assert len(pieces) == 3
    assert all((end - start) / SAMPLE_RATE <= 20 for start, end in pieces)
    assert pieces[-1][1] == len(wav)


# --- словарь замен ---


def test_parse_skips_comments_and_lines_without_arrow():
    rules = parse("# комментарий\nPendorf -> Eppendorf\nбез стрелки\nWortex → вортекс\n\n pH-м => pH-метр ")
    assert rules == [("Pendorf", "Eppendorf"), ("Wortex", "вортекс"), ("pH-м", "pH-метр")]


def test_terms_replace_whole_words_ignoring_case(tmp_path):
    path = tmp_path / "voice_terms.txt"
    path.write_text("Pendorf -> Eppendorf\nE-kolly -> E. coli\n", encoding="utf-8")
    terms = Terms(path)
    assert terms.apply("пробирки pendorf и штамм E-kolly K12") == "пробирки Eppendorf и штамм E. coli K12"
    assert terms.apply("Pendorfный") == "Pendorfный"  # часть слова — не трогаем


def test_terms_file_created_with_examples_and_reloaded_on_change(tmp_path):
    path = tmp_path / "voice_terms.txt"
    terms = Terms(path)
    terms.ensure_file()
    assert path.read_text(encoding="utf-8") == DEFAULT
    assert terms.apply("Wortex") == "вортекс"
    path.write_text("Wortex -> вихревая мешалка\n", encoding="utf-8")
    os.utime(path, (time.time() + 5, time.time() + 5))  # mtime сменился — словарь перечитан
    assert terms.apply("Wortex") == "вихревая мешалка"


def test_existing_terms_file_is_not_overwritten(tmp_path):
    path = tmp_path / "voice_terms.txt"
    path.write_text("моё -> своё\n", encoding="utf-8")
    Terms(path).ensure_file()
    assert path.read_text(encoding="utf-8") == "моё -> своё\n"


# --- предложения из правок пользователя ---


def pairs(recognized, sent, terms=None):
    return [(p.wrong, p.right) for p in propose(recognized, sent, terms)]


def test_propose_finds_term_fixes_from_real_dictation():
    # живой пример автора 06.10: распознано → исправлено руками перед отправкой
    recognized = "Пробирки Эппендорф поставил в центре фугу. Штамм Еколь К-12."
    sent = "Пробирки Эппендорф поставил в центрифугу. Штамм E. coli К-12."
    assert pairs(recognized, sent) == [("центре фугу", "центрифугу"), ("Еколь", "E. coli")]


def test_propose_ignores_numbers_short_words_case_and_additions():
    assert pairs("концентрация 0,5 мл", "концентрация 0,5 моль/л") == []        # числа и единицы — не учим
    assert pairs("на 2 больше", "на 0,2 больше") == []
    assert pairs("посев на среду эльбы", "посев на среду Эльбы") == []          # только регистр
    assert pairs("посев образцов", "Заметка: посев образцов, срочно") == []     # дописано — не исправление
    assert pairs("один два три четыре пять шесть", "совсем другая фраза целиком тут") == []  # переписано целиком


def test_propose_skips_terms_already_in_dictionary(tmp_path):
    path = tmp_path / "voice_terms.txt"
    path.write_text("Еколь -> E. coli\n", encoding="utf-8")
    assert pairs("штамм Еколь", "штамм E. coli", Terms(path)) == []


def test_add_appends_line_once_and_rejects_arrows(tmp_path):
    path = tmp_path / "voice_terms.txt"
    terms = Terms(path)
    assert terms.add("Еколь", "E. coli") is True
    assert terms.add("еколь", "E. coli") is False  # уже есть (регистр не важен)
    assert terms.apply("штамм Еколь") == "штамм E. coli"
    assert path.read_text(encoding="utf-8").endswith("Еколь -> E. coli\n")
    with pytest.raises(ValueError):
        terms.add("a -> b", "c")


def test_corrections_and_terms_api(tmp_path):
    with make_client(tmp_path, FakeRecognizer()) as client:
        r = client.post("/api/voice/corrections", json={"recognized": "Штамм Еколь К-12", "sent": "Штамм E. coli К-12"})
        assert r.json() == {"proposals": [{"wrong": "Еколь", "right": "E. coli"}]}
        assert client.post("/api/voice/terms", json={"wrong": "Еколь", "right": "E. coli"}).json() == {"added": True}
        # теперь в словаре — больше не предлагается
        r = client.post("/api/voice/corrections", json={"recognized": "Штамм Еколь", "sent": "Штамм E. coli"})
        assert r.json() == {"proposals": []}
        assert client.post("/api/voice/terms", json={"wrong": "x -> y", "right": "z"}).status_code == 422


# --- чтение записи ---


def test_decode_wav_keeps_16k_mono():
    wav = decode_wav(wav_bytes(tone(1)), max_seconds=300)
    assert wav.dtype == np.float32 and len(wav) == SAMPLE_RATE


def test_decode_wav_resamples_and_mixes_down():
    stereo = np.stack([tone(2, 48000), tone(2, 48000)], axis=1)
    wav = decode_wav(wav_bytes(stereo, 48000), max_seconds=300)
    assert abs(len(wav) - 2 * SAMPLE_RATE) <= 1


def test_decode_wav_too_long_and_garbage():
    with pytest.raises(VoiceError) as long:
        decode_wav(wav_bytes(tone(3)), max_seconds=2)
    assert long.value.status == 413
    with pytest.raises(VoiceError) as bad:
        decode_wav(b"not a wav at all", max_seconds=300)
    assert bad.value.status == 422


# --- API на подделке ---


class FakeRecognizer:
    def __init__(self, available=True, text="пробирки Pendorf на вортексе"):
        self._available = available
        self.text = text
        self.model = None
        self.loads = 0
        self.unloads = 0
        self.heard: list[float] = []

    @property
    def available(self):
        return self._available

    @property
    def loaded(self):
        return self.model is not None

    def load(self):
        time.sleep(0.05)  # «грузится»
        self.loads += 1
        self.model = object()

    def unload(self):
        if self.model is not None:
            self.unloads += 1
        self.model = None

    def transcribe(self, wav):
        if self.model is None:
            self.load()
        self.heard.append(len(wav) / SAMPLE_RATE)
        return self.text


def make_client(tmp_path, recognizer, *, key="test-key", **voice):
    settings = Settings(_env_file=None, agent_data_dir=tmp_path / "AgentRAG-data", llm_api_key=key)
    if voice:
        settings = settings.model_copy(update={"voice": settings.voice.model_copy(update=voice)})

    async def open_runtime(s, layout):
        rt = SimpleNamespace(sessions=None, agent=None)
        rt.close = lambda: asyncio.sleep(0)
        return rt

    app = create_app(settings, TOKEN, ["app://renderer"], lambda: None,
                     open_runtime=open_runtime, maintenance=False, recognizer=recognizer)
    return TestClient(app, base_url="http://127.0.0.1", headers=AUTH, raise_server_exceptions=False)


def test_transcribe_returns_text_with_terms_applied(tmp_path):
    fake = FakeRecognizer()
    with make_client(tmp_path, fake) as client:
        response = client.post("/api/voice/transcribe", content=wav_bytes(tone(3)), headers=WAV)
        assert response.status_code == 200, response.text
        body = response.json()
        # словарь по умолчанию положен в папку данных и применён
        assert body["text"] == "пробирки Eppendorf на вортексе"
        assert body["audio_s"] == 3.0
        assert fake.heard == [3.0]
        assert (tmp_path / "AgentRAG-data" / "voice_terms.txt").exists()


def test_voice_works_without_llm_key(tmp_path):
    with make_client(tmp_path, FakeRecognizer(), key=None) as client:
        assert client.post("/api/voice/transcribe", content=wav_bytes(tone(1)), headers=WAV).status_code == 200


def test_prepare_loads_model_in_background(tmp_path):
    fake = FakeRecognizer()
    with make_client(tmp_path, fake) as client:
        assert client.get("/api/voice").json()["loaded"] is False
        assert client.post("/api/voice/prepare", json={}).status_code == 200
        for _ in range(50):
            if client.get("/api/voice").json()["loaded"]:
                break
            time.sleep(0.02)
        assert fake.loads == 1
        client.post("/api/voice/prepare", json={})  # уже загружена — второй раз не грузит
        client.post("/api/voice/transcribe", content=wav_bytes(tone(1)), headers=WAV)
        assert fake.loads == 1


def test_model_unloaded_after_idle(tmp_path):
    fake = FakeRecognizer()
    with make_client(tmp_path, fake, idle_unload_s=0.2) as client:
        client.post("/api/voice/transcribe", content=wav_bytes(tone(1)), headers=WAV)
        assert client.get("/api/voice").json()["loaded"] is True
        for _ in range(50):
            time.sleep(0.05)
            if not client.get("/api/voice").json()["loaded"]:
                break
        assert fake.unloads == 1


def test_no_model_in_build_is_409(tmp_path):
    with make_client(tmp_path, FakeRecognizer(available=False)) as client:
        assert client.get("/api/voice").json()["available"] is False
        assert client.post("/api/voice/prepare", json={}).status_code == 409
        assert client.post("/api/voice/transcribe", content=wav_bytes(tone(1)), headers=WAV).status_code == 409


def test_transcribe_protection(tmp_path):
    with make_client(tmp_path, FakeRecognizer(), max_seconds=2) as client:
        audio = wav_bytes(tone(1))
        assert client.post("/api/voice/transcribe", content=audio,
                           headers={**WAV, "Authorization": ""}).status_code == 401
        assert client.post("/api/voice/transcribe", content=audio,
                           headers={"Content-Type": "audio/wav"}).status_code == 415
        assert client.post("/api/voice/transcribe", content=wav_bytes(tone(3)), headers=WAV).status_code == 413
        assert client.post("/api/voice/transcribe", content=b"garbage", headers=WAV).status_code == 422


# --- настоящая модель ---


@pytest.mark.slow
@pytest.mark.skipif(not (GIGAAM_DIR / "v3_e2e_rnnt.ckpt").is_file(), reason="нет модели в build/runtime/models/gigaam")
def test_real_gigaam_recognizes_lab_phrase():
    from agent_rag.voice.recognizer import LocalGigaAM

    recognizer = LocalGigaAM(GIGAAM_DIR, "v3_e2e_rnnt", threads=4, chunk_seconds=20)
    wav = decode_wav(SPEECH.read_bytes(), max_seconds=300)
    text = recognizer.transcribe(wav).lower()
    assert "посев" in text and "образц" in text and "сред" in text
    recognizer.unload()
    assert not recognizer.loaded
