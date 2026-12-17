import json
import time
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from pim.core.models import utcnow
from pim.core.timeutils import parse_local, to_local
from pim.web.api import create_app
from pim.web.auth import InvalidInitData, sign_init_data, validate_init_data

from tests.conftest import TZ

TOKEN = "123456:TEST-token"


def init_data(user_id: int, age: int = 0, token: str = TOKEN) -> str:
    return sign_init_data({"auth_date": str(int(time.time()) - age), "query_id": "AAH",
                           "user": json.dumps({"id": user_id, "first_name": "Мария"}, ensure_ascii=False)}, token)


def test_validate_init_data():
    assert validate_init_data(init_data(7), TOKEN)["id"] == 7
    with pytest.raises(InvalidInitData):
        validate_init_data(init_data(7, token="999:other"), TOKEN)  # подписано чужим ботом
    with pytest.raises(InvalidInitData):
        validate_init_data(init_data(7, age=3 * 24 * 3600), TOKEN)  # старая подпись
    with pytest.raises(InvalidInitData):
        validate_init_data(init_data(7).replace("%D0%9C", "%D0%9D"), TOKEN)  # подменили данные
    with pytest.raises(InvalidInitData):
        validate_init_data("user=%7B%7D", TOKEN)


@pytest.fixture
def client(repo):
    changed = []

    async def on_changed(task_id):
        changed.append(task_id)

    c = TestClient(create_app(repo, TOKEN, on_task_changed=on_changed))
    c.changed = changed
    return c


def auth(user_id: int) -> dict:
    return {"Authorization": "tma " + init_data(user_id)}


async def test_requires_telegram_and_known_user(client, user):
    assert client.get("/api/state").status_code == 401
    assert client.get("/api/state", headers={"Authorization": "tma garbage"}).status_code == 401
    assert client.get("/api/state", headers=auth(999)).status_code == 403  # не писал боту
    assert client.get("/").status_code == 200  # сама страница открыта, данные — только с подписью


async def test_state_tasks_calendar(client, repo, user):
    now = utcnow()
    await repo.create_task(user.id, "Банк", due_at=now + timedelta(hours=2), notes="до 18:00")
    await repo.create_task(user.id, "Старое", due_at=now - timedelta(days=2))
    await repo.create_task(user.id, "Когда-нибудь")
    start = now + timedelta(days=3)
    await repo.create_event(user.id, title="Маникюр", starts_at=start, ends_at=start + timedelta(minutes=90),
                            remind_before=45)
    vac = parse_local((now + timedelta(days=10)).astimezone().strftime("%Y-%m-%dT00:00"), TZ)
    await repo.create_event(user.id, title="Отпуск", starts_at=vac, ends_at=vac + timedelta(days=5), all_day=True)
    await repo.create_event(user.id, title="Спортзал", starts_at=now + timedelta(days=1),
                            ends_at=now + timedelta(days=1, hours=2), rrule="FREQ=WEEKLY")

    data = client.get("/api/state", headers=auth(user.id)).json()
    groups = {t["title"]: t["group"] for t in data["tasks"]}
    assert groups["Старое"] == "overdue" and groups["Когда-нибудь"] == "nodate"
    assert groups["Банк"] in ("today", "tomorrow")
    assert [p["title"] for p in data["periods"]] == ["Отпуск"] and data["periods"][0]["days"] == 5
    assert data["recurring"][0]["rule"].startswith("по ")
    items = [i["title"] for d in data["days"] for i in d["items"]]
    assert "Маникюр" in items and "Отпуск" not in items  # период — отдельным блоком, а не в дне
    assert len(data["strip"]) == 14 and data["strip"][0]["date"] == data["user"]["today"]


async def test_actions(client, repo, user):
    task = await repo.create_task(user.id, "Банк", due_at=utcnow() + timedelta(hours=2))
    other_task = await repo.create_task(user.id, "Почта", due_at=utcnow() + timedelta(hours=3))
    assert client.post(f"/api/tasks/{task.id}/done", headers=auth(user.id)).json()["ok"]
    assert client.post(f"/api/tasks/{task.id}/done", headers=auth(user.id)).status_code == 404  # уже закрыто
    assert client.post(f"/api/tasks/{other_task.id}/cancel", headers=auth(user.id)).json()["ok"]
    assert client.changed == [task.id, other_task.id]  # карточки в чате уберутся
    assert await repo.list_open_tasks(user.id) == []

    event = await repo.create_event(user.id, title="Маникюр", starts_at=utcnow() + timedelta(days=1),
                                    ends_at=utcnow() + timedelta(days=1, hours=1))
    assert client.delete(f"/api/events/{event.id}", headers=auth(user.id)).json()["ok"]
    assert await repo.list_events(user.id) == []

    mem = await repo.add_memory(user.id, "Кот — Барсик")
    data = client.get("/api/memory", headers=auth(user.id)).json()
    assert any(m["content"] == "Кот — Барсик" for s in data["sections"] for m in s["items"])
    assert client.delete(f"/api/memory/{mem.id}", headers=auth(user.id)).json()["ok"]
    assert await repo.list_memories(user.id) == []


