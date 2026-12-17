import html
from datetime import date, datetime, timedelta

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from pim.core.calendar import Occurrence, rrule_text, rule_text
from pim.core.models import Event, ItemList, ListItem, Memory, MemoryKind, MemorySource, Task, TaskStatus, utcnow
from pim.core.text import event_reminder, task_reminder, useful_note
from pim.core.timeutils import WEEKDAYS_RU, day_title, format_local, humanize_until, plural_ru, to_local
from pim.learning.timing import MIN_HOUR_SAMPLES, MIN_SNOOZE_SAMPLES, WINDOW_DAYS, TimeProfile
from pim.lists.matching import list_icon
from pim.reminders.dates import UpcomingDate, days_until_text
from pim.reminders.digest import Digest
from pim.reminders.review import Review
from pim.reminders.weekly import Weekly

# Лимит Telegram 4096 символов, оставляем запас на разметку
MAX_MESSAGE_CHARS = 3800


class TaskAction(CallbackData, prefix="t"):
    action: str  # done | cancel | snooze | tomorrow
    task_id: int
    minutes: int = 0


class AssignAction(CallbackData, prefix="a"):
    action: str  # accept | decline | adjust
    task_id: int
    round: int = 1  # номер версии поручения: кнопки под старой версией не срабатывают


def assignment_kb(task: Task) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    rnd = task.assign_round or 1
    kb.button(text="✅ Принять", callback_data=AssignAction(action="accept", task_id=task.id, round=rnd))
    kb.button(text="✖️ Отклонить", callback_data=AssignAction(action="decline", task_id=task.id, round=rnd))
    kb.button(text="✏️ Скорректировать", callback_data=AssignAction(action="adjust", task_id=task.id, round=rnd))
    kb.adjust(2, 1)
    return kb.as_markup()


def _due_text(task: Task, tz: str) -> str:
    return format_local(task.due_at, tz) if task.due_at else "без срока"


def assign_reply_text(task: Task, name: str, accepted: bool, tz: str) -> str:
    """Другой стороне — что ответивший нажал «Принять» / «Отклонить»."""
    title = html.escape(task.title)
    if accepted:
        return f"🤝 {html.escape(name)} принимает — договорились: «{title}», {_due_text(task, tz)}"
    return f"✖️ {html.escape(name)} отклоняет: «{title}» — поручение отменено"


def counter_text(name: str, before_title: str, before_due: str, task: Task, tz: str) -> str:
    """Встречное предложение: что поменялось + карточка новой версии."""
    changes = []
    if task.title != before_title:
        changes.append(f"было «{html.escape(before_title)}» → стало «{html.escape(task.title)}»")
    if _due_text(task, tz) != before_due:
        changes.append(f"срок: {before_due} → {_due_text(task, tz)}")
    return (f"✏️ <b>{html.escape(name)} предлагает изменить поручение:</b>\n" + "\n".join(changes)
            + f"\n\n{task_card(task, tz)}")


class ReviewAction(CallbackData, prefix="r"):
    action: str  # done (вечерний разбор) | drop (итоги недели: убрать давно висящее)
    task_id: int = 0
    number: int = 0  # место строки под заголовком блока (номеров в сообщении нет)


class DateAction(CallbackData, prefix="d"):
    action: str  # gift | congrats | skip
    memory_id: int
    occurs: int  # YYYYMMDD наступления даты
    done: int = 0  # битовая маска уже нажатых кнопок: так клавиатура без состояния в БД


DATE_GIFT, DATE_CONGRATS = 1, 2
_BIRTHDAY = ("др", "д.р", "день рожд", "дня рожд", "днюх", "родил")


def _date_icon(content: str) -> str:
    text = content.casefold()
    if any(k in text for k in ("свадьб", "годовщин")):
        return "💍"
    return "🎂" if any(k in text for k in _BIRTHDAY) else "🎉"


def _age_text(up: UpcomingDate) -> str:
    if up.age is None:
        return ""
    if any(k in up.memory.content.casefold() for k in _BIRTHDAY):
        return f" — исполнится {up.age}"
    return f" — {up.age} {plural_ru(up.age, 'год', 'года', 'лет')}"


