"""Инструменты агента. Каждый инструмент = ToolSpec для LLM + async-обработчик.

Чтобы добавить новое умение (календарь, почта, ...) — допиши спеку и обработчик в TOOLS.
"""

import logging
import re
from dataclasses import dataclass, field
from types import SimpleNamespace
from datetime import date, datetime, time as dt_time, timedelta
from datetime import timezone as dt_timezone
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dateutil.rrule import rrulestr

from pim.core import calendar as cal
from pim.core.models import Connection, Event, ItemList, Memory, MemoryKind, MemorySource, Task, TaskEventKind, User, utcnow
from pim.core.repository import Repository
from pim.core.timeutils import (
    DAY_KEYWORDS,
    WEEKDAYS_RU,
    DEFAULT_TIME,
    format_local,
    humanize_until,
    nearest_reasonable_time,
    parse_local,
    resolve_day_time,
    explicit_dates,
    strip_time_words,
    to_local,
)
from pim.learning.timing import TimeProfile
from pim.core.history import past_items
from pim.core.text import lead_text
from pim.core.yearly import about_person_date
from pim.lists.matching import display_name, match_items, match_list, normalize
from pim.llm.base import ToolSpec
from pim.sharing import joint
from pim.sharing.people import find_person
from pim.reminders.daily import parse_hhmm

log = logging.getLogger(__name__)

END_OF_DAY = dt_time(23, 59, 59)


@dataclass
class ToolContext:
    repo: Repository
    user: User
    # задачи, созданные/изменённые за этот ход — телеграм-слой покажет по ним карточки с кнопками
    touched: list[Task] = field(default_factory=list)
    # записи памяти, созданные/исправленные за ход (пользователю не показываются — память скрытая, см. /memory)
    remembered: list[Memory] = field(default_factory=list)
    max_memories: int = 150
    # id задач, время которых выбрал бот, а не пользователь — в карточке будет «время выбрал сам»
    auto_time: set[int] = field(default_factory=set)
    # уже просили модель выбрать время за этот ход — второй раз не просим, ставим запасное
    asked_for_time: bool = False
    # уже переспросили модель «чьё это дело», когда в сообщении упомянут близкий
    asked_whose_task: bool = False
    # уже просили переписать поручение от лица исполнителя (без «меня»)
    asked_assign_wording: bool = False
    # поручение, которое пользователь сейчас корректирует (переговоры) — его можно менять, даже если оно не его
    adjust_task: Task | None = None
    # от какого момента считать «завтра», «через час»; None = сейчас (для пересланных — дата отправки)
    reference_time: datetime | None = None
    # день/время в текущем вызове взяты из текста пересланного (а не из подписи пользователя) — считать от reference_time
    date_from_forwarded: bool = True
    # id списков, изменённых или открытых за ход — телеграм-слой покажет их с чекбоксами
    lists_touched: list[int] = field(default_factory=list)
    # черновики текстов (поздравления, письма) — телеграм-слой пришлёт каждый отдельным сообщением
    drafts: list[str] = field(default_factory=list)
    asked_draft_details: bool = False
    asked_lead_time: bool = False
    # события календаря, созданные или изменённые за ход — телеграм-слой покажет карточки
    events_touched: list = field(default_factory=list)
    # привычки по времени (learning/timing.py) — для времени по умолчанию
    profile: TimeProfile | None = None
    # поиск в интернете (search/web.py); None — выключен. searches_left — сколько поисков ещё можно за ход
    searcher: Any = None
    searches_left: int = 0
    # текст сообщения пользователя и предыдущий ответ бота: по ним проверяем, просил ли он что-то запомнить
    user_text: str = ""
    prev_assistant: str = ""
    # всё сообщение, включая процитированное (ответ на «Маникюр 26 ноября в 19») — для поиска названных дат
    message_text: str = ""


# Явная просьба запомнить. Посреди разговора факты пишутся в память только по ней (остальное подберёт
# рефлексия после разговора) — модели (GigaChat) это правило из промпта соблюдают ненадёжно, поэтому проверяем в коде. «\bпомни\b», а не «помни», чтобы не ловить «напомни».
EXPLICIT_MEMORY_REQUEST = re.compile(
    r"запомн|запиши себе|сохрани|\bучти|учитывай|имей(те)? в ?виду|\bзнай|\bпомни\b|не забывай",
    re.IGNORECASE,
)
# Бот сам предлагает «Запомнить это?», и короткое согласие на это тоже считается просьбой
MEMORY_OFFER = "Запомнить это?"
AFFIRMATIVE = re.compile(r"^\s*(да|ага|угу|давай|конечно|ок|окей|можно|ну да|yes)\b", re.IGNORECASE)


# Пометка, с которой пересланное сообщение попадает к модели и в историю (её же понимает рефлексия)
FORWARD_MARK = "[Пересланное сообщение"
# Подпись пользователя к пересланному — его собственные слова
COMMENT_MARK = "[Комментарий пользователя к пересланному]"
# Ответ (reply) на сообщение в чате: процитированное идёт модели, но словами пользователя не считается
REPLY_MARK = "[В ответ на "
_REPLY_END = "»]\n"


def with_reply(text: str, author: str, quoted: str) -> str:
    """«.» в ответ на сообщение бота — модели нужно видеть, на что отвечают."""
    return f"{REPLY_MARK}{author}: «{quoted}»]\n{text}"


def own_words(text: str) -> str:
    """Текст пользователя без процитированного сообщения, на которое он ответил."""
    if text.startswith(REPLY_MARK) and _REPLY_END in text:
        return text.split(_REPLY_END, 1)[1]
    return text


def memory_requested(ctx: "ToolContext") -> bool:
    text = ctx.user_text
    if text.startswith(FORWARD_MARK):
        # «запомни» в чужом пересланном — не просьба пользователя; в его собственной подписи — просьба
        if COMMENT_MARK not in text:
            return False
        text = text.split(COMMENT_MARK, 1)[1]
    if EXPLICIT_MEMORY_REQUEST.search(text):
        return True
    if about_person_date(text):
        # «у Андрея др 12 декабря» — дату близкого сообщают ровно затем, чтобы бот её помнил
        return True
    return MEMORY_OFFER.lower() in ctx.prev_assistant.lower() and bool(AFFIRMATIVE.match(ctx.user_text))


# Дела, на которые надо куда-то идти или ехать: напоминание в момент дела — уже поздно
GOING_OUT = re.compile(
    r"сходить|съездить|сгонять|поехать|пойти|забрать|отвезти|отнести|встреч|врач|стоматолог|зубн|терапевт|"
    r"анализ|маникюр|педикюр|стрижк|парикмахер|салон|барбер|мфц|почт|пвз|пункт выдачи|аэропорт|вокзал|"
    r"поезд|самол[её]т|кино|театр|концерт|ресторан|кафе|спортзал|тренировк|бассейн|приём|прием|собеседован",
    re.IGNORECASE,
)


# Записи и встречи — это события календаря, а не дела; «записаться на маникюр» — дело (TODO_VERB)
EVENT_LIKE = re.compile(
    r"маникюр|педикюр|стрижк|парикмахер|барбер|салон|врач|стоматолог|зубн|терапевт|приём|прием|массаж|"
    r"встреч|свидани|концерт|спектакл|театр|кино|тренировк|спортзал|бассейн|йог|урок|занятие|собеседован|"
    r"поезд|самол[её]т|рейс",
    re.IGNORECASE,
)
_EVENT_MINUTES = [("маникюр|педикюр", 90), ("тренировк|спортзал|бассейн|йог", 90), ("кино", 120),
                  ("концерт|спектакл|театр", 150)]


def event_minutes(title: str) -> int:
    """Сколько обычно длится запись или встреча, если длительность не названа."""
    return next((m for pattern, m in _EVENT_MINUTES if re.search(pattern, title, re.IGNORECASE)), 60)


def cap(title: str) -> str:
    """Названия дел и событий — с большой буквы (остальное не трогаем: «МФЦ», «Андрей»)."""
    title = title.strip()
    return title[:1].upper() + title[1:]


TODO_VERB = re.compile(
    r"(записат|позвонит|купит|оплатит|отменит|перенест|забронир|найти|узнат|выбрат|подготов|собрат|"
    r"заказат|написат|отправит|спросит|договорит|напомнит)",
    re.IGNORECASE,
)


class ToolError(Exception):
    """Ошибка, которую стоит показать модели, чтобы она поправилась."""


def task_view(task: Task, tz: str) -> dict[str, Any]:
    view = {
        "id": task.id,
        "title": task.title,
        "due": format_local(task.due_at, tz) if task.due_at else None,
        "rrule": task.rrule,
        "notes": task.notes,
        "status": task.status,
    }
    if task.remind_at and task.due_at:
        view["remind_at"] = format_local(task.remind_at, tz)
        view["remind_before"] = lead_text(task.due_at - task.remind_at)
    return view


def _parse_due(ctx: ToolContext, value: str) -> tuple[datetime, bool]:
    """ISO-время от модели -> (UTC, время подставлено кодом)."""
    try:
        local = datetime.fromisoformat(value)
    except ValueError as e:
        raise ToolError(f"due_at должен быть ISO 8601, например 2026-10-30T15:00, получено {value!r}") from e
    # Только дата или ровно полночь — модель не выбрала время: ставим как «просто день», а не будим в 00:00
    # 23:59 — «до конца дня» из дедлайнов: напоминать ночью бессмысленно, это тоже «время не названо»
    defaulted = "T" not in value or (local.hour, local.minute) in ((0, 0), (23, 59))
    if defaulted:
        default = _default_time(ctx, weekend=local.weekday() >= 5)
        local = local.replace(hour=default.hour, minute=default.minute, second=0)
    return parse_local(local.isoformat(), ctx.user.timezone), defaulted


def _default_time(ctx: ToolContext, weekend: bool) -> dt_time:
    """Время, если его не назвали ни пользователь, ни модель: обычный час пользователя, иначе DEFAULT_TIME."""
    hour = ctx.profile.preferred_hour(weekend) if ctx.profile else None
    return dt_time(hour, 0) if hour is not None else DEFAULT_TIME


