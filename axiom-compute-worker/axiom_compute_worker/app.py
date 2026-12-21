"""FastAPI application for the processor contract v1 (contract §5).

Binds to ``127.0.0.1`` by default. Processing is asynchronous: ``POST
/v1/process`` accepts 202, enqueues compute in a background thread, and the
client polls ``GET /v1/jobs/{id}``. Long Marker/model operations never hold
the request connection open.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request, Response

from . import (
    CANONICAL_NAME,
    CONTRACT_VERSION,
    DENSE_EMBEDDING_DIM,
    DENSE_EMBEDDING_MODEL,
    IMPLEMENTATION,
    RERANKER_MODEL,
    SERVICE_CLASS,
    WORKER_ROLES,
    __version__,
    deprecations,
    query_service,
)
from .compute_core import pdf_health  # type: ignore[reportMissingImports]
from .config import settings
from .job_store import Job, JobIdCollision, JobStore
from .models import (
    AckPayload,
    AckResponse,
    Capabilities,
    EmbedRequest,
    EmbedResponse,
    JobStatus,
    PreflightReport,
    ProcessAccept,
    ProcessRequest,
    RerankRequest,
    RerankResponse,
    RerankScore,
)
from .runtime import JobRuntime, Scheduler
from .validation import (
    SourceError,
    ensure_hash_matches,
    ensure_regular_readable,
    validate_content_type,
    validate_source,
)

log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup: #216 preload the query models (background) so the first real
    embed/rerank request is warm instead of paying the ~90s cold load. No-op
    in reference mode or when AXIOM_PROCESSOR_WARMUP=0."""
    query_service.start_warmup()
    # #242/#243: start the bounded admission scheduler and the retention
    # timer. The scheduler's worker pool is process-lifetime; the prune timer
    # ticks expired results away per AXIOM_PROCESSOR_RESULT_RETENTION.
    _scheduler().start()
    _ensure_prune_timer()
    # #401: the idle-unload watchdog (no-op parking loop until
    # AXIOM_WORKER_IDLE_UNLOAD_SECS is set). Late-bound busy: resolves the
    # live store per check, so it follows test-rebuilt stores too.
    query_service.start_idle_watchdog(busy=lambda: _store_impl().busy())
    yield
    # No shutdown teardown: the warm singletons are process-lifetime by design.


app = FastAPI(title="Axiom Processor (contract v1)", version=__version__, lifespan=lifespan)

# Dense-embedding dimension/model are the single source of truth in __init__
# (shared with the runner) so the capability and every chunk result agree
# (contract §6/§10).

# Registry created lazily so tests can override work_root via the settings bag.
_store: JobStore | None = None
_store_root: Path | None = None
_store_lock = threading.Lock()

# #242/#243: the single bounded admission scheduler (replaces the old
# per-job thread + semaphore pair). Created lazily against the active
# settings so tests can point each suite at its own concurrency/queue.
_scheduler_instance: Scheduler | None = None
_scheduler_cfg: tuple[int, int] | None = None
_scheduler_lock = threading.Lock()

_prune_timer: threading.Timer | None = None
_prune_lock = threading.Lock()


def _scheduler() -> Scheduler:
    global _scheduler_instance, _scheduler_cfg
    s = settings.get()
    key = (s.max_concurrent_jobs, s.admission_queue_capacity)
    with _scheduler_lock:
        if _scheduler_instance is None or _scheduler_cfg != key:
            _scheduler_instance = Scheduler(
                max_concurrent=s.max_concurrent_jobs,
                queue_capacity=s.admission_queue_capacity,
                work=_run_compute,
            )
            _scheduler_cfg = key
        return _scheduler_instance


def _ensure_prune_timer() -> None:
    """#243 retention: one background timer that periodically prunes expired
    (unacked terminal) job records from the store. Idempotent — callers may
    invoke it on every lifespan start without stacking timers."""
    global _prune_timer
    with _prune_lock:
        if _prune_timer is not None and _prune_timer.is_alive():
            return
        retention = settings.get().result_retention_seconds
        interval = min(60.0, max(1.0, retention / 4.0))

        def _tick() -> None:
            store = _store_impl()
            store.prune_expired(settings.get().result_retention_seconds)
            _ensure_prune_timer()  # reschedule for the next tick

        _prune_timer = threading.Timer(interval, _tick)
        _prune_timer.daemon = True
        _prune_timer.start()


def _store_impl() -> JobStore:
    global _store, _store_root
    s = settings.get()
    with _store_lock:
        # Rebuild when the active work root changes (tests point each suite at
        # an isolated root; a real server loads config once on startup).
        if _store is None or _store_root != s.work_root:
            _store = JobStore(s.work_root)
            _store_root = s.work_root
            # W1 liveness: re-enqueue any non-terminal jobs recovered from a
            # previous (crashed) process so accepted work is not stranded.
            # Runs exactly once per freshly built store.
            for j in list(_store._jobs.values()):
                _relaunch_if_needed(j)
        return _store


