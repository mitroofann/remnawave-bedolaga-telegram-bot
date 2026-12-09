"""Уведомление при выходе подписки из free-окна.

Форковый блок в ``extend_subscription`` ссылался на ``get_user_by_id``,
``get_texts`` и ``build_miniapp_or_callback_button``, не импортировав их.
Имена резолвятся в момент вызова, поэтому продление работало — а на первом
же выходе из free-окна блок падал с NameError, уведомление не уходило и
пользователь оставался без инструкции обновить подписку.

Тест ловит именно регрессию «не импортировали»: он проходит через реальный
``extend_subscription`` и проверяет, что уведомление дошло до сервиса доставки.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.database.crud import subscription as sub_crud


def _subscription(**overrides):
    sub = MagicMock()
    sub._converted_from_trial = False
    sub.purchased_traffic_gb = 0
    sub.traffic_used_gb = 0.0
    sub.traffic_reset_at = None
    sub.autopay_days_before = 3
    sub.connected_squads = []
    sub.id = 1
    sub.user_id = 7
    sub.is_trial = False
    sub.tariff_id = None
    sub.status = 'active'
    sub.end_date = datetime.now(UTC) + timedelta(days=1)
    sub.traffic_limit_gb = 100
    sub.device_limit = 1
    for key, value in overrides.items():
        setattr(sub, key, value)
    return sub


def _db():
    db = AsyncMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.flush = AsyncMock()
    db.add = MagicMock()
    result = MagicMock()
    result.scalars.return_value.first.return_value = None
    result.scalars.return_value.all.return_value = []
    result.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=result)
    return db


@pytest.fixture(autouse=True)
def _quiet_extend(monkeypatch):
    """Гасим соседние ветки extend_subscription, не относящиеся к уведомлению."""
    monkeypatch.setattr(sub_crud, '_lock_subscription_row', AsyncMock())
    monkeypatch.setattr(sub_crud, '_is_free_source_tariff', AsyncMock(return_value=False))
    monkeypatch.setattr(type(sub_crud.settings), 'is_autopay_enabled_by_default', lambda self: False)

    # По умолчанию подписка НЕ в free-окне. Без явного False мок сервиса
    # возвращает truthy-объект, и тест «вне окна» проходил бы по случайности.
    from app.services import expire_squad_service

    monkeypatch.setattr(expire_squad_service, 'is_free_window_active', lambda _sub: False)
    monkeypatch.setattr(expire_squad_service, 'has_expire_disabled_squads', lambda _sub: False)


@pytest.fixture
def free_window(monkeypatch):
    """Подписка считается вышедшей из free-окна."""
    from app.services import expire_squad_service

    monkeypatch.setattr(expire_squad_service, 'is_free_window_active', lambda _sub: True)
    monkeypatch.setattr(expire_squad_service, 'has_expire_disabled_squads', lambda _sub: False)


@pytest.fixture
def delivered(monkeypatch):
    """Ловим уведомление и подменяем получателя и тексты."""
    sent: list[dict] = []

    from app.services import notification_delivery_service as nds

    async def fake_send(**kwargs):
        sent.append(kwargs)
        return True

    monkeypatch.setattr(nds.notification_delivery_service, 'send_notification', fake_send)

    user = MagicMock()
    user.id = 7
    user.language = 'ru'

    import app.database.crud.user as user_crud

    monkeypatch.setattr(user_crud, 'get_user_by_id', AsyncMock(return_value=user))

    from app.localization import texts as texts_module

    fake_texts = MagicMock()
    fake_texts.get.return_value = 'Подписка продлена'
    monkeypatch.setattr(texts_module, 'get_texts', lambda _lang: fake_texts)

    return sent


async def test_notifies_user_when_leaving_free_window(free_window, delivered) -> None:
    """Выход из free-окна шлёт уведомление, а не падает с NameError."""
    subscription = _subscription()

    await sub_crud.extend_subscription(_db(), subscription, 30)

    assert len(delivered) == 1, 'уведомление о выходе из free-окна не отправлено'
    assert delivered[0]['text'] == 'Подписка продлена'
    assert delivered[0]['user'].id == 7


async def test_no_notification_outside_free_window(delivered) -> None:
    """Обычное продление не шлёт это уведомление."""
    subscription = _subscription()

    await sub_crud.extend_subscription(_db(), subscription, 30)

    assert delivered == []


async def test_free_window_notification_does_not_break_extension(free_window, monkeypatch) -> None:
    """Даже если доставка упала, продление подписки остаётся успешным."""
    from app.services import notification_delivery_service as nds

    monkeypatch.setattr(
        nds.notification_delivery_service,
        'send_notification',
        AsyncMock(side_effect=RuntimeError('telegram down')),
    )

    subscription = _subscription()

    await sub_crud.extend_subscription(_db(), subscription, 30)

    assert subscription.end_date is not None
