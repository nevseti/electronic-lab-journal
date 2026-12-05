"""Клиент к LiteLLM-эндпоинту: чат и два вида эмбеддингов.

Эмбеддинги асимметричные: документы и вопросы кодируются разными моделями.
Поэтому здесь два отдельных метода — перепутать модели можно только явно.
"""

import json
import logging
import time

import httpx2
from openai import AsyncOpenAI
from openai.types.chat import ChatCompletionMessage

from agent_rag.settings import LLMSettings, RequestProfile

log = logging.getLogger(__name__)


class EmbeddingError(RuntimeError):
    """Эндпоинт вернул не те векторы: не того размера или не столько."""


class RerankError(RuntimeError):
    """Реранкер вернул не по оценке на каждый документ."""


class ContextOverflow(RuntimeError):
    """Запрос не помещается в окно модели даже с минимальным ответом."""


# Грубая оценка токенов по символам JSON запроса. Для русского текста у Qwen
# выходит ~2,5–3,5 символа на токен; берём меньшее — оценка с запасом, ошибка
# только в сторону «урезать ответ раньше», а не «сервер отказал».
CHARS_PER_TOKEN = 2.5
MIN_ANSWER_TOKENS = 256


def estimate_tokens(messages: list[dict], tools: list[dict] | None = None) -> int:
    text = json.dumps(messages, ensure_ascii=False) + (json.dumps(tools, ensure_ascii=False) if tools else "")
    return int(len(text) / CHARS_PER_TOKEN) + 1


# Qwen3-Reranker обучен на входе в своём формате (карточка модели): инструкция, Query,
# Document в разметке чата. Эндпоинт передаёт строки как есть, поэтому размечаем сами.
# Без разметки оценки почти плоские, и на отложенном наборе порядок становился хуже
# векторного (hit@1 0.77 против 0.92); с ней — 1.00 (замер этапа 8, CLAUDE.md).
_RERANK_PREFIX = (
    "<|im_start|>system\nJudge whether the Document meets the requirements based on the Query "
    'and the Instruct provided. Note that the answer can only be "yes" or "no".<|im_end|>\n<|im_start|>user\n'
)
_RERANK_SUFFIX = "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
_RERANK_INSTRUCT = "Given a question about the user's personal notes, judge whether the note fragment answers it"


