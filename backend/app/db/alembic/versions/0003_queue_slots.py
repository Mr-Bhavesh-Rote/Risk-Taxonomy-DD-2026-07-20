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
    op.create_table(
        "queue_slots",
        sa.Column("slot_id", sa.Integer(), primary_key=True),
        sa.Column("locked_by", sa.String(255), nullable=True),
        sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
    )

    # Add worker tracking columns to runs so the loop can heartbeat and
    # requeue stuck jobs (runs where the worker died mid-flight).
    op.add_column("runs", sa.Column("locked_by", sa.String(255), nullable=True))
    op.add_column("runs", sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("runs", sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("runs", sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    op.drop_column("runs", "attempts")
    op.drop_column("runs", "heartbeat_at")
    op.drop_column("runs", "locked_at")
    op.drop_column("runs", "locked_by")
    op.drop_table("queue_slots")
