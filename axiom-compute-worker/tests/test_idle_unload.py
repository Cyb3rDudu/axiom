"""#401 idle model unload — fake-clock tests with mutation guards.

Covers the DoD pins from the issue:
  - quiet past the threshold (no requests/no jobs/no warmup) → both query
    singletons dropped + the device cache flushed (empty_cache call site),
    reference backend throughout — the watchdog runs hermetically (no torch);
  - an active job blocks the unload (anti-thrash) — MUTATION GUARD 1:
    remove the busy() check in idle_unload_due and the job test MUST fail;
  - a warmup in flight blocks the unload — MUTATION GUARD 2: remove the
    warmup check and the warmup test MUST fail;
  - a request resets the idle timer — MUTATION GUARD 3: remove the
    _touch() in the embed endpoint and the reset test MUST fail.

The watchdog daemon thread itself gets one real-clock smoke test with a
tiny timeout (no 10-minute sleeps anywhere in this file). Run with:
``python -m pytest tests/test_idle_unload.py -v``.
"""

from __future__ import annotations

import logging
import threading
import time

import pytest
from fastapi.testclient import TestClient

from axiom_compute_worker import CONTRACT_VERSION, query_service
from axiom_compute_worker.app import app
from axiom_compute_worker.config import Settings, load_settings, settings

TIMEOUT = 600.0  # the production-scale knob under test — via fake clock


@pytest.fixture()
def client(tmp_path):
    """Isolated work root + fresh query-service state per test (same shape
    as test_query_endpoints). Default settings: knob OFF."""
    old = settings.get()
    settings.set(Settings(work_root=tmp_path / "work"))
    query_service.reset()
    try:
        with TestClient(app) as c:
            yield c
    finally:
        query_service.reset()
        settings.set(old)


def _flush_spy(monkeypatch):
    """Count calls to the empty_cache call site (hermetic: no CUDA)."""
    calls = {"n": 0}

    def _spy():
        calls["n"] += 1
        return True

    monkeypatch.setattr(query_service, "_flush_device_cache", _spy)
    return calls


def _embed(client, texts=("eins",)):
    r = client.post(
        "/v1/embed", json={"contract_version": CONTRACT_VERSION, "texts": list(texts)}
    )
    assert r.status_code == 200, r.text
    return r


# ---------------------------------------------------------------------------
# Knob: default off, env parse, watchdog no-op
# ---------------------------------------------------------------------------


def test_knob_default_off_and_env_parse(monkeypatch):
    """Default 0 = off (christine/halo keep today's behavior without the
    env var); AXIOM_WORKER_IDLE_UNLOAD_SECS parses; garbage falls back to
    off; negatives clamp to off."""
    monkeypatch.delenv("AXIOM_WORKER_IDLE_UNLOAD_SECS", raising=False)
    assert load_settings().idle_unload_seconds == 0.0
    monkeypatch.setenv("AXIOM_WORKER_IDLE_UNLOAD_SECS", "600")
    assert load_settings().idle_unload_seconds == 600.0
    monkeypatch.setenv("AXIOM_WORKER_IDLE_UNLOAD_SECS", "junk")
    assert load_settings().idle_unload_seconds == 0.0
    monkeypatch.setenv("AXIOM_WORKER_IDLE_UNLOAD_SECS", "-5")
    assert load_settings().idle_unload_seconds == 0.0
    monkeypatch.setenv("AXIOM_WORKER_IDLE_UNLOAD_SECS", "nan")
    assert load_settings().idle_unload_seconds == 0.0
    monkeypatch.setenv("AXIOM_WORKER_IDLE_UNLOAD_SECS", "inf")
    assert load_settings().idle_unload_seconds == 0.0  # an operator typo must disable, never wedge


def test_watchdog_spawns_no_thread_when_knob_off(tmp_path):
    """Knob 0: the watchdog start is a no-op — no extra thread appears
    (christine/halo stay byte-identical in behavior until the env is set)."""
    old = settings.get()
    settings.set(Settings(work_root=tmp_path / "work"))  # knob 0
    try:
        t0 = threading.active_count()
        query_service.start_idle_watchdog(busy=lambda: False)
        assert threading.active_count() == t0
    finally:
        settings.set(old)


