"""Initial tender-notifier-lite schema.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-18
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "sources",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("code", sa.String(length=64), nullable=False, unique=True),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("base_url", sa.String(length=512), nullable=False),
        sa.Column("poll_interval_mins", sa.Integer(), nullable=False, server_default="30"),
        sa.Column("target_organisations", sa.JSON(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "source_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "source_id",
            sa.Integer(),
            sa.ForeignKey("sources.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("records_found", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("new_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error_message", sa.Text(), nullable=True),
    )
    op.create_index("ix_source_runs_source_id", "source_runs", ["source_id"])

    op.create_table(
        "tenders",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "source_id",
            sa.Integer(),
            sa.ForeignKey("sources.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("original_tender_id", sa.String(length=128), nullable=False),
        sa.Column("reference_no", sa.String(length=255), nullable=True),
        sa.Column("authority", sa.String(length=512), nullable=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("publish_date", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closing_date", sa.DateTime(timezone=True), nullable=True),
        sa.Column("opening_date", sa.DateTime(timezone=True), nullable=True),
        sa.Column("previous_closing_date", sa.DateTime(timezone=True), nullable=True),
        sa.Column("raw_publish_date", sa.String(length=64), nullable=True),
        sa.Column("raw_closing_date", sa.String(length=64), nullable=True),
        sa.Column("raw_opening_date", sa.String(length=64), nullable=True),
        sa.Column("official_url", sa.Text(), nullable=False),
        sa.Column("work_item_id", sa.String(length=128), nullable=True),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("match_outcome", sa.String(length=32), nullable=False, server_default="PENDING"),
        sa.Column("match_reasons", sa.JSON(), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("source_id", "original_tender_id", name="uq_tender_source_original_id"),
    )
    op.create_index("ix_tenders_source_id", "tenders", ["source_id"])
    op.create_index("ix_tenders_original_tender_id", "tenders", ["original_tender_id"])
    op.create_index("ix_tenders_authority", "tenders", ["authority"])
    op.create_index("ix_tenders_closing_date", "tenders", ["closing_date"])
    op.create_index("ix_tenders_match_outcome", "tenders", ["match_outcome"])

    op.create_table(
        "filter_rules",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("rule_type", sa.String(length=32), nullable=False),
        sa.Column("pattern", sa.String(length=255), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("rule_type", "pattern", name="uq_filter_rule_type_pattern"),
    )
    op.create_index("ix_filter_rules_rule_type", "filter_rules", ["rule_type"])

    op.create_table(
        "notification_logs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "tender_id",
            sa.Integer(),
            sa.ForeignKey("tenders.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("alert_type", sa.String(length=32), nullable=False),
        sa.Column("recipient", sa.String(length=255), nullable=False),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False, unique=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="PENDING"),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_notification_logs_tender_id", "notification_logs", ["tender_id"])
    op.create_index("ix_notification_logs_alert_type", "notification_logs", ["alert_type"])

    op.create_table(
        "tender_feedback",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "tender_id",
            sa.Integer(),
            sa.ForeignKey("tenders.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("verdict", sa.String(length=32), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_tender_feedback_tender_id", "tender_feedback", ["tender_id"])


def downgrade() -> None:
    op.drop_table("tender_feedback")
    op.drop_table("notification_logs")
    op.drop_table("filter_rules")
    op.drop_table("tenders")
    op.drop_table("source_runs")
    op.drop_table("sources")