def _capabilities() -> Capabilities:
    s = settings.get()
    warm = query_service.warmup_status()
    return Capabilities(
        contract_versions=[CONTRACT_VERSION],
        processor={"name": "axiom-python-marker", "version": __version__},
        formats=["application/pdf", "application/epub+zip"],
        features={
            "markdown": True,
            "page_locators": True,
            "section_hierarchy": True,
            "images": False,
            "dense_embeddings": True,
            "sparse_embeddings": True,
            "entities": True,
            "entity_relationships": True,
            # #230: capability is declared when the flag exists; the
            # per-job gate stays processing.extract_image_captions.
            "image_captions": True,
            "query_embedding": True,
            "reranking": True,
            "pdf_preflight": True,  # #175: /v1/pdf/preflight reads PDF bytes → quality gate
        },
        models={
            "dense_embedding": {"name": DENSE_EMBEDDING_MODEL, "dimensions": DENSE_EMBEDDING_DIM},
            "entity_extraction": {"name": "reference-gliner"},
            "relationship_extraction": {"name": "reference-mrebel"},
            "query_embedding": {"name": DENSE_EMBEDDING_MODEL, "dimensions": DENSE_EMBEDDING_DIM},
            "reranking": {"name": RERANKER_MODEL},
        },
        limits={
            "max_concurrent_jobs": s.max_concurrent_jobs,
            "max_source_bytes": 2_147_483_648,
            "max_query_texts": s.max_query_texts,
            "rerank_max_texts": s.rerank_max_texts,
        },
        # #216 honest readiness: models_warmed is the ACTUAL load state, not
        # a declared capability. The RAG's runner-roles probe reads it to
        # distinguish a genuinely-warm runner from one still preloading.
        warmup_enabled=warm["warmup_enabled"],
        models_warmed=warm["models_warmed"],
        # Canonical identity (ADR 0001 §5, #296) — additive; ``instance``
        # names the serving host so a fleet of compute workers is
        # distinguishable in capability snapshots.
        canonical_name=CANONICAL_NAME,
        service_class=SERVICE_CLASS,
        implementation=IMPLEMENTATION,
        roles=list(WORKER_ROLES),
        instance=socket.gethostname(),
        deprecations=deprecations.counts(),
        # #401 idle-unload observability: knob state, actual per-model load
        # state, and seconds since the last activity mark — operators verify
        # the mechanism from outside without GPU introspection.
        idle_unload=query_service.idle_status(),
    )


def _iso() -> str:
    import datetime

    # Deliberately timezone.utc (not datetime.UTC): the runner targets
    # Python 3.11, where datetime.UTC does not exist yet.
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _status_payload(job: Job) -> dict[str, Any]:
    return {
        "contract_version": CONTRACT_VERSION,
        "job_id": job.job_id,
        "status": job.status,
        "stage": job.stage,
        "progress": job.progress or {"completed_units": 0, "total_units": 0, "unit": ""},
        # #225 early-commit visibility: operators and the E2E can see that
        # a partial result is already committed (chunks/embeddings safe)
        # even while a late stage is still running or has failed.
        "partial_result_available": bool(job.partial and job.result),
        "error": job.error,
        "started_at": _iso() if job.created_at else None,
        "updated_at": _iso() if job.updated_at else None,
        "completed_at": _iso() if job.status == "completed" else None,
    }


# --- shared helpers ------------------------------------------------------


def _raise_source(exc: SourceError) -> HTTPException:
    log.warning("source rejected: %s (%s)", exc.message, exc.code)
    return HTTPException(status_code=422, detail=exc.message)


def _query_reject(code: str, message: str) -> HTTPException:
    """Uniform 422 for query-endpoint guard violations (#131/#132)."""
    log.warning("query rejected: %s (%s)", message, code)
    return HTTPException(status_code=422, detail={"code": code, "message": message})


def _contract_guard(version: str) -> None:
    if version != CONTRACT_VERSION:
        raise _query_reject(
            "CONTRACT_VERSION_UNSUPPORTED",
            f"contract_version {version!r} is not supported "
            f"(expected {CONTRACT_VERSION!r})",
        )


def _validate_request(req: ProcessRequest) -> Path:
    """Validate source policy; returns the readable path or raises.

    HTTP-ONLY precedence (owner ruling, precision-wave post-mortem):
      1. source_url set — stream-download into a temp dir under the work
         root and run the SAME integrity gates on the downloaded bytes.
         Remote delivery is the contract path; a Mac storage path is never
         filesystem-probed inside a carrier container.
      2. else local_path under ALLOWED_SOURCE_ROOTS (fixture/co-located
         deliveries only), readable, hash ok — local mode.
      3. else SOURCE_URL_MISSING — the loud policy death: remote delivery
         is not configured for this runner, and the local path is outside
         its allowed roots. Never the confusing SOURCE_NOT_FOUND shape
         that cost the precision wave 130 jobs in minutes.
    """
    s = settings.get()
    cf = req.attachment.content_type
    validate_content_type(cf, ("application/pdf", "application/epub+zip"))
    if req.attachment.source_url:
        return _download_source(req)
    try:
        return validate_source(
            req.attachment.local_path,
            cf,
            req.attachment.content_hash,
            s.allowed_source_roots,
            ("application/pdf", "application/epub+zip"),
        )
    except SourceError:
        raise SourceError(
            "SOURCE_URL_MISSING",
            f"remote delivery not configured: source_url is empty and local "
            f"path {req.attachment.local_path!r} is not under this runner's "
            f"allowed roots — configure AXIOM_PROCESSOR_SOURCE_BASE_URL/"
            f"SOURCE_SECRET on the dispatcher (runbook §2.2)",
        ) from None


class _TransportError(Exception):
    """#250: Errno-60-class transport failure worth an internal retry."""

    def __init__(self, cause: BaseException):
        super().__init__(str(cause))
        self.cause = cause


def _is_transport_failure(err: BaseException) -> bool:
    """Classify the narrow Errno-60 class: transport timeouts/resets.
    URLError reasons are unwrapped; HTTPError and refused connections are
    deliberately NOT in this class (a 5xx or dead port is not the
    starvation this retry ladder exists for)."""
    import errno
    import socket

    reason = err
    if isinstance(err, urllib.error.URLError) and err.reason is not None:
        reason = err.reason
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return True
    if isinstance(reason, ConnectionError) and not isinstance(
        reason, urllib.error.HTTPError
    ):
        return True
    return isinstance(reason, OSError) and reason.errno in (
        errno.ETIMEDOUT,
        errno.ECONNRESET,
        errno.EPIPE,
        errno.ECONNABORTED,
    )


