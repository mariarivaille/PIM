"""API для Telegram Mini App: дела, календарь и память — те же данные, что видит бот.

Работает в одном процессе с ботом (pim.main) и ходит в БД через тот же Repository. Даты и подписи
(«пн 16.11», «19:00–20:30», «через 2 ч») считает сервер, а не браузер: так они совпадают с тем, что пишет бот.
"""

import logging
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import Body, Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel
from zoneinfo import ZoneInfo

from pim.core import calendar as cal
from pim.core.history import past_items
from pim.core.models import Event, Memory, Task, TaskEventKind, TaskStatus, User, utcnow
from pim.core.repository import Repository
from pim.core.text import event_reminder, task_reminder, useful_note
from pim.core.timeutils import WEEKDAYS_RU, day_title, format_local, humanize_until, to_local
from pim.learning.timing import MIN_HOUR_SAMPLES, MIN_SNOOZE_SAMPLES, WINDOW_DAYS, TimeProfile, load_profile
from pim.lists.matching import list_icon, normalize
from pim.sharing import joint
from pim.web.auth import InvalidInitData, validate_init_data

log = logging.getLogger(__name__)

STATIC = Path(__file__).parent / "static"
CALENDAR_DAYS = 60
HISTORY_DAYS = 60
MEMORY_SECTIONS = [("person", "Люди"), ("routine", "Распорядок и привычки"), ("preference", "Предпочтения"),
                   ("fact", "Прочее")]


def _task_group(task: Task, today: date, tz: str) -> str:
    if task.due_at is None:
        return "nodate"
    d = to_local(task.due_at, tz).date()
    if task.due_at <= utcnow() and d < today:
        return "overdue"
    if d == today:
        return "today"
    if d == today + timedelta(days=1):
        return "tomorrow"
    return "later"


def task_json(task: Task, tz: str, today: date, n: int, by_name: str | None = None) -> dict[str, Any]:
    now = utcnow()
    out: dict[str, Any] = {"id": task.id, "n": n, "title": task.title, "notes": useful_note(task.title, task.notes),
                           "group": _task_group(task, today, tz), "recurring": bool(task.rrule), "from": by_name,
                           "shared_with": getattr(task, "shared_with", None) or []}
    if task.due_at:
        local = to_local(task.due_at, tz)
        out |= {"due": format_local(task.due_at, tz), "time": f"{local:%H:%M}", "date": local.date().isoformat(),
                "in": humanize_until(task.due_at, now, tz), "passed": task.due_at <= now}
        if remind := task_reminder(task, tz):
            out["remind"] = remind
    return out


def _event_time(occ: cal.Occurrence, tz: str) -> str:
    if occ.event.all_day:
        return "Весь день"
    start, end = to_local(occ.start, tz), to_local(occ.end, tz)
    tail = f"{end:%H:%M}" if end.date() == start.date() else f"{WEEKDAYS_RU[end.weekday()]} {end:%d.%m %H:%M}"
    return f"{start:%H:%M}–{tail}"


def event_json(occ: cal.Occurrence, tz: str) -> dict[str, Any]:
    e = occ.event
    out: dict[str, Any] = {"kind": "event", "id": e.id, "title": e.title, "time": _event_time(occ, tz),
                           "sort": "00:00" if e.all_day else f"{to_local(occ.start, tz):%H:%M}",
                           "location": e.location, "notes": useful_note(e.title, e.notes), "recurring": bool(e.rrule),
                           "shared_with": getattr(e, "shared_with", None) or []}
    if remind := event_reminder(e):
        out["remind"] = remind
    return out


def _all_day_count(e: Event, tz: str) -> int:
    return max(1, (to_local(e.ends_at, tz).date() - to_local(e.starts_at, tz).date()).days) if e.all_day else 0


def memory_json(m: Memory, tz: str) -> dict[str, Any]:
    return {"id": m.id, "number": m.number, "kind": str(m.kind.value if hasattr(m.kind, "value") else m.kind),
            "content": m.content, "until": format_local(m.expires_at, tz) if m.expires_at else None}


MAX_ITEM_CHARS = 200


