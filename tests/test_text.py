from pim.core.text import useful_note

TITLE = "Отправить сувениры родителям через СДЭК"


def test_note_repeating_title_is_dropped():
    assert useful_note(TITLE, "Отправить через СДЭК.") is None
    assert useful_note(TITLE, "  ") is None and useful_note(TITLE, None) is None


def test_useful_notes_stay():
    assert useful_note(TITLE, "До 18:00") == "До 18:00"  # время — уже новое
    assert useful_note(TITLE, "Пункт СДЭК на Ленина, взять паспорт") == "Пункт СДЭК на Ленина, взять паспорт"
    assert useful_note("Забрать права", "Со вторника по пятницу с 10 до 16") == "Со вторника по пятницу с 10 до 16"


async def test_repository_drops_repeated_note(repo, user):
    task = await repo.create_task(user.id, TITLE, notes="Отправить через СДЭК.")
    assert task.notes is None
    task = await repo.update_task(user.id, task.id, notes="Через СДЭК")
    assert task.notes is None
    task = await repo.update_task(user.id, task.id, notes="Посылку упаковать заранее")
    assert task.notes == "Посылку упаковать заранее"


def test_reminder_labels():
    from datetime import timedelta
    from types import SimpleNamespace

    from pim.core.text import event_reminder, task_reminder
    from pim.core.timeutils import parse_local
    from tests.conftest import TZ

    due = parse_local("2030-11-26T12:00", TZ)
    assert task_reminder(SimpleNamespace(due_at=due, remind_at=due - timedelta(minutes=90)), TZ) == "за 1 ч 30 мин, в 10:30"
    assert task_reminder(SimpleNamespace(due_at=due, remind_at=due - timedelta(days=1)), TZ) == "за 1 день, пн 25.11 12:00"
    assert task_reminder(SimpleNamespace(due_at=due, remind_at=None), TZ) is None  # напомнит в само время дела
    ev = lambda before, all_day=False: SimpleNamespace(remind_before=before, all_day=all_day)  # noqa: E731
    assert event_reminder(ev(45)) == "за 45 мин" and event_reminder(ev(0)) == "в начале"
    assert event_reminder(ev(None)) is None
    assert event_reminder(ev(1440, all_day=True)) == "за 1 день, в 10:00"


async def test_reminders_shown_in_lists(repo, user):
    from datetime import timedelta

    from pim.core.models import utcnow
    from pim.telegram.keyboards import calendar_text, tasks_text

    due = utcnow() + timedelta(days=2)
    await repo.create_task(user.id, "Маникюр", due_at=due, remind_at=due - timedelta(minutes=45))
    await repo.create_task(user.id, "Позвонить", due_at=due)
    text = tasks_text(await repo.list_open_tasks(user.id), user.timezone)
    assert "Маникюр\n      🔔 за 45 мин" in text and text.count("🔔") == 1
    start = utcnow() + timedelta(days=3)
    await repo.create_event(user.id, title="Врач", starts_at=start, ends_at=start + timedelta(hours=1),
                            location="Ленина 5", remind_before=60)
    cal = calendar_text(await repo.list_events(user.id), user.timezone, utcnow())
    assert "Врач\n      📍 Ленина 5\n      🔔 за 1 ч" in cal
