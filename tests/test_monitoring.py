import logging
from datetime import timedelta

import httpx

from pim.core.models import utcnow
from pim.core.timeutils import parse_local
from pim.monitoring import ErrorAlerts, KeyMonitor, KeyStatus, fetch_key_status, key_problems
from tests.conftest import TZ


async def test_error_alerts_throttled_per_problem():
    sent = []

    async def send(text):
        sent.append(text)

    alerts = ErrorAlerts(send)
    logger = logging.getLogger("pim.test_alerts")
    logger.addHandler(alerts)
    try:
        try:
            raise RuntimeError("API key expired")
        except RuntimeError:
            logger.exception("agent failed")
        logger.exception("agent failed")  # та же проблема — в течение часа не повторяем
        logger.error("failed to send reminder for task %s", 1)
        logger.error("failed to send reminder for task %s", 2)
        logger.warning("просто предупреждение")
        logging.getLogger("aiogram.dispatcher").addHandler(alerts)
        logging.getLogger("aiogram.dispatcher").error("Failed to fetch updates - TelegramNetworkError")
    finally:
        logger.removeHandler(alerts)
        logging.getLogger("aiogram.dispatcher").removeHandler(alerts)
    assert await alerts.send_pending() == 2
    assert "agent failed" in sent[0] and "RuntimeError: API key expired" in sent[0]
    assert "task 1" in sent[1]


async def test_error_alerts_survive_send_failure():
    async def send(text):
        raise RuntimeError("telegram down")

    alerts = ErrorAlerts(send)
    alerts.emit(logging.LogRecord("pim.x", logging.ERROR, __file__, 1, "boom <b>", None, None))
    assert await alerts.send_pending() == 0


def test_key_problems():
    now = utcnow()
    assert key_problems(KeyStatus(expires_at=now + timedelta(days=30), key_remaining=9, balance=9), now, TZ) == {}
    soon = key_problems(KeyStatus(expires_at=now + timedelta(days=3), key_remaining=0.5, balance=7), now, TZ)
    assert set(soon) == {"key-expiry", "low-balance"}
    assert "истекает через 3 дня" in soon["key-expiry"] and "на ключе осталось $0.50" in soon["low-balance"]
    assert "на счёте" not in soon["low-balance"]
    assert set(key_problems(KeyStatus(valid=False), now, TZ)) == {"key-invalid"}


async def test_fetch_key_status():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer k"
        if request.url.path.endswith("/key"):
            return httpx.Response(200, json={"data": {"limit_remaining": 9.9, "expires_at": "2026-12-22T21:10:28.908Z"}})
        return httpx.Response(200, json={"data": {"total_credits": 10, "total_usage": 0.5}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        status = await fetch_key_status("k", "https://or.test/api/v1", client)
    assert status.valid and status.key_remaining == 9.9 and status.balance == 9.5
    assert status.expires_at.isoformat().startswith("2026-12-22T21:10:28")

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(401))) as client:
        assert not (await fetch_key_status("k", "https://or.test/api/v1", client)).valid


async def test_key_monitor_warns_once_a_day(repo):
    sent = []

    async def send(text):
        sent.append(text)

    now = parse_local("2026-12-17T12:00", TZ)

    async def fetch():
        return KeyStatus(expires_at=now + timedelta(days=2))

    monitor = KeyMonitor(repo, send, "k", "", TZ, fetch=fetch)
    assert await monitor.check(now) == ["key-expiry"]
    assert await monitor.check(now + timedelta(hours=1)) == []  # тот же день, в т.ч. после рестарта (отметка в БД)
    assert await monitor.check(now + timedelta(days=1)) == ["key-expiry"]
    assert len(sent) == 2

    async def broken():
        raise httpx.ConnectError("no network")

    assert await KeyMonitor(repo, send, "k", "", TZ, fetch=broken).check(now) == []


async def test_key_warnings_wait_for_morning(repo):
    sent = []

    async def send(text):
        sent.append(text)

    night = parse_local("2026-12-18T00:10", TZ)

    async def expiring():
        return KeyStatus(expires_at=night + timedelta(days=4))

    monitor = KeyMonitor(repo, send, "k", "", TZ, fetch=expiring)
    assert await monitor.check(night) == []
    assert await monitor.check(parse_local("2026-12-18T10:10", TZ)) == ["key-expiry"]

    async def invalid():
        return KeyStatus(valid=False)

    assert await KeyMonitor(repo, send, "k", "", TZ, fetch=invalid).check(night) == ["key-invalid"]  # не ждёт


def test_admin_chat_fallbacks():
    from pim.config import Settings

    assert Settings(_env_file=None, admin_chat_id=5, backup_chat_id=7).admin_chat == 5
    assert Settings(_env_file=None, admin_chat_id="", backup_chat_id="7", allowed_user_ids="").admin_chat == 7
    assert Settings(_env_file=None, allowed_user_ids="9,10").admin_chat == 9
    assert Settings(_env_file=None, allowed_user_ids="").admin_chat is None
