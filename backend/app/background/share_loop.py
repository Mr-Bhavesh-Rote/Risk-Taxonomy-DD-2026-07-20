"""Webhook share loop — mirrors the report_query_service_base_v3 share_loop pattern.

Polls every WEBHOOK_SHARE_LOOP_INTERVAL_S seconds for runs with webhook_status='pending'
and a webhook_url set. Reads the final report JSON from S3 (via RunArtifact) or falls
back to the DB, then HTTP-POSTs it to the webhook_url and marks the run 'shared' or
'failed' accordingly.

Started as a background daemon thread in app/main.py lifespan.
"""
from __future__ import annotations

import json
import threading
import time
from typing import List

import httpx

from app.core.config import get_settings
from app.db.models import Report, Run, RunArtifact
from app.db.session import sync_session


def _fetch_report_payload(run: Run, db) -> dict | None:
    """Read final report JSON from S3 (preferred) or DB (fallback)."""
    # Try S3 first via RunArtifact metadata
    artifact = db.execute(
        __import__("sqlalchemy", fromlist=["select"]).select(RunArtifact).where(
            RunArtifact.run_id == run.id,
            RunArtifact.artifact_type == "final_report",
        )
    ).scalar_one_or_none()

    if artifact and artifact.bucket and artifact.s3_key:
        try:
            from app.core.storage import read_report_from_s3
            return read_report_from_s3(artifact.bucket, artifact.s3_key)
        except Exception as e:
            print(f"[share_loop] S3 read failed for run {run.id}: {e}", flush=True)

    # Fallback: read from DB
    from sqlalchemy import select
    report = db.execute(
        select(Report).where(Report.run_id == run.id, Report.kind == "final")
    ).scalar_one_or_none()
    return report.report_json if report else None


def _post_to_webhook(url: str, payload: dict, timeout: int) -> None:
    """HTTP POST payload to the webhook URL. Raises on failure."""
    with httpx.Client(timeout=timeout) as client:
        resp = client.post(url, json=payload, headers={"Content-Type": "application/json"})
        resp.raise_for_status()


def _process_batch(batch: List[Run]) -> None:
    settings = get_settings()
    for run in batch:
        try:
            with sync_session() as db:
                # Re-fetch inside session to avoid detached-instance issues
                from sqlalchemy import select
                run_row = db.execute(select(Run).where(Run.id == run.id)).scalar_one_or_none()
                if not run_row or run_row.webhook_status != "pending":
                    continue

                payload = _fetch_report_payload(run_row, db)
                if payload is None:
                    print(f"[share_loop] no report found for run {run.id}, skipping", flush=True)
                    continue

                run_row.webhook_status = "sharing"
                db.commit()

            # POST outside the DB session to avoid holding a connection during network I/O
            _post_to_webhook(run_row.webhook_url, payload, timeout=settings.webhook_timeout_s)

            with sync_session() as db:
                run_row = db.execute(
                    __import__("sqlalchemy", fromlist=["select"]).select(Run).where(Run.id == run.id)
                ).scalar_one_or_none()
                if run_row:
                    run_row.webhook_status = "shared"
                    db.commit()

            print(f"[share_loop] delivered run {run.id} to {run_row.webhook_url}", flush=True)

        except Exception as e:
            print(f"[share_loop] delivery failed for run {run.id}: {e}", flush=True)
            try:
                with sync_session() as db:
                    from sqlalchemy import select
                    run_row = db.execute(select(Run).where(Run.id == run.id)).scalar_one_or_none()
                    if run_row:
                        run_row.webhook_status = "failed"
                        db.commit()
            except Exception as db_err:
                print(f"[share_loop] could not mark run {run.id} failed: {db_err}", flush=True)


def _share_loop() -> None:
    settings = get_settings()
    interval = settings.webhook_share_loop_interval_s
    batch_size = settings.webhook_share_batch_size
    print(f"[share_loop] started (interval={interval}s, batch={batch_size})", flush=True)

    from sqlalchemy import select

    while True:
        try:
            with sync_session() as db:
                rows = db.execute(
                    select(Run)
                    .where(Run.webhook_status == "pending", Run.webhook_url.isnot(None))
                    .limit(batch_size)
                ).scalars().all()

            if rows:
                _process_batch(list(rows))

        except Exception as e:
            print(f"[share_loop] poll error: {e}", flush=True)

        time.sleep(interval)


_started = False
_lock = threading.Lock()


def start_share_loop() -> None:
    """Start the share loop daemon thread. Idempotent — safe to call multiple times."""
    global _started
    settings = get_settings()
    if not settings.webhook_enabled:
        print("[share_loop] webhook disabled, skipping", flush=True)
        return
    with _lock:
        if _started:
            return
        t = threading.Thread(target=_share_loop, name="webhook-share-loop", daemon=True)
        t.start()
        _started = True
