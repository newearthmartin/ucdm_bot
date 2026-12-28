import logging
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock, patch
from django.test import SimpleTestCase, TestCase
from telegram import Update, User
from telegram.error import BadRequest, ChatMigrated, Forbidden, NetworkError, RetryAfter, TimedOut
from telegram.ext import Application, ExtBot
from . import bot as bot_module
from .bot_updates import configure_handlers
from .models import Chat
from .workbook import get_day_lesson_number, get_day_texts


def setUpModule():
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)


class WorkbookTests(SimpleTestCase):
    def test_day_lesson_number(self):
        self.assertEqual(get_day_lesson_number(date(2026, 1, 1)), 0)
        self.assertEqual(get_day_lesson_number(date(2026, 12, 31)), 364)

    def test_day_lesson_number_leap_year(self):
        self.assertEqual(get_day_lesson_number(date(2028, 12, 30)), 364)
        self.assertEqual(get_day_lesson_number(date(2028, 12, 31)), 364)

    def test_all_lessons_fit_in_telegram_messages(self):
        for language in ['es', 'en']:
            for day in range(365):
                with self.subTest(language=language, day=day):
                    texts = get_day_texts(day, language=language)
                    self.assertTrue(texts)
                    for text in texts:
                        for message in bot_module.split_for_telegram(text):
                            self.assertTrue(message.strip())
                            self.assertLessEqual(len(message), 4096)


class SplitForTelegramTests(SimpleTestCase):
    def test_short_text_is_not_split(self):
        self.assertEqual(bot_module.split_for_telegram('a\nb'), ['a\nb'])

    def test_limit(self):
        text = 'a' * 2000 + '\n' + 'b' * 2095
        self.assertEqual(bot_module.split_for_telegram(text), [text])
        self.assertEqual(len(bot_module.split_for_telegram(text + 'b')), 2)

    def test_splits_at_lines_without_losing_text(self):
        text = '\n'.join(str(i) * 100 for i in range(200))
        parts = bot_module.split_for_telegram(text)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(part) <= 4096 for part in parts))
        self.assertEqual('\n'.join(parts), text)


class CanSendNowTests(SimpleTestCase):
    def can_send_at(self, hour, last_sent=None):
        with patch('lessons.bot.datetime') as mock_datetime:
            mock_datetime.now.return_value = datetime(2026, 3, 10, hour, 30)
            return bot_module.can_send_now(Chat(chat_id=1, last_sent=last_sent))

    def test_hours(self):
        for hour, expected in [(0, False), (7, False), (8, True), (22, True), (23, False)]:
            with self.subTest(hour=hour):
                self.assertEqual(self.can_send_at(hour), expected)

    def test_only_once_a_day(self):
        self.assertFalse(self.can_send_at(12, last_sent=date(2026, 3, 10)))
        self.assertTrue(self.can_send_at(12, last_sent=date(2026, 3, 9)))


