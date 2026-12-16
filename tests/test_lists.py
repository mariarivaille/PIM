from types import SimpleNamespace

import pytest

from pim.agent.tools import ToolContext, run_tool
from pim.lists.matching import display_name, match_items, match_list, normalize
from pim.telegram.keyboards import list_card, lists_menu

from tests.conftest import TZ


def named(*names):
    return [SimpleNamespace(name=n) for n in names]


@pytest.mark.parametrize("asked, expected", [
    ("покупки", "Покупки"),
    ("список покупок", "Покупки"),
    ("ПОКУПОК", "Покупки"),
    ("в поездку", "В поездку"),
    ("фильмы", None),
])
def test_match_list(asked, expected):
    found = match_list(named("Покупки", "В поездку"), asked)
    assert (found.name if found else None) == expected


def test_match_list_ambiguous_stem_is_not_guessed():
    assert match_list(named("Подарки маме", "Подарки папе"), "подарки") is None


def test_normalize_and_display():
    assert normalize("Список  покупок!") == "покупок"
    assert display_name("список покупок") == "Покупок"
    assert display_name("покупки") == "Покупки"


def test_match_items():
    items = [SimpleNamespace(text=t) for t in ("молоко 2,5%", "хлеб", "яйца")]
    found, missing = match_items(items, ["Хлеб", "молоко", "сыр"])
    assert [i.text for i in found] == ["хлеб", "молоко 2,5%"] and missing == ["сыр"]


async def test_add_check_remove_show(repo, user):
    ctx = ToolContext(repo, user)
    res = await run_tool(ctx, "add_to_list", {"list": "покупки", "items": ["молоко", "хлеб", "Молоко"]})
    assert res["created_list"] and res["list"] == "Покупки"
    assert res["added"] == ["молоко", "хлеб"] and res["already_there"] == ["Молоко"]

    # строка вместо массива, другое написание названия списка
    res = await run_tool(ctx, "add_to_list", {"list": "список покупок", "items": "яйца, сыр и хлеб,кефир 2,5%"})
    assert not res["created_list"] and res["already_there"] == ["хлеб"]
    assert res["added"] == ["яйца", "сыр", "кефир 2,5%"]

    res = await run_tool(ctx, "check_off", {"list": "покупки", "items": ["молоко", "икра"]})
    assert res["checked"] == ["молоко"] and res["not_found"] == ["икра"]
    res = await run_tool(ctx, "remove_from_list", {"list": "покупки", "items": "сыр, кефир"})
    assert res["removed"] == ["сыр", "кефир 2,5%"]

    res = await run_tool(ctx, "show_list", {"list": "Покупки"})
    assert [(i["text"], i["done"]) for i in res["items"]] == [("хлеб", False), ("яйца", False), ("молоко", True)]
    assert len(ctx.lists_touched) == 1  # одна карточка списка на ход, а не по карточке на вызов


async def test_unknown_list_and_delete(repo, user):
    ctx = ToolContext(repo, user)
    await run_tool(ctx, "add_to_list", {"list": "в поездку", "items": ["паспорт"]})
    err = await run_tool(ctx, "show_list", {"list": "фильмы"})
    assert "«В поездку»" in err["error"]
    assert (await run_tool(ctx, "delete_list", {"list": "в поездку"}))["deleted_list"] == "В поездку"
    assert await repo.user_lists(user.id) == [] and ctx.lists_touched == []


async def test_lists_are_isolated(repo, user):
    ctx = ToolContext(repo, user)
    await run_tool(ctx, "add_to_list", {"list": "покупки", "items": ["молоко"]})
    [(lst, _, _)] = await repo.user_lists(user.id)
    [item] = await repo.list_items(lst.id)

    other = await repo.get_or_create_user(2, 200, TZ)
    assert await repo.get_list(other.id, lst.id) is None
    assert await repo.toggle_item(other.id, item.id) is None
    assert "error" in await run_tool(ToolContext(repo, other), "show_list", {"list": "покупки"})
    assert await repo.delete_list(other.id, lst.id) is None


