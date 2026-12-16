"""Мелкие правила для текста дел и событий, которые проверяет код, а не модель."""

import re
from datetime import timedelta

from pim.core.timeutils import format_local, plural_ru, to_local

# Сравниваем по основе слова: «Отправить через СДЭК» и «отправка через сдэк» — одно и то же
_STEM = 5


def _stems(text: str) -> set[str]:
    words = re.findall(r"\w+", text.casefold().replace("ё", "е"))
    # короткие служебные слова («в», «до», «на») смысла не добавляют, а числа («18:00», «3») — добавляют
    return {w[:_STEM] for w in words if len(w) > 2 or any(c.isdigit() for c in w)}


def useful_note(title: str | None, notes: str | None) -> str | None:
    """Комментарий, если он что-то добавляет к названию; повтор названия («Отправить через СДЭК.» под делом
    «Отправить сувениры родителям через СДЭК») и пустую строку — None."""
    if not notes or not notes.strip():
        return None
    note = _stems(notes)
    if note and note <= _stems(title or ""):
        return None
    return notes.strip()


def lead_text(delta: timedelta) -> str:
    """За сколько до дела напомнить: «45 мин», «1 ч 30 мин», «1 день»."""
    minutes = int(delta.total_seconds() // 60)
    if minutes >= 24 * 60 and minutes % (24 * 60) == 0:
        days = minutes // (24 * 60)
        return f"{days} {plural_ru(days, 'день', 'дня', 'дней')}"
    hours, rest = divmod(minutes, 60)
    if not hours:
        return f"{rest} мин"
    return f"{hours} ч" + (f" {rest} мин" if rest else "")


# События на весь день напоминают в этот час (см. core/calendar.py)
ALL_DAY_REMIND_HOUR = 10


def task_reminder(task, tz: str) -> str | None:
    """Подпись напоминания дела, если оно заранее: «за 45 мин, в 10:15», «за 1 день, ср 23.12 19:00».
    Без remind_at дело напоминает в своё время — это видно по самому времени, отдельно не пишем."""
    if not (task.due_at and task.remind_at and task.remind_at < task.due_at):
        return None
    lead = task.due_at - task.remind_at
    when = format_local(task.remind_at, tz) if lead >= timedelta(hours=12) else f"в {to_local(task.remind_at, tz):%H:%M}"
    return f"за {lead_text(lead)}, {when}"


def event_reminder(event) -> str | None:
    """Подпись напоминания события: «за 1 ч 30 мин», «в начале», «за 1 день, в 10:00»; None — не напоминает."""
    if event.remind_before is None:
        return None
    lead = timedelta(minutes=event.remind_before)
    if event.all_day:
        return ("в тот же день" if not event.remind_before else f"за {lead_text(lead)}") + f", в {ALL_DAY_REMIND_HOUR}:00"
    return "в начале" if not event.remind_before else f"за {lead_text(lead)}"