async def test_cannot_touch_other_users_data(client, repo, user):
    other = await repo.get_or_create_user(2, 200, TZ)
    task = await repo.create_task(other.id, "Чужое", due_at=utcnow() + timedelta(hours=1))
    event = await repo.create_event(other.id, title="Чужое", starts_at=utcnow() + timedelta(days=1),
                                    ends_at=utcnow() + timedelta(days=1, hours=1))
    await repo.add_memory(other.id, "Чужой факт")
    assert client.post(f"/api/tasks/{task.id}/done", headers=auth(user.id)).status_code == 404
    assert client.post(f"/api/tasks/{task.id}/cancel", headers=auth(user.id)).status_code == 404
    assert client.delete(f"/api/events/{event.id}", headers=auth(user.id)).status_code == 404
    assert client.delete("/api/memory/1", headers=auth(user.id)).status_code == 404
    data = client.get("/api/state", headers=auth(user.id)).json()
    assert data["tasks"] == [] and data["days"] == []
    assert len(await repo.list_open_tasks(other.id)) == 1


async def test_lists_and_habits(client, repo, user):
    lst = await repo.create_list(user.id, "Покупки")
    (milk,) = await repo.add_items(lst.id, ["молоко"])
    data = client.get("/api/lists", headers=auth(user.id)).json()
    assert data["lists"][0]["icon"] == "🛒" and data["lists"][0]["items"][0]["text"] == "молоко"

    data = client.post(f"/api/lists/{lst.id}/items", json={"text": "  хлеб "}, headers=auth(user.id)).json()
    client.post(f"/api/lists/{lst.id}/items", json={"text": "Хлеб"}, headers=auth(user.id))  # дубль не добавится
    data = client.post(f"/api/lists/items/{milk.id}/toggle", headers=auth(user.id)).json()
    assert [(i["text"], i["done"]) for i in data["lists"][0]["items"]] == [("хлеб", False), ("молоко", True)]
    data = client.post(f"/api/lists/{lst.id}/clear", headers=auth(user.id)).json()
    assert [i["text"] for i in data["lists"][0]["items"]] == ["хлеб"]

    habits = client.get("/api/habits", headers=auth(user.id)).json()
    assert habits["hours"][0]["title"] == "Будни" and "мало данных" in habits["hours"][0]["hint"]

    other = await repo.get_or_create_user(2, 200, TZ)
    foreign = await repo.create_list(other.id, "Чужое")
    (item,) = await repo.add_items(foreign.id, ["секрет"])
    assert client.post(f"/api/lists/items/{item.id}/toggle", headers=auth(user.id)).status_code == 404
    assert client.post(f"/api/lists/{foreign.id}/items", json={"text": "x"}, headers=auth(user.id)).status_code == 404
    assert client.post(f"/api/lists/{foreign.id}/clear", headers=auth(user.id)).status_code == 404


async def test_reminders_in_app(client, repo, user):
    now = utcnow()
    due = now + timedelta(days=1)
    await repo.create_task(user.id, "Маникюр", due_at=due, remind_at=due - timedelta(minutes=45))
    await repo.create_event(user.id, title="Врач", starts_at=now + timedelta(days=2),
                            ends_at=now + timedelta(days=2, hours=1), remind_before=0)
    data = client.get("/api/state", headers=auth(user.id)).json()
    items = {i["title"]: i for d in data["days"] for i in d["items"]}
    assert items["Маникюр"]["remind"].startswith("за 45 мин") and items["Врач"]["remind"] == "в начале"
    assert data["tasks"][0]["remind"].startswith("за 45 мин")


async def test_create_and_edit_task_in_app(client, repo, user):
    h = auth(user.id)
    tomorrow = (to_local(utcnow(), user.timezone).date() + timedelta(days=1)).isoformat()
    r = client.post("/api/tasks", headers=h, json={"title": "  маникюр ", "date": tomorrow, "time": "12:00",
                                                    "remind_before": 45, "notes": "взять карту"})
    assert r.status_code == 200
    task = await repo.get_task(user.id, r.json()["id"])
    assert task.title == "Маникюр" and task.due_at - task.remind_at == timedelta(minutes=45)
    form = client.get(f"/api/tasks/{task.id}", headers=h).json()
    assert form == {"id": task.id, "title": "Маникюр", "notes": "взять карту", "date": tomorrow, "time": "12:00",
                    "remind_before": 45, "rule": None, "with_ids": []}
    assert client.patch(f"/api/tasks/{task.id}", headers=h,
                        json={**form, "time": "15:30", "remind_before": 0}).status_code == 200
    task = await repo.get_task(user.id, task.id)
    assert f"{to_local(task.due_at, user.timezone):%H:%M}" == "15:30" and task.remind_at is None
    assert client.changed == [task.id]  # карточку в чате со старым временем убрали
    events = await repo.task_events(user.id, utcnow() - timedelta(hours=1))
    assert [e.kind for e in events] == ["planned", "planned"]  # время выбрала сама — учит умное время

    assert client.patch(f"/api/tasks/{task.id}", headers=h, json={"title": "Маникюр"}).status_code == 200
    assert (await repo.get_task(user.id, task.id)).due_at is None  # дату стёрли — без срока
    past = client.post("/api/tasks", headers=h, json={"title": "x", "date": "2020-01-01", "time": "10:00"})
    assert past.status_code == 400 and "прошло" in past.json()["detail"]
    assert client.post("/api/tasks", headers=h, json={"title": "   "}).status_code == 400
    assert client.post("/api/tasks", headers=h, json={"title": "Без срока"}).status_code == 200


