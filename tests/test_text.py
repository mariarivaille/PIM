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