class LLMClient:
    def __init__(
        self,
        cfg: LLMSettings,
        api_key: str,
        http_client: httpx2.AsyncClient | None = None,
        profile: RequestProfile | None = None,
    ):
        self._cfg = cfg
        # Нет профиля — параметры сэмплинга не передаются (так работал agent-rag
        # и так работают проверки связи); профиль задаёт Runtime.
        self._profile = profile
        # Повторы при 429/5xx и обрывах связи openai делает сам, с паузами —
        # свой цикл повторов не пишем.
        self._client = AsyncOpenAI(
            base_url=cfg.base_url,
            api_key=api_key,
            timeout=cfg.timeout_s,
            max_retries=cfg.max_retries,
            http_client=http_client,
        )

    async def close(self) -> None:
        await self._client.close()

    async def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        *,
        json_mode: bool = False,
        thinking: bool = True,
        schema: dict | None = None,
    ) -> ChatCompletionMessage:
        """Один вызов модели.

        json_mode — ответ строго JSON-объектом (без него модель заворачивает
        JSON в ```json```); если профиль просит строгую схему и она передана
        (schema) — форму ответа гарантирует грамматика сервера. thinking=False
        выключает рассуждения: у Qwen через шаблон чата vLLM — reasoning_effort
        и /no_think модель игнорирует. Профиль может переопределить thinking.
        """
        params = self._profile_params(messages, tools, thinking)
        thinking = params.pop("_thinking")
        tool_names = [tool["function"]["name"] for tool in tools or []]
        log.debug(
            "chat request: model=%s tools=%s json=%s thinking=%s params=%s messages=%s",
            self._cfg.chat_model,
            tool_names,
            json_mode,
            thinking,
            params,
            json.dumps(messages, ensure_ascii=False),
        )
        started = time.perf_counter()
        extra: dict = {}
        if tools:
            extra["tools"] = tools
        if json_mode:
            if schema is not None and self._profile and self._profile.structured_output == "json_schema":
                extra["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"name": schema.get("title", "answer"), "schema": schema, "strict": True},
                }
            else:
                extra["response_format"] = {"type": "json_object"}
        extra_body = params.pop("extra_body")
        if not thinking:
            extra_body["chat_template_kwargs"] = {"enable_thinking": False}
        if extra_body:
            extra["extra_body"] = extra_body
        response = await self._client.chat.completions.create(
            model=self._cfg.chat_model, messages=messages, **extra, **params
        )
        choice = response.choices[0]
        usage = response.usage
        log.info(
            "chat: %.1f s, tokens in=%s out=%s, finish=%s, format=%s",
            time.perf_counter() - started,
            usage.prompt_tokens if usage else "?",
            usage.completion_tokens if usage else "?",
            choice.finish_reason,
            # по логу видно, какой формат ответа реально просили (замер этапа 3)
            extra.get("response_format", {}).get("type", "text"),
        )
        if choice.finish_reason == "length":
            # Ответ оборван потолком max_tokens: итоговый JSON битый, записей не будет
            log.warning("ответ модели оборван по max_tokens=%s", params.get("max_tokens"))
        log.debug("chat response: %s", choice.message.model_dump_json(exclude_none=True))
        return choice.message

    def _profile_params(self, messages: list[dict], tools: list[dict] | None, thinking: bool) -> dict:
        """Параметры запроса из профиля: только заданные — пустое не передаём."""
        p = self._profile
        params: dict = {"_thinking": thinking, "extra_body": {}}
        if p is None:
            return params
        if p.thinking != "request":
            params["_thinking"] = p.thinking == "on"
        for name in ("temperature", "top_p", "presence_penalty"):
            if (value := getattr(p, name)) is not None:
                params[name] = value
        # Этих полей нет в API OpenAI — vLLM принимает их в теле запроса
        if p.top_k:
            params["extra_body"]["top_k"] = p.top_k
        if p.repetition_penalty is not None:
            params["extra_body"]["repetition_penalty"] = p.repetition_penalty
        if tools:
            params["parallel_tool_calls"] = p.parallel_tool_calls
        # Страховой запас: вход + ответ должны поместиться в окно. Не помещается
        # полный ответ — урезаем потолок ответа; не помещается даже минимальный —
        # ошибка сразу, а не 400 от сервера.
        available = p.context_window - p.margin - estimate_tokens(messages, tools)
        if available < MIN_ANSWER_TOKENS:
            raise ContextOverflow(
                f"запрос не помещается в окно модели ({p.context_window} токенов с запасом {p.margin}) — "
                "сообщение или вложение слишком длинное"
            )
        if p.max_tokens is not None:
            params["max_tokens"] = min(p.max_tokens, available)
        return params

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Векторы для индексации — только для текстов, которые кладём в индекс."""
        return await self._embed(self._cfg.embed_document_model, texts)

    async def embed_query(self, text: str) -> list[float]:
        """Вектор для поискового вопроса."""
        [vector] = await self._embed(self._cfg.embed_query_model, [text])
        return vector

    async def rerank(self, query: str, documents: list[str]) -> list[float]:
        """Оценка реранкера для каждого документа — в порядке documents, а не по убыванию.

        Пакет openai реранк не знает, но его post() идёт в тот же эндпоинт с тем же
        ключом, таймаутом и повторами при 5xx и обрывах — свой HTTP-клиент не нужен.
        Формат — как у Cohere: {"results": [{"index", "relevance_score"}]}.
        """
        started = time.perf_counter()
        data = await self._client.post(
            "/rerank",
            cast_to=object,
            body={
                "model": self._cfg.rerank_model,
                "query": f"{_RERANK_PREFIX}<Instruct>: {_RERANK_INSTRUCT}\n<Query>: {query}\n",
                "documents": [f"<Document>: {doc}{_RERANK_SUFFIX}" for doc in documents],
            },
        )
        scores: list[float | None] = [None] * len(documents)
        for item in data.get("results", []) if isinstance(data, dict) else []:
            index = item.get("index")
            if isinstance(index, int) and 0 <= index < len(documents):
                scores[index] = float(item["relevance_score"])
        if any(score is None for score in scores):
            # Без оценки документ встал бы в конец молча — лучше пусть поиск откатится к векторам.
            raise RerankError(f"{self._cfg.rerank_model}: оценки не для всех {len(documents)} документов")
        log.debug("rerank %s: %d docs, %.1f s", self._cfg.rerank_model, len(documents), time.perf_counter() - started)
        return scores

    async def _embed(self, model: str, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        size = self._cfg.embed_batch_size
        for start in range(0, len(texts), size):
            batch = texts[start : start + size]
            started = time.perf_counter()
            # openai по умолчанию просит base64, а наш бэкенд умеет только float.
            response = await self._client.embeddings.create(
                model=model, input=batch, encoding_format="float"
            )
            # Порядок элементов в ответе не гарантирован — восстанавливаем по index.
            data = sorted(response.data, key=lambda item: item.index)
            if len(data) != len(batch):
                raise EmbeddingError(f"{model}: отправили {len(batch)} текстов, получили {len(data)} векторов")
            for item in data:
                # Если за именем модели поменяли модель, векторы другого размера
                # молча испортили бы индекс — лучше упасть сразу.
                if len(item.embedding) != self._cfg.embedding_dim:
                    raise EmbeddingError(
                        f"{model}: вектор длины {len(item.embedding)}, "
                        f"в настройках {self._cfg.embedding_dim}"
                    )
            vectors.extend(item.embedding for item in data)
            log.debug(
                "embed %s: %d texts, %.1f s", model, len(batch), time.perf_counter() - started
            )
        return vectors
