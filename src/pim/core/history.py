"""История: что пользователь уже сделал и где был — закрытые дела и прошедшие события. Без LLM.

«Когда я последний раз была у стоматолога?», «что я сделала на этой неделе?» — агенту (find_history)
и Mini App («Сделано»).
"""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from pim.core import calendar as cal
from pim.core.models import User, utcnow
from pim.core.repository import Repository

MAX_DAYS = 730


@dataclass
class PastItem:
    kind: str  # task | event
    title: str
    at: datetime  # когда сделано / началось (UTC)
    end: datetime | None = None
    all_day: bool = False
    location: str | None = None


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text.casefold().replace("ё", "е"))


def _stem(word: str) -> str:
    """Грубая основа для русских окончаний: «стоматолога» и «стоматолог» совпадут, «зал» и «зала» — тоже."""
    return word if len(word) <= 4 else word[:max(4, len(word) - 2)]


def matches(title: str, query: str | None) -> bool:
    """Все слова запроса (по основе) есть в названии. Пустой запрос — всё подходит."""
    stems = [_stem(w) for w in _words(query or "") if len(w) >= 3]
    if not stems:
        return True
    words = _words(title)
    return all(any(w.startswith(st) for w in words) for st in stems)


async def past_items(repo: Repository, user: User, days: int = 90, query: str | None = None,
                     now: datetime | None = None) -> list[PastItem]:
    """Сделанные дела и прошедшие события за days дней, новые сверху."""
    now = now or utcnow()
    since = now - timedelta(days=max(1, min(days, MAX_DAYS)))
    items = [PastItem("task", title, at) for title, at in await repo.done_history(user.id, since, now)
             if matches(title, query)]
    for occ in cal.expand(await repo.list_events(user.id), since, now, user.timezone):
        if occ.start < now and matches(occ.event.title, query):
            items.append(PastItem("event", occ.event.title, occ.start, occ.end, occ.event.all_day,
                                  occ.event.location))
    return sorted(items, key=lambda i: i.at, reverse=True)
