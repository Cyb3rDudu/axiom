# axiom-compute-worker (contract v1)

Canonical name since F10 (#304, ADR 0001 §4). The legacy
`axiom_ng_runner` module entrypoint and `axiom-runner` console script stay
functional as warn-once aliases through 0.2.x.

A loopback HTTP document processor implementing `PROCESSOR_CONTRACT.md`
(transport contract v1). It owns **only computation and temporary job output**;
all durable application state lives in the axiom runtime.

## What it is

```
POST /v1/process  (202, async)
GET  /v1/health
GET  /v1/capabilities
GET  /v1/jobs/{job_id}
GET  /v1/jobs/{job_id}/result
GET  /v1/jobs/{job_id}/artifacts/{artifact_ref}
POST /v1/jobs/{job_id}/cancel
POST /v1/jobs/{job_id}/ack
```

Processing is asynchronous: `POST /v1/process` validates the source, accepts
202, and enqueues compute in a background worker. The client polls
`GET /v1/jobs/{id}` until a terminal state, then fetches the result.

## Compute backends

| Backend | Use | Dependencies |
| --- | --- | --- |
| `reference` (default) | Hermetic contract tests; lightweight real conversion | fastapi, uvicorn, pydantic, pymupdf |
| `real` | Wire the vendored `compute_core` Marker/pdf_worker, epub_worker, embedder & extractors | torch, FlagEmbedding, gliner, mrebel, marker-pdf |

The reference backend converts PDF via PyMuPDF / EPUB via zipfile, reuses a
hermetic deterministic chunker, and emits contract-shaped results with honest
page/section provenance. It never touches a database, OpenSearch, graph or
Zotero store.

## Run

```bash
.venv/bin/uvicorn axiom_compute_worker.app:app --host 127.0.0.1 --port 8537
# or
.venv/bin/python -m axiom_compute_worker
```

Configuration (see `config.py`):

```
AXIOM_PROCESSOR_BIND_ADDR=127.0.0.1
AXIOM_PROCESSOR_PORT=8537
AXIOM_PROCESSOR_WORK_ROOT=/tmp/axiom_processor_work
AXIOM_PROCESSOR_ALLOWED_SOURCE_ROOTS=/path/to/zotero/storage
AXIOM_PROCESSOR_MAX_CONCURRENT_JOBS=1
AXIOM_PROCESSOR_COMPUTE=reference   # or "real"
AXIOM_WORKER_IDLE_UNLOAD_SECS=0      # #401: 0/off default; e.g. 600 frees the query stack after 10 quiet minutes
ALLOW_REFERENCE_FALLBACK=1           # compute=real opt-out: degrade to the reference stub on a broken real environment (WARNING logged, processor metadata marked reference_fallback: true); never set in normal operation
```

### Idle unload (#401)

With `AXIOM_WORKER_IDLE_UNLOAD_SECS=N` (N > 0) a daemon watchdog drops the
resident query models (bge-m3 embedder + reranker) and flushes the CUDA/MPS
cache once the worker has been quiet for N seconds — the process stays alive,
no restart, no supervisor. The first `/v1/embed` or `/v1/rerank` after an
unload pays the cold model load (tens of seconds, backend-dependent; that
first-load latency shows in the log). Use case: carrier-style shared GPUs
where idle workers must not pin VRAM.

Mixed-mode policy (local ingest + local rerank on one GPU): the idle window
counts only QUIET time. Validated query requests (guard-rejected requests
do NOT count — a junk flood must not pin VRAM), `/v1/process` submissions
(even ones later rejected by source validation — the wave-start soft
mark), job cancels and terminal compute events restart the timer, and
while any job is `accepted`/`running` the unload never fires — a busy
ingest wave never unloads the query stack mid-wave. The quiet window
opens at the wave's end, not at its start.

Default `0` = off: no watchdog thread exists at all, deployments without the
env var behave exactly as before. `/v1/capabilities` → `idle_unload` exposes
the knob state, the actual per-model load state, and `idle_seconds` since the
last activity, so operators can verify the mechanism without GPU introspection.

Operator evidence — the log lines an unload emits (grep-able):

- `query embedder dropped (idle 600.0s >= 600s) — next request lazy-reloads`
- `query reranker dropped (idle 600.0s >= 600s) — next request lazy-reloads`
- `query models idle-unloaded after 600.0s quiet (timeout 600s) — process alive, next request lazy-reloads`

**Known limitation (#402):** on runners claimed by the dispatcher, enabling
the knob interacts with the #264 readiness gate — after an unload the runner
honestly reports `models_warmed=false`, and the dispatcher then reads it as
"warming" and defers all claims until a query re-warms the stack. Fix the
gate dispatcher-side (#402) before enabling the knob on dispatcher-claimed
runners.

## Tests

```bash
pytest tests/ -v
```

The 12 black-box contract tests (PROCESSOR_CONTRACT §19) run against the
reference backend and need only the runtime + pymupdf + fastapi:
health/capabilities, idempotency, PDF→markdown+chunks, page/section
provenance round-trip, hash mismatch, reference integrity, embeddings vs
capabilities, no-durable-store access, cancellation, ack cleanup+idempotency,
restart recovery without fake success, and no durable source copy.

## Known limitations (Gate 5 blockers, NOT Gate 3)

The `reference` backend (default, used by the contract suite) is complete and
contract-conformant. The `real` backend (Marker/GPU compute) has known gaps
that must be closed before it is used in production (Gate 5), tracked here so
they are not lost:

- **Subprocess cancellation is non-functional for the real backend.**
  `_real_pipeline` runs the Marker/pdf_worker via a blocking `subprocess.run`
  and does NOT register the process handle in `_running`, so the cancel
  endpoint's terminate branch is dead code for real jobs (contract §17 / §9.2).
  Fix: retain the `Popen` handle in `_running[job_id]["process"]` so `job_cancel`
  can `terminate()` it, and make the subprocess cooperative (poll cancel).
- ~~**Real backend transitively imports DB-store modules.**~~ Resolved by
  the compute_core vendor move (#118): the DB-store import chain stayed
  behind with the old tree; compute_core has no driver imports at all.
- **Real backend does not wire GLiNER/mREBEL extractors.** `_real_pipeline`
  calls converter + Chunker + TextEmbedder only; entities/relations still use
  the reference regex extractor for both backends. Wire the real extractors
  before relying on real-mode entity output.
- **`prune_expired` is never scheduled**, so `result_retention_seconds` is
  currently inert and acked-job tombstones accumulate. Add a periodic sweep.
- **No request-queue cap** (§9.2): every accepted POST spawns an unbounded
  daemon thread; the semaphore gates concurrency only, not queue length.