def date_alert_kb(up: UpcomingDate, done: int = 0) -> InlineKeyboardMarkup | None:
    if up.days == 0:
        return None
    occurs = int(up.occurs.strftime("%Y%m%d"))
    kb = InlineKeyboardBuilder()
    if not done & DATE_GIFT:
        kb.button(text="🎁 Напомнить купить подарок",
                  callback_data=DateAction(action="gift", memory_id=up.memory.id, occurs=occurs, done=done))
    if not done & DATE_CONGRATS:
        kb.button(text="📞 Напомнить поздравить",
                  callback_data=DateAction(action="congrats", memory_id=up.memory.id, occurs=occurs, done=done))
    if done == DATE_GIFT | DATE_CONGRATS:
        return None
    kb.button(text="👌 Не нужно", callback_data=DateAction(action="skip", memory_id=up.memory.id, occurs=occurs))
    kb.adjust(1)
    return kb.as_markup()


def date_alert_text(up: UpcomingDate) -> str:
    when = f"{WEEKDAYS_RU[up.occurs.weekday()]} {up.occurs:%d.%m}"
    what = f"{html.escape(up.memory.content)}{_age_text(up)}"
    icon = _date_icon(up.memory.content)
    if up.days == 0:
        return f"{icon} <b>Сегодня</b> — {what}\nНе забудь поздравить!"
    if up.days == 1:
        return f"{icon} <b>Завтра, {when}</b> — {what}"
    return f"{icon} <b>{days_until_text(up.days).capitalize()}, {when}</b> — {what}\nПодготовиться заранее?"


# Имена — как получатель сообщения зовёт этого человека (Repository.display_name)

def assignment_text(task: Task, by_name: str, tz: str) -> str:
    return f"📨 <b>{html.escape(by_name)} просит:</b>\n\n{task_card(task, tz)}"


def outcome_text(task: Task, assignee_name: str) -> str:
    if task.status == TaskStatus.DONE:
        return f"✅ {html.escape(assignee_name)}: «{html.escape(task.title)}» — сделано"
    return f"🗑 {html.escape(assignee_name)}: «{html.escape(task.title)}» — отменено"


def list_additions_text(lst: ItemList, adder_name: str, items: list[ListItem]) -> str:
    what = ", ".join(html.escape(i.text) for i in items)
    return f"{_list_icon(lst.name)} {html.escape(adder_name)} добавляет в «{html.escape(lst.name)}»: {what}"


def open_list_kb(lst: ItemList) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="Открыть список", callback_data=ListAction(action="open", list_id=lst.id))
    return kb.as_markup()


def people_text(people: list, invite_hint: bool = True) -> str:
    if not people:
        return ("Пока ты ни с кем не связан(а) в PIM.\n"
                "/invite — ссылка-приглашение: близкий откроет её, и вы сможете поручать друг другу дела "
                "(«напомни Андрею купить хлеб») и вести общие списки («поделись покупками с Андреем»).")
    lines = ["👥 <b>Близкие в PIM</b>"] + [
        f"• {html.escape(c.alias)}" + (f" — ещё: {html.escape(', '.join(c.nickname_list))}" if c.nickname_list else "")
        for c, _ in people]
    lines.append("\nМожно поручать дела («напомни Андрею…») и делиться списками («поделись покупками с …»).")
    if invite_hint:
        lines.append("Пригласить ещё — /invite")
    return "\n".join(lines)


class ListAction(CallbackData, prefix="l"):
    action: str  # toggle | clear | open
    list_id: int
    item_id: int = 0


# Inline-клавиатура Telegram ограничена 100 кнопками
MAX_LIST_BUTTONS = 90
_list_icon = list_icon


def shared_caption(names: list[str]) -> str:
    """Подпись общего: «👥 Андрей» (имена в именительном — склонять их код не умеет)."""
    return "👥 " + ", ".join(names) if names else ""


