"""Separate cancellation after erasure from jobs that may initiate payments."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261230_42"
down_revision: str | None = "20261229_41"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "subscriptions",
        sa.Column("unsettled_resumes", sa.Integer(), server_default="0", nullable=False),
    )
    op.create_table(
        "deletion_renewals",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("subscription_id", sa.Uuid(), sa.ForeignKey("subscriptions.id"), unique=True),
        sa.Column("order_id", sa.Uuid(), sa.ForeignKey("payment_orders.id"), unique=True),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("source_status", sa.String(32), nullable=False),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("reason", sa.String(48)),
        sa.Column("recipient", sa.LargeBinary()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("claim_id", sa.Uuid()),
        sa.Column("confirmed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "(subscription_id IS NULL) <> (order_id IS NULL)", name="ck_deletion_source"
        ),
        sa.CheckConstraint(
            "state IN ('pending','processing','manual_review','confirmed')",
            name="ck_deletion_state",
        ),
        sa.CheckConstraint(
            "recipient IS NULL OR (provider='telegram_stars' AND subscription_id IS NOT NULL "
            "AND state IN ('pending','processing'))",
            name="ck_deletion_recipient",
        ),
    )
    op.create_index(
        "ix_deletion_due",
        "deletion_renewals",
        ["available_at"],
        postgresql_where=sa.text("state IN ('pending','processing')"),
    )
    op.create_index(
        "ix_deletion_expiry",
        "deletion_renewals",
        ["expires_at"],
        postgresql_where=sa.text("recipient IS NOT NULL"),
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM deletion_renewals) "
            "OR EXISTS (SELECT 1 FROM subscriptions WHERE unsettled_resumes > 0)"
        )
    ):
        raise RuntimeError("Preserve the deletion reconciliation history. Roll back the app only.")
    op.drop_table("deletion_renewals")
    op.drop_column("subscriptions", "unsettled_resumes")