async def test_toggle_and_clear(repo, user):
    lst = await repo.create_list(user.id, "Покупки")
    await repo.add_items(lst.id, ["молоко", "хлеб"])
    milk, _ = await repo.list_items(lst.id)
    assert (await repo.toggle_item(user.id, milk.id)).id == lst.id
    assert [i.done for i in await repo.list_items(lst.id)] == [False, True]  # отмеченные — в конце
    assert await repo.clear_done(lst.id) == 1
    assert [i.text for i in await repo.list_items(lst.id)] == ["хлеб"]


async def test_list_card_and_menu(repo, user):
    lst = await repo.create_list(user.id, "Покупки")
    text, kb = list_card(lst, [])
    assert text.startswith("🛒 <b>Покупки</b>") and "Пусто" in text

    await repo.add_items(lst.id, ["молоко", "хлеб"])
    items = await repo.list_items(lst.id)
    await repo.toggle_item(user.id, items[1].id)
    text, kb = list_card(lst, await repo.list_items(lst.id))
    assert "осталось 1 из 2" in text
    assert [row[0].text for row in kb.inline_keyboard] == ["☐ молоко", "✅ хлеб", "🧹 Убрать отмеченные"]

    text, kb = lists_menu(await repo.user_lists(user.id))
    assert kb.inline_keyboard[0][0].text == "🛒 Покупки (1)"
    assert lists_menu([])[1] is None


def test_display_name_keeps_any_name():
    assert display_name("покупки к отпуску") == "Покупки к отпуску"
    assert display_name("«Фильмы: 2026!»") == "Фильмы: 2026!"
    assert display_name("список  подарков на НГ") == "Подарков на НГ"


async def test_rename_list(repo, user):
    ctx = ToolContext(repo, user)
    await run_tool(ctx, "add_to_list", {"list": "покупки", "items": "крем от солнца"})
    await run_tool(ctx, "add_to_list", {"list": "в поездку", "items": "паспорт"})
    res = await run_tool(ctx, "rename_list", {"list": "список покупок", "new_name": "покупки к отпуску"})
    assert res["renamed_list"] == {"from": "Покупки", "to": "Покупки к отпуску"}
    res = await run_tool(ctx, "show_list", {"list": "покупки к отпуску"})
    assert [i["text"] for i in res["items"]] == ["крем от солнца"]
    assert (await run_tool(ctx, "show_list", {"list": "покупки"}))["list"] == "Покупки к отпуску"  # по основе слова
    err = await run_tool(ctx, "rename_list", {"list": "в поездку", "new_name": "Покупки к отпуску"})
    assert "уже есть" in err["error"]


async def test_only_owner_renames_shared_list(repo, user):
    other = await repo.get_or_create_user(2, 200, TZ)
    lst = await repo.create_list(other.id, "Покупки")
    await repo.add_list_member(lst.id, user.id)
    err = await run_tool(ToolContext(repo, user), "rename_list", {"list": "покупки", "new_name": "Мои"})
    assert "владелец" in err["error"]
    assert (await repo.get_list(other.id, lst.id)).name == "Покупки"


async def test_shared_list_caption(repo, user):
    await repo.get_or_create_user(user.id, 100, "Europe/Moscow", name="Мария")
    andrey = await repo.get_or_create_user(2, 200, "Europe/Moscow", name="Андрей")
    await repo.accept_invite(await repo.create_invite(user.id), andrey.id)
    lst = await repo.create_list(user.id, "Покупки")
    await repo.add_items(lst.id, ["молоко"])
    await repo.add_list_member(lst.id, andrey.id)
    names = await repo.list_shared_with(user.id, lst.id)
    assert names == ["Андрей"] and await repo.list_shared_with(andrey.id, lst.id) == ["Мария"]
    text, _ = list_card(lst, await repo.list_items(lst.id), names)
    assert text == "🛒 <b>Покупки</b> · 1 пункт · <i>общий: Андрей</i>" and "👥" not in text
    empty, _ = list_card(lst, [], names)
    assert empty == "🛒 <b>Покупки</b> · <i>общий: Андрей</i>\nПусто"
    _, kb = lists_menu(await repo.user_lists(user.id), {lst.id: names})
    assert kb.inline_keyboard[0][0].text == "🛒 Покупки (1) · общий: Андрей"