# Как день из DAY_KEYWORDS звучит в тексте пользователя
_DAY_WORDS = {
    "today": "сегодня", "tomorrow": "завтра", "day_after_tomorrow": "послезавтра", "mon": "понедельник",
    "tue": "вторник", "wed": "сред", "thu": "четверг", "fri": "пятниц", "sat": "суббот", "sun": "воскресен",
}


def _said_in_comment(ctx: ToolContext, day: str | None, in_minutes: int | None) -> bool:
    """День («в пятницу») или «через …» прозвучали в подписи пользователя к пересланному."""
    if COMMENT_MARK not in ctx.user_text:
        return False
    comment = ctx.user_text.split(COMMENT_MARK, 1)[1].casefold()
    if in_minutes:
        return "через" in comment
    word = _DAY_WORDS.get(day or "")
    # «послезавтра» содержит «завтра» — его проверяем отдельно
    if word == "завтра":
        return "завтра" in comment.replace("послезавтра", "")
    return bool(word) and word in comment


def _named_date(ctx: ToolContext, day: str | None) -> date | None:
    """«Маникюр 26 ноября, четверг» — модель передаёт day=thu, и код выбрал бы ближайший четверг (19.11).
    Если в сообщении названа дата с тем же днём недели — берём её."""
    if not day or day not in DAY_KEYWORDS[3:]:
        return None
    weekday = DAY_KEYWORDS.index(day) - 3
    today = to_local(utcnow(), ctx.user.timezone).date()
    named = explicit_dates(ctx.message_text or ctx.user_text, today)
    return next((d for d in sorted(named) if d.weekday() == weekday), None)


def _resolve_due(ctx: ToolContext, due_at: str | None, day: str | None, time: str | None,
                 in_minutes: int | None, time_guessed: bool = False) -> tuple[datetime | None, bool]:
    """Время напоминания из того, что дала модель. Даты считает код, а не LLM.

    Возвращает (время, выбрано ли оно без пользователя) — во втором случае бот должен об этом сказать.
    Относительные «завтра», «в пятницу», «через час» считаются от ctx.reference_time — для пересланного
    сообщения это момент его отправки, а не «сейчас».
    """
    now = utcnow()
    # от даты пересланного — только даты из его текста; слова пользователя в подписи — от «сейчас».
    # Модель флаг date_from_forwarded часто не ставит, поэтому проверяем и сами: есть ли этот день в подписи
    from_comment = not ctx.date_from_forwarded or _said_in_comment(ctx, day, in_minutes)
    base = ctx.reference_time if ctx.reference_time and not from_comment else now
    if in_minutes:
        return base + timedelta(minutes=int(in_minutes)), False
    if due_at:
        due, defaulted = _parse_due(ctx, due_at)
        auto = defaulted or bool(time_guessed)
    elif day or time:
        if day and day not in DAY_KEYWORDS:
            raise ToolError(f"day должен быть одним из {DAY_KEYWORDS}, получено {day!r}")
        try:
            at = parse_hhmm(time) if time else None
        except ValueError as e:
            raise ToolError(f"time нужно в формате HH:MM, получено {time!r}") from e
        if named := _named_date(ctx, day):
            zone = ZoneInfo(ctx.user.timezone)
            pick = at or _default_time(ctx, named.weekday() >= 5)
            due = datetime.combine(named, pick, tzinfo=zone).astimezone(dt_timezone.utc)
        else:
            due = resolve_day_time(base, ctx.user.timezone, day, at)
            if at is None:
                weekend = to_local(due, ctx.user.timezone).weekday() >= 5
                due = resolve_day_time(base, ctx.user.timezone, day, _default_time(ctx, weekend))
        auto = at is None or bool(time_guessed)
    else:
        return None, False
    # Время, выбранное не пользователем, не должно оказаться в прошлом: иначе напоминание придёт сразу
    if auto and due <= now:
        due = nearest_reasonable_time(now, ctx.user.timezone)
    return due, auto


def _due_view(ctx: ToolContext, task: Task, auto: bool) -> dict[str, Any]:
    view = task_view(task, ctx.user.timezone)
    if task.due_at:
        view["in"] = humanize_until(task.due_at, utcnow(), ctx.user.timezone)
    if auto:
        view["time_chosen_by_assistant"] = True
        ctx.auto_time.add(task.id)
    if task.due_at and task.due_at <= utcnow():
        # бывает у пересланных сообщений: срок из них уже прошёл — модель должна предупредить пользователя
        view["already_passed"] = True
    return view


def _check_rrule(value: str | None) -> str | None:
    if not value:
        return None
    value = value.removeprefix("RRULE:")
    try:
        rrulestr(value)
    except (ValueError, TypeError) as e:
        raise ToolError(f"некорректный rrule {value!r}: {e}") from e
    return value


_NO_DEADLINE = re.compile(r"без (?:срока|времени|даты|напоминани[яй])|когда-нибудь|когда будет время|не напоминай",
                          re.IGNORECASE)


def _no_deadline_wanted(user_text: str) -> bool:
    """Пользователь прямо попросил дело без срока — тогда время не придумываем."""
    return bool(_NO_DEADLINE.search(user_text))


def _title_key(title: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]+", " ", title.casefold().replace("ё", "е"))).strip()


def _find_duplicate(tasks: list[Task], title: str, due: datetime | None, tz: str) -> Task | None:
    """То же дело уже открыто: то же название и тот же день (или у одного из них нет срока).
    Бывает, когда пользователь повторяет сообщение, не дождавшись ответа или после сбоя."""
    key = _title_key(title)
    for t in tasks:
        if _title_key(t.title) != key:
            continue
        if due is None or t.due_at is None or to_local(due, tz).date() == to_local(t.due_at, tz).date():
            return t
    return None


async def _get(ctx: ToolContext, task_id: int) -> Task:
    if ctx.adjust_task is not None and int(task_id) == ctx.adjust_task.id:
        # корректировка поручения: поручивший правит дело, которое лежит у исполнителя — только это одно
        return await ctx.repo.get_task(ctx.adjust_task.user_id, int(task_id))
    task = await ctx.repo.get_task(ctx.user.id, int(task_id))
    if not task:
        raise ToolError(f"задача {task_id} не найдена")
    return task


# --- handlers ---


async def create_task(ctx: ToolContext, title: str, due_at: str | None = None, day: str | None = None,
                      time: str | None = None, in_minutes: int | None = None, rrule: str | None = None,
                      notes: str | None = None, time_guessed: bool = False,
                      remind_before_minutes: int | None = None, date_from_forwarded: bool = True,
                      with_people: str | None = None) -> dict:
    ctx.date_from_forwarded = date_from_forwarded
    rrule = _check_rrule(rrule)
    peers = await _people_arg(ctx, with_people)
    if not peers and not ctx.asked_whose_task and (person := await _mentioned_person(ctx)):
        # «Андрей должен позвать меня на кофе» модель записывала как дело пользователя. Запретить create_task
        # при упоминании нельзя («позвонить Андрею» — дело самого пользователя), поэтому один раз переспрашиваем.
        ctx.asked_whose_task = True
        raise ToolError(
            f"в сообщении упомянут близкий ({person}). Если это дело должен сделать {person} — вызови assign_task "
            f"(title от его лица). Если дело общее, вместе с {person} («с Андреем в ИКЕА»), — create_task с "
            f"with_people. Если дело самого пользователя (например, «позвонить {person}») — повтори create_task"
        )
    date_only_due = bool(due_at) and ("T" not in due_at or due_at.split("T", 1)[1].startswith("00:00"))
    if ((day and not time) or date_only_due) and not ctx.asked_for_time:
        # Модели ленятся выбирать время сами — один раз просим подумать, потом сработает запасное время кода
        ctx.asked_for_time = True
        raise ToolError(
            "время не указано. Выбери подходящее сам по смыслу дела и памяти о пользователе (звонки и организации — "
            "рабочее время, покупки и быт — вечер после работы, личное — с учётом распорядка, не ночью) "
            "и вызови create_task ещё раз с time и time_guessed=true"
        )
    no_when = not (due_at or day or time or in_minutes)
    if no_when and not rrule and not _no_deadline_wanted(ctx.user_text):
        if not ctx.asked_for_time:
            # дело без срока никто не напомнит: модель пишет его так, когда пользователь не назвал ни дня, ни времени
            ctx.asked_for_time = True
            raise ToolError(
                "срок не указан, а без срока бот не напомнит. Выбери день и время сам по смыслу дела и памяти "
                "о пользователе (звонки и организации — рабочее время, покупки и быт — вечер после работы, "
                "срочное — сегодня, не ночью) и вызови create_task ещё раз с day, time и time_guessed=true"
            )
        in_minutes = None
        due, auto = nearest_reasonable_time(utcnow(), ctx.user.timezone), True
    else:
        due, auto = _resolve_due(ctx, due_at, day, time, in_minutes, time_guessed)
    if due and not auto and EVENT_LIKE.search(title) and not TODO_VERB.match(title.strip()):
        # «маникюр в чт в 19» модель пишет делом, хотя это запись — она занимает время, ей место в календаре.
        # Переспрашивать модель нельзя: Gemini пересказывает такие подсказки пользователю — переделываем сами
        local = to_local(due, ctx.user.timezone)
        result = await create_event(ctx, title=title, date=local.date().isoformat(), start=f"{local:%H:%M}",
                                    minutes=event_minutes(title), rrule=rrule, notes=notes,
                                    remind_before_minutes=remind_before_minutes)
        result["note"] = (result.get("note", "") + " Это запись/встреча — записал её в календарь событием, "
                          "а не делом; так и скажи.").strip()
        return result
    if rrule and not due:
        raise ToolError("для повторяющейся задачи нужен due_at первого срабатывания")
    if (remind_before_minutes is None and due and not ctx.asked_lead_time and due > utcnow()
            and GOING_OUT.search(title) and not TODO_VERB.match(title.strip())):
        # «маникюр в 12» без запаса — напоминание придёт, когда уже пора быть на месте
        ctx.asked_lead_time = True
        raise ToolError(
            "похоже, на это дело нужно куда-то идти или ехать. Реши, за сколько напомнить, с учётом дороги и сборов "
            "(память: где живёт пользователь, на чём ездит; обычно 30–90 мин; дальняя поездка или подготовка — "
            "больше) и вызови create_task ещё раз с remind_before_minutes. Если ехать никуда не нужно — "
            "remind_before_minutes=0"
        )
    events = await ctx.repo.list_events(ctx.user.id)
    conflict_view = None
    shifted_note = None
    if due and auto:
        # время выбирал не пользователь — ставим мимо встреч из календаря
        free = cal.next_free(events, due, ctx.user.timezone)
        if free != due:
            shifted_note = (f"{format_local(due, ctx.user.timezone)} занято в календаре — код поставил дело на "
                            f"{format_local(free, ctx.user.timezone)}. Называй в ответе именно это время")
        due = free
    elif due and (busy := cal.conflicts(events, due, ctx.user.timezone)):
        conflict_view = [event_when(o, ctx.user.timezone) for o in busy]
    remind_at = None
    if remind_before_minutes and due:
        # «за час», «на дорогу 45 мин»: вычитает код; due_at остаётся временем самого дела
        remind_at = due - timedelta(minutes=int(remind_before_minutes))
    if due:
        title = strip_time_words(title)  # время — в сроке, в названии оно устареет при первом переносе
    title = cap(title)
    if peers:
        title = joint.without_people(title, _people_names(peers))
    if not rrule and (dup := _find_duplicate(await ctx.repo.open_tasks_of(ctx.user.id), title, due,
                                             ctx.user.timezone)):
        return {"already_exists": task_view(dup, ctx.user.timezone),
                "note": "такое дело уже записано — второе не создавал; скажи об этом пользователю. "
                        "Если нужно другое время или детали — update_task"}
    task = await ctx.repo.create_task(ctx.user.id, title=title, due_at=due, rrule=rrule, notes=notes,
                                      remind_at=remind_at)
    if due and due <= utcnow():
        # срок уже прошёл (обычно из пересланного сообщения): дело видно в сводке как просроченное,
        # но отдельно не звенит — бот и так сказал об этом в ответе
        await ctx.repo.mark_reminded(task.id, utcnow(), sent=False)
    ctx.touched.append(task)
    if due and not auto and not in_minutes and due > utcnow():
        # пользователь сам назвал время — сигнал, в какие часы ему удобно (см. learning/timing.py)
        await ctx.repo.log_event(ctx.user.id, TaskEventKind.PLANNED, due, task_id=task.id)
    view = _due_view(ctx, task, auto)
    if conflict_view:
        view["conflicts_with"] = conflict_view
        view["conflict_note"] = "в это время у пользователя событие в календаре — предупреди одной фразой"
    if shifted_note:
        view["moved_off_busy_time"] = shifted_note
    if peers:
        view |= await _shared_view(ctx, await joint.share_task(ctx.repo, ctx.user, task, [p for _, p in peers]), peers)
    return {"created": view}