async def test_create_and_edit_event_in_app(client, repo, user):
    h = auth(user.id)
    day = (to_local(utcnow(), user.timezone).date() + timedelta(days=2)).isoformat()
    r = client.post("/api/events", headers=h, json={"title": "врач", "date": day, "start": "09:00", "end": "10:30",
                                                     "location": "Ленина 5", "remind_before": 60})
    event = await repo.get_event(user.id, r.json()["id"])
    assert event.ends_at - event.starts_at == timedelta(minutes=90)
    assert event.next_reminder_at == event.starts_at - timedelta(hours=1)
    form = client.get(f"/api/events/{event.id}", headers=h).json()
    assert form["start"] == "09:00" and form["end"] == "10:30" and form["remind_before"] == 60
    form |= {"all_day": True, "end_date": (date.fromisoformat(day) + timedelta(days=2)).isoformat(),
             "remind_before": None}
    assert client.patch(f"/api/events/{event.id}", headers=h, json=form).status_code == 200
    event = await repo.get_event(user.id, event.id)
    assert event.all_day and event.ends_at - event.starts_at == timedelta(days=3) and event.next_reminder_at is None
    assert client.get(f"/api/events/{event.id}", headers=h).json()["end_date"] == form["end_date"]
    bad = client.post("/api/events", headers=h, json={"title": "x", "date": day, "start": "11:00", "end": "10:00"})
    assert bad.status_code == 400
    assert client.get("/api/events/9999", headers=h).status_code == 404


async def test_history_in_app(client, repo, user):
    now = utcnow()
    task = await repo.create_task(user.id, "Сдать анализы", due_at=now - timedelta(minutes=30))
    await repo.complete_task(user.id, task.id, user.timezone)
    yesterday = to_local(now, user.timezone).replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=1)
    await repo.create_event(user.id, title="Стоматолог", starts_at=yesterday, ends_at=yesterday + timedelta(hours=1))
    data = client.get("/api/history", headers=auth(user.id)).json()
    assert [d["title"].split(",")[0] for d in data["days"]] == ["Сегодня", "Вчера"]
    assert data["days"][0]["items"][0]["title"] == "Сдать анализы"
    assert data["days"][1]["items"][0] == {"kind": "event", "title": "Стоматолог", "location": None,
                                           "time": "12:00"}


async def test_shared_from_app(client, repo, user):
    await repo.get_or_create_user(user.id, 100, TZ, name="Мария")
    andrey = await repo.get_or_create_user(2, 200, TZ, name="Андрей")
    stranger = await repo.get_or_create_user(3, 300, TZ, name="Чужой")
    await repo.accept_invite(await repo.create_invite(user.id), andrey.id)
    h = auth(user.id)
    assert client.get("/api/state", headers=h).json()["people"] == [{"id": andrey.id, "name": "Андрей"}]
    day = (to_local(utcnow(), TZ).date() + timedelta(days=2)).isoformat()
    r = client.post("/api/tasks", headers=h, json={"title": "ИКЕА", "date": day, "time": "12:00",
                                                    "with_ids": [andrey.id, stranger.id]})
    [his] = await repo.list_open_tasks(andrey.id)
    assert his.title == "ИКЕА" and await repo.list_open_tasks(stranger.id) == []  # чужой id ничего не открывает
    form = client.get(f"/api/tasks/{r.json()['id']}", headers=h).json()
    assert form["with_ids"] == [andrey.id]
    assert client.get("/api/state", headers=h).json()["tasks"][0]["shared_with"] == ["Андрей"]

    r = client.post("/api/events", headers=h, json={"title": "Ужин", "date": day, "start": "19:00",
                                                     "with_ids": [andrey.id]})
    [ev] = await repo.list_events(andrey.id)
    assert client.patch(f"/api/events/{r.json()['id']}", headers=h,
                        json={"title": "Ужин", "date": day, "start": "20:00"}).status_code == 200
    assert (await repo.get_event(andrey.id, ev.id)).starts_at == ev.starts_at + timedelta(hours=1)
    assert client.delete(f"/api/events/{r.json()['id']}", headers=h).status_code == 200
    assert await repo.list_events(andrey.id) == []

    lst = await repo.create_list(user.id, "Покупки")
    data = client.post(f"/api/lists/{lst.id}/share", headers=h, json={"person_id": andrey.id}).json()
    assert data["lists"][0]["members"] == [user.id, andrey.id] and data["lists"][0]["shared"]
    assert client.post(f"/api/lists/{lst.id}/share", headers=h, json={"person_id": stranger.id}).status_code == 404
