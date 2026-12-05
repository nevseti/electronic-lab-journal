"""Все настройки проекта в одном объекте.

Откуда берутся значения (сверху — главнее):
1. переменные окружения — так Electron передаёт бэкенду папку данных и ключ;
2. `.env` в текущей папке — только для запуска команд из исходников;
3. `settings.json` в папке данных (AGENT_DATA_DIR) — то, что пользователь
   поменял в окне настроек (этап 3);
4. `config.toml` рядом с этим файлом — значения по умолчанию, едут в exe.

Вложенные поля переопределяются через `__`: `LLM__CHAT_MODEL=qwen-fast`.

Отличие от agent-rag: ключ модели необязателен. Десктоп запускается и без
него — окно показывает мастер первого запуска, где ключ вводят.
"""

import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    JsonConfigSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

DEFAULT_CONFIG = Path(__file__).with_name("config.toml")
SETTINGS_FILE = "settings.json"


def settings_file() -> Path | None:
    """settings.json в папке данных; без AGENT_DATA_DIR его нет."""
    data_dir = os.environ.get("AGENT_DATA_DIR")
    return Path(data_dir).expanduser() / SETTINGS_FILE if data_dir else None


class MissingApiKey(RuntimeError):
    """Ключа модели нет — всё, что ходит в модель, недоступно до его ввода."""