class SendLessonTests(TestCase):
    def setUp(self):
        self.bot = self.enterContext(patch.object(bot_module, 'bot', AsyncMock()))
        self.enterContext(patch('lessons.bot.get_day_texts', side_effect=lambda n, language: [f'{language} {n}']))

    async def send(self, **kwargs):
        chat = await Chat.objects.acreate(chat_id=1, send_lesson=True, **kwargs)
        await bot_module.do_send_now(chat)
        await chat.arefresh_from_db()
        return chat

    def sent_texts(self):
        return [call.args[1] for call in self.bot.send_message.call_args_list]

    async def test_calendar(self):
        with patch('lessons.bot.get_day_lesson_number', return_value=41):
            chat = await self.send(is_calendar=True, last_lesson_sent=3)
        self.assertEqual(self.sent_texts(), ['es 41'])
        self.assertEqual(chat.last_lesson_sent, 41)
        self.assertEqual(chat.last_sent, date.today())

    async def test_own_mode(self):
        for last, expected in [(None, 0), (-1, 0), (0, 1), (363, 364), (364, 0)]:
            with self.subTest(last=last):
                await Chat.objects.all().adelete()
                self.bot.reset_mock()
                chat = await self.send(is_calendar=False, last_lesson_sent=last)
                self.assertEqual(self.sent_texts(), [f'es {expected}'])
                self.assertEqual(chat.last_lesson_sent, expected)

    async def test_already_sent_today_repeats_the_lesson(self):
        chat = await self.send(is_calendar=False, last_lesson_sent=4, last_sent=date.today())
        self.assertEqual(self.sent_texts(), ['es 4'])
        self.assertEqual(chat.last_lesson_sent, 4)
        self.bot.reset_mock()
        with patch('lessons.bot.get_day_lesson_number', return_value=41):
            await Chat.objects.all().adelete()
            await self.send(is_calendar=True, last_lesson_sent=41, last_sent=date.today())
        self.assertEqual(self.sent_texts(), ['es 41'])

    async def test_sent_yesterday_sends_the_next_lesson(self):
        await self.send(is_calendar=False, last_lesson_sent=4, last_sent=date.today() - timedelta(days=1))
        self.assertEqual(self.sent_texts(), ['es 5'])

    async def test_language(self):
        await self.send(is_calendar=False, language='en')
        self.assertEqual(self.sent_texts(), ['en 0'])

    async def test_forbidden_stops_sending(self):
        for error in ['bot was blocked by the user', 'bot was kicked from the group chat', 'user is deactivated']:
            with self.subTest(error=error):
                await Chat.objects.all().adelete()
                self.bot.send_message.side_effect = Forbidden(f'Forbidden: {error}')
                chat = await self.send(is_calendar=False, last_lesson_sent=3)
                self.assertFalse(chat.send_lesson)
                self.assertIsNone(chat.last_sent)
                self.assertEqual(chat.last_lesson_sent, 3)

    async def test_temporary_error_leaves_lesson_unsent(self):
        for error in [TimedOut(), NetworkError('Bad Gateway'), RetryAfter(30)]:
            with self.subTest(error=error):
                await Chat.objects.all().adelete()
                self.bot.send_message.side_effect = error
                chat = await self.send(is_calendar=False, last_lesson_sent=3)
                self.assertTrue(chat.send_lesson)
                self.assertIsNone(chat.last_sent)
                self.assertEqual(chat.last_lesson_sent, 3)

    async def test_temporary_error_is_retried(self):
        self.bot.send_message.side_effect = TimedOut()
        chat = await self.send(is_calendar=False, last_lesson_sent=3)
        self.bot.send_message.side_effect = None
        self.bot.reset_mock()
        with patch('lessons.bot.datetime') as mock_datetime:
            mock_datetime.now.return_value = datetime(2026, 3, 10, 12)
            await bot_module.try_send_all()
            await bot_module.try_send_all()
        await chat.arefresh_from_db()
        self.assertEqual(self.sent_texts(), ['es 4'])
        self.assertEqual(chat.last_lesson_sent, 4)

    async def test_temporary_error_in_one_chat_does_not_affect_others(self):
        await Chat.objects.acreate(chat_id=1, send_lesson=True, is_calendar=False)
        await Chat.objects.acreate(chat_id=2, send_lesson=True, is_calendar=False)
        self.bot.send_message.side_effect = [TimedOut(), None]
        with patch('lessons.bot.datetime') as mock_datetime:
            mock_datetime.now.return_value = datetime(2026, 3, 10, 12)
            await bot_module.try_send_all()
        self.assertIsNone((await Chat.objects.aget(chat_id=1)).last_sent)
        self.assertIsNotNone((await Chat.objects.aget(chat_id=2)).last_sent)

    async def test_permanent_error_continues_with_next_text(self):
        for error in [BadRequest("Can't parse entities"), ChatMigrated(-1001)]:
            with self.subTest(error=error), \
                    patch('lessons.bot.get_day_texts', return_value=['intro', 'lesson']):
                await Chat.objects.all().adelete()
                self.bot.reset_mock()
                self.bot.send_message.side_effect = [error, None]
                chat = await self.send(is_calendar=False, last_lesson_sent=3)
                self.assertEqual(self.sent_texts(), ['intro', 'lesson'])
                self.assertTrue(chat.send_lesson)
                self.assertEqual(chat.last_lesson_sent, 4)

    async def test_send_all_skips_stopped_and_already_sent(self):
        await Chat.objects.acreate(chat_id=1, send_lesson=True)
        await Chat.objects.acreate(chat_id=2, send_lesson=False)
        await Chat.objects.acreate(chat_id=3, send_lesson=True, last_sent=date(2026, 3, 10))
        with patch('lessons.bot.datetime') as mock_datetime:
            mock_datetime.now.return_value = datetime(2026, 3, 10, 12)
            await bot_module.try_send_all()
        self.assertEqual([call.args[0] for call in self.bot.send_message.call_args_list], [1])

    async def test_send_all_sees_changes_made_during_the_pass(self):
        changes = [
            dict(last_sent=date(2026, 3, 10), last_lesson_sent=5),  # /leccion
            dict(send_lesson=False),  # /stop
            None]  # deleted
        for change in changes:
            with self.subTest(change=change), patch('lessons.bot.datetime') as mock_datetime:
                mock_datetime.now.return_value = datetime(2026, 3, 10, 12)
                await Chat.objects.all().adelete()
                self.bot.reset_mock()
                await Chat.objects.acreate(chat_id=1, send_lesson=True)
                await Chat.objects.acreate(chat_id=2, send_lesson=True, is_calendar=False, last_lesson_sent=4)
                await Chat.objects.acreate(chat_id=3, send_lesson=True)

                async def send_message(chat_id, *_, **__):
                    if chat_id == 1:
                        chats = Chat.objects.filter(chat_id=2)
                        await (chats.aupdate(**change) if change else chats.adelete())
                self.bot.send_message.side_effect = send_message
                await bot_module.try_send_all()
                self.assertEqual([call.args[0] for call in self.bot.send_message.call_args_list], [1, 3])
                if change:
                    chat = await Chat.objects.aget(chat_id=2)
                    self.assertEqual({key: getattr(chat, key) for key in change}, change)

    async def test_do_send_now_returns_whether_it_was_sent(self):
        for error, expected in [(None, True), (TimedOut(), False), (RetryAfter(30), False),
                                (Forbidden('Forbidden: bot was blocked by the user'), False),
                                (BadRequest("Can't parse entities"), True)]:
            with self.subTest(error=error):
                self.bot.send_message.side_effect = error
                self.assertIs(await bot_module.do_send_now(Chat(chat_id=1, pk=1)), expected)
                await Chat.objects.all().adelete()


class SettingsTests(TestCase):
    def setUp(self):
        self.send_today_shortly = self.enterContext(patch('lessons.bot.send_today_shortly'))

    async def test_set_language_resends_same_lesson(self):
        await Chat.objects.acreate(chat_id=1, is_calendar=False, last_lesson_sent=5, last_sent=date.today())
        await bot_module.set_language(1, 'en')
        chat = await Chat.objects.aget(chat_id=1)
        self.assertEqual(chat.language, 'en')
        self.assertIsNone(chat.last_sent)
        self.assertEqual(chat.last_lesson_sent + 1, 5)
        self.send_today_shortly.assert_called_once()

    async def test_set_same_language_does_nothing(self):
        await Chat.objects.acreate(chat_id=1, is_calendar=False, last_lesson_sent=5)
        await bot_module.set_language(1, 'es')
        self.assertEqual((await Chat.objects.aget(chat_id=1)).last_lesson_sent, 5)
        self.send_today_shortly.assert_not_called()

    async def test_set_language_calendar_keeps_last_lesson(self):
        await Chat.objects.acreate(chat_id=1, is_calendar=True, last_lesson_sent=5)
        await bot_module.set_language(1, 'en')
        self.assertEqual((await Chat.objects.aget(chat_id=1)).last_lesson_sent, 5)

    async def test_set_lesson_mode(self):
        await bot_module.set_lesson_mode(1, False, lesson_number=0)
        chat = await Chat.objects.aget(chat_id=1)
        self.assertFalse(chat.is_calendar)
        self.assertEqual(chat.last_lesson_sent, -1)
        await bot_module.set_lesson_mode(1, True)
        chat = await Chat.objects.aget(chat_id=1)
        self.assertTrue(chat.is_calendar)
        self.assertIsNone(chat.last_lesson_sent)


