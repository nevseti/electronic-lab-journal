"""HTTP API бэкенда для окна Electron: чат с агентом, отмена правки, служебное.

Защита (веб без входа по паролю, на ПК рядом работают чужие программы):
- слушаем только 127.0.0.1 (это делает launch.py);
- заголовок Host — только 127.0.0.1 / localhost: защита от DNS rebinding,
  как в agent-rag;
- **токен на каждый запуск**: Electron генерирует случайный токен, передаёт
  бэкенду в окружении, а окну — через preload. Без токена любая программа
  на этом ПК могла бы управлять агентом. Без токена открыт только /api/health;
- CORS разрешён только для origin окна (app://renderer, в разработке — ещё
  адрес dev-сервера Vite): окно и API — разные origin;
- изменяющие запросы — только JSON (require_json, как в agent-rag).

Чат — перенос channels/api.py из agent-rag: пользователь один (desktop-local),
сессия создаётся первым сообщением. Новое: «Отменить» правку хода и проверка
ключа модели до его сохранения. Без ключа бэкенд работает, но чат отвечает
409 — окно в это время показывает мастер первого запуска.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import platform
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from openai import APIConnectionError, APIStatusError, AsyncOpenAI, AuthenticationError
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from agent_rag.agent.core import UndoError
from agent_rag.agent.maintenance import background_maintenance
from agent_rag.agent.runtime import Runtime
from agent_rag.desktop import journal, user_settings
from agent_rag.ingest.store import AttachmentError, AttachmentStore
from agent_rag.layout import Layout
from agent_rag.logs import session_scope
from agent_rag.settings import SETTINGS_FILE, Settings
from agent_rag.sync.engine import MassDeleteError
from agent_rag.sync.remote import WebDavAuthError, WebDavError
from agent_rag.sync.service import SyncService, check_connection
from agent_rag.voice.recognizer import LocalGigaAM, Recognizer
from agent_rag.voice.service import VoiceError, VoiceService
from agent_rag.voice.terms import FILE_NAME as VOICE_TERMS_FILE
from agent_rag.voice.terms import Terms, propose

log = logging.getLogger(__name__)

ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
SAMPLE_PDF = Path(__file__).parent / "assets" / "sample.pdf"
DOCLING_TIMEOUT_S = 300
KEY_CHECK_TIMEOUT_S = 20
USER = "desktop-local"  # пользователь один; папка его чатов — .agent/chat/desktop-local

OpenRuntime = Callable[[Settings, Layout], Awaitable[Any]]


# --- формы запросов и ответов ---


class SessionOut(BaseModel):
    id: str
    created_at: str
    updated_at: str
    title: str
    turns: int


class AttachmentRef(BaseModel):
    name: str
    path: str | None = None  # куда сохранён оригинал; None — в заметки не попал


class TurnOut(BaseModel):
    n: int
    at: str
    user: str
    answer: str
    sources: list[str]
    changed_files: list[str]
    can_undo: bool
    undone: bool
    attachments: list[AttachmentRef] = []


class SessionDetail(BaseModel):
    id: str
    turns: list[TurnOut]


class MessageIn(BaseModel):
    text: str
    attachments: list[str] = Field(default_factory=list, max_length=10)  # id разобранных вложений


class AnswerOut(BaseModel):
    n: int
    answer: str
    sources: list[str]
    changed_files: list[str]
    can_undo: bool
    model_calls: int
    seconds: float
    attachments: list[AttachmentRef] = []


class AttachmentOut(BaseModel):
    id: str
    name: str
    kind: str
    size: int
    status: str  # processing | ready | error
    error: str | None = None
    method: str | None = None
    pages: int = 0
    chars: int = 0
    seconds: float = 0.0
    warnings: list[str] = []


class UndoOut(BaseModel):
    n: int
    commit: str | None
    files: list[str]


class KeyIn(BaseModel):
    key: str
    # со страницы «Модель» ключ проверяется против адреса и модели из формы,
    # ещё не сохранённых; в мастере — против текущих
    base_url: str | None = None
    chat_model: str | None = None


class KeyCheckOut(BaseModel):
    ok: bool
    detail: str
    models: list[str] = Field(default_factory=list)


class VoiceCorrectionsIn(BaseModel):
    recognized: str = Field(max_length=20000)  # что распознала модель (после словаря)
    sent: str = Field(max_length=20000)        # что человек отправил после правки


class VoiceTermIn(BaseModel):
    wrong: str = Field(min_length=1, max_length=200)
    right: str = Field(max_length=200)


class SyncRunIn(BaseModel):
    confirm_delete: bool = False  # «да, удалить» после предупреждения о массовом удалении


class SyncCheckIn(BaseModel):
    base_url: str
    folder: str
    username: str
    password: str = Field("", max_length=1000)


# --- состояние процесса ---


@dataclass
class State:
    settings: Settings
    layout: Layout
    runtime_dir: Path | None
    started_at: float = field(default_factory=time.perf_counter)
    timings: dict[str, float] = field(default_factory=dict)
    runtime: Any = None  # agent.runtime.Runtime; None — ключа нет, чат недоступен
    attachments: AttachmentStore | None = None
    runtime_error: str | None = None
    sync: SyncService | None = None  # None — агент не запущен (нет ключа): синхронизации не с чем работать
    voice: VoiceService | None = None  # голос работает и без ключа модели: распознавание — на компьютере

    @property
    def docling_models(self) -> Path | None:
        return self.runtime_dir / "models" if self.runtime_dir else None


def _version(package: str) -> str | None:
    try:
        return metadata.version(package)
    except metadata.PackageNotFoundError:
        return None


class ModelsError(Exception):
    """Список моделей не получен — текст для пользователя."""


async def list_models(base_url: str, key: str, http_client: Any = None) -> list[str]:
    """Модели, доступные ключу. Каталог LiteLLM отдаёт только имена: размер окна
    контекста нашему ключу не виден (/model/info — 403), его задаёт профиль."""
    client = AsyncOpenAI(base_url=base_url, api_key=key, timeout=KEY_CHECK_TIMEOUT_S, max_retries=0,
                         http_client=http_client)
    try:
        # Список, а не sorted(... async for ...): sorted не умеет асинхронный
        # генератор — так и упало при первом живом запуске страницы «Модель»
        models = [m.id async for m in client.models.list()]
        return sorted(models)
    except AuthenticationError:
        raise ModelsError("ключ не подошёл — сервер моделей его не принял") from None
    except APIConnectionError:
        raise ModelsError(f"нет связи с сервером моделей {base_url}") from None
    except APIStatusError as error:
        raise ModelsError(f"сервер моделей ответил {error.status_code}") from None
    finally:
        await client.close()


async def check_api_key(base_url: str, chat_model: str, key: str) -> KeyCheckOut:
    """Подходит ли ключ: список моделей эндпоинта — самый дешёвый запрос с ключом.

    Проверяем до сохранения: иначе опечатка в ключе выяснилась бы только на
    первом сообщении, ответом «не получилось получить ответ модели».
    """
    try:
        models = await list_models(base_url, key)
    except ModelsError as error:
        return KeyCheckOut(ok=False, detail=str(error))
    if chat_model not in models:
        if not models:
            return KeyCheckOut(ok=False, detail="Ключ принят. Сервер вернул пустой список моделей.")
        return KeyCheckOut(ok=False, detail=f"Ключ принят. Выберите доступную модель вместо {chat_model}.", models=models)
    return KeyCheckOut(ok=True, detail=f"ключ подошёл, доступно моделей: {len(models)}", models=models)


def create_app(
    settings: Settings,
    token: str,
    origins: list[str],
    request_shutdown: Callable[[], None],
    *,
    runtime_dir: Path | None = None,
    open_runtime: OpenRuntime = Runtime.open,
    maintenance: bool = True,
    sync_transport: Any = None,
    recognizer: Recognizer | None = None,
) -> FastAPI:
    layout = Layout(settings.agent_data_dir)
    state = State(settings=settings, layout=layout, runtime_dir=runtime_dir)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        layout.ensure()
        async with contextlib.AsyncExitStack() as stack:
            # Вложения принимаются и без ключа: документы docling разберёт и так,
            # фото без ключа получат понятную ошибку
            state.attachments = AttachmentStore(layout.service_dir / "inbox", settings.ingest)
            stack.push_async_callback(state.attachments.close)
            # Голос — тоже без ключа: модель на компьютере, грузится по первому нажатию 🎤
            if recognizer is None:
                model_dir = runtime_dir / "models" / "gigaam" if runtime_dir else None
                recognizer_ = LocalGigaAM(model_dir, settings.voice.model,
                                          settings.voice.threads, settings.voice.chunk_seconds)
            else:
                recognizer_ = recognizer  # тесты — подделка
            terms = Terms(layout.root / VOICE_TERMS_FILE)
            terms.ensure_file()
            state.voice = VoiceService(settings.voice, recognizer_, terms)
            stack.push_async_callback(state.voice.close)
            if purged := state.attachments.purge():
                log.info("удалено входящих вложений старше %s дн.: %d", settings.ingest.inbox_retention_days, purged)
            if settings.llm_api_key is None:
                log.warning("нет API-ключа модели — чат недоступен до его ввода")
            else:
                started = time.perf_counter()
                try:
                    state.runtime = await open_runtime(settings, layout)
                except Exception as error:
                    # Не роняем бэкенд: окно покажет причину, а не «перезапуск» по кругу.
                    log.exception("агент не запустился")
                    state.runtime_error = f"{type(error).__name__}: {error}"
                else:
                    stack.push_async_callback(state.runtime.close)
                    if maintenance:
                        await stack.enter_async_context(
                            background_maintenance(state.runtime, settings.maintenance))
                    # Облако — после агента: пришедшие файлы коммитятся и индексируются его частями.
                    # Закрывается раньше агента (стек — в обратном порядке).
                    state.sync = SyncService(state.runtime, settings, layout, transport=sync_transport)
                    stack.push_async_callback(state.sync.close)
                    if maintenance:
                        state.sync.start()
                state.timings["open_runtime_s"] = round(time.perf_counter() - started, 2)
            state.timings["startup_s"] = round(time.perf_counter() - state.started_at, 2)
            log.info("бэкенд готов: %s", state.timings)
            yield

    app = FastAPI(title="agent-rag desktop", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.agent = state
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=ALLOWED_HOSTS)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type"],
    )

    def require_token(request: Request) -> None:
        scheme, _, given = request.headers.get("authorization", "").partition(" ")
        # compare_digest — сравнение за постоянное время: по времени ответа
        # нельзя подбирать токен по символу
        if scheme != "Bearer" or not hmac.compare_digest(given.encode(), token.encode()):
            raise HTTPException(401, "нужен токен запуска")

    def require_json(request: Request) -> None:
        content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if content_type != "application/json":
            raise HTTPException(415, "нужен Content-Type: application/json")

    def runtime() -> Any:
        if state.runtime is None:
            if state.runtime_error:
                raise HTTPException(503, f"агент не запустился: {state.runtime_error}")
            raise HTTPException(409, "нет API-ключа модели — введите его в окне приложения")
        return state.runtime

    def open_session(rt: Any, session_id: str):
        try:
            return rt.sessions.get(USER, session_id)
        except KeyError:
            raise HTTPException(404, "нет такого чата") from None

    def turn_out(turn, undone: set[int]) -> TurnOut:
        return TurnOut(n=turn.n, at=turn.at, user=turn.user, answer=turn.answer, sources=turn.sources,
                       changed_files=turn.changed_files, undone=turn.n in undone,
                       can_undo=bool(turn.commits) and turn.n not in undone,
                       attachments=[AttachmentRef(**a) for a in turn.attachments])

    def attachment_store() -> AttachmentStore:
        assert state.attachments is not None  # создаётся в lifespan до первого запроса
        return state.attachments

    def voice_service() -> VoiceService:
        assert state.voice is not None  # создаётся в lifespan до первого запроса
        return state.voice

    @app.get("/api/health")
    async def health() -> dict:
        return {"ok": True}

    api = APIRouter(prefix="/api", dependencies=[Depends(require_token)])

    # --- служебное ---

    @api.get("/info")
    async def info() -> dict:
        models = state.docling_models
        return {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "data_dir": str(layout.root),
            "runtime_dir": str(runtime_dir) if runtime_dir else None,
            "timings": state.timings,
            "llm": {
                "configured": settings.llm_api_key is not None,
                "base_url": settings.llm.base_url,
                "chat_model": settings.llm.chat_model,
                "agent_ready": state.runtime is not None,
                "error": state.runtime_error,
            },
            "packages": {
                name: _version(name)
                for name in ("fastapi", "chromadb", "docling-slim", "torch", "openai")
            },
            "docling_models": bool(models and models.is_dir() and any(models.iterdir())),
            "voice": voice_service().status(),
        }

    @api.post("/setup/check-key", response_model=KeyCheckOut, dependencies=[Depends(require_json)])
    async def setup_check_key(body: KeyIn):
        """Проверить ключ, не сохраняя его: сохраняет и передаёт бэкенду Electron (зашифрованно)."""
        key = body.key.strip()
        if not key:
            return KeyCheckOut(ok=False, detail="ключ пустой")
        return await check_api_key(body.base_url or settings.llm.base_url,
                                   body.chat_model or settings.llm.chat_model, key)

    # --- страница «Модель» ---

    @api.get("/settings")
    async def get_settings() -> dict:
        """Что показать на странице «Модель»: текущие значения и встроенные — для «Сбросить»."""
        return {
            "llm": {"base_url": settings.llm.base_url, "chat_model": settings.llm.chat_model,
                    "profile": settings.llm.profile},
            "profiles": {pid: p.model_dump() for pid, p in settings.profiles.items()},
            "builtin": {pid: p.model_dump() for pid, p in user_settings.packaged_profiles().items()},
            "key_saved": settings.llm_api_key is not None,
        }

    @api.post("/settings", dependencies=[Depends(require_json)])
    async def save_settings(body: user_settings.SettingsIn) -> dict:
        """Записать settings.json. Применяются после перезапуска бэкенда — его делает Electron:
        клиент модели и агент собираются при запуске, поменять их на лету — лишняя сложность."""
        path = layout.root / SETTINGS_FILE
        try:
            user_settings.save(path, body)
        except user_settings.SettingsError as error:
            raise HTTPException(422, str(error)) from None
        log.info("настройки сохранены: модель %s, профиль %s", body.llm.chat_model, body.llm.profile)
        return {"saved": True, "restart_needed": True}

    # --- облако (WebDAV) ---

    @api.get("/sync")
    async def sync_status() -> dict:
        """Настройки облака (без пароля) и как прошла последняя синхронизация."""
        cfg = settings.sync
        status = state.sync.status() if state.sync else {"configured": False, "enabled": cfg.enabled}
        return {
            "settings": {"enabled": cfg.enabled, "base_url": cfg.base_url, "folder": cfg.folder,
                         "username": cfg.username, "interval_s": cfg.interval_s},
            "password_saved": settings.webdav_password is not None,
            "agent_ready": state.runtime is not None,
            **status,
        }

    @api.post("/sync/run", dependencies=[Depends(require_json)])
    async def sync_run(body: SyncRunIn) -> dict:
        """Кнопка «Синхронизировать». Ждёт конца прохода (секунды; первый — дольше)."""
        if state.sync is None or not state.sync.configured:
            raise HTTPException(409, "синхронизация не настроена")
        try:
            report = await state.sync.run(allow_mass_delete=body.confirm_delete)
        except MassDeleteError as error:
            raise HTTPException(409, str(error)) from None
        except WebDavError as error:
            raise HTTPException(502, str(error)) from None
        return {"summary": report.summary(), **vars(report)}

    @api.post("/sync/check", dependencies=[Depends(require_json)])
    async def sync_check(body: SyncCheckIn) -> dict:
        """«Проверить подключение» — с введёнными в окне данными, ничего не сохраняя.
        Пароль не ввели — берётся сохранённый."""
        password = body.password or (settings.webdav_password.get_secret_value() if settings.webdav_password else "")
        if not password:
            return {"ok": False, "message": "нет пароля"}
        try:
            user_settings.validate_sync(user_settings.SyncIn(
                enabled=True, base_url=body.base_url, folder=body.folder,
                username=body.username, interval_s=settings.sync.interval_s))
            return await check_connection(body.base_url, body.folder, body.username, password)
        except user_settings.SettingsError as error:
            return {"ok": False, "message": str(error)}
        except WebDavAuthError as error:
            return {"ok": False, "message": str(error)}
        except WebDavError as error:
            return {"ok": False, "message": str(error)}

    @api.post("/settings/sync", dependencies=[Depends(require_json)])
    async def save_sync_settings(body: user_settings.SyncIn) -> dict:
        """Записать раздел sync в settings.json. Пароль сохраняет Electron (зашифрованно),
        применяется всё перезапуском бэкенда, как и страница «Модель»."""
        try:
            user_settings.save_sync(layout.root / SETTINGS_FILE, body)
        except user_settings.SettingsError as error:
            raise HTTPException(422, str(error)) from None
        log.info("настройки облака сохранены: %s, папка %s, включено %s", body.base_url, body.folder, body.enabled)
        return {"saved": True, "restart_needed": True}

    @api.get("/llm/models")
    async def llm_models(base_url: str | None = None) -> dict:
        """Модели для выпадающего списка — с сохранённым ключом."""
        if settings.llm_api_key is None:
            raise HTTPException(409, "нет API-ключа модели")
        try:
            return {"models": await list_models(base_url or settings.llm.base_url, settings.api_key)}
        except ModelsError as error:
            raise HTTPException(502, str(error)) from None

    @api.post("/diagnostics/docling", dependencies=[Depends(require_json)])
    async def docling_check() -> dict:
        """Разобрать встроенный PDF отдельным процессом — как будет в этапе 4.

        Проверяет, что torch, модели и docling работают внутри exe без сети.
        """
        models = state.docling_models
        if not models or not models.is_dir():
            raise HTTPException(409, "нет папки моделей docling (AGENT_RUNTIME_DIR)")
        started = time.perf_counter()
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "agent_rag.desktop.docling_check",
            str(SAMPLE_PDF), str(models),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), DOCLING_TIMEOUT_S)
        except TimeoutError:
            proc.kill()
            raise HTTPException(504, f"docling не уложился в {DOCLING_TIMEOUT_S} с")
        if proc.returncode != 0:
            log.error("docling_check упал: %s", err.decode("utf-8", "replace")[-2000:])
            raise HTTPException(500, "docling упал, подробности в логе")
        result = json.loads(out.decode("utf-8"))
        result["total_s"] = round(time.perf_counter() - started, 2)
        return result

    @api.post("/shutdown", dependencies=[Depends(require_json)])
    async def shutdown() -> dict:
        """Корректная остановка: Windows не умеет мягкий SIGTERM, поэтому так."""
        request_shutdown()
        return {"ok": True}

    # --- чат ---

    @api.get("/sessions", response_model=list[SessionOut])
    async def list_sessions():
        """Чаты, свежие сверху. Заголовок — первое сообщение."""
        return [SessionOut(**vars(i)) for i in runtime().sessions.list_sessions(USER)]

    @api.post("/sessions", response_model=SessionOut, dependencies=[Depends(require_json)])
    async def new_session():
        """Новый чат — новая сессия, контекст модели с нуля."""
        return SessionOut(**vars(runtime().sessions.new(USER).info()))

    @api.get("/sessions/{session_id}", response_model=SessionDetail)
    async def get_session(session_id: str):
        session = open_session(runtime(), session_id)
        undone = set(session.undone())
        return SessionDetail(id=session.id, turns=[turn_out(t, undone) for t in session.turns()])

    @api.post("/sessions/{session_id}/messages", response_model=AnswerOut,
              dependencies=[Depends(require_json)])
    async def send_message(session_id: str, body: MessageIn):
        """Ход агента: ждёт ответа модели (обычно 5–10 с) и возвращает его с источниками."""
        rt = runtime()
        text = body.text.strip()
        if not text and not body.attachments:
            raise HTTPException(422, "пустое сообщение")
        if len(text) > settings.web.max_message_chars:
            raise HTTPException(422, f"сообщение длиннее {settings.web.max_message_chars} символов")
        session = open_session(rt, session_id)
        try:
            files = attachment_store().for_turn(body.attachments)
        except AttachmentError as error:
            raise HTTPException(409, str(error)) from None
        with session_scope(session.id):
            try:
                result = await rt.agent.run_turn(session, text, attachments=files)
            except Exception:
                # Точка входа ловит исключения сама: иначе трейсбек ушёл бы мимо нашего лога.
                log.exception("ход в окне не удался")
                raise HTTPException(500, "ход не удался, подробности в .agent/log/app.log") from None
        if result.changed_files and state.sync:
            state.sync.poke()
        return AnswerOut(n=result.n, answer=result.answer, sources=result.sources,
                         changed_files=result.changed_files, can_undo=bool(result.commits),
                         model_calls=result.model_calls, seconds=round(result.seconds, 1),
                         attachments=[AttachmentRef(**a) for a in result.attachments])

    # --- вложения ---

    @api.post("/attachments", response_model=AttachmentOut)
    async def upload_attachment(request: Request, name: str = ""):
        """Файл — телом запроса, имя — в адресе. Разбор идёт в фоне: статус — GET /attachments/{id}.

        Только application/octet-stream: как и с JSON, такой запрос чужая
        страница без разрешения CORS не отправит (а токен и так нужен).
        """
        content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if content_type != "application/octet-stream":
            raise HTTPException(415, "нужен Content-Type: application/octet-stream")
        limit = int(settings.ingest.max_file_mb * 1024 * 1024)
        if int(request.headers.get("content-length") or 0) > limit:
            raise HTTPException(413, f"файл больше {settings.ingest.max_file_mb:g} МБ")
        data = await request.body()
        try:
            info = await attachment_store().add(name, data)
        except AttachmentError as error:
            raise HTTPException(422, str(error)) from None
        return AttachmentOut(**vars(info))

    @api.get("/attachments/{att_id}", response_model=AttachmentOut)
    async def attachment_info(att_id: str):
        try:
            return AttachmentOut(**vars(attachment_store().info(att_id)))
        except AttachmentError as error:
            raise HTTPException(404, str(error)) from None

    @api.get("/attachments/{att_id}/text")
    async def attachment_text(att_id: str) -> dict:
        """Текст разбора — посмотреть, что увидит агент."""
        try:
            return {"markdown": attachment_store().text(att_id)}
        except AttachmentError as error:
            raise HTTPException(404, str(error)) from None

    # --- голос ---

    @api.get("/voice")
    async def voice_status() -> dict:
        """Есть ли модель в сборке, загружена ли она сейчас."""
        return voice_service().status()

    @api.post("/voice/prepare", dependencies=[Depends(require_json)])
    async def voice_prepare() -> dict:
        """Нажата 🎤 — начать загрузку модели (~2 с), пока человек говорит. Возвращается сразу."""
        try:
            voice_service().prepare()
        except VoiceError as error:
            raise HTTPException(error.status, str(error)) from None
        return voice_service().status()

    @api.post("/voice/transcribe")
    async def voice_transcribe(request: Request) -> dict:
        """Запись (WAV) — телом запроса, как вложения; ответ — текст для поля сообщения.

        Только application/octet-stream — по той же причине, что у вложений: такой
        запрос чужая страница без разрешения CORS не отправит.
        """
        content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if content_type != "application/octet-stream":
            raise HTTPException(415, "нужен Content-Type: application/octet-stream")
        # 16 кГц × 16 бит = 32 КБ в секунду; с запасом на другую частоту окна
        limit = int(settings.voice.max_seconds * 48000 * 2 * 2) + 1024
        if int(request.headers.get("content-length") or 0) > limit:
            raise HTTPException(413, f"запись длиннее {settings.voice.max_seconds / 60:g} мин")
        data = await request.body()
        try:
            return await voice_service().transcribe(data)
        except VoiceError as error:
            raise HTTPException(error.status, str(error)) from None
        except Exception:
            log.exception("распознавание речи не удалось")
            raise HTTPException(500, "распознавание не удалось, подробности в .agent/log/app.log") from None

    @api.post("/voice/corrections", dependencies=[Depends(require_json)])
    async def voice_corrections(body: VoiceCorrectionsIn) -> dict:
        """Что человек поправил в распознанном перед отправкой — окно предложит «Запомнить?».
        Словарь пополняется на реальной работе, а не вписыванием терминов заранее."""
        found = propose(body.recognized, body.sent, voice_service().terms)
        return {"proposals": [{"wrong": p.wrong, "right": p.right} for p in found]}

    @api.post("/voice/terms", dependencies=[Depends(require_json)])
    async def voice_add_term(body: VoiceTermIn) -> dict:
        """«Запомнить» — строка в voice_terms.txt; действует со следующей диктовки."""
        try:
            added = voice_service().terms.add(body.wrong, body.right)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        return {"added": added}

    @api.post("/sessions/{session_id}/turns/{n}/undo", response_model=UndoOut,
              dependencies=[Depends(require_json)])
    async def undo_turn(session_id: str, n: int):
        """«Отменить» под ответом: откатить записи агента в этом ходе."""
        rt = runtime()
        session = open_session(rt, session_id)
        try:
            record = await rt.agent.undo_turn(session, n)
        except UndoError as error:
            raise HTTPException(409, str(error)) from None
        if state.sync:
            state.sync.poke()
        return UndoOut(n=record.n, commit=record.commit, files=record.files)

    journal.register(api, state, attachment_store, require_json)
    app.include_router(api)
    return app
