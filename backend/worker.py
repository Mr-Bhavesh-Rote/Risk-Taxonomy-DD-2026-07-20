"""Research pipeline entrypoint.

The Postgres queue_loop (app/background/queue_loop.py) now drives job
execution — no Redis or RQ worker process required. This file is kept as
a convenience shim for:

  - Manual one-shot run:  python worker.py <run_id>
  - Reconciling orphaned runs on startup (run from queue_loop directly)
  - Local debugging without the full server

The `enqueue_run` and `get_queue` functions still exist so any scripts
that import them don't break, but they are no-ops — the queue_loop
handles scheduling via Postgres.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def run_job(run_id: str) -> None:
    """Execute the research pipeline for a run."""
    from workflow.runner import execute_run
    execute_run(run_id)


# ---------------------------------------------------------------------------
# Shims kept for backward compatibility — queue_loop handles real scheduling
# ---------------------------------------------------------------------------

def get_queue():
    return None


def enqueue_run(run_id: str) -> None:
    """No-op: the Postgres queue_loop picks up queued runs automatically."""
    pass


def reconcile_orphaned_runs() -> None:
    """Mark runs that were in-flight when the server restarted as failed
    so analysts can resume them. Called once at queue_loop startup."""
    from app.db.session import sync_session
    from app.db.models import Run
    from sqlalchemy import select
    from datetime import datetime, timezone

    with sync_session() as db:
        stuck = db.execute(
            select(Run).where(
                Run.status.notin_(["queued", "done", "failed", "cancelled", "awaiting_plan", "needs_review"]),
                Run.finished_at.is_(None),
            )
        ).scalars().all()
        for run in stuck:
            run.status = "failed"
            run.error = "Server restarted while run was in progress. Use /resume to retry."
            run.locked_by = None
            run.locked_at = None
            run.heartbeat_at = None
        if stuck:
            db.commit()
            print(f"[worker] reconciled {len(stuck)} orphaned run(s)", flush=True)


if __name__ == "__main__":
    # Allow `python worker.py <run_id>` for manual one-shot execution.
    if len(sys.argv) != 2:
        print("Usage: python worker.py <run_id>")
        sys.exit(1)
    run_job(sys.argv[1])
