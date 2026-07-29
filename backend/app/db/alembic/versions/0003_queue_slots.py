"""add queue_slots table for Postgres-backed concurrency control

Replaces Redis/RQ with a durable slot-based queue. The queue_slots table
acts as a fixed-size semaphore: N rows = N max concurrent research runs.
The background queue_loop claims slots + picks queued runs from the runs
table and releases slots when jobs finish.

Revision ID: 0003_queue_slots
Revises: 0002_planning_mode
Create Date: 2026-07-29
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0003_queue_slots"
down_revision: Union[str, None] = "0002_planning_mode"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Use IF NOT EXISTS so the migration is safe to run even if the table
    # was already created manually on the server.
    op.execute("""
        CREATE TABLE IF NOT EXISTS queue_slots (
            slot_id SERIAL PRIMARY KEY,
            locked_by VARCHAR(255),
            locked_at TIMESTAMP WITH TIME ZONE,
            heartbeat_at TIMESTAMP WITH TIME ZONE
        )
    """)

    # Add worker tracking columns to runs — each is guarded so re-running
    # on a DB that already has the column doesn't fail.
    op.execute("ALTER TABLE runs ADD COLUMN IF NOT EXISTS locked_by VARCHAR(255)")
    op.execute("ALTER TABLE runs ADD COLUMN IF NOT EXISTS locked_at TIMESTAMP WITH TIME ZONE")
    op.execute("ALTER TABLE runs ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMP WITH TIME ZONE")
    op.execute("ALTER TABLE runs ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0")


def downgrade() -> None:
    op.drop_column("runs", "attempts")
    op.drop_column("runs", "heartbeat_at")
    op.drop_column("runs", "locked_at")
    op.drop_column("runs", "locked_by")
    op.drop_table("queue_slots")