# ---------------------------------------------------------------------------
# Core: quiet → unload (drop + empty_cache), reload still lazy
# ---------------------------------------------------------------------------


def test_idle_quiet_unloads_query_models(client, monkeypatch):
    """DoD core: quiet >= threshold with no jobs/no warmup → both
    singletons dropped AND the device-cache flush (empty_cache call site)
    fired. The next request lazy-reloads — cold start is ACCEPTED (#401),
    evidenced here, not fixed. Reference backend: stubs, no torch."""
    calls = _flush_spy(monkeypatch)
    assert query_service.get_query_embedder() is not None
    assert query_service.get_query_reranker() is not None
    now = time.monotonic()
    query_service._last_activity = now - (TIMEOUT + 100.0)  # 700 s quiet

    due, idle = query_service.idle_unload_due(
        TIMEOUT, busy=lambda: False, now=now
    )
    assert due is True
    assert idle >= TIMEOUT

    query_service._unload_query_models(idle, TIMEOUT)
    st = query_service.stats()
    assert st["embedder_warm"] is False
    assert st["reranker_warm"] is False
    assert calls["n"] == 1  # empty_cache invoked exactly once per unload
    # Lazy reload after the unload still works (kaltstart bezeugt):
    assert query_service.get_query_embedder() is not None
    assert query_service.get_query_reranker() is not None
    assert query_service.stats()["embedder_loads"] == 2  # counter kept counting


def test_idle_below_threshold_not_due(client):
    """Quiet but younger than the threshold → not due (the window must
    actually elapse; the fake clock pins the boundary)."""
    query_service.get_query_embedder()
    now = time.monotonic()
    query_service._last_activity = now - (TIMEOUT / 2.0)
    due, _ = query_service.idle_unload_due(TIMEOUT, busy=lambda: False, now=now)
    assert due is False


def test_warmup_completion_resets_idle_timer(client):
    """MUTATION GUARD (review round): warmup load time must not count
    against the idle window — _warmup_worker's finally touches, or a
    ~90 s preload eats most of a 600 s timeout and the freshly warmed
    stack is unloaded at the first watchdog tick while the log claims
    "idle 600s". Remove the _touch() in _warmup_worker and this test
    MUST fail."""
    now = time.monotonic()
    query_service._last_activity = now - (TIMEOUT + 100.0)  # way overdue
    query_service._warmup_worker()  # reference stubs: instant "preload"
    assert query_service.warmup_status()["warmup_finished"] is True
    due, _ = query_service.idle_unload_due(
        TIMEOUT, busy=lambda: False, now=time.monotonic() + TIMEOUT / 2.0
    )
    assert due is False, "warmup completion must have restarted the idle timer"


# ---------------------------------------------------------------------------
# MUTATION GUARD 1 — busy job blocks the unload
# ---------------------------------------------------------------------------


def test_idle_with_running_job_no_unload(client, monkeypatch):
    """MUTATION GUARD 1: remove the busy() check in idle_unload_due and
    this test MUST fail. An accepted/running job is activity — the query
    stack is never dropped mid-wave (anti-thrash, Ziel 5)."""
    calls = _flush_spy(monkeypatch)
    query_service.get_query_embedder()
    query_service.get_query_reranker()
    now = time.monotonic()
    query_service._last_activity = now - (TIMEOUT + 100.0)

    due, _ = query_service.idle_unload_due(TIMEOUT, busy=lambda: True, now=now)
    assert due is False, "a busy job must block the idle unload"

    # The watchdog loop's action path respects the predicate: nothing fired.
    assert calls["n"] == 0
    st = query_service.stats()
    assert st["embedder_warm"] is True and st["reranker_warm"] is True