def list_card(lst: ItemList, items: list[ListItem], shared_with: list[str] = ()) -> tuple[str, InlineKeyboardMarkup]:
    """Список как сообщение с чекбоксами: нажатие на пункт отмечает его, «🧹» убирает отмеченные.
    shared_with — с кем список общий (как пользователь их зовёт), подписью под названием."""
    done = sum(i.done for i in items)
    title = f"{_list_icon(lst.name)} <b>{html.escape(lst.name)}</b>"
    if not items:
        text = f"{title}\nПусто"
    else:
        left = len(items) - done
        if not done:
            text = f"{title} · {left} {plural_ru(left, 'пункт', 'пункта', 'пунктов')}"
        elif left:
            text = f"{title} · осталось {left} из {len(items)}"
        else:
            text = f"{title} · всё отмечено ✅"
    if shared_with:  # в той же строке, что название и счётчик
        first, _, rest = text.partition("\n")
        text = f"{first} · {html.escape(shared_caption(list(shared_with)))}" + (f"\n{rest}" if rest else "")
    kb = InlineKeyboardBuilder()
    for item in items[:MAX_LIST_BUTTONS]:
        mark = "✅" if item.done else "☐"
        label = item.text if len(item.text) <= 60 else item.text[:57] + "…"
        kb.button(text=f"{mark} {label}", callback_data=ListAction(action="toggle", list_id=lst.id, item_id=item.id))
    if done:
        kb.button(text="🧹 Убрать отмеченные", callback_data=ListAction(action="clear", list_id=lst.id))
    kb.adjust(1)
    if len(items) > MAX_LIST_BUTTONS:
        text += f"\nПоказаны первые {MAX_LIST_BUTTONS} пунктов."
    return text, kb.as_markup()


def lists_menu(lists: list[tuple[ItemList, int, int]],
               shared: dict[int, list[str]] | None = None) -> tuple[str, InlineKeyboardMarkup | None]:
    """shared: id списка → с кем он общий."""
    if not lists:
        return "🗒 Списков пока нет.", None
    shared = shared or {}
    kb = InlineKeyboardBuilder()
    for lst, open_, _ in lists:
        caption = f" · {shared_caption(shared[lst.id])}" if shared.get(lst.id) else ""
        kb.button(text=f"{_list_icon(lst.name)} {lst.name} ({open_}){caption}",
                  callback_data=ListAction(action="open", list_id=lst.id))
    kb.adjust(1)
    return "🗒 <b>Списки</b> · в скобках — сколько осталось", kb.as_markup()


# Сколько дел показывать карточками в вечернем разборе; остальное — в /tasks
MAX_REVIEW_CARDS = 10


MEMORY_SECTIONS = [
    (MemoryKind.PERSON, "👤 Люди"),
    (MemoryKind.ROUTINE, "🔁 Распорядок и привычки"),
    (MemoryKind.PREFERENCE, "⭐ Предпочтения"),
    (MemoryKind.FACT, "📝 Прочее"),
]


def _memory_line(memory: Memory, tz: str) -> str:
    until = f" <i>(до {format_local(memory.expires_at, tz)})</i>" if memory.expires_at else ""
    auto = " · <i>сам</i>" if memory.source == MemorySource.INFERRED else ""
    return f"{memory.number}. {html.escape(memory.content)}{until}{auto}"


def memory_list(memories: list[Memory], tz: str, auto_memory: bool = True) -> str:
    """Всё, что бот знает о пользователе, по разделам, с номерами для «удали факт N»."""
    if not memories:
        return "🧠 Я пока ничего о тебе не знаю." + ("" if auto_memory else "\nСам из разговоров не запоминаю — только по просьбе.")
    parts = ["🧠 <b>Что я о тебе знаю</b>"]
    for kind, title in MEMORY_SECTIONS:
        items = [m for m in memories if m.kind == kind]
        if items:
            parts.append(f"\n<b>{title}</b>")
            parts += [_memory_line(m, tz) for m in items]
    if any(m.source == MemorySource.INFERRED for m in memories):
        parts.append("\n<i>сам</i> — понял из разговоров")
    if not auto_memory:
        parts.append("Сам из разговоров не запоминаю — только по просьбе.")
    return _fit(parts)



SNOOZE_OPTIONS = [(15, "+15 мин"), (60, "+1 ч"), (24 * 60, "Завтра")]
SNOOZE_LABELS = {15: "+15 мин", 30: "+30 мин", 60: "+1 ч", 120: "+2 ч", 180: "+3 ч", 24 * 60: "Завтра"}


def snooze_options(usual: int | None) -> list[tuple[int, str]]:
    """Три варианта «отложить»; привычный пользователю — первым (добавляется, если его нет среди стандартных)."""
    if usual is None or usual not in SNOOZE_LABELS:
        return SNOOZE_OPTIONS
    rest = [o for o in SNOOZE_OPTIONS if o[0] != usual]
    return [(usual, SNOOZE_LABELS[usual])] + rest[:2]