class CommandTests(TestCase):
    ADMIN, MEMBER, GROUP_ANONYMOUS_BOT = 1, 2, 1087968824
    COMMANDS = ['/start', '/modo', '/idioma', '/stop', '/cal', '/leccion', '/lesson',
                '/leccion 5', '/lesson 5', '/es', '/en']
    DENIED = 'Solo los administradores del grupo pueden usar este comando.'

    def setUp(self):
        self.send_today_shortly = self.enterContext(patch('lessons.bot.send_today_shortly'))
        self.do_send_now = self.enterContext(patch('lessons.bot.do_send_now'))
        admins = AsyncMock(return_value=[Mock(user=Mock(id=self.ADMIN))])
        self.get_admins = self.enterContext(patch.object(ExtBot, 'get_chat_administrators', admins))
        self.send_message = self.enterContext(patch.object(ExtBot, 'send_message', AsyncMock()))
        self.update_id = 0
        self.app = Application.builder().token('1:test').build()
        self.app.bot._bot_user = User(9, 'bot', True, username='bot')
        self.app._initialized = True  # avoids calling Telegram
        configure_handlers(self.app)

    async def send(self, text, user, chat_type='group', chat_id=-100, sender_chat=None, edited=False):
        """:return: True if the command was denied"""
        self.update_id += 1
        self.send_message.reset_mock()
        message = {
            'message_id': self.update_id, 'date': int(datetime.now(timezone.utc).timestamp()), 'text': text,
            'chat': {'id': chat_id, 'type': chat_type, 'title': 'title'},
            'from': {'id': user, 'is_bot': False, 'first_name': 'name'}}
        if text.startswith('/'):
            message['entities'] = [{'type': 'bot_command', 'offset': 0, 'length': len(text.split()[0])}]
        if sender_chat:
            message['sender_chat'] = {'id': sender_chat, 'type': 'channel', 'title': 'sender'}
        update = {'update_id': self.update_id, 'edited_message' if edited else 'message': message}
        await self.app.process_update(Update.de_json(update, self.app.bot))
        return any(call.kwargs.get('text') == self.DENIED for call in self.send_message.call_args_list)

    async def test_group_members_are_denied(self):
        for chat_type in ['group', 'supergroup']:
            for command in self.COMMANDS:
                with self.subTest(chat_type=chat_type, command=command):
                    self.assertTrue(await self.send(command, self.MEMBER, chat_type))
                    self.assertFalse(await Chat.objects.aexists())
                    self.send_today_shortly.assert_not_called()
                    self.do_send_now.assert_not_called()

    async def test_group_admins_are_allowed(self):
        for chat_type in ['group', 'supergroup']:
            for command in self.COMMANDS:
                with self.subTest(chat_type=chat_type, command=command):
                    await Chat.objects.all().adelete()
                    self.assertFalse(await self.send(command, self.ADMIN, chat_type))
                    self.assertTrue(await Chat.objects.aexists())

    async def test_anonymous_admin_is_allowed(self):
        self.assertFalse(await self.send('/stop', self.GROUP_ANONYMOUS_BOT, 'supergroup', sender_chat=-100))

    async def test_sending_as_channel_is_denied(self):
        self.assertTrue(await self.send('/stop', self.ADMIN, 'supergroup', sender_chat=-777))

    async def test_private_chat_does_not_check_admins(self):
        for command in self.COMMANDS:
            with self.subTest(command=command):
                self.assertFalse(await self.send(command, self.MEMBER, 'private', chat_id=50))
        self.get_admins.assert_not_called()

    async def test_member_does_not_interfere_with_admin_conversation(self):
        await self.send('/start', self.ADMIN)
        self.assertTrue(await self.send('/start', self.MEMBER))
        await self.send('Calendario', self.MEMBER)
        self.send_today_shortly.assert_not_called()
        await self.send('Otra', self.ADMIN)
        await self.send('7', self.ADMIN)
        chat = await Chat.objects.aget(chat_id=-100)
        self.assertFalse(chat.is_calendar)
        self.assertEqual(chat.last_lesson_sent + 1, 6)
        self.send_today_shortly.assert_called_once()

    async def test_edited_commands_are_ignored(self):
        errors = []
        self.app.add_error_handler(AsyncMock(side_effect=lambda _, context: errors.append(context.error)))
        for chat_type, chat_id in [('private', 50), ('group', -100)]:
            for command in self.COMMANDS:
                with self.subTest(chat_type=chat_type, command=command):
                    await self.send(command, self.ADMIN, chat_type, chat_id=chat_id, edited=True)
                    self.send_message.assert_not_called()
        self.assertEqual(errors, [])
        self.assertFalse(await Chat.objects.aexists())

    async def test_edited_answer_is_ignored(self):
        await self.send('/start', self.MEMBER, 'private', chat_id=50)
        await self.send('Calendario', self.MEMBER, 'private', chat_id=50, edited=True)
        self.send_today_shortly.assert_not_called()
        await self.send('Calendario', self.MEMBER, 'private', chat_id=50)
        self.send_today_shortly.assert_called_once()

    async def test_is_group(self):
        for chat_type, expected in [('private', False), ('group', True), ('supergroup', True)]:
            with self.subTest(chat_type=chat_type):
                await Chat.objects.all().adelete()
                await self.send('/stop', self.ADMIN, chat_type)
                self.assertEqual((await Chat.objects.aget()).is_group, expected)

    async def test_start_and_stop(self):
        await self.send('/start', self.MEMBER, 'private', chat_id=50)
        self.assertTrue((await Chat.objects.aget(chat_id=50)).send_lesson)
        await self.send('/stop', self.MEMBER, 'private', chat_id=50)
        self.assertFalse((await Chat.objects.aget(chat_id=50)).send_lesson)

    async def test_invalid_lesson_number(self):
        for command in ['/leccion 0', '/leccion 366', '/leccion x']:
            with self.subTest(command=command):
                await self.send(command, self.MEMBER, 'private', chat_id=50)
                self.send_message.assert_called_once()
        self.send_today_shortly.assert_not_called()

    async def test_lesson_without_number_sends_now(self):
        for command in ['/leccion', '/lesson']:
            for send_lesson in [True, False]:
                with self.subTest(command=command, send_lesson=send_lesson):
                    await Chat.objects.all().adelete()
                    self.do_send_now.reset_mock()
                    chat = await Chat.objects.acreate(
                        chat_id=50, is_calendar=False, send_lesson=send_lesson, last_lesson_sent=4, last_sent=date.today())
                    await self.send(command, self.MEMBER, 'private', chat_id=50)
                    self.do_send_now.assert_called_once_with(chat)
                    await chat.arefresh_from_db()
                    self.assertEqual((chat.is_calendar, chat.send_lesson, chat.last_lesson_sent), (False, send_lesson, 4))
        self.send_today_shortly.assert_not_called()

    async def test_lesson_not_sent_is_notified(self):
        for sent, replies in [(True, 0), (False, 1)]:
            with self.subTest(sent=sent):
                self.do_send_now.return_value = sent
                await self.send('/leccion', self.MEMBER, 'private', chat_id=50)
                self.assertEqual(self.send_message.call_count, replies)

    async def test_failure_notifying_lesson_not_sent_is_handled(self):
        errors = []

        async def on_error(_, context):
            errors.append(context.error)
        self.app.add_error_handler(on_error)
        self.do_send_now.return_value = False
        self.send_message.side_effect = TimedOut()
        await self.send('/leccion', self.MEMBER, 'private', chat_id=50)
        self.send_message.assert_called_once()
        self.assertEqual(errors, [])

    async def test_commands_work_while_waiting_for_lesson_number(self):
        await self.send('/start', self.MEMBER, 'private', chat_id=50)
        await self.send('Otra', self.MEMBER, 'private', chat_id=50)
        await self.send('/leccion', self.MEMBER, 'private', chat_id=50)
        self.do_send_now.assert_called_once()
        self.send_message.assert_not_called()
        await self.send('x', self.MEMBER, 'private', chat_id=50)  # still waiting for the number
        self.send_message.assert_called_once()
        await self.send('/cancel', self.MEMBER, 'private', chat_id=50)
        self.assertEqual(self.send_message.call_args.kwargs['text'], 'Opción cancelada.')
        await self.send('7', self.MEMBER, 'private', chat_id=50)
        self.send_message.assert_not_called()
        self.send_today_shortly.assert_not_called()

    async def test_answering_lesson_number(self):
        await self.send('/start', self.MEMBER, 'private', chat_id=50)
        await self.send('Otra', self.MEMBER, 'private', chat_id=50)
        await self.send('7', self.MEMBER, 'private', chat_id=50)
        self.send_today_shortly.assert_called_once()
        self.assertEqual((await Chat.objects.aget(chat_id=50)).last_lesson_sent, 5)

    async def test_lesson_number_sends_now(self):
        for command in ['/leccion 7', '/lesson 7']:
            with self.subTest(command=command):
                await Chat.objects.all().adelete()
                self.do_send_now.reset_mock()
                await Chat.objects.acreate(chat_id=50, last_lesson_sent=20, last_sent=date.today())
                await self.send(command, self.MEMBER, 'private', chat_id=50)
                self.do_send_now.assert_called_once()
                chat = self.do_send_now.call_args.args[0]
                self.assertEqual((chat.is_calendar, chat.last_lesson_sent, chat.last_sent), (False, 5, None))
                self.send_message.assert_not_called()
        self.send_today_shortly.assert_not_called()

    async def test_lesson_number_not_sent_is_notified(self):
        self.do_send_now.return_value = False
        await self.send('/leccion 7', self.MEMBER, 'private', chat_id=50)
        self.send_message.assert_called_once()

    async def test_shortcuts_without_reply_send_now(self):
        for command, expected in [('/cal', (True, None, 'en')), ('/en', (False, 3, 'en')), ('/es', (False, 3, 'es'))]:
            with self.subTest(command=command):
                await Chat.objects.all().adelete()
                self.do_send_now.reset_mock()
                language = 'es' if command == '/en' else 'en'
                await Chat.objects.acreate(chat_id=50, is_calendar=False, language=language, last_lesson_sent=4,
                                           last_sent=date.today())
                await self.send(command, self.MEMBER, 'private', chat_id=50)
                self.do_send_now.assert_called_once()
                chat = self.do_send_now.call_args.args[0]
                self.assertEqual((chat.is_calendar, chat.last_lesson_sent, chat.language), expected)
                self.assertIsNone(chat.last_sent)
                self.send_message.assert_not_called()
        self.send_today_shortly.assert_not_called()

    async def test_shortcuts_without_reply_notify_when_not_sent(self):
        self.do_send_now.return_value = False
        for command in ['/cal', '/en']:
            with self.subTest(command=command):
                await self.send(command, self.MEMBER, 'private', chat_id=50)
                self.send_message.assert_called_once()

    async def test_same_language_shortcut_does_not_send(self):
        await Chat.objects.acreate(chat_id=50, language='es')
        await self.send('/es', self.MEMBER, 'private', chat_id=50)
        self.do_send_now.assert_not_called()
        self.send_message.assert_called_once()

    async def test_blocked_while_replying_is_not_an_error(self):
        self.send_message.side_effect = Forbidden('Forbidden: bot was blocked by the user')
        with patch('lessons.bot_updates.logger') as logger:
            await self.send('/start', self.MEMBER, 'private', chat_id=50)
        logger.warning.assert_called_once()
        self.assertIn('chat_50', logger.warning.call_args.args[0])
        logger.error.assert_not_called()
        self.assertFalse((await Chat.objects.aget(chat_id=50)).send_lesson)

    async def test_other_errors_while_replying_are_logged_as_errors(self):
        for error in [TimedOut(), ValueError('x')]:
            with self.subTest(error=error):
                self.send_message.side_effect = error
                with patch('lessons.bot_updates.logger') as logger:
                    await self.send('/start', self.MEMBER, 'private', chat_id=50)
                logger.warning.assert_not_called()
                logger.error.assert_called_once()
                self.assertIs(logger.error.call_args.kwargs['exc_info'], error)
