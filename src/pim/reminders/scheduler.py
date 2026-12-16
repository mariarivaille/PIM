import asyncio
import logging
from datetime import datetime, timedelta
from typing import Protocol

from pim.core.calendar import Occurrence, next_reminder, occurrences
from pim.core.models import ItemList, ListItem, Task, User, utcnow
from pim.core.repository import Repository
from pim.core.timeutils import to_local
from pim.learning.timing import TimeProfile, load_profile
from pim.memory.reflection import Reflector
from pim.reminders.digest import Digest, build_digest, digest_due
from pim.reminders.dates import UpcomingDate, alerts_for_today, dates_due, occurrence_key, user_upcoming_dates
from pim.reminders.review import Review, evening_review, review_context, review_due, roll_over
from pim.reminders.weekly import Weekly, build_weekly, weekly_context, weekly_due

log = logging.getLogger(__name__)

REFLECTION_RETRY = timedelta(minutes=10)


class Notifier(Protocol):
    """Канал доставки: Telegram, позже push в приложение и т.п."""

    async def send_reminder(self, user: User, task: Task, usual_snooze: int | None = None) -> None: ...

    async def send_digest(self, user: User, digest: Digest) -> None: ...

    async def send_event_reminder(self, user: User, occurrence: Occurrence) -> None: ...

    async def send_review(self, user: User, review: Review) -> None: ...

    async def send_date_alert(self, user: User, upcoming: UpcomingDate) -> None: ...

    async def send_weekly(self, user: User, week: Weekly) -> None: ...

    # имена — как получатель зовёт этого человека (Repository.display_name)
    async def send_assignment(self, assignee: User, task: Task, by_name: str) -> None: ...

    async def send_outcome(self, by: User, task: Task, assignee_name: str) -> None: ...

    async def send_list_additions(self, recipient: User, lst: ItemList, adder_name: str,
                                  items: list[ListItem]) -> None: ...

    # общие дела, события и списки: что сделал/изменил близкий (sharing/joint.py)
    async def send_notice(self, user: User, text: str) -> None: ...


