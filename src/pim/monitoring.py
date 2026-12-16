"""Присмотр за ботом: о проблемах владелец узнаёт в Telegram, а не по «что-то пошло не так» у пользователей.

- Ошибки из логов (уровень ERROR) — коротким сообщением, одна и та же не чаще раза в час.
- Ключ OpenRouter — раз в час проверка срока и остатка; предупреждение не чаще раза в день на каждую проблему
  (отметки в БД, `admin_alerts`, — рестарты после деплоя не повторяют его) и не ночью — кроме «ключ не принимается».
"""

import asyncio
import html
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx

from pim.core.models import utcnow
from pim.core.repository import Repository

from pim.core.timeutils import QUIET_FROM, QUIET_TO, format_local, plural_ru, to_local

log = logging.getLogger(__name__)

Send = Callable[[str], Awaitable[None]]

ERROR_THROTTLE = timedelta(hours=1)
KEY_CHECK_EVERY = timedelta(hours=1)
KEY_EXPIRY_WARN = timedelta(days=5)
LOW_BALANCE_USD = 1.0
MAX_ALERT_CHARS = 700


def _ignored(record: logging.LogRecord) -> bool:
    """Шум, о котором писать бессмысленно: обрывы связи с Telegram aiogram переживает сам (и при них
    сообщение всё равно не дойдёт)."""
    return record.name.startswith("aiogram.dispatcher") and "fetch updates" in str(record.msg)


class ErrorAlerts(logging.Handler):
    """Логгер-обработчик: ошибки складывает в очередь, отправляет фоновая задача `run`.

    emit вызывается синхронно из любого места кода — поэтому только кладёт в deque, без сети.
    Ключ троттлинга — шаблон сообщения (без подставленных аргументов): «failed to send reminder for task %s»
    по разным делам — одна и та же проблема.
    """

    def __init__(self, send: Send, throttle: timedelta = ERROR_THROTTLE):
        super().__init__(level=logging.ERROR)
        self._send = send
        self._throttle = throttle
        self._last: dict[str, datetime] = {}
        self._queue: deque[str] = deque(maxlen=20)

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == __name__ or _ignored(record):
            return
        key = f"{record.name}:{record.msg}"
        now = utcnow()
        if (last := self._last.get(key)) and now - last < self._throttle:
            return
        self._last[key] = now
        try:
            self._queue.append(self.format_alert(record))
        except Exception:  # обработчик логов не должен ронять код, который логирует
            pass

    @staticmethod
    def format_alert(record: logging.LogRecord) -> str:
        text = record.getMessage()
        if record.exc_info and record.exc_info[1] is not None:
            exc = record.exc_info[1]
            text += f"\n{type(exc).__name__}: {exc}"
        if len(text) > MAX_ALERT_CHARS:
            text = text[:MAX_ALERT_CHARS] + "…"
        return f"⚠️ <b>Ошибка в PIM</b>\n<code>{html.escape(record.name)}</code>\n{html.escape(text)}"

    async def send_pending(self) -> int:
        sent = 0
        while self._queue:
            text = self._queue.popleft()
            try:
                await self._send(text)
                sent += 1
            except Exception as e:
                log.warning("admin alert not sent: %s", e)
        return sent

    async def run(self, every: float = 5) -> None:
        while True:
            await self.send_pending()
            await asyncio.sleep(every)


@dataclass
class KeyStatus:
    valid: bool = True
    expires_at: datetime | None = None
    key_remaining: float | None = None  # остаток лимита ключа, $
    balance: float | None = None        # остаток на счёте, $


async def fetch_key_status(api_key: str, base_url: str, client: httpx.AsyncClient | None = None) -> KeyStatus:
    headers = {"Authorization": f"Bearer {api_key}"}
    own = client is None
    client = client or httpx.AsyncClient(timeout=20)
    try:
        r = await client.get(f"{base_url}/key", headers=headers)
        if r.status_code in (401, 403):
            return KeyStatus(valid=False)
        r.raise_for_status()
        data = r.json().get("data", {})
        status = KeyStatus(key_remaining=data.get("limit_remaining"))
        if exp := data.get("expires_at"):
            status.expires_at = datetime.fromisoformat(exp.replace("Z", "+00:00"))
        r = await client.get(f"{base_url}/credits", headers=headers)
        if r.status_code == 200:
            credits = r.json().get("data", {})
            if credits.get("total_credits") is not None:
                status.balance = credits["total_credits"] - (credits.get("total_usage") or 0)
        return status
    finally:
        if own:
            await client.aclose()


def is_quiet(now: datetime, tz: str) -> bool:
    hour = to_local(now, tz).hour
    return hour >= QUIET_FROM or hour < QUIET_TO


def key_problems(status: KeyStatus, now: datetime, tz: str) -> dict[str, str]:
    """Проблема → текст. Ключи словаря — для отметки «уже предупреждал сегодня»."""
    if not status.valid:
        return {"key-invalid": "🔑 OpenRouter не принимает ключ (истёк или отозван) — бот не может отвечать. "
                               "Нужен новый ключ в .env на сервере."}
    out = {}
    if status.expires_at:
        left = status.expires_at - now
        if left <= KEY_EXPIRY_WARN:
            days = max(0, (to_local(status.expires_at, tz).date() - to_local(now, tz).date()).days)
            when = "сегодня" if days == 0 else "завтра" if days == 1 else f"через {days} {plural_ru(days, 'день', 'дня', 'дней')}"
            out["key-expiry"] = (f"🔑 Ключ OpenRouter истекает {when} — {format_local(status.expires_at, tz)}. "
                                 "Продли срок или создай новый ключ и замени его в .env на сервере.")
    low = [(v, label) for v, label in ((status.key_remaining, "на ключе"), (status.balance, "на счёте"))
           if v is not None and v < LOW_BALANCE_USD]
    if low:
        out["low-balance"] = "💸 OpenRouter: " + ", ".join(f"{label} осталось ${v:.2f}" for v, label in low) + \
                             ". Когда закончится, бот перестанет отвечать."
    return out


class KeyMonitor:
    def __init__(self, repo: Repository, send: Send, api_key: str, base_url: str, tz: str,
                 fetch: Callable[[], Awaitable[KeyStatus]] | None = None):
        self._repo = repo
        self._send = send
        self._tz = tz
        self._fetch = fetch or (lambda: fetch_key_status(api_key, base_url))

    async def check(self, now: datetime | None = None) -> list[str]:
        now = now or utcnow()
        try:
            status = await self._fetch()
        except Exception as e:  # OpenRouter недоступен — это не проблема ключа, проверим через час
            log.warning("openrouter key check failed: %s", e)
            return []
        sent = []
        day = to_local(now, self._tz).date().isoformat()
        for kind, text in key_problems(status, now, self._tz).items():
            if kind != "key-invalid" and is_quiet(now, self._tz):
                continue  # до конца срока ещё есть время — утром
            mark = f"{kind}:{day}"
            if await self._repo.admin_alert_sent(mark):
                continue
            try:
                await self._send(text)
            except Exception as e:
                log.warning("key alert not sent: %s", e)
                continue
            await self._repo.record_admin_alert(mark, now)
            sent.append(kind)
        return sent

    async def run(self) -> None:
        while True:
            await self.check()
            await asyncio.sleep(KEY_CHECK_EVERY.total_seconds())
