"""At most one live group story and one small deck per Telegram topic."""

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Index, Integer, LargeBinary, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class StoryRoom(Base):
    __tablename__ = "group_story_rooms"
    __table_args__ = (
        Index("ix_group_story_deadline", "deadline"),
        Index("ix_group_story_edit", "edit_at"),
    )

    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    topic_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # Keyed by a fresh random handle per save. No participants or originating rounds.
    deck: Mapped[dict[str, int]] = mapped_column(JSONB)
    scene: Mapped[int] = mapped_column(Integer)
    token: Mapped[str] = mapped_column(String(32))
    message_id: Mapped[int] = mapped_column(BigInteger)
    phase: Mapped[str] = mapped_column(String(16))
    payload: Mapped[bytes | None] = mapped_column(LargeBinary)
    deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    edit_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failures: Mapped[int] = mapped_column(Integer)