def _socket_of(r: Any):
    """#250 hard-budget review: encapsulated access to the response's
    underlying socket — urllib exposes it as r.fp.raw._sock (py3.11 http
    client), but that is private API. Any AttributeError/lookup miss just
    returns None and the read loop falls back to its urlopen-time socket
    timeout (bounded, just coarser)."""
    try:
        return r.fp.raw._sock
    except AttributeError:
        return None


def _download_attempt(
    url: str, dest: Path, deadline: float, budget: float, cap: int
) -> None:
    """One streaming download attempt. Raises SourceError for budget /
    size-cap / HTTP-status deaths and _TransportError for the retryable
    Errno-60 class (#250).

    Hard budget: the socket timeout is opened at the REMAINING budget and
    re-armed to the remaining deadline before every read — a hanging read
    at the deadline edge can block at most until the deadline, never
    budget seconds past it."""
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SourceError(
                "SOURCE_NOT_FOUND",
                f"source_url download exceeded {budget:.0f}s budget",
            )
        # Floor 50ms, NOT 1s: with 100ms of budget left the connect must
        # not run a full second past the deadline (#250 review r3). The
        # floor only guards settimeout(0) == blocking mode.
        with urllib.request.urlopen(url, timeout=max(0.05, remaining)) as r:
            if r.status != 200:
                raise SourceError(
                    "SOURCE_NOT_FOUND",
                    f"source_url returned HTTP {r.status}",
                )
            sock = _socket_of(r)
            # read1 (one raw read max) instead of read: a full read(n)
            # aggregates internally in BufferedReader and would ignore the
            # per-read socket re-arm below — the hard-budget review caught
            # exactly that (a hanging read blocked budget seconds PAST the
            # deadline because the re-arm never ran mid-read).
            read_chunk = getattr(r, "read1", None) or r.read
            with open(dest, "wb") as f:
                total = 0
                next_progress = time.monotonic() + 10.0
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise SourceError(
                            "SOURCE_NOT_FOUND",
                            f"source_url download exceeded {budget:.0f}s budget "
                            f"(got {total} bytes of cap {cap})",
                        )
                    if sock is not None:
                        try:
                            sock.settimeout(remaining)
                        except OSError:
                            sock = None  # socket closed mid-loop: coarse mode
                    chunk = read_chunk(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > cap:
                        raise SourceError(
                            "SOURCE_NOT_FOUND",
                            f"source_url exceeded size cap {cap}",
                        )
                    f.write(chunk)
                    now = time.monotonic()
                    if now >= next_progress:
                        # #250: the next timeout must be diagnosable from the
                        # runner log — bytes vs budget, not a bare errno.
                        log.info(
                            "source download: %d bytes (%.0f%% of cap %d), "
                            "%.0fs of %.0fs budget left",
                            total, 100.0 * total / max(cap, 1), cap,
                            deadline - now, budget,
                        )
                        next_progress = now + 10.0
    except _TransportError:
        raise
    except SourceError:
        raise
    except Exception as err:  # urllib/socket errors
        if _is_transport_failure(err) and time.monotonic() < deadline:
            # A timeout AT/AFTER the deadline is budget exhaustion, not a
            # retryable transport blip (the socket backstop fires with the
            # same TimeoutError shape) — #250 acceptance: budget deaths
            # must carry the budget reason.
            raise _TransportError(err) from err
        if _is_transport_failure(err):
            raise SourceError(
                "SOURCE_NOT_FOUND",
                f"source_url download exceeded {budget:.0f}s budget",
            ) from err
        raise SourceError(
            "SOURCE_NOT_FOUND", f"source_url download failed: {err}"
        ) from err


def _download_source(req: ProcessRequest) -> Path:
    """Stream source_url into work_root/.incoming/<uuid>/ and gate it."""
    s = settings.get()
    att = req.attachment
    if not att.source_url:
        raise SourceError("SOURCE_NOT_FOUND", "no source_url configured")
    scheme = urlparse(att.source_url).scheme.lower()
    if scheme not in ("http", "https"):
        # Hard stop before urlopen: file:// (and every other scheme) must
        # never reach the opener, regardless of the hash gate.
        raise SourceError(
            "SOURCE_NOT_FOUND", f"unsupported source_url scheme {scheme!r}"
        )
    incoming = s.work_root / ".incoming" / uuid.uuid4().hex
    incoming.mkdir(parents=True, exist_ok=True)
    suffix = Path(att.filename or "").suffix or ".bin"
    dest = incoming / f"source{suffix}"
    # Total budget (not per-socket-op) and a byte cap: the deadline loop below
    # enforces both against a slow-drip or oversized sender.
    # #250: the budget spans ALL internal attempts — a retry never buys
    # extra wall-clock beyond what the operator granted.
    budget = s.source_download_timeout
    cap = att.size_bytes if att.size_bytes > 0 else 2_147_483_648
    deadline = time.monotonic() + budget
    # #250: internal retries with backoff for the Errno-60 class. A transient
    # starvation under full local compute must not burn a full job attempt
    # (which reloads the model stacks). Deliberately narrow: only transport
    # timeouts/resets retry — budget exhaustion, size cap, HTTP status and
    # the integrity gates stay single-shot and honest.
    max_attempts = 3
    backoff_s = 1.0
    last_transport_err: Exception | None = None
    attempts_run = 0  # the REAL count (budget may end the ladder early)
    for attempt in range(1, max_attempts + 1):
        attempts_run = attempt
        try:
            _download_attempt(att.source_url, dest, deadline, budget, cap)
            last_transport_err = None
            break
        except SourceError:
            # Budget exhaustion / size cap / HTTP status: honest single-shot
            # death — cleanup, no retry (the operator's budget was spent).
            shutil.rmtree(incoming, ignore_errors=True)
            raise
        except _TransportError as err:
            last_transport_err = err.cause
            if attempt < max_attempts and time.monotonic() + backoff_s < deadline:
                log.warning(
                    "source download attempt %d/%d failed (%s) — retrying "
                    "in %.1fs (budget %.0fs)",
                    attempt, max_attempts, err.cause, backoff_s, budget,
                )
                time.sleep(backoff_s)
                backoff_s *= 2.0
                continue
            break  # out of retries or budget: fall through to the loud death
    if last_transport_err is not None:
        shutil.rmtree(incoming, ignore_errors=True)
        log.warning(
            "source download failed after %d attempt%s (%s) — giving up",
            attempts_run, "" if attempts_run == 1 else "s", last_transport_err,
        )
        raise SourceError(
            "SOURCE_NOT_FOUND",
            f"source_url download failed after {attempts_run} "
            f"attempt{'' if attempts_run == 1 else 's'}: "
            f"{last_transport_err}",
        ) from last_transport_err
    # Same integrity gates as local sources — the hash gate makes no trust
    # assumption about transport.
    try:
        path = ensure_regular_readable(dest)
        ensure_hash_matches(path, att.content_hash)
    except SourceError as exc:
        shutil.rmtree(incoming, ignore_errors=True)
        if exc.code == "SOURCE_HASH_MISMATCH":
            # Deliberately generic: no actual-hash echo for remote pulls
            # (the detailed message stays a local-mode diagnostic).
            raise SourceError(
                "SOURCE_HASH_MISMATCH",
                "downloaded source failed the content hash gate",
            ) from exc
        raise
    return path


def _finalize_source(src: Path, job: Job, deduplicated: bool) -> None:
    """Move a downloaded temp source into the job's work dir (accept) or
    drop it (dedup/collision). Local sources pass through untouched. Raises
    OSError on staging failure (caller maps to 422; the accepted job then
    fails cleanly at compute on the missing source)."""
    # Anchored: downloads land exactly at work_root/.incoming/<uuid>/source*;
    # a local source can never live there, and a dir merely NAMED .incoming
    # deeper in a tree no longer matches.
    if src.parent.parent != settings.get().work_root / ".incoming":
        return  # local mode — nothing to finalize
    if deduplicated:
        try:
            shutil.rmtree(src.parent, ignore_errors=True)
        except OSError:
            log.warning("failed to drop dedup temp source %s", src.parent)
        return
    work = job.path / "work"
    work.mkdir(parents=True, exist_ok=True)
    dest = work / src.name
    try:
        shutil.move(str(src), dest)
    finally:
        shutil.rmtree(src.parent, ignore_errors=True)
    # The compute pipeline reads local_path — point it at the pulled file and
    # persist immediately: a crash before the first set_status must not leave
    # an accepted job pointing at the original (invalid) path.
    job.request["attachment"]["local_path"] = str(dest)
    job.save()


# --- background compute --------------------------------------------------


def _run_compute(runtime: JobRuntime) -> None:
    """Compute for one job, run inside the job's worker thread by the
    Scheduler. ``runtime`` carries the job_id and, on the real backend, the
    live conversion subprocess handle so cancel can reach it (#242)."""
    from .runner import compute

    job = _store_impl().get(runtime.job_id)
    if job is None:
        log.warning("job %s vanished from store before compute", runtime.job_id)
        return
    # #242: cancel must survive the queue — a job settled to cancelled before
    # its compute turn must not spend a slot (and create work dirs / spawn a
    # real subprocess) just to be reverted. Honor the store's terminal state
    # and the runtime flag; never compute a cancelled job.
    if runtime.cancelled or (job is not None and job.status == "cancelled"):
        return
    try:
        work_dir = job.path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)

        def _advance(stage: str) -> None:
            # Live stage for GET /v1/jobs (§9): compute reports progress,
            # the store keeps the job visible as running.
            _store_impl().set_status(job, "running", stage=stage)

        def _progress(completed: int, total: int, unit: str) -> None:
            # #225: §9 progress for long-running stage loops — throttled
            # to every 10th unit (or the last) so the disk write per
            # batch stays cheap even for 400+ chunk books.
            if completed % 10 == 0 or completed >= total:
                _store_impl().set_progress(job, completed, total, unit)

        def _commit(result: dict) -> None:
            # #225 early-commit: chunks/embeddings/entities persist
            # BEFORE the relationships stage runs; a late-stage abort
            # leaves this snapshot retrievable.
            _store_impl().set_partial(job, result)

        _store_impl().set_status(job, "running", stage="validate_source")
        result = compute(
            job.request,
            work_dir,
            set_stage=_advance,
            commit=_commit,
            set_progress=_progress,
            runtime=runtime,
        )
        _store_impl().set_result(job, result)
    except SourceError as exc:
        _store_impl().set_error(
            job, exc.code, exc.message, retryable=False, stage="convert"
        )
    except Exception as exc:
        log.exception("job %s failed during compute", job.job_id)
        _store_impl().set_error(
            job, "INTERNAL_ERROR", str(exc), retryable=True, stage="convert"
        )
    finally:
        # #401: a terminal job event is activity — the idle window starts at
        # the WAVE's end, so a following job never hits a mid-wave unload.
        query_service._touch()


