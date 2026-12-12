import asyncio
import datetime
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

# SubMind initializes its database on import. Never touch a user's database.
with tempfile.TemporaryDirectory() as work:
    cwd = os.getcwd()
    try:
        os.chdir(work)
        import SubMind as bot
    finally:
        os.chdir(cwd)


class Reminders(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(bot, 'DB_FILE', os.path.join(tmp.name, 'test.db')))
        self.clock = self.enterContext(patch.object(bot, 'reminder_today', return_value=datetime.date(2026, 3, 1)))
        self.ctx = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
        bot.init_db()

    def seed(self, mode, due):
        with bot.get_db_connection() as db:
            db.execute("""INSERT INTO subscriptions
                (user_id, name, renewal_type, renewal_base, next_due, frequency_unit, frequency_value)
                VALUES (42, 'sample', ?, 'due_date', ?, 'month', 1)""", (mode, due))

    def row(self):
        with bot.get_db_connection() as db:
            return db.execute('SELECT * FROM subscriptions').fetchone()

    async def click(self, data, user=42):
        query = SimpleNamespace(data=data, from_user=SimpleNamespace(id=user),
                                answer=AsyncMock(), edit_message_text=AsyncMock())
        await bot.button_callback_handler(SimpleNamespace(callback_query=query), self.ctx)
        query.answer.assert_awaited_once()
        return query

    async def test_catchup_and_continuous(self):
        self.seed('auto', '2025-12-01')
        await asyncio.gather(*(bot.check_and_send_reminders(self.ctx) for _ in range(2)))
        self.assertEqual(self.row()['next_due'], '2026-03-01')
        self.ctx.bot.send_message.assert_awaited_once()
        self.clock.return_value = datetime.date(2026, 3, 2)
        await bot.check_and_send_reminders(self.ctx)
        self.assertEqual(self.row()['next_due'], '2026-04-01')
        self.clock.return_value = datetime.date(2026, 4, 1)
        await bot.check_and_send_reminders(self.ctx)
        self.assertEqual(self.ctx.bot.send_message.await_count, 2)

    async def test_manual_once(self):
        self.seed('manual', '2026-03-04')
        await bot.check_and_send_reminders(self.ctx)
        markup = self.ctx.bot.send_message.await_args.kwargs['reply_markup']
        data = markup.inline_keyboard[0][0].callback_data
        self.assertIn('2026-03-04', data)
        self.assertLessEqual(len(data.encode()), 64)
        await self.click('renewfromremind_1')
        await self.click(data, user=43)
        self.assertEqual(self.row()['next_due'], '2026-03-04')
        (await self.click(data)).edit_message_text.assert_awaited_once()
        (await self.click(data)).edit_message_text.assert_not_awaited()
        self.assertEqual(self.row()['next_due'], '2026-04-04')

    async def test_mode_and_reused_id(self):
        self.seed('manual', '2026-03-01')
        data = bot.renewal_callback('renewmanual', self.row())
        with bot.get_db_connection() as db:
            db.execute("UPDATE subscriptions SET renewal_type='auto'")
        await self.click(data)
        self.assertEqual(self.row()['next_due'], '2026-03-01')
        with bot.get_db_connection() as db:
            db.execute('DELETE FROM subscriptions')
        self.seed('manual', '2026-03-01')
        await self.click(data)
        self.assertEqual(self.row()['next_due'], '2026-03-01')
        with patch.object(bot, 'show_subscription_view', new_callable=AsyncMock) as view:
            await self.click(bot.renewal_callback('renewmanual', self.row()))
            view.assert_awaited_once()
        self.assertEqual(self.row()['next_due'], '2026-04-01')

    async def test_timezone_and_migration(self):
        with patch.object(bot.datetime, 'datetime', wraps=datetime.datetime) as clock:
            clock.now.return_value = clock.strptime('2026-03-02', '%Y-%m-%d')
            self.assertEqual(bot.parse_date('今天'), '2026-03-02')
            clock.now.assert_called_with(bot.REMINDER_TZ)
        self.seed('manual', '2026-03-01')
        with bot.get_db_connection() as db:
            db.execute('DROP TRIGGER renewal_token_insert')
            db.execute('DROP TRIGGER renewal_token_change')
            db.execute('ALTER TABLE subscriptions DROP COLUMN renewal_token')
        bot.init_db()
        token = self.row()['renewal_token']
        self.assertTrue(token)
        bot.init_db()
        self.assertEqual(self.row()['renewal_token'], token)