def habits_json(p: TimeProfile) -> dict[str, Any]:
    """То же, что /habits в чате, — по пунктам для экрана «Привычки»."""
    def hour_row(weekend: bool) -> dict:
        hour, samples = p.preferred_hour(weekend), p.samples(weekend)
        return {"title": "Выходные" if weekend else "Будни",
                "value": f"около {hour}:00" if hour is not None else None,
                "hint": None if hour is not None else f"пока мало данных: {samples} из {MIN_HOUR_SAMPLES}"}

    snooze = p.usual_snooze
    snooze_text = None if snooze is None else "на завтра" if snooze >= 24 * 60 else \
        f"на {snooze // 60} ч" if snooze >= 60 else f"на {snooze} мин"
    return {
        "window_days": WINDOW_DAYS,
        "hours": [hour_row(False), hour_row(True)],
        "bad_hours": [f"{h}:00" for h in p.bad_hours],
        "snooze": snooze_text,
        "snooze_hint": None if snooze is not None else
        f"пока мало данных: {max(p.snoozes.values(), default=0)} из {MIN_SNOOZE_SAMPLES}",
        "stats": {"reminders": p.reminders_sent, "snoozed": sum(p.snoozes.values()),
                  "done": p.samples(False) + p.samples(True)},
    }


MAX_TITLE = 500
DEFAULT_TASK_HOUR = 10  # дата без времени
DEFAULT_EVENT_MINUTES = 60


class TaskIn(BaseModel):
    """Форма дела в Mini App. date/time — локальные «YYYY-MM-DD» / «HH:MM»; без date — без срока."""
    title: str
    date: str | None = None
    time: str | None = None
    remind_before: int = 0  # минут до дела; 0 — в момент дела
    notes: str | None = None
    with_ids: list[int] = []  # общее с этими близкими (добавить можно, убрать — нет: копии у них уже есть)


class EventIn(BaseModel):
    title: str
    date: str
    all_day: bool = False
    end_date: str | None = None  # весь день: последний день включительно
    start: str | None = None
    end: str | None = None
    location: str | None = None
    notes: str | None = None
    remind_before: int | None = None  # None — не напоминать, 0 — в начале
    with_ids: list[int] = []


def _clean_title(title: str) -> str:
    title = " ".join(title.split())[:MAX_TITLE]
    if not title:
        raise HTTPException(400, "Нужно название")
    return title[:1].upper() + title[1:]


def _local(d: str, t: str | None, tz: str) -> datetime:
    try:
        day = date.fromisoformat(d)
        hm = time.fromisoformat(t) if t else time(DEFAULT_TASK_HOUR)
    except ValueError as e:
        raise HTTPException(400, "Не понял дату или время") from e
    return datetime.combine(day, hm.replace(second=0, microsecond=0), tzinfo=ZoneInfo(tz)).astimezone(timezone.utc)


def _task_due(body: TaskIn, tz: str) -> datetime | None:
    if body.date:
        return _local(body.date, body.time, tz)
    if body.time:  # время без даты — ближайшее такое: сегодня или завтра
        today = to_local(utcnow(), tz).date()
        due = _local(today.isoformat(), body.time, tz)
        return due if due > utcnow() else _local((today + timedelta(days=1)).isoformat(), body.time, tz)
    return None


def _event_span(body: EventIn, tz: str) -> tuple[datetime, datetime]:
    if body.all_day:
        start = _local(body.date, "00:00", tz)
        last = _local(body.end_date or body.date, "00:00", tz)
        if last < start:
            raise HTTPException(400, "Последний день раньше первого")
        return start, _local((to_local(last, tz).date() + timedelta(days=1)).isoformat(), "00:00", tz)
    if not body.start:
        raise HTTPException(400, "Нужно время начала")
    start = _local(body.date, body.start, tz)
    end = _local(body.date, body.end, tz) if body.end else start + timedelta(minutes=DEFAULT_EVENT_MINUTES)
    if end <= start:
        raise HTTPException(400, "Конец раньше начала")
    return start, end


