import random
import asyncio
from datetime import datetime, timedelta
from typing import Optional
import uuid

from aiogram import Bot, Dispatcher, F
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.filters import Command, CommandObject
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest

from config import BOT_TOKEN, ADMIN_IDS, DEFAULT_REGISTRATION_HOURS
from database import db, Queue, Participant, QueuePhase, ParticipantStatus

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# Хранилище задач автозакрытия
close_tasks: dict[str, asyncio.Task] = {}


# ========== УТИЛИТЫ ==========

def generate_queue_id() -> str:
    return uuid.uuid4().hex[:8]


def mention_user(p: Participant) -> str:
    """Формирует упоминание пользователя"""
    if p.username:
        return f"@{p.username}"
    else:
        return f"[{p.full_name}](tg://user?id={p.user_id})"


def get_registration_keyboard(queue_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✋ Записаться", callback_data=f"join:{queue_id}"),
            InlineKeyboardButton(text="🚪 Выйти", callback_data=f"leave:{queue_id}")
        ],
        [
            InlineKeyboardButton(text="📋 Список", callback_data=f"list:{queue_id}")
        ]
    ])


def get_active_keyboard(queue_id: str, is_admin: bool = False) -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(text="❌ Отказаться от места", callback_data=f"decline:{queue_id}")],
        [InlineKeyboardButton(text="📋 Актуальный список", callback_data=f"results:{queue_id}")]
    ]
    if is_admin:
        buttons.append([
            InlineKeyboardButton(text="🔄 Донабор", callback_data=f"additional:{queue_id}"),
            InlineKeyboardButton(text="🔒 Закрыть", callback_data=f"close_final:{queue_id}")
        ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def format_queue_status(queue: Queue) -> str:
    participants = db.get_participants(queue.id)
    active_count = sum(1 for p in participants if p.status != ParticipantStatus.DECLINED)
    
    phase_text = {
        QueuePhase.REGISTRATION: "🟢 Идёт запись",
        QueuePhase.ACTIVE: "🟡 Запись закрыта",
        QueuePhase.ADDITIONAL_REGISTRATION: "🟠 Донабор",
        QueuePhase.CLOSED: "🔴 Закрыта"
    }
    
    main_count = sum(1 for p in participants if p.status in (ParticipantStatus.MAIN, ParticipantStatus.PROMOTED))
    reserve_count = sum(1 for p in participants if p.status == ParticipantStatus.RESERVE)
    
    text = (
        f"📋 **Очередь: {queue.name}**\n\n"
        f"Статус: {phase_text[queue.phase]}\n"
        f"Основных мест: {main_count}/{queue.main_slots}\n"
        f"Резерв: {reserve_count}/{queue.reserve_slots}\n"
        f"Всего записалось: {active_count} чел.\n"
    )
    
    if queue.phase == QueuePhase.REGISTRATION:
        text += f"\n⏰ Закрытие: {queue.closes_at.strftime('%d.%m %H:%M')}"
    
    return text


def format_results_message(queue: Queue) -> str:
    """Формирует сообщение с результатами и @упоминаниями"""
    main_list = db.get_main_participants(queue.id)
    reserve_list = db.get_reserve_participants(queue.id)
    
    lines = [f"🎲 **Результаты: {queue.name}**\n"]
    
    # Основной список
    lines.append("**📌 Основной список:**")
    if main_list:
        for i, p in enumerate(main_list, 1):
            status_icon = "✅" if p.status == ParticipantStatus.PROMOTED else ""
            lines.append(f"  {i}. {mention_user(p)} {status_icon}")
    else:
        lines.append("  (пусто)")
    
    # Резерв
    if queue.reserve_slots > 0:
        lines.append("\n**🔄 Резерв:**")
        if reserve_list:
            for i, p in enumerate(reserve_list, 1):
                lines.append(f"  {i}. {mention_user(p)}")
        else:
            lines.append("  (пусто)")
    
    # Свободные места
    free_main = queue.main_slots - len(main_list)
    if free_main > 0:
        lines.append(f"\n⚠️ **Свободно основных мест: {free_main}**")
    
    return "\n".join(lines)


# ========== СОЗДАНИЕ ОЧЕРЕДИ ==========

@dp.message(Command("create"))
async def create_queue(message: Message, command: CommandObject):
    chat_id = message.chat.id
    user_id = message.from_user.id
    
    if user_id not in ADMIN_IDS:
        return await message.answer("⛔ Только админ может создавать очереди")
    
    args = command.args.split() if command.args else []
    
    if len(args) < 3:
        return await message.answer(
            "❌ **Формат:**\n"
            "`/create <название> <мест> <резерв> [часов]`\n\n"
            "**Примеры:**\n"
            "`/create Матан 5 2` — 8 часов (по умолчанию)\n"
            "`/create Физика 10 3 24` — 24 часа",
            parse_mode=ParseMode.MARKDOWN
        )
    
    try:
        name = args[0]
        main_slots = int(args[1])
        reserve_slots = int(args[2])
        hours = float(args[3]) if len(args) > 3 else DEFAULT_REGISTRATION_HOURS
    except ValueError:
        return await message.answer("❌ Неверные параметры")
    
    if main_slots < 1 or reserve_slots < 0 or hours <= 0:
        return await message.answer("❌ Некорректные значения")
    
    # Проверяем дубликат имени
    existing = db.find_queue_by_name(chat_id, name)
    if existing:
        return await message.answer(f"❌ Очередь с именем '{name}' уже существует")
    
    now = datetime.now()
    queue = Queue(
        id=generate_queue_id(),
        name=name,
        chat_id=chat_id,
        message_id=None,
        main_slots=main_slots,
        reserve_slots=reserve_slots,
        phase=QueuePhase.REGISTRATION,
        created_at=now,
        closes_at=now + timedelta(hours=hours)
    )
    
    db.create_queue(queue)
    
    keyboard = get_registration_keyboard(queue.id)
    msg = await message.answer(
        format_queue_status(queue),
        reply_markup=keyboard,
        parse_mode=ParseMode.MARKDOWN
    )
    
    queue.message_id = msg.message_id
    db.update_queue(queue)
    
    # Запускаем таймер
    schedule_auto_close(queue)
    
    try:
        await message.delete()
    except:
        pass


def schedule_auto_close(queue: Queue):
    """Планирует автоматическое закрытие очереди"""
    delay = (queue.closes_at - datetime.now()).total_seconds()
    if delay > 0:
        task = asyncio.create_task(auto_close_queue(queue.id, delay))
        close_tasks[queue.id] = task


async def auto_close_queue(queue_id: str, delay: float):
    await asyncio.sleep(delay)
    queue = db.get_queue(queue_id)
    if queue and queue.phase == QueuePhase.REGISTRATION:
        await finalize_registration(queue)
    elif queue and queue.phase == QueuePhase.ADDITIONAL_REGISTRATION:
        await finalize_additional(queue)


# ========== ЗАПИСЬ ==========

@dp.callback_query(F.data.startswith("join:"))
async def join_queue(callback: CallbackQuery):
    queue_id = callback.data.split(":")[1]
    queue = db.get_queue(queue_id)
    
    if not queue:
        return await callback.answer("❌ Очередь не найдена", show_alert=True)
    
    if queue.phase not in (QueuePhase.REGISTRATION, QueuePhase.ADDITIONAL_REGISTRATION):
        return await callback.answer("❌ Запись закрыта", show_alert=True)
    
    user = callback.from_user
    existing = db.get_participant(queue_id, user.id)
    
    if existing and existing.status != ParticipantStatus.DECLINED:
        return await callback.answer("✅ Вы уже записаны!", show_alert=True)
    
    participant = Participant(
        id=0,
        queue_id=queue_id,
        user_id=user.id,
        username=user.username,
        full_name=user.full_name,
        position=None,
        status=ParticipantStatus.PENDING,
        joined_at=datetime.now()
    )
    
    db.add_participant(participant)
    await update_queue_message(queue)
    
    count = db.count_participants(queue_id)
    await callback.answer(f"✅ Вы записаны! (всего: {count})", show_alert=True)


@dp.callback_query(F.data.startswith("leave:"))
async def leave_queue(callback: CallbackQuery):
    queue_id = callback.data.split(":")[1]
    queue = db.get_queue(queue_id)
    
    if not queue:
        return await callback.answer("❌ Очередь не найдена", show_alert=True)
    
    if queue.phase not in (QueuePhase.REGISTRATION, QueuePhase.ADDITIONAL_REGISTRATION):
        return await callback.answer("❌ Используйте кнопку 'Отказаться' в результатах", show_alert=True)
    
    user_id = callback.from_user.id
    
    if not db.remove_participant(queue_id, user_id):
        return await callback.answer("❌ Вы не записаны", show_alert=True)
    
    await update_queue_message(queue)
    await callback.answer("🚪 Вы вышли из очереди", show_alert=True)


@dp.callback_query(F.data.startswith("list:"))
async def show_list(callback: CallbackQuery):
    queue_id = callback.data.split(":")[1]
    queue = db.get_queue(queue_id)
    
    if not queue:
        return await callback.answer("❌ Очередь не найдена", show_alert=True)
    
    participants = db.get_participants(queue_id)
    active = [p for p in participants if p.status != ParticipantStatus.DECLINED]
    
    if not active:
        return await callback.answer("📋 Список пуст", show_alert=True)
    
    lines = [f"📋 {queue.name} — записались:\n"]
    for i, p in enumerate(active, 1):
        lines.append(f"{i}. {p.full_name}")
    
    text = "\n".join(lines)
    if len(text) > 200:
        await callback.message.reply(text)
        await callback.answer()
    else:
        await callback.answer(text, show_alert=True)


async def update_queue_message(queue: Queue):
    try:
        keyboard = get_registration_keyboard(queue.id)
        await bot.edit_message_text(
            chat_id=queue.chat_id,
            message_id=queue.message_id,
            text=format_queue_status(queue),
            reply_markup=keyboard,
            parse_mode=ParseMode.MARKDOWN
        )
    except TelegramBadRequest:
        pass


# ========== ЗАКРЫТИЕ ЗАПИСИ И РАНДОМИЗАЦИЯ ==========

@dp.message(Command("close"))
async def close_queue_command(message: Message, command: CommandObject):
    chat_id = message.chat.id
    user_id = message.from_user.id
    
    if user_id not in ADMIN_IDS:
        return await message.answer("⛔ Только админ может закрывать очереди")
    
    if not command.args:
        queues = db.get_active_queues(chat_id)
        if not queues:
            return await message.answer("❌ Нет активных очередей")
        
        lines = ["**Активные очереди:**\n"]
        for q in queues:
            lines.append(f"• `{q.name}` — {q.phase.value}")
        lines.append("\nИспользуйте: `/close <название>`")
        return await message.answer("\n".join(lines), parse_mode=ParseMode.MARKDOWN)
    
    name = command.args.strip()
    queue = db.find_queue_by_name(chat_id, name)
    
    if not queue:
        queue = db.get_queue(name)  # Попробуем как ID
        if not queue or queue.chat_id != chat_id:
            return await message.answer("❌ Очередь не найдена")
    
    if queue.phase == QueuePhase.REGISTRATION:
        await finalize_registration(queue)
    elif queue.phase == QueuePhase.ADDITIONAL_REGISTRATION:
        await finalize_additional(queue)
    else:
        return await message.answer("❌ Эта очередь уже закрыта для записи")
    
    try:
        await message.delete()
    except:
        pass


async def finalize_registration(queue: Queue):
    """Закрывает запись и проводит рандомизацию"""
    
    # Отменяем таймер
    if queue.id in close_tasks:
        close_tasks[queue.id].cancel()
        del close_tasks[queue.id]
    
    # Получаем участников и рандомизируем
    participants = db.get_pending_participants(queue.id)
    random.shuffle(participants)
    
    # Распределяем по спискам
    for i, p in enumerate(participants):
        if i < queue.main_slots:
            status = ParticipantStatus.MAIN
        elif i < queue.main_slots + queue.reserve_slots:
            status = ParticipantStatus.RESERVE
        else:
            status = ParticipantStatus.WAITING
        
        db.update_participant_status(queue.id, p.user_id, status, position=i + 1)
    
    queue.phase = QueuePhase.ACTIVE
    db.update_queue(queue)
    
    # Обновляем исходное сообщение
    try:
        await bot.edit_message_text(
            chat_id=queue.chat_id,
            message_id=queue.message_id,
            text=format_queue_status(queue) + "\n\n🔒 Запись завершена",
            reply_markup=None,
            parse_mode=ParseMode.MARKDOWN
        )
    except:
        pass
    
    # Отправляем результаты
    keyboard = get_active_keyboard(queue.id, is_admin=True)
    results_msg = await bot.send_message(
        queue.chat_id,
        format_results_message(queue),
        reply_markup=keyboard,
        parse_mode=ParseMode.MARKDOWN
    )
    
    queue.results_message_id = results_msg.message_id
    db.update_queue(queue)


# ========== ОТКАЗ ОТ МЕСТА ==========

@dp.callback_query(F.data.startswith("decline:"))
async def decline_spot(callback: CallbackQuery):
    queue_id = callback.data.split(":")[1]
    queue = db.get_queue(queue_id)
    user_id = callback.from_user.id
    
    if not queue:
        return await callback.answer("❌ Очередь не найдена", show_alert=True)
    
    if queue.phase not in (QueuePhase.ACTIVE, QueuePhase.ADDITIONAL_REGISTRATION):
        return await callback.answer("❌ Нельзя отказаться в этой фазе", show_alert=True)
    
    participant = db.get_participant(queue_id, user_id)
    
    if not participant:
        return await callback.answer("❌ Вы не участвуете в этой очереди", show_alert=True)
    
    if participant.status in (ParticipantStatus.DECLINED, ParticipantStatus.WAITING):
        return await callback.answer("❌ Вы уже отказались или не в списке", show_alert=True)
    
    was_main = participant.status in (ParticipantStatus.MAIN, ParticipantStatus.PROMOTED)
    
    # Отмечаем отказ
    db.update_participant_status(queue_id, user_id, ParticipantStatus.DECLINED)
    
    await callback.answer("✅ Вы отказались от места", show_alert=True)
    
    # Если был в основном — продвигаем резерв
    if was_main:
        await promote_reserve(queue)
    
    # Обновляем сообщение с результатами
    await update_results_message(queue)


async def promote_reserve(queue: Queue):
    """Продвигает первого резервиста в основной список"""
    reserve = db.get_first_reserve(queue.id)
    
    if not reserve:
        return
    
    # Находим свободную позицию в основном списке
    main_list = db.get_main_participants(queue.id)
    new_position = len(main_list) + 1
    
    db.update_participant_status(
        queue.id, 
        reserve.user_id, 
        ParticipantStatus.PROMOTED,
        position=new_position
    )
    
    # Уведомляем резервиста
    try:
        await bot.send_message(
            reserve.user_id,
            f"🎉 **Отличные новости!**\n\n"
            f"Вы продвинуты в основной список очереди **{queue.name}**!\n"
            f"Кто-то отказался от своего места.",
            parse_mode=ParseMode.MARKDOWN
        )
    except:
        # Не можем отправить ЛС — отправляем в чат
        await bot.send_message(
            queue.chat_id,
            f"🎉 {mention_user(reserve)} продвинут(а) в основной список!",
            parse_mode=ParseMode.MARKDOWN
        )


@dp.callback_query(F.data.startswith("results:"))
async def show_results(callback: CallbackQuery):
    queue_id = callback.data.split(":")[1]
    queue = db.get_queue(queue_id)
    
    if not queue:
        return await callback.answer("❌ Очередь не найдена", show_alert=True)
    
    text = format_results_message(queue)
    if len(text) > 200:
        await callback.message.reply(text, parse_mode=ParseMode.MARKDOWN)
        await callback.answer()
    else:
        await callback.answer(text[:200], show_alert=True)


async def update_results_message(queue: Queue):
    if not queue.results_message_id:
        return
    
    try:
        keyboard = get_active_keyboard(queue.id, is_admin=True)
        await bot.edit_message_text(
            chat_id=queue.chat_id,
            message_id=queue.results_message_id,
            text=format_results_message(queue),
            reply_markup=keyboard,
            parse_mode=ParseMode.MARKDOWN
        )
    except TelegramBadRequest:
        pass


# ========== ДОНАБОР ==========

@dp.callback_query(F.data.startswith("additional:"))
async def start_additional_registration(callback: CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        return await callback.answer("⛔ Только админ", show_alert=True)
    
    queue_id = callback.data.split(":")[1]
    queue = db.get_queue(queue_id)
    
    if not queue:
        return await callback.answer("❌ Очередь не найдена", show_alert=True)
    
    if queue.phase != QueuePhase.ACTIVE:
        return await callback.answer("❌ Донабор возможен только после закрытия основной записи", show_alert=True)
    
    # Считаем свободные места
    main_list = db.get_main_participants(queue.id)
    free_slots = queue.main_slots - len(main_list)
    
    if free_slots <= 0:
        return await callback.answer("✅ Все места заняты, донабор не нужен", show_alert=True)
    
    # Открываем донабор
    queue.phase = QueuePhase.ADDITIONAL_REGISTRATION
    queue.closes_at = datetime.now() + timedelta(hours=DEFAULT_REGISTRATION_HOURS)
    db.update_queue(queue)
    
    keyboard = get_registration_keyboard(queue.id)
    msg = await bot.send_message(
        queue.chat_id,
        f"🔄 **ДОНАБОР: {queue.name}**\n\n"
        f"Свободных мест: **{free_slots}**\n"
        f"Резерв: **нет** (только основные места)\n\n"
        f"⏰ До: {queue.closes_at.strftime('%d.%m %H:%M')}",
        reply_markup=keyboard,
        parse_mode=ParseMode.MARKDOWN
    )
    
    queue.message_id = msg.message_id
    db.update_queue(queue)
    
    schedule_auto_close(queue)
    
    await callback.answer(f"🔄 Донабор открыт на {free_slots} мест", show_alert=True)


async def finalize_additional(queue: Queue):
    """Закрывает донабор"""
    
    if queue.id in close_tasks:
        close_tasks[queue.id].cancel()
        del close_tasks[queue.id]
    
    # Получаем новых участников
    pending = db.get_pending_participants(queue.id)
    random.shuffle(pending)
    
    # Считаем свободные места
    main_list = db.get_main_participants(queue.id)
    free_slots = queue.main_slots - len(main_list)
    
    # Распределяем
    added = []
    for i, p in enumerate(pending):
        if i < free_slots:
            db.update_participant_status(
                queue.id, p.user_id, 
                ParticipantStatus.PROMOTED, 
                position=len(main_list) + i + 1
            )
            added.append(p)
        else:
            db.update_participant_status(queue.id, p.user_id, ParticipantStatus.WAITING)
    
    queue.phase = QueuePhase.ACTIVE
    db.update_queue(queue)
    
    # Уведомляем
    if added:
        mentions = ", ".join(mention_user(p) for p in added)
        await bot.send_message(
            queue.chat_id,
            f"✅ **Донабор завершён: {queue.name}**\n\n"
            f"Добавлены в основной список:\n{mentions}",
            parse_mode=ParseMode.MARKDOWN
        )
    else:
        await bot.send_message(
            queue.chat_id,
            f"😕 Донабор **{queue.name}** завершён. Никто не записался.",
            parse_mode=ParseMode.MARKDOWN
        )
    
    await update_results_message(queue)


# ========== ПОЛНОЕ ЗАКРЫТИЕ ==========

@dp.callback_query(F.data.startswith("close_final:"))
async def close_final(callback: CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        return await callback.answer("⛔ Только админ", show_alert=True)
    
    queue_id = callback.data.split(":")[1]
    queue = db.get_queue(queue_id)
    
    if not queue:
        return await callback.answer("❌ Очередь не найдена", show_alert=True)
    
    queue.phase = QueuePhase.CLOSED
    db.update_queue(queue)
    
    # Убираем кнопки
    try:
        await bot.edit_message_reply_markup(
            chat_id=queue.chat_id,
            message_id=queue.results_message_id,
            reply_markup=None
        )
    except:
        pass
    
    await callback.answer("🔒 Очередь полностью закрыта", show_alert=True)
    await bot.send_message(
        queue.chat_id,
        f"🔒 Очередь **{queue.name}** полностью закрыта.",
        parse_mode=ParseMode.MARKDOWN
    )


# ========== СЛУЖЕБНЫЕ КОМАНДЫ ==========

@dp.message(Command("queues"))
async def list_queues(message: Message):
    chat_id = message.chat.id
    queues_list = db.get_active_queues(chat_id)
    
    if not queues_list:
        return await message.answer("📋 Нет активных очередей")
    
    lines = ["**📋 Активные очереди:**\n"]
    for q in queues_list:
        count = db.count_participants(q.id)
        phase_icon = {"registration": "🟢", "active": "🟡", "additional": "🟠"}.get(q.phase.value, "⚪")
        lines.append(f"{phase_icon} **{q.name}** — {count} чел.")
    
    await message.answer("\n".join(lines), parse_mode=ParseMode.MARKDOWN)


@dp.message(Command("help", "start"))
async def help_command(message: Message):
    is_admin = message.from_user.id in ADMIN_IDS
    
    text = """
**🤖 Бот для очередей с резервом**

**Для всех:**
• Нажмите «Записаться» под сообщением очереди
• После закрытия — можно отказаться от места
• Резервисты автоматически продвигаются

`/queues` — активные очереди
"""
    
    if is_admin:
        text += """
**Для админа:**
`/create <имя> <мест> <резерв> [часов]`
`/close <имя>` — закрыть досрочно

**Примеры:**
`/create Матан 5 2` → 5 основных + 2 резерв, 8ч
`/create Физика 10 3 24` → запись на 24 часа
"""
    
    await message.answer(text, parse_mode=ParseMode.MARKDOWN)


# ========== ВОССТАНОВЛЕНИЕ ПОСЛЕ РЕСТАРТА ==========

async def restore_timers():
    """Восстанавливает таймеры автозакрытия после рестарта"""
    queues_list = db.get_registration_queues()
    
    for queue in queues_list:
        delay = (queue.closes_at - datetime.now()).total_seconds()
        if delay > 0:
            schedule_auto_close(queue)
        else:
            # Время прошло — закрываем
            if queue.phase == QueuePhase.REGISTRATION:
                await finalize_registration(queue)
            elif queue.phase == QueuePhase.ADDITIONAL_REGISTRATION:
                await finalize_additional(queue)
    
    print(f"Восстановлено таймеров: {len(close_tasks)}")


# ========== ЗАПУСК ==========

async def main():
    print("Бот запускается...")
    await restore_timers()
    print("Бот запущен!")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())