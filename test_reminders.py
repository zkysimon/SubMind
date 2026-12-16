import asyncio
import datetime
import os
import re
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
        self.ctx = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()), user_data={})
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

    async def assert_stale_delete(self, data, user=42):
        self.assertIsNotNone(re.fullmatch(bot.BUTTON_PATTERN, data))
        query = await self.click(data, user=user)
        query.answer.assert_awaited_once_with(
            "此删除按钮已失效，请重新打开订阅详情。", show_alert=True)
        query.edit_message_text.assert_not_awaited()

    async def test_delete_buttons_reject_legacy_and_reused_subscription_id(self):
        self.seed('manual', '2026-03-04')
        old = self.row()
        old_delete = bot.subscription_action_callback('delete', old)
        opened = await self.click(old_delete)
        old_confirm = opened.edit_message_text.await_args.kwargs[
            'reply_markup'].inline_keyboard[0][0].callback_data
        self.assertEqual(old_confirm, bot.subscription_action_callback('confirmdelete', old))

        with bot.get_db_connection() as db:
            db.execute("DELETE FROM subscriptions")
        self.seed('manual', '2026-03-04')
        replacement = dict(self.row())
        self.assertEqual(replacement['id'], old['id'])
        for data in (old_delete, old_confirm, f"delete_{old['id']}", f"confirmdelete_{old['id']}"):
            with self.subTest(data=data):
                await self.assert_stale_delete(data)
                self.assertEqual(dict(self.row()), replacement)

    async def test_current_delete_targets_owner_and_only_works_once(self):
        self.seed('manual', '2026-03-04')
        with bot.get_db_connection() as db:
            db.execute("UPDATE subscriptions SET name = '<sample>', cost = 5, currency = 'USD'")
        sub = self.row()
        message = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(effective_user=SimpleNamespace(id=42),
                                 effective_message=message, callback_query=None)
        with patch.object(bot, 'convert_currency', return_value=5):
            await bot.show_subscription_view(update, self.ctx, sub['id'])
        markup = message.reply_text.await_args.kwargs['reply_markup']
        data = next(button.callback_data for row in markup.inline_keyboard
                    for button in row if button.callback_data.startswith('delete_'))
        self.assertIsNotNone(re.fullmatch(bot.BUTTON_PATTERN, data))
        await self.assert_stale_delete(data, user=43)
        opened = await self.click(data)
        edited = opened.edit_message_text.await_args.kwargs
        self.assertIn('&lt;sample&gt;', edited['text'])
        confirm = edited['reply_markup'].inline_keyboard[0][0].callback_data
        self.assertLessEqual(len(confirm.encode()), 64)
        await self.assert_stale_delete(confirm, user=43)
        self.assertEqual(dict(self.row()), dict(sub))
        deleted = await self.click(confirm)
        deleted.answer.assert_awaited_once_with("订阅已删除")
        self.assertIsNone(self.row())
        await self.assert_stale_delete(confirm)

    def settings_update(self, *, data=None, text=None, chat=100, message_id=10, user=42):
        actor = SimpleNamespace(id=user)
        message = SimpleNamespace(message_id=message_id, text=text, reply_text=AsyncMock())
        message.reply_text.return_value = SimpleNamespace(message_id=123)
        if text is not None:
            message.reply_to_message = SimpleNamespace(message_id=123)
        query = (SimpleNamespace(message=message, data=data, from_user=actor, answer=AsyncMock(),
                                 edit_message_text=AsyncMock()) if data is not None else None)
        return SimpleNamespace(callback_query=query, message=message if query is None else None,
                               effective_user=actor, effective_chat=SimpleNamespace(id=chat),
                               effective_message=message)

    def menu_button(self, update, prefix):
        markup = update.callback_query.edit_message_text.await_args.kwargs['reply_markup']
        data = next(btn.callback_data for row in markup.inline_keyboard for btn in row
                    if btn.callback_data.startswith(prefix))
        self.assertLessEqual(len(data.encode()), 64)
        return data

    def replace_settings_target(self):
        old = self.row()
        with bot.get_db_connection() as db:
            db.execute('DELETE FROM subscriptions WHERE id = ?', (old['id'],))
        self.seed('manual', '2026-03-04')
        replacement = self.row()
        self.assertEqual(old['id'], replacement['id'])
        self.assertNotEqual(old['renewal_token'], replacement['renewal_token'])
        return dict(replacement)

    async def open_settings(self, kind, **kw):
        handler = bot.edit_start if kind == 'edit' else bot.remind_settings_start
        update = self.settings_update(data=bot.subscription_action_callback(kind, self.row()), **kw)
        state = bot.EDIT_SELECT_FIELD if kind == 'edit' else bot.REMIND_SELECT_ACTION
        self.assertEqual(await handler(update, self.ctx), state)
        update.callback_query.answer.assert_awaited_once()
        return update

    async def test_legacy_reused_and_wrong_owner_settings_entries_are_rejected(self):
        self.seed('manual', '2026-03-04')
        old = self.row()
        replacement = self.replace_settings_target()
        for kind, handler in (('edit', bot.edit_start), ('remind', bot.remind_settings_start)):
            for data, user in (
                (f"{kind}_{old['id']}", 42),
                (bot.subscription_action_callback(kind, old), 42),
                (bot.subscription_action_callback(kind, replacement), 43),
            ):
                with self.subTest(kind=kind, user=user, data=data):
                    update = self.settings_update(data=data, user=user)
                    self.assertIsNone(await handler(update, self.ctx))
                    update.callback_query.answer.assert_awaited_once_with(bot.SETTINGS_STALE, show_alert=True)
                    update.callback_query.edit_message_text.assert_not_awaited()
        self.assertEqual(dict(self.row()), replacement)

    async def test_open_edit_sessions_cannot_update_replacement_or_add_category(self):
        self.seed('manual', '2026-03-04')
        for field in ('name', 'category', 'renewal_base', 'frequency'):
            with self.subTest(field=field):
                opener = await self.open_settings('edit')
                selected = self.settings_update(data=self.menu_button(opener, f'editfield_{field}_'))
                result = await bot.edit_field_selected(selected, self.ctx)
                self.assertEqual(result, bot.EDIT_FREQ_UNIT if field == 'frequency' else bot.EDIT_GET_NEW_VALUE)
                handler = bot.edit_new_value_received
                if field == 'renewal_base':
                    save = self.settings_update(data=self.menu_button(selected, 'editvalue_today_'))
                elif field == 'frequency':
                    unit = self.settings_update(data=self.menu_button(selected, 'editfreq_week_'))
                    self.assertEqual(await bot.edit_freq_unit_received(unit, self.ctx), bot.EDIT_FREQ_VALUE)
                    handler = bot.edit_freq_value_received
                    save = self.settings_update(text='2')
                else:
                    save = self.settings_update(text='not the replacement')
                replacement = self.replace_settings_target()
                self.assertEqual(await handler(save, self.ctx), bot.ConversationHandler.END)
                if save.callback_query:
                    save.callback_query.answer.assert_awaited_once_with(bot.SETTINGS_STALE, show_alert=True)
                else:
                    save.message.reply_text.assert_awaited_once_with(bot.SETTINGS_STALE)
                self.assertEqual(dict(self.row()), replacement)
        with bot.get_db_connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM categories').fetchone()[0], 0)

    async def test_open_reminder_sessions_cannot_update_replacement(self):
        self.seed('manual', '2026-03-04')
        for action in ('toggle_enabled', 'toggle_due_date', 'ask_days'):
            with self.subTest(action=action):
                opener = await self.open_settings('remind')
                choice = self.settings_update(data=self.menu_button(opener, f'remindaction_{action}_'))
                if action == 'ask_days':
                    self.assertEqual(await bot.remind_action_handler(choice, self.ctx), bot.REMIND_GET_DAYS)
                    save = self.settings_update(text='8')
                    handler = bot.remind_days_received
                else:
                    save, handler = choice, bot.remind_action_handler
                replacement = self.replace_settings_target()
                self.assertEqual(await handler(save, self.ctx), bot.ConversationHandler.END)
                if save.callback_query:
                    save.callback_query.answer.assert_awaited_once_with(bot.SETTINGS_STALE, show_alert=True)
                else:
                    save.message.reply_text.assert_awaited_once_with(bot.SETTINGS_STALE)
                self.assertEqual(dict(self.row()), replacement)

    async def test_current_settings_work_and_inner_buttons_are_bound_to_chat_and_prompt(self):
        self.seed('manual', '2026-03-04')
        editor = await self.open_settings('edit')
        old_choice = self.menu_button(editor, 'editfield_name_')
        # Re-rendering the prompt must rotate its screen nonce.
        editor = await self.open_settings('edit')
        different_chat = self.settings_update(data=self.menu_button(editor, 'editfield_name_'), chat=101)
        different_message = self.settings_update(data=self.menu_button(editor, 'editfield_name_'), message_id=11)
        for update in (self.settings_update(data=old_choice), different_chat, different_message):
            expected = bot.ConversationHandler.END if update is different_chat else None
            self.assertEqual(await bot.edit_field_selected(update, self.ctx), expected)
            update.callback_query.answer.assert_awaited_once_with(bot.SETTINGS_STALE, show_alert=True)

        selected = self.settings_update(data=self.menu_button(editor, 'editfield_category_'))
        self.assertEqual(await bot.edit_field_selected(selected, self.ctx), bot.EDIT_GET_NEW_VALUE)
        with patch.object(bot, 'show_subscription_view', new_callable=AsyncMock):
            self.assertEqual(await bot.edit_new_value_received(self.settings_update(text='new category'), self.ctx),
                             bot.ConversationHandler.END)
        self.assertEqual(self.row()['category'], 'new category')
        with bot.get_db_connection() as db:
            self.assertEqual(db.execute('SELECT name FROM categories').fetchone()[0], 'new category')

        reminder = await self.open_settings('remind')
        toggle = self.settings_update(data=self.menu_button(reminder, 'remindaction_toggle_enabled_'))
        self.assertEqual(await bot.remind_action_handler(toggle, self.ctx), bot.REMIND_SELECT_ACTION)
        self.assertEqual(self.row()['reminders_enabled'], 0)
        days = self.settings_update(data=self.menu_button(toggle, 'remindaction_ask_days_'))
        self.assertEqual(await bot.remind_action_handler(days, self.ctx), bot.REMIND_GET_DAYS)
        with patch.object(bot, 'show_subscription_view', new_callable=AsyncMock):
            self.assertEqual(await bot.remind_days_received(self.settings_update(text='8'), self.ctx),
                             bot.ConversationHandler.END)
        self.assertEqual(self.row()['reminder_days'], 8)

    async def test_settings_state_machine_rejects_stale_navigation_and_keeps_valid_exits(self):
        from telegram import CallbackQuery, Chat, Message, MessageEntity, Update, User

        self.seed('manual', '2026-03-04')
        current = self.replace_settings_target()
        with patch.object(bot, 'TELEGRAM_TOKEN', '123:fake'), patch.object(bot, 'Application') as factory:
            app = factory.builder.return_value.token.return_value.build.return_value
            bot.main()
            handlers = [call.args[0] for call in app.add_handler.call_args_list]

        conv = next(handler for handler in handlers if isinstance(handler, bot.ConversationHandler)
                    and handler.entry_points[0].callback is bot.edit_start)
        actor = User(42, 'test', False)
        chat = Chat(100, 'private')
        now = datetime.datetime.now(datetime.timezone.utc)
        edit = self.enterContext(patch.object(CallbackQuery, 'edit_message_text', new_callable=AsyncMock))
        answer = self.enterContext(patch.object(CallbackQuery, 'answer', new_callable=AsyncMock))
        reply = self.enterContext(patch.object(Message, 'reply_text', new_callable=AsyncMock))
        view = self.enterContext(patch.object(bot, 'show_subscription_view', new_callable=AsyncMock))

        async def dispatch(data=None, text=None, mid=10, reply_to=None):
            entities = [MessageEntity('bot_command', 0, len(text))] if text and text.startswith('/') else None
            msg = Message(mid, now, chat, from_user=actor, text=text, reply_to_message=reply_to, entities=entities)
            msg.set_bot(SimpleNamespace(username='SubMindTestBot'))
            if data:
                query = CallbackQuery('q', actor, 'chat', message=msg, data=data)
                update = Update(1, callback_query=query)
            else:
                update = Update(1, message=msg)
            for handler in handlers:
                check = handler.check_update(update)
                if check is not None and check is not False:
                    await handler.handle_update(update, app, check, self.ctx)
                    return
            self.fail(f"Unrouted update: {data!r}, {text!r}")

        def button(prefix):
            markup = edit.await_args.kwargs['reply_markup']
            options = [b.callback_data for row in markup.inline_keyboard for b in row]
            self.assertTrue(all(len(value.encode()) <= 64 for value in options))
            return next(value for value in options if value.startswith(prefix))

        entry = bot.subscription_action_callback('edit', current)
        await dispatch(entry)
        initial_back = button('settingsback_')
        initial_field = button('editfield_name_')
        await dispatch(initial_back)
        view.assert_awaited_once()
        self.assertFalse(self.ctx.user_data)
        await dispatch(initial_back)
        answer.assert_awaited_with(bot.SETTINGS_STALE, show_alert=True)
        self.assertEqual(view.await_count, 1)

        await dispatch(entry)
        valid = button('editfield_name_')
        for data, mid in ((initial_field, 10), (initial_back, 10), ('view_1', 10),
                          ('list_all_subs', 10), (button('settingsback_'), 9)):
            await dispatch(data, mid=mid)
            answer.assert_awaited_with(bot.SETTINGS_STALE, show_alert=True)
        # Still-valid entry buttons cannot silently replace a live edit.
        await dispatch(entry, mid=9)
        self.assertIn('/cancel', answer.await_args.args[0])
        await dispatch('view_1', mid=9)
        self.assertEqual(view.await_count, 2)

        old_screen_back = button('settingsback_')
        reply.return_value = Message(100, now, chat)
        await dispatch(valid)
        await dispatch(old_screen_back)
        answer.assert_awaited_with(bot.SETTINGS_STALE, show_alert=True)
        await dispatch(text='ignored', reply_to=Message(9, now, chat))
        self.assertIn('/cancel', reply.await_args.args[0])
        self.assertEqual(self.row()['name'], 'sample')
        await dispatch(text='renamed', reply_to=Message(100, now, chat))
        self.assertEqual(self.row()['name'], 'renamed')
        self.assertFalse(self.ctx.user_data)

        # The same menu ID now targets a different field. A reply to the
        # old field, to the menu itself or to nothing must not be consumed.
        await dispatch(entry)
        choice = button('editfield_category_')
        reply.side_effect = bot.TelegramError('offline')
        with self.assertRaises(bot.TelegramError):
            await dispatch(choice)
        reply.side_effect = None
        reply.return_value = Message(101, now, chat)
        await dispatch(choice)
        self.assertIsInstance(reply.await_args.kwargs['reply_markup'], bot.ForceReply)
        for target in (None, 10, 100):
            await dispatch(text='wrong', reply_to=Message(target, now, chat) if target else None)
            self.assertNotEqual(self.row()['category'], 'wrong')
        await dispatch(text='/empty', reply_to=Message(101, now, chat))
        await dispatch(text='correct', reply_to=Message(101, now, chat))
        self.assertEqual(self.row()['category'], 'correct')

        await dispatch(entry)
        await dispatch(button('editfield_frequency_'))
        reply.return_value = Message(102, now, chat)
        await dispatch(button('editfreq_week_'))
        await dispatch(text='7', reply_to=Message(101, now, chat))
        self.assertEqual(self.row()['frequency_value'], 1)
        await dispatch(text='0', reply_to=Message(102, now, chat))
        await dispatch(text='3', reply_to=Message(102, now, chat))
        self.assertEqual(self.row()['frequency_value'], 3)

        with bot.get_db_connection() as db:
            db.execute("UPDATE subscriptions SET notes = 'retain'")
        await dispatch(bot.subscription_action_callback('edit', self.row()))
        reply.return_value = Message(104, now, chat)
        await dispatch(button('editfield_notes_'))
        await dispatch(text='/empty', reply_to=Message(102, now, chat))
        self.assertEqual(self.row()['notes'], 'retain')
        await dispatch(text='/empty', reply_to=Message(104, now, chat))
        self.assertIsNone(self.row()['notes'])

        another = self.replace_settings_target()
        await dispatch(bot.subscription_action_callback('remind', another))
        reply.return_value = Message(103, now, chat)
        await dispatch(button('remindaction_ask_days_'))
        await dispatch(text='7', reply_to=Message(102, now, chat))
        self.assertEqual(dict(self.row()), another)
        await dispatch(text='5', reply_to=Message(103, now, chat))
        self.assertEqual(self.row()['reminder_days'], 5)
        self.assertFalse(self.ctx.user_data)

        await dispatch(bot.subscription_action_callback('remind', self.row()))
        old_reminder_back = button('settingsback_')
        toggle = button('remindaction_toggle_enabled_')
        await dispatch(toggle, mid=9)
        answer.assert_awaited_with(bot.SETTINGS_STALE, show_alert=True)
        self.assertEqual(self.row()['reminders_enabled'], 1)
        await dispatch(toggle)
        self.assertEqual(self.row()['reminders_enabled'], 0)
        await dispatch(toggle)
        await dispatch(old_reminder_back)
        answer.assert_awaited_with(bot.SETTINGS_STALE, show_alert=True)
        self.assertEqual(self.row()['reminders_enabled'], 0)
        await dispatch(button('remindaction_ask_days_'))
        await dispatch(button('settingsback_'))
        self.assertFalse(self.ctx.user_data)

        await dispatch(bot.subscription_action_callback('edit', self.row()))
        await dispatch(text='/cancel')
        reply.assert_awaited_with('操作已取消。')
        self.assertFalse(self.ctx.user_data)

        await dispatch(bot.subscription_action_callback('remind', self.row()))
        toggle = button('remindaction_toggle_enabled_')
        replacement = self.replace_settings_target()
        await dispatch(toggle)
        self.assertFalse(self.ctx.user_data)
        self.assertEqual(dict(self.row()), replacement)
        await dispatch(toggle)
        answer.assert_awaited_with(bot.SETTINGS_STALE, show_alert=True)

    async def test_failed_prompt_does_not_leave_orphaned_session(self):
        self.seed('manual', '2026-03-04')
        for kind, handler in (('edit', bot.edit_start), ('remind', bot.remind_settings_start)):
            update = self.settings_update(data=bot.subscription_action_callback(kind, self.row()))
            update.callback_query.edit_message_text.side_effect = bot.TelegramError('mock failed edit')
            with self.assertRaises(bot.TelegramError):
                await handler(update, self.ctx)
            self.assertFalse(self.ctx.user_data)

    async def test_current_back_never_opens_a_recycled_subscription(self):
        self.seed('manual', '2026-03-04')
        editor = await self.open_settings('edit')
        back = self.settings_update(data=self.menu_button(editor, 'settingsback_'))
        replacement = self.replace_settings_target()
        with patch.object(bot, 'convert_currency') as convert:
            self.assertEqual(await bot.settings_back(back, self.ctx), bot.ConversationHandler.END)
            convert.assert_not_called()
        back.callback_query.edit_message_text.assert_not_awaited()
        back.effective_message.reply_text.assert_awaited_once_with("错误：找不到该订阅。")
        self.assertFalse(self.ctx.user_data)
        self.assertEqual(dict(self.row()), replacement)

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