# --- endpoints -----------------------------------------------------------


@app.get("/v1/health")
def health():
    """Liveness + honest warmup readiness (#216). While a real-model preload
    is still in flight the runner reports 503 warming so a #207 health probe
    treats it as not-yet-available; once the preload finishes (ok or fail) it
    goes green — a merely-warming runner is never skipped forever. Reference
    mode (nothing to warm) is always green."""
    st = query_service.warmup_status()
    if st["warmup_enabled"] and not st["warmup_finished"] and not st["models_warmed"]:
        # 503 while the real-model preload is in flight. Plain Response (no
        # extra import): a JSON body with the warming state.
        return Response(
            content="""{"status":"warming","models_warmed":false}""",
            status_code=503,
            media_type="application/json",
        )
    return {"status": "ok", "models_warmed": st["models_warmed"]}


@app.get("/v1/capabilities")
def capabilities() -> Capabilities:
    return _capabilities()


def _artifacts_expired() -> HTTPException:
    """#126 replay-after-ack: terminal refusal for a resubmit that dedups onto
    an ACKed job — the stored result is still dedupable (§19.2), but its
    artifacts died with the ACK (§15/§19.10). Handing the result back would
    send the dispatcher into an artifact-404 retry wall."""
    return HTTPException(
        status_code=409,
        detail={
            "code": "ARTIFACTS_EXPIRED",
            "message": (
                "job was acknowledged; result artifacts are gone "
                "(contract §15/§19.10). Re-enqueue with a fresh "
                "idempotency key (force_rebuild) to recompute."
            ),
            "retryable": False,
        },
    )