def test_job_store_busy_flag(tmp_path):
    """The store's busy() view: accepted/running count as busy, terminal
    states do not — the watchdog's anti-thrash input."""
    from axiom_compute_worker.job_store import Job, JobStore

    st = JobStore(tmp_path / "root")
    j = Job(
        job_id="j1",
        idempotency_key="k1",
        request={},
        path=st.work_root / "j1",
    )
    st.put(j)
    j.status = "accepted"
    assert st.busy() is True
    j.status = "running"
    assert st.busy() is True
    j.status = "completed"
    assert st.busy() is False
    j.status = "failed"
    assert st.busy() is False
    j.status = "cancelled"
    assert st.busy() is False


# ---------------------------------------------------------------------------
# MUTATION GUARD 2 — warmup in flight blocks the unload
# ---------------------------------------------------------------------------


def test_idle_while_warmup_in_flight_no_unload(client, monkeypatch):
    """MUTATION GUARD 2: remove the warmup check in idle_unload_due and
    this test MUST fail. A load in progress is never unload fodder."""
    calls = _flush_spy(monkeypatch)
    query_service.get_query_embedder()
    # Simulate a background warmup in flight (planned, event not yet set).
    query_service._warmup_planned = True
    query_service._warmup_event.clear()
    try:
        now = time.monotonic()
        query_service._last_activity = now - (TIMEOUT + 100.0)
        due, _ = query_service.idle_unload_due(
            TIMEOUT, busy=lambda: False, now=now
        )
        assert due is False, "a warmup in flight must block the idle unload"
        assert calls["n"] == 0
    finally:
        query_service.reset()


# ---------------------------------------------------------------------------
# MUTATION GUARD 3 — a request resets the timer
# ---------------------------------------------------------------------------


def test_embed_request_resets_idle_timer(client):
    """MUTATION GUARD 3: remove the _touch() in embed_queries and this
    test MUST fail. A request restarts the idle window — check half a
    timeout later is NOT due anymore."""
    now = time.monotonic()
    query_service._last_activity = now - (TIMEOUT + 100.0)  # way overdue
    _embed(client)
    due, _ = query_service.idle_unload_due(
        TIMEOUT, busy=lambda: False, now=time.monotonic() + TIMEOUT / 2.0
    )
    assert due is False, "the request must have restarted the idle timer"


def test_process_submission_touches_activity(client):
    """MUTATION GUARD (review W1): a POST /v1/process that is REJECTED by
    source validation (422) still restarts the idle timer — the submission
    itself is activity (anti-thrash: a dispatcher poll-wave must never meet
    an unloading worker), not only the accepted path. Remove the endpoint's
    _touch() and this test MUST fail."""
    now = time.monotonic()
    query_service._last_activity = now - (TIMEOUT + 100.0)  # way overdue
    payload = {
        "contract_version": CONTRACT_VERSION,
        "job_id": "job-rejected",
        "idempotency_key": "key-rejected",
        "source": {"type": "zotero", "source_id": "src-1", "server_id": "srv"},
        "document": {
            "document_id": "doc-1",
            "zotero_key": "ZK",
            "zotero_version": 1,
            "metadata_snapshot": {"itemType": "book", "title": "X"},
        },
        "attachment": {
            "attachment_id": "att-1",
            "zotero_key": "AK",
            "zotero_version": 1,
            "content_type": "application/pdf",
            "filename": "book.pdf",
            # Outside the (empty) allowed roots: the request dies at source
            # validation — schema-valid, still refused.
            "local_path": "/nowhere/allowed/book.pdf",
            "content_hash": "0" * 64,
            "size_bytes": 10,
            "mtime_ms": 0,
        },
    }
    r = client.post("/v1/process", json=payload)
    assert r.status_code == 422, r.text  # refused — but it WAS activity
    due, _ = query_service.idle_unload_due(
        TIMEOUT, busy=lambda: False, now=time.monotonic() + TIMEOUT / 2.0
    )
    assert due is False, "the /v1/process submission must have restarted the timer"


