"""Обробники команд Telegram-бота.

Тут лише взаємодія з користувачем: команди (/start, /status, ...) та натискання
інлайн-кнопок. Самі сповіщення про зміну зон надсилає фонова задача
`notify_loop` з модуля tasks.py.
"""
from __future__ import annotations

from datetime import datetime

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .config import KYIV, LEAD_OPTIONS
from .schedule import ScheduleService
from .storage import Storage
from .texts import HELP, status_message


def _groups_keyboard(service: ScheduleService) -> InlineKeyboardMarkup | None:
    """Клавіатура з кнопками груп (черг) відключень, по дві в ряд.

    Список груп береться з останнього завантаженого графіка. Якщо графіка ще
    немає (сайт недоступний і кешу немає), повертає None.
    """
    snapshot = service.snapshot
    if not snapshot or not snapshot.queues:
        return None
    # Сортуємо за назвою ("1.1", "1.2", ...), щоб кнопки йшли по порядку.
    items = sorted(snapshot.queues.items(), key=lambda kv: kv[1])
    # У callback_data кладемо id черги з префіксом "grp:", щоб відрізнити
    # цю кнопку від кнопок вибору часу ("lead:").
    buttons = [
        InlineKeyboardButton(text=name, callback_data=f"grp:{qid}") for qid, name in items
    ]
    # Розбиваємо кнопки на рядки по дві.
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _lead_keyboard() -> InlineKeyboardMarkup:
    """Клавіатура вибору, за скільки хвилин попереджати (один рядок кнопок)."""
    buttons = [
        InlineKeyboardButton(text=f"{m} хв", callback_data=f"lead:{m}") for m in LEAD_OPTIONS
    ]
    return InlineKeyboardMarkup(inline_keyboard=[buttons])


def build_router(storage: Storage, service: ScheduleService) -> Router:
    """Створює роутер з усіма обробниками бота.

    storage — база підписників (група та час попередження кожного чату);
    service — сервіс графіка, з якого беремо актуальний знімок даних із сайту.
    """
    router = Router()

    # ---- Допоміжні функції (спільні для кількох обробників) ----

    async def ask_group(message: Message) -> None:
        """Надсилає повідомлення з кнопками вибору групи."""
        keyboard = _groups_keyboard(service)
        if keyboard is None:
            await message.answer("Не вдалося отримати список груп із сайту. Спробуйте трохи пізніше.")
            return
        await message.answer("Оберіть свою групу (чергу) відключень:", reply_markup=keyboard)

    async def ask_lead(message: Message) -> None:
        """Надсилає повідомлення з кнопками вибору часу попередження."""
        await message.answer(
            "За скільки хвилин до зміни зони надсилати сповіщення?",
            reply_markup=_lead_keyboard(),
        )

    async def send_status(message: Message, chat_id: int) -> None:
        """Надсилає поточну зону, наступну зміну та графік на сьогодні.

        chat_id передається окремо, бо в обробниках кнопок message — це
        повідомлення бота, а налаштування шукаємо за чатом користувача.
        """
        user = storage.get_user(chat_id)
        snapshot = service.snapshot
        if not user or user.queue_id is None:
            await message.answer("Групу ще не обрано. Натисніть /start.")
            return
        if snapshot is None:
            await message.answer("Графік ще не завантажено. Спробуйте трохи пізніше.")
            return
        now = datetime.now(KYIV)
        # Слоти на сьогодні (і на завтра, якщо графік уже опубліковано).
        slots = snapshot.timeline(user.queue_id, now)
        await message.answer(
            status_message(slots, now, snapshot.queue_name(user.queue_id), user.lead_minutes)
        )

    # ---- Команди ----

    @router.message(CommandStart())
    async def on_start(message: Message) -> None:
        """/start — підписка. Проводить через вибір групи та часу попередження."""
        user = storage.get_user(message.chat.id)
        # Уже все налаштовано: просто показуємо довідку та статус.
        if user and user.configured:
            await message.answer("Ви вже підписані.\n\n" + HELP)
            await send_status(message, message.chat.id)
            return
        # Новий користувач (або налаштування не завершені): створюємо запис у базі.
        storage.ensure_user(message.chat.id)
        await message.answer("Вітаю! " + HELP)
        # Питаємо лише те, чого ще бракує: групу або час попередження.
        if user and user.queue_id is not None:
            await ask_lead(message)
        else:
            await ask_group(message)

    @router.message(Command("help"))
    async def on_help(message: Message) -> None:
        """/help — список команд."""
        await message.answer(HELP)

    @router.message(Command("group"))
    async def on_group(message: Message) -> None:
        """/group — змінити групу."""
        await ask_group(message)

    @router.message(Command("time"))
    async def on_time(message: Message) -> None:
        """/time — змінити, за скільки хвилин попереджати."""
        await ask_lead(message)

    @router.message(Command("status"))
    async def on_status(message: Message) -> None:
        """/status — поточна зона та графік на сьогодні."""
        await send_status(message, message.chat.id)

    @router.message(Command("stop"))
    async def on_stop(message: Message) -> None:
        """/stop — відписка: видаляє користувача та історію надісланих сповіщень."""
        storage.delete_user(message.chat.id)
        await message.answer(
            "Ви відписалися. Щоб підписатися знову, натисніть /start "
            "(групу та час сповіщення доведеться обрати заново)."
        )

    # ---- Натискання інлайн-кнопок ----

    @router.callback_query(F.data.startswith("grp:"))
    async def on_group_chosen(callback: CallbackQuery) -> None:
        """Користувач обрав групу (callback_data = "grp:<id черги>")."""
        queue_id = int(callback.data.split(":", 1)[1])
        # set_queue також очищує позначки про вже надіслані сповіщення,
        # бо для нової групи графік інший.
        user = storage.set_queue(callback.message.chat.id, queue_id)
        name = service.snapshot.queue_name(queue_id) if service.snapshot else str(queue_id)
        # Прибираємо «годинник» завантаження на кнопці в Telegram.
        await callback.answer()
        # Замінюємо повідомлення з кнопками на підтвердження вибору.
        await callback.message.edit_text(f"Група: <b>{name}</b> ✅")
        # Якщо час попередження ще не обрано (перша підписка), питаємо його;
        # інакше (зміна групи через /group) одразу показуємо статус.
        if user.lead_minutes is None:
            await ask_lead(callback.message)
        else:
            await send_status(callback.message, callback.message.chat.id)

    @router.callback_query(F.data.startswith("lead:"))
    async def on_lead_chosen(callback: CallbackQuery) -> None:
        """Користувач обрав час попередження (callback_data = "lead:<хвилини>")."""
        minutes = int(callback.data.split(":", 1)[1])
        # Захист від старих кнопок або підробленого callback_data.
        if minutes not in LEAD_OPTIONS:
            await callback.answer("Невідомий варіант")
            return
        user = storage.set_lead(callback.message.chat.id, minutes)
        await callback.answer()
        await callback.message.edit_text(f"Попереджатиму за <b>{minutes} хв</b> ✅")
        # Якщо групу ще не обрано, питаємо її; інакше показуємо статус.
        if user.queue_id is None:
            await ask_group(callback.message)
        else:
            await send_status(callback.message, callback.message.chat.id)

    return router
