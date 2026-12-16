"""Итоги недели (воскресенье вечером): что сделано, что давно висит, что ждёт на следующей неделе. Без LLM.

«Давно висит» — дело, которое пользователь откладывал не меньше STALLED_SNOOZES раз за месяц или которое открыто
дольше STALLED_DAYS: такие лучше убрать или разбить на шаги, а не переносить бесконечно. Под ними кнопки
«убрать», а в историю диалога уходит review-контекст — чтобы «разбей первое на шаги» сработало.
"""

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from pim.core.calendar import Occurrence, expand
from pim.core.models import Task, TaskEventKind, User
from pim.core.repository import Repository
from pim.core.timeutils import format_local, to_local
from pim.reminders.daily import daily_due
from pim.reminders.dates import UpcomingDate, user_upcoming_dates

SUNDAY = 6
STALLED_SNOOZES = 3
STALLED_DAYS = 14
MAX_STALLED = 3


@dataclass
class Stalled:
    task: Task
    snoozes: int
    age_days: int


@dataclass
class Weekly:
    done: list[str] = field(default_factory=list)  # названия сделанного за 7 дней, новые сверху
    stalled: list[Stalled] = field(default_factory=list)
    tasks: list[Task] = field(default_factory=list)  # дела на следующие 7 дней
    events: list[Occurrence] = field(default_factory=list)
    dates: list[UpcomingDate] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not (self.done or self.stalled or self.tasks or self.events or self.dates)


async def build_weekly(repo: Repository, user: User, now: datetime) -> Weekly:
    tz = user.timezone
    week = Weekly(done=[title for title, _ in await repo.done_history(user.id, now - timedelta(days=7), now)])
    snoozes = Counter(e.task_id for e in await repo.task_events(user.id, now - timedelta(days=30))
                      if e.kind == TaskEventKind.SNOOZED)
    day_start = to_local(now, tz).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    horizon = day_start + timedelta(days=7)
    stalled = []
    for t in await repo.list_open_tasks(user.id):
        age = (now - t.created_at).days
        if not t.rrule and not t.assigned_by and (snoozes[t.id] >= STALLED_SNOOZES or age >= STALLED_DAYS):
            stalled.append(Stalled(t, snoozes[t.id], age))
        elif t.due_at and t.due_at < horizon:
            week.tasks.append(t)
    week.stalled = sorted(stalled, key=lambda s: (s.snoozes, s.age_days), reverse=True)[:MAX_STALLED]
    shown = {s.task.id for s in week.stalled}
    # дела из «давно висит», не попавшие в тройку, — обычным порядком в планах
    week.tasks += [s.task for s in stalled if s.task.id not in shown and s.task.due_at and s.task.due_at < horizon]
    week.tasks.sort(key=lambda t: t.due_at)
    week.events = expand(await repo.list_events(user.id), day_start, horizon, tz)
    week.dates = await user_upcoming_dates(repo, user, now, horizon_days=8)
    return week


def weekly_due(user: User, now: datetime) -> bool:
    return to_local(now, user.timezone).weekday() == SUNDAY and \
        daily_due(user.weekly_time, user.last_weekly_on, user.timezone, now)


def weekly_context(week: Weekly, tz: str) -> str | None:
    """В историю диалога: пользователь видит «давно висят» без номеров — агенту нужны места и id."""
    if not week.stalled:
        return None
    lines = ["[Итоги недели] Давно висят (пользователь видит без номеров; номер — место сверху вниз). Можно "
             "предложить убрать или разбить на 2–3 маленьких шага:"]
    lines += [f"{i}. {s.task.title}" + (f" — {format_local(s.task.due_at, tz)}" if s.task.due_at else "")
              + f" (id {s.task.id})" for i, s in enumerate(week.stalled, 1)]
    return "\n".join(lines)
