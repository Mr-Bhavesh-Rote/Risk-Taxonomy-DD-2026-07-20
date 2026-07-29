"""Postgres-backed async queue loop — replaces Redis/RQ.

How it works
------------
Two DB tables drive concurrency:

  queue_slots   — N rows = N max parallel jobs (seeded at startup).
                  Claimed with FOR UPDATE SKIP LOCKED → safe across multiple
                  workers / processes without double-claiming.

  runs          — The actual job table. Uses existing status field:
                  'queued' → 'researching'/'planning'/... → 'done'/'failed'
                  Plus locked_by / heartbeat_at / attempts columns added by
                  migration 0003_queue_slots.

Every tick the loop:
  1. Requeues stuck runs (heartbeat stale beyond QUEUE_JOB_TIMEOUT_S).
  2. Claims up to QUEUE_MAX_CONCURRENT slots.
  3. For each slot, claims one 'queued' run and fires it as an asyncio task.
  4. Each job heartbeats every 15 s and releases its slot when done.

Start automatically via main.py lifespan — no separate process needed.
"""
from __future__ import annotations

import asyncio
import logging
import os
import socket
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, text, update

from app.core.config import get_settings
from app.db.models import QueueSlot, Run
from app.db.session import AsyncSessionLocal

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _backoff(attempts: int) -> datetime:
    delay = min(900, 2 ** max(0, attempts))
    return _now() + timedelta(seconds=delay)


def _worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


# ---------------------------------------------------------------------------
# Slot helpers (raw SQL via text() for FOR UPDATE SKIP LOCKED)
# ---------------------------------------------------------------------------

async def _seed_slots(n: int) -> None:
    async with AsyncSessionLocal() as db:
        count = (await db.execute(text("SELECT COUNT(*) FROM queue_slots"))).scalar_one()
        if count == 0:
            for i in range(1, n + 1):
                await db.execute(
                    text("INSERT INTO queue_slots (slot_id) VALUES (:i) ON CONFLICT DO NOTHING"),
                    {"i": i},
                )
            await db.commit()
            logger.info("queue_loop: seeded %d slots", n)


async def _claim_slots(limit: int, worker: str, stale_s: int) -> list[int]:
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(text("""
            WITH candidates AS (
                SELECT slot_id FROM queue_slots
                WHERE locked_by IS NULL
                   OR heartbeat_at IS NULL
                   OR heartbeat_at < NOW() - (:stale * INTERVAL '1 second')
                ORDER BY slot_id
                FOR UPDATE SKIP LOCKED
                LIMIT :lim
            )
            UPDATE queue_slots q
            SET locked_by = :worker, locked_at = NOW(), heartbeat_at = NOW()
            FROM candidates c WHERE q.slot_id = c.slot_id
            RETURNING q.slot_id
        """), {"lim": limit, "worker": worker, "stale": stale_s})).fetchall()
        await db.commit()
    return [r[0] for r in rows]


async def _release_slots(slot_ids: list[int], worker: str) -> None:
    if not slot_ids:
        return
    async with AsyncSessionLocal() as db:
        await db.execute(text("""
            UPDATE queue_slots
            SET locked_by = NULL, locked_at = NULL, heartbeat_at = NULL
            WHERE slot_id = ANY(:ids) AND locked_by = :worker
        """), {"ids": slot_ids, "worker": worker})
        await db.commit()


async def _heartbeat_slots(slot_ids: list[int], worker: str) -> None:
    if not slot_ids:
        return
    async with AsyncSessionLocal() as db:
        await db.execute(text("""
            UPDATE queue_slots SET heartbeat_at = NOW()
            WHERE slot_id = ANY(:ids) AND locked_by = :worker
        """), {"ids": slot_ids, "worker": worker})
        await db.commit()


# ---------------------------------------------------------------------------
# Run (job) helpers
# ---------------------------------------------------------------------------

async def _requeue_stuck(stale_s: int) -> None:
    """Reset runs that were claimed but whose heartbeat expired (worker died)."""
    async with AsyncSessionLocal() as db:
        result = await db.execute(text("""
            UPDATE runs
            SET status = 'queued', locked_by = NULL, locked_at = NULL,
                heartbeat_at = NULL, updated_at = NOW()
            WHERE status NOT IN ('queued','done','failed','cancelled','awaiting_plan','needs_review')
              AND heartbeat_at IS NOT NULL
              AND heartbeat_at < NOW() - (:stale * INTERVAL '1 second')
            RETURNING id
        """), {"stale": stale_s})
        ids = result.fetchall()
        await db.commit()
    if ids:
        logger.warning("queue_loop: requeued %d stuck run(s): %s", len(ids), [str(r[0]) for r in ids])


async def _claim_run(worker: str) -> dict | None:
    """Atomically pick one queued run and mark it running."""
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(text("""
            WITH candidate AS (
                SELECT id FROM runs
                WHERE status = 'queued'
                ORDER BY created_at ASC
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            UPDATE runs r
            SET status = 'planning',
                locked_by = :worker,
                locked_at = NOW(),
                heartbeat_at = NOW(),
                attempts = attempts + 1,
                updated_at = NOW()
            FROM candidate c WHERE r.id = c.id
            RETURNING r.id, r.attempts
        """), {"worker": worker})).fetchall()
        await db.commit()
    if not rows:
        return None
    return {"id": str(rows[0][0]), "attempts": rows[0][1]}


