import logging
from enum import Enum
from functools import wraps
from django.conf import settings
from telegram import ReplyKeyboardMarkup, ReplyKeyboardRemove, Update
from telegram.constants import ChatMemberStatus, ParseMode, ChatType
from telegram.error import Forbidden, TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes, ConversationHandler, ChatMemberHandler, \
    MessageHandler, filters
from . import bot as bot_module


logger = logging.getLogger(__name__)

GROUP_TYPES = (ChatType.GROUP, ChatType.SUPERGROUP)


class State(Enum):
    LESSON_MODE, LESSON_NUMBER, LESSON_LANGUAGE = range(1, 4)


class LessonType(Enum):
    FIRST = 'Primera'
    CALENDAR = 'Calendario'
    OTHER = 'Otra'


class LessonLanguage(Enum):
    ES = 'Castellano'
    EN = 'English'


async def initialize_bot():
    if not bot_module.bot:
        logger.info('Initializing bot')
        bot_module.application = Application.builder().token(settings.TELEGRAM_TOKEN).read_timeout(20).write_timeout(20).connect_timeout(20).pool_timeout(20).build()
        configure_handlers(bot_module.application)
        await bot_module.application.initialize()
        bot_module.bot = bot_module.application.bot
        logger.info(f'Bot: {bot_module.bot.username}')
        await bot_module.set_commands()
    return bot_module.application


def enum_regex(enum_type):
    regex = '|'.join([e.value for e in enum_type])
    return f'^({regex})$'


async def ignore_update(_: Update, __: ContextTypes.DEFAULT_TYPE):
    pass


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat if isinstance(update, Update) else None
    chat_str = f'chat_{chat.id}' if chat else 'no chat'
    if isinstance(context.error, Forbidden):  # blocked by the user, kicked from the group, etc
        logger.warning(f'{chat_str} - Cannot reply: {context.error}')
    else:
        logger.error(f'{chat_str} - Error handling update: {context.error!r}', exc_info=context.error)


def configure_handlers(application: Application):
    application.add_error_handler(on_error)

    # only the first matching handler runs, so this keeps edited messages from reaching the rest
    application.add_handler(MessageHandler(filters.UpdateType.EDITED_MESSAGE, ignore_update))

    start_handler = ConversationHandler(
        entry_points=[CommandHandler('start', start_state), CommandHandler('modo', lesson_mode_state)],
        states={
            State.LESSON_MODE: [MessageHandler(filters.Regex(enum_regex(LessonType)), lesson_set_mode_state)],
            State.LESSON_NUMBER: [MessageHandler(filters.TEXT & ~filters.COMMAND, lesson_number_state)]},
        fallbacks=[CommandHandler('cancel', cancel_state)], conversation_timeout=10 * 60, allow_reentry=True
    )
    language_handler = ConversationHandler(
        entry_points=[CommandHandler('idioma', language_state)],
        states={State.LESSON_LANGUAGE: [MessageHandler(filters.Regex(enum_regex(LessonLanguage)), language_set_state)]},
        fallbacks=[CommandHandler('cancel', cancel_state)], conversation_timeout=10 * 60, allow_reentry=True
    )
    member_handler = ChatMemberHandler(process_chat_member)
    stop_handler = ConversationHandler(entry_points=[CommandHandler('stop', stop_state)], states={}, fallbacks=[])

    application.add_handler(start_handler)
    application.add_handler(language_handler)
    application.add_handler(stop_handler)
    application.add_handler(member_handler)

    # Shortcut handlers:

    calendar_handler = ConversationHandler(entry_points=[CommandHandler('cal', calendar_state)], states={}, fallbacks=[])
    lesson_number_handler = ConversationHandler(entry_points=[
        CommandHandler('leccion', lesson_number_shortcut_state),
        CommandHandler('lesson', lesson_number_shortcut_state)
    ], states={}, fallbacks=[])

    application.add_handler(calendar_handler)
    application.add_handler(lesson_number_handler)

    for language in [LessonLanguage.EN, LessonLanguage.ES]:
        language_handler = ConversationHandler(
            entry_points=[CommandHandler(language.name.lower(), change_language_state_fn(language))],
            states={}, fallbacks=[]
        )
        application.add_handler(language_handler)


async def is_allowed(update: Update) -> bool:
    chat = update.effective_chat
    if chat.type not in GROUP_TYPES:
        return True
    sender_chat = update.effective_message.sender_chat
    if sender_chat:  # anonymous admins post as the group itself
        return sender_chat.id == chat.id
    # get_chat_member is not guaranteed to work for other users unless the bot is admin
    admins = await chat.get_administrators()
    return update.effective_user.id in [admin.user.id for admin in admins]