def task_card(task: Task, tz: str, auto_time: bool = False, show_remind: bool = True) -> str:
    parts = [f"<b>{html.escape(task.title)}</b>"]
    if task.due_at:
        until = humanize_until(task.due_at, utcnow(), tz) if task.status == TaskStatus.OPEN else ""
        parts.append(f"⏰ {format_local(task.due_at, tz)}" + (f" · {until}" if until else ""))
        if show_remind and task.status == TaskStatus.OPEN and (remind := task_reminder(task, tz)):
            parts.append(f"🔔 напомню {remind}")
    parts += _shared_line(task, indent="")
    if task.rrule:
        parts.append(f"🔁 {rule_text(task.rrule, task.due_at or task.created_at, tz)}")
    if note := useful_note(task.title, task.notes):
        parts.append(html.escape(note))
    if auto_time and task.due_at:
        parts.append("<i>время выбрал сам</i>")
    return "\n".join(parts)


def _digest_line(task: Task, tz: str, with_date: bool) -> str:
    when = ""
    if task.due_at:
        local = to_local(task.due_at, tz)
        when = f"<b>{format_local(task.due_at, tz) if with_date else f'{local:%H:%M}'}</b>  "
    rep = " 🔁" if task.rrule else ""
    remind = f" · 🔔 {r}" if (r := task_reminder(task, tz)) else ""
    return f"• {when}{html.escape(task.title)}{rep}{remind}{_shared_inline(task)}"


def format_digest(digest: Digest, tz: str) -> str:
    day = digest.day
    parts = [f"☀️ <b>Доброе утро! План на {WEEKDAYS_RU[day.weekday()]} {day:%d.%m}</b>"]
    if digest.is_empty:
        parts.append("Дел нет — свободный день 🎉")
        return "\n".join(parts)
    if digest.overdue:
        parts.append("\n<b>⚠️ Просрочено</b>")
        parts += [_digest_line(t, tz, with_date=True) for t in digest.overdue]
    if digest.events:
        parts.append("\n<b>📅 В календаре</b>")
        parts += [f"• <b>{_event_time(o, tz)}</b>  {html.escape(o.event.title)}"
                  + (f" · 🔔 {r}" if (r := event_reminder(o.event)) else "") + _shared_inline(o.event)
                  for o in digest.events]
    if digest.today:
        parts.append("\n<b>Сегодня</b>")
        parts += [_digest_line(t, tz, with_date=False) for t in digest.today]
    elif not digest.events:
        parts.append("\nНа сегодня ничего не запланировано.")
    if digest.dates:
        parts.append("\n<b>🎂 Скоро</b>")
        parts += [f"• <b>{WEEKDAYS_RU[u.occurs.weekday()]} {u.occurs:%d.%m}</b>  {html.escape(u.memory.content)}"
                  f" · {days_until_text(u.days)}" for u in digest.dates]
    if digest.upcoming:
        parts.append("\n<b>Дальше</b>")
        parts += [_digest_line(t, tz, with_date=True) for t in digest.upcoming]
    if digest.undated:
        parts.append("\n<b>Без срока</b>")
        parts += [_digest_line(t, tz, with_date=False) for t in digest.undated]
    return _fit(parts)


def _fit(lines: list[str]) -> str:
    """Обрезает сводку по целым строкам, чтобы влезть в лимит сообщения Telegram."""
    out, size = [], 0
    for i, line in enumerate(lines):
        if size + len(line) + 1 > MAX_MESSAGE_CHARS:
            # пункты, а не заголовки дней («<b>Завтра, 17 декабря</b>»), пустые строки и комментарии под пунктом
            rest = sum(1 for l in lines[i:] if l.strip() and not l.startswith(" ") and not l.endswith("</b>"))
            out.append(f"…и ещё {rest}, не влезло в сообщение")
            break
        out.append(line)
        size += len(line) + 1
    return "\n".join(out)


def created_kb(task: Task) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Сделано", callback_data=TaskAction(action="done", task_id=task.id))
    kb.button(text="🗑 Удалить", callback_data=TaskAction(action="cancel", task_id=task.id))
    return kb.as_markup()


def _tasks_word(n: int) -> str:
    return f"{n} {plural_ru(n, 'дело', 'дела', 'дел')}"


