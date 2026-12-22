"""Apply canonical subscription state to Remnawave for migration 0122 recovery rows.

The migration restores archived squads and expiry state in the database, then
queues panel synchronization. Rows remain queued if Grace owns the panel or a
panel update fails, so the migration never loses recovery data on an outage.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import inspect, select, text

from app.config import settings
from app.database.database import AsyncSessionLocal
from app.database.models import GraceAccessSessionModel, SubscriptionStatus
from app.external.remnawave_api import UserStatus as PanelUserStatus
from app.services.grace_access_runtime import grace_sensitive_panel_update
from app.services.subscription_service import SubscriptionService, get_traffic_reset_strategy
from app.utils.subscription_utils import resolve_hwid_device_limit_for_payload


logger = structlog.get_logger(__name__)
_BATCH_SIZE = 100
_RETRY_SECONDS = 60


async def _has_persisted_grace_session(db, subscription_id: int) -> bool:
    result = await db.execute(
        select(GraceAccessSessionModel.id)
        .where(
            GraceAccessSessionModel.subscription_id == subscription_id,
            GraceAccessSessionModel.state.in_(('pending', 'active', 'restoring')),
        )
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def _sync_one(service: SubscriptionService, subscription_id: int) -> str:
    """PATCH from a fresh billing snapshot while holding Grace's per-subscription lock."""
    from app.services.subscription_service import link_subscription_panel_identity

    async with grace_sensitive_panel_update(subscription_id, force_guard=True) as lease:
        subscription = lease.subscription
        if subscription is None:
            return 'missing'
        # The shared lock protects against new Grace sessions; this query also
        # sees persisted sessions when Grace runs in false/observe mode.
        if lease.has_open_grace or await _has_persisted_grace_session(lease.db, subscription_id):
            return 'grace'

        user = subscription.user
        if user is None:
            raise RuntimeError(f'No user for subscription {subscription_id}')

        panel_user_id = (
            subscription.remnawave_id
            if settings.is_multi_tariff_enabled()
            else getattr(user, 'remnawave_id', None)
        )
        if panel_user_id is None:
            raise RuntimeError(f'No Remnawave id for subscription {subscription_id}')

        now = datetime.now(UTC)
        active = (
            subscription.status in (SubscriptionStatus.ACTIVE.value, SubscriptionStatus.TRIAL.value)
            and subscription.end_date is not None
            and subscription.end_date > now
        )
        limited = (
            subscription.status == SubscriptionStatus.LIMITED.value
            and subscription.end_date is not None
            and subscription.end_date > now
        )
        payload = {
            'user_id': panel_user_id,
            'expire_at': subscription.end_date
            if (active or limited)
            else max(subscription.end_date, now + timedelta(minutes=1)),
            'traffic_limit_bytes': service._gb_to_bytes(subscription.traffic_limit_gb),
            'traffic_limit_strategy': get_traffic_reset_strategy(subscription.tariff),
            # Explicit [] removes a temporary free squad when no paid squads remain.
            'active_internal_squads': list(subscription.connected_squads or []),
            'description': settings.format_remnawave_user_description(
                full_name=user.full_name,
                username=user.username,
                telegram_id=user.telegram_id,
                email=user.email,
                user_id=user.id,
            ),
            'telegram_id': user.telegram_id,
            'email': user.email,
        }
        if not active and not limited:
            payload['status'] = PanelUserStatus.DISABLED
        # Keep ACTIVE and LIMITED derived by Remnawave from expiry, the restored
        # tariff limit, and its authoritative usage counter. Explicitly setting
        # ACTIVE here could bypass a limit if the local usage snapshot is stale.

        hwid_limit = resolve_hwid_device_limit_for_payload(subscription)
        if hwid_limit is not None:
            payload['hwid_device_limit'] = hwid_limit
        user_tag = service._resolve_user_tag(subscription)
        if user_tag is not None:
            payload['tag'] = user_tag
        external_squad = subscription.tariff.external_squad_uuid if subscription.tariff else None
        if external_squad is not None:
            payload['external_squad_uuid'] = external_squad

        async with service.get_api_client() as api:
            updated = await api.update_user(**payload)
        if updated is None:
            raise RuntimeError(f'Remnawave returned no user for subscription {subscription_id}')

        subscription.subscription_url = updated.subscription_url
        subscription.subscription_crypto_link = updated.happ_crypto_link
        await link_subscription_panel_identity(lease.db, subscription, panel_user_id)
        await lease.db.flush()
        return 'synced'


async def _next_ids(after_id: int) -> list[int] | None:
    async with AsyncSessionLocal() as db:
        if not await db.run_sync(lambda sync_db: inspect(sync_db.get_bind()).has_table('subscription_squad_restore_queue')):
            return None
        rows = await db.execute(
            text(
                'SELECT subscription_id FROM subscription_squad_restore_queue '
                'WHERE subscription_id > :after_id ORDER BY subscription_id LIMIT :limit'
            ),
            {'after_id': after_id, 'limit': _BATCH_SIZE},
        )
        return [int(row[0]) for row in rows.all()]


async def _delete_queue_row(subscription_id: int) -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(
            text('DELETE FROM subscription_squad_restore_queue WHERE subscription_id = :id'),
            {'id': subscription_id},
        )
        await db.commit()


async def _drain_once(*, wait_for_grace: bool) -> tuple[int, int, int]:
    service = SubscriptionService()
    cursor = 0
    synced = failed = blocked = 0
    while True:
        ids = await _next_ids(cursor)
        if ids is None or not ids:
            break
        cursor = ids[-1]
        for subscription_id in ids:
            try:
                outcome = await _sync_one(service, subscription_id)
                if outcome == 'grace':
                    blocked += 1
                    continue
                await _delete_queue_row(subscription_id)
                synced += 1
            except Exception:
                failed += 1
                logger.exception(
                    'Legacy squad panel restore failed; retry row retained',
                    subscription_id=subscription_id,
                )
        if len(ids) < _BATCH_SIZE:
            break

    logger.info('Legacy squad restore pass complete', synced=synced, failed=failed, grace_owned=blocked)
    return synced, failed, blocked


async def restore_removed_squad_panels(*, wait_for_grace: bool = False) -> None:
    """Drain queued recovery work, retry failures, and optionally wait for Grace sessions."""
    while True:
        try:
            _, failed, blocked = await _drain_once(wait_for_grace=wait_for_grace)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Queue reads/deletes can fail before a row-level handler is reached.
            # Keep the durable work for the next pass instead of silently killing
            # this startup task after one transient database outage.
            logger.exception('Legacy squad restore pass failed; queued rows retained')
            await asyncio.sleep(_RETRY_SECONDS)
            continue

        if failed or (blocked and wait_for_grace):
            await asyncio.sleep(_RETRY_SECONDS)
            continue
        return
