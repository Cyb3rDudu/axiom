"""Warm query-side compute service (epic #130, R1 #131 / R2 #132).

The ingest pipeline builds heavy models per job and lets them go; queries
cannot afford that. This module owns process-wide singletons for the query
endpoints: lazy-load on first request, warm-keep for the process lifetime
(#131 core requirement — Low-Latency is the point of /v1/embed).

In ``reference`` mode the singletons are deterministic stubs mirroring the
ingest reference semantics, so the hermetic contract suite needs no torch.
In ``real`` mode a load failure raises — never a silent fallback to the
stub: a reference vector would poison the shared embedding space.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any, Protocol

from . import DENSE_EMBEDDING_DIM, DENSE_EMBEDDING_MODEL, RERANKER_MODEL
from .config import settings

log = logging.getLogger(__name__)

_lock = threading.Lock()
_embedder: Any | None = None
_embedder_loads = 0
_reranker: Any | None = None
_reranker_loads = 0

# #401 idle unload: the activity mark. Monotonic (immune to clock jumps);
# set by every query endpoint and the job lifecycle (one _touch() line
# each — no middleware). Plain GIL-atomic read/write, no lock (same
# rationale as warmup_status below).
_last_activity = time.monotonic()
_watchdog_started = False
_watchdog_generation = 0

# #216 cold-start warmup: preload both query models at startup so the first
# real embed/rerank request is already warm. state one per process:
_warmup_event = threading.Event()   # set once the warmup load finishes (ok or fail)
_warmup_planned = False             # a background warmup thread is running/in scope
_warmup_failed = False              # the warmup load raised (endpoints fall back to lazy-load)


class QueryEmbedder(Protocol):
    def embed_queries_dense(self, texts: list[str]) -> list[list[float]]: ...

    def embed_queries_with_sparse(
        self, texts: list[str]
    ) -> tuple[list[list[float]], list[dict[str, float]]]: ...


class QueryRerankerLike(Protocol):
    def rerank(
        self, query: str, texts: list[str], top_n: int | None = None
    ) -> list[dict]: ...


class _ReferenceQueryEmbedder:
    """Deterministic stub: the same hash-based dense vectors the ingest
    reference backend produces (runner._dense_embedding), so query and
    chunk reference vectors live in one (meaningless but consistent) space.
    """

    model_name = DENSE_EMBEDDING_MODEL

    def embed_queries_dense(self, texts: list[str]) -> list[list[float]]:
        from .runner import _dense_embedding

        return [_dense_embedding({"text": t})["values"] for t in texts]

    def embed_queries_with_sparse(
        self, texts: list[str]
    ) -> tuple[list[list[float]], list[dict[str, float]]]:
        # Deterministic stub sparse: the ingest reference sparse
        # (_sparse_embedding buckets text tokens) — query and chunk stub
        # share the same meaningless-but-consistent space.
        from .runner import _sparse_embedding

        dense = self.embed_queries_dense(texts)
        sparse = [_sparse_embedding(t)["values"] for t in texts]
        return dense, sparse


def _build_embedder() -> QueryEmbedder:
    if settings.get().compute_backend == "real":
        from .compute_core.embedder import TextEmbedder

        # Explicit model: capability report and loaded model share one
        # source of truth (DENSE_EMBEDDING_MODEL) — no default-value drift.
        return TextEmbedder(model_name=DENSE_EMBEDDING_MODEL)  # raises on load failure — no silent fallback
    return _ReferenceQueryEmbedder()


class _ReferenceQueryReranker:
    """Deterministic stub: Jaccard token overlap between query and text.
    Ranks lexical-overlap candidates above distractors, which is exactly
    what the hermetic ordering tests need (the real cross-encoder quality
    smoke runs against real models in the IT suite)."""

    model_name = RERANKER_MODEL

    def rerank(
        self, query: str, texts: list[str], top_n: int | None = None
    ) -> list[dict]:
        q = set(query.lower().split())
        scored: list[dict] = []
        for i, t in enumerate(texts):
            toks = set(t.lower().split())
            union = q | toks
            j = len(q & toks) / len(union) if union else 0.0
            scored.append({"index": i, "score": round(j, 6)})
        scored.sort(key=lambda e: (-e["score"], e["index"]))
        return scored[:top_n] if top_n is not None else scored


def _build_reranker() -> QueryRerankerLike:
    if settings.get().compute_backend == "real":
        from .compute_core.reranker import QueryReranker

        # Explicit model: same rationale as _build_embedder.
        return QueryReranker(model_name=RERANKER_MODEL)  # raises on load failure — no silent fallback
    return _ReferenceQueryReranker()


def warmup_status() -> dict[str, Any]:
    """Process-wide warmup/readiness state for /v1/health and
    /v1/capabilities. models_warmed is honest: both query back-ends loaded
    right now, not merely declared. warmup_finished is True once the startup
    preload ran (success or failure) — health stays "warming" only until then,
    so a merely-warming runner is never skipped forever by the #207 monitor."""
    # Lock-free on purpose: the warmup worker (and a first-request lazy
    # load) holds _lock for the WHOLE real-model build (~90s). Taking _lock
    # here would hang /v1/health and /v1/capabilities for the entire
    # preload — the #207 probe (5s timeout) would read a merely-warming
    # runner as DOWN and the 503 "warming" below could never be served.
    # Plain reads are atomic under the GIL; the singletons are assigned
    # before the event is set, so the pair can only lag, never lie.
    return {
        # warmup is REAL-model machinery: the reference backend has nothing
        # to preload (instant stubs, lazy by design for the hermetic
        # counters). Reporting warmup_enabled=False there is the honest
        # shape AND the one the dispatcher's #264 readiness gate reads as
        # ready — warmup_enabled=True with perpetually-lazy stubs would
        # defer claims against a reference worker forever.
        "warmup_enabled": settings.get().warmup
        and settings.get().compute_backend == "real",
        "warmup_finished": _warmup_event.is_set(),
        "models_warmed": _embedder is not None and _reranker is not None,
        "warmup_failed": _warmup_failed,
    }


