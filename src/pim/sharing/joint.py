"""Общие дела и события с близкими: «в субботу с Андреем в ИКЕА», «ужин с мамой в пятницу».

У каждого участника своя копия (своё напоминание, свои кнопки), копии связаны share_key. Что делает один —
видят все: сделал или убрал — закрывается у всех, изменил название/время/место — меняется у всех; остальным
приходит сообщение (`notices`, шлёт планировщик). Это не поручение (assign_task): общее дело делают вместе
или кто первый успеет.

Закрытие ловит сам репозиторий (complete_task / cancel_task зовут on_task_closed) — так его не обойти ни из
кнопок, ни из Mini App. Правки — явно: update_task внутри кода двигает сроки и по личным причинам (перенос
несделанного, «отложить»), и это не должно уезжать к близким.
"""

import html
import re
import secrets
from datetime import timedelta

from pim.core import calendar as cal
from pim.core.models import Event, ItemList, Task, TaskStatus, User, utcnow
from pim.core.repository import Repository
from pim.core.timeutils import WEEKDAYS_RU, format_local, next_occurrence, to_local

TASK_FIELDS = ("title", "notes", "due_at", "rrule")
EVENT_FIELDS = ("title", "starts_at", "ends_at", "all_day", "rrule", "location", "notes")


def without_people(title: str, names: list[str]) -> str:
    """«Поездка в ИКЕА с Андреем» → «Поездка в ИКЕА»: копия уйдёт Андрею, а что оно общее, видно по подписи «общее: Андрей»."""
    for name in names:
        for word in re.findall(r"\w{3,}", name):
            stem = re.escape(word[:max(3, len(word) - 2)])
            title = re.sub(rf"\s*,?\s*(?:вместе\s+)?с(?:о)?\s+{stem}\w*", "", title, flags=re.IGNORECASE)
    title = re.sub(r"\s{2,}", " ", title).strip(" ,")
    return title[:1].upper() + title[1:]


def new_key() -> str:
    return secrets.token_hex(8)


def _task_when(task: Task, tz: str) -> str:
    return f" — {format_local(task.due_at, tz)}" if task.due_at else ""


def _event_when(event: Event, tz: str) -> str:
    """«пт 18.12 19:00–21:00», «весь день сб 19.12–21.12»."""
    start, end = to_local(event.starts_at, tz), to_local(event.ends_at, tz)
    day = f"{WEEKDAYS_RU[start.weekday()]} {start:%d.%m}"
    if event.all_day:
        last = end - timedelta(days=1)
        return f"весь день {day}" + (f"–{last:%d.%m}" if last.date() > start.date() else "")
    tail = f"{end:%H:%M}" if end.date() == start.date() else f"{WEEKDAYS_RU[end.weekday()]} {end:%d.%m %H:%M}"
    return f"{day} {start:%H:%M}–{tail}" + (" 🔁" if event.rrule else "")


async def share_task(repo: Repository, owner: User, task: Task, peers: list[User]) -> list[User]:
    """Такое же дело — у каждого из peers (у кого его ещё нет). Возвращает, кому добавили."""
    if not task.share_key:
        task = await repo.update_task(owner.id, task.id, share_key=new_key())
    have = {u.id for _, u in await repo.joint_tasks(task.share_key)}
    added = []
    for peer in peers:
        if peer.id in have or peer.id == owner.id:
            continue
        await repo.create_task(peer.id, task.title, due_at=task.due_at, rrule=task.rrule, notes=task.notes,
                               remind_at=task.remind_at, share_key=task.share_key, shared_by=owner.id)
        name = await repo.display_name(peer.id, owner.id)
        await repo.add_notice(peer.id, f"🤝 {html.escape(name)}: общее дело — <b>{html.escape(task.title)}</b>"
                                       f"{_task_when(task, peer.timezone)}")
        added.append(peer)
    return added


async def share_event(repo: Repository, owner: User, event: Event, peers: list[User]) -> list[User]:
    if not event.share_key:
        event = await repo.update_event(owner.id, event.id, share_key=new_key())
    have = {u.id for _, u in await repo.joint_events(event.share_key)}
    added = []
    now = utcnow()
    for peer in peers:
        if peer.id in have or peer.id == owner.id:
            continue
        copy = await repo.create_event(peer.id, title=event.title, starts_at=event.starts_at, ends_at=event.ends_at,
                                       all_day=event.all_day, rrule=event.rrule, location=event.location,
                                       notes=event.notes, remind_before=event.remind_before,
                                       share_key=event.share_key, shared_by=owner.id)
        await repo.update_event(peer.id, copy.id, next_reminder_at=cal.next_reminder(copy, now, peer.timezone, now))
        name = await repo.display_name(peer.id, owner.id)
        await repo.add_notice(peer.id, f"🤝 {html.escape(name)}: общее событие в календаре — "
                                       f"<b>{html.escape(event.title)}</b>, {_event_when(event, peer.timezone)}")
        added.append(peer)
    return added