def test_rerank_request_resets_idle_timer(client):
    """Same reset guarantee for /v1/rerank (symmetric one-line _touch)."""
    now = time.monotonic()
    query_service._last_activity = now - (TIMEOUT + 100.0)
    r = client.post(
        "/v1/rerank",
        json={
            "contract_version": CONTRACT_VERSION,
            "query": "kapitel",
            "texts": ["kapitel eins", "anderes"],
            "top_n": 1,
        },
    )
    assert r.status_code == 200, r.text
    due, _ = query_service.idle_unload_due(
        TIMEOUT, busy=lambda: False, now=time.monotonic() + TIMEOUT / 2.0
    )
    assert due is False


def test_rejected_query_request_is_not_activity(client):
    """PLACEMENT PIN (review round 3): the embed/rerank _touch() sits
    AFTER every field guard — a guard-rejected junk request must NOT
    restart the idle timer (a flood of schema-valid junk must not pin
    VRAM). Contrast: /v1/process touches pre-validation by design.
    Moving the touch above the guards makes this test fail."""
    for path, junk in (
        ("/v1/embed", {"contract_version": CONTRACT_VERSION, "texts": ["   "]}),
        (
            "/v1/rerank",
            {
                "contract_version": CONTRACT_VERSION,
                "query": "  ",
                "texts": ["x"],
                "top_n": 1,
            },
        ),
    ):
        now = time.monotonic()
        query_service._last_activity = now - (TIMEOUT + 100.0)  # way overdue
        r = client.post(path, json=junk)
        assert r.status_code == 422, r.text
        due, _ = query_service.idle_unload_due(
            TIMEOUT, busy=lambda: False, now=time.monotonic()
        )
        assert due is True, f"{path}: a rejected request must not touch"


def test_job_terminal_event_resets_idle_timer(client, monkeypatch):
    """The job lifecycle mark: a terminal job event restarts the idle
    window (the wave's END opens the quiet window — no mid-wave unload in
    a back-to-back chain with store-empty gaps)."""
    from axiom_compute_worker import runner
    from axiom_compute_worker.app import _run_compute, _store_impl
    from axiom_compute_worker.job_store import Job
    from axiom_compute_worker.runtime import JobRuntime

    monkeypatch.setattr(
        runner, "compute", lambda *a, **k: {"job_id": "j1", "status": "completed"}
    )
    now = time.monotonic()
    query_service._last_activity = now - (TIMEOUT + 100.0)

    store = _store_impl()
    j = Job(
        job_id="j1",
        idempotency_key="k1",
        request={"attachment": {}},
        path=store.work_root / "j1",
    )
    store.put(j)
    _run_compute(JobRuntime("j1", work=_run_compute))
    done = store.get("j1")
    assert done is not None and done.status == "completed"

    due, _ = query_service.idle_unload_due(
        TIMEOUT, busy=lambda: False, now=time.monotonic() + TIMEOUT / 2.0
    )
    assert due is False, "the terminal job event must have restarted the timer"


def test_job_cancel_resets_idle_timer(client):
    """MUTATION GUARD (review follow-up W1): a POST /v1/jobs/{id}/cancel
    restarts the idle timer — a cancel → eviction-resubmit cycle must not
    meet an unloaded stack. Remove the endpoint's _touch() and this test
    MUST fail. 200 path: a planted non-terminal job flips to cancelled."""
    from axiom_compute_worker.app import _store_impl
    from axiom_compute_worker.job_store import Job

    store = _store_impl()
    j = Job(
        job_id="cancel-1",
        idempotency_key="cancel-key",
        request={"attachment": {}},
        path=store.work_root / "cancel-1",
    )
    store.put(j)  # status accepted → cancellable
    now = time.monotonic()
    query_service._last_activity = now - (TIMEOUT + 100.0)  # way overdue

    r = client.post("/v1/jobs/cancel-1/cancel")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "cancelled"

    due, _ = query_service.idle_unload_due(
        TIMEOUT, busy=lambda: False, now=time.monotonic() + TIMEOUT / 2.0
    )
    assert due is False, "the cancel request must have restarted the timer"


