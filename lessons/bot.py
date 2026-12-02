import asyncio
import logging
from telegram import BotCommand
from telegram.constants import ParseMode
from datetime import datetime

from telegram.error import BadRequest, ChatMigrated, Forbidden, TelegramError

from .workbook import get_day_texts, get_day_lesson_number
from .models import Chat

logger = logging.getLogger(__name__)

bot = None
application = None


async def set_commands():
    logger.info('Setting bot commands')
    commands = [
        BotCommand('start', 'Comenzar a recibir las lecciones'),
        BotCommand('leccion', 'Recibir la lección ahora'),
        BotCommand('modo', 'Configurar el modo de las lecciones (calendario o propia)'),
        BotCommand('idioma', 'Configurar el idioma de las lecciones'),
        BotCommand('stop', 'Dejar de recibir las lecciones'),
    ]
    await bot.set_my_commands(commands)


async def set_send_lesson(chat, do_send, send_msg=True):
    if chat.send_lesson == do_send: return
    chat.send_lesson = do_send
    await chat.asave()
    if send_msg:
        if chat.send_lesson:
            msg = '¡Hola! Soy el bot de lecciones de *Un Curso de Milagros*.\n\nEnvía /start para empezar'
        else:
            msg = 'Ya no enviaré las lecciones.\n\nPara volver a recibirlas, manda el mensaje */start*'
        await bot.send_message(chat.chat_id, msg, parse_mode=ParseMode.MARKDOWN)


def send_today_shortly(chat):
    async def task():
        await asyncio.sleep(3)
        await do_send_now(chat)
    asyncio.create_task(task())


async def get_chat(chat_id, is_group=None):
    chat = await Chat.objects.filter(chat_id=chat_id).afirst()
    if not chat:
        chat = Chat(chat_id=chat_id)
        await chat.asave()
    if is_group is not None and chat.is_group != is_group:
        logger.info(f'{chat} - setting as {"group" if is_group else "chat"}')
        chat.is_group = is_group
        await chat.asave()
    return chat


async def set_lesson_mode(chat_id, is_calendar, lesson_number=None, send_shortly=True):
    assert is_calendar or lesson_number is not None
    chat = await get_chat(chat_id)
    if is_calendar:
        chat.is_calendar = True
        chat.last_lesson_sent = None
    else:
        chat.is_calendar = False
        chat.last_lesson_sent = lesson_number - 1
    chat.last_sent = None
    await chat.asave()
    if send_shortly: send_today_shortly(chat)
    return chat


async def set_language(chat_id, language, send_shortly=True):
    """:return: the chat, or None if the language was already set"""
    assert language is not None
    chat = await get_chat(chat_id)
    if chat.language == language:
        return None
    chat.language = language
    chat.last_sent = None
    if not chat.is_calendar and chat.last_lesson_sent is not None:
        chat.last_lesson_sent -= 1  # FIXME: This is prone to errors, is there a better way to resend the same lesson?
    await chat.asave()
    if send_shortly: send_today_shortly(chat)
    return chat


async def try_send_all():
    chats = [chat async for chat in Chat.objects.filter(send_lesson=True).all() if can_send_now(chat)]
    logger.info(f'Send all - {len(chats)} chats')
    for chat in chats:
        chat = await Chat.objects.filter(pk=chat.pk, send_lesson=True).afirst()  # may have changed during the pass
        if chat and can_send_now(chat): await do_send_now(chat)


async def do_send_now(chat):
    """:return: True if the lesson was marked as sent"""
    today = datetime.now().date()
    if chat.is_calendar:
        lesson_number = get_day_lesson_number(today)
    elif not can_send_today(today, chat) and chat.last_lesson_sent is not None:  # already sent: repeat today's lesson
        lesson_number = chat.last_lesson_sent
    else:
        lesson_number = (chat.last_lesson_sent + 1) if chat.last_lesson_sent is not None else 0
        if lesson_number < 0 or lesson_number > 364:
            lesson_number = 0
    return await send_lesson(chat, lesson_number, language=chat.language)


def can_send_now(chat):
    now = datetime.now()
    today = now.date()
    if not can_send_today(today, chat):
        return False
    return 8 <= now.hour < 23


def can_send_today(today, chat):
    if not chat.last_sent:
        return True
    return (today - chat.last_sent).days >= 1


async def send_lesson(chat, lesson_number, language=None):
    """:return: True if the lesson was marked as sent"""
    logger.info(f'{chat} - Sending lesson {lesson_number + 1}')
    for text in get_day_texts(lesson_number, language=language):
        try:
            await __send_lesson_text(chat.chat_id, text)
        except Forbidden as e:  # blocked by the user, kicked from the group, etc
            logger.warning(f'{chat} - Cannot send, stopping lessons: {e}')
            chat.send_lesson = False
            await chat.asave()
            return False
        except (BadRequest, ChatMigrated) as e:  # retrying would fail again, so continue with the next text
            logger.warning(f'{chat} - Lesson {lesson_number + 1} rejected: {e}')
        except TelegramError as e:  # not marked as sent, so send_all_loop retries it
            logger.warning(f'{chat} - Lesson {lesson_number + 1} not sent: {e}')
            return False
    chat.last_sent = datetime.now().date()
    chat.last_lesson_sent = lesson_number
    await chat.asave()
    return True


async def __send_lesson_text(chat_id, text):
    messages = split_for_telegram(text)
    if len(messages) > 1:
        part_lengths = [len(message) for message in messages]
        logger.debug(f'Splitting message of length {len(text)} into {len(messages)} parts of lengths {part_lengths}')
    else:
        logger.debug(f'Sending message of length {len(text)}')
    for message in messages:
        await bot.send_message(chat_id, message, parse_mode=ParseMode.MARKDOWN)



def split_for_telegram(text):
    parts = []
    lines = text.split('\n')
    part_len = 0
    part = []
    for line in lines:
        new_len = part_len + len(line) + (1 if part_len else 0)
        if new_len <= 4096:
            part.append(line)
        else:
            parts.append('\n'.join(part))
            part = [line]
            new_len = len(line)
        part_len = new_len
    if len(part) > 0:
        parts.append('\n'.join(part))
    return parts