def shared_names(obj: Task | Event) -> str | None:
    """С кем общее дело/событие (sharing/joint.py): «Андрей», «Андрей, мама»; None — не общее."""
    if not getattr(obj, "share_key", None):
        return None
    names = getattr(obj, "shared_with", None)  # заполняет Repository при чтении
    if names == []:
        return None  # остальные участники его уже убрали
    return ", ".join(names) if names else "общее"


def _shared_line(obj: Task | Event, indent: str = "      ") -> list[str]:
    """Строка «👥 Андрей» под делом/событием — как 📍 и 🔔."""
    return [f"{indent}👥 {html.escape(names)}"] if (names := shared_names(obj)) else []


def _shared_inline(obj: Task | Event) -> str:
    """Для однострочных пунктов (сводка, итоги недели): « · 👥 Андрей»."""
    return f" · 👥 {html.escape(names)}" if (names := shared_names(obj)) else ""


MOVED_HEADER = "Не успели — перенёс на завтра"
BUTTON_TITLE = 22


def short_title(title: str, limit: int = BUTTON_TITLE) -> str:
    return title if len(title) <= limit else title[:limit - 1].rstrip() + "…"


def review_line(task: Task, tz: str, tomorrow: date) -> str:
    local = to_local(task.due_at, tz)
    when = f"{local:%H:%M}" if local.date() == tomorrow else format_local(task.due_at, tz)
    return f"• <b>{when}</b>  {html.escape(task.title)}"


def review_messages(review: Review, tz: str, now: datetime | None = None) -> list[tuple[str, InlineKeyboardMarkup | None]]:
    """Вечерний разбор одним сообщением: что перенесено на завтра (кнопки «✅ название»), что ещё впереди сегодня.
    Номеров нет: кнопка помнит место строки под заголовком (ReviewAction.number), агент — по review_context."""
    done = f"Сделано за день: {_tasks_word(review.done_today)} 💪" if review.done_today else ""
    if not (review.moved or review.later):
        return [(f"🌙 Все дела на сегодня закрыты 🎉 {done}".rstrip(), None)]
    lines = ["🌙 <b>Вечерний разбор</b>"] + ([done] if done else [])
    kb = None
    if review.moved:
        tomorrow = to_local(now or utcnow(), tz).date() + timedelta(days=1)
        shown = review.moved[:MAX_REVIEW_CARDS]
        lines += ["", f"{MOVED_HEADER} ({_tasks_word(len(review.moved))}):"]
        lines += [review_line(t, tz, tomorrow) for t in shown]
        if len(review.moved) > len(shown):
            lines.append(f"…и ещё {len(review.moved) - len(shown)} — в /tasks")
        builder = InlineKeyboardBuilder()
        for i, t in enumerate(shown, 1):
            builder.button(text=f"✅ {short_title(t.title)}", callback_data=ReviewAction(action="done", task_id=t.id, number=i))
        builder.adjust(2)
        kb = builder.as_markup()
    if review.later:
        lines += ["", "Ещё сегодня:"]
        lines += [f"• <b>{to_local(t.due_at, tz):%H:%M}</b>  {html.escape(t.title)}" for t in review.later]
    return [("\n".join(lines), kb)]


def strike_review_line(text: str, number: int, header_text: str = MOVED_HEADER, mark: str = "✅") -> str:
    """Зачеркнуть number-ю строку под заголовком блока: «Не успели» (✅ в разборе), «Давно висят» (🗑 в итогах)."""
    lines = text.split("\n")
    header = next((i for i, line in enumerate(lines) if header_text in line), None)
    if header is not None and 0 < number and header + number < len(lines):
        i = header + number
        if lines[i].startswith("• ") and not lines[i].endswith(mark):
            lines[i] = f"<s>{lines[i]}</s> {mark}"
    return "\n".join(lines)


STALLED_HEADER = "Давно висят"
MAX_WEEK_LINES = 15


def _hanging_text(days: int) -> str:
    if days >= 14:
        weeks = days // 7
        return f"висит {weeks} {plural_ru(weeks, 'неделю', 'недели', 'недель')}"
    return f"висит {days} {plural_ru(days, 'день', 'дня', 'дней')}"


