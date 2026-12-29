"""Index expiring Telegram drafts. Do not read or rewrite private payloads here."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261229_41"
down_revision: str | None = "20261011_40"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("telegram_fsm_state", sa.Column("draft_expires_at", sa.DateTime(timezone=True)))
    # Rows inserted by the previous image during a rolling update need a legacy check too.
    op.add_column(
        "telegram_fsm_state",
        sa.Column("draft_checked_at", sa.DateTime(timezone=True)),
    )
    op.create_index(
        "ix_fsm_draft_expiry",
        "telegram_fsm_state",
        ["draft_expires_at"],
        postgresql_where=sa.text("draft_expires_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_fsm_draft_expiry", table_name="telegram_fsm_state")
    op.drop_column("telegram_fsm_state", "draft_checked_at")
    op.drop_column("telegram_fsm_state", "draft_expires_at")
