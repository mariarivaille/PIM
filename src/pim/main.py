import asyncio
import logging

from pim.agent.agent import Agent, History
from pim.search.web import make_search
from pim.config import get_settings
from pim.core.db import init_db, make_engine, make_sessionmaker
from pim.core.models import utcnow
from pim.core.repository import Repository
from pim.llm.factory import make_provider
from pim.memory.reflection import Reflector
from pim.monitoring import ErrorAlerts, KeyMonitor, is_quiet
from pim.reminders.scheduler import ReminderScheduler
from pim.stt.factory import make_transcriber
from pim.telegram.bot import TelegramNotifier, make_bot, make_dispatcher, setup_commands, setup_menu_button
from pim.telegram.cards import remove_cards

log = logging.getLogger(__name__)


async def _warmup(transcriber) -> None:
    try:
        await transcriber.warmup()
    except Exception:
        log.exception("STT warmup failed, voice messages will retry on first use")


async def main() -> None:
    settings = get_settings()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    engine = make_engine(settings.database_url)
    await init_db(engine)
    repo = Repository(make_sessionmaker(engine))
    if found := await repo.backfill_memory_dates():
        log.info("found yearly dates in %d existing memories", found)

    history = History(repo, settings.history_size, ttl_seconds=settings.history_ttl_minutes * 60)
    llm = make_provider(settings)
    agent = Agent(llm, repo, history, max_memories=settings.max_memories,
                  searcher=make_search(settings), searches_per_turn=settings.web_search_per_turn)
    transcriber = make_transcriber(settings)
    bot = make_bot(settings)
    dp = make_dispatcher(agent, repo, settings, transcriber)
    dp.startup.register(setup_commands)
    scheduler = ReminderScheduler(
        repo, TelegramNotifier(bot, repo), settings.reminder_poll_seconds,
        reflector=Reflector(llm, repo, settings.max_memories),
        reflection_idle_minutes=settings.reflection_idle_minutes,
    )

    background = [asyncio.create_task(scheduler.run_forever())]
    if (admin := settings.admin_chat) is not None:
        async def to_admin(text: str) -> None:
            await bot.send_message(admin, text, disable_notification=is_quiet(utcnow(), settings.default_timezone))

        alerts = ErrorAlerts(to_admin)
        logging.getLogger().addHandler(alerts)
        background.append(asyncio.create_task(alerts.run()))
        if settings.openrouter_api_key:
            monitor = KeyMonitor(repo, to_admin, settings.openrouter_api_key, settings.openrouter_base_url,
                                 settings.default_timezone)
            background.append(asyncio.create_task(monitor.run()))
    else:
        log.warning("ADMIN_CHAT_ID, BACKUP_CHAT_ID и ALLOWED_USER_IDS пусты — об ошибках и ключе сообщать некому")
    if settings.webapp_url:
        from pim.web.api import create_app, serve

        async def task_changed(task_id: int) -> None:
            await remove_cards(bot, repo, task_id)  # закрыли в Mini App — копии карточки в чате больше не нужны

        app = create_app(repo, settings.telegram_bot_token, on_task_changed=task_changed)
        background.append(asyncio.create_task(serve(app, settings.web_host, settings.web_port)))

        async def menu_button(bot) -> None:
            await setup_menu_button(bot, settings.webapp_url)

        dp.startup.register(menu_button)
        log.info("mini app: %s (API on %s:%s)", settings.webapp_url, settings.web_host, settings.web_port)
    if transcriber is not None:
        # модель грузится (и при первом запуске скачивается) в фоне, бот уже отвечает на текст
        background.append(asyncio.create_task(_warmup(transcriber)))
    try:
        await dp.start_polling(bot)
    finally:
        for task in background:
            task.cancel()
        await bot.session.close()
        await engine.dispose()


def run() -> None:
    asyncio.run(main())


if __name__ == "__main__":
    run()