async def _heartbeat_run(run_id: str, worker: str) -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(text("""
            UPDATE runs SET heartbeat_at = NOW(), updated_at = NOW()
            WHERE id = :rid AND locked_by = :worker
        """), {"rid": run_id, "worker": worker})
        await db.commit()


async def _mark_run_failed(run_id: str, worker: str, error: str, attempts: int) -> None:
    settings = get_settings()
    if attempts >= settings.queue_max_attempts:
        next_status = "failed"
        run_after = None
    else:
        next_status = "queued"
        run_after = _backoff(attempts)

    async with AsyncSessionLocal() as db:
        if next_status == "queued" and run_after:
            # Re-queue with backoff: reset locked_by so it's picked up after delay
            await db.execute(text("""
                UPDATE runs SET status = 'queued', error = :err,
                    locked_by = NULL, locked_at = NULL, heartbeat_at = NULL,
                    updated_at = NOW()
                WHERE id = :rid AND locked_by = :worker
            """), {"rid": run_id, "worker": worker, "err": error})
        else:
            await db.execute(text("""
                UPDATE runs SET status = 'failed', error = :err,
                    locked_by = NULL, locked_at = NULL, heartbeat_at = NULL,
                    updated_at = NOW()
                WHERE id = :rid AND locked_by = :worker
            """), {"rid": run_id, "worker": worker, "err": error})
        await db.commit()


# ---------------------------------------------------------------------------
# Per-job execution
# ---------------------------------------------------------------------------

async def _run_job(run_id: str, slot_id: int, worker: str) -> None:
    settings = get_settings()
    stop_hb = asyncio.Event()

    async def _heartbeat():
        while not stop_hb.is_set():
            try:
                await _heartbeat_run(run_id, worker)
                await _heartbeat_slots([slot_id], worker)
            except Exception:
                logger.exception("queue_loop: heartbeat error run=%s", run_id)
            try:
                await asyncio.wait_for(stop_hb.wait(), timeout=15)
            except asyncio.TimeoutError:
                continue

    hb_task = asyncio.create_task(_heartbeat(), name=f"hb_{run_id}")

    try:
        logger.info("queue_loop: starting run %s (slot %d)", run_id, slot_id)
        # Run the research pipeline in a thread (it's synchronous / LangGraph)
        await asyncio.to_thread(_execute_run_sync, run_id)
        logger.info("queue_loop: completed run %s", run_id)
    except Exception as e:
        logger.exception("queue_loop: run %s failed", run_id)
        # Read current attempts from DB to decide retry vs. dead
        async with AsyncSessionLocal() as db:
            row = (await db.execute(
                select(Run.attempts).where(Run.id == run_id)  # type: ignore[arg-type]
            )).scalar_one_or_none()
        attempts = row or 1
        await _mark_run_failed(run_id, worker, str(e), attempts)
    finally:
        stop_hb.set()
        try:
            await hb_task
        except asyncio.CancelledError:
            pass
        await _release_slots([slot_id], worker)


def _execute_run_sync(run_id: str) -> None:
    """Synchronous research pipeline — called from asyncio.to_thread."""
    from workflow.runner import execute_run
    execute_run(run_id)


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

async def run_queue_loop(stop_event: asyncio.Event) -> None:
    settings = get_settings()
    interval = settings.queue_loop_interval_s
    max_concurrent = settings.queue_max_concurrent
    job_timeout_s = settings.queue_job_timeout_s
    worker = _worker_id()

    logger.info(
        "queue_loop: starting (tick=%.0fs, max_concurrent=%d, timeout=%ds) worker=%s",
        interval, max_concurrent, job_timeout_s, worker,
    )

    if settings.queue_auto_seed_slots:
        try:
            await _seed_slots(max_concurrent)
        except Exception:
            logger.exception("queue_loop: slot seeding failed")

    while not stop_event.is_set():
        try:
            await _requeue_stuck(job_timeout_s)

            slots = await _claim_slots(max_concurrent, worker, job_timeout_s)
            if not slots:
                # All slots busy — skip this tick
                pass
            else:
                used: list[int] = []
                for slot_id in slots:
                    job = await _claim_run(worker)
                    if job is None:
                        break
                    used.append(slot_id)
                    asyncio.create_task(
                        _run_job(job["id"], slot_id, worker),
                        name=f"queue_job_{job['id']}",
                    )
                # Release any slots we claimed but couldn't pair with a job
                unused = [s for s in slots if s not in used]
                if unused:
                    await _release_slots(unused, worker)

        except asyncio.CancelledError:
            break
        except Exception:
            logger.exception("queue_loop: tick error")

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
            break  # stop_event fired
        except asyncio.TimeoutError:
            continue  # normal tick
        except asyncio.CancelledError:
            break

    logger.info("queue_loop: stopped")
