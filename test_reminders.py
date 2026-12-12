import asyncio
import datetime
import os
import sqlite3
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

    async def test_edits_invalidate_both_kinds_of_renewal_button(self):
        self.seed('manual', '2026-03-04')
        for field, value in (
            ('frequency_unit', 'week'),
            ('frequency_value', 2),
            ('renewal_base', 'today'),
            ('renewal_base', None),
            ('renewal_base', 'due_date'),
        ):
            with self.subTest(field=field, value=value):
                before = self.row()
                with bot.get_db_connection() as db:
                    db.execute(f"UPDATE subscriptions SET {field} = ?", (value,))
                self.assertNotEqual(self.row()['renewal_token'], before['renewal_token'])
                for action in ('renewmanual', 'renewfromremind'):
                    query = await self.click(bot.renewal_callback(action, before))
                    query.answer.assert_awaited_once_with(
                        "此续费按钮已失效，请重新打开订阅详情。", show_alert=True)
                    query.edit_message_text.assert_not_awaited()
                self.assertEqual(self.row()['next_due'], '2026-03-04')

        data = bot.renewal_callback('renewfromremind', self.row())
        (await self.click(data)).edit_message_text.assert_awaited_once()
        self.assertEqual(self.row()['next_due'], '2026-03-18')

    async def test_rule_edit_between_read_and_write_rejects_inflight_callback(self):
        self.seed('manual', '2026-03-04')
        data = bot.renewal_callback('renewfromremind', self.row())
        calculate = bot.calculate_renewal_due_date

        def calculate_while_editing(*args):
            with bot.get_db_connection() as db:
                db.execute("UPDATE subscriptions SET frequency_value = 2")
            return calculate(*args)

        with patch.object(bot, 'calculate_renewal_due_date', side_effect=calculate_while_editing):
            query = await self.click(data)
        query.answer.assert_awaited_once_with(
            "此续费按钮已失效，请重新打开订阅详情。", show_alert=True)
        query.edit_message_text.assert_not_awaited()
        self.assertEqual(self.row()['next_due'], '2026-03-04')
        self.assertEqual(self.row()['frequency_value'], 2)

    async def test_unrelated_and_noop_updates_keep_token(self):
        self.seed('manual', '2026-03-04')
        with bot.get_db_connection() as db:
            db.execute("UPDATE subscriptions SET renewal_base = NULL")
        before = self.row()
        with bot.get_db_connection() as db:
            db.execute("""UPDATE subscriptions
                SET notes = 'new note', last_reminded_date = '2026-03-01',
                    next_due = next_due, renewal_type = renewal_type,
                    frequency_unit = frequency_unit, frequency_value = frequency_value,
                    renewal_base = NULL""")
        self.assertEqual(self.row()['renewal_token'], before['renewal_token'])
        query = await self.click(bot.renewal_callback('renewfromremind', before))
        query.edit_message_text.assert_awaited_once()

    def install_legacy_change_trigger(self):
        with bot.get_db_connection() as db:
            db.execute('DROP TRIGGER IF EXISTS renewal_token_change_v2')
            db.execute('DROP TRIGGER IF EXISTS renewal_token_change')
            db.execute("""
                CREATE TRIGGER renewal_token_change
                AFTER UPDATE OF next_due, renewal_type ON subscriptions
                BEGIN
                    UPDATE subscriptions SET renewal_token = hex(randomblob(7)) WHERE id = NEW.id;
                END
            """)

    async def test_migrates_existing_trigger_and_invalidates_pre_upgrade_buttons_once(self):
        self.install_legacy_change_trigger()
        self.seed('manual', '2026-03-04')
        before = self.row()
        with bot.get_db_connection() as db:
            db.execute("UPDATE subscriptions SET frequency_value = 2, notes = 'keep me'")
        self.assertEqual(self.row()['renewal_token'], before['renewal_token'])
        edited = dict(self.row())

        bot.init_db()
        migrated = dict(self.row())
        self.assertNotEqual(migrated.pop('renewal_token'), edited.pop('renewal_token'))
        self.assertEqual(migrated, edited)
        with bot.get_db_connection() as db:
            names = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger'")}
        self.assertNotIn('renewal_token_change', names)
        self.assertIn('renewal_token_change_v2', names)
        refreshed = self.row()
        bot.init_db()
        self.assertEqual(dict(self.row()), dict(refreshed))

        query = await self.click(bot.renewal_callback('renewfromremind', before))
        query.edit_message_text.assert_not_awaited()
        self.assertEqual(self.row()['next_due'], '2026-03-04')
        with bot.get_db_connection() as db:
            db.execute("UPDATE subscriptions SET renewal_base = 'today'")
        self.assertNotEqual(self.row()['renewal_token'], refreshed['renewal_token'])

    async def test_trigger_upgrade_rolls_back_together_with_token_rotation(self):
        self.install_legacy_change_trigger()
        self.seed('manual', '2026-03-04')
        before = dict(self.row())
        with bot.get_db_connection() as db:
            db.execute("""
                CREATE TRIGGER fail_rotation BEFORE UPDATE OF renewal_token ON subscriptions
                BEGIN SELECT RAISE(ABORT, 'simulated upgrade failure'); END
            """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'simulated upgrade failure'):
            bot.init_db()
        self.assertEqual(dict(self.row()), before)
        with bot.get_db_connection() as db:
            names = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger'")}
            self.assertIn('renewal_token_change', names)
            self.assertNotIn('renewal_token_change_v2', names)
            db.execute('DROP TRIGGER fail_rotation')
        bot.init_db()
        self.assertNotEqual(self.row()['renewal_token'], before['renewal_token'])

    async def test_timezone_and_migration(self):
        with patch.object(bot.datetime, 'datetime', wraps=datetime.datetime) as clock:
            clock.now.return_value = clock.strptime('2026-03-02', '%Y-%m-%d')
            self.assertEqual(bot.parse_date('今天'), '2026-03-02')
            clock.now.assert_called_with(bot.REMINDER_TZ)
        self.seed('manual', '2026-03-01')
        with bot.get_db_connection() as db:
            db.execute('DROP TRIGGER renewal_token_insert')
            db.execute('DROP TRIGGER IF EXISTS renewal_token_change_v2')
            db.execute('DROP TRIGGER IF EXISTS renewal_token_change')
            db.execute('ALTER TABLE subscriptions DROP COLUMN renewal_base')
            db.execute('ALTER TABLE subscriptions DROP COLUMN renewal_token')
        bot.init_db()
        token = self.row()['renewal_token']
        self.assertTrue(token)
        bot.init_db()
        self.assertEqual(self.row()['renewal_token'], token)