def admin_only(handler):
    @wraps(handler)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        if await is_allowed(update):
            return await handler(update, context)
        logger.info(f'group_{update.effective_chat.id} - {handler.__name__} - not an admin')
        await update.effective_message.reply_text('Solo los administradores del grupo pueden usar este comando.')
        return ConversationHandler.END
    return wrapper


@admin_only
async def start_state(update: Update, _: ContextTypes.DEFAULT_TYPE) -> int:
    chat = await get_or_create_chat(update)
    logger.info(f'{chat} - start_state')
    options = [LessonType.FIRST.value, LessonType.CALENDAR.value, LessonType.OTHER.value]
    await update.message.reply_text(
        '¡Hola! Soy el bot de *Un Curso de Milagros* y mi propósito es enviarte las lecciones todos los días.\n\n'
        '¿Deseas comenzar con la primera lección? ¿O deseas seguir la lección del día según el calendario?\n\n'
        'Envía /cancel para cancelar.\n',
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=get_reply_markup(options, placeholder='¿Tipo de lección?')
    )
    await bot_module.set_send_lesson(chat, True, send_msg=False)
    return State.LESSON_MODE


@admin_only
async def stop_state(update: Update, _: ContextTypes.DEFAULT_TYPE) -> int:
    chat = await get_or_create_chat(update)
    logger.info(f'{chat} - stop_state')
    await bot_module.set_send_lesson(chat, False, send_msg=False)
    await update.message.reply_text(
        'Ya no recibirás más las lecciones.\n\n'
        'Envía /start para volver a recibirlas.\n', parse_mode=ParseMode.MARKDOWN, reply_markup=ReplyKeyboardRemove())
    return ConversationHandler.END


def get_reply_markup(options, placeholder=None):
    return ReplyKeyboardMarkup([options], one_time_keyboard=True, input_field_placeholder=placeholder)


@admin_only
async def language_state(update: Update, _: ContextTypes.DEFAULT_TYPE) -> int:
    reply_markup = get_reply_markup([LessonLanguage.ES.value, LessonLanguage.EN.value], placeholder='¿Lenguaje?')
    chat = await get_or_create_chat(update)
    logger.info(f'{chat} - language_state')
    language = LessonLanguage[chat.language.upper()]
    await update.message.reply_text(
        '¿En qué lenguaje quieres las lecciones?\n\n'
        f'Actualmente estás recibiendo las lecciones en: {language.value}\n\n'
        'Envía /cancel para abandonar esta opción.\n',
        parse_mode=ParseMode.MARKDOWN, reply_markup=reply_markup)
    return State.LESSON_LANGUAGE


async def language_set_state(update: Update, _: ContextTypes.DEFAULT_TYPE) -> int:
    chat = await get_or_create_chat(update)
    language = LessonLanguage(update.message.text)
    logger.info(f'{chat} - language_set_state - {language}')
    if chat.language == language.name.lower():
        await already_set_language_message(update, language)
    else:
        await update.message.reply_text(f'Recibirás la lección del día en: {language.value}',
                                        reply_markup=ReplyKeyboardRemove())
        await bot_module.set_language(get_chat_id(update), language.name.lower())
    return ConversationHandler.END


async def already_set_language_message(update, language):
    await update.message.reply_text(
        f'Ya estás recibiendo las lecciones en {language.value}.',
        reply_markup=ReplyKeyboardRemove())


def change_language_state_fn(language: LessonLanguage):
    @admin_only
    async def change_language_state(update: Update, _: ContextTypes.DEFAULT_TYPE) -> int:
        chat = await get_or_create_chat(update)
        lang_code = language.name.lower()
        if chat.language == lang_code:
            await already_set_language_message(update, language)
            return ConversationHandler.END
        logger.info(f'{chat} - change language shortcut - {language.value}')
        chat = await bot_module.set_language(chat.chat_id, lang_code, send_shortly=False)
        if chat: await send_now(update, chat)
        return ConversationHandler.END
    return change_language_state


@admin_only
async def calendar_state(update: Update, _: ContextTypes.DEFAULT_TYPE) -> int:
    chat = await get_or_create_chat(update)
    logger.info(f'{chat} - calendar_state')
    chat = await bot_module.set_lesson_mode(chat.chat_id, True, send_shortly=False)
    await send_now(update, chat)
    return ConversationHandler.END


@admin_only
async def lesson_mode_state(update: Update, _: ContextTypes.DEFAULT_TYPE) -> int:
    chat = await get_or_create_chat(update)
    logger.info(f'{chat} - lesson_mode_state')
    await update.message.reply_text(
        '¿Quieres la lección del día según el calendario o ir en tu propia lección?\n\n'
        'Envía /cancel para abandonar esta opción.\n',
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=get_reply_markup([LessonType.CALENDAR.value, LessonType.OTHER.value],
                                      placeholder='¿Tipo de lección?'))
    return State.LESSON_MODE


