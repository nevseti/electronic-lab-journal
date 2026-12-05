"""LLM-клиент против поддельного эндпоинта: сеть не нужна, ключ не нужен."""

import json

import httpx2
import pytest

from agent_rag.llm import EmbeddingError, LLMClient, RerankError
from agent_rag.settings import LLMSettings

CFG = LLMSettings(
    base_url="http://llm.test/v1",
    chat_model="chat-model",
    profile="agent",
    embed_document_model="doc-model",
    embed_query_model="query-model",
    embedding_dim=4,
    timeout_s=5,
    max_retries=0,
    embed_batch_size=2,
    rerank_model="rerank-model",
)


class FakeEmbeddings:
    """Отвечает как наш LiteLLM-эндпоинт /embeddings и запоминает запросы.

    Первая координата вектора = длина текста: по ней проверяем, что
    векторы вернулись в том же порядке, что и тексты.
    """

    def __init__(self, dim: int = 4):
        self.dim = dim
        self.requests: list[dict] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        if body.get("encoding_format") != "float":
            # как настоящий бэкенд: base64 (формат openai по умолчанию) не умеет
            return httpx2.Response(
                400, json={"detail": "Only encoding_format=float is supported"}
            )
        data = [
            {"object": "embedding", "index": index, "embedding": [float(len(text))] + [0.0] * (self.dim - 1)}
            for index, text in enumerate(body["input"])
        ]
        data.reverse()  # порядок элементов в ответе не гарантирован
        return httpx2.Response(
            200,
            json={
                "object": "list",
                "data": data,
                "model": body["model"],
                "usage": {"prompt_tokens": 1, "total_tokens": 1},
            },
        )


@pytest.fixture
async def endpoint_and_client():
    endpoint = FakeEmbeddings()
    client = LLMClient(
        CFG, "test-key", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(endpoint))
    )
    yield endpoint, client
    await client.close()


async def test_query_and_documents_use_different_models(endpoint_and_client):
    endpoint, client = endpoint_and_client

    await client.embed_query("где живёт Коля?")
    await client.embed_documents(["Коля живёт в Серпухове"])

    assert [r["model"] for r in endpoint.requests] == ["query-model", "doc-model"]


async def test_documents_are_batched_and_keep_order(endpoint_and_client):
    endpoint, client = endpoint_and_client
    texts = ["a", "bb", "ccc", "dddd", "eeeee"]

    vectors = await client.embed_documents(texts)

    assert [len(r["input"]) for r in endpoint.requests] == [2, 2, 1]
    assert [v[0] for v in vectors] == [1.0, 2.0, 3.0, 4.0, 5.0]


async def test_wrong_dimension_is_an_error():
    endpoint = FakeEmbeddings(dim=3)
    client = LLMClient(
        CFG, "test-key", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(endpoint))
    )
    with pytest.raises(EmbeddingError, match="длины 3"):
        await client.embed_query("вопрос")
    await client.close()


# --- реранкер ---


class FakeRerank:
    """Как /rerank эндпоинта (формат Cohere): оценка = длина текста / 10, результаты по убыванию."""

    def __init__(self, drop: int | None = None):
        self.drop = drop  # индекс документа, для которого «забыть» вернуть оценку
        self.requests: list[dict] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/v1/rerank"
        body = json.loads(request.content)
        self.requests.append(body)
        results = [{"index": i, "relevance_score": len(doc) / 10} for i, doc in enumerate(body["documents"])
                   if i != self.drop]
        results.sort(key=lambda r: r["relevance_score"], reverse=True)
        return httpx2.Response(200, json={"id": "x", "results": results})


def client_for(endpoint) -> LLMClient:
    return LLMClient(CFG, "test-key", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(endpoint)))


async def test_rerank_scores_come_back_in_document_order():
    endpoint = FakeRerank()
    client = client_for(endpoint)
    try:
        scores = await client.rerank("где коля", ["a", "bbb", "cc"])
    finally:
        await client.close()
    [body] = endpoint.requests
    assert body["model"] == "rerank-model"
    # формат Qwen3-Reranker: без него оценки почти плоские (замер этапа 8)
    assert "<Instruct>: " in body["query"] and body["query"].endswith("<Query>: где коля\n")
    assert [d.split("<|im_end|>")[0] for d in body["documents"]] == ["<Document>: a", "<Document>: bbb", "<Document>: cc"]
    # эндпоинт отдал по убыванию, клиент вернул в порядке документов (длины размеченных текстов: 1 < 3 > 2)
    assert scores[1] > scores[2] > scores[0]


async def test_rerank_without_a_score_for_every_document_is_an_error():
    client = client_for(FakeRerank(drop=1))
    try:
        with pytest.raises(RerankError):
            await client.rerank("где коля", ["a", "bbb", "cc"])
    finally:
        await client.close()