def task_form(task: Task, tz: str) -> dict[str, Any]:
    out: dict[str, Any] = {"id": task.id, "title": task.title, "notes": useful_note(task.title, task.notes) or "",
                           "date": None, "time": None, "remind_before": 0,
                           "rule": cal.rule_text(task.rrule, task.due_at, tz) if task.rrule and task.due_at else None}
    if task.due_at:
        local = to_local(task.due_at, tz)
        out |= {"date": local.date().isoformat(), "time": f"{local:%H:%M}"}
        if task.remind_at and task.remind_at < task.due_at:
            out["remind_before"] = int((task.due_at - task.remind_at).total_seconds() // 60)
    return out


def event_form(e: Event, tz: str) -> dict[str, Any]:
    start, end = to_local(e.starts_at, tz), to_local(e.ends_at, tz)
    last = (end - timedelta(days=1)).date() if e.all_day else end.date()
    return {"id": e.id, "title": e.title, "all_day": e.all_day, "date": start.date().isoformat(),
            "end_date": last.isoformat(), "start": None if e.all_day else f"{start:%H:%M}",
            "end": None if e.all_day else f"{end:%H:%M}", "location": e.location or "",
            "notes": useful_note(e.title, e.notes) or "", "remind_before": e.remind_before,
            "rule": cal.rrule_text(e, tz) if e.rrule else None}


def create_app(repo: Repository, bot_token: str, on_task_changed=None) -> FastAPI:
    """on_task_changed(task_id) — убрать из чата карточки дела, закрытого в Mini App (telegram/cards.py)."""
    app = FastAPI(title="PIM", docs_url=None, redoc_url=None, openapi_url=None)

    async def current_user(authorization: str = Header(default="")) -> User:
        scheme, _, init_data = authorization.partition(" ")
        if scheme.lower() != "tma" or not init_data:
            raise HTTPException(401, "нужно открыть из Telegram")
        try:
            tg_user = validate_init_data(init_data, bot_token)
        except InvalidInitData as e:
            raise HTTPException(401, f"подпись Telegram не прошла проверку: {e}") from e
        user = await repo.get_user(tg_user["id"])
        if user is None:
            raise HTTPException(403, "сначала напиши боту")
        return user

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/api/state")
    async def state(user: User = Depends(current_user)):
        tz = user.timezone
        now = utcnow()
        today = to_local(now, tz).date()
        names = {}
        tasks = await repo.list_open_tasks(user.id)
        for t in tasks:
            if t.assigned_by and t.assigned_by not in names:
                names[t.assigned_by] = await repo.display_name(user.id, t.assigned_by)

        day_start = to_local(now, tz).replace(hour=0, minute=0, second=0, microsecond=0)
        events = await repo.list_events(user.id)
        window = cal.expand(events, day_start, day_start + timedelta(days=CALENDAR_DAYS), tz)
        days: dict[str, dict] = {}

        def day_entry(d: date) -> dict:
            key = d.isoformat()
            if key not in days:
                days[key] = {"date": key, "title": day_title(d, today), "short": f"{WEEKDAYS_RU[d.weekday()]}",
                             "num": d.day, "items": []}
            return days[key]

        periods = []
        for occ in window:
            if _all_day_count(occ.event, tz) > 1:
                start = to_local(occ.start, tz).date()
                n = _all_day_count(occ.event, tz)
                last = start + timedelta(days=n - 1)
                periods.append({"id": occ.event.id, "title": occ.event.title, "days": n,
                                "span": f"{WEEKDAYS_RU[start.weekday()]} {start:%d.%m} – "
                                        f"{WEEKDAYS_RU[last.weekday()]} {last:%d.%m}",
                                "now": start <= today <= last, "from": start.isoformat(), "to": last.isoformat(),
                                "remind": event_reminder(occ.event)})
                continue
            day_entry(to_local(occ.start, tz).date())["items"].append(event_json(occ, tz))
        for t in tasks:
            if t.due_at and day_start <= t.due_at < day_start + timedelta(days=CALENDAR_DAYS):
                local = to_local(t.due_at, tz)
                day_entry(local.date())["items"].append(
                    {"kind": "task", "id": t.id, "title": t.title, "time": f"{local:%H:%M}", "sort": f"{local:%H:%M}",
                     "notes": useful_note(t.title, t.notes), "recurring": bool(t.rrule), "remind": task_reminder(t, tz),
                     "shared_with": getattr(t, "shared_with", None) or []})
        for d in days.values():
            d["items"].sort(key=lambda i: (i["sort"], i["kind"] != "event"))

        strip = []
        for i in range(14):
            d = today + timedelta(days=i)
            entry = days.get(d.isoformat())
            strip.append({"date": d.isoformat(), "short": WEEKDAYS_RU[d.weekday()], "num": d.day,
                          "count": len(entry["items"]) if entry else 0, "weekend": d.weekday() >= 5})
        recurring = []
        for e in events:
            if e.rrule:
                occ = cal.Occurrence(e, e.starts_at, e.ends_at)
                recurring.append({"id": e.id, "title": e.title, "rule": cal.rrule_text(e, tz),
                                  "time": _event_time(occ, tz), "remind": event_reminder(e)})

        return {
            "user": {"name": user.name, "timezone": tz, "today": today.isoformat()},
            "people": [{"id": peer.id, "name": conn.alias} for conn, peer in await repo.connections(user.id)],
            "tasks": [task_json(t, tz, today, i, names.get(t.assigned_by)) for i, t in enumerate(tasks, 1)],
            "strip": strip,
            "days": [days[k] for k in sorted(days)],
            "periods": periods,
            "recurring": recurring,
        }

    @app.get("/api/history")
    async def history(user: User = Depends(current_user)):
        """«Сделано»: закрытые дела и прошедшие события за HISTORY_DAYS, по дням, новые сверху."""
        tz = user.timezone
        today = to_local(utcnow(), tz).date()
        days: dict[str, dict] = {}
        for i in await past_items(repo, user, days=HISTORY_DAYS):
            d = to_local(i.at, tz).date()
            entry = days.setdefault(d.isoformat(), {"date": d.isoformat(), "title": day_title(d, today), "items": []})
            if i.kind == "task":
                entry["items"].append({"kind": "task", "title": i.title, "time": f"{to_local(i.at, tz):%H:%M}"})
            else:
                entry["items"].append({"kind": "event", "title": i.title, "location": i.location,
                                       "time": "Весь день" if i.all_day else f"{to_local(i.at, tz):%H:%M}"})
        return {"days_back": HISTORY_DAYS, "days": list(days.values())}

    @app.get("/api/memory")
    async def memory(user: User = Depends(current_user)):
        items = await repo.list_memories(user.id)
        return {"auto": user.auto_memory,
                "sections": [{"kind": kind, "title": title,
                              "items": [memory_json(m, user.timezone) for m in items
                                        if memory_json(m, user.timezone)["kind"] == kind]}
                             for kind, title in MEMORY_SECTIONS]}

    @app.post("/api/tasks/{task_id}/done")
    async def done(task_id: int, user: User = Depends(current_user)):
        task = await repo.complete_task(user.id, task_id, user.timezone)
        if task is None:
            raise HTTPException(404, "дело не найдено или уже закрыто")
        if on_task_changed:
            await on_task_changed(task.id)
        nxt = format_local(task.due_at, user.timezone) if task.status == TaskStatus.OPEN and task.due_at else None
        return {"ok": True, "next": nxt}

    @app.post("/api/tasks/{task_id}/cancel")
    async def cancel(task_id: int, user: User = Depends(current_user)):
        task = await repo.get_task(user.id, task_id)
        if task is None or task.status != TaskStatus.OPEN:
            raise HTTPException(404, "дело не найдено или уже закрыто")
        await repo.cancel_task(user.id, task_id)
        if on_task_changed:
            await on_task_changed(task_id)
        return {"ok": True}

    @app.delete("/api/events/{event_id}")
    async def delete_event(event_id: int, user: User = Depends(current_user)):
        event = await repo.get_event(user.id, event_id)
        if event is None:
            raise HTTPException(404, "события уже нет")
        await joint.cancel_event(repo, user, event)  # общее — и у близких
        return {"ok": True}

    async def joint_ids(user: User, share_key: str | None, events: bool = False) -> list[int]:
        if not share_key:
            return []
        rows = await (repo.joint_events(share_key) if events else repo.joint_tasks(share_key))
        return [u.id for obj, u in rows if u.id != user.id
                and (not obj.cancelled if events else obj.status != TaskStatus.CANCELLED)]

    async def peers_from(user: User, ids: list[int]) -> list[User]:
        """Только свои близкие: чужой id в запросе ничего не откроет."""
        mine = {peer.id: peer for _, peer in await repo.connections(user.id)}
        return [mine[i] for i in dict.fromkeys(ids) if i in mine]

    @app.get("/api/tasks/{task_id}")
    async def get_task(task_id: int, user: User = Depends(current_user)):
        task = await repo.get_task(user.id, task_id)
        if task is None or task.status != TaskStatus.OPEN:
            raise HTTPException(404, "дело не найдено или уже закрыто")
        return task_form(task, user.timezone) | {"with_ids": await joint_ids(user, task.share_key)}

    async def save_task(user: User, body: TaskIn, task: Task | None) -> Task:
        tz = user.timezone
        due = _task_due(body, tz)
        due_changed = task is None or due != task.due_at
        if due and due_changed and due <= utcnow():
            raise HTTPException(400, "Это время уже прошло")
        remind_before = max(0, body.remind_before or 0)
        remind_at = due - timedelta(minutes=remind_before) if due and remind_before else None
        fields = {"title": _clean_title(body.title), "notes": (body.notes or "").strip() or None}
        if task is None:
            task = await repo.create_task(user.id, due_at=due, remind_at=remind_at, **fields)
        else:
            before = joint.snapshot(task)
            if due_changed or remind_at != task.remind_at:
                fields |= {"due_at": due, "remind_at": remind_at}
                if due is None:
                    fields["rrule"] = None  # без срока повторять нечего
            task = await repo.update_task(user.id, task.id, **fields)
            await joint.sync_task(repo, user, task, before)
            if on_task_changed:
                await on_task_changed(task.id)  # в карточке в чате — старое время
        if due and due_changed:
            await repo.log_event(user.id, TaskEventKind.PLANNED, due, task_id=task.id)  # время выбрал сам
        if peers := await peers_from(user, body.with_ids):
            await joint.share_task(repo, user, task, peers)
        return task

    @app.post("/api/tasks")
    async def create_task(body: TaskIn, user: User = Depends(current_user)):
        task = await save_task(user, body, None)
        return {"ok": True, "id": task.id}

    @app.patch("/api/tasks/{task_id}")
    async def edit_task(task_id: int, body: TaskIn, user: User = Depends(current_user)):
        task = await repo.get_task(user.id, task_id)
        if task is None or task.status != TaskStatus.OPEN:
            raise HTTPException(404, "дело не найдено или уже закрыто")
        await save_task(user, body, task)
        return {"ok": True}

    @app.get("/api/events/{event_id}")
    async def get_event(event_id: int, user: User = Depends(current_user)):
        event = await repo.get_event(user.id, event_id)
        if event is None:
            raise HTTPException(404, "события уже нет")
        return event_form(event, user.timezone) | {"with_ids": await joint_ids(user, event.share_key, events=True)}

    async def save_event(user: User, body: EventIn, event: Event | None) -> Event:
        tz = user.timezone
        start, end = _event_span(body, tz)
        remind = body.remind_before if body.remind_before is None or body.remind_before >= 0 else None
        fields = {"title": _clean_title(body.title), "starts_at": start, "ends_at": end, "all_day": body.all_day,
                  "location": (body.location or "").strip()[:300] or None,
                  "notes": (body.notes or "").strip() or None, "remind_before": remind}
        if event is None:
            if end <= utcnow():
                raise HTTPException(400, "Это время уже прошло")
            event = await repo.create_event(user.id, **fields)
            before = None
        else:
            before = joint.snapshot(event)
            event = await repo.update_event(user.id, event.id, **fields)
        now = utcnow()
        event = await repo.update_event(user.id, event.id, next_reminder_at=cal.next_reminder(event, now, tz, now))
        if before is not None:
            await joint.sync_event(repo, user, event, before)
        if peers := await peers_from(user, body.with_ids):
            await joint.share_event(repo, user, event, peers)
        return event

    @app.post("/api/events")
    async def create_event(body: EventIn, user: User = Depends(current_user)):
        event = await save_event(user, body, None)
        return {"ok": True, "id": event.id}

    @app.patch("/api/events/{event_id}")
    async def edit_event(event_id: int, body: EventIn, user: User = Depends(current_user)):
        event = await repo.get_event(user.id, event_id)
        if event is None:
            raise HTTPException(404, "события уже нет")
        await save_event(user, body, event)
        return {"ok": True}

    @app.get("/api/habits")
    async def habits(user: User = Depends(current_user)):
        return habits_json(await load_profile(repo, user))

    async def lists_payload(user: User) -> dict:
        shared = await repo.shared_list_ids(user.id)
        out = []
        for lst, open_, total in await repo.user_lists(user.id):
            items = await repo.list_items(lst.id)
            out.append({"id": lst.id, "name": lst.name, "icon": list_icon(lst.name), "shared": lst.id in shared,
                        "mine": lst.user_id == user.id, "open": open_, "total": total,
                        "members": await repo.list_participants(lst.id),
                        "shared_with": await repo.list_shared_with(user.id, lst.id),
                        "items": [{"id": i.id, "text": i.text, "done": i.done} for i in items]})
        return {"lists": out}

    @app.get("/api/lists")
    async def lists(user: User = Depends(current_user)):
        return await lists_payload(user)

    @app.post("/api/lists/items/{item_id}/toggle")
    async def toggle_item(item_id: int, user: User = Depends(current_user)):
        if await repo.toggle_item(user.id, item_id) is None:
            raise HTTPException(404, "этого пункта уже нет")
        return await lists_payload(user)

    @app.post("/api/lists/{list_id}/clear")
    async def clear_done(list_id: int, user: User = Depends(current_user)):
        lst = await repo.get_list(user.id, list_id)
        if lst is None:
            raise HTTPException(404, "этого списка уже нет")
        await repo.clear_done(lst.id)
        return await lists_payload(user)

    @app.post("/api/lists/{list_id}/items")
    async def add_item(list_id: int, text: str = Body(..., embed=True), user: User = Depends(current_user)):
        lst = await repo.get_list(user.id, list_id)
        if lst is None:
            raise HTTPException(404, "этого списка уже нет")
        text = " ".join(text.split())[:MAX_ITEM_CHARS]
        if not text:
            raise HTTPException(400, "пустой пункт")
        already = {normalize(i.text) for i in await repo.list_items(lst.id) if not i.done}
        if normalize(text) not in already:
            # added_by — чтобы участники общего списка получили уведомление, как при добавлении через бота
            await repo.add_items(lst.id, [text], added_by=user.id)
        return await lists_payload(user)

    @app.post("/api/lists/{list_id}/share")
    async def share_list(list_id: int, person_id: int = Body(..., embed=True), user: User = Depends(current_user)):
        lst = await repo.get_list(user.id, list_id)
        if lst is None or lst.user_id != user.id:
            raise HTTPException(404, "поделиться можно только своим списком")
        peers = await peers_from(user, [person_id])
        if not peers:
            raise HTTPException(404, "такого близкого нет")
        await joint.share_list(repo, user, lst, peers[0])
        return await lists_payload(user)

    @app.delete("/api/memory/{memory_id}")
    async def forget(memory_id: int, user: User = Depends(current_user)):
        """По id, а не по номеру: номера перестраиваются при показе /memory в чате."""
        memory = await repo.memory_by_id(user.id, memory_id)
        if memory is None or await repo.delete_memory(user.id, memory.number) is None:
            raise HTTPException(404, "такого факта нет")
        return {"ok": True}

    return app


async def serve(app: FastAPI, host: str, port: int) -> None:
    """uvicorn внутри event loop бота; сигналы остаются за aiogram — он и завершает процесс."""
    import contextlib

    import uvicorn

    class _Server(uvicorn.Server):
        @contextlib.contextmanager
        def capture_signals(self):
            yield

    await _Server(uvicorn.Config(app, host=host, port=port, log_level="warning", lifespan="off", proxy_headers=True,
                                 forwarded_allow_ips="127.0.0.1")).serve()
