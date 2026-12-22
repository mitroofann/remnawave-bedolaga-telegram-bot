from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services import grace_access_runtime, legacy_squad_restore_service
from app.services.grace_access_service import GraceAccessMode


@pytest.mark.asyncio
async def test_force_guard_checks_open_grace_sessions_when_mode_is_disabled(monkeypatch) -> None:
    monkeypatch.setattr(grace_access_runtime.grace_access_runtime, '_mode', GraceAccessMode.DISABLED)
    acquire_lock = AsyncMock()
    monkeypatch.setattr(grace_access_runtime, '_acquire_database_lock', acquire_lock)
    result = MagicMock()
    result.scalars.return_value.all.return_value = [17]
    db = SimpleNamespace(
        get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name='postgresql')),
        execute=AsyncMock(return_value=result),
    )

    open_ids = await grace_access_runtime.lock_grace_sensitive_panel_updates(db, (17,), force_guard=True)

    assert open_ids == {17}
    acquire_lock.assert_awaited_once_with(db, 17)
    db.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_restore_worker_defers_an_open_grace_overlay(monkeypatch) -> None:
    seen_kwargs: dict = {}

    @asynccontextmanager
    async def fake_lease(subscription_id: int, **kwargs):
        seen_kwargs.update(kwargs)
        yield SimpleNamespace(subscription=object(), has_open_grace=True)

    monkeypatch.setattr(legacy_squad_restore_service, 'grace_sensitive_panel_update', fake_lease)
    monkeypatch.setattr(legacy_squad_restore_service, 'SubscriptionService', MagicMock())

    outcome = await legacy_squad_restore_service._sync_one(MagicMock(), 42)

    assert outcome == 'grace'
    assert seen_kwargs == {'force_guard': True}


@pytest.mark.asyncio
async def test_restore_worker_blocks_when_a_persisted_grace_session_exists() -> None:
    result = MagicMock()
    result.scalar_one_or_none.return_value = 'grace-id'
    db = SimpleNamespace(execute=AsyncMock(return_value=result))

    blocked = await legacy_squad_restore_service._has_persisted_grace_session(db, 42)

    assert blocked is True
    db.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_restore_worker_retries_after_a_queue_database_failure(monkeypatch) -> None:
    drain = AsyncMock(side_effect=[RuntimeError('temporary DB failure'), (0, 0, 0)])
    pause = AsyncMock()
    monkeypatch.setattr(legacy_squad_restore_service, '_drain_once', drain)
    monkeypatch.setattr(legacy_squad_restore_service.asyncio, 'sleep', pause)

    await legacy_squad_restore_service.restore_removed_squad_panels(wait_for_grace=True)

    assert drain.await_count == 2
    pause.assert_awaited_once_with(legacy_squad_restore_service._RETRY_SECONDS)
