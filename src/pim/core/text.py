"""Мелкие правила для текста дел и событий, которые проверяет код, а не модель."""

import re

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
