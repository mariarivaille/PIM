"""Общие дела, события и списки с близкими (sharing/joint.py)."""

from datetime import timedelta

import pytest

from pim.agent.tools import ToolContext, run_tool
from pim.core.models import TaskEventKind, TaskStatus, utcnow
from pim.core.timeutils import to_local
from pim.reminders.scheduler import ReminderScheduler
from pim.telegram.keyboards import calendar_text, tasks_text
from tests.conftest import TZ


@pytest.fixture
async def pair(repo, user):
    await repo.get_or_create_user(user.id, 100, TZ, name="Мария")
    andrey = await repo.get_or_create_user(2, 200, TZ, name="Андрей Петров")
    code = await repo.create_invite(user.id)
    assert await repo.accept_invite(code, andrey.id) == user.id
    return await repo.get_user(user.id), andrey


async def notices(repo, user_id):
    return [n.text for n, u in await repo.pending_notices() if u.id == user_id]


async def test_joint_task_lifecycle(repo, pair):
    maria, andrey = pair
    m_ctx = ToolContext(repo, maria)
    res = await run_tool(m_ctx, "create_task", {"title": "Съездить в ИКЕА с Андреем", "day": "tomorrow",
                                                "time": "12:00", "with_people": "Андрею",
                                                "remind_before_minutes": 60})
    assert res["created"]["shared_with"] == "Андрей Петров"  # и без переспроса «чьё это дело»
    [mine] = await repo.list_open_tasks(maria.id)
    [his] = await repo.list_open_tasks(andrey.id)
    assert his.title == mine.title and his.due_at == mine.due_at and his.share_key == mine.share_key
    assert his.shared_by == maria.id and mine.shared_by is None and his.due_at - his.remind_at == timedelta(hours=1)
    [hello] = await notices(repo, andrey.id)
    assert hello.startswith("🤝 Мария: общее дело — <b>") and "12:00" in hello
    assert "Съездить в ИКЕА · <i>общее: Мария</i>" in tasks_text(await repo.list_open_tasks(andrey.id), TZ)
    assert "👥" not in tasks_text(await repo.list_open_tasks(andrey.id), TZ)

    # Мария переносит — у Андрея тоже, его «за час» едет следом
    await run_tool(m_ctx, "update_task", {"task_id": mine.id, "time": "15:00"})
    his = await repo.get_task(andrey.id, his.id)
    assert f"{to_local(his.due_at, TZ):%H:%M}" == "15:00" and his.due_at - his.remind_at == timedelta(hours=1)
    assert any(n.startswith("✏️ Мария: изменено общее дело") for n in await notices(repo, andrey.id))

    # Андрей сделал — закрыто и у Марии; в привычки Марии это не пишется
    await repo.complete_task(andrey.id, his.id, TZ)
    assert (await repo.get_task(maria.id, mine.id)).status == TaskStatus.DONE
    assert any(n.startswith("✅ Андрей Петров: сделано общее дело") for n in await notices(repo, maria.id))
    since = utcnow() - timedelta(minutes=5)
    assert TaskEventKind.DONE not in [e.kind for e in await repo.task_events(maria.id, since)]
    assert TaskEventKind.DONE in [e.kind for e in await repo.task_events(andrey.id, since)]


async def test_joint_cancel_and_recurring(repo, pair):
    maria, andrey = pair
    m_ctx = ToolContext(repo, maria)
    await run_tool(m_ctx, "create_task", {"title": "Купить продукты", "day": "tomorrow", "time": "19:00",
                                          "with_people": "Андрей"})
    [mine] = await repo.list_open_tasks(maria.id)
    await repo.cancel_task(maria.id, mine.id)
    assert await repo.list_open_tasks(andrey.id) == []
    assert any("больше не нужно" in n for n in await notices(repo, andrey.id))

    await run_tool(m_ctx, "create_task", {"title": "Полить цветы", "day": "tomorrow", "time": "10:00",
                                          "rrule": "FREQ=WEEKLY", "with_people": "Андрей"})
    [mine] = await repo.list_open_tasks(maria.id)
    [his] = await repo.list_open_tasks(andrey.id)
    done = await repo.complete_task(maria.id, mine.id, TZ)
    his = await repo.get_task(andrey.id, his.id)
    assert his.status == TaskStatus.OPEN and his.due_at == done.due_at == mine.due_at + timedelta(days=7)


