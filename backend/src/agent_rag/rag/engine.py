"""Сборка движка поиска из частей: одна точка, где решается, что с чем связано."""

from dataclasses import dataclass
from pathlib import Path

from agent_rag.llm import LLMClient
from agent_rag.rag.db import IndexDB
from agent_rag.rag.indexer import Indexer
from agent_rag.rag.search import Searcher
from agent_rag.rag.vectors import ChromaStore, VectorStore
from agent_rag.settings import Settings


@dataclass
class Engine:
    db: IndexDB
    vectors: VectorStore
    indexer: Indexer
    searcher: Searcher

    @classmethod
    def open(cls, workspace: Path, rag_dir: Path, llm: LLMClient, settings: Settings) -> "Engine":
        rag_dir.mkdir(parents=True, exist_ok=True)
        db = IndexDB(rag_dir / "index.sqlite")
        vectors = ChromaStore(rag_dir / "chroma")
        return cls(
            db=db,
            vectors=vectors,
            indexer=Indexer(
                workspace, db, vectors, llm, settings.index, settings.llm.embed_document_model
            ),
            searcher=Searcher(db, vectors, llm, settings.search, reranker=llm),
        )

    def close(self) -> None:
        self.db.close()
        self.vectors.close()
