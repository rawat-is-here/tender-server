"""Add multi-user Google Auth tables and user_id foreign keys.

Revision ID: 0004_multi_user_google_auth
Revises: 0003_reliability_hardening
Create Date: 2026-12-29
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004_multi_user_google_auth"
down_revision: str | None = "0003_reliability_hardening"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _has_column(inspector: sa.Inspector, table: str, column: str) -> bool:
    return column in {c["name"] for c in inspector.get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "users" not in tables:
        op.create_table(
            "users",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("google_sub", sa.String(length=255), nullable=True),
            sa.Column("email", sa.String(length=255), nullable=False),
            sa.Column(
                "email_verified",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("true"),
            ),
            sa.Column("display_name", sa.String(length=255), nullable=False, server_default=""),
            sa.Column("avatar_url", sa.Text(), nullable=True),
            sa.Column("role", sa.String(length=32), nullable=False, server_default="USER"),
            sa.Column(
                "is_active",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("true"),
            ),
            sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_users_google_sub", "users", ["google_sub"], unique=True)
        op.create_index("ix_users_email", "users", ["email"], unique=True)
        op.create_index("ix_users_is_active", "users", ["is_active"])

    if "user_preferences" not in tables:
        op.create_table(
            "user_preferences",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "user_id",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("selected_websites_json", sa.JSON(), nullable=False),
            sa.Column("feed_filters_json", sa.JSON(), nullable=True),
            sa.Column(
                "alerts_enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("true"),
            ),
            sa.Column("alert_recipients", sa.Text(), nullable=False, server_default=""),
            sa.Column("alert_filters_json", sa.JSON(), nullable=False),
            sa.Column(
                "whatsapp_enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("false"),
            ),
            sa.Column("whatsapp_recipients", sa.Text(), nullable=False, server_default=""),
            sa.Column("unsubscribe_token", sa.String(length=128), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_user_preferences_user_id", "user_preferences", ["user_id"], unique=True)
        op.create_index("ix_user_preferences_alerts_enabled", "user_preferences", ["alerts_enabled"])
        op.create_index(
            "ix_user_preferences_unsubscribe_token",
            "user_preferences",
            ["unsubscribe_token"],
            unique=True,
        )

    if not _has_column(inspector, "notification_logs", "user_id"):
        with op.batch_alter_table("notification_logs") as batch_op:
            batch_op.add_column(
                sa.Column(
                    "user_id",
                    sa.Integer(),
                    sa.ForeignKey("users.id", ondelete="SET NULL"),
                    nullable=True,
                )
            )
            batch_op.create_index("ix_notification_logs_user_id", ["user_id"])

    if not _has_column(inspector, "tender_feedback", "user_id"):
        with op.batch_alter_table("tender_feedback") as batch_op:
            batch_op.add_column(
                sa.Column(
                    "user_id",
                    sa.Integer(),
                    sa.ForeignKey("users.id", ondelete="SET NULL"),
                    nullable=True,
                )
            )
            batch_op.create_index("ix_tender_feedback_user_id", ["user_id"])


def downgrade() -> None:
    with op.batch_alter_table("tender_feedback") as batch_op:
        batch_op.drop_index("ix_tender_feedback_user_id")
        batch_op.drop_column("user_id")

    with op.batch_alter_table("notification_logs") as batch_op:
        batch_op.drop_index("ix_notification_logs_user_id")
        batch_op.drop_column("user_id")

    op.drop_table("user_preferences")
    op.drop_table("users")