def test_job_cancel_unknown_job_resets_idle_timer(client):
    """MUTATION GUARD (review follow-up W1), 404 path: the cancel touch
    sits BEFORE the unknown-job early-return, so even a refused cancel is
    activity. Remove job_cancel's _touch() and this test MUST fail too —
    pinning the touch's placement, not just its existence."""
    now = time.monotonic()
    query_service._last_activity = now - (TIMEOUT + 100.0)  # way overdue

    r = client.post("/v1/jobs/no-such-job/cancel")
    assert r.status_code == 404, r.text

    due, _ = query_service.idle_unload_due(
        TIMEOUT, busy=lambda: False, now=time.monotonic() + TIMEOUT / 2.0
    )
    assert due is False, "even a 404 cancel must have restarted the timer"


# ---------------------------------------------------------------------------
# Watchdog daemon thread — real-clock smoke (tiny timeout, no long sleeps)
# ---------------------------------------------------------------------------


def test_watchdog_thread_unloads_on_real_clock(client, monkeypatch):
    """The daemon thread end-to-end: tiny timeout (0.2 s) on the REAL
    clock — the loop fires the unload itself, no test-side clock
    injection. Proves the wiring start_idle_watchdog → loop → unload."""
    monkeypatch.setattr(query_service, "_flush_device_cache", lambda: True)
    old = settings.get()
    settings.set(
        Settings(
            work_root=old.work_root,
            idle_unload_seconds=0.2,
        )
    )
    try:
        # Production shape: the knob is set, THEN the lifespan starts the
        # watchdog (knob-off starts never spawned a thread).
        query_service.start_idle_watchdog(busy=lambda: False)
        query_service.get_query_embedder()
        assert query_service.stats()["embedder_warm"] is True
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if not query_service.stats()["embedder_warm"]:
                break
            time.sleep(0.02)
        assert query_service.stats()["embedder_warm"] is False, (
            "watchdog thread did not unload within its deadline"
        )
    finally:
        settings.set(old)


def _alive_watchdogs():
    """The currently-alive idle-unload threads (by name)."""
    return [t for t in threading.enumerate() if t.name == "idle-unload" and t.is_alive()]


def test_watchdog_generation_no_accumulation_no_stale_survivor(tmp_path):
    """Deterministic generation pin (review follow-up S1): back-to-back
    starts spawn exactly ONE thread; after reset() a fresh start replaces
    the old thread — no accumulation, no stale survivor holding a dead
    busy closure. Tolerant polling (3 s deadline) instead of exact sleeps,
    so a slow CI box cannot flake it."""
    old = settings.get()
    settings.set(Settings(work_root=tmp_path / "work", idle_unload_seconds=0.2))
    try:
        query_service.reset()  # known generation state
        # Cross-test hygiene: earlier tests' watchdogs die on their next
        # wake (≤ one 0.05 s cycle) after this generation bump — wait for a
        # clean slate so the counts below pin THIS test's threads only.
        deadline = time.monotonic() + 3.0
        while _alive_watchdogs() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not _alive_watchdogs(), "stale watchdog survived the generation bump"

        query_service.start_idle_watchdog(busy=lambda: False)
        query_service.start_idle_watchdog(busy=lambda: False)  # second: no-op
        first = _alive_watchdogs()
        assert len(first) == 1, f"double start spawned {len(first)} threads"
        first_thread = first[0]

        # reset() bumps the generation: the parked first thread exits on
        # its next wake (0.05 s cycle), and a new start owns the process.
        query_service.reset()
        query_service.start_idle_watchdog(busy=lambda: False)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if not first_thread.is_alive():
                break
            time.sleep(0.02)
        alive = _alive_watchdogs()
        assert len(alive) == 1, (
            f"expected exactly one live watchdog after reset+restart, "
            f"got {len(alive)} (old thread alive: {first_thread.is_alive()})"
        )
        assert alive[0] is not first_thread, (
            "the survivor must be the new-generation thread, not the stale one"
        )
    finally:
        query_service.reset()
        settings.set(old)