async def list_tasks(ctx: ToolContext) -> dict:
    tasks = await ctx.repo.list_open_tasks(ctx.user.id)
    return {"tasks": [task_view(t, ctx.user.timezone) for t in tasks]}


async def update_task(ctx: ToolContext, task_id: int, title: str | None = None, due_at: str | None = None,
                      day: str | None = None, time: str | None = None, in_minutes: int | None = None,
                      rrule: str | None = None, notes: str | None = None, time_guessed: bool = False,
                      remind_before_minutes: int | None = None, with_people: str | None = None) -> dict:
    task = await _get(ctx, task_id)
    peers = await _people_arg(ctx, with_people)
    before = joint.snapshot(task)
    fields: dict[str, Any] = {}
    auto = False
    if day and not (time or due_at or in_minutes) and task.due_at:
        # «перенеси на пятницу» — другой день, но то же время, что было у дела
        time = to_local(task.due_at, ctx.user.timezone).strftime("%H:%M")
    if title:
        fields["title"] = title
    if time and not (day or due_at or in_minutes) and task.due_at:
        # «перенеси на 12» — тот же день, другое время
        local = to_local(task.due_at, ctx.user.timezone)
        try:
            at = parse_hhmm(time)
        except ValueError as e:
            raise ToolError(f"time нужно в формате HH:MM, получено {time!r}") from e
        fields["due_at"] = local.replace(hour=at.hour, minute=at.minute).astimezone(dt_timezone.utc)
    else:
        due, auto = _resolve_due(ctx, due_at, day, time, in_minutes, time_guessed)
        if due:
            fields["due_at"] = due
    if rrule is not None:
        fields["rrule"] = _check_rrule(rrule)
    if notes is not None:
        fields["notes"] = notes or None
    if remind_before_minutes is not None:
        due = fields.get("due_at") or task.due_at
        if remind_before_minutes and not due:
            raise ToolError("у дела нет времени — сначала задай его, потом «за сколько напомнить»")
        fields["remind_at"] = due - timedelta(minutes=int(remind_before_minutes)) if remind_before_minutes else None
    if fields.get("title") or "due_at" in fields:
        # «обнять в обед», перенесённое на 20:00, — противоречие: время в названии убираем
        cleaned = cap(strip_time_words(fields.get("title") or task.title))
        if cleaned != task.title:
            fields["title"] = cleaned
    if peers and (clean := joint.without_people(fields.get("title") or task.title, _people_names(peers))) != task.title:
        fields["title"] = clean
    conflict_view = shifted_note = None
    if fields.get("due_at"):
        events = await ctx.repo.list_events(ctx.user.id)
        if auto:
            free = cal.next_free(events, fields["due_at"], ctx.user.timezone)
            if free != fields["due_at"]:
                shifted_note = (f"{format_local(fields['due_at'], ctx.user.timezone)} занято в календаре — код "
                                f"поставил на {format_local(free, ctx.user.timezone)}. Называй в ответе именно это время")
                fields["due_at"] = free
        elif busy := cal.conflicts(events, fields["due_at"], ctx.user.timezone):
            conflict_view = [event_when(o, ctx.user.timezone) for o in busy]
    task = await ctx.repo.update_task(task.user_id, int(task_id), **fields)
    ctx.touched.append(task)
    view = _due_view(ctx, task, auto)
    if await joint.sync_task(ctx.repo, ctx.user, task, before):
        view["shared_note"] = "дело общее — у близких тоже изменилось, им придёт сообщение"
    if peers:
        view |= await _shared_view(ctx, await joint.share_task(ctx.repo, ctx.user, task, [p for _, p in peers]), peers)
    if shifted_note:
        view["moved_off_busy_time"] = shifted_note
    if conflict_view:
        view["conflicts_with"] = conflict_view
        view["conflict_note"] = "в это время у пользователя событие в календаре — предупреди одной фразой"
    return {"updated": view}


async def complete_task(ctx: ToolContext, task_id: int) -> dict:
    await _get(ctx, task_id)
    task = await ctx.repo.complete_task(ctx.user.id, int(task_id), ctx.user.timezone)
    if not task:
        raise ToolError(f"задача {task_id} уже закрыта")
    ctx.touched.append(task)  # чтобы бот убрал из чата старые карточки этого дела
    return {"completed": task_view(task, ctx.user.timezone)}


async def cancel_task(ctx: ToolContext, task_id: int) -> dict:
    await _get(ctx, task_id)
    task = await ctx.repo.cancel_task(ctx.user.id, int(task_id))
    ctx.touched.append(task)
    return {"cancelled": task_view(task, ctx.user.timezone)}


async def set_timezone(ctx: ToolContext, timezone: str) -> dict:
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ToolError(f"неизвестная таймзона {timezone!r}, нужна IANA вида Europe/Moscow") from e
    await ctx.repo.set_timezone(ctx.user.id, timezone)
    ctx.user.timezone = timezone
    return {"timezone": timezone}


def _daily_time(value: str) -> str | None:
    """«08:30» / «8:30» -> "08:30"; «off» -> None (выключить)."""
    value = value.strip().lower()
    if value in ("off", "", "выкл"):
        return None
    try:
        return parse_hhmm(value).strftime("%H:%M")
    except ValueError as e:
        raise ToolError(f"время нужно в формате HH:MM или off, получено {value!r}") from e


async def set_digest_time(ctx: ToolContext, time: str) -> dict:
    normalized = _daily_time(time)
    await ctx.repo.set_digest_time(ctx.user.id, normalized)
    ctx.user.digest_time = normalized
    return {"digest_time": normalized or "off"}


async def set_review_time(ctx: ToolContext, time: str) -> dict:
    normalized = _daily_time(time)
    await ctx.repo.set_review_time(ctx.user.id, normalized)
    ctx.user.review_time = normalized
    return {"review_time": normalized or "off"}


async def set_weekly_time(ctx: ToolContext, time: str) -> dict:
    normalized = _daily_time(time)
    await ctx.repo.set_weekly_time(ctx.user.id, normalized)
    ctx.user.weekly_time = normalized
    return {"weekly_time": normalized or "off", "day": "воскресенье"}


# --- память ---


def memory_view(memory: Memory, tz: str) -> dict[str, Any]:
    view = {"number": memory.number, "kind": memory.kind, "content": memory.content}
    if memory.expires_at:
        view["until"] = format_local(memory.expires_at, tz)
    return view


def _resolve_until(ctx: ToolContext, until_day: str | None, until_date: str | None) -> datetime | None:
    """Конец указанного локального дня: до него временный факт считается актуальным."""
    if until_date:
        try:
            day = date.fromisoformat(until_date)
        except ValueError as e:
            raise ToolError(f"until_date нужен в формате YYYY-MM-DD, получено {until_date!r}") from e
        local = datetime.combine(day, END_OF_DAY, tzinfo=ZoneInfo(ctx.user.timezone))
        return local.astimezone(dt_timezone.utc)
    if until_day:
        if until_day not in DAY_KEYWORDS:
            raise ToolError(f"until_day должен быть одним из {DAY_KEYWORDS}, получено {until_day!r}")
        return resolve_day_time(utcnow(), ctx.user.timezone, until_day, END_OF_DAY)
    return None


