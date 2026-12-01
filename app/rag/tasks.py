"""Task entry points for the RAG pipeline.

``retrieve_task`` wraps the Phase 1 retrieval pipeline (query
classification -> hybrid retrieval -> reranking -> logging) so it can
be dispatched asynchronously via QStash.

``embed_and_index_task`` wraps the Agent A corpus-ingestion pipeline (chunk ->
embed -> Qdrant upsert) for async batch embedding, following
the same pattern as ``retrieve_task``.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

# Single configuration seam (Pattern A: Flask config in-context → env out).
# ---------------------------------------------------------------------------
# Retrieval cache (Legal_AI_implementation.md §12.1)
#
# Memoizes the deterministic, LLM-free retrieval step
# (QueryClassifier -> HybridRetriever.retrieve) so repeated identical legal
# questions skip the Qdrant round-trip within the TTL. Gated by
# RAG_RETRIEVAL_CACHE (default off — test-safe; the hash-chained audit is
# unaffected because RetrievalLogger.log still runs on every call, cache hit
# or not).
#
# The cache is an injectable RetrievalCache instance (LRU + TTL, stdlib only,
# thread-safe).  A module-level singleton (_default_cache) backs the public
# clear_retrieval_cache() shim for backward compatibility with tests and the
# admin re-ingest flow.  run_retrieval_pipeline accepts an optional
# ``cache`` parameter to inject a fresh instance (e.g. per-test isolation).
from app.rag.retrieval.cache import RetrievalCache
from app.shared.config import cfg

_RETRIEVAL_CACHE_TTL = 600
_RETRIEVAL_CACHE_MAX = 512

_default_cache: RetrievalCache = RetrievalCache(
    max_size=_RETRIEVAL_CACHE_MAX,
    ttl_seconds=_RETRIEVAL_CACHE_TTL,
)


def _retrieval_cache_enabled() -> bool:
    """Backward-compat shim — delegates to the default cache."""
    return _default_cache.max_size > 0 and cfg.retrieval_cache


def _decomposition_queries(query: str) -> list[str]:
    """Planner-gated sub-queries (research rec C).

    The planner is the single decomposition authority: SIMPLE queries
    run as-is (deterministic fast path, no fan-out); anything else
    delegates to ``SubQueryDecomposer``.  Never raises — planner failure
    falls back to the decomposer.
    """
    try:
        from app.rag.planning.query_planner import ComplexityLevel, QueryPlanner

        if QueryPlanner().plan(query).complexity == ComplexityLevel.SIMPLE:
            return [query]
    except Exception as exc:
        logger.warning("_decomposition_queries planner fallback: %s", exc)
    from app.rag.retrieval.subquery_decomposer import SubQueryDecomposer

    return SubQueryDecomposer().decompose(query)


def _merge_subquery_chunks(groups: list[list[Any]], top_k: int) -> list[Any]:
    """Merge per-sub-query retrieval pools without losing a sub-query.

    The old merge concatenated every sub-query pool, sorted by score and cut
    to ``top_k``.  One high-scoring topic could therefore consume the whole
    window and the other sub-query's evidence vanished — the cross-topic
    dilution item 7 is meant to remove.  Allocate one quota per sub-query
    first, then fill the remaining slots by score.
    """
    if not groups:
        return []
    seen: set[str] = set()
    unique: list[Any] = []
    for group in groups:
        for chunk in group:
            cid = str(getattr(chunk, "chunk_id", ""))
            if cid and cid not in seen:
                seen.add(cid)
                unique.append(chunk)
    if len(groups) == 1:
        return sorted(unique, key=lambda c: c.score, reverse=True)[:top_k]

    # A window smaller than the sub-query count cannot represent every group;
    # take the best chunk from each and let the score sort decide the cut.
    if top_k < len(groups):
        best = [max(group, key=lambda c: c.score) for group in groups if group]
        return sorted(best, key=lambda c: c.score, reverse=True)[:top_k]

    quota = max(1, top_k // len(groups))
    selected: list[Any] = []
    selected_ids: set[str] = set()
    for group in groups:
        ranked = sorted(group, key=lambda c: c.score, reverse=True)
        for chunk in ranked[:quota]:
            cid = str(getattr(chunk, "chunk_id", ""))
            if cid and cid not in selected_ids:
                selected.append(chunk)
                selected_ids.add(cid)
    for chunk in sorted(unique, key=lambda c: c.score, reverse=True):
        if len(selected) >= top_k:
            break
        cid = str(getattr(chunk, "chunk_id", ""))
        if cid and cid not in selected_ids:
            selected.append(chunk)
            selected_ids.add(cid)
    return sorted(selected, key=lambda c: c.score, reverse=True)[:top_k]


def clear_retrieval_cache() -> None:
    """Drop every cached retrieval result (admin re-ingest, tests)."""
    _default_cache.clear()


def _retrieval_cache_key(
    query: str,
    top_k: int,
    collection_name: str | list[str] | None,
    filters: dict[str, Any] | None,
    query_type: str,
    legal_qt: str | None,
    identifier: dict[str, Any] | None,
    rrf_k: float | None = None,
) -> tuple | None:
    """Build a hashable cache key, or ``None`` if the inputs are uncacheable.

    ``rrf_k`` is part of the key: it changes the fused ordering, so two calls
    that differ only in the RL-selected RRF constant are *different* results.
    Without it the bandit varied a parameter the cache then silently discarded,
    and the second query in a TTL window replayed the first query's fusion.

    When *collection_name* is a list (multi-domain route, Gap #2), it is
    normalized to a sorted tuple so the cache key is order-independent:
    fetching the same set of collections in a different order yields the same
    cached result.
    """
    try:
        if collection_name is None:
            coll_key = ""
        elif isinstance(collection_name, list):
            coll_key = tuple(sorted(collection_name))
        else:
            coll_key = collection_name
        return (
            query.strip().lower(),
            int(top_k),
            coll_key,
            query_type,
            legal_qt or None,
            (identifier or {}).get("form"),
            json.dumps(filters or {}, sort_keys=True, default=str),
            None if rrf_k is None else round(float(rrf_k), 6),
        )
    except (TypeError, ValueError):
        return None


def run_retrieval_pipeline(
    query: str,
    top_k: int = 10,
    collection_name: str | list[str] | None = None,
    filters: dict[str, Any] | None = None,
    pipeline: str | None = None,
    cache: RetrievalCache | None = None,
    evidence_tasks: Any | None = None,
) -> dict[str, Any]:
    """Run the full Phase 1 retrieval pipeline for *query*.

    Dispatches: QueryClassifier -> HybridRetriever -> Reranker -> RetrievalLogger.

    Returns a JSON-serializable dict with ``chunks``, ``query_type``,
    ``latency_ms``, and ``error`` (if any).

    When ``collection_name`` is a list of collection names and the
    ``RAG_MULTI_DOMAIN_ROUTER`` flag (default on) is enabled, the pipeline
    routes across all named collections and fuses them with FSSAI-first
    priority ranking (Gap #2, app/rag/domain_router.py); otherwise the
    pipeline runs against the single named/default collection exactly as before.

    *pipeline* stamps the ``RAGQueryLog`` row with the calling pipeline
    (``"legacy"`` / ``"agent"``) for the rollout §8 A/B comparison —
    ``None`` leaves it unstamped.

    This is the plain (non-Celery) entry point so that tests and routes
    can call it without going through the task wrapper.

    Orchestrates three stages (split from a single 161-line body,
    2026-09-12 review): query understanding, cached evidence fetch, and
    enrichment + response assembly.  Behaviour is unchanged EXCEPT that when
    ``collection_name`` is a list and the ``RAG_MULTI_DOMAIN_ROUTER`` flag
    (default on) is enabled, the fetch is routed across all named collections
    and fused with FSSAI-first priority ranking (Gap #2, app/rag/domain_router.py).
    """
    from app.rag.retrieval.logger import RetrievalLogger
    from app.rag.retrieval.stages import apply_stages

    start = time.monotonic()

    # Stage 1 — understand the query: classify, parse, legal typing,
    # identifier route, and (food-intent flag) the food-commodity view.
    query_type, legal_qt, identifier, identifier_query, form_query, merged_filters = _retrieval_understand_query(
        query, filters
    )
    food_view = _retrieval_food_view(query)

    # Stage 2 — fetch evidence through the hybrid retriever with the
    # §12.1 cache in front of it. The food view resolves its own pool
    # width (wider when it wants clause siblings to reconstruct from).
    fetch_k = food_view.fetch_width(top_k) if food_view is not None else top_k

    # Phase 4: RL parameter selection — override top_k and rrf_k when the
    # contextual bandit controller is active.  When disabled, the fallback
    # values are the caller's top_k and the production default rrf_k=60.
    rl_params = None
    eff_rrf_k: float | None = None
    if cfg.rl_enabled:
        try:
            from app.rag.rl.controller import get_rl_controller

            controller = get_rl_controller()
            rl_params = controller.select_params(
                query=query,
                query_type=query_type.value,
                legal_confidence=getattr(legal_qt, "confidence", None) if legal_qt else None,
                has_identifier=bool(identifier),
            )
            eff_rrf_k = rl_params.rrf_k
        except Exception as exc:
            logger.warning("RL param selection failed (%s) — using defaults", exc)
            rl_params = None

    # The RL action raises the fetch width, never lowers it: ``fetch_k`` is the
    # pool the food view sized (up to 30 chunks) so clause siblings survive
    # into stage 2b.  Taking rl_params.top_k verbatim (10/15/20) truncated that
    # pool for every food-intent query.
    eff_top_k = max(rl_params.top_k, fetch_k) if rl_params else fetch_k
    cache = cache or _default_cache
    # Stage 2a — multi-domain route (Gap #2: RAG_MULTI_DOMAIN_ROUTER). When
    # ``collection_name`` is a list of collection names the query is routed
    # across all named collections and fused with FSSAI-first priority ranking
    # (app/rag/domain_router.py). On router failure the platform degrades to
    # the single default collection so the stack never fails because the
    # router is misbehaving.
    result: SearchResult | None = None
    # Default collection for the fallback path (used in the else branch and
    # inside food-stage narrow fallbacks); imported at function scope so it is
    # always bound regardless of the router flag.
    from app.rag.collections import DEFAULT_COLLECTION

    if cfg.multi_domain_router and isinstance(collection_name, list):
        from app.rag.domain_router import run_multi_collection_retrieval
        from app.rag.retrieval.result import SearchResult

        multi_result = run_multi_collection_retrieval(
            query,
            collection_names=collection_name,
            top_k=eff_top_k,
            per_collection_top_k=eff_top_k,
            rrf_k=eff_rrf_k,
            filters=merged_filters,
            query_type=legal_qt,
        )
        if multi_result.error:
            logger.warning("multi-domain route failed, degrading to default collection: %s", multi_result.error)
            result = _retrieval_fetch(
                query,
                top_k=eff_top_k,
                collection_name=DEFAULT_COLLECTION,
                merged_filters=merged_filters,
                query_type=query_type,
                legal_qt=legal_qt,
                identifier=identifier,
                identifier_query=identifier_query,
                form_query=form_query,
                cache=cache,
                rrf_k=eff_rrf_k,
            )
        else:
            # Cache the fused pool (§12.1): the fused result is deterministic and
            # LLM-free for a fixed (query, collection set, filters, top_k, rrf_k)
            # tuple. The cache key is order-independent for the collection set.
            if _retrieval_cache_enabled():
                cache_key = _retrieval_cache_key(
                    query,
                    eff_top_k,
                    tuple(collection_name),
                    merged_filters,
                    getattr(query_type, "value", query_type) if query_type else "",
                    legal_qt,
                    identifier,
                    rrf_k=eff_rrf_k,
                )
                if cache_key is not None:
                    cached = cache.get(cache_key)
                    if cached is not None:
                        # Rebuild rather than return the shared object; preserve
                        # the multi-domain source on cache hits for the audit log
                        # and UI gauges.
                        result = SearchResult(
                            query=cached.query,
                            query_type=cached.query_type,
                            chunks=list(cached.chunks),
                            total=cached.total,
                            latency_ms=0,
                            source=cached.source or "cache",
                            error=cached.error,
                        )
                        logger.info(
                            "run_retrieval_pipeline: CACHE HIT multi-domain query=%r top_k=%s", query, eff_top_k
                        )
                    else:
                        cache.put(cache_key, multi_result)
            result = multi_result
    else:
        # Single-collection fetch. When the router is off (or disabled) and a
        # collection list was passed, degrade to the single default collection
        # rather than fanning out (design doc fallback): the list is ignored,
        # never used directly, so there is no silent cross-domain retrieval.
        if isinstance(collection_name, list):
            collection_arg = DEFAULT_COLLECTION
            logger.debug(
                "multi-domain route disabled; collection list %s ignored, using default collection",
                collection_name,
            )
        else:
            collection_arg = collection_name or None
        result = _retrieval_fetch(
            query,
            top_k=eff_top_k,
            collection_name=collection_arg,
            merged_filters=merged_filters,
            query_type=query_type,
            legal_qt=legal_qt,
            identifier=identifier,
            identifier_query=identifier_query,
            form_query=form_query,
            cache=cache,
            rrf_k=eff_rrf_k,
        )

    # Stage 2b — food-intent reranking + validation + fallback. The view
    # carries the fetch context, so the stage asks one narrow question.
    trace: dict[str, Any] | None = None
    fallback_rounds_used = 0
    if food_view is not None:
        from app.rag.retrieval.food_view import FoodFetchContext, food_stage_2b

        # Narrow fallbacks target the top-priority collection when a list was
        # routed through the multi-domain path.
        fallback_collection = collection_name[0] if isinstance(collection_name, list) else collection_name
        result, trace, fallback_rounds_used = food_stage_2b(
            food_view,
            result,
            FoodFetchContext(
                top_k=top_k,
                collection_name=fallback_collection,
                merged_filters=merged_filters,
                query_type=query_type,
                legal_qt=legal_qt,
                identifier=identifier,
                identifier_query=identifier_query,
                form_query=None,
                cache=cache,
            ),
            _retrieval_fetch,
        )

    # Stage 3 — audit log (runs on every call — cache hits included — so
    # the hash-chained audit trail records each query invocation), then
    # feature-flagged legal-structure enrichment via the ordered
    # RetrievalStage registry in app/rag/retrieval/stages.py (§12.4):
    # each stage is independently feature-gated and error-isolated
    # (isolate=True) or propagating (isolate=False).
    log = RetrievalLogger()
    log_entry = log.log(
        query=query,
        query_type=query_type.value,
        result=result,
        pipeline=pipeline,
    )

    enrichment = apply_stages(query, result, evidence_tasks=evidence_tasks)

    latency_ms = int((time.monotonic() - start) * 1000)
    logger.info(
        "run_retrieval_pipeline: completed in %dms, %d chunks (identifier=%s)",
        latency_ms,
        len(result.chunks),
        (identifier or {}).get("form"),
    )

    out = {
        "query": query,
        "query_type": query_type.value,
        "parsed": merged_filters,
        "identifier": identifier,
        "chunks": [c.to_dict() for c in result.chunks],
        "total": result.total,
        "latency_ms": latency_ms,
        "retrieval_latency_ms": result.latency_ms,
        "error": result.error,
        "source": result.source,
        "log_id": str(log_entry.id) if log_entry else None,
        **enrichment,
    }
    if rl_params is not None:
        out["rl_params"] = {
            "top_k": rl_params.top_k,
            "rrf_k": rl_params.rrf_k,
            "is_exploration": rl_params.is_exploration,
        }
    if food_view is not None:
        out["food_understanding"] = food_view.to_result_dict()
        if trace is not None:
            out["retrieval_trace"] = trace
        out["fallback_rounds"] = fallback_rounds_used
    return out


def _retrieval_food_view(query: str) -> Any | None:
    """Food-commodity view of the query (RAG_FOOD_INTENT_ENABLED), or None.

    Single construction site: the query is parsed once and every food
    stage reads its answers off the returned view. Error-isolated: a
    parse failure degrades to the pre-existing pipeline.
    """
    from app.rag.retrieval.food_view import FoodView

    try:
        return FoodView.for_query(query)
    except Exception as exc:
        logger.warning("_retrieval_food_view failed: %s", exc)
        return None


def _retrieval_understand_query(
    query: str,
    filters: dict[str, Any] | None,
) -> tuple[Any, Any | None, dict[str, Any] | None, str | None, str | None, dict[str, Any]]:
    """Stage 1 — query understanding: classify, parse, legal typing, identifier route, form route.

    Returns ``(query_type, legal_qt, identifier, identifier_query, form_query, merged_filters)``.

    - Legal query typing (CE_RERANK_REVIEW, STEP 7) selects query-type-aware
      reranking weights behind ``RAG_LEGAL_QUERY_TYPING``.
    - Identifier route (2026-08-13, validated by the V5/V5.5 evaluation arc):
      builds a lexical "{Act} section {N}" query from identifiers detected in
      the question text, handed to the hybrid retriever as a parallel additive
      arm — the production form of the single decisive lever measured offline
      (+13.3pp candidate-pool ceiling; 100% after the section-stamp backfill).
      Best-effort: no identifiers -> no arm.
    - Form route: a lexical "Form N" query, built only when the question
      *explicitly names* a form (see ``retrieval.form_references``).  Gated on
      ``RAG_FORM_ARM`` (default off) **and** on the query actually being a
      procedure question — the docstring's "workflow/procedure queries" promise
      used to be unenforced.  It was previously gated on ``identifier_route``,
      which is a different lever: borrowing it meant the form arm could not be
      disabled or A/B'd on its own, and turning the identifier arm off for an
      unrelated reason silently removed form retrieval too.
    """
    from app.rag.retrieval import understand

    understood = understand(query)
    query_type = understood.query_type
    # Merge parsed filters with caller-provided filters
    merged_filters = {**(understood.parsed_filters or {}), **(filters or {})}

    legal_qt = understood.legal_type if cfg.legal_query_typing else None

    identifier = understood.identifier_meta if cfg.identifier_route else None
    identifier_query = understood.identifier_query if cfg.identifier_route else None
    form_query = None
    if cfg.form_arm and getattr(understood.query_type, "value", understood.query_type) == "procedure":
        form_query = understood.form_query

    return query_type, legal_qt, identifier, identifier_query, form_query, merged_filters


def _retrieval_fetch(
    query: str,
    *,
    top_k: int,
    collection_name: str | None,
    merged_filters: dict[str, Any],
    query_type: Any,
    legal_qt: Any | None,
    identifier: dict[str, Any] | None,
    identifier_query: str | None,
    form_query: str | None,
    cache: Any,
    rrf_k: float | None = None,
) -> Any:
    """Stage 2 — fetch evidence through the hybrid retriever, cache in front.

    The retrieval stack is built by the composition root
    (app/rag/retrieval/factory.py): collection-aware dense, Qdrant-BM25
    sparse, ensemble/plain reranker, fused hybrid.  One module owns the
    wiring; the historical inline assembly — and the wrong-collection bug
    that it bred — lives there now.

    Cached (§12.1): retrieval is deterministic and LLM-free, so an identical
    query repeated within the TTL skips the Qdrant round-trip; a fresh copy
    is returned on hits so the cached object is never mutated.
    """
    from app.rag.retrieval.factory import build_hybrid_retriever

    hybrid = build_hybrid_retriever(collection_name)
    cache_key = (
        _retrieval_cache_key(
            query,
            top_k,
            collection_name,
            merged_filters,
            query_type.value,
            legal_qt,
            identifier,
            rrf_k=rrf_k,
        )
        if _retrieval_cache_enabled()
        else None
    )
    cached = cache.get(cache_key) if cache_key is not None else None
    if cached is not None:
        from app.rag.retrieval.result import SearchResult

        # Rebuild rather than return the shared object: copy the chunks list
        # (chunks themselves are read-only downstream) and flag the hit in
        # source/latency for the audit log + UI gauges.
        result = SearchResult(
            query=cached.query,
            query_type=cached.query_type,
            chunks=list(cached.chunks),
            total=cached.total,
            latency_ms=0,
            source="cache",
            error=cached.error,
        )
        logger.info("run_retrieval_pipeline: CACHE HIT query=%r top_k=%s", query, top_k)
    else:
        result = hybrid.retrieve(
            query,
            top_k=top_k,
            filters=merged_filters,
            identifier_query=identifier_query,
            form_query=form_query,
            query_type=legal_qt,
            # RL override travels as an argument. The retriever is a cached
            # singleton shared by every request in this process, so setting
            # ``hybrid._rrf_k`` here made the override permanent: the first RL
            # query fixed the RRF constant for every later query on that
            # collection, including the ones with RL off.
            rrf_k=rrf_k,
        )
        if cache_key is not None:
            cache.put(cache_key, result)
    return result


def retrieve_task(
    query: str,
    top_k: int = 10,
    collection_name: str | list[str] | None = None,
    filters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Task entry point around :func:`run_retrieval_pipeline`.

    When ``collection_name`` is a list and ``RAG_MULTI_DOMAIN_ROUTER`` is on,
    the task routes through the FSSAI-first multi-collection router (Gap #2)."""
    return run_retrieval_pipeline(
        query=query,
        top_k=top_k,
        collection_name=collection_name,
        filters=filters,
    )


def run_embed_and_index(
    document_id: str,
    text: str,
    document: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Chunk, embed, and index a legal document into Qdrant (Agent A, Day 3).

    Wires :class:`app.rag.qdrant_indexer.QdrantIndexer` (which composes the
    ``Chunker`` -> ``EmbeddingService`` -> ``QdrantStore`` pipeline) and
    returns the JSON-serializable ``ChunkIngestionResult`` dict.

    Degrades gracefully: when ``qdrant-client`` / ``sentence-transformers``
    are missing or unconfigured, the result dict carries ``ok: False`` and a
    descriptive ``errors`` list instead of raising.

    This is the plain (non-Celery) entry point so tests and routes can call
    it without going through the task wrapper.
    """
    from app.rag.qdrant_indexer import QdrantIndexer

    logger.info("run_embed_and_index: indexing document_id=%r (%d chars)", document_id, len(text or ""))

    doc_meta = dict(document or {})
    # ``document_id`` is the authoritative identifier — always stamp the
    # payload with it so Qdrant filter deletes work reliably.
    doc_meta["document_id"] = document_id

    result = QdrantIndexer().index_document(text, doc_meta)
    logger.info(
        "run_embed_and_index: document_id=%r chunk_count=%s points_upserted=%s errors=%s",
        document_id,
        result.chunk_count,
        result.points_upserted,
        len(result.errors),
    )
    return result.to_dict()


def embed_and_index_task(
    document_id: str,
    text: str,
    document: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Task entry point around :func:`run_embed_and_index`."""
    return run_embed_and_index(document_id=document_id, text=text, document=document)


def run_ingest_corpus(
    corpus_dir: str,
    document: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Ingest every supported file under ``corpus_dir`` (Agent A, Day 4).

    Delegates to :func:`app.rag.ingestion.ingest_corpus_dir` and returns the
    JSON-serializable summary dict.  Designed as the QStash-scheduled batch
    ingestion entry point (``rag.ingest_corpus_task``).
    """
    from app.rag.ingestion import ingest_corpus_dir

    logger.info("run_ingest_corpus: scanning corpus_dir=%r", corpus_dir)
    summary = ingest_corpus_dir(corpus_dir, document)
    logger.info(
        "run_ingest_corpus: total=%s indexed=%s duplicates=%s failed=%s",
        summary["total"],
        summary["indexed"],
        summary["duplicates"],
        summary["failed"],
    )
    return summary


def ingest_corpus_task(
    corpus_dir: str,
    document: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Task entry point around :func:`run_ingest_corpus`."""
    return run_ingest_corpus(corpus_dir=corpus_dir, document=document)


def run_generation_pipeline(
    query: str,
    chunks: list[dict[str, Any]] | None = None,
    query_type: str = "",
    top_k: int = 10,
    collection_name: str | None = None,
    filters: dict[str, Any] | None = None,
    pipeline: str | None = None,
    evidence_set: dict[str, Any] | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Run the full Phase 2 grounded-generation pipeline for *query*.

    If *chunks* is None, runs the Phase 1 retrieval pipeline first
    (via run_retrieval_pipeline) to obtain chunks, then generates
    a grounded response.  If chunks are provided, skips retrieval.

    *pipeline* is forwarded to the internal retrieval run (stamping the
    ``RAGQueryLog`` row) and echoed back in the result dict under
    ``"pipeline"`` (rollout §8 A/B).

    P0-1: *evidence_set* is the serialized selection produced by
    ``run_retrieval_pipeline``'s ``apply_stages``.  Honoured only when
    ``cfg.evidence_selector`` or the alternate ``cfg.decision_path`` is
    enabled; otherwise ignored so the default prompt path is unchanged.

    Decision pathway (plan step 1, default off): when ``RAG_DECISION_PATH``
    is on and no *evidence_set* was passed, the decision-model selection
    (default ``typesafe/jev-1.13``) is taken from the retrieval-stage
    ``decision_trace`` (or computed here for caller-provided chunks /
    compound merges) and forwarded to generation; the trace rides back in
    the result under ``decision_trace``.  With ``RAG_DECISION_SHADOW``
    only, the selection is computed and logged by retrieval but never
    served.

    1.3: If the query contains multiple section references with
    conjunctions (e.g., "Section 33 and Section 38"), decompose into
    sub-queries and merge results for more complete coverage.

    Orchestrates four stages (split from a single 291-line body,
    2026-09-12 review): evidence resolution, KG context, claim-level
    verification, and response assembly.  Behaviour is unchanged.
    """
    from dataclasses import asdict

    from app.rag.generation import GroundedGenerationService

    start = time.monotonic()

    # Stage 1 — evidence: optional sub-query decomposition + retrieval,
    # normalization into RetrievedChunk objects.
    retrieval_data, chunk_objects, query_type = _generate_resolve_evidence(
        query,
        chunks=chunks,
        query_type=query_type,
        top_k=top_k,
        collection_name=collection_name,
        filters=filters,
        pipeline=pipeline,
    )

    # Stage 1b — decision pathway (RAG_DECISION_PATH, default off; plan step
    # 1).  Shadow mode only surfaces the retrieval-stage trace for logging;
    # the served path reuses that same trace's evidence_set when the pool was
    # fetched in this call (one decision-model call per retrieval), and
    # selects here only for caller-provided chunks or compound sub-query
    # merges (where the per-sub-query trace would be stale against the
    # merged pool).
    decision_trace: dict[str, Any] | None = None
    if isinstance(retrieval_data, dict):
        decision_trace = retrieval_data.get("decision_trace") or None
    if cfg.decision_path and evidence_set is None and chunk_objects:
        trace_is_mine = (
            isinstance(decision_trace, dict)
            and isinstance(decision_trace.get("evidence_set"), dict)
            and "sub_queries" not in retrieval_data
        )
        if not trace_is_mine:
            from app.rag.retrieval.decision_selector import select_decision_set

            evidence_set, decision_trace = select_decision_set(query, chunk_objects)

    # Stage 2 — KG context: contract fusion (RAG_KG_FUSION) or graph
    # expansion (RAG_KG_EXPANSION); the two are alternatives, never both.
    chunk_objects, kg_contract, kg_expansion = _generate_apply_kg_context(query, chunk_objects)

    # Stage 2b — food-intent answer mode (RAG_FOOD_ANSWER_MODE): build the
    # §12 evidence bundle from the retrieval result and render an
    # intent-conditioned prompt (anti-definition-anchoring).  Falls back to
    # the standard grounded service on any failure or flag-off.
    food_bundle: dict[str, Any] | None = None
    food_prompt: tuple[str, str] | None = None
    if cfg.food_answer_mode and cfg.food_intent_enabled:
        food_bundle, food_prompt = _generate_food_prompt(query, retrieval_data, chunk_objects, query_type)

    from app.shared.llm_client import get_llm_client

    llm_client = get_llm_client(model=model) if model else None
    service = GroundedGenerationService(llm_client=llm_client)
    if food_prompt is not None:
        rag_response = service.generate_with_prompts(query, chunk_objects, query_type, prompts=food_prompt)
    else:
        # P0-1: forward the selected evidence set so ContextBuilder can pack
        # the prompt by legal role.  Gated on ENABLE_EVIDENCE_SELECTOR (or
        # the alternate RAG_DECISION_PATH) — it changes the live prompt for
        # every query when on.  A selection that arrived with neither gate
        # enabled is ignored.
        if evidence_set and not (cfg.evidence_selector or cfg.decision_path):
            evidence_set = None
        rag_response = service.generate(query, chunk_objects, query_type, evidence_set=evidence_set)

    # Stage 3 — claim-level verification + citation validation
    # (both best-effort, both escalation-only).
    verification, rag_response = _generate_verify_response(rag_response, chunk_objects)

    total_latency_ms = int((time.monotonic() - start) * 1000)
    logger.info(
        "run_generation_pipeline: query=%r chunks=%d groundedness=%s lat=%dms",
        query,
        len(chunk_objects),
        rag_response.groundedness_score,
        total_latency_ms,
    )

    # Phase 4: RL reward reporting — compute the composite reward from the
    # verification signals and update the bandit policy + log the experience.
    # Best-effort: never block the response on RL failures.
    rl_reward = None
    if cfg.rl_enabled and retrieval_data.get("rl_params"):
        try:
            from app.rag.rl.controller import RLParams, get_rl_controller

            controller = get_rl_controller()
            rl_reward = controller.report_reward(
                query=query,
                query_type=rag_response.query_type or query_type,
                params=RLParams(
                    top_k=retrieval_data["rl_params"]["top_k"],
                    rrf_k=retrieval_data["rl_params"]["rrf_k"],
                    is_exploration=retrieval_data["rl_params"]["is_exploration"],
                ),
                answer=rag_response.answer,
                chunks=rag_response.retrieved_chunks,
                cited_chunk_ids=[c.chunk_id for c in rag_response.citations],
                latency_ms=total_latency_ms,
            )
        except Exception as exc:
            logger.warning("RL reward reporting failed (%s)", exc)

    # Stage 4 — response assembly (stable wire shape).
    out = {
        "query": rag_response.query,
        "query_type": rag_response.query_type,
        "answer": rag_response.answer,
        "has_conclusion": rag_response.has_conclusion,
        "citations": [asdict(c) for c in rag_response.citations],
        "retrieved_chunks": [c.to_dict() for c in rag_response.retrieved_chunks],
        "groundedness_score": rag_response.groundedness_score,
        "hallucination_detected": rag_response.hallucination_detected,
        "hallucinated_claims": rag_response.hallucinated_claims,
        "confidence": rag_response.confidence,
        "retrieval_latency_ms": retrieval_data.get("retrieval_latency_ms", 0),
        "generation_latency_ms": rag_response.generation_latency_ms,
        "total_latency_ms": total_latency_ms,
        "llm_model": rag_response.llm_model,
        "prompt_tokens": rag_response.prompt_tokens,
        "completion_tokens": rag_response.completion_tokens,
        "token_usage": rag_response.token_usage,
        "debug": rag_response.debug,
        "kg_expansion": kg_expansion,
        "kg_contract": kg_contract,
        "verification": verification,
        "pipeline": pipeline or "legacy",
        "rl_reward": rl_reward,
        "rl_params": retrieval_data.get("rl_params") if cfg.rl_enabled else None,
        # rag_query_log row id — lets a human rating (POST /api/rag/feedback)
        # join back to the exact logged answer.
        "log_id": retrieval_data.get("log_id"),
        # 1.3 compound queries: the sub-queries each sub-retrieval ran for
        # (absent for simple queries — decomposition never ran).
        **({"sub_queries": retrieval_data["sub_queries"]} if "sub_queries" in retrieval_data else {}),
    }
    # Decision pathway trace — added only when present so the baseline wire
    # shape stays byte-identical (flags off = no key).
    if decision_trace is not None:
        out["decision_trace"] = decision_trace
    if food_bundle is not None:
        # §16 answer-level completeness + §12 evidence bundle for callers.
        try:
            from app.rag.generation.food_answer import check_answer_completeness

            out["food_completeness"] = check_answer_completeness(query, rag_response.answer, food_bundle)
        except Exception as exc:
            logger.warning("food completeness check failed: %s", exc)
        out["food_intent"] = (
            (retrieval_data.get("food_understanding") or {}) if isinstance(retrieval_data, dict) else {}
        )
    return out


def _generate_food_prompt(
    query: str,
    retrieval_data: dict[str, Any] | None,
    chunk_objects: list[Any],
    query_type: str,
) -> tuple[dict[str, Any] | None, tuple[str, str] | None]:
    """Stage 2b — build the food evidence bundle + intent-conditioned prompts.

    Returns ``(bundle, (system_prompt, user_prompt))`` or ``(None, None)``
    when the query is not food-intent-shaped or reconstruction fails.
    """
    try:
        from app.rag.generation.food_answer import build_food_system_prompt, render_food_user_prompt
        from app.rag.retrieval.food_query_understanding import FoodQueryUnderstanding
        from app.rag.retrieval.parent_reconstruction import reconstruct_evidence_bundle

        # Use the food understanding from retrieval_data if available
        food = None
        if isinstance(retrieval_data, dict):
            fd = retrieval_data.get("food_understanding")
            if isinstance(fd, dict):
                # Reconstruct FoodQueryUnderstanding from the stored dict
                # The stored dict includes all fields except 'query', so we add it
                fd_with_query = {"query": query, **fd}
                food = FoodQueryUnderstanding(**fd_with_query)
            # else: food remains None (query not food-intent-shaped)
        # else: retrieval_data is not a dict (e.g., pre-provided chunks), food remains None

        if food is None or food.intent == "general_information":
            return None, None

        bundle = None
        stored = (retrieval_data or {}).get("evidence_bundle") if isinstance(retrieval_data, dict) else None
        if isinstance(stored, dict) and stored.get("primary_evidence") is not None:
            bundle = stored
        else:
            bundle = reconstruct_evidence_bundle(query, chunk_objects, food=food)
        if not bundle.get("primary_evidence"):
            return None, None

        system_prompt = build_food_system_prompt(food.intent)
        user_prompt = render_food_user_prompt(query, bundle)
        return bundle, (system_prompt, user_prompt)
    except Exception as exc:
        logger.warning("_generate_food_prompt failed: %s", exc)
        return None, None


def _generate_resolve_evidence(
    query: str,
    *,
    chunks: list[dict[str, Any]] | None,
    query_type: str,
    top_k: int,
    collection_name: str | None,
    filters: dict[str, Any] | None,
    pipeline: str | None,
) -> tuple[dict[str, Any], list[Any], str]:
    """Stage 1 — resolve the evidence set for *query*.

    Compound queries (multiple section references with conjunctions) run
    one retrieval per sub-query and merge the pools (dedup by chunk_id,
    score-sorted, truncated to *top_k*).  Pre-provided *chunks* skip
    retrieval entirely.  Returns ``(retrieval_data, chunk_objects,
    query_type)``.
    """
    from app.rag.retrieval.result import RetrievedChunk

    def _as_chunk(raw: Any) -> RetrievedChunk | None:
        if isinstance(raw, RetrievedChunk):
            return raw
        if isinstance(raw, dict):
            return RetrievedChunk.from_dict(raw)
        return None

    if chunks is None:
        # 1.3: Decompose compound queries into sub-queries (planner-gated).
        sub_queries = _decomposition_queries(query)
        is_compound = len(sub_queries) > 1

        if is_compound:
            # Run retrieval for each sub-query and merge results.  The merge
            # reserves a quota per sub-query so one topic cannot consume the
            # whole window (P1 item 7).
            per_subquery: list[list[RetrievedChunk]] = []
            merged_retrieval_data: dict[str, Any] = {}
            for sq in sub_queries:
                sq_data = run_retrieval_pipeline(
                    query=sq,
                    top_k=top_k,
                    collection_name=collection_name,
                    filters=filters,
                    pipeline=pipeline,
                )
                sq_chunks = [
                    chunk for chunk in (_as_chunk(raw) for raw in sq_data.get("chunks", [])) if chunk is not None
                ]
                per_subquery.append(sq_chunks)
                # Use the first sub-query retrieval data for metadata
                if not merged_retrieval_data:
                    merged_retrieval_data = sq_data
            chunk_objects = _merge_subquery_chunks(per_subquery, top_k)
            retrieval_data = merged_retrieval_data
            retrieval_data["chunks"] = chunk_objects
            retrieval_data["sub_queries"] = sub_queries
        else:
            # Widen the initial fetch pool so gold provisions that dense/sparse
            # rank below top_k still enter the reranker's window.  The pool is
            # truncated to top_k downstream (reranker / evidence selector) so
            # the prompt contract is unchanged; only recall improves.
            fetch_k = top_k * max(cfg.retrieval_widen_pool, 1)
            retrieval_data = run_retrieval_pipeline(
                query=query,
                top_k=fetch_k,
                collection_name=collection_name,
                filters=filters,
                pipeline=pipeline,
            )
            # Iterative retrieval fallback: when the widened pool still fails
            # validation, run targeted follow-up rounds to fill coverage gaps.
            if cfg.retrieval_iterative_fallback:
                try:
                    from app.rag.retrieval.validation import validate_retrieval

                    ranked = [c for c in (_as_chunk(raw) for raw in retrieval_data.get("chunks", [])) if c is not None]
                    validation = validate_retrieval(query, ranked)
                    if not validation.get("valid"):
                        from app.rag.retrieval.iterative_retriever import run_iterative_retrieval

                        iter_result = run_iterative_retrieval(
                            query,
                            top_k=fetch_k,
                            max_rounds=cfg.iterative_max_rounds,
                            min_coverage=cfg.iterative_min_coverage,
                            initial_chunks=ranked,
                        )
                        fused = iter_result.get("chunks") or []
                        if fused:
                            retrieval_data["chunks"] = [c.to_dict() if hasattr(c, "to_dict") else c for c in fused]
                            retrieval_data["iterative_fallback"] = {
                                "rounds": iter_result.get("rounds", 0),
                                "coverage": iter_result.get("coverage", 0.0),
                                "gaps_filled": iter_result.get("gaps_filled", []),
                            }
                except Exception as exc:  # never block generation on fallback failure
                    logger.warning("retrieval iterative fallback failed: %s", exc)

            # Query expansion: when the widened pool has few section-stamped
            # chunks, generate reformulated retrieval queries (act + key terms)
            # and merge their results to surface gold provisions that rank below
            # the widened pool.
            if cfg.retrieval_query_expansion:
                try:
                    from app.rag.retrieval.identifier import detect_act

                    ranked = [c for c in (_as_chunk(raw) for raw in retrieval_data.get("chunks", [])) if c is not None]
                    stamped = sum(1 for c in ranked if getattr(c, "section_number", None))
                    if stamped < 2:
                        act = detect_act(query)
                        if act:
                            expansion_queries = [
                                f"{act} section",
                                f"{act} requirements",
                            ]
                            seen_ids = {c.chunk_id for c in ranked}
                            for eq in expansion_queries:
                                eq_data = run_retrieval_pipeline(
                                    query=eq,
                                    top_k=fetch_k,
                                    collection_name=collection_name,
                                    filters=filters,
                                    pipeline=pipeline,
                                )
                                for raw in eq_data.get("chunks", []):
                                    c = _as_chunk(raw)
                                    if c is not None and c.chunk_id not in seen_ids:
                                        ranked.append(c)
                                        seen_ids.add(c.chunk_id)
                                retrieval_data["chunks"] = [c.to_dict() if hasattr(c, "to_dict") else c for c in ranked]
                                retrieval_data.setdefault("expansion_queries", []).append(eq)
                except Exception as exc:  # never block generation on expansion failure
                    logger.warning("retrieval query expansion failed: %s", exc)
        raw_chunks = retrieval_data.get("chunks", [])
        query_type = retrieval_data.get("query_type", query_type)
    else:
        retrieval_data = {}
        raw_chunks = chunks

    chunk_objects = [c for c in (_as_chunk(raw) for raw in raw_chunks) if c is not None]
    return retrieval_data, chunk_objects, query_type


def _kg_backfill_index(chunk_objects: list[Any]) -> dict[tuple[str, str], str]:
    """Return the best available ``(act, section) -> body`` index.

    Prefer the corpus-wide cache (payload cache / ``LegalChunk`` table); fall
    back to the current retrieval pool only when no corpus index is available.
    """
    try:
        from kg.backfill import build_index_from_chunks, load_corpus_index

        index = load_corpus_index()
        if index:
            return index
        return build_index_from_chunks(chunk_objects)
    except Exception as exc:
        logger.warning("_kg_backfill_index: %s", exc)
        try:
            from kg.backfill import build_index_from_chunks

            return build_index_from_chunks(chunk_objects)
        except Exception:
            return {}


def _generate_apply_kg_context(
    query: str, chunk_objects: list[Any]
) -> tuple[list[Any], dict[str, Any] | None, dict[str, Any] | None]:
    """Stage 2 — enrich the evidence with knowledge-graph context.

    Contract fusion (``RAG_KG_FUSION``) runs the query→provisions graph
    contract and RRF-fuses those provisions into the ranked context — the
    production equivalent of eval arm G.  Graph expansion
    (``RAG_KG_EXPANSION``) expands the retrieved chunk IDs through Neo4j
    instead.  The two KG paths are alternatives: when the contract injects
    provisions, chunk expansion is skipped (re-fusing an already-fused
    list would muddle ordering/scores).  Both are best-effort by design —
    never raise, so a missing or unreachable Neo4j keeps the pipeline
    functional.

    Returns ``(chunk_objects, kg_contract, kg_expansion)``.
    """
    kg_contract: dict[str, Any] | None = None
    if cfg.kg_fusion and chunk_objects:
        try:
            from kg.hybrid import (
                filter_injectable_kg_chunks,
                is_kg_chunk,
                provisions_to_retrieved_chunks,
                rrf_fuse_chunks,
            )
            from kg.queries import LegalKGQueries, provisions_for_query

            provisions = provisions_for_query(query, LegalKGQueries(), limit=cfg.kg_max_provisions)
            logger.info("_generate_apply_kg_context: kg_contract provisions=%s", len(provisions))
            # Corpus-wide index: the provisions that need backfill are the
            # ones the vector pool did not retrieve, so a top-k-only index
            # cannot cover them.
            backfill = _kg_backfill_index(chunk_objects)
            kg_chunks = provisions_to_retrieved_chunks(
                provisions,
                limit=cfg.kg_max_provisions,
                backfill=backfill or None,
            )
            before_filter = len(kg_chunks)
            kg_chunks = filter_injectable_kg_chunks(kg_chunks, cfg.kg_min_body_chars)
            logger.info(
                "_generate_apply_kg_context: kg payload kept=%d/%d min_body_chars=%d",
                len(kg_chunks),
                before_filter,
                cfg.kg_min_body_chars,
            )
            if kg_chunks:
                from app.rag.generation.context_builder import ContextBuilder

                slot_budget = ContextBuilder().max_context_chunks
                # P1 fairness: protect the vector list's own top-k.  KG fills
                # only slots the vector pool did not need, so it cannot evict
                # vector gold when a wide pool is truncated to the prompt
                # budget.  (Production retrieves top_k=10 into a ~20-slot
                # window, so spare slots normally exist.)
                chunk_objects = rrf_fuse_chunks(
                    [chunk_objects, kg_chunks],
                    rrf_k=60.0,
                    top_k=slot_budget,
                    preserve_vector_top_k=cfg.kg_fair_fusion,
                )
                injected = sum(1 for c in chunk_objects if is_kg_chunk(c))
                kg_contract = {
                    "provisions": len(provisions),
                    "injected": injected,
                    "fused": True,
                }
                logger.info(
                    "_generate_apply_kg_context: RRF-fused %d/%d KG contract provisions into context (slot budget %d, fair=%s)",
                    injected,
                    len(kg_chunks),
                    slot_budget,
                    cfg.kg_fair_fusion,
                )
        except Exception as exc:
            logger.warning("_generate_apply_kg_context: kg contract fusion failed: %s", exc)
            kg_contract = {"error": str(exc), "provisions": 0, "injected": 0, "fused": False}

    kg_expansion: dict[str, Any] | None = None
    # Skip the chunk-expansion path when contract fusion already injected
    # provisions (reviewer fix 2026-08-12).
    if (kg_contract or {}).get("injected", 0) > 0:
        pass
    elif cfg.kg_expansion and chunk_objects:
        from kg.hybrid import (
            KGContextExpander,
            filter_injectable_kg_chunks,
            is_kg_chunk,
            provisions_to_retrieved_chunks,
        )

        kg_expansion = KGContextExpander().expand_chunks(c.chunk_id for c in chunk_objects)
        logger.info(
            "_generate_apply_kg_context: kg_expansion matched_chunks=%s provisions=%s error=%s",
            kg_expansion.get("matched_chunks", 0),
            len(kg_expansion.get("provisions", [])),
            kg_expansion.get("error"),
        )
        kg_provisions = kg_expansion.get("provisions") or []
        if kg_provisions:
            _backfill = _kg_backfill_index(chunk_objects)
            kg_chunks = provisions_to_retrieved_chunks(
                kg_provisions,
                limit=cfg.kg_max_provisions,
                backfill=_backfill or None,
            )
            before_filter = len(kg_chunks)
            kg_chunks = filter_injectable_kg_chunks(kg_chunks, cfg.kg_min_body_chars)
            logger.info(
                "_generate_apply_kg_context: kg expansion payload kept=%d/%d min_body_chars=%d",
                len(kg_chunks),
                before_filter,
                cfg.kg_min_body_chars,
            )
            if kg_chunks:
                # P1 fairness: same non-lossy invariant as contract fusion —
                # KG only fills slots the vector top-k did not need.
                from app.rag.generation.context_builder import ContextBuilder
                from kg.hybrid import rrf_fuse_chunks

                slot_budget = ContextBuilder().max_context_chunks
                chunk_objects = rrf_fuse_chunks(
                    [chunk_objects, kg_chunks],
                    rrf_k=60.0,
                    top_k=slot_budget,
                    preserve_vector_top_k=cfg.kg_fair_fusion,
                )
                injected = sum(1 for c in chunk_objects if is_kg_chunk(c))
                logger.info(
                    "_generate_apply_kg_context: RRF-fused %d/%d KG expansion provisions into context (slot budget %d, fair=%s)",
                    injected,
                    len(kg_chunks),
                    slot_budget,
                    cfg.kg_fair_fusion,
                )

    return chunk_objects, kg_contract, kg_expansion


def _generate_verify_response(rag_response: Any, chunk_objects: list[Any]) -> tuple[dict[str, Any] | None, Any]:
    """Stage 3 — claim-level verification and citation validation.

    When ``RAG_HALLUCINATION_DETECTOR`` is enabled (default), run the
    HallucinationDetector chain (claims → evidence → citations → score)
    over the generated answer and merge its verdict into the response.
    Augments (never replaces) the heuristic ResponseSanitizer: sanitizer
    flags are always kept, and claim-level hallucinations the sanitizer
    missed are *escalated* into the top-level fields.  Citation validation
    (2026-08-26) additionally checks that every citation maps to a real
    retrieved chunk and merges into the same ``verification`` dict so the
    audit report carries both layers.  Both are best-effort — never raise.

    Returns ``(verification, rag_response)``; ``rag_response`` may have
    escalations appended (existing behaviour).
    """
    verification: dict[str, Any] | None = None
    if cfg.hallucination_detector and rag_response.answer and chunk_objects:
        try:
            from app.rag.verification import HallucinationDetector

            report = HallucinationDetector().detect(
                rag_response.answer,
                chunk_objects,
                citations=list(rag_response.citations),
            )
            extra_claims = [
                claim for claim in report.hallucinated_claims if claim not in rag_response.hallucinated_claims
            ]
            verification = {
                "enabled": True,
                "detected": report.detected,
                "groundedness_score": report.groundedness_score,
                "claims_total": len(report.claims),
                "claims_verified": len(report.verified_claims),
                "claims_unverified": len(report.unverified_claims),
                "llm_verified": report.llm_verified,
                "confidence": report.confidence,
                "escalated_claims": len(extra_claims),
            }
            # Escalate only — never de-escalate a sanitizer flag.
            if extra_claims:
                rag_response.hallucinated_claims = [
                    *rag_response.hallucinated_claims,
                    *extra_claims,
                ]
                rag_response.hallucination_detected = True
        except Exception as exc:
            logger.warning("_generate_verify_response: hallucination detection failed: %s", exc)
            verification = {"enabled": True, "error": str(exc)}

    if rag_response.citations and chunk_objects:
        try:
            from app.rag.verification.citation_validator import CitationValidator

            citation_report = CitationValidator().validate(
                rag_response.citations,
                chunk_objects,
            )
            verification = verification or {}
            verification["citation_validation"] = {
                "enabled": True,
                "score": citation_report.score,
                "valid": len(citation_report.valid),
                "invalid": len(citation_report.invalid),
                "section_mismatches": len(citation_report.section_mismatches),
                "detail": citation_report.detail,
            }
            # Escalate invalid citations — never de-escalate a sanitizer flag.
            invalid_ids = {d["chunk_id"] for d in citation_report.detail if d["status"] == "invalid"}
            if invalid_ids:
                rag_response.hallucinated_claims = [
                    *rag_response.hallucinated_claims,
                    *[f"citation {cid} does not map to any retrieved chunk" for cid in invalid_ids],
                ]
                rag_response.hallucination_detected = True
        except Exception as exc:
            logger.warning("_generate_verify_response: citation validation failed: %s", exc)
            verification = verification or {}
            verification["citation_validation"] = {"enabled": True, "error": str(exc)}

    return verification, rag_response


def _build_reranker():
    """Backward-compatible shim — construction moved to the composition root."""
    from app.rag.retrieval.factory import build_reranker

    return build_reranker()


def generate_task(
    query: str,
    chunks: list[dict[str, Any]] | None = None,
    query_type: str = "",
    top_k: int = 10,
    collection_name: str | None = None,
    filters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Task entry point around run_generation_pipeline."""
    return run_generation_pipeline(
        query=query,
        chunks=chunks,
        query_type=query_type,
        top_k=top_k,
        collection_name=collection_name,
        filters=filters,
    )


def run_evaluate(dataset, pipeline_fn=None, eval_run_id=None, top_k=10):
    """Run batch RAG evaluation over a dataset (Phase 4)."""
    from app.rag.evaluation import EvalRunner, EvalStorage

    def _default_pipeline(query):
        return run_generation_pipeline(query=query, top_k=top_k, collection_name=None, filters=None)

    fn = _default_pipeline
    if pipeline_fn:
        try:
            import importlib

            mod_path, _, attr = pipeline_fn.partition(":")
            module = importlib.import_module(mod_path)
            fn = getattr(module, attr)
        except Exception as exc:
            logger.error("run_evaluate: pipeline_fn load failed: %s", exc)
            fn = _default_pipeline

    runner = EvalRunner(pipeline_fn=fn, storage=EvalStorage())
    entries = [dict(d) for d in dataset]
    return runner.evaluate_batch(entries, eval_run_id=eval_run_id, persist=True)


def evaluate_task(dataset, pipeline_fn=None, eval_run_id=None, top_k=10):
    """Task entry point around run_evaluate."""
    return run_evaluate(
        dataset=dataset,
        pipeline_fn=pipeline_fn,
        eval_run_id=eval_run_id,
        top_k=top_k,
    )