def test_watchdog_spawn_failure_is_recoverable(tmp_path, monkeypatch):
    """HARDENING PIN (review round 3): a failing thread spawn must not
    raise, must not leave _watchdog_started wedged True (that would
    silently disable the idle unload for the whole process), and a
    later start must recover. Remove the try/except around Thread.start
    and this test MUST fail."""

    class _FailingThread:
        def __init__(self, *a, **k):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    old = settings.get()
    settings.set(Settings(work_root=tmp_path / "work", idle_unload_seconds=0.2))
    try:
        query_service.reset()
        monkeypatch.setattr(query_service.threading, "Thread", _FailingThread)
        query_service.start_idle_watchdog(busy=lambda: False)  # must not raise
        assert query_service._watchdog_started is False, (
            "a failed spawn must clear the flag so a later start can retry"
        )
        monkeypatch.undo()  # real Thread back
        query_service.start_idle_watchdog(busy=lambda: False)
        assert query_service._watchdog_started is True, (
            "retry after spawn failure must own the watchdog slot"
        )
        deadline = time.monotonic() + 3.0
        while not _alive_watchdogs() and time.monotonic() < deadline:
            time.sleep(0.02)
        # >= 1, not == 1: an earlier test's parked thread may need up to
        # one 1 s park window to notice its stale generation — the
        # exactly-one invariant is pinned by the generation test with its
        # own hygiene wait.
        assert _alive_watchdogs(), "retry after spawn failure must spawn"
    finally:
        query_service.reset()
        settings.set(old)


def test_unload_survives_flush_failure(client, monkeypatch, caplog):
    """HARDENING PIN (review round 3): a raising empty_cache must not
    swallow the unload — the weights are already dropped and the summary
    line still emits. Remove the try/except around _flush_device_cache
    and this test MUST fail (the ZeroDivisionError propagates)."""

    def _boom():
        raise ZeroDivisionError("flush exploded")

    monkeypatch.setattr(query_service, "_flush_device_cache", _boom)
    assert query_service.get_query_embedder() is not None
    assert query_service.get_query_reranker() is not None
    with caplog.at_level(logging.INFO, logger="axiom_compute_worker.query_service"):
        query_service._unload_query_models(TIMEOUT, TIMEOUT)  # must not raise
    st = query_service.stats()
    assert st["embedder_warm"] is False
    assert st["reranker_warm"] is False
    # The operator summary line still emits despite the flush failure.
    assert any(
        "query models idle-unloaded after" in r.message
        and "process alive, next request lazy-reloads" in r.message
        for r in caplog.records
    ), "the unload summary log line must survive a flush failure"


def test_stale_generation_mid_sleep_never_unloads(tmp_path):
    """HARDENING PIN (review round 4, the one unpinned branch): a
    generation bump landing MID-SLEEP must stop the stale thread before
    it evaluates — it must never unload with its old busy closure and an
    aged clock. Remove the post-sleep generation recheck in
    _idle_watchdog_loop and this test MUST fail (the stale thread wakes,
    sees due=True under busy=False, drops both models).

    Knob 1.0 → 0.1 s cycles: the bump below lands with ~10x margin inside
    the thread's first sleep window."""
    old = settings.get()
    settings.set(Settings(work_root=tmp_path / "work", idle_unload_seconds=1.0))
    try:
        query_service.reset()
        deadline = time.monotonic() + 3.0
        while _alive_watchdogs() and time.monotonic() < deadline:
            time.sleep(0.02)  # hygiene: no stale threads from earlier tests
        assert not _alive_watchdogs(), "stale watchdog survived the generation bump"

        query_service.start_idle_watchdog(busy=lambda: False)
        query_service.get_query_embedder()
        query_service.get_query_reranker()
        # Overdue clock, THEN the generation bump — the reviewer's exact
        # repro shape: reset() is NOT used (it would clear the singletons);
        # the bump alone must retire the sleeping thread.
        query_service._last_activity = time.monotonic() - 10.0
        query_service._watchdog_generation += 1

        # The stale thread wakes (≤ one 0.1 s cycle), rechecks, exits —
        # without acting. 3 s deadline (sibling convention) leaves ~10
        # cycles of slack even on an oversubscribed CI box.
        deadline = time.monotonic() + 3.0
        while _alive_watchdogs() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not _alive_watchdogs(), "stale thread should have exited"
        st = query_service.stats()
        assert st["embedder_warm"] is True, (
            "stale-generation thread must never unload the models"
        )
        assert st["reranker_warm"] is True
    finally:
        query_service.reset()
        settings.set(old)


