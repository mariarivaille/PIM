import html
import logging
from datetime import datetime, timedelta

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, LinkPreviewOptions, Message, WebAppInfo
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.utils.chat_action import ChatActionSender

from pim.agent.agent import Agent, ForwardedPart
from pim.agent.tools import with_reply
from pim.telegram.format import md_to_html
from pim.telegram.cards import delete_message, remember_card, remove_cards
from pim.config import Settings
from pim.core.models import TaskStatus, utcnow
from pim.core.repository import Repository
from pim.core.timeutils import format_local, to_local
from pim.learning.timing import load_profile
from pim.llm.base import Image
from pim.reminders.digest import build_digest
from pim.sharing import joint, negotiation
from pim.reminders.dates import CONGRATS_OFFSET, GIFT_OFFSET, UpcomingDate, reminder_at
from pim.reminders.review import evening_review, postpone_to_tomorrow, review_context
from pim.reminders.weekly import build_weekly, weekly_context
from pim.stt.base import Transcriber
from pim.telegram.bot_helpers import INVITE_PREFIX, invite_code
from pim.telegram.burst import Burster, Incoming
from pim.telegram.keyboards import (
    CALENDAR_BUTTON,
    LISTS_BUTTON,
    MY_TASKS_BUTTON,
    EventAction,
    calendar_text,
    event_card,
    event_kb,
    main_menu,
    tasks_context,
    tasks_text,
)
from pim.telegram.keyboards import (
    AssignAction,
    DateAction,
    ListAction,
    ReviewAction,
    TaskAction,
    DATE_CONGRATS,
    DATE_GIFT,
    assign_reply_text,
    assignment_kb,
    counter_text,
    created_kb,
    date_alert_kb,
    format_digest,
    habits_text,
    list_card,
    lists_menu,
    memory_list,
    people_text,
    review_messages,
    STALLED_HEADER,
    weekly_message,
    strike_review_line,
    task_card,
)

log = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 10 * 1024 * 1024


MAX_QUOTE_CHARS = 1500


def replied_text(message: Message, text: str | None = None) -> str:
    """Свайп «Ответить» на сообщение: добавляем к тексту то, на что ответили (или выделенную цитату)."""
    if text is None:
        text = message.text or message.caption or ""
    replied = message.reply_to_message
    quoted = message.quote.text if message.quote else ""
    if not quoted and replied:
        quoted = replied.text or replied.caption or ""
    if message.forward_origin or not quoted:
        return text
    author = replied.from_user if replied else None
    if author is None:
        who = "сообщение"
    elif author.id == message.bot.id:
        who = "твоё сообщение"
    elif message.from_user and author.id == message.from_user.id:
        who = "своё сообщение"
    else:
        who = f"сообщение от {author.full_name}"
    if len(quoted) > MAX_QUOTE_CHARS:
        quoted = quoted[:MAX_QUOTE_CHARS] + "…"
    return with_reply(text, who, quoted)


NO_CREDITS = ("У OpenRouter закончились кредиты, поэтому я сейчас не могу ответить. Пополни баланс "
              "на openrouter.ai или переключи бота на GigaChat (LLM_PROVIDER=gigachat).")


BAD_KEY = ("Ключ OpenRouter не принимается (истёк или отозван), поэтому я сейчас не могу ответить. Нужен новый "
           "ключ на openrouter.ai/settings/keys — его надо прописать в настройках бота на сервере.")


def llm_error_text(error: Exception, default: str) -> str:
    """402/401 от OpenRouter — кончились деньги или ключ истёк: сказать прямо, «попробуй ещё раз» не поможет."""
    status = getattr(error, "status_code", None)
    return NO_CREDITS if status == 402 else BAD_KEY if status == 401 else default


