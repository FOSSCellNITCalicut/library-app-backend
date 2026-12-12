# Retrieval & Search System

## Objective

Build the retrieval layer used by the RAG chatbot. The goal is to return the most
relevant books from the library catalog for a user's natural-language query. The
chatbot (`app/domains/chat/`) interacts **only** with this retrieval layer and must
not know whether results came from full-text search, vector search, or a hybrid —
that is the whole point of this module.

This document is the execution spec for the retrieval engineer. It is aligned with
`documentation/chatbot-rag-plan.md` (the chatbot/RAG production plan) and with the
actual current code.

---

## Current state (read this first)

- FTS lives in `app/domains/books/repository.py` → `BooksRepository.search_books`
  (line 23). It uses `func.plainto_tsquery` (line 35) and
  `func.ts_rank(Book.search_vector, ts_query)` (line 36).
- The `search_vector` column is a GIN-indexed `TSVECTOR` defined in
  `app/domains/books/models.py:24` (index at `:50`).
- **Per-field weights are already implemented** in migration
  `alembic/versions/f6a7b8c9d0e1_add_search_vector_weights.py`:
  `title = A (1.0)`, `authors = B (0.4)`, `categories = C (0.2)`,
  `description = D (0.1)`. A `BEFORE INSERT OR UPDATE` trigger rebuilds the vector,
  and existing rows were backfilled at migration time. `ts_rank` with the default
  weight vector honors these labels, so **title matches already outrank description
  matches** — the Phase 1 ranking work is largely done (verify, don't rebuild).
- `search_vector` covers **title, authors, categories, description only**. It does
  **not** include `publisher` or `isbn`. ISBN has its own endpoint
  (`search_by_isbn`, `repository.py:140`); publisher is currently unsearched.
- `search_books` returns `list[dict]`, not ORM `Book` objects.
- No `Retriever`, no `app/domains/chat/`, no embeddings, and no embedding worker
  exist yet. Active workers are in `app/main.py`: availability, metadata, cleanup,
  and google-books.

---

## Phase 1 – Full-Text Search (FTS)

### 1. Switch query parser to `websearch_to_tsquery`

In `BooksRepository.search_books` (`repository.py:35`) replace
`func.plainto_tsquery("english", query)` with
`func.websearch_to_tsquery("english", query)` so PostgreSQL better understands
natural phrasing, quotes, and "or"/"and"/"-" syntax. Keep the method signature and
return shape unchanged (the chatbot only sees `Retriever` output, see §3).

Also apply the same swap in `get_available_categories` (`repository.py:72`).

### 2. Verify / tune ranking (mostly already done)

Weights A/B/C/D already exist (see Current state). Tasks here:

- Confirm via a few queries that title > authors > categories > description ordering
  holds; only change something if it doesn't.
- Tuning levers, if needed:
  - Adjust the `setweight` labels in migration `f6a7b8c9d0e1` (and re-backfill), **or**
  - Pass an explicit weight array to `ts_rank`
    (e.g. `func.ts_rank(func.makearray(0.1,0.2,0.4,1.0), Book.search_vector, ts_query)`)
    without touching the stored vector.
  - Consider `ts_rank_cd` (cover density) or a normalization flag for more stable
    ordering on long descriptions.

### 3. Create the `Retriever` interface (hides implementation from the chatbot)

New module `app/domains/books/retriever.py`:

```python
class RetrievalHit:
    biblio_id: int
    title: str
    authors: list[str]
    categories: list[str]
    description_snippet: str      # trimmed, for the LLM context window
    available_copies: int
    total_copies: int
    score: float                  # fused rank score
    source: str                   # "fts" | "vector" | "hybrid" (diagnostics only)

class Retriever:
    def __init__(self, repo: BooksRepository, embeddings_client | None) -> None: ...
    async def retrieve(self, query: str, limit: int) -> list[RetrievalHit]: ...
    async def health(self) -> dict: ...   # {"fts": True, "vector": bool}
```

Rules:

- The chatbot calls **only** `retrieve(query, limit)` and `health()`. It never sees
  `websearch_to_tsquery`, pgvector, or RRF.
- Return lightweight `RetrievalHit` dicts, **not** ORM `Book` (avoids lazy-load /
  `DetachedInstanceError` and keeps payloads small for the LLM context).
- Today `retrieve` uses FTS; in Phase 2 it becomes hybrid. The signature does not
  change.

> **Alignment note for `chatbot-rag-plan.md`:** that plan currently says "RRF fusion
> lives in `ChatService`". To honor this module's objective (chatbot knows nothing
> about retrieval), fusion belongs **inside `Retriever`** (see Phase 2 §10). Update
> chatbot-rag-plan §2 sentence "Fusion (RRF) lives in ChatService…" to "Fusion lives
> in `Retriever`; `ChatService` only calls `retrieve()`."

### 4. Return clean results

`retrieve` must:

- Return only the top-`limit` ranked hits (chatbot uses `CHAT_RETRIEVAL_K`, default 8).
- Dedupe by `biblio_id`. **In Phase 1 FTS there are no duplicates** (PK), so dedupe
  is a no-op now and only matters once hybrid merges FTS + vector results (Phase 2 §10).
- Trim `description` to a bounded snippet (≤300 chars) to fit the LLM token budget.

### 5. Unit tests (Phase 1)

`app/tests/domains/books/test_retriever.py`:

- Single keyword, multiple keywords, quoted phrase, publisher/partial match.
- Ranking quality: a title match ranks above a description-only match (validates §2).
- Empty results return `[]`, not an error.
- `websearch_to_tsquery` syntax ("machine learning" vs machine OR learning).

---

## Phase 2 – Hybrid Search (FTS + pgvector)

