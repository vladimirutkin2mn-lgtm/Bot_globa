"""Stop provider-managed extensions without reopening accounts or authorizing a debit."""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import BillingJob, DeletionRenewal, PaymentOrder, Subscription, User
from app.providers.payments.base import RetryableProviderError
from app.providers.payments.subscription_gateway import SubscriptionStateFact
from app.providers.payments.telegram_stars import (
    TELEGRAM_STARS_PROVIDER,
    TelegramStarsSubscriptionControl,
)
from app.services.sensitive_content import ContentPurpose, SensitiveContentCipher

_PURPOSE = ContentPurpose.DELETION_RECIPIENT
_ACTIVE = ("pending", "processing")
_MAX_ATTEMPTS = 3


class StripeStop(Protocol):
    async def cancel_deleted_subscription(
        self, subscription_id: str, owner: UUID, idempotency_key: str
    ) -> SubscriptionStateFact: ...


def _review(task: DeletionRenewal, reason: str) -> None:
    task.state = "manual_review"
    task.reason = reason
    task.claim_id = None
    task.recipient = None


def _new(provider: str, status: str, now: datetime) -> DeletionRenewal:
    return DeletionRenewal(
        id=uuid4(),
        provider=provider,
        source_status=status,
        state="pending",
        created_at=now,
        available_at=now,
        expires_at=now + timedelta(hours=24),
    )