def _check_kind(kind: str | None) -> MemoryKind:
    try:
        return MemoryKind(kind or MemoryKind.FACT)
    except ValueError as e:
        raise ToolError(f"kind должен быть одним из {[k.value for k in MemoryKind]}, получено {kind!r}") from e


async def remember(ctx: ToolContext, content: str, kind: str | None = None, until_day: str | None = None,
                   until_date: str | None = None) -> dict:
    content = content.strip()
    if not content:
        raise ToolError("пустой content")
    if not memory_requested(ctx):
        if ctx.user_text.startswith(FORWARD_MARK):
            raise ToolError(
                "это чужое пересланное сообщение — в память пользователя его не сохраняй и НЕ говори, что запомнил. "
                f"Если там полезные данные (телефон, адрес), перескажи их и в конце спроси ровно: «{MEMORY_OFFER}»"
            )
        if ctx.user.auto_memory:
            raise ToolError(
                "пользователь не просил запомнить — посреди разговора ничего не сохраняй и не переспрашивай: "
                "важное из разговора система запомнит сама, когда он закончится"
            )
        raise ToolError(
            "пользователь не просил запомнить — в память пишем только по явной просьбе. Ничего не сохраняй; "
            f"если факт выглядит важным, в конце ответа коротко предложи: «{MEMORY_OFFER}»"
        )
    if len(await ctx.repo.list_memories(ctx.user.id)) >= ctx.max_memories:
        raise ToolError(
            f"память заполнена ({ctx.max_memories} фактов). Скажи пользователю, что сначала нужно удалить "
            "ненужное: список — /memory, удалить — «удали факт N»"
        )
    memory = await ctx.repo.add_memory(
        ctx.user.id, content, kind=_check_kind(kind), source=MemorySource.EXPLICIT,
        expires_at=_resolve_until(ctx, until_day, until_date),
    )
    ctx.remembered.append(memory)
    return {"remembered": memory_view(memory, ctx.user.timezone)}


async def update_memory(ctx: ToolContext, number: int, content: str | None = None, kind: str | None = None,
                        until_day: str | None = None, until_date: str | None = None) -> dict:
    if not await ctx.repo.get_memory(ctx.user.id, int(number)):
        raise ToolError(f"факта №{number} нет в памяти")
    fields: dict[str, Any] = {}
    if content and content.strip():
        fields["content"] = content.strip()
    if kind:
        fields["kind"] = _check_kind(kind)
    if until_day or until_date:
        fields["expires_at"] = _resolve_until(ctx, until_day, until_date)
    memory = await ctx.repo.update_memory(ctx.user.id, int(number), **fields)
    ctx.remembered.append(memory)
    return {"updated": memory_view(memory, ctx.user.timezone)}


async def _find_person(ctx: ToolContext, person: str):
    people = await ctx.repo.connections(ctx.user.id)
    if not people:
        raise ToolError("у пользователя пока нет близких в PIM — скажи, что пригласить можно командой /invite")
    found = find_person(people, person)
    if found is None:
        names = ", ".join(c.alias for c, _ in people)
        raise ToolError(f"«{person}» нет среди близких в PIM (есть: {names}). PIM умеет передавать только тем, "
                        "кто в нём есть, — не предлагай телефон, почту и т.п.; скажи, что пригласить можно командой /invite")
    return found


FIRST_PERSON = re.compile(r"(?<!\w)(меня|мне|мной|мною)(?!\w)", re.IGNORECASE)


async def _mentioned_person(ctx: ToolContext) -> str | None:
    """Имя близкого, упомянутого в сообщении пользователя (в любом падеже), или None."""
    if ctx.user_text.startswith(FORWARD_MARK):
        return None  # в пересланном чужом тексте имена — не повод переспрашивать
    people = await ctx.repo.connections(ctx.user.id)
    if not people:
        return None
    for word in re.findall(r"[^\W\d_]{3,}", ctx.user_text):
        if found := find_person(people, word):
            return found[0].alias
    return None


# Два отдельных инструмента, а не один с параметром «кого»: с ним модель путала направление
# («милый (я так зову Андрея)» превращалось в «Андрей видит меня как милый»).

def _clean_name(name: str) -> str:
    name = name.strip()[:100]
    if not name:
        raise ToolError("пустое имя")
    return name


async def add_person_name(ctx: ToolContext, person: str, name: str) -> dict:
    conn, peer = await _find_person(ctx, person)
    name = _clean_name(name)
    added = await ctx.repo.add_nickname(ctx.user.id, peer.id, name)
    return {"person": conn.alias, "added_name": name, "already_known": not added}


async def remove_person_name(ctx: ToolContext, person: str, name: str) -> dict:
    conn, peer = await _find_person(ctx, person)
    if normalize(name) == normalize(conn.alias):
        raise ToolError(f"«{name}» — основное имя; чтобы сменить его, используй call_person")
    if not await ctx.repo.remove_nickname(ctx.user.id, peer.id, name):
        raise ToolError(f"у {conn.alias} нет имени «{name}»")
    return {"person": conn.alias, "removed_name": name}


async def call_person(ctx: ToolContext, person: str, new_name: str) -> dict:
    conn, peer = await _find_person(ctx, person)
    name = _clean_name(new_name)
    await ctx.repo.set_alias(ctx.user.id, peer.id, name)
    return {"now": f"основное имя теперь «{name}», прежнее «{conn.alias}» тоже остаётся"}


async def show_me_as(ctx: ToolContext, person: str, my_name: str) -> dict:
    conn, peer = await _find_person(ctx, person)
    name = _clean_name(my_name)
    await ctx.repo.set_alias(peer.id, ctx.user.id, name)
    return {"now": f"{conn.alias} теперь видит пользователя как «{name}»"}


async def _people_arg(ctx: ToolContext, value: str | None) -> list[tuple[Connection, User]]:
    """with_people: «Андрей, мама» → близкие пользователя (кого нет — ToolError с подсказкой)."""
    if not value or not value.strip():
        return []
    found: list[tuple[Connection, User]] = []
    for name in (n.strip() for n in value.split(",")):
        if name:
            conn, peer = await _find_person(ctx, name)
            if peer.id not in {p.id for _, p in found}:
                found.append((conn, peer))
    return found


def _people_names(people: list[tuple[Connection, User]]) -> list[str]:
    return [n for conn, _ in people for n in (conn.alias, *conn.nickname_list)]


async def _shared_view(ctx: ToolContext, added: list[User], people: list[tuple[Connection, User]]) -> dict[str, Any]:
    names = [conn.alias for conn, _ in people]
    note = ("у них появилось такое же, им придёт сообщение; сделает, изменит или отменит один — увидят все"
            if added else "у них это уже было")
    return {"shared_with": ", ".join(names), "shared_note": note}


async def share_list(ctx: ToolContext, list: str, person: str) -> dict:
    people = [await _find_person(ctx, n.strip()) for n in person.split(",") if n.strip()]
    if not people:
        raise ToolError("с кем поделиться? person пустой")
    lists = [lst for lst, _, _ in await ctx.repo.user_lists(ctx.user.id)]
    lst = match_list(lists, list)
    created = lst is None
    if created:  # «заведи общий с Андреем список подарков» — списка ещё нет
        lst = await ctx.repo.create_list(ctx.user.id, display_name(list))
    if lst.user_id != ctx.user.id:
        raise ToolError("это чужой общий список — поделиться им может только владелец")
    names, added = [], False
    for conn, peer in people:
        added |= await joint.share_list(ctx.repo, ctx.user, lst, peer)
        names.append(conn.alias)
    result = {"shared_list": lst.name, "with": ", ".join(names), "already_shared": not added}
    return result | {"created_list": True} if created else result


async def assign_task(ctx: ToolContext, person: str, title: str, due_at: str | None = None, day: str | None = None,
                      time: str | None = None, in_minutes: int | None = None, notes: str | None = None,
                      date_from_forwarded: bool = True, time_guessed: bool = False) -> dict:
    ctx.date_from_forwarded = date_from_forwarded
    conn, peer = await _find_person(ctx, person)
    if not ctx.asked_assign_wording and FIRST_PERSON.search(title):
        # «позвать меня на кофе» у исполнителя читается так, будто звать надо его самого
        ctx.asked_assign_wording = True
        me = await ctx.repo.display_name(peer.id, ctx.user.id)
        raise ToolError(f"title увидит {conn.alias}, поэтому «меня/мне/мной» замени на имя пользователя ({me}) "
                        f"в нужном падеже и повтори assign_task")
    due, _ = _resolve_due(ctx, due_at, day, time, in_minutes)
    if due:
        title = strip_time_words(title)
    title = cap(title)
    if dup := _find_duplicate(await ctx.repo.open_tasks_of(peer.id, assigned_by=ctx.user.id), title, due,
                              ctx.user.timezone):
        return {"already_assigned": {"to": conn.alias, "title": dup.title,
                                     "due": format_local(dup.due_at, ctx.user.timezone) if dup.due_at else None},
                "note": f"это уже поручено {conn.alias} и ещё не сделано — второе не создавал; скажи об этом "
                        "пользователю"}
    # от кого — в заметке (видно и в карточке, и в напоминании, и в /tasks); имя — как исполнитель зовёт пользователя
    who = f"Просьба от {await ctx.repo.display_name(peer.id, ctx.user.id)}"
    task = await ctx.repo.create_assigned_task(peer.id, ctx.user.id, title=title, due_at=due,
                                               notes=f"{who}. {notes}" if notes else who)
    return {"assigned_to": conn.alias, "title": task.title,
            "due": format_local(due, ctx.user.timezone) if due else None,
            "note": f"{conn.alias} получит сообщение сейчас" + (" и напоминание в срок" if due else "")
                    + "; когда сделает — пользователю придёт уведомление"}


# --- календарь ---

DEFAULT_EVENT_MINUTES = 60