def forward_sender(origin, message: Message) -> str:
    """Кто автор пересланного сообщения — для контекста модели («Созвон с Андреем»)."""
    user = getattr(origin, "sender_user", None)
    if user is not None:
        return "тебя самого" if message.from_user and user.id == message.from_user.id else user.full_name
    chat = getattr(origin, "sender_chat", None) or getattr(origin, "chat", None)
    name = getattr(origin, "sender_user_name", None) or (chat.title if chat else None)
    signature = getattr(origin, "author_signature", None)
    if name and signature:
        return f"{signature} ({name})"
    return name or "неизвестного отправителя"


def make_router(agent: Agent, repo: Repository, settings: Settings, transcriber: Transcriber | None) -> Router:
    router = Router()

    async def ensure_user(msg_or_cb):
        tg_user = msg_or_cb.from_user
        chat = msg_or_cb.chat if isinstance(msg_or_cb, Message) else msg_or_cb.message.chat
        return await repo.get_or_create_user(tg_user.id, chat.id, settings.default_timezone,
                                             name=tg_user.full_name)

    @router.message(CommandStart())
    async def start(message: Message):
        user = await ensure_user(message)
        if code := invite_code(message.text or ""):
            inviter_id = await repo.accept_invite(code, user.id)
            if inviter_id is None:
                await message.answer("Это приглашение уже использовано или устарело — попроси новое.")
            else:
                inviter = await repo.get_user(inviter_id)
                await message.answer(f"🤝 Вы с {html.escape(inviter.name or 'пригласившим')} теперь связаны в PIM: "
                                     "можно поручать друг другу дела и вести общие списки.")
                await message.bot.send_message(inviter.chat_id, f"🤝 {html.escape(user.name or 'Новый участник')} "
                                               "присоединяется к PIM по твоему приглашению.")
        digest = f"в {user.digest_time}" if user.digest_time else "выключена"
        review_at = f"в {user.review_time}" if user.review_time else "выключен"
        weekly_at = f"по воскресеньям в {user.weekly_time}" if user.weekly_time else "выключены"
        await message.answer(
            "Привет! Я PIM. Пиши или наговаривай мне дела — я запишу и напомню.\n"
            "Например: «завтра в 10 позвонить в банк», «каждый вторник в 19 спортзал».\n\n"
            "Запоминаю важное о тебе: сам из разговоров или по просьбе — «запомни, что мама — Ольга, ДР 12 марта». "
            "Посмотреть — /memory, удалить — «удали факт 3».\n\n"
            "/tasks — список дел\n/calendar — календарь: все события\n/lists — списки (покупки, в поездку…)\n"
            "/digest — сводка на сегодня\n/review — разбор дня: несделанное на завтра\n/week — итоги недели\n"
            "/memory — что я о тебе знаю\n/habits — твои привычки по времени\n"
            "/people — близкие: поручения и общие списки\n/invite — пригласить близкого\n"
            "/reset — забыть контекст диалога\n\n"
            f"Часовой пояс: {user.timezone}\nУтренняя сводка: {digest} "
            "(«присылай сводку в 8:30» / «не присылай сводку»)\n"
            f"Вечерний разбор: {review_at} («разбор в 22:00» / «не нужен вечерний разбор»)\n"
            f"Итоги недели: {weekly_at} («итоги в 20:00» / «не присылай итоги недели»)",
            reply_markup=main_menu(),
        )

    @router.message(Command("digest"))
    async def digest(message: Message):
        user = await ensure_user(message)
        d = await build_digest(repo, user, utcnow())
        await message.answer(format_digest(d, user.timezone))

    @router.message(Command("review"))
    async def review(message: Message):
        user = await ensure_user(message)
        now = utcnow()
        r = await evening_review(repo, user, now)
        if not r.should_send:
            await message.answer("На сегодня дел со сроком не было — разбирать нечего.")
            return
        for text, kb in review_messages(r, user.timezone):
            await message.answer(text, reply_markup=kb)
        if context := review_context(r, user.timezone):
            await repo.add_messages(user.id, ("assistant", context), at=now)

    @router.callback_query(ReviewAction.filter(F.action == "done"))
    async def on_review_done(cb: CallbackQuery, callback_data: ReviewAction):
        """✅ в разборе: закрыть дело, зачеркнуть его строку и убрать кнопку — сообщение остаётся одно."""
        user = await ensure_user(cb)
        task = await repo.complete_task(user.id, callback_data.task_id, user.timezone)
        if task is None:
            await cb.answer("Дело не найдено или уже закрыто")
        else:
            await cb.answer("✅ Сделано")
            await remove_cards(cb.bot, repo, task.id)
        text = strike_review_line(cb.message.html_text, callback_data.number)
        rows = [[b for b in row if b.callback_data != cb.data] for row in cb.message.reply_markup.inline_keyboard]
        rows = [row for row in rows if row]
        kb = InlineKeyboardMarkup(inline_keyboard=rows) if rows else None
        await cb.message.edit_text(text, reply_markup=kb)

    @router.callback_query(ReviewAction.filter(F.action == "drop"))
    async def on_weekly_drop(cb: CallbackQuery, callback_data: ReviewAction):
        """🗑 в итогах недели: убрать давно висящее дело, зачеркнуть строку и убрать кнопку."""
        user = await ensure_user(cb)
        task = await repo.get_task(user.id, callback_data.task_id)
        if task is None or task.status != TaskStatus.OPEN:
            await cb.answer("Дела уже нет")
        else:
            await repo.cancel_task(user.id, task.id)
            await cb.answer("🗑 Убрал")
            await remove_cards(cb.bot, repo, task.id)
        text = strike_review_line(cb.message.html_text, callback_data.number, STALLED_HEADER, "🗑")
        rows = [[b for b in row if b.callback_data != cb.data] for row in cb.message.reply_markup.inline_keyboard]
        rows = [row for row in rows if row]
        await cb.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None)

    @router.message(Command("week"))
    async def week(message: Message):
        user = await ensure_user(message)
        now = utcnow()
        w = await build_weekly(repo, user, now)
        text, kb = weekly_message(w, user.timezone, now)
        await message.answer(text, reply_markup=kb)
        if context := weekly_context(w, user.timezone):
            await repo.add_messages(user.id, ("assistant", context), at=now)

    @router.callback_query(DateAction.filter())
    async def on_date_action(cb: CallbackQuery, callback_data: DateAction):
        user = await ensure_user(cb)
        memory = await repo.memory_by_id(user.id, callback_data.memory_id)
        if memory is None:
            await cb.answer("Этой даты в памяти уже нет")
            return
        if callback_data.action == "skip":
            await cb.message.edit_text(f"{cb.message.html_text}\n\n👌 Хорошо, без напоминаний", reply_markup=None)
            await cb.answer()
            return
        occurs = datetime.strptime(str(callback_data.occurs), "%Y%m%d").date()
        now = utcnow()
        gift = callback_data.action == "gift"
        due = reminder_at(occurs, GIFT_OFFSET if gift else CONGRATS_OFFSET, now, user.timezone)
        title = f"{'Купить подарок' if gift else 'Поздравить'} — {memory.content}"
        task = await repo.create_task(user.id, title=title, due_at=due)
        done = callback_data.done | (DATE_GIFT if gift else DATE_CONGRATS)
        note = f"✅ Напомню {'купить подарок' if gift else 'поздравить'}: {format_local(task.due_at, user.timezone)}"
        today = to_local(now, user.timezone).date()
        up = UpcomingDate(memory=memory, occurs=occurs, days=(occurs - today).days)
        await cb.message.edit_text(f"{cb.message.html_text}\n{note}", reply_markup=date_alert_kb(up, done))
        await cb.answer()

    @router.message(Command("habits"))
    async def habits(message: Message):
        user = await ensure_user(message)
        await message.answer(habits_text(await load_profile(repo, user)))

    @router.message(Command("invite"))
    async def invite(message: Message):
        user = await ensure_user(message)
        code = await repo.create_invite(user.id)
        me = await message.bot.me()
        link = f"https://t.me/{me.username}?start={INVITE_PREFIX}{code}"
        await message.answer(
            "Отправь эту ссылку близкому — откроет, нажмёт «Старт», и вы будете связаны в PIM:\n\n"
            f"{link}\n\nСсылка одноразовая и действует 7 дней.", disable_web_page_preview=True)

    @router.message(Command("people"))
    async def people(message: Message):
        user = await ensure_user(message)
        await message.answer(people_text(await repo.connections(user.id)))

    @router.message(Command("lists"))
    @router.message(F.text == LISTS_BUTTON)
    async def lists(message: Message):
        user = await ensure_user(message)
        lists_ = await repo.user_lists(user.id)
        shared = {lst.id: await repo.list_shared_with(user.id, lst.id) for lst, _, _ in lists_}
        text, kb = lists_menu(lists_, shared)
        # без инлайн-кнопок (списков нет) заодно обновим нижние кнопки — у старых чатов там ещё две
        await message.answer(text, reply_markup=kb or main_menu())

    async def show_list_card(message: Message, user, list_id: int):
        lst = await repo.get_list(user.id, list_id)
        if lst:
            text, kb = list_card(lst, await repo.list_items(lst.id), await repo.list_shared_with(user.id, lst.id))
            await message.answer(text, reply_markup=kb)

    @router.callback_query(ListAction.filter())
    async def on_list_action(cb: CallbackQuery, callback_data: ListAction):
        user = await ensure_user(cb)
        if callback_data.action == "open":
            await show_list_card(cb.message, user, callback_data.list_id)
            await cb.answer()
            return
        if callback_data.action == "toggle":
            lst = await repo.toggle_item(user.id, callback_data.item_id)
        else:  # clear
            lst = await repo.get_list(user.id, callback_data.list_id)
            if lst:
                await repo.clear_done(lst.id)
        if lst is None:
            await cb.answer("Этого списка или пункта уже нет")
            return
        text, kb = list_card(lst, await repo.list_items(lst.id), await repo.list_shared_with(user.id, lst.id))
        await cb.message.edit_text(text, reply_markup=kb)
        await cb.answer()

    @router.message(Command("app"))
    async def open_app(message: Message):
        if not settings.webapp_url:
            await message.answer("Приложение пока не подключено.")
            return
        kb = InlineKeyboardBuilder()
        kb.button(text="📱 Открыть PIM", web_app=WebAppInfo(url=settings.webapp_url))
        await message.answer("Дела, календарь и память — на одном экране. Его же открывает кнопка «PIM» "
                             "слева от поля ввода.", reply_markup=kb.as_markup())

    @router.message(Command("calendar"))
    @router.message(F.text == CALENDAR_BUTTON)
    async def calendar(message: Message):
        user = await ensure_user(message)
        events = await repo.list_events(user.id)
        await message.answer(calendar_text(events, user.timezone, utcnow()), reply_markup=main_menu())

    @router.callback_query(EventAction.filter(F.action == "cancel"))
    async def on_event_cancel(cb: CallbackQuery, callback_data: EventAction):
        user = await ensure_user(cb)
        event = await repo.get_event(user.id, callback_data.event_id)
        if event is None:
            await cb.answer("Этого события уже нет")
        else:
            await joint.cancel_event(repo, user, event)  # общее — и у близких
            await cb.answer("Удалено")
        await cb.message.edit_text(f"{cb.message.html_text}\n\n🗑 Удалено из календаря", reply_markup=None)

    @router.message(Command("tasks"))
    @router.message(F.text == MY_TASKS_BUTTON)
    async def tasks(message: Message):
        user = await ensure_user(message)
        items = await repo.list_open_tasks(user.id)
        await message.answer(tasks_text(items, user.timezone), reply_markup=main_menu())
        if items:
            await repo.add_messages(user.id, ("user", MY_TASKS_BUTTON),
                                    ("assistant", tasks_context(items, user.timezone)), at=utcnow())

    @router.message(Command("reset"))
    async def reset(message: Message):
        await ensure_user(message)
        await agent.history.clear(message.from_user.id)
        await message.answer("Контекст диалога очищен. Память о тебе и дела не тронуты.")

    @router.message(Command("memory"))
    async def memory(message: Message):
        user = await ensure_user(message)
        await repo.renumber_memories(user.id)  # номера подряд, как в списке
        await message.answer(memory_list(await repo.list_memories(user.id), user.timezone, user.auto_memory))

    async def flush(user_id: int, items: list[Incoming]):
        """Пачка сообщений, пришедших подряд (см. telegram/burst.py)."""
        user = await repo.get_user(user_id)
        first = items[0].message
        forwards = [i for i in items if i.forwarded]
        if not forwards:
            for item in items:  # без пересланного — как раньше, по одному
                if item.images:
                    await process_photo(item.message, user, item.images, item.text)
                else:
                    await process(item.message, user, item.text)
                user = await repo.get_user(user_id)
            return
        # пересланное + подпись пользователя (и его собственные фото, если были) — одним ходом
        parts = [ForwardedPart(text=i.text, sender=forward_sender(i.message.forward_origin, i.message),
                               sent_at=i.message.forward_origin.date, images=i.images) for i in forwards]
        own = [i for i in items if not i.forwarded]
        parts[0].images = [img for i in own for img in i.images] + parts[0].images
        comment = "\n".join(i.text for i in own if i.text)
        async with ChatActionSender.typing(bot=first.bot, chat_id=first.chat.id):
            try:
                reply = await agent.handle_forwarded_batch(user, parts, comment)
            except Exception as e:
                log.exception("forwarded batch failed")
                await first.answer(llm_error_text(e, "Что-то пошло не так с пересланным, попробуй ещё раз."))
                return
        await send_reply(first, user, reply)

    burster = Burster(flush)

    async def process_photo(message: Message, user, images: list[Image], caption: str):
        async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
            try:
                reply = await agent.handle_photo(user, images, caption)
            except Exception as e:
                log.exception("photo processing failed")
                await message.answer(llm_error_text(e, "Не получилось разобрать фото. Возможно, текущая модель "
                                                       "не умеет работать с картинками — напиши, что на нём, текстом."))
                return
        await send_reply(message, user, reply)

    @router.message(F.photo | F.document.mime_type.startswith("image/"))
    async def on_photo(message: Message):
        # регистрируется раньше on_text: у фото с подписью есть caption, но картинку терять нельзя
        media = message.photo[-1] if message.photo else message.document  # photo[-1] — самый крупный размер
        if media.file_size and media.file_size > MAX_IMAGE_BYTES:
            await message.answer("Картинка слишком большая — пришли её как фото, а не файлом.")
            return
        user = await ensure_user(message)
        data = (await message.bot.download(media)).getvalue()
        mime = "image/jpeg" if message.photo else (message.document.mime_type or "image/jpeg")
        burster.add(user.id, Incoming(message, message.caption or "", [Image(data=data, mime=mime)],
                                      forwarded=message.forward_origin is not None))

    @router.message(F.text | F.caption)
    async def on_text(message: Message):
        user = await ensure_user(message)
        burster.add(user.id, Incoming(message, replied_text(message),
                                      forwarded=message.forward_origin is not None))

    @router.message(F.voice | F.audio | F.video_note)
    async def on_voice(message: Message):
        if transcriber is None:
            await message.answer("Голосовые выключены, напиши текстом.")
            return
        media = message.voice or message.audio or message.video_note
        if media.duration and media.duration > settings.max_voice_seconds:
            await message.answer(f"Слишком длинное, я разбираю до {settings.max_voice_seconds // 60} мин.")
            return
        user = await ensure_user(message)
        async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
            try:
                audio = await message.bot.download(media)
                # у кружков (video_note) mime в Telegram нет — это всегда MP4
                mime = getattr(media, "mime_type", None) or ("video/mp4" if message.video_note else "audio/ogg")
                text = await transcriber.transcribe(audio.getvalue(), mime)
            except Exception as e:
                log.exception("transcription failed")
                await message.answer(llm_error_text(e, "Не получилось распознать голосовое, попробуй ещё раз "
                                                       "или напиши текстом."))
                return
        if not text:
            await message.answer("Не расслышал, повтори, пожалуйста.")
            return
        await message.answer(f"🎙 <i>{html.escape(text)}</i>")
        burster.add(user.id, Incoming(message, replied_text(message, text),
                                      forwarded=message.forward_origin is not None))

    @router.message(F.forward_origin)
    async def on_forwarded_without_text(message: Message):
        await message.answer("В пересланном сообщении я понимаю текст, фото и голосовые — здесь их нет. "
                             "Напиши, что с ним сделать.")

    async def process(message: Message, user, text: str):
        if user.adjusting_task_id and not message.forward_origin:
            await adjust_assignment(message, user, text)
            return
        try:
            async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
                if origin := message.forward_origin:
                    reply = await agent.handle_forwarded(user, text, forward_sender(origin, message), origin.date)
                else:
                    reply = await agent.handle(user, text)
        except Exception as e:
            log.exception("agent failed")
            await message.answer(llm_error_text(e, "Что-то пошло не так с моделью, попробуй ещё раз."))
            return
        await send_reply(message, user, reply)

    async def adjust_assignment(message: Message, user, text: str):
        """Следующее сообщение после «✏️ Скорректировать»: новая версия поручения, ход — другой стороне."""
        task_id = user.adjusting_task_id
        await repo.set_adjusting(user.id, None)
        turn = await negotiation.check_turn(repo, user.id, task_id)
        if turn.task is None:
            await process(message, await repo.get_user(user.id), text)  # поручения уже нет — обычное сообщение
            return
        before = turn.task
        other = await repo.get_user(negotiation.other_party(before, user.id))
        before_title, before_due = before.title, (format_local(before.due_at, other.timezone)
                                                  if before.due_at else "без срока")
        try:
            reply = await agent.handle_adjustment(user, before, text)
        except Exception:
            log.exception("adjustment failed")
            await message.answer("Не получилось поправить, попробуй ещё раз: нажми «✏️ Скорректировать».")
            return
        after = await repo.get_task(before.user_id, task_id)
        after_due = format_local(after.due_at, other.timezone) if after.due_at else "без срока"
        if after.title == before_title and after_due == before_due:
            await message.answer(html.escape(reply.text) + "\n\nПоручение не изменилось — "
                                 "ответь на него кнопками или нажми «✏️ Скорректировать» ещё раз.")
            return
        after = await negotiation.counter(repo, user.id, task_id)
        name = await repo.display_name(other.id, user.id)
        await message.answer(f"✏️ Отправил новую версию — ждём ответа: «{html.escape(after.title)}», "
                             f"{format_local(after.due_at, user.timezone) if after.due_at else 'без срока'}")
        await message.bot.send_message(other.chat_id, counter_text(name, before_title, before_due, after,
                                                                   other.timezone),
                                       reply_markup=assignment_kb(after))

    @router.callback_query(AssignAction.filter())
    async def on_assign_action(cb: CallbackQuery, callback_data: AssignAction):
        user = await ensure_user(cb)
        turn = await negotiation.check_turn(repo, user.id, callback_data.task_id, callback_data.round)
        if turn.task is None:
            await cb.answer(turn.error, show_alert=True)
            return
        if callback_data.action == "adjust":
            await repo.set_adjusting(user.id, turn.task.id)
            await cb.message.answer("✏️ Напиши, что поправить: например «давай в четверг в 13», «лучше в 14:00» "
                                    "или «не купить, а заказать».")
            await cb.answer()
            return
        accepted = callback_data.action == "accept"
        task = (await negotiation.respond(repo, user.id, turn.task.id, callback_data.round, accepted)).task
        other = await repo.get_user(negotiation.other_party(task, user.id))
        name = await repo.display_name(other.id, user.id)
        # исполнителю после договорённости — обычные кнопки дела «Сделано / Удалить»
        other_kb = created_kb(task) if accepted and other.id == task.user_id else None
        await cb.message.bot.send_message(other.chat_id, assign_reply_text(task, name, accepted, other.timezone),
                                          reply_markup=other_kb)
        own_kb = created_kb(task) if accepted and user.id == task.user_id else None
        note = "🤝 Договорились" if accepted else "✖️ Отклонено — поручение отменено"
        await cb.message.edit_text(f"{cb.message.html_text}\n\n{note}", reply_markup=own_kb)
        await cb.answer()

    async def send_reply(message: Message, user, reply):
        for draft in reply.drafts:
            # черновик — отдельным сообщением и только сам текст: его копируют или пересылают адресату
            await message.answer(html.escape(draft), link_preview_options=LinkPreviewOptions(is_disabled=True))
        await message.answer(md_to_html(reply.text), reply_markup=main_menu(),
                             link_preview_options=LinkPreviewOptions(is_disabled=True))
        # дедуп: одна задача могла быть затронута несколько раз за ход
        seen = {}
        for t in reply.touched:
            seen[t.id] = t
        for t in seen.values():
            # старые карточки этого дела (с прежним временем или уже закрытого) — убираем, актуальная ниже
            await remove_cards(message.bot, repo, t.id)
            if t.status == "open":
                card = await message.answer(task_card(t, user.timezone, auto_time=t.id in reply.auto_time),
                                            reply_markup=created_kb(t))
                await remember_card(repo, t.id, card)
        for ev in {e.id: e for e in reply.events_touched}.values():
            if not ev.cancelled:
                await message.answer(event_card(ev, user.timezone), reply_markup=event_kb(ev))
        for list_id in reply.lists_touched:
            await show_list_card(message, user, list_id)

    @router.callback_query(TaskAction.filter())
    async def on_action(cb: CallbackQuery, callback_data: TaskAction):
        user = await ensure_user(cb)
        tid = callback_data.task_id
        if callback_data.action == "done":
            task = await repo.complete_task(user.id, tid, user.timezone)
            if task and task.status == "open":  # повторяющаяся — перенеслась
                note = "✅ Сделано, следующий раз — в карточке выше"
            else:
                note = "✅ Сделано"
        elif callback_data.action == "cancel":
            task = await repo.cancel_task(user.id, tid)
            note = "🗑 Удалено"
        elif callback_data.action == "tomorrow":
            task = await postpone_to_tomorrow(repo, user, tid, utcnow())
            note = "➡️ Перенёс на завтра"
        elif callback_data.action == "snooze":
            until = utcnow() + timedelta(minutes=callback_data.minutes)
            task = await repo.snooze_task(user.id, tid, until)
            note = "⏰ Отложил"
        else:
            task, note = None, ""

        if task is None:
            # кнопка под копией уже закрытого дела — копию убираем
            await cb.answer("Это дело уже закрыто")
            await delete_message(cb.bot, cb.message.chat.id, cb.message.message_id)
            return
        await cb.message.edit_text(f"{task_card(task, user.timezone)}\n\n{note}", reply_markup=None)
        await cb.answer()
        await remove_cards(cb.bot, repo, task.id, keep_message_id=cb.message.message_id)

    return router
