from datetime import timedelta

from pim.agent.tools import ToolContext, run_tool
from pim.core.history import matches, past_items
from pim.core.models import utcnow


def test_matches_russian_word_forms():
    assert matches("Приём у стоматолога", "стоматолог")
    assert matches("Стоматолог", "стоматологу")
    assert matches("Сходить в зал", "зал") and not matches("Позвонить в Зеленоград", "зал")
    assert matches("Заказать куртку для Андрея", "куртка Андрей")
    assert not matches("Заказать куртку", "куртка Андрей")
    assert matches("что угодно", None) and matches("что угодно", "")


async def test_past_items_tasks_and_events(repo, user):
    now = utcnow()
    task = await repo.create_task(user.id, "Сдать анализы", due_at=now - timedelta(hours=3))
    await repo.complete_task(user.id, task.id, user.timezone)
    weekly = await repo.create_task(user.id, "Полить цветы", due_at=now - timedelta(days=1), rrule="FREQ=WEEKLY")
    await repo.complete_task(user.id, weekly.id, user.timezone)  # повторяющееся: статус не меняется, но в истории есть
    await repo.create_event(user.id, title="Приём у стоматолога", starts_at=now - timedelta(days=40),
                            ends_at=now - timedelta(days=40) + timedelta(hours=1), location="Ленина 5")
    await repo.create_event(user.id, title="Стоматолог", starts_at=now + timedelta(days=3),
                            ends_at=now + timedelta(days=3, hours=1))  # будущее — не история
    await repo.create_event(user.id, title="Зал", starts_at=now - timedelta(days=14, hours=2),
                            ends_at=now - timedelta(days=14, hours=1), rrule="FREQ=WEEKLY")

    items = await past_items(repo, user, days=90)
    assert [i.title for i in items[:2]] == ["Полить цветы", "Сдать анализы"]  # по времени отметки, новые сверху
    assert [i.title for i in items].count("Зал") == 3  # каждый прошедший раз повторяющегося
    dentist = await past_items(repo, user, days=90, query="стоматолога")
    assert [(i.kind, i.location) for i in dentist] == [("event", "Ленина 5")]
    assert await past_items(repo, user, days=30, query="стоматолог") == []


async def test_find_history_tool(repo, user):
    now = utcnow()
    await repo.create_event(user.id, title="Приём у стоматолога", starts_at=now - timedelta(days=40),
                            ends_at=now - timedelta(days=40) + timedelta(hours=1))
    task = await repo.create_task(user.id, "Купить подарок маме", due_at=now - timedelta(hours=1))
    await repo.complete_task(user.id, task.id, user.timezone)
    ctx = ToolContext(repo, user)
    found = await run_tool(ctx, "find_history", {"query": "стоматолог"})
    assert found["found"] == 1 and found["items"][0]["event"].endswith("Приём у стоматолога")
    everything = await run_tool(ctx, "find_history", {"days": 7})
    assert everything["found"] == 1 and everything["items"][0]["done"].endswith("Купить подарок маме")
    assert "note" in await run_tool(ctx, "find_history", {"query": "космодром"})