def event_when(occ: "cal.Occurrence", tz: str) -> str:
    """«пн 16.11 19:00–21:00 Спортзал», «весь день 01.12–10.12 Отпуск»."""
    start, end = to_local(occ.start, tz), to_local(occ.end, tz)
    if occ.event.all_day:
        last = end - timedelta(days=1)
        days = f"{WEEKDAYS_RU[start.weekday()]} {start:%d.%m}" + (f"–{last:%d.%m}" if last.date() > start.date() else "")
        return f"весь день {days} {occ.event.title}"
    tail = f"{end:%H:%M}" if end.date() == start.date() else f"{WEEKDAYS_RU[end.weekday()]} {end:%d.%m %H:%M}"
    return f"{WEEKDAYS_RU[start.weekday()]} {start:%d.%m %H:%M}–{tail} {occ.event.title}"


def event_view(event: Event, tz: str) -> dict[str, Any]:
    view = {"id": event.id, "when": event_when(cal.Occurrence(event, event.starts_at, event.ends_at), tz),
            "title": event.title}
    for key in ("rrule", "location", "notes"):
        if value := getattr(event, key):
            view[key] = value
    if event.remind_before:
        view["remind_before"] = lead_text(timedelta(minutes=event.remind_before))
    if event.next_reminder_at:
        view["next_reminder"] = format_local(event.next_reminder_at, tz)
    return view


def _event_date(ctx: ToolContext, day: str | None, date_: str | None, start_at: dt_time | None):
    """День события: явная дата, день словом или (без них) сегодня — а если время уже прошло, завтра."""
    tz = ctx.user.timezone
    if date_:
        try:
            return date.fromisoformat(date_[:10])
        except ValueError as e:
            raise ToolError(f"date нужна в формате YYYY-MM-DD, получено {date_!r}") from e
    if day and day not in DAY_KEYWORDS:
        raise ToolError(f"day должен быть одним из {DAY_KEYWORDS}, получено {day!r}")
    if named := _named_date(ctx, day):
        return named
    return to_local(resolve_day_time(utcnow(), tz, day, start_at or dt_time(0, 1)), tz).date()


def _hhmm(value: str | None, name: str) -> dt_time | None:
    if not value:
        return None
    try:
        return parse_hhmm(value)
    except ValueError as e:
        raise ToolError(f"{name} нужно в формате HH:MM, получено {value!r}") from e


def _event_span(ctx: ToolContext, day, date_, start, end, minutes, all_day, days,
                current: Event | None = None) -> tuple[datetime, datetime] | None:
    """Начало и конец события в UTC. Для правки (current) — что не названо, берётся из текущего события."""
    tz = ZoneInfo(ctx.user.timezone)
    start_t, end_t = _hhmm(start, "start"), _hhmm(end, "end")
    if current is not None and not any((day, date_, start, end, minutes, days)):
        return None
    if current is not None:
        cur_start = current.starts_at.astimezone(tz)
        length = current.ends_at - current.starts_at
        on = _event_date(ctx, day, date_, start_t) if (day or date_) else cur_start.date()
        start_t = start_t or cur_start.time().replace(tzinfo=None)
        all_day = current.all_day if all_day is None else all_day
    else:
        on = _event_date(ctx, day, date_, start_t)
        length = timedelta(minutes=DEFAULT_EVENT_MINUTES)
    if all_day:
        begin = datetime.combine(on, dt_time(0), tzinfo=tz)
        n = int(days) if days else (max(1, length.days) if current is not None else 1)
        return begin.astimezone(dt_timezone.utc), (begin + timedelta(days=n)).astimezone(dt_timezone.utc)
    if start_t is None:
        raise ToolError("нужно время начала start (HH:MM); если событие на весь день — all_day=true")
    begin = datetime.combine(on, start_t, tzinfo=tz)
    if end_t:
        finish = datetime.combine(on, end_t, tzinfo=tz)
        if finish <= begin:
            finish += timedelta(days=1)  # «с 22 до 2»
    elif minutes:
        finish = begin + timedelta(minutes=int(minutes))
    else:
        finish = begin + length
    return begin.astimezone(dt_timezone.utc), finish.astimezone(dt_timezone.utc)


def _tasks_inside(tasks: list[Task], start: datetime, end: datetime, tz: str) -> list[str]:
    return [f"{format_local(t.due_at, tz)} {t.title}" for t in tasks if t.due_at and start <= t.due_at < end]


async def create_event(ctx: ToolContext, title: str, day: str | None = None, date: str | None = None,
                       start: str | None = None, end: str | None = None, minutes: int | None = None,
                       all_day: bool = False, days: int | None = None, rrule: str | None = None,
                       location: str | None = None, notes: str | None = None,
                       remind_before_minutes: int | None = None, with_people: str | None = None) -> dict:
    tz = ctx.user.timezone
    peers = await _people_arg(ctx, with_people)
    starts_at, ends_at = _event_span(ctx, day, date, start, end, minutes, all_day, days)
    if (remind_before_minutes is None and not all_day and not ctx.asked_lead_time
            and GOING_OUT.search(f"{title} {location or ''}")):
        ctx.asked_lead_time = True
        raise ToolError(
            "похоже, на это событие нужно куда-то идти или ехать. Реши, за сколько напомнить, с учётом дороги и "
            "сборов (обычно 30–90 мин; поезд, самолёт — больше) и вызови create_event ещё раз с "
            "remind_before_minutes. Если ехать никуда не нужно — remind_before_minutes=0"
        )
    if remind_before_minutes is None and not all_day:
        remind_before_minutes = 0  # хотя бы в момент начала
    events = await ctx.repo.list_events(ctx.user.id)
    title = cap(strip_time_words(title))
    if peers:
        title = joint.without_people(title, _people_names(peers))
    for e in events:
        if cal_key(e.title) == cal_key(title) and e.starts_at == starts_at:
            return {"already_exists": event_view(e, tz), "note": "такое событие уже есть — второе не создавал"}
    overlaps = [event_when(o, tz) for o in cal.expand(events, starts_at, ends_at, tz) if o.busy and not all_day]
    event = await ctx.repo.create_event(
        ctx.user.id, title=title, starts_at=starts_at, ends_at=ends_at, all_day=bool(all_day),
        rrule=_check_rrule(rrule), location=location or None, notes=notes or None,
        remind_before=remind_before_minutes,
    )
    nxt = cal.next_reminder(event, utcnow(), tz, utcnow())
    event = await ctx.repo.update_event(ctx.user.id, event.id, next_reminder_at=nxt)
    ctx.events_touched.append(event)
    result: dict[str, Any] = {"created_event": event_view(event, tz)}
    if peers:
        result |= await _shared_view(ctx, await joint.share_event(ctx.repo, ctx.user, event, [p for _, p in peers]),
                                     peers)
    if overlaps:
        result["overlaps"] = overlaps
    if inside := _tasks_inside(await ctx.repo.list_open_tasks(ctx.user.id), starts_at, ends_at, tz):
        result["tasks_at_this_time"] = inside
    if overlaps or inside:
        result["note"] = "на это время уже есть другое — скажи пользователю одной фразой"
    return result


def cal_key(title: str) -> str:
    return _title_key(title)


async def list_events(ctx: ToolContext, day: str | None = None, date: str | None = None, days: int = 7) -> dict:
    tz = ZoneInfo(ctx.user.timezone)
    on = _event_date(ctx, day, date, None) if (day or date) else to_local(utcnow(), ctx.user.timezone).date()
    begin = datetime.combine(on, dt_time(0), tzinfo=tz).astimezone(dt_timezone.utc)
    n = max(1, min(int(days or 7), 31))
    occ = cal.expand(await ctx.repo.list_events(ctx.user.id), begin, begin + timedelta(days=n), ctx.user.timezone)
    return {"from": f"{on:%d.%m}", "days": n,
            "events": [{"id": o.event.id, "when": event_when(o, ctx.user.timezone)}
                       | ({"location": o.event.location} if o.event.location else {}) for o in occ]}


MAX_HISTORY_ITEMS = 30


async def find_history(ctx: ToolContext, query: str | None = None, days: int | None = None) -> dict:
    tz = ctx.user.timezone
    items = await past_items(ctx.repo, ctx.user, days=int(days or 365), query=query)
    out = []
    for i in items[:MAX_HISTORY_ITEMS]:
        if i.kind == "task":
            out.append({"done": f"{format_local(i.at, tz)} {i.title}"})
        else:
            out.append({"event": event_when(cal.Occurrence(SimpleNamespace(title=i.title, all_day=i.all_day),
                                                           i.at, i.end), tz)}
                       | ({"location": i.location} if i.location else {}))
    result: dict[str, Any] = {"found": len(items), "items": out}
    if not items:
        result["note"] = ("ничего не нашлось — скажи об этом; если искал по слову, можно попробовать другое слово "
                          "или больший период")
    elif len(items) > len(out):
        result["note"] = f"показаны последние {len(out)} из {len(items)}"
    return result


async def update_event(ctx: ToolContext, event_id: int, title: str | None = None, day: str | None = None,
                       date: str | None = None, start: str | None = None, end: str | None = None,
                       minutes: int | None = None, all_day: bool | None = None, days: int | None = None,
                       rrule: str | None = None, location: str | None = None, notes: str | None = None,
                       remind_before_minutes: int | None = None, with_people: str | None = None) -> dict:
    event = await ctx.repo.get_event(ctx.user.id, int(event_id))
    if event is None:
        raise ToolError(f"события {event_id} нет")
    peers = await _people_arg(ctx, with_people)
    before = joint.snapshot(event)
    fields: dict[str, Any] = {}
    if span := _event_span(ctx, day, date, start, end, minutes, all_day, days, current=event):
        fields["starts_at"], fields["ends_at"] = span
    if all_day is not None:
        fields["all_day"] = all_day
    if title:
        fields["title"] = cap(strip_time_words(title))
    if rrule is not None:
        fields["rrule"] = _check_rrule(rrule)
    if location is not None:
        fields["location"] = location or None
    if notes is not None:
        fields["notes"] = notes or None
    if remind_before_minutes is not None:
        fields["remind_before"] = remind_before_minutes if remind_before_minutes >= 0 else None
    if peers and (clean := joint.without_people(fields.get("title") or event.title, _people_names(peers))) != event.title:
        fields["title"] = clean
    event = await ctx.repo.update_event(ctx.user.id, event.id, **fields)
    event = await ctx.repo.update_event(ctx.user.id, event.id,
                                        next_reminder_at=cal.next_reminder(event, utcnow(), ctx.user.timezone, utcnow()))
    ctx.events_touched.append(event)
    result: dict[str, Any] = {"updated_event": event_view(event, ctx.user.timezone)}
    if await joint.sync_event(ctx.repo, ctx.user, event, before):
        result["shared_note"] = "событие общее — у близких тоже изменилось, им придёт сообщение"
    if peers:
        result |= await _shared_view(ctx, await joint.share_event(ctx.repo, ctx.user, event, [p for _, p in peers]),
                                     peers)
    return result