def _admission_reject() -> HTTPException:
    """#243: the bounded admission queue is full. Refuse explicitly (503 with
    a retry hint) instead of silently spawning unbounded work — the caller
    retries on backoff when a slot frees."""
    return HTTPException(
        status_code=503,
        detail={
            "code": "QUEUE_FULL",
            "message": (
                "compute admission queue is full; retry after a compute slot "
                "frees (Retry-After hint)"
            ),
            "retryable": True,
        },
    )


def _adopt_requested_job_id(job: Job, requested_id: str) -> str | None:
    """Re-key a dedup match onto the requested job_id (#271 P1).

    Returns the previous id when it differed, else None. See
    ``JobStore.rekey`` for why the directory is not moved and why the runner
    must answer under the requested id.

    A concurrent POST that took the requested id with a different key is the
    same collision ``get_or_create`` already refuses; surface it as a 409
    rather than an uncaught 500.
    """
    if job.job_id == requested_id:
        return None
    previous = job.job_id
    try:
        _store_impl().rekey(job, requested_id)
    except JobIdCollision as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    _scheduler().rekey(previous, requested_id)
    log.info(
        "dedup: adopted requested job_id %s (was %s)", requested_id, previous
    )
    return previous


@app.post("/v1/process", status_code=202)
def process(body: ProcessRequest) -> dict[str, Any]:
    # #401: an incoming /v1/process is activity — the idle timer restarts
    # (anti-thrash: a chain-poll wave must not meet an unloading worker).
    query_service._touch()
    # Plain def (not async): source validation may download tens of MB
    # synchronously — the event loop must never block on it.
    store = _store_impl()
    job_dir = store.work_root / body.job_id
    candidate = Job(
        job_id=body.job_id,
        idempotency_key=body.idempotency_key,
        request=body.model_dump(),
        path=job_dir,
    )

    # Dedup/collision short-circuit BEFORE any download: a retried submit
    # must not pull the source again, and a job_id collision must 409
    # before spending the bandwidth (contract §8/§9 idempotency).
    existing = store.find_by_idempotency(body.idempotency_key)
    prior = store.get(body.job_id)
    if existing is not None or prior is not None:
        if prior is not None and prior.idempotency_key != body.idempotency_key:
            raise HTTPException(
                status_code=409,
                detail=f"job {body.job_id} already exists with a different idempotency key",
            )
        job, _ = store.get_or_create(candidate)  # returns the existing job
        if job.acked:
            raise _artifacts_expired()
        previous = _adopt_requested_job_id(job, body.job_id)
        _relaunch_if_needed(job, on_resubmit=True)
        return ProcessAccept(
            contract_version=CONTRACT_VERSION,
            job_id=body.job_id,
            status=job.status,
            deduplicated=True,
            deduplicated_job_id=previous,
        ).model_dump()

    # #243 admission gate: refuse a NEW job before paying for source
    # validation/download when the bounded compute queue is already full —
    # an explicit 503, never a silent thread-spawn. (Dedup path above skips
    # this: a resubmitted job was already admitted.)
    if not _scheduler().accepting():
        raise _admission_reject()

    # Validate the request and source *before* accepting. For source_url
    # delivery this downloads + hash-gates the bytes into a temp dir.
    try:
        src_path = _validate_request(body)
    except SourceError as exc:
        raise _raise_source(exc) from exc

    try:
        job, deduplicated = store.get_or_create(candidate)
    except JobIdCollision as exc:
        # job_id taken with a different idempotency key: refuse, do not clobber.
        # (Race window: created between the short-circuit above and here.)
        _finalize_source(src_path, candidate, deduplicated=True)  # drop temp
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    # Downloaded source: stage into the job's work dir (dies with ACK's
    # remove_work) or drop it when this POST deduplicated onto an existing job.
    try:
        _finalize_source(src_path, job, deduplicated)
    except OSError as exc:
        raise HTTPException(
            status_code=422, detail=f"source staging failed: {exc}"
        ) from exc

    if deduplicated:
        if job.acked:
            # Same seam as the short-circuit above: this POST lost the
            # find-by-key race but still deduped onto an ACKed job.
            raise _artifacts_expired()
        previous = _adopt_requested_job_id(job, body.job_id)
        # Dedup (W1 liveness): if the matched job recovered to `accepted`
        # after a restart and has no live compute thread, relaunch it so a
        # restart does not permanently strand accepted work (invariant #10).
        _relaunch_if_needed(job, on_resubmit=True)
        return ProcessAccept(
            contract_version=CONTRACT_VERSION,
            job_id=body.job_id,
            status=job.status,
            deduplicated=True,
            deduplicated_job_id=previous,
        ).model_dump()

    # #243: the authoritative admission point (closes the check/put race
    # with concurrent POSTs). If a concurrent fill beat us to the last slot,
    # undo the just-staged job and refuse loudly — never leave an accepted
    # job with no compute owner.
    if not _launch_compute(job):
        store.remove(job.job_id)  # drop the stranded accepted record + work dir
        raise _admission_reject()

    return ProcessAccept(
        contract_version=CONTRACT_VERSION,
        job_id=job.job_id,
        status="accepted",
        deduplicated=False,
    ).model_dump()