class RequestProfile(BaseModel):
    """Профиль параметров запроса к чат-модели — страница «Модель» в окне.

    Пусто (None / top_k=0) — параметр не передаётся, действует умолчание
    сервера. Смысл каждого поля и выбранные значения — Dev/ARCHITECTURE.md,
    «Параметры LLM»; замер — Dev/MEASUREMENTS.md.
    """

    name: str
    context_window: int = Field(131072, ge=1024)   # окно модели: каталог нашему ключу закрыт — задаём сами
    safety_margin: int = Field(0, ge=0)            # запас на неточный подсчёт токенов; 0 — 3% окна
    max_tokens: int | None = Field(None, ge=16)    # потолок ответа
    temperature: float | None = Field(None, ge=0, le=2)
    top_p: float | None = Field(None, gt=0, le=1)
    top_k: int = Field(0, ge=0)                    # 0 — не передавать
    repetition_penalty: float | None = Field(None, gt=0, le=2)
    presence_penalty: float | None = Field(None, ge=-2, le=2)
    # off — рассуждения выключены во всех вызовах, on — включены во всех,
    # request — как задано для вызова в [agent] (thinking_tools / thinking_final)
    thinking: Literal["off", "on", "request"] = "off"
    # json_object — «ответь JSON-объектом»; json_schema — строгая схема итогового
    # ответа, форму гарантирует грамматика сервера (XGrammar в vLLM)
    structured_output: Literal["json_object", "json_schema"] = "json_object"
    # False — сервер отдаёт только первый вызов тулза из нескольких (проверено 28.09)
    parallel_tool_calls: bool = True

    @property
    def margin(self) -> int:
        return self.safety_margin or -(-self.context_window * 3 // 100)  # 3%, с округлением вверх


class LLMSettings(BaseModel):
    base_url: str
    chat_model: str
    profile: str  # активный профиль запроса — ключ в [profiles]
    embed_document_model: str
    embed_query_model: str
    embedding_dim: int
    rerank_model: str
    timeout_s: float
    max_retries: int
    embed_batch_size: int


class IndexSettings(BaseModel):
    extensions: list[str]
    chunk_size: int
    chunk_overlap: int


class SearchSettings(BaseModel):
    candidates: int
    rerank: bool
    max_files: int
    small_file_chars: int
    neighbors: int
    max_chunks_per_file: int
    max_result_chars: int


class ToolSettings(BaseModel):
    list_max_depth: int
    list_max_entries: int
    read_max_chars: int
    read_extensions: list[str]
    write_extensions: list[str]
    create_extensions: list[str]
    git_timeout_s: float


class AgentSettings(BaseModel):
    history_turns: int
    max_tool_calls: int
    max_tool_rounds: int
    thinking_tools: bool
    thinking_final: bool
    write_mode: Literal["rewrite", "verbatim"]


class LogSettings(BaseModel):
    file_level: str
    console_level: str
    retention_days: int


class MaintenanceSettings(BaseModel):
    reconcile_interval_s: float
    tool_log_retention_days: int


class IngestSettings(BaseModel):
    """Вложения: разбор файлов (этап 4). Числа подобраны замером — Dev/MEASUREMENTS.md."""

    max_file_mb: float            # больше — отказ до разбора
    max_pages: int                # PDF длиннее — отказ: разбор шёл бы минутами
    max_vlm_pages: int            # страниц-сканов, которые читает модель, не больше
    scan_page_min_chars: int      # текста на странице меньше — страница считается сканом
    max_chars_to_model: int       # сколько текста вложения уходит в ход агента
    vlm_image_side: int           # фото уменьшается до этой стороны перед отправкой модели
    vlm_timeout_s: float
    vlm_max_tokens: int
    inbox_retention_days: int     # неиспользованные вложения удаляются через столько дней


class WebSettings(BaseModel):
    """Чат в окне приложения (раньше — веб-чат agent-rag)."""

    max_message_chars: int


class SyncSettings(BaseModel):
    """Синхронизация с облаком по WebDAV (этап 5). Пароль — не здесь, а в секретах (WEBDAV_PASSWORD)."""

    enabled: bool
    base_url: str                 # https://webdav.cloud.mail.ru
    folder: str                   # папка в облаке: её же открывает Obsidian (Remotely Save)
    username: str                 # у Mail.ru — почта
    interval_s: float             # как часто сверяться с облаком
    after_write_s: float          # через сколько после правки агента отправлять в облако
    timeout_s: float
    ignore: list[str]             # служебные файлы других программ в облаке (шаблоны имён)
    max_delete_share: float       # удалить за раз больше этой доли файлов — только с подтверждения
    trash_days: int               # удалённое синхронизацией лежит в .agent/sync/trash столько дней


class VoiceSettings(BaseModel):
    """Голосовой ввод (этап 7): GigaAM на компьютере. Числа — по замеру, Dev/MEASUREMENTS.md, «Голос»."""

    model: str                    # имя модели GigaAM: файлы <model>.ckpt (+ _tokenizer.model) в runtime/models/gigaam
    threads: int                  # потоков процессора на распознавание
    chunk_seconds: float          # длинная запись режется по паузам на куски не длиннее (предел модели — 25 с)
    max_seconds: float            # запись длиннее — отказ: забытая включённой запись не съест память
    idle_unload_s: float          # модель (~1,3 ГБ памяти) выгружается после стольких секунд простоя


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        toml_file=DEFAULT_CONFIG,
        env_nested_delimiter="__",
        extra="ignore",
    )

    # --- из окружения (Electron) или .env ---
    llm_api_key: SecretStr | None = None
    webdav_password: SecretStr | None = None
    agent_data_dir: Path = Path("~/agent-data")

    # --- config.toml, поверх — settings.json ---
    llm: LLMSettings
    index: IndexSettings
    search: SearchSettings
    tools: ToolSettings
    agent: AgentSettings
    log: LogSettings
    maintenance: MaintenanceSettings
    web: WebSettings
    ingest: IngestSettings
    sync: SyncSettings
    voice: VoiceSettings
    profiles: dict[str, RequestProfile]

    @field_validator("llm_api_key", "webdav_password")
    @classmethod
    def _blank_key_is_none(cls, value: SecretStr | None) -> SecretStr | None:
        # Пустое `LLM_API_KEY=` — то же, что ключа нет: мастер первого запуска
        # попросит его, а не сервер ответит 401 на каждый ход.
        if value is None or not value.get_secret_value().strip():
            return None
        return value

    @model_validator(mode="after")
    def _active_profile_exists(self) -> "Settings":
        if self.llm.profile not in self.profiles:
            raise ValueError(f"нет профиля {self.llm.profile!r}; есть: {', '.join(self.profiles)}")
        return self

    @property
    def profile(self) -> RequestProfile:
        """Активный профиль запроса к чат-модели."""
        return self.profiles[self.llm.profile]

    @property
    def api_key(self) -> str:
        """Ключ для клиента модели. Нет ключа — понятная ошибка, а не 401 от сервера."""
        if self.llm_api_key is None:
            raise MissingApiKey("нет API-ключа модели — введите его в окне приложения")
        return self.llm_api_key.get_secret_value()

    @field_validator("agent_data_dir")
    @classmethod
    def _expand_home(cls, value: Path) -> Path:
        return value.expanduser().resolve()

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # По умолчанию pydantic-settings не читает ни JSON, ни TOML — добавляем их
        # последними, то есть с самым низким приоритетом: сначала то, что поменял
        # пользователь (settings.json), под ним — значения по умолчанию.
        sources: list[PydanticBaseSettingsSource] = [init_settings, env_settings, dotenv_settings]
        user_file = settings_file()
        if user_file is not None and user_file.is_file():
            sources.append(JsonConfigSettingsSource(settings_cls, json_file=user_file))
        sources.append(TomlConfigSettingsSource(settings_cls))
        return tuple(sources)

    def secret_values(self) -> list[str]:
        """Значения всех секретов — чтобы вырезать их из логов."""
        secrets = []
        for name in type(self).model_fields:
            value = getattr(self, name)
            if isinstance(value, SecretStr) and value.get_secret_value():
                secrets.append(value.get_secret_value())
        return secrets