async def cancel_event(ctx: ToolContext, event_id: int) -> dict:
    event = await ctx.repo.get_event(ctx.user.id, int(event_id))
    if event is None:
        raise ToolError(f"события {event_id} нет")
    event = await joint.cancel_event(ctx.repo, ctx.user, event)
    result: dict[str, Any] = {"cancelled_event": event.title}
    if event.share_key:
        result["shared_note"] = "событие было общим — убрано и у близких, им придёт сообщение"
    return result


MAX_DRAFT_CHARS = 3500  # с запасом под лимит сообщения Telegram (4096)


def _facts_about(memories: list, to: str) -> list[str]:
    """Факты памяти об адресате: «мама» → «Мама — Ольга, любит театр». Сравниваем по основе слова."""
    stems = [w[:4] for w in re.findall(r"\w+", to.casefold()) if len(w) >= 3]
    return [m.content for m in memories
            if any(w.startswith(s) for s in stems for w in re.findall(r"\w+", m.content.casefold()))]


async def show_draft(ctx: ToolContext, text: str, to: str = "") -> dict:
    text = text.strip()
    if not text:
        raise ToolError("text пустой — передай сам текст черновика")
    if len(text) > MAX_DRAFT_CHARS:
        raise ToolError(f"черновик длиннее {MAX_DRAFT_CHARS} символов — сократи")
    if to and not ctx.asked_draft_details and (facts := _facts_about(await ctx.repo.list_memories(ctx.user.id), to)):
        # шаблонное «желаю здоровья и счастья» при том, что о человеке многое известно — модели так проще
        words = {w for f in facts for w in re.findall(r"\w{5,}", f.casefold())} - {w for w in re.findall(r"\w+", to.casefold())}
        if not any(w[:5] in text.casefold() for w in words):
            ctx.asked_draft_details = True
            raise ToolError("черновик шаблонный, а об адресате известно: " + "; ".join(facts[:5])
                            + ". Вплети 1–2 из этих деталей естественно (не списком) и вызови show_draft ещё раз")
    ctx.drafts.append(text)
    return {"shown": True,
            "note": "Пользователь видит черновик отдельным сообщением. Не повторяй текст в ответе: одной фразой "
                    "перечисли, что подставить вместо [квадратных скобок], если они есть, и спроси, поправить ли. "
                    "Отправлять ты не умеешь — не предлагай «Отправить?»; можно предложить напомнить отправить."}


async def web_search(ctx: ToolContext, query: str) -> dict:
    if ctx.searcher is None:
        raise ToolError("поиск в интернете выключен — скажи пользователю, что сейчас искать не можешь")
    if ctx.searches_left <= 0:
        raise ToolError("лимит поисков на это сообщение исчерпан — ответь по тому, что уже нашёл")
    ctx.searches_left -= 1
    today = to_local(utcnow(), ctx.user.timezone).strftime("%d.%m.%Y")
    try:
        result = await ctx.searcher.search(query, today)
    except Exception as e:
        log.exception("web search failed")
        raise ToolError(f"поиск не удался ({type(e).__name__}) — скажи пользователю, что не получилось") from e
    return {"answer": result.answer, "sources": result.sources[:5]}


async def set_auto_memory(ctx: ToolContext, enabled: bool) -> dict:
    await ctx.repo.set_auto_memory(ctx.user.id, bool(enabled))
    ctx.user.auto_memory = bool(enabled)
    return {"auto_memory": bool(enabled)}


async def forget(ctx: ToolContext, number: int) -> dict:
    memory = await ctx.repo.delete_memory(ctx.user.id, int(number))
    if not memory:
        raise ToolError(f"факта №{number} нет в памяти")
    return {"forgotten": memory.content}


# --- списки ---

MAX_ITEM_CHARS = 200


def _items_arg(items: Any) -> list[str]:
    """Модель обычно шлёт массив, но бывает и строка «молоко, хлеб и яйца»."""
    if isinstance(items, str):
        items = re.split(r",(?!\d)|[;\n]|\s+и\s+", items)  # «молоко 2,5%» не режем
    return [str(i).strip()[:MAX_ITEM_CHARS] for i in items or [] if str(i).strip()]


async def _find_list(ctx: ToolContext, name: str) -> ItemList:
    lists = [lst for lst, _, _ in await ctx.repo.user_lists(ctx.user.id)]
    lst = match_list(lists, name)
    if lst is None:
        known = ", ".join(f"«{l.name}»" for l in lists) or "списков пока нет"
        raise ToolError(f"списка «{name}» нет. Есть: {known}")
    return lst


async def _list_view(ctx: ToolContext, lst: ItemList) -> dict[str, Any]:
    items = await ctx.repo.list_items(lst.id)
    if lst.id not in ctx.lists_touched:
        ctx.lists_touched.append(lst.id)
    return {"list": lst.name, "items": [{"text": i.text, "done": i.done} for i in items]}


async def add_to_list(ctx: ToolContext, list: str, items: Any) -> dict:
    texts = _items_arg(items)
    if not texts:
        raise ToolError("нечего добавлять: items пустой")
    lists = [lst for lst, _, _ in await ctx.repo.user_lists(ctx.user.id)]
    lst = match_list(lists, list)
    created = lst is None
    if created:
        lst = await ctx.repo.create_list(ctx.user.id, display_name(list))
    open_items = [i for i in await ctx.repo.list_items(lst.id) if not i.done]
    already = {normalize(i.text) for i in open_items}
    new, duplicates = [], []
    for text in texts:
        (duplicates if normalize(text) in already else new).append(text)
        already.add(normalize(text))
    await ctx.repo.add_items(lst.id, new, added_by=ctx.user.id)
    view = await _list_view(ctx, lst)
    return {**view, "created_list": created, "added": new, "already_there": duplicates}


async def check_off(ctx: ToolContext, list: str, items: Any) -> dict:
    lst = await _find_list(ctx, list)
    open_items = [i for i in await ctx.repo.list_items(lst.id) if not i.done]
    found, missing = match_items(open_items, _items_arg(items))
    await ctx.repo.set_items_done(lst.id, [i.id for i in found], True)
    return {**await _list_view(ctx, lst), "checked": [i.text for i in found], "not_found": missing}


async def remove_from_list(ctx: ToolContext, list: str, items: Any) -> dict:
    lst = await _find_list(ctx, list)
    found, missing = match_items(await ctx.repo.list_items(lst.id), _items_arg(items))
    await ctx.repo.remove_items(lst.id, [i.id for i in found])
    return {**await _list_view(ctx, lst), "removed": [i.text for i in found], "not_found": missing}


async def show_list(ctx: ToolContext, list: str) -> dict:
    return await _list_view(ctx, await _find_list(ctx, list))


async def rename_list(ctx: ToolContext, list: str, new_name: str) -> dict:
    lst = await _find_list(ctx, list)
    name = display_name(new_name)
    if not normalize(name):
        raise ToolError("new_name пустой — передай новое название списка")
    others = [l for l, _, _ in await ctx.repo.user_lists(ctx.user.id) if l.id != lst.id]
    if any(normalize(l.name) == normalize(name) for l in others):
        raise ToolError(f"список «{name}» уже есть — переименуй в другое название или спроси пользователя")
    old = lst.name
    if await ctx.repo.rename_list(ctx.user.id, lst.id, name) is None:
        raise ToolError("это общий список другого человека — переименовать его может только владелец")
    lst.name = name
    await _list_view(ctx, lst)
    return {"renamed_list": {"from": old, "to": name}}


async def delete_list(ctx: ToolContext, list: str) -> dict:
    lst = await _find_list(ctx, list)
    if await ctx.repo.delete_list(ctx.user.id, lst.id) is None:
        raise ToolError("это общий список другого человека — удалить его может только владелец")
    if lst.id in ctx.lists_touched:
        ctx.lists_touched.remove(lst.id)
    return {"deleted_list": lst.name}


# --- specs ---

_DUE = {
    "type": "string",
    "description": "Только для конкретной календарной даты («15 декабря в 18»): локальное время в ISO 8601 "
                   "без смещения, например 2026-12-15T18:00. Если время не названо — только дата: 2026-12-15. "
                   "Для «завтра», «в пятницу» используй day+time.",
}
_DAY = {
    "type": "string",
    "enum": DAY_KEYWORDS,
    "description": "День напоминания словом: today, tomorrow, day_after_tomorrow или день недели mon..sun "
                   "(ближайший будущий). Дату по дню недели НЕ вычисляй — передай день сюда.",
}
_TIME = {"type": "string", "description": "Время напоминания HH:MM, например 19:00"}
_FROM_FORWARDED = {
    "type": "boolean",
    "description": "Только для пересланных сообщений: true — день/время взяты из текста пересланного («завтра» в нём "
                   "считается от даты отправки); false — из подписи самого пользователя (считается от «сейчас»)",
}
_REMIND_BEFORE = {
    "type": "integer",
    "description": "За сколько минут до дела напомнить. Время САМОГО дела — в day/time/due_at как есть, вычитать "
                   "сам не нужно. Звонок, онлайн, дела дома — 0 (в момент дела). Куда-то идти или ехать (врач, "
                   "маникюр, МФЦ, встреча, забрать посылку) — время на дорогу и сборы, обычно 30–90. "
                   "Просят «за день» — 1440, «за час» — 60.",
}
_EV_DAY = {"type": "string", "enum": DAY_KEYWORDS,
           "description": "День словом: today, tomorrow, day_after_tomorrow или mon..sun (ближайший будущий)"}