async def record_renewal_stops(
    session: AsyncSession, user: User, now: datetime, cipher: SensitiveContentCipher | None
) -> None:
    """Called once, under the deletion's owner and order locks, before removing identifiers."""
    orders = await session.execute(
        select(PaymentOrder.id, PaymentOrder.provider, PaymentOrder.status).where(
            PaymentOrder.user_id == user.id,
            PaymentOrder.mode == "subscription_initial",
            PaymentOrder.status.in_(("creating", "pending", "manual_review")),
        )
    )
    for order_id, provider, status in orders:
        # A checkout is not proof of a subscription. Its owner may pay later.
        task = _new(provider, status, now)
        task.order_id = order_id
        _review(task, "unsettled_initial")
        session.add(task)

    subscriptions = list(
        await session.scalars(
            select(Subscription)
            .where(Subscription.user_id == user.id)
            .order_by(Subscription.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    if not subscriptions:
        return
    jobs = await session.scalars(
        select(BillingJob)
        .where(
            BillingJob.job_type == "subscription_renewal",
            BillingJob.object_type == "subscription",
            BillingJob.object_id.in_([str(s.id) for s in subscriptions]),
            BillingJob.status.in_(("pending", "claimed")),
        )
        .order_by(BillingJob.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    in_flight: set[str] = set()
    for job in jobs:
        if job.status == "claimed" or job.attempt_count > 0:
            in_flight.add(job.object_id)
        job.status = "manual_review"
        job.last_error_code = "user_deleted"
        job.claimed_by = job.claim_id = job.lease_until = None

    for sub in subscriptions:
        if sub.provider == "yookassa" and str(sub.id) not in in_flight:
            # Merchant-managed renewal is disabled by the local tombstone.
            continue
        task = _new(sub.provider, sub.status, now)
        task.subscription_id = sub.id
        session.add(task)
        if sub.unsettled_resumes:
            task.reason = "resume_unsettled"
        if sub.provider == "yookassa":
            _review(task, "renewal_in_flight")
        elif sub.provider == TELEGRAM_STARS_PROVIDER:
            if not user.telegram_user_id or cipher is None:
                _review(task, "missing_recipient")
                continue
            try:
                task.recipient = cipher.encrypt_json(
                    _PURPOSE,
                    {
                        "task": str(task.id),
                        "subscription": str(sub.id),
                        "charge": sub.provider_subscription_id,
                        "owner": str(user.id),
                        "telegram": user.telegram_user_id,
                    },
                )
            except Exception:
                # Provider routing failures must never block private content erasure.
                _review(task, "recipient_unavailable")
        elif sub.provider != "stripe":
            _review(task, "unknown_provider")


async def expire_recipients(sessions: async_sessionmaker[AsyncSession], limit: int) -> None:
    """Independent of billing availability. Never let expired routing data be dispatched."""
    async with sessions.begin() as session:
        expired = await session.scalars(
            select(DeletionRenewal)
            .where(
                DeletionRenewal.recipient.is_not(None),
                DeletionRenewal.expires_at <= datetime.now(UTC),
            )
            .order_by(DeletionRenewal.expires_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        for task in expired:
            _review(task, "recipient_expired")


@dataclass(frozen=True, repr=False)
class _Claim:
    task: UUID
    token: UUID
    provider: str
    owner: UUID
    external_id: str
    expires: datetime
    telegram: int | None = field(repr=False)


class DeletionRenewalWorker:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        cipher: SensitiveContentCipher,
        stripe: StripeStop | None,
        stars: TelegramStarsSubscriptionControl | None,
    ) -> None:
        self._sessions = sessions
        self._cipher = cipher
        self._stripe = stripe
        self._stars = stars

    async def run_once(self) -> bool:
        async with self._sessions.begin() as session:
            now = datetime.now(UTC)
            task = await session.scalar(
                select(DeletionRenewal)
                .where(
                    DeletionRenewal.state.in_(_ACTIVE),
                    DeletionRenewal.available_at <= now,
                )
                .order_by(DeletionRenewal.available_at, DeletionRenewal.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if task is None:
                return False
            claim = await self._claim(session, task, now)
        if claim is None:
            return True
        # No SQL transaction is held across either external API.
        try:
            reason = await self._stop(claim)
        except (TimeoutError, RetryableProviderError):
            reason = "unknown_outcome"
        except Exception:
            # Provider exceptions may include a payment identifier or a Telegram payload.
            reason = "provider_error"
        async with self._sessions.begin() as session:
            current = await session.scalar(
                select(DeletionRenewal)
                .where(
                    DeletionRenewal.id == claim.task,
                    DeletionRenewal.claim_id == claim.token,
                    DeletionRenewal.state == "processing",
                )
                .with_for_update()
            )
            if current is None:
                return True
            now = datetime.now(UTC)
            current.claim_id = None
            if reason is None:
                current.state = "confirmed"
                current.confirmed_at = now
                current.reason = None
                current.recipient = None
            elif (
                reason == "unknown_outcome"
                and current.attempts < _MAX_ATTEMPTS
                and now < current.expires_at
            ):
                current.state = "pending"
                current.reason = reason
                current.available_at = now + timedelta(minutes=current.attempts)
            else:
                _review(current, reason)
        return True

    async def _claim(
        self, session: AsyncSession, task: DeletionRenewal, now: datetime
    ) -> _Claim | None:
        if now >= task.expires_at or task.attempts >= _MAX_ATTEMPTS:
            _review(task, "expired" if now >= task.expires_at else "attempts_exhausted")
            return None
        sub = (
            await session.get(Subscription, task.subscription_id) if task.subscription_id else None
        )
        if (
            sub is None
            or task.provider != sub.provider
            or sub.status != "canceled"
            or not sub.provider_subscription_id
            or await session.scalar(select(User.privacy_status).where(User.id == sub.user_id))
            != "deleted"
        ):
            _review(task, "invalid_source")
            return None
        if sub.unsettled_resumes:
            # A prior request may still enable auto-renewal. A timeout never proves
            # that this request failed. Keep our stop until it settles or expires.
            task.reason = "resume_unsettled"
            task.available_at = min(task.expires_at, now + timedelta(minutes=1))
            return None
        if task.provider == TELEGRAM_STARS_PROVIDER and self._stars is None:
            _review(task, "provider_unavailable")
            return None
        recipient = None
        if task.provider == TELEGRAM_STARS_PROVIDER:
            try:
                data = self._cipher.decrypt_json(_PURPOSE, task.recipient or b"")
                if (
                    not isinstance(data, dict)
                    or data.get("task") != str(task.id)
                    or data.get("subscription") != str(sub.id)
                    or data.get("owner") != str(sub.user_id)
                    or data.get("charge") != sub.provider_subscription_id
                    or type(data.get("telegram")) is not int
                    or data["telegram"] <= 0
                ):
                    raise ValueError("invalid binding")
                recipient = int(data["telegram"])
            except Exception:
                _review(task, "invalid_recipient")
                return None
        token = uuid4()
        task.claim_id = token
        task.state = "processing"
        task.attempts += 1
        task.available_at = now + timedelta(minutes=5)
        return _Claim(
            task.id,
            token,
            task.provider,
            sub.user_id,
            sub.provider_subscription_id,
            task.expires_at,
            recipient,
        )

    async def _stop(self, claim: _Claim) -> str | None:
        if datetime.now(UTC) >= claim.expires:
            return "expired"
        if claim.provider == TELEGRAM_STARS_PROVIDER and self._stars and claim.telegram:
            # Telegram sets a desired state. Never invert a previous result on retry.
            await self._stars.set_subscription_canceled(
                claim.telegram, claim.external_id, is_canceled=True
            )
            return None
        if claim.provider == "stripe" and self._stripe:
            fact = await self._stripe.cancel_deleted_subscription(
                claim.external_id, claim.owner, f"delete-renewal:{claim.task}"
            )
            if (
                fact.provider == claim.provider
                and fact.user_id == claim.owner
                and fact.provider_subscription_id == claim.external_id
                and (
                    fact.cancel_at_period_end is True
                    or fact.status in ("canceled", "incomplete_expired")
                )
            ):
                return None
            return "unverified_response"
        return "provider_unavailable"