def start_warmup() -> None:
    """#216: preload the query models in the background at server startup.

    Only meaningful for the real backend (reference-mode stubs load
    instantly and lazily, so there is nothing to warm — keeping the hermetic
    suite and its warm-keep counters unchanged). A daemon thread loads both
    singletons exactly once via the same _build_* builders the endpoints use,
    so the first real embed/rerank request blocks on warmup (await_warmup)
    and is served warm instead of paying the ~90s model load in-band.
    """
    global _warmup_planned
    if not settings.get().warmup:
        _warmup_event.set()  # not planned: nothing to await
        return
    if settings.get().compute_backend != "real":
        # Reference mode: no warmup machinery applies (instant stubs load
        # lazily; warmup_status reports warmup_enabled=False for this
        # backend). Mark the event done so await_warmup never blocks.
        _warmup_event.set()
        return
    with _lock:
        if _warmup_planned:
            return
        _warmup_planned = True
    threading.Thread(target=_warmup_worker, daemon=True, name="warmup").start()


def _warmup_worker() -> None:
    global _warmup_failed
    try:
        get_query_embedder()
        get_query_reranker()
        log.info("query model warmup complete (embedder + reranker resident)")
    except Exception:  # one failed load must not take the server down
        _warmup_failed = True
        log.exception("query model warmup failed — first request will lazy-load")
    finally:
        # #401: the preload itself is activity — a ~90 s warmup must not
        # burn most of the idle window, or the freshly warmed stack is
        # unloaded at the first watchdog tick with the log claiming
        # "idle 600s" (review round: warmup clock reset).
        _touch()
        _warmup_event.set()


def await_warmup() -> None:
    """Block until the startup warmup finishes (only when one is planned).

    Called at the top of /v1/embed and /v1/rerank so the FIRST real request
    waits out the background preload instead of triggering its own ~90s cold
    load. Returns immediately when no warmup is in scope (reference mode) or
    after it is done. The warmup thread always sets _warmup_event in a finally,
    so this can never deadlock on a raised load.
    """
    if not _warmup_planned or _warmup_event.is_set():
        return
    _warmup_event.wait()