### 6. Enable pgvector + migration

New Alembic migration (mirrors `f6a7b8c9d0e1` style):

```sql
CREATE EXTENSION IF NOT EXISTS vector;
ALTER TABLE books ADD COLUMN embedding vector(EMBEDDING_DIM);   -- dim from config
ALTER TABLE books ADD COLUMN embedded_at TIMESTAMPTZ;
CREATE INDEX ix_books_embedding ON books USING hnsw (embedding vector_cosine_ops);
```

`EMBEDDING_DIM` is configurable in `app/core/config.py` (default 768 for
`BAAI/bge-base-en-v1.5`; 1024 for `bge-m3`). Changing the model = new migration that
resizes the column. Add the keys to `app/core/config.py` + `.env.example` per
`chatbot-rag-plan.md` §10.

### 7. Build searchable text + generate embeddings

New utility `app/domains/books/embedding_text.py`:

```python
def to_search_text(book) -> str:
    return "\n".join([
        book.title,
        " ".join(book.authors or []),
        " ".join(book.categories or []),
        book.publisher or "",
        (book.description or "")[:2000],   # trim long descriptions
    ])
```

Embed via `app/integrations/embeddings/client.py` (`embed(texts) -> list[vector]`,
OpenAI-compatible, batches of `EMBEDDING_BATCH_SIZE`, one retry, circuit breaker —
see `chatbot-rag-plan.md` §2). Store the vector + set `embedded_at = now()`.

### 8. Embedding generation pipeline (worker + hooks)

Embeddings are **not** part of the `search_vector` trigger, so they need their own
mechanism (do **not** "modify the metadata synchronization process" to build vectors):

- **Backfill worker** `app/workers/enrichment/embedding_worker.py`, mirroring
  `app/workers/enrichment/google_books_worker.py`. Scan
  `WHERE embedding IS NULL OR embedded_at < metadata_synced_at`, embed in batches at a
  GPU-friendly rate, `UPDATE` vector + `embedded_at`. Re-embeds automatically when
  metadata changes.
- **On new/updated books:** enqueue an embedding job (reuse the existing
  `MetadataQueue` pattern in `app/domains/sync/models.py`, or extend the metadata
  worker) so newly synced books get vectors without a full rescan.
- Register the worker in `app/main.py` lifespan (alongside the google-books worker),
  and add its client to `clients` for `aclose()`.

### 9. Vector search in the repository

Add `BooksRepository.vector_search(embedding, limit)` using cosine distance
(`Book.embedding.cosine_distance(embedding)`), ordered ascending, with the same
selected columns as `search_books`. Reuse the `RetrievalHit` shaping.

### 10. Hybrid search + RRF inside `Retriever`

`Retriever.retrieve` becomes:

1. Rewrite the query to 1–3 keyword strings (cheap LLM step in `ChatService`; the
   retriever accepts the raw query and, if `embeddings_client` is available, embeds it
   directly). See `chatbot-rag-plan.md` §3 — the rewrite lives in `ChatService`, the
   retriever just takes a query string.
2. Run FTS (`search_books`) → ranked list A.
3. If `embeddings_client` + vector index available: embed query, `vector_search` →
   ranked list B.
4. **Reciprocal Rank Fusion**: `score = 1/(k + rank)`, `k = CHAT_RRF_K` (default 60),
   sum per `biblio_id`, dedupe, take top-`limit` → `list[RetrievalHit]`.
5. If the embedder/index is unavailable, return FTS results only (no error). This is
   the retrieval half of the chatbot's degraded mode.

`health()` reports `{"fts": True, "vector": <embeddings_client reachable>}`.

### 11. Benchmark & tune

Use a fixed golden-query set (see `chatbot-rag-plan.md` §11) and compare:

- keyword-only vs vector-only vs hybrid hit-rate;
- values of `K`, `CHAT_RRF_K`, field weights, and embedding model (`bge-base` vs
  `bge-m3` if Malayalam/Hindi queries are expected).

Prove the fusion earns its keep before enabling hybrid in prod.

### 12. Data governance (prod)

Embeddings **must** run on the on-prem A100 in production. Hosted embedding APIs are
dev/test only with synthetic data (`chatbot-rag-plan.md` §7). Add a startup assertion
that warns if `EMBEDDING_BASE_URL` is external while `ENV=prod`.

### 13. Unit tests (Phase 2)

- `vector_search` returns nearest books for a semantic query.
- RRF ordering: a book ranked high in both lists beats one ranked high in only one.
- Dedupe: same book from FTS + vector appears once.
- **Degradation**: embedder down → `retrieve` returns FTS-only results, `health()`
  reports `vector: false`, no exception.

---

## Deliverables

- `websearch_to_tsquery` FTS (verified ranking, weights already in place).
- `Retriever` interface in `app/domains/books/retriever.py` returning `RetrievalHit`.
- pgvector migration (`embedding` + `embedded_at` + HNSW index).
- `to_search_text` utility + `embeddings` client.
- `embedding_worker` (+ main.py wiring) for backfill and re-embed on change.
- `vector_search` in `BooksRepository`.
- Hybrid retrieval with RRF **inside `Retriever`** + `health()` capability.
- Unit tests (FTS + hybrid + degradation).
- Updated config (`.env.example`) for embedding/LLM keys.

## Estimated timeline

- **Phase 1: ~1–2 days** — `websearch_to_tsquery` swap, verify/tune ranking (weights
  already done), build `Retriever` + `RetrievalHit`, FTS tests.
- **Phase 2: ~5–7 days** — pgvector migration, embedding client + utility, embedding
  worker + hooks + main.py wiring, vector search, hybrid + RRF, benchmarking,
  degradation tests.

Total: ~6–9 working days.
