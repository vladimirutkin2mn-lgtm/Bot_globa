"""Native group story rounds and topic-local decks."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "20270102_43"
down_revision: str | None = "20261230_42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "group_story_rooms",
        sa.Column("chat_id", sa.BigInteger(), primary_key=True),
        sa.Column("topic_id", sa.BigInteger(), primary_key=True),
        sa.Column("deck", JSONB(), nullable=False),
        sa.Column("scene", sa.Integer(), nullable=False),
        sa.Column("token", sa.String(32), nullable=False),
        sa.Column("message_id", sa.BigInteger(), nullable=False),
        sa.Column("phase", sa.String(16), nullable=False),
        sa.Column("payload", sa.LargeBinary()),
        sa.Column("deadline", sa.DateTime(timezone=True)),
        sa.Column("edit_at", sa.DateTime(timezone=True)),
        sa.Column("failures", sa.Integer(), nullable=False),
    )
    op.create_index("ix_group_story_deadline", "group_story_rooms", ["deadline"])
    op.create_index("ix_group_story_edit", "group_story_rooms", ["edit_at"])


def downgrade() -> None:
    op.drop_table("group_story_rooms")