def test_watchdog_busy_wiring_keeps_models_warm(tmp_path, monkeypatch):
    """The LIFESPAN's production wiring (review W2): busy resolves the
    LIVE store (_store_impl().busy()) — with a running job planted in the
    app's real store, both query models stay resident past the idle
    deadline. The knob is set BEFORE startup so the lifespan spawns the
    thread with the production closure, not a test stand-in."""
    from axiom_compute_worker.app import _store_impl
    from axiom_compute_worker.job_store import Job

    monkeypatch.setattr(query_service, "_flush_device_cache", lambda: True)
    old = settings.get()
    settings.set(Settings(work_root=tmp_path / "work", idle_unload_seconds=0.3))
    query_service.reset()  # stale watchdog threads die on their next wake
    # Cross-test hygiene (same as the generation test): earlier tests'
    # watchdogs die within one ~0.05 s wake of the generation bump — wait
    # for a clean slate so the spawn pin below asserts THIS lifespan's
    # thread, never a leftover from a previous test.
    deadline = time.monotonic() + 3.0
    while _alive_watchdogs() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not _alive_watchdogs(), "stale watchdog survived the generation bump"
    try:
        with TestClient(app):  # lifespan: spawns the real watchdog wiring
            # Pin the SPAWN itself (review follow-up W2): comment out the
            # start_idle_watchdog call in the lifespan and this fails — the
            # busy-wiring loop below must not pass on a never-started thread.
            assert any(
                t.name == "idle-unload" and t.is_alive()
                for t in threading.enumerate()
            ), "lifespan must spawn the idle-unload watchdog when the knob is set"
            assert query_service.get_query_embedder() is not None
            assert query_service.get_query_reranker() is not None
            store = _store_impl()  # rebuilt against this test's work root
            j = Job(
                job_id="busy-1",
                idempotency_key="busy-key",
                request={"attachment": {}},
                path=store.work_root / "busy-1",
            )
            store.put(j)
            j.status = "running"
            assert store.busy() is True
            deadline = time.monotonic() + 5.0  # >> the 0.3 s idle deadline
            while time.monotonic() < deadline:
                st = query_service.stats()
                if not (st["embedder_warm"] and st["reranker_warm"]):
                    break
                time.sleep(0.05)
            st = query_service.stats()
            assert st["embedder_warm"] is True, "busy job: embedder must stay resident"
            assert st["reranker_warm"] is True, "busy job: reranker must stay resident"
    finally:
        query_service.reset()
        settings.set(old)


# ---------------------------------------------------------------------------
# Observability: /v1/capabilities exposes load state + last activity
# ---------------------------------------------------------------------------


def test_capabilities_expose_idle_state(client):
    """/v1/capabilities carries idle_unload: knob state, actual per-model
    load state, and seconds since the last activity (DoD observability)."""
    caps = client.get("/v1/capabilities").json()
    iu = caps["idle_unload"]
    assert iu["enabled"] is False  # default knob off
    assert iu["timeout_seconds"] == 0.0
    assert iu["idle_seconds"] >= 0.0
    assert iu["embedder_warm"] is False  # nothing loaded yet
    assert iu["reranker_warm"] is False

    _embed(client)
    caps = client.get("/v1/capabilities").json()
    iu = caps["idle_unload"]
    assert iu["embedder_warm"] is True  # stub loaded by the request
    assert iu["reranker_warm"] is False
    assert iu["idle_seconds"] < 5.0  # fresh activity mark