def weekly_message(week: Weekly, tz: str, now: datetime | None = None) -> tuple[str, InlineKeyboardMarkup | None]:
    """Итоги недели: сделано, давно висящее (с кнопками «🗑 название»), планы на 7 дней по дням."""
    today = to_local(now or utcnow(), tz).date()
    lines = ["🗓 <b>Итоги недели</b>"]
    if week.done:
        lines.append(f"Сделано: {_tasks_word(len(week.done))} 💪")
        names = list(dict.fromkeys(week.done))  # повторяющиеся — один раз
        tail = f" и ещё {len(names) - 5}" if len(names) > 5 else ""
        lines.append("<i>" + html.escape(" · ".join(names[:5])) + tail + "</i>")
    else:
        lines.append("За неделю ничего не отмечено сделанным.")
    kb = None
    if week.stalled:
        lines += ["", f"<b>{STALLED_HEADER}</b>"]
        for s in week.stalled:
            why = (f"отложено {s.snoozes} {plural_ru(s.snoozes, 'раз', 'раза', 'раз')}" if s.snoozes >= 3
                   else _hanging_text(s.age_days))
            lines.append(f"• {html.escape(s.task.title)} · {why}")
        builder = InlineKeyboardBuilder()
        for i, s in enumerate(week.stalled, 1):
            builder.button(text=f"🗑 {short_title(s.task.title)}",
                           callback_data=ReviewAction(action="drop", task_id=s.task.id, number=i))
        builder.adjust(1)
        kb = builder.as_markup()
    entries: list[tuple[datetime, str]] = [(o.start, f"<b>{_event_time(o, tz)}</b>  {html.escape(o.event.title)}"
                                            f"{_shared_inline(o.event)}")
                                           for o in week.events]
    entries += [(t.due_at, f"<b>{to_local(t.due_at, tz):%H:%M}</b>  {html.escape(t.title)}{_shared_inline(t)}")
                for t in week.tasks]
    entries += [(datetime.combine(u.occurs, datetime.min.time(), tzinfo=to_local(now or utcnow(), tz).tzinfo),
                 f"🎂 {html.escape(u.memory.content)}") for u in week.dates if u.days > 0]
    if entries:
        lines += ["", "<b>На неделе</b>"]
        entries.sort(key=lambda e: e[0])
        day = None
        for at, text in entries[:MAX_WEEK_LINES]:
            d = to_local(at, tz).date()
            if d != day:
                lines.append(f"<i>{day_title(d, today)}</i>")
                day = d
            lines.append(text)
        if len(entries) > MAX_WEEK_LINES:
            lines.append(f"…и ещё {len(entries) - MAX_WEEK_LINES}")
    elif not week.stalled:
        lines += ["", "На следующую неделю пока ничего не запланировано."]
    return "\n".join(lines), kb


def _need_more(have: int, need: int) -> str:
    left = need - have
    return f"пока не понял — нужно ещё {left} {plural_ru(left, 'наблюдение', 'наблюдения', 'наблюдений')}"


def habits_text(profile: TimeProfile) -> str:
    """/habits: что бот понял о времени пользователя и как это использует."""
    lines = [f"⏱ <b>Твои привычки по времени</b> (за последние {WINDOW_DAYS} дней)\n"]
    for weekend, title in ((False, "Будни"), (True, "Выходные")):
        hour = profile.preferred_hour(weekend)
        lines.append(f"• {title}: " + (f"дела обычно делаешь около <b>{hour}:00</b>" if hour is not None
                                        else _need_more(profile.samples(weekend), MIN_HOUR_SAMPLES)))
    if bad := profile.bad_hours:
        hours = ", ".join(f"{h}:00" for h in bad)
        lines.append(f"• Глухие часы: на напоминания в <b>{hours}</b> почти не реагируешь — туда не ставлю")
    if (snooze := profile.usual_snooze) is not None:
        label = "на завтра" if snooze >= 24 * 60 else f"на {SNOOZE_LABELS[snooze].lstrip('+')}"
        lines.append(f"• Откладываешь обычно <b>{label}</b> — эта кнопка в напоминаниях стоит первой")
    else:
        lines.append("• Как откладываешь: " + _need_more(max(profile.snoozes.values(), default=0), MIN_SNOOZE_SAMPLES))
    lines.append("\nКак использую: если время не названо, ставлю дело на твой обычный час и обхожу часы, "
                 "когда ты не отвечаешь на напоминания.")
    lines.append(f"Учусь по твоим действиям: напоминаний {profile.reminders_sent}, отложено "
                 f"{sum(profile.snoozes.values())}, сделано и назначено тобой — "
                 f"{profile.samples(False) + profile.samples(True)}.")
    return "\n".join(lines)