def _launch_compute(job: Job) -> bool:
    """Admit a non-terminal job to the compute scheduler (#243).

    Returns True if the job was enqueued (or is already tracked), False if the
    bounded admission queue is full — the caller must then refuse the accept
    with an explicit 429/503 rather than silently spawning work.
    """
    sch = _scheduler()
    if sch.is_relevant(job.job_id):
        return True  # already queued/running; idempotent accept
    rt = JobRuntime(job.job_id, work=_run_compute)
    return sch.submit(rt)


def _relaunch_if_needed(job: Job, *, on_resubmit: bool = False) -> None:
    """Re-enqueue compute for a recovered non-terminal job with no live owner.

    A job recovered from disk after a restart is `accepted` with no compute
    owner; without relaunch it would strand forever (W1). Startup recovery
    and dedup resubmits route through here so the work is picked up exactly
    once.

    #369: a `cancelled` entry relaunches ONLY from a resubmit
    (``on_resubmit=True`` — the dedup path). The dispatcher cancels a job
    when its no-progress watchdog walks away (orphan compute stop); the
    claim scan then evicts and the reclaim resubmits under the SAME
    idempotency key. Without the relaunch that resubmit would dedup onto
    the dead cancelled entry and the poll loop would see a terminal
    "cancelled" — the retry the eviction policy promised would silently
    degrade to a cancel. Startup recovery NEVER relaunches cancelled
    entries: an operator-cancelled job is terminal by intent, and the DB
    row never gets claimed again — recomputing it after every restart
    would burn GPU with no consumer (the exact class #369 closes).
    """
    statuses = ("accepted", "running", "cancelled") if on_resubmit else ("accepted", "running")
    if job.status not in statuses:
        return
    if _scheduler().is_relevant(job.job_id):
        return  # already queued/running
    if job.status == "running" or (on_resubmit and job.status == "cancelled"):
        # A prior owner died mid-run (or, on resubmit, the dispatcher's
        # watchdog cancelled the job); demote to accepted before relaunch
        # so we do not double-count and set_status transitions stay valid.
        # Cancelled needs the explicit reset — set_status's
        # cancellation-wins guard blocks resurrection by design.
        if job.status == "running":
            _store_impl().set_status(job, "accepted", stage="")
        else:
            _store_impl().reset_for_relaunch(job)
    _launch_compute(job)


@app.get("/v1/jobs/{job_id}", response_model=JobStatus)
def job_status(job_id: str) -> dict[str, Any]:
    job = _store_impl().get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"unknown job {job_id}")
    return _status_payload(job)


@app.get("/v1/jobs/{job_id}/result")
def job_result(job_id: str) -> Response:
    job = _store_impl().get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"unknown job {job_id}")
    if job.status != "completed" or not job.result:
        raise HTTPException(status_code=409, detail=f"job {job_id} not completed")
    return Response(
        content=__import__("json").dumps(job.result),
        media_type="application/vnd.axiom.processor-result+json",
    )


@app.get("/v1/jobs/{job_id}/artifacts/{artifact_ref}")
def job_artifact(job_id: str, artifact_ref: str) -> Response:
    job = _store_impl().get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"unknown job {job_id}")
    if job.status != "completed" or not job.result:
        raise HTTPException(status_code=409, detail=f"job {job_id} not completed")

    artifacts = job.result.get("artifacts", []) or []
    match = next((a for a in artifacts if a.get("ref") == artifact_ref), None)
    if match is None:
        raise HTTPException(status_code=404, detail=f"unknown artifact {artifact_ref}")

    if artifact_ref == "markdown":
        md = job.path / "work" / "markdown.md"
        if not md.exists():
            raise HTTPException(status_code=404, detail="artifact file missing")
        data = md.read_bytes()
    else:
        art = job.path / "work" / "artifacts" / artifact_ref
        if not art.exists():
            raise HTTPException(status_code=404, detail="artifact file missing")
        data = art.read_bytes()

    return Response(
        content=data,
        media_type=match.get("media_type", "application/octet-stream"),
    )