def get_query_embedder() -> QueryEmbedder:
    """Return the process-wide warm embedder, loading it on first use."""
    global _embedder, _embedder_loads
    if _embedder is not None:
        return _embedder
    with _lock:
        if _embedder is None:
            _embedder = _build_embedder()
            _embedder_loads += 1
            log.info(
                "query embedder warm-loaded (model=%s, loads=%d, dim=%d)",
                DENSE_EMBEDDING_MODEL,
                _embedder_loads,
                DENSE_EMBEDDING_DIM,
            )
    return _embedder


def drop_query_embedder(reason: str) -> None:
    """#266: drop the warm embedder singleton after a batch failure so the
    next request lazy-reloads instead of replaying broken resident model
    state (meta-device incident 2026-09-12). Load counters keep counting —
    the reload shows up in stats() as evidence."""
    global _embedder
    with _lock:
        if _embedder is not None:
            log.warning(
                "query embedder dropped (%s) — next request lazy-reloads", reason
            )
            _embedder = None


def get_query_reranker() -> QueryRerankerLike:
    """Return the process-wide warm reranker, loading it on first use."""
    global _reranker, _reranker_loads
    if _reranker is not None:
        return _reranker
    with _lock:
        if _reranker is None:
            _reranker = _build_reranker()
            _reranker_loads += 1
            log.info(
                "query reranker warm-loaded (model=%s, loads=%d)",
                RERANKER_MODEL,
                _reranker_loads,
            )
    return _reranker


def drop_query_reranker(reason: str) -> None:
    """#401: pendant to drop_query_embedder — drop the warm reranker so
    the next request lazy-reloads (idle unload; the #266 failure path
    stays embedder-side). Load counters keep counting — the reload shows
    up in stats() as evidence."""
    global _reranker
    with _lock:
        if _reranker is not None:
            log.warning(
                "query reranker dropped (%s) — next request lazy-reloads", reason
            )
            _reranker = None


# --- #401 idle unload -------------------------------------------------------


def _touch() -> None:
    """Mark query/job activity "now": every query endpoint (embed/rerank)
    and the job lifecycle (process accept, job terminal) call this — the
    idle watchdog's window restarts from here. One line per call site,
    no middleware."""
    global _last_activity
    _last_activity = time.monotonic()


def idle_unload_due(
    timeout: float, busy: Callable[[], bool], *, now: float | None = None
) -> tuple[bool, float]:
    """#401 watchdog predicate: the query stack is unloadable iff
    (a) quiet (no embed/rerank/job activity) for >= timeout seconds,
    (b) no job is accepted/running (anti-thrash: an active ingest wave is
    activity, Ziel 5), and (c) no warmup is in flight. Returns
    (due, idle_seconds). ``now`` is injectable for fake-clock tests."""
    n = time.monotonic() if now is None else now
    idle = n - _last_activity
    if idle < timeout:
        return False, idle
    if busy():
        return False, idle
    if _warmup_planned and not _warmup_event.is_set():
        return False, idle
    return True, idle


def _flush_device_cache() -> None:
    """Best-effort CUDA/MPS cache flush for the unload path (#401): the
    singleton drop releases the python objects, but the torch allocator
    hands VRAM back only via empty_cache (compute_core.devices, cuda and
    mps branches). Reference/hermetic envs have no torch — the import
    failure degrades to a no-op, the drop alone stands."""
    try:
        from .compute_core.devices import empty_cache
    except ImportError:
        return
    empty_cache()


def _unload_query_models(idle: float, timeout: float) -> None:
    """#401: drop both query singletons + flush the device cache; the
    process stays alive. The first request after an unload pays the cold
    model load (tens of seconds, backend-dependent; accepted per #401,
    the lazy-load path already handles it). The two drops lock
    individually; a concurrent lazy-load interleaving between them is
    harmless (that request reloads, the next idle cycle drops again —
    idempotent, no deadlock on _lock)."""
    drop_query_embedder(f"idle {idle:.1f}s >= {timeout:g}s")
    drop_query_reranker(f"idle {idle:.1f}s >= {timeout:g}s")
    try:
        _flush_device_cache()
    except Exception:  # the weights are already dropped; the flush is best-effort
        log.exception("device cache flush after idle unload failed")
    log.info(
        "query models idle-unloaded after %.1fs quiet (timeout %gs) — "
        "process alive, next request lazy-reloads",
        idle,
        timeout,
    )