_EV_DATE = {"type": "string", "description": "Конкретная дата YYYY-MM-DD («15 декабря»); для «завтра», «в пятницу» — day"}
_TIME_GUESSED = {
    "type": "boolean",
    "description": "true, если пользователь НЕ называл время и ты выбрал его сам по смыслу дела",
}
_IN_MINUTES = {"type": "integer", "description": "Для «через N минут/часов»: через сколько минут напомнить"}
_RRULE = {
    "type": "string",
    "description": "Правило повтора RFC 5545 без DTSTART, например FREQ=DAILY или FREQ=WEEKLY;BYDAY=TU,TH. "
                   "Только для повторяющихся дел.",
}
_ID = {"type": "integer", "description": "id задачи"}
_LIST = {"type": "string",
         "description": "Название списка в именительном падеже, без слова «список»: «покупки» (даже если сказали "
                        "«в список покупок»), «в поездку», «покупки к отпуску». Для существующего — как в перечне "
                        "списков; уточнения из названия («к отпуску», «для дачи») не отбрасывай"}
# Строка, а не массив: с массивом GigaChat добавляет по одному пункту за вызов (N запросов к модели вместо одного)
_ITEMS = {"type": "string",
          "description": "ВСЕ пункты из фразы одной строкой через запятую: «молоко, хлеб, яйца»"}
_PERSON = {"type": "string", "description": "Имя близкого, как его назвал пользователь: «Андрей», «мама»"}
_WITH = {"type": "string", "description": "Общее — вместе с близкими: имена через запятую («Андрей», «Андрей, мама»). "
         "У них появится такое же, сделает/изменит/отменит один — увидят все. Только если пользователь сам сказал, "
         "что это вместе («с Андреем», «у нас с мамой», «общее»)"}
_MEMORY_NUMBER = {"type": "integer", "description": "номер факта в памяти (поле number)"}
_KIND = {
    "type": "string",
    "enum": [k.value for k in MemoryKind],
    "description": "person — люди и отношения; preference — предпочтения; routine — распорядок и привычки; "
                   "fact — прочее о пользователе",
}
_UNTIL_DAY = {
    "type": "string",
    "enum": DAY_KEYWORDS,
    "description": "Только для временного факта: до какого дня он актуален (включительно), например «на этой "
                   "неделе в отпуске» → sun. Без этого поля факт бессрочный.",
}
_UNTIL_DATE = {"type": "string", "description": "Как until_day, но конкретной датой YYYY-MM-DD"}

Handler = Callable[..., Awaitable[dict]]

