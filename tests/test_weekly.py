from datetime import timedelta

from pim.agent.tools import ToolContext, run_tool
from pim.core.models import TaskEventKind
from pim.core.timeutils import parse_local
from pim.reminders.scheduler import ReminderScheduler
from pim.reminders.weekly import build_weekly, weekly_context, weekly_due
from pim.telegram.keyboards import STALLED_HEADER, strike_review_line, weekly_message
from tests.conftest import TZ

SUNDAY_EVENING = parse_local("2026-11-15T19:05", TZ)  # воскресенье


async def _backdate(repo, task_id, days):
    from pim.core.models import Task
    async with repo._sm() as s, s.begin():
        (await s.get(Task, task_id)).created_at = SUNDAY_EVENING - timedelta(days=days)


async def test_weekly_summary(repo, user):
    done = await repo.create_task(user.id, "Сдать анализы", due_at=SUNDAY_EVENING - timedelta(days=2))
    await repo.update_task(user.id, done.id, status="done")
    await repo.log_event(user.id, TaskEventKind.DONE, SUNDAY_EVENING - timedelta(days=2), task_id=done.id)
    old = await repo.create_task(user.id, "Разобрать документы")
    await _backdate(repo, old.id, 23)
    snoozed = await repo.create_task(user.id, "Записаться к врачу", due_at=SUNDAY_EVENING + timedelta(days=1))
    for _ in range(4):
        await repo.log_event(user.id, TaskEventKind.SNOOZED, SUNDAY_EVENING - timedelta(days=1), task_id=snoozed.id,
                             minutes=60)
    await repo.create_task(user.id, "Заказать куртку", due_at=parse_local("2026-11-17T19:00", TZ))
    await repo.create_task(user.id, "Через месяц", due_at=SUNDAY_EVENING + timedelta(days=30))
    await repo.create_event(user.id, title="Корпоратив", starts_at=parse_local("2026-11-20T20:00", TZ),
                            ends_at=parse_local("2026-11-20T23:00", TZ))

    week = await build_weekly(repo, user, SUNDAY_EVENING)
    assert week.done == ["Сдать анализы"]
    assert [s.task.title for s in week.stalled] == ["Записаться к врачу", "Разобрать документы"]
    assert [t.title for t in week.tasks] == ["Заказать куртку"]  # давно висящее и далёкое — не в планах

    text, kb = weekly_message(week, TZ, SUNDAY_EVENING)
    assert "Сделано: 1 дело" in text and "<i>Сдать анализы</i>" in text
    assert "• Записаться к врачу · отложено 4 раза" in text and "• Разобрать документы · висит 3 недели" in text
    assert "<i>Вторник, 17 ноября</i>\n<b>19:00</b>  Заказать куртку" in text
    assert "<i>Пятница, 20 ноября</i>\n<b>20:00–23:00</b>  Корпоратив" in text
    assert [b.text for row in kb.inline_keyboard for b in row] == ["🗑 Записаться к врачу", "🗑 Разобрать документы"]
    struck = strike_review_line(text, 2, STALLED_HEADER, "🗑")
    assert "<s>• Разобрать документы · висит 3 недели</s> 🗑" in struck

    context = weekly_context(week, TZ)
    assert "1. Записаться к врачу — пн 16.11" in context and f"(id {old.id})" in context


async def test_weekly_only_on_sunday_and_once(repo, user, monkeypatch):
    assert weekly_due(user, SUNDAY_EVENING) and not weekly_due(user, SUNDAY_EVENING - timedelta(days=1))
    assert not weekly_due(user, SUNDAY_EVENING - timedelta(hours=1))  # 18:05 — ещё рано
    await repo.create_task(user.id, "Заказать куртку", due_at=parse_local("2026-11-17T19:00", TZ))
    sent = []

    class Notifier:
        async def send_weekly(self, u, week):
            sent.append(week)

    monkeypatch.setattr("pim.reminders.scheduler.utcnow", lambda: SUNDAY_EVENING)
    scheduler = ReminderScheduler(repo, Notifier(), 30)
    assert await scheduler.tick_weekly() == 1
    assert await scheduler.tick_weekly() == 0 and len(sent) == 1


async def test_set_weekly_time(repo, user):
    ctx = ToolContext(repo, user)
    assert (await run_tool(ctx, "set_weekly_time", {"time": "off"}))["weekly_time"] == "off"
    assert (await repo.get_user(user.id)).weekly_time is None
    assert (await run_tool(ctx, "set_weekly_time", {"time": "20:00"}))["weekly_time"] == "20:00"
