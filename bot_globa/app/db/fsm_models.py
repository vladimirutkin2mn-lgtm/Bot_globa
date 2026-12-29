"""Durable aiogram FSM records."""

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Index, LargeBinary, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class TelegramFSMState(Base):
    """One encrypted FSM record for an aiogram storage key."""

    __tablename__ = "telegram_fsm_state"
    __table_args__ = (
        Index("ix_telegram_fsm_state_user", "user_id"),
        Index(
            "ix_fsm_draft_expiry",
            "draft_expires_at",
            postgresql_where=text("draft_expires_at IS NOT NULL"),
        ),
    )

    bot_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    thread_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, default=0)
    business_connection_id: Mapped[str] = mapped_column(String(255), primary_key=True, default="")
    destiny: Mapped[str] = mapped_column(String(255), primary_key=True, default="default")
    state: Mapped[str | None] = mapped_column(String(255))
    data_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    draft_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    draft_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