class ReminderScheduler:
    """Детерминированный поллинг БД: всё состояние в таблицах, рестарт ничего не теряет."""

    def __init__(self, repo: Repository, notifier: Notifier, poll_seconds: int,
                 reflector: Reflector | None = None, reflection_idle_minutes: int = 10):
        self._repo = repo
        self._notifier = notifier
        self._poll = poll_seconds
        self._reflector = reflector
        self._reflection_idle = timedelta(minutes=reflection_idle_minutes)
        # если LLM недоступна, не долбим её каждый тик: следующая попытка для пользователя не раньше этого
        self._reflection_retry_at: dict[int, datetime] = {}

    async def tick(self) -> int:
        now = utcnow()
        sent = 0
        profiles: dict[int, TimeProfile] = {}
        for task, user in await self._repo.due_tasks(now):
            if user.id not in profiles:
                profiles[user.id] = await load_profile(self._repo, user, now)
            try:
                await self._notifier.send_reminder(user, task, usual_snooze=profiles[user.id].usual_snooze)
            except Exception:
                # не помечаем — попробуем на следующем тике
                log.exception("failed to send reminder for task %s", task.id)
                continue
            await self._repo.mark_reminded(task.id, now)
            sent += 1
        return sent

    async def tick_events(self) -> int:
        """Напоминания о событиях календаря; у повторяющихся после отправки считается следующее."""
        now = utcnow()
        sent = 0
        for event, user in await self._repo.due_event_reminders(now):
            at = event.next_reminder_at
            lead = timedelta(minutes=event.remind_before or 0)
            # раз события, о котором напоминаем: начинается не раньше момента напоминания и не позже чем через lead
            occ = next((o for o in occurrences(event, at - timedelta(seconds=1), at + lead + timedelta(minutes=1),
                                               user.timezone) if o.start >= at - timedelta(seconds=1)), None)
            if occ is not None and occ.end > now:
                try:
                    await self._notifier.send_event_reminder(user, occ)
                except Exception:
                    log.exception("failed to send reminder for event %s", event.id)
                    continue
                sent += 1
            after = occ.start if occ is not None else now
            await self._repo.update_event(user.id, event.id,
                                          next_reminder_at=next_reminder(event, after, user.timezone, now))
        return sent

    async def tick_rollover(self) -> int:
        """Дела, оставшиеся на прошедших днях, — на сегодня (после полуночи и к утренней сводке)."""
        return len(await roll_over(self._repo, utcnow()))

    async def tick_digests(self) -> int:
        now = utcnow()
        sent = 0
        for user in await self._repo.users_with_digest():
            if not digest_due(user, now):
                continue
            try:
                await self._notifier.send_digest(user, await build_digest(self._repo, user, now))
            except Exception:
                log.exception("failed to send digest to user %s", user.id)
                continue
            await self._repo.mark_digest_sent(user.id, to_local(now, user.timezone).date().isoformat())
            sent += 1
        return sent

    async def tick_reviews(self) -> int:
        """Вечерний разбор: несделанное за сегодня переносится на завтра, итог — одним сообщением."""
        now = utcnow()
        sent = 0
        for user in await self._repo.users_with_review():
            if not review_due(user, now):
                continue
            review = await evening_review(self._repo, user, now)
            if review.should_send:
                try:
                    await self._notifier.send_review(user, review)
                except Exception:
                    log.exception("failed to send review to user %s", user.id)
                    continue
                sent += 1
                if context := review_context(review, user.timezone):
                    await self._repo.add_messages(user.id, ("assistant", context), at=now)
            # и когда разбирать нечего — помечаем день, чтобы не проверять каждые 30 секунд
            await self._repo.mark_review_sent(user.id, to_local(now, user.timezone).date().isoformat())
        return sent

    async def tick_weekly(self) -> int:
        """Воскресенье вечером: итоги недели. Если сказать нечего — молчим, но день помечаем."""
        now = utcnow()
        sent = 0
        for user in await self._repo.users_with_weekly():
            if not weekly_due(user, now):
                continue
            week = await build_weekly(self._repo, user, now)
            if not week.is_empty:
                try:
                    await self._notifier.send_weekly(user, week)
                except Exception:
                    log.exception("failed to send weekly summary to user %s", user.id)
                    continue
                sent += 1
                if context := weekly_context(week, user.timezone):
                    await self._repo.add_messages(user.id, ("assistant", context), at=now)
            await self._repo.mark_weekly_sent(user.id, to_local(now, user.timezone).date().isoformat())
        return sent

    async def tick_dates(self) -> int:
        """Раз в день: дни рождения и годовщины из памяти — за неделю, накануне и в сам день."""
        now = utcnow()
        sent = 0
        for user in await self._repo.users_for_dates():
            if not dates_due(user, now):
                continue
            for up in alerts_for_today(await user_upcoming_dates(self._repo, user, now, horizon_days=7)):
                key = occurrence_key(up.occurs)
                if await self._repo.date_alert_sent(up.memory.id, key, up.days):
                    continue
                try:
                    await self._notifier.send_date_alert(user, up)
                except Exception:
                    log.exception("failed to send date alert to user %s", user.id)
                    continue
                await self._repo.record_date_alert(up.memory.id, key, up.days)
                sent += 1
            await self._repo.mark_dates_checked(user.id, to_local(now, user.timezone).date().isoformat())
        return sent

    async def tick_shared(self) -> int:
        """Поручения близким и общие списки: кому что сообщить. Флаги в БД — ничего не теряется при рестарте."""
        sent = 0
        for task, assignee, by in await self._repo.pending_assignments():
            try:
                await self._notifier.send_assignment(assignee, task, await self._repo.display_name(assignee.id, by.id))
            except Exception:
                log.exception("failed to send assignment %s", task.id)
                continue
            await self._repo.mark_task_notified(task.id, "assign_notified_at")
            sent += 1
        for task, assignee, by in await self._repo.pending_outcomes():
            try:
                await self._notifier.send_outcome(by, task, await self._repo.display_name(by.id, assignee.id))
            except Exception:
                log.exception("failed to send outcome of %s", task.id)
                continue
            await self._repo.mark_task_notified(task.id, "outcome_notified_at")
            sent += 1
        for lst, adder_id, items in await self._repo.pending_list_additions():
            for recipient_id in await self._repo.list_participants(lst.id):
                if recipient_id == adder_id:
                    continue
                recipient = await self._repo.get_user(recipient_id)
                adder_name = await self._repo.display_name(recipient_id, adder_id)
                try:
                    await self._notifier.send_list_additions(recipient, lst, adder_name, items)
                    sent += 1
                except Exception:
                    log.exception("failed to send list additions to %s", recipient_id)
            await self._repo.mark_items_notified([i.id for i in items])
        for notice, user in await self._repo.pending_notices():
            try:
                await self._notifier.send_notice(user, notice.text)
            except Exception:
                log.exception("failed to send notice %s", notice.id)
                continue
            await self._repo.mark_notice_sent(notice.id)
            sent += 1
        return sent

    async def tick_reflection(self) -> int:
        """Разбирает затихшие разговоры и молча обновляет память (пользователь видит её только в /memory)."""
        if self._reflector is None:
            return 0
        now = utcnow()
        changed = 0
        for user in await self._repo.users_pending_reflection(idle_before=now - self._reflection_idle):
            if self._reflection_retry_at.get(user.id, now) > now:
                continue
            try:
                result = await self._reflector.reflect(user)
            except Exception:
                log.exception("reflection failed for user %s", user.id)
                self._reflection_retry_at[user.id] = now + REFLECTION_RETRY
                continue
            self._reflection_retry_at.pop(user.id, None)
            if not result.empty:
                changed += 1
        return changed

    async def run_forever(self) -> None:
        log.info("reminder scheduler started, poll every %ss", self._poll)
        while True:
            for job in (self.tick_rollover, self.tick, self.tick_events, self.tick_shared, self.tick_digests,
                        self.tick_dates, self.tick_reviews, self.tick_weekly, self.tick_reflection):
                try:
                    await job()
                except Exception:
                    log.exception("scheduler job %s failed", job.__name__)
            await asyncio.sleep(self._poll)