async def share_list(repo: Repository, owner: User, lst: ItemList, peer: User) -> bool:
    """Открыть список близкому; ему — сообщение (раньше узнавал, только когда в список что-то добавят)."""
    if not await repo.add_list_member(lst.id, peer.id):
        return False
    name = html.escape(await repo.display_name(peer.id, owner.id))
    await repo.add_notice(peer.id, f"🤝 {name}: общий список <b>{html.escape(lst.name)}</b> — теперь он есть и у тебя")
    return True


async def on_task_closed(repo: Repository, actor_id: int, task: Task, how: str) -> int:
    """how: done | cancelled. У остальных участников дело закрывается так же (повторяющееся — переезжает
    на следующий раз). В журнал привычек их копии не пишутся: делал не он."""
    if not task.share_key:
        return 0
    changed = 0
    for copy, user in await repo.joint_tasks(task.share_key):
        if user.id == actor_id or copy.status != TaskStatus.OPEN:
            continue
        name = html.escape(await repo.display_name(user.id, actor_id))
        title = html.escape(copy.title)
        if how == "done" and copy.rrule and copy.due_at:
            nxt = task.due_at if task.status == TaskStatus.OPEN and task.due_at and task.due_at > copy.due_at else \
                next_occurrence(copy.rrule, copy.due_at, user.timezone, after=max(utcnow(), copy.due_at))
            if nxt:
                await repo.update_task(user.id, copy.id, due_at=nxt)
                await repo.add_notice(user.id, f"✅ {name}: сделано общее дело <b>{title}</b>, следующий раз — "
                                               f"{format_local(nxt, user.timezone)}")
                changed += 1
                continue
        if how == "done":
            await repo.update_task(user.id, copy.id, status=TaskStatus.DONE, completed_at=utcnow())
            await repo.add_notice(user.id, f"✅ {name}: сделано общее дело <b>{title}</b>")
        else:
            await repo.update_task(user.id, copy.id, status=TaskStatus.CANCELLED)
            await repo.add_notice(user.id, f"🗑 {name}: общее дело <b>{title}</b> больше не нужно — убрал у тебя тоже")
        changed += 1
    return changed


async def sync_task(repo: Repository, actor: User, task: Task, before: dict) -> int:
    """После правки пользователем: то же название/срок/повтор/заметки — у остальных. before — поля до правки."""
    if not task.share_key:
        return 0
    fields = {f: getattr(task, f) for f in TASK_FIELDS if getattr(task, f) != before.get(f)}
    if not fields:
        return 0
    changed = 0
    for copy, user in await repo.joint_tasks(task.share_key):
        if user.id == actor.id or copy.status != TaskStatus.OPEN:
            continue
        copy = await repo.update_task(user.id, copy.id, **fields)  # своё «напомнить заранее» едет вместе со сроком
        name = html.escape(await repo.display_name(user.id, actor.id))
        await repo.add_notice(user.id, f"✏️ {name}: изменено общее дело — <b>{html.escape(copy.title)}</b>"
                                       f"{_task_when(copy, user.timezone)}")
        changed += 1
    return changed


async def sync_event(repo: Repository, actor: User, event: Event, before: dict) -> int:
    if not event.share_key:
        return 0
    fields = {f: getattr(event, f) for f in EVENT_FIELDS if getattr(event, f) != before.get(f)}
    if not fields:
        return 0
    changed = 0
    now = utcnow()
    for copy, user in await repo.joint_events(event.share_key):
        if user.id == actor.id or copy.cancelled:
            continue
        copy = await repo.update_event(user.id, copy.id, **fields)
        await repo.update_event(user.id, copy.id, next_reminder_at=cal.next_reminder(copy, now, user.timezone, now))
        name = html.escape(await repo.display_name(user.id, actor.id))
        await repo.add_notice(user.id, f"✏️ {name}: изменено общее событие — <b>{html.escape(copy.title)}</b>, "
                                       f"{_event_when(copy, user.timezone)}")
        changed += 1
    return changed


async def cancel_event(repo: Repository, actor: User, event: Event) -> Event:
    """Убрать событие из календаря; общее — у всех участников."""
    event = await repo.update_event(actor.id, event.id, cancelled=True, next_reminder_at=None)
    if event.share_key:
        for copy, user in await repo.joint_events(event.share_key):
            if user.id == actor.id or copy.cancelled:
                continue
            await repo.update_event(user.id, copy.id, cancelled=True, next_reminder_at=None)
            name = html.escape(await repo.display_name(user.id, actor.id))
            await repo.add_notice(user.id, f"🗑 {name}: общее событие <b>{html.escape(copy.title)}</b> отменилось — "
                                           "убрал из твоего календаря")
    return event


def snapshot(obj: Task | Event) -> dict:
    """Поля до правки — для sync_task / sync_event."""
    fields = TASK_FIELDS if isinstance(obj, Task) else EVENT_FIELDS
    return {f: getattr(obj, f) for f in fields}


async def participants(repo: Repository, viewer_id: int, share_key: str | None, events: bool = False) -> list[str]:
    """Как viewer зовёт остальных участников общего дела/события."""
    if not share_key:
        return []
    rows = await (repo.joint_events(share_key) if events else repo.joint_tasks(share_key))
    alive = [u for obj, u in rows if u.id != viewer_id and
             (not obj.cancelled if events else obj.status != TaskStatus.CANCELLED)]
    return [await repo.display_name(viewer_id, u.id) for u in alive]