async def lesson_set_mode_state(update: Update, _: ContextTypes.DEFAULT_TYPE) -> int:
    chat = await get_or_create_chat(update)
    lesson_type = LessonType(update.message.text)
    logger.info(f'{chat} - lesson_set_mode_state - {lesson_type}')
    if lesson_type == LessonType.FIRST:
        await update.message.reply_text('¡Comencemos con la primera lección!', reply_markup=ReplyKeyboardRemove())
        await bot_module.set_lesson_mode(get_chat_id(update), False, lesson_number=0)
        return ConversationHandler.END
    elif lesson_type == LessonType.CALENDAR:
        await update.message.reply_text('Recibirás la lección del día según el calendario.',
                                        reply_markup=ReplyKeyboardRemove())
        await bot_module.set_lesson_mode(get_chat_id(update), True)
        return ConversationHandler.END
    elif lesson_type == LessonType.OTHER or lesson_type == LessonType.OWN:
        await update.message.reply_text('Ingresa el número de lección (1 - 365) que quieres recibir hoy:\n',
                                        reply_markup=ReplyKeyboardRemove())
        return State.LESSON_NUMBER


async def lesson_number_state(update: Update, _: ContextTypes.DEFAULT_TYPE) -> int:
    chat = await get_or_create_chat(update)
    message_text = update.message.text.strip()
    logger.info(f'{chat} - lesson_number_state - {message_text}')
    try:
        number = int(message_text)
    except ValueError:
        number = None
    if number is None or number < 1 or number > 365:
        await update.message.reply_text('No es un número válido. Por favor ingresa un número entre 1 y 365:')
        return State.LESSON_NUMBER
    await update.message.reply_text(f'Recibirás las lecciones empezando hoy por la número {number}.',
                                    reply_markup=ReplyKeyboardRemove())
    await bot_module.set_lesson_mode(get_chat_id(update), False, lesson_number=number - 1)
    return ConversationHandler.END


@admin_only
async def lesson_number_shortcut_state(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    chat = await get_or_create_chat(update)
    logger.info(f'{chat} - lesson_number_shortcut_state - {context.args}')
    if not context.args:
        await send_now(update, chat)
        return ConversationHandler.END
    try:
        number = int(context.args[0].strip()) if len(context.args) == 1 else None
    except ValueError:
        number = None
    if number is None or number < 1 or number > 365:
        await update.message.reply_text("Por favor ingresa un número de 1 a 365 como argumento.")
        return ConversationHandler.END
    chat = await bot_module.set_lesson_mode(chat.chat_id, False, lesson_number=number - 1, send_shortly=False)
    await send_now(update, chat)
    return ConversationHandler.END


async def send_now(update: Update, chat):
    if not await bot_module.do_send_now(chat):
        try:
            await update.message.reply_text('No pude enviar la lección. Por favor intenta de nuevo con /leccion.')
        except TelegramError as e:  # likely the same problem that made the lesson fail
            logger.warning(f'{chat} - Cannot notify that the lesson was not sent: {e}')


async def cancel_state(update: Update, _: ContextTypes.DEFAULT_TYPE) -> int:
    chat = await get_or_create_chat(update)
    logger.info(f'{chat} - cancel_state')
    await update.message.reply_text('Opción cancelada.', reply_markup=ReplyKeyboardRemove())
    return ConversationHandler.END


def get_chat_id(update: Update) -> int | None:
    if update.message and update.message.chat:
        return update.message.chat_id
    elif update.my_chat_member and update.my_chat_member.chat:
        return update.my_chat_member.chat.id
    else:
        return None


async def get_or_create_chat(update: Update):
    is_group = None
    message_chat = (update.message and update.message.chat) or (update.my_chat_member and update.my_chat_member.chat)
    if message_chat and message_chat.type in GROUP_TYPES:
        is_group = True
    chat_id = get_chat_id(update)
    chat = await bot_module.get_chat(chat_id, is_group=is_group)
    if message_chat:
        await update_name_from_message(chat, message_chat)
    return chat


async def update_name_from_message(chat, message):
    name = message and (message.username or message.title)
    if name and chat.username != name:
        logger.info(f'{chat} - updating name to "{name}"')
        chat.username = name
        await chat.asave()


async def process_chat_member(update, _: ContextTypes.DEFAULT_TYPE):
    my_chat_member = update.my_chat_member
    new_chat_member = my_chat_member and update.my_chat_member.new_chat_member

    if new_chat_member and new_chat_member.user.id == bot_module.bot.id:
        chat = await get_or_create_chat(update)
        logger.info(f'{chat} - process_chat_member - {new_chat_member.status}')
        if new_chat_member.status == ChatMemberStatus.MEMBER:
            await bot_module.set_send_lesson(chat, True, send_msg=True)
        elif new_chat_member.status == ChatMemberStatus.LEFT:
            await bot_module.set_send_lesson(chat, False, send_msg=False)