def reminder_kb(task: Task, usual_snooze: int | None = None) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Сделано", callback_data=TaskAction(action="done", task_id=task.id))
    for minutes, label in snooze_options(usual_snooze):
        kb.button(text=label, callback_data=TaskAction(action="snooze", task_id=task.id, minutes=minutes))
    kb.adjust(1, 3)
    return kb.as_markup()


MY_TASKS_BUTTON = "📋 Мои задачи"
CALENDAR_BUTTON = "📅 Календарь"
LISTS_BUTTON = "🗒 Списки"


def main_menu() -> ReplyKeyboardMarkup:
    """Постоянные кнопки внизу чата, под полем ввода."""
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=MY_TASKS_BUTTON), KeyboardButton(text=CALENDAR_BUTTON),
                                          KeyboardButton(text=LISTS_BUTTON)]],
                               resize_keyboard=True, is_persistent=True,
                               input_field_placeholder="Напиши или наговори дело")


class EventAction(CallbackData, prefix="e"):
    action: str  # cancel
    event_id: int


def _event_time(occ: Occurrence, tz: str) -> str:
    start, end = to_local(occ.start, tz), to_local(occ.end, tz)
    if occ.event.all_day:
        return "весь день"
    tail = f"{end:%H:%M}" if end.date() == start.date() else f"{WEEKDAYS_RU[end.weekday()]} {end:%d.%m %H:%M}"
    return f"{start:%H:%M}–{tail}"


def event_card(event: Event, tz: str) -> str:
    occ = Occurrence(event, event.starts_at, event.ends_at)
    start = to_local(event.starts_at, tz)
    lines = [f"📅 <b>{html.escape(event.title)}</b>"]
    if event.all_day:
        last = to_local(event.ends_at, tz) - timedelta(days=1)
        span = f"{WEEKDAYS_RU[start.weekday()]} {start:%d.%m}" + (f" – {WEEKDAYS_RU[last.weekday()]} {last:%d.%m}"
                                                                     if last.date() > start.date() else "")
        n = _all_day_count(event, tz)
        lines.append(f"🗓 {span}" + (f" · {n} {plural_ru(n, 'день', 'дня', 'дней')}" if n > 1 else ", весь день"))
    else:
        lines.append(f"⏰ {WEEKDAYS_RU[start.weekday()]} {start:%d.%m}, {_event_time(occ, tz)}")
    if event.rrule:
        lines.append(f"🔁 {rrule_text(event, tz)}")
    if event.location:
        lines.append(f"📍 {html.escape(event.location)}")
    lines += _shared_line(event, indent="")
    if note := useful_note(event.title, event.notes):
        lines.append(html.escape(note))
    if event.next_reminder_at and (remind := event_reminder(event)):
        lines.append(f"🔔 напомню {remind} — {format_local(event.next_reminder_at, tz)}")
    return "\n".join(lines)


def event_kb(event: Event) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="🗑 Удалить из календаря", callback_data=EventAction(action="cancel", event_id=event.id))
    return kb.as_markup()


def event_reminder_text(occ: Occurrence, tz: str, now) -> str:
    until = humanize_until(occ.start, now, tz)
    head = f"📅 {until.capitalize()} — {'пора собираться' if (occ.event.remind_before or 0) >= 30 else 'скоро начало'}" \
        if until else "📅 Начинается сейчас"
    lines = [head, "", f"<b>{html.escape(occ.event.title)}</b>", f"⏰ {_event_time(occ, tz)}"]
    if occ.event.location:
        lines.append(f"📍 {html.escape(occ.event.location)}")
    if note := useful_note(occ.event.title, occ.event.notes):
        lines.append(html.escape(note))
    return "\n".join(lines)