def start_idle_watchdog(busy: Callable[[], bool]) -> None:
    """#401: start the single idle-unload watchdog thread (daemon). No-op
    while the knob is 0 — existing deployments (christine, halo) get NO
    new thread until AXIOM_WORKER_IDLE_UNLOAD_SECS is set (DoD: default
    off = unchanged behavior). The busy callable is resolved per check
    (late-bound), so it follows the live store even when tests rebuild
    it. Idempotent: one thread per process; the loop re-reads the timeout
    each cycle and parks cheaply if the knob ever reads 0. reset() (tests)
    bumps the generation — the parked thread exits on its next wake, so a
    later test never shares a watchdog holding a stale busy closure."""
    if settings.get().idle_unload_seconds <= 0:
        return
    global _watchdog_started
    with _lock:
        if _watchdog_started:
            return
        _watchdog_started = True
        generation = _watchdog_generation
    try:
        threading.Thread(
            target=_idle_watchdog_loop,
            args=(busy, generation),
            daemon=True,
            name="idle-unload",
        ).start()
    except Exception:
        # A failed spawn must not disable the watchdog for the whole
        # process lifetime (the flag would block every later start), and
        # must not take the server down — the knob is an optimization.
        with _lock:
            _watchdog_started = False
        log.exception("idle-unload watchdog thread failed to start")


def _idle_watchdog_loop(busy: Callable[[], bool], generation: int) -> None:
    # A reset() bumps _watchdog_generation: a parked thread from an earlier
    # generation exits here on its next wake instead of unloading later
    # tests' singletons under a stale busy closure.
    while generation == _watchdog_generation:
        timeout = settings.get().idle_unload_seconds
        if timeout <= 0:
            # knob off: park cheap, re-read next cycle. 1 s (not 5) so a
            # generation bump (reset) is noticed within one short wait —
            # the park branch is effectively test-only (production knobs
            # are static), the shorter cycle costs nothing real.
            time.sleep(1.0)
            continue
        time.sleep(min(5.0, max(0.05, timeout / 10.0)))
        if generation != _watchdog_generation:
            # A reset() landed mid-sleep: this thread is stale — never
            # evaluate (let alone unload) with the old generation's busy
            # closure and an aged clock (review round: post-sleep recheck).
            continue
        try:
            due, idle = idle_unload_due(timeout, busy)
            if due and (_embedder is not None or _reranker is not None):
                _unload_query_models(idle, timeout)
        except Exception:  # a broken cycle must not kill the watchdog
            log.exception("idle-unload watchdog cycle failed — continuing")


def idle_status() -> dict[str, Any]:
    """#401 observability for /v1/capabilities: knob state, the ACTUAL
    per-model load state (not a declared capability), and seconds since
    the last activity mark. Lock-free plain reads — GIL-atomic; see
    warmup_status for the same rationale."""
    timeout = settings.get().idle_unload_seconds
    return {
        "enabled": timeout > 0,
        "timeout_seconds": timeout,
        "idle_seconds": round(time.monotonic() - _last_activity, 3),
        "embedder_warm": _embedder is not None,
        "reranker_warm": _reranker is not None,
    }


def stats() -> dict[str, Any]:
    """Load counters + warm flags: warm-keep evidence for tests and ops."""
    with _lock:
        return {
            "embedder_loads": _embedder_loads,
            "embedder_warm": _embedder is not None,
            "reranker_loads": _reranker_loads,
            "reranker_warm": _reranker is not None,
        }


def reset() -> None:
    """Drop singletons + warmup state. Tests only — in production a reset
    would just trigger one more lazy-load (see warm-keep tests)."""
    global _embedder, _embedder_loads, _reranker, _reranker_loads
    global _warmup_event, _warmup_planned, _warmup_failed, _last_activity
    global _watchdog_started, _watchdog_generation
    with _lock:
        _embedder = None
        _embedder_loads = 0
        _reranker = None
        _reranker_loads = 0
        _warmup_event = threading.Event()
        _warmup_planned = False
        _warmup_failed = False
        _last_activity = time.monotonic()
        # #401: parked threads exit on their next wake (generation bump);
        # clearing the flag alone would double-spawn.
        _watchdog_started = False
        _watchdog_generation += 1
