"""Add tender_history, reliability columns, and WhatsApp channel tracking.

Revision ID: 0003_reliability_hardening
Revises: 0002_app_settings
Create Date: 2026-12-19
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_reliability_hardening"
down_revision: str | None = "0002_app_settings"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _has_column(inspector: sa.Inspector, table: str, column: str) -> bool:
    return column in {c["name"] for c in inspector.get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not _has_column(inspector, "tenders", "estimated_value"):
        op.add_column("tenders", sa.Column("estimated_value", sa.Float(), nullable=True))
    if not _has_column(inspector, "tenders", "status"):
        op.add_column(
            "tenders",
            sa.Column("status", sa.String(length=32), nullable=False, server_default="ACTIVE"),
        )

    if not _has_column(inspector, "source_runs", "skipped_count"):
        op.add_column(
            "source_runs",
            sa.Column("skipped_count", sa.Integer(), nullable=False, server_default="0"),
        )
    if not _has_column(inspector, "source_runs", "error_category"):
        op.add_column("source_runs", sa.Column("error_category", sa.String(length=32), nullable=True))

    if not _has_column(inspector, "notification_logs", "channel"):
        op.add_column(
            "notification_logs",
            sa.Column("channel", sa.String(length=32), nullable=False, server_default="EMAIL"),
        )
    if not _has_column(inspector, "notification_logs", "provider_message_id"):
        op.add_column(
            "notification_logs",
            sa.Column("provider_message_id", sa.String(length=255), nullable=True),
        )
    if not _has_column(inspector, "notification_logs", "retry_count"):
        op.add_column(
            "notification_logs",
            sa.Column("retry_count", sa.Integer(), nullable=False, server_default="0"),
        )

    if "tender_history" not in inspector.get_table_names():
        op.create_table(
            "tender_history",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "tender_id",
                sa.Integer(),
                sa.ForeignKey("tenders.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("change_type", sa.String(length=32), nullable=False),
            sa.Column("field_name", sa.String(length=64), nullable=False),
            sa.Column("old_value", sa.Text(), nullable=True),
            sa.Column("new_value", sa.Text(), nullable=True),
        )
        op.create_index("ix_tender_history_tender_id", "tender_history", ["tender_id"])
        op.create_index("ix_tender_history_changed_at", "tender_history", ["changed_at"])
        op.create_index("ix_tender_history_change_type", "tender_history", ["change_type"])


def downgrade() -> None:
    op.drop_table("tender_history")
    op.drop_column("notification_logs", "retry_count")
    op.drop_column("notification_logs", "provider_message_id")
    op.drop_column("notification_logs", "channel")
    op.drop_column("source_runs", "error_category")
    op.drop_column("source_runs", "skipped_count")
    op.drop_column("tenders", "status")