@app.post("/v1/jobs/{job_id}/cancel")
def job_cancel(job_id: str) -> dict[str, Any]:
    store = _store_impl()
    job = store.get(job_id)
    # #401: a cancel is activity — the idle timer restarts (a cancel → eviction resubmit must not meet an unloaded stack).
    query_service._touch()
    if job is None:
        raise HTTPException(status_code=404, detail=f"unknown job {job_id}")

    # Cancel is cooperative and idempotent (contract §17). It must NOT
    # overwrite an already-terminal job: a late cancel on a completed/failed
    # job would discard a valid result (mirrors the cancelled-guard in
    # set_result/set_error). Return the current status unchanged.
    if job.status in ("completed", "failed", "cancelled"):
        return {
            "contract_version": CONTRACT_VERSION,
            "job_id": job_id,
            "status": job.status,
        }

    # #242: cancel reaches the REAL subprocess. The job runtime terminates the
    # registered conversion process tree (SIGTERM -> bounded reap -> SIGKILL)
    # on a daemon reaper so this endpoint returns immediately while the work
    # stops within seconds. Reference/in-process compute has no child to kill;
    # the store status flip below is the cooperative signal it observes.
    rt = _scheduler().get(job_id)
    if rt is not None:
        rt.cancel()

    store.set_status(job, "cancelled", stage="")
    return {
        "contract_version": CONTRACT_VERSION,
        "job_id": job_id,
        "status": "cancelled",
    }


@app.post("/v1/jobs/{job_id}/ack")
def job_ack(job_id: str, body: AckPayload) -> AckResponse:
    store = _store_impl()
    job = store.get(job_id)
    # Idempotent: a repeated ack after cleanup is still a successful ack.
    tomb = store.get_acked(job_id)
    if job is None and tomb is None:
        raise HTTPException(status_code=404, detail=f"unknown job {job_id}")
    # Contract §15: ack authorizes removal of temp output ONLY after the
    # result is committed. Refuse to touch a running/accepted job's work dir
    # (W3): an early ack on an in-flight job would rmtree the live compute
    # output. Return acked-but-noop; the caller may re-ack after completion.
    if (
        job is not None
        and body.persisted
        and not job.acked
        and job.status == "completed"
    ):
        store.mark_acked(job)
        store.remove_work(job_id)  # temp compute output + artifacts, not the record
    return AckResponse(contract_version=CONTRACT_VERSION, job_id=job_id, status="acked")


# --- query endpoints (epic #130, contract §7a additive v1) -----------------


@app.post("/v1/embed", response_model_exclude_none=True)
def embed_queries(body: EmbedRequest) -> EmbedResponse:
    """Query-embedding endpoint (#131): dense BGE-M3 vectors for query texts.

    response_model_exclude_none keeps the response §7a-clean on the dense-only
    path: "sparse" is present ONLY when the request asked include_sparse
    (no "sparse": null).

    Plain def (not async): the model call is compute-bound and runs in the
    threadpool, same rationale as POST /v1/process. The embedder is the
    process-wide warm singleton (query_service): lazy-load on first request,
    warm-keep afterwards — the whole point of the low-latency budget.
    """
    _contract_guard(body.contract_version)
    # #216: wait out the startup warmup so the FIRST real request is served
    # warm (no ~90s cold load in-band). No-op when no warmup is in scope.
    query_service.await_warmup()
    # #401: the request itself is activity — the idle timer restarts.
    # Placed AFTER the guards: only a request that clears validation
    # counts as query activity (unlike /v1/process, which touches
    # pre-validation — see its comment there).
    query_service._touch()
    s = settings.get()
    cap = s.max_query_texts
    limit = cap if body.max_texts is None else body.max_texts
    if not 1 <= limit <= cap:
        raise _query_reject(
            "MAX_TEXTS_INVALID",
            f"max_texts must be between 1 and the server cap {cap}",
        )
    if not body.texts:
        raise _query_reject("QUERY_TEXTS_EMPTY", "texts must not be empty")
    if any(not t.strip() for t in body.texts):
        raise _query_reject("QUERY_TEXT_BLANK", "texts must not contain blank strings")
    if len(body.texts) > limit:
        raise _query_reject(
            "QUERY_TEXTS_TOO_MANY",
            f"{len(body.texts)} texts exceed the limit {limit}",
        )

    sparse_maps = None
    embedder = query_service.get_query_embedder()
    try:
        if body.include_sparse:
            vectors, sparse_maps = embedder.embed_queries_with_sparse(body.texts)
        else:
            vectors = embedder.embed_queries_dense(body.texts)
    except Exception:
        # #266: a failing warm singleton (e.g. broken model state) must not
        # stay resident — drop it so the NEXT request lazy-reloads fresh
        # instead of replaying the same broken state. This request still
        # fails loudly (re-raise).
        query_service.drop_query_embedder("embed batch failure")
        raise
    if sparse_maps is not None and len(sparse_maps) != len(body.texts):
            raise HTTPException(
                status_code=500,
                detail={
                    "code": "EMBEDDING_SHAPE_MISMATCH",
                    "message": "sparse count disagrees with the input text count",
                },
            )
    # Model output must agree with the declared capability (contract §6):
    # drift surfaces loudly here instead of poisoning the vector space the
    # OS index lives in (silent zeros would break cosine search subtly).
    if len(vectors) != len(body.texts) or any(
        len(v) != DENSE_EMBEDDING_DIM for v in vectors
    ):
        raise HTTPException(
            status_code=500,
            detail={
                "code": "EMBEDDING_SHAPE_MISMATCH",
                "message": (
                    "embedding model returned a shape that disagrees with "
                    f"the declared capability (expected {DENSE_EMBEDDING_DIM} dims)"
                ),
            },
        )
    return EmbedResponse(
        contract_version=CONTRACT_VERSION,
        model=DENSE_EMBEDDING_MODEL,
        dimensions=DENSE_EMBEDDING_DIM,
        embeddings=vectors,
        sparse=sparse_maps,
    )


