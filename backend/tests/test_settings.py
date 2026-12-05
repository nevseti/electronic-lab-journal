import json
from pathlib import Path

import pytest

from agent_rag.settings import MissingApiKey, Settings


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    # Настоящий .env не читаем (_env_file=None ниже); текущая папка — пустая,
    # чтобы доказать: config.toml берётся из пакета, а не из текущей папки.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.delenv("AGENT_DATA_DIR", raising=False)
    for name in ("LLM__CHAT_MODEL", "SEARCH__MAX_FILES"):
        monkeypatch.delenv(name, raising=False)


def load() -> Settings:
    return Settings(_env_file=None)


def test_defaults_come_from_packaged_config_toml():
    settings = load()
    assert settings.llm.embed_document_model != settings.llm.embed_query_model
    assert settings.llm.embedding_dim == 2048


def test_env_overrides_one_nested_field(monkeypatch):
    monkeypatch.setenv("LLM__CHAT_MODEL", "qwen-fast")
    settings = load()
    assert settings.llm.chat_model == "qwen-fast"
    # остальные поля секции [llm] по-прежнему из config.toml
    assert settings.llm.embedding_dim == 2048


def test_settings_json_in_data_dir_overrides_defaults(monkeypatch, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "settings.json").write_text(json.dumps({"search": {"max_files": 7}}), encoding="utf-8")
    monkeypatch.setenv("AGENT_DATA_DIR", str(data))
    settings = load()
    assert settings.search.max_files == 7
    assert settings.search.candidates == 20  # остальное — из config.toml


def test_env_beats_settings_json(monkeypatch, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "settings.json").write_text(json.dumps({"search": {"max_files": 7}}), encoding="utf-8")
    monkeypatch.setenv("AGENT_DATA_DIR", str(data))
    monkeypatch.setenv("SEARCH__MAX_FILES", "4")
    assert load().search.max_files == 4


def test_data_dir_expands_home(monkeypatch):
    monkeypatch.setenv("AGENT_DATA_DIR", "~/agent-data")
    assert load().agent_data_dir == Path.home().resolve() / "agent-data"


@pytest.mark.parametrize("value", ["", "   "])
def test_blank_api_key_means_no_key(monkeypatch, value):
    # Десктоп запускается и без ключа — мастер первого запуска попросит его
    monkeypatch.setenv("LLM_API_KEY", value)
    settings = load()
    assert settings.llm_api_key is None
    with pytest.raises(MissingApiKey):
        settings.api_key


def test_secrets_are_listed_but_hidden_from_repr():
    settings = load()
    assert settings.secret_values() == ["test-key"]
    assert settings.api_key == "test-key"
    assert "test-key" not in repr(settings)
