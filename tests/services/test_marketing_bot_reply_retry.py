"""Ретраи отправки приветствия маркетингового бота.

Приветствие — единственная работа маркетингового бота, и потерять его легко:
соединение до api.telegram.org периодически обрывается («Connection reset by
peer»), а 2026-12-09 такой обрыв оставил без ответа живого человека. Здесь
закреплено, что транзиентные сбои повторяются, а не транзиентные — нет.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)

from app.services import marketing_bot_manager as mbm


def _network_error() -> TelegramNetworkError:
    return TelegramNetworkError(
        method=SimpleNamespace(),
        message='HTTP Client says - ClientConnectorError: Cannot connect to host api.telegram.org:443 '
        'ssl:default [Connection reset by peer]',
    )


class _FakeMessage:
    """Сообщение, чей ответ падает по заранее заданному сценарию."""

    def __init__(self, failures: list[Exception | None]) -> None:
        self._failures = list(failures)
        self.calls = 0

    def _next(self) -> None:
        self.calls += 1
        if not self._failures:
            return
        error = self._failures.pop(0)
        if error is not None:
            raise error

    async def answer(self, **kwargs: Any) -> None:
        self._next()

    async def answer_photo(self, **kwargs: Any) -> None:
        self._next()


def _make_instance(**overrides: Any) -> mbm.MarketingBotInstance:
    kwargs: dict[str, Any] = {
        'bot_id': 4,
        'name': 'Hiro VPN',
        'token': '8904689928:AAEtest-token-for-unit-tests',
        'welcome_message': 'Привет',
        'image_url': None,
        'button_text': None,
        'button_url': None,
    }
    kwargs.update(overrides)
    return mbm.MarketingBotInstance(**kwargs)


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Подменяет паузы между попытками, чтобы тест не спал по-настоящему."""
    recorded: list[float] = []

    async def fake_sleep(delay: float) -> None:
        recorded.append(delay)

    monkeypatch.setattr(mbm.asyncio, 'sleep', fake_sleep)
    return recorded


@pytest.mark.asyncio
async def test_welcome_retries_transient_network_error(sleeps: list[float]) -> None:
    """Обрыв соединения на первой попытке не съедает ответ: вторая проходит."""
    message = _FakeMessage([_network_error(), None])
    instance = _make_instance()

    await instance._send_welcome(message)

    assert message.calls == 2, 'второй попытки не было — человек остался без ответа'
    assert sleeps == [mbm.REPLY_BACKOFF_BASE_SECONDS]


@pytest.mark.asyncio
async def test_welcome_retries_server_error(sleeps: list[float]) -> None:
    """5xx от Telegram — тоже транзиентный сбой, повторяем."""
    error = TelegramServerError(method=SimpleNamespace(), message='Internal Server Error')
    message = _FakeMessage([error, None])

    await _make_instance()._send_welcome(message)

    assert message.calls == 2


@pytest.mark.asyncio
async def test_welcome_backoff_grows_and_is_capped(sleeps: list[float]) -> None:
    """Паузы растут экспоненциально и не превышают потолок."""
    message = _FakeMessage([_network_error(), _network_error(), _network_error()])

    with pytest.raises(mbm._ReplyNotDelivered):
        await _make_instance()._send_welcome(message)

    assert message.calls == mbm.REPLY_MAX_ATTEMPTS
    assert sleeps == [1.0, 2.0]
    assert all(delay <= mbm.REPLY_BACKOFF_MAX_SECONDS for delay in sleeps)


@pytest.mark.asyncio
async def test_welcome_respects_flood_control_wait(sleeps: list[float]) -> None:
    """При flood control ждём столько, сколько просит Telegram, а не свой backoff."""
    flood = TelegramRetryAfter(method=SimpleNamespace(), message='flood', retry_after=7)
    message = _FakeMessage([flood, None])

    await _make_instance()._send_welcome(message)

    assert message.calls == 2
    assert sleeps == [7]


@pytest.mark.asyncio
async def test_welcome_caps_flood_control_wait(sleeps: list[float]) -> None:
    """Слишком длинную паузу flood control обрезаем: человек уже не ждёт."""
    flood = TelegramRetryAfter(method=SimpleNamespace(), message='flood', retry_after=600)
    message = _FakeMessage([flood, None])

    await _make_instance()._send_welcome(message)

    assert sleeps == [mbm.REPLY_RETRY_AFTER_MAX_SECONDS]


@pytest.mark.asyncio
async def test_welcome_does_not_retry_forbidden(sleeps: list[float]) -> None:
    """Заблокировавший бота человек — не транзиентно: одна попытка, без пауз."""
    error = TelegramForbiddenError(method=SimpleNamespace(), message='Forbidden: bot was blocked by the user')
    message = _FakeMessage([error])

    with pytest.raises(TelegramForbiddenError):
        await _make_instance()._send_welcome(message)

    assert message.calls == 1
    assert sleeps == []


@pytest.mark.asyncio
async def test_welcome_does_not_retry_revoked_token(sleeps: list[float]) -> None:
    """Отозванный токен повтором не лечится."""
    error = TelegramUnauthorizedError(method=SimpleNamespace(), message='Unauthorized')
    message = _FakeMessage([error])

    with pytest.raises(TelegramUnauthorizedError):
        await _make_instance()._send_welcome(message)

    assert message.calls == 1
    assert sleeps == []


@pytest.mark.asyncio
async def test_welcome_reports_original_error_after_exhausting_attempts(sleeps: list[float]) -> None:
    """После всех попыток наружу уходит настоящая причина, а не обёртка."""
    original = _network_error()
    message = _FakeMessage([original, _network_error(), _network_error()])

    with pytest.raises(mbm._ReplyNotDelivered) as exc_info:
        await _make_instance()._send_welcome(message)

    assert exc_info.value.__cause__ is not None
    assert isinstance(exc_info.value.__cause__, TelegramNetworkError)


@pytest.mark.asyncio
async def test_welcome_falls_back_to_text_when_image_url_rejected(sleeps: list[float]) -> None:
    """Картинку по URL Telegram не осилил — уходит текст, а не повтор фото."""
    bad_image = TelegramBadRequest(method=SimpleNamespace(), message='failed to get HTTP URL content')
    message = _FakeMessage([bad_image, None])
    instance = _make_instance(image_url='https://example.invalid/logo.png')

    await instance._send_welcome(message)

    assert message.calls == 2, 'фолбэк на текст не сработал'
    assert sleeps == [], 'падение картинки — не транзиентный сбой, пауза не нужна'