async def test_share_existing_task_and_unknown_person(repo, pair):
    maria, andrey = pair
    m_ctx = ToolContext(repo, maria)
    await run_tool(m_ctx, "create_task", {"title": "Выбрать подарок маме", "day": "tomorrow", "time": "19:00"})
    [mine] = await repo.list_open_tasks(maria.id)
    assert "error" in await run_tool(m_ctx, "update_task", {"task_id": mine.id, "with_people": "Игорь"})
    res = await run_tool(m_ctx, "update_task", {"task_id": mine.id, "with_people": "Андрей"})
    assert res["updated"]["shared_with"] == "Андрей Петров"
    again = await run_tool(m_ctx, "update_task", {"task_id": mine.id, "with_people": "Андрей"})
    assert again["updated"]["shared_note"] == "у них это уже было"
    assert len(await repo.list_open_tasks(andrey.id)) == 1


async def test_joint_event(repo, pair):
    maria, andrey = pair
    m_ctx = ToolContext(repo, maria)
    res = await run_tool(m_ctx, "create_event", {"title": "Ужин у мамы", "day": "fri", "start": "19:00",
                                                 "end": "21:00", "location": "Ленина 5", "remind_before_minutes": 60,
                                                 "with_people": "Андрей"})
    assert res["shared_with"] == "Андрей Петров"
    [mine] = await repo.list_events(maria.id)
    [his] = await repo.list_events(andrey.id)
    assert his.starts_at == mine.starts_at and his.location == "Ленина 5"
    assert his.next_reminder_at == his.starts_at - timedelta(hours=1)
    assert "общее событие в календаре" in (await notices(repo, andrey.id))[0]
    assert "Ужин у мамы · <i>общее: Андрей Петров</i>" in calendar_text(await repo.list_events(maria.id), TZ, utcnow())

    await run_tool(m_ctx, "update_event", {"event_id": mine.id, "start": "20:00", "end": "22:00"})
    his = await repo.get_event(andrey.id, his.id)
    assert his.starts_at == mine.starts_at + timedelta(hours=1)
    assert his.next_reminder_at == his.starts_at - timedelta(hours=1)  # его напоминание пересчитано

    await run_tool(ToolContext(repo, andrey), "cancel_event", {"event_id": his.id})
    assert await repo.list_events(maria.id) == []
    assert any("отменилось" in n for n in await notices(repo, maria.id))


async def test_share_list_creates_and_notifies(repo, pair):
    maria, andrey = pair
    res = await run_tool(ToolContext(repo, maria), "share_list", {"list": "подарки на НГ", "person": "Андрей"})
    assert res["created_list"] and res["shared_list"] == "Подарки на НГ" and not res["already_shared"]
    [(lst, _, _)] = await repo.user_lists(andrey.id)
    assert lst.name == "Подарки на НГ"
    assert "общий список <b>Подарки на НГ</b>" in (await notices(repo, andrey.id))[0]
    assert "error" in await run_tool(ToolContext(repo, maria), "share_list", {"list": "другой", "person": "Игорь"})
    assert len(await repo.user_lists(maria.id)) == 1  # из-за неизвестного имени пустой список не заводится


async def test_notices_sent_by_scheduler(repo, pair):
    maria, andrey = pair
    await run_tool(ToolContext(repo, maria), "share_list", {"list": "покупки", "person": "Андрей"})
    got = []

    class Notifier:
        async def send_notice(self, user, text):
            got.append((user.id, text))

    scheduler = ReminderScheduler(repo, Notifier(), 30)
    assert await scheduler.tick_shared() == 1
    assert await scheduler.tick_shared() == 0 and got[0][0] == andrey.id


def test_without_people():
    from pim.sharing.joint import without_people

    assert without_people("Поездка в ИКЕА с Андреем", ["Андрей Петров"]) == "Поездка в ИКЕА"
    assert without_people("Ужин вместе с мамой", ["мама"]) == "Ужин"
    assert without_people("С Андреем в кино", ["Андрей"]) == "В кино"
    assert without_people("Сходить в спортзал", ["Андрей"]) == "Сходить в спортзал"


async def test_shared_title_without_peer_name(repo, pair):
    maria, andrey = pair
    await run_tool(ToolContext(repo, maria), "create_event", {"title": "Поездка в ИКЕА с Андреем", "day": "sat",
                                                              "start": "12:00", "remind_before_minutes": 60,
                                                              "with_people": "Андрей"})
    [his] = await repo.list_events(andrey.id)
    assert his.title == "Поездка в ИКЕА"
