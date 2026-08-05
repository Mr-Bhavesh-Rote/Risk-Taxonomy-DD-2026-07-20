"""add webhook + queue columns to runs

Revision ID: 0004_runs_webhook_queue_cols
Revises: 0003_queue_slots
Create Date: 2026-08-05
"""
from alembic import op
import sqlalchemy as sa

revision = "0004_runs_webhook_queue_cols"
down_revision = "0003_queue_slots"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # locked_by / locked_at / heartbeat_at / attempts were added manually before this migration;
    # only add the three webhook columns which are genuinely missing.
    op.add_column("runs", sa.Column("webhook_url", sa.Text(), nullable=True))
    op.add_column("runs", sa.Column("client_unique_id", sa.String(255), nullable=True))
    op.add_column("runs", sa.Column("webhook_status", sa.String(20), nullable=False, server_default="pending"))


def downgrade() -> None:
    op.drop_column("runs", "webhook_status")
    op.drop_column("runs", "client_unique_id")
    op.drop_column("runs", "webhook_url")