def calendar_text(events: list[Event], tz: str, now) -> str:
    """«📅 Календарь»: периоды (отпуск, поездка), разовые события по дням, внизу — регулярные."""
    recurring = [e for e in events if e.rrule]
    single = sorted((e for e in events if not e.rrule and e.ends_at > now), key=lambda e: e.starts_at)
    if not recurring and not single:
        return "📅 <b>Календарь</b>\n\nСобытий пока нет."
    today = to_local(now, tz).date()
    lines = ["📅 <b>Календарь</b>"]
    periods = [e for e in single if _all_day_count(e, tz) > 1]
    if periods:
        lines.append("")
        for e in periods:
            start = to_local(e.starts_at, tz).date()
            n = _all_day_count(e, tz)
            last = start + timedelta(days=n - 1)
            now_mark = " · сейчас" if start <= today else ""
            lines.append(f"🌴 <b>{html.escape(e.title)}</b>")
            lines.append(f"      {_day(start)} – {_day(last)} · {n} {plural_ru(n, 'день', 'дня', 'дней')}{now_mark}")
            lines += _event_details(e)
    day = None
    for e in (e for e in single if _all_day_count(e, tz) <= 1):
        start = to_local(e.starts_at, tz)
        if start.date() != day:
            day = start.date()
            lines += ["", f"<b>{day_title(day, today)}</b>"]
        when = "весь день" if e.all_day else _event_time(Occurrence(e, e.starts_at, e.ends_at), tz)
        lines.append(f"<b>{when}</b>  {html.escape(e.title)}")
        lines += _event_details(e)
    if recurring:
        lines += ["", "<b>🔁 Регулярно</b>"]
        for e in recurring:
            occ = Occurrence(e, e.starts_at, e.ends_at)
            lines.append(f"<b>{_event_time(occ, tz)}</b>  {html.escape(e.title)} · {rrule_text(e, tz)}")
            lines += _event_details(e)
    return _fit(lines)


def _event_details(e: Event) -> list[str]:
    """Строки под событием в списках: место, напоминание, с кем общее."""
    out = [f"      📍 {html.escape(e.location)}"] if e.location else []
    if remind := event_reminder(e):
        out.append(f"      🔔 {remind}")
    return out + _shared_line(e)


def _day(d) -> str:
    return f"{WEEKDAYS_RU[d.weekday()]} {d:%d.%m}"


def _all_day_count(e: Event, tz: str) -> int:
    """Сколько дней занимает событие «на весь день» (0 — у события есть время)."""
    if not e.all_day:
        return 0
    return max(1, (to_local(e.ends_at, tz).date() - to_local(e.starts_at, tz).date()).days)


def tasks_text(tasks: list[Task], tz: str, now: datetime | None = None) -> str:
    """«Мои задачи»: по дням, время впереди — как в календаре. Номеров не показываем, но порядок тот же, что
    в tasks_context и в промпте (n): по нему агент понимает «второе сделано» — второе сверху."""
    if not tasks:
        return "Открытых дел нет 🎉"
    now = now or utcnow()
    today = to_local(now, tz).date()
    lines = ["📋 <b>Мои задачи</b>"]
    group = None
    for t in tasks:
        local = to_local(t.due_at, tz) if t.due_at else None
        if local is None:
            key, head = "nodate", "<b>Без срока</b>"
        elif t.due_at <= now and local.date() < today:
            key, head = "overdue", "<b>⚠️ Просрочено</b>"
        else:
            key, head = local.date(), f"<b>{day_title(local.date(), today)}</b>"
        if key != group:
            group = key
            lines += ["", head]
        when = f"{_day(local.date())} {local:%H:%M}" if key == "overdue" else f"{local:%H:%M}" if local else ""
        rep = " 🔁" if t.rrule else ""
        lines.append((f"<b>{when}</b>  " if when else "") + f"{html.escape(t.title)}{rep}")
        if remind := task_reminder(t, tz):
            lines.append(f"      🔔 {remind}")
        lines += _shared_line(t)
        if note := useful_note(t.title, t.notes):
            lines.append(f"      <i>{html.escape(note)}</i>")
    return _fit(lines)


def tasks_context(tasks: list[Task], tz: str) -> str:
    """Тот же список простым текстом и с id — в историю диалога для агента. Пользователь номеров не видит,
    поэтому номер здесь — место сверху вниз: «второе сделано» — это 2."""
    lines = ["[Мои задачи] Показал пользователю список (без номеров; номер — место дела сверху вниз):"]
    lines += [f"{i}. {t.title}" + (f" — {format_local(t.due_at, tz)}" if t.due_at else "") + f" (id {t.id})"
              for i, t in enumerate(tasks, 1)]
    return "\n".join(lines)