TOOLS: dict[str, tuple[ToolSpec, Handler]] = {
    "create_task": (
        ToolSpec(
            "create_task",
            "Записать новое дело/задачу пользователя, при необходимости с напоминанием и повтором.",
            {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Короткая формулировка дела в инфинитиве"},
                    "day": _DAY,
                    "time": _TIME,
                    "time_guessed": _TIME_GUESSED,
                    "in_minutes": _IN_MINUTES,
                    "due_at": _DUE,
                    "rrule": _RRULE,
                    "notes": {"type": "string", "description": "Комментарий, если есть что сказать: контекст и "
                              "временные ограничения (срок, часы работы, «после работы»)"},
                    "date_from_forwarded": _FROM_FORWARDED,
                    "remind_before_minutes": _REMIND_BEFORE,
                    "with_people": _WITH,
                },
                "required": ["title"],
            },
        ),
        create_task,
    ),
    "list_tasks": (
        ToolSpec("list_tasks", "Получить актуальный список открытых задач пользователя.",
                 {"type": "object", "properties": {}}),
        list_tasks,
    ),
    "update_task": (
        ToolSpec(
            "update_task",
            "Изменить существующую задачу: название, время напоминания, повтор, заметки.",
            {
                "type": "object",
                "properties": {
                    "task_id": _ID,
                    "title": {"type": "string", "description": "Новое название"},
                    "day": _DAY,
                    "time": {**_TIME, "description": "Новое время HH:MM; без day — тот же день, другое время"},
                    "time_guessed": _TIME_GUESSED,
                    "in_minutes": _IN_MINUTES,
                    "due_at": _DUE,
                    "rrule": {**_RRULE, "description": _RRULE["description"] + " Пустая строка снимает повтор."},
                    "notes": {"type": "string", "description": "Новые заметки"},
                    "remind_before_minutes": {**_REMIND_BEFORE, "description": _REMIND_BEFORE["description"]
                                              + " 0 — напоминать в момент дела."},
                    "with_people": {**_WITH, "description": "Сделать дело общим с этими близкими: имена через запятую"},
                },
                "required": ["task_id"],
            },
        ),
        update_task,
    ),
    "complete_task": (
        ToolSpec("complete_task", "Отметить задачу выполненной (повторяющаяся перенесётся на следующий раз).",
                 {"type": "object", "properties": {"task_id": _ID}, "required": ["task_id"]}),
        complete_task,
    ),
    "cancel_task": (
        ToolSpec("cancel_task", "Удалить/отменить задачу, которая больше не нужна.",
                 {"type": "object", "properties": {"task_id": _ID}, "required": ["task_id"]}),
        cancel_task,
    ),
    "set_timezone": (
        ToolSpec("set_timezone", "Сменить часовой пояс пользователя.",
                 {"type": "object",
                  "properties": {"timezone": {"type": "string", "description": "IANA, например Asia/Yekaterinburg"}},
                  "required": ["timezone"]}),
        set_timezone,
    ),
    "set_digest_time": (
        ToolSpec("set_digest_time", "Настроить утреннюю сводку дел: время отправки или выключить.",
                 {"type": "object",
                  "properties": {"time": {"type": "string",
                                          "description": "Локальное время HH:MM, например 08:30, или off чтобы выключить"}},
                  "required": ["time"]}),
        set_digest_time,
    ),
    "set_weekly_time": (
        ToolSpec("set_weekly_time",
                 "Настроить итоги недели (по воскресеньям: что сделано, что давно висит, планы на неделю): "
                 "время или выключить.",
                 {"type": "object",
                  "properties": {"time": {"type": "string",
                                          "description": "Локальное время HH:MM, например 19:00, или off чтобы выключить"}},
                  "required": ["time"]}),
        set_weekly_time,
    ),
    "set_review_time": (
        ToolSpec("set_review_time",
                 "Настроить вечерний разбор (несделанное за день бот сам переносит на завтра и присылает итог): время или выключить.",
                 {"type": "object",
                  "properties": {"time": {"type": "string",
                                          "description": "Локальное время HH:MM, например 22:00, или off чтобы выключить"}},
                  "required": ["time"]}),
        set_review_time,
    ),
    "remember": (
        ToolSpec(
            "remember",
            "Сохранить в долговременную память факт о пользователе. Только когда пользователь явно просит "
            "(«запомни», «учти», «имей в виду», «знай, что»). Дела и напоминания сюда не пишутся — для них create_task.",
            {
                "type": "object",
                "properties": {
                    "content": {"type": "string",
                                "description": "Факт одной фразой от третьего лица, например «Мама — Ольга, ДР 12 марта»"},
                    "kind": _KIND,
                    "until_day": _UNTIL_DAY,
                    "until_date": _UNTIL_DATE,
                },
                "required": ["content"],
            },
        ),
        remember,
    ),
    "update_memory": (
        ToolSpec(
            "update_memory",
            "Исправить сохранённый факт, если пользователь уточнил или он изменился. Используй вместо remember, "
            "когда о том же уже есть запись в памяти.",
            {
                "type": "object",
                "properties": {
                    "number": _MEMORY_NUMBER,
                    "content": {"type": "string", "description": "Новая формулировка факта"},
                    "kind": _KIND,
                    "until_day": _UNTIL_DAY,
                    "until_date": _UNTIL_DATE,
                },
                "required": ["number"],
            },
        ),
        update_memory,
    ),
    "forget": (
        ToolSpec("forget", "Удалить факт из памяти, если пользователь просит забыть или он больше не верен.",
                 {"type": "object", "properties": {"number": _MEMORY_NUMBER}, "required": ["number"]}),
        forget,
    ),
    "add_to_list": (
        ToolSpec("add_to_list",
                 "Добавить пункты в список (покупки, вещи в поездку, фильмы…). Списка нет — он создастся.",
                 {"type": "object", "properties": {"list": _LIST, "items": _ITEMS}, "required": ["list", "items"]}),
        add_to_list,
    ),
    "check_off": (
        ToolSpec("check_off", "Отметить пункты списка сделанными/купленными («купила молоко»).",
                 {"type": "object", "properties": {"list": _LIST, "items": _ITEMS}, "required": ["list", "items"]}),
        check_off,
    ),
    "remove_from_list": (
        ToolSpec("remove_from_list", "Удалить пункты из списка (не отметить, а убрать совсем).",
                 {"type": "object", "properties": {"list": _LIST, "items": _ITEMS}, "required": ["list", "items"]}),
        remove_from_list,
    ),
    "show_list": (
        ToolSpec("show_list", "Показать список целиком («что в покупках?»).",
                 {"type": "object", "properties": {"list": _LIST}, "required": ["list"]}),
        show_list,
    ),
    "rename_list": (
        ToolSpec("rename_list", "Переименовать список: «назови покупки „Покупки к отпуску“». Пункты остаются.",
                 {"type": "object",
                  "properties": {"list": _LIST,
                                 "new_name": {"type": "string",
                                              "description": "Новое название ровно как сказал пользователь, "
                                                             "любыми словами, без слова «список»"}},
                  "required": ["list", "new_name"]}),
        rename_list,
    ),
    "delete_list": (
        ToolSpec("delete_list", "Удалить список целиком — только если пользователь прямо просит.",
                 {"type": "object", "properties": {"list": _LIST}, "required": ["list"]}),
        delete_list,
    ),
    "share_list": (
        ToolSpec("share_list", "Сделать список общим с близкими: они увидят его и смогут отмечать и добавлять. Если "
                 "такого списка ещё нет — заведёт пустой («заведи общий с Андреем список подарков»).",
                 {"type": "object",
                  "properties": {"list": _LIST,
                                 "person": {**_PERSON, "description": _PERSON["description"] + "; несколько — через запятую"}},
                  "required": ["list", "person"]}),
        share_list,
    ),
    "add_person_name": (
        ToolSpec(
            "add_person_name",
            "Добавить близкому ещё одно имя, как его зовёт САМ ПОЛЬЗОВАТЕЛЬ: «я зову Андрея милый», "
            "«милый — это Андрей», «Андрей — это ещё и Андрюша». Остальные имена сохраняются.",
            {"type": "object",
             "properties": {"person": _PERSON,
                            "name": {"type": "string", "description": "Ещё одно имя близкого"}},
             "required": ["person", "name"]},
        ),
        add_person_name,
    ),
    "remove_person_name": (
        ToolSpec("remove_person_name", "Убрать одно из имён близкого: «больше не зови Андрея зай».",
                 {"type": "object",
                  "properties": {"person": _PERSON, "name": {"type": "string", "description": "Какое имя убрать"}},
                  "required": ["person", "name"]}),
        remove_person_name,
    ),
    "call_person": (
        ToolSpec(
            "call_person",
            "Сменить ОСНОВНОЕ имя близкого — то, которым он подписан в сообщениях пользователю. Только по явной "
            "просьбе: «переименуй Андрея в Андрюшу», «пусть Андрей везде будет Андрюша». Прежнее имя сохранится.",
            {"type": "object",
             "properties": {"person": _PERSON,
                            "new_name": {"type": "string", "description": "Новое основное имя"}},
             "required": ["person", "new_name"]},
        ),
        call_person,
    ),
    "show_me_as": (
        ToolSpec(
            "show_me_as",
            "Как БЛИЗКИЙ будет видеть ПОЛЬЗОВАТЕЛЯ в своих сообщениях: «пусть Андрей видит меня как Маша», "
            "«для Андрея я Маша». Только если пользователь говорит о своём имени.",
            {"type": "object",
             "properties": {"person": _PERSON,
                            "my_name": {"type": "string", "description": "Имя пользователя, которое увидит близкий"}},
             "required": ["person", "my_name"]},
        ),
        show_me_as,
    ),
    "assign_task": (
        ToolSpec(
            "assign_task",
            "Поручить дело близкому («напомни Андрею купить хлеб вечером»): дело появится у него, он получит "
            "сообщение и напоминание, а пользователю придёт уведомление, когда тот сделает.",
            {
                "type": "object",
                "properties": {
                    "person": _PERSON,
                    "title": {"type": "string", "description": "Что сделать, в инфинитиве: «купить хлеб»"},
                    "day": _DAY,
                    "time": _TIME,
                    "in_minutes": _IN_MINUTES,
                    "due_at": _DUE,
                    "notes": {"type": "string", "description": "Детали, если есть"},
                    "date_from_forwarded": _FROM_FORWARDED,
                    "time_guessed": _TIME_GUESSED,
                },
                "required": ["person", "title"],
            },
        ),
        assign_task,
    ),
    "set_auto_memory": (
        ToolSpec(
            "set_auto_memory",
            "Включить или выключить автозапоминание: запоминает ли ассистент сам важное из разговоров "
            "(«не запоминай ничего сам» / «можешь запоминать сам»). Уже сохранённое не трогает.",
            {"type": "object",
             "properties": {"enabled": {"type": "boolean", "description": "true — запоминать сам, false — только по просьбе"}},
             "required": ["enabled"]},
        ),
        set_auto_memory,
    ),
    "create_event": (
        ToolSpec(
            "create_event",
            "Добавить событие в календарь — то, что занимает время: приём у врача, маникюр, встреча, созвон на час, "
            "тренировка, концерт, поезд, отпуск. Не для дел «сделать что-то» — для них create_task.",
            {"type": "object",
             "properties": {
                 "title": {"type": "string", "description": "Что за событие, без дня и времени"},
                 "day": _EV_DAY, "date": _EV_DATE,
                 "start": {"type": "string", "description": "Начало HH:MM"},
                 "end": {"type": "string", "description": "Конец HH:MM, если назван"},
                 "minutes": {"type": "integer", "description": "Длительность, если конец не назван: оцени по "
                             "смыслу (маникюр 90, врач 60, встреча 60, тренировка 90)"},
                 "all_day": {"type": "boolean", "description": "На весь день (отпуск, командировка, день рождения)"},
                 "days": {"type": "integer", "description": "Сколько дней для all_day (отпуск на 10 дней — 10)"},
                 "rrule": {**_RRULE, "description": "Повтор RFC 5545 без DTSTART: FREQ=WEEKLY;BYDAY=MO — "
                           "для расписания («по понедельникам спортзал 19–21»)"},
                 "location": {"type": "string", "description": "Где, если известно"},
                 "notes": {"type": "string", "description": "Детали, если есть"},
                 "remind_before_minutes": _REMIND_BEFORE,
                 "with_people": _WITH,
             },
             "required": ["title"]},
        ),
        create_event,
    ),
    "list_events": (
        ToolSpec("list_events", "Что в календаре на день или несколько дней («что у меня в четверг», «когда я свободна "
                 "на неделе»). Ближайшая неделя уже есть в системном сообщении.",
                 {"type": "object", "properties": {
                     "day": _EV_DAY, "date": _EV_DATE,
                     "days": {"type": "integer", "description": "Сколько дней показать, по умолчанию 7"}}}),
        list_events,
    ),
    "find_history": (
        ToolSpec("find_history", "История: что пользователь уже сделал (закрытые дела) и где был (прошедшие события "
                 "календаря), новые сверху. «Когда я последний раз была у стоматолога?», «что я сделала за неделю?», "
                 "«как давно я ходила в зал?». Только прошлое: будущее — list_tasks / list_events.",
                 {"type": "object",
                  "properties": {
                      "query": {"type": "string", "description": "Слово из названия, лучше короткое: «стоматолог», "
                                "«зал», «маникюр». Без query — всё подряд за период"},
                      "days": {"type": "integer", "description": "За сколько последних дней искать, по умолчанию 365; "
                               "«за неделю» — 7, «в этом месяце» — сколько дней прошло с 1-го"},
                  }}),
        find_history,
    ),
    "update_event": (
        ToolSpec("update_event", "Изменить событие: время, длительность, место, повтор, напоминание. Что не названо — "
                 "остаётся как было (перенос на другой день сохраняет время и длительность).",
                 {"type": "object",
                  "properties": {
                      "event_id": {"type": "integer", "description": "id события"},
                      "title": {"type": "string"}, "day": _EV_DAY, "date": _EV_DATE,
                      "start": {"type": "string", "description": "Новое начало HH:MM"},
                      "end": {"type": "string", "description": "Новый конец HH:MM"},
                      "minutes": {"type": "integer", "description": "Новая длительность"},
                      "all_day": {"type": "boolean"}, "days": {"type": "integer"},
                      "rrule": {**_RRULE, "description": "Новый повтор; пустая строка снимает повтор"},
                      "location": {"type": "string"}, "notes": {"type": "string"},
                      "remind_before_minutes": {**_REMIND_BEFORE, "description": _REMIND_BEFORE["description"]
                                                + " -1 — не напоминать."},
                      "with_people": {**_WITH, "description": "Сделать событие общим с этими близкими: имена через запятую"},
                  },
                  "required": ["event_id"]}),
        update_event,
    ),
    "cancel_event": (
        ToolSpec("cancel_event", "Удалить событие из календаря (отменилось). Повторяющееся — целиком.",
                 {"type": "object", "properties": {"event_id": {"type": "integer", "description": "id события"}},
                  "required": ["event_id"]}),
        cancel_event,
    ),
    "show_draft": (
        ToolSpec(
            "show_draft",
            "Показать пользователю готовый черновик текста от его имени: поздравление, письмо в УК или "
            "организацию, сообщение человеку, заявление, отзыв. Текст придёт отдельным сообщением — "
            "его удобно скопировать и переслать. Правки («короче», «теплее») — новый вызов с новым текстом.",
            {"type": "object",
             "properties": {
                 "text": {"type": "string", "description": "Полный текст черновика, готовый к отправке, "
                                                           "без пояснений вокруг"},
                 "to": {"type": "string", "description": "Кому: «мама», «УК „Уютный дом“»"},
             },
             "required": ["text"]},
        ),
        show_draft,
    ),
    "web_search": (
        ToolSpec(
            "web_search",
            "Поиск в интернете: часы работы и адреса («во сколько работает МФЦ на Ленина»), телефоны, цены, "
            "рецепты, как что-то сделать, расписания, новости. Возвращает краткий ответ по найденному и источники. "
            "Только когда без интернета не ответить: не для дел, списков и памяти.",
            {"type": "object",
             "properties": {"query": {"type": "string", "description": "Запрос как в поисковике, с городом, если "
                                      "речь о месте: «МФЦ проспект Ленина Екатеринбург часы работы»"}},
             "required": ["query"]},
        ),
        web_search,
    ),
}


async def run_tool(ctx: ToolContext, name: str, arguments: dict[str, Any]) -> dict:
    entry = TOOLS.get(name)
    if not entry:
        return {"error": f"нет инструмента {name}"}
    _, handler = entry
    try:
        return await handler(ctx, **arguments)
    except ToolError as e:
        return {"error": str(e)}
    except TypeError as e:  # модель передала лишние/не те аргументы
        return {"error": f"неверные аргументы: {e}"}
    except Exception:
        log.exception("tool %s failed", name)
        return {"error": "внутренняя ошибка инструмента"}