@app.post("/v1/rerank")
def rerank_texts(body: RerankRequest) -> RerankResponse:
    """Cross-encoder rerank endpoint (#132): sigmoid scores for
    (query, candidate) pairs, sorted descending, truncated to top_n.

    Same warm-singleton discipline as /v1/embed (query_service). Plain def:
    the model call is compute-bound and runs in the threadpool.
    """
    _contract_guard(body.contract_version)
    # #216: same as /v1/embed — block on the background preload so the first
    # real rerank is warm.
    query_service.await_warmup()
    # #401: same placement as /v1/embed — activity only after validation
    # (a guard-rejected junk request must not pin VRAM).
    query_service._touch()
    s = settings.get()
    if not body.query.strip():
        raise _query_reject("RERANK_QUERY_EMPTY", "query must not be blank")
    if not body.texts:
        raise _query_reject("RERANK_TEXTS_EMPTY", "texts must not be empty")
    if any(not t.strip() for t in body.texts):
        raise _query_reject("RERANK_TEXT_BLANK", "texts must not contain blank strings")
    if len(body.texts) > s.rerank_max_texts:
        raise _query_reject(
            "RERANK_TEXTS_TOO_MANY",
            f"{len(body.texts)} texts exceed the server cap {s.rerank_max_texts}",
        )
    if body.top_n < 1:
        raise _query_reject("RERANK_TOP_N_INVALID", "top_n must be >= 1")

    # Archive semantics: top_n slices the ranking (results[:top_n]) — a
    # top_n above len(texts) returns everything instead of 422ing the
    # default top_n=10 for small candidate sets.
    ranked = query_service.get_query_reranker().rerank(
        body.query, body.texts, top_n=min(body.top_n, len(body.texts))
    )
    # Self-check mirrors /v1/embed: the model layer must return one score per
    # input text in the wrapper's contract shape, or the endpoint fails loudly.
    if (
        len(ranked) != min(body.top_n, len(body.texts))
        or len({e["index"] for e in ranked}) != len(ranked)
        or any(e["index"] < 0 or e["index"] >= len(body.texts) for e in ranked)
    ):
        raise HTTPException(
            status_code=500,
            detail={
                "code": "RERANK_SHAPE_MISMATCH",
                "message": "reranker returned an invalid ranking shape",
            },
        )
    return RerankResponse(
        contract_version=CONTRACT_VERSION,
        model=RERANKER_MODEL,
        scores=[RerankScore(**e) for e in ranked],
    )


@app.post("/v1/pdf/preflight", response_model=PreflightReport)
async def pdf_preflight(request: Request):
    """#175 quality gate BEFORE chunking: takes a PDF as raw bytes
    (Content-Type: application/pdf), runs the read-only pdf_health.analyze_pdf
    metrics (text layer, page density, blank/image-only series, label/folio
    anomalies) and returns the structured report. NO repair, no upstream
    mutation — diagnosis only. `ok=false` flags a job for the repair/skip
    policy. Body = the PDF bytes (raw), not a wrapper/envelope.

    #292: analyze_pdf opens with the fail-closed scan pre-check — a huge
    textless scan (Bartscher class: 658 p, 192 MB) is classified in
    milliseconds from a 5-page sample, before any client budget can
    expire; "cannot measure" may advisory-skip QUALITY gates, never the
    scan classification. Large-but-texty PDFs run the full measurement
    (the dispatcher's preflight budget scales with page count).
    """
    data = await request.body()
    if not data:
        raise _query_reject("PREFLIGHT_EMPTY", "no document bytes in request body")

    s = settings.get()
    work = s.work_root / "preflight"
    work.mkdir(parents=True, exist_ok=True)
    # #220: the gate serves BOTH formats — PDF bytes (application/pdf) run
    # pdf_health, EPUB bytes (application/epub+zip) run epub_health incl.
    # the external epubcheck conformance stage. Same Rot→Skip→Repair
    # policy, same report shape (details mirrors the respective analyzer).
    is_epub = "epub" in (request.headers.get("content-type") or "").lower()
    suffix = ".epub" if is_epub else ".pdf"
    tmp = work / f"preflight-{uuid.uuid4().hex}{suffix}"
    try:
        tmp.write_bytes(data)
        if is_epub:
            from axiom_compute_worker.compute_core.epub_health import analyze_epub

            d = await asyncio.get_running_loop().run_in_executor(
                None, analyze_epub, str(tmp), s.epubcheck_cmd
            )
        else:
            d = await asyncio.get_running_loop().run_in_executor(
                None, pdf_health.analyze_pdf, str(tmp)
            )
    except Exception as exc:  # noqa: BLE001 — a broken PDF is evidence, not a traceback
        # A parse failure (pymupdf.FileDataError / FileNotFoundError) is a
        # legitimate diagnostic: the caller's policy treats it as un-assessable
        # and falls back, but never as silent ok. Raise a structured 500.
        raise HTTPException(
            status_code=500,
            detail={
                "code": "PREFLIGHT_PARSE",
                "message": f"Dokument konnte nicht analysiert werden: {type(exc).__name__}: {exc}",
            },
        ) from None
    finally:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)

    v = d.get("finding", "")
    # #175 blocker fix (review): ok must ALSO require a text layer — a
    # textless scan with sane labels would otherwise report green and the
    # dispatcher would chunk a PDF that yields junk chunks. The label/folio
    # verdict alone (🟢/🟡) is not enough; yellow-with-text and red verdicts
    # behave exactly as before, only textless now fails the gate.
    ok = (v.startswith(("🟢", "🟡"))) and bool(d.get("text_layer"))
    return PreflightReport(
        contract_version=CONTRACT_VERSION,
        source_name="inline",
        ok=ok,
        finding=v,
        reason=d.get("label_befund", ""),
        details=d,
    )
