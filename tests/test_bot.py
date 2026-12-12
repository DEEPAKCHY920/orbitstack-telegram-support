import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from telegram import (
    CallbackQuery,
    Chat,
    Message,
    MessageEntity,
    PhotoSize,
    Update,
    User,
)
from telegram.constants import MessageEntityType
from telegram.ext import Application, ConversationHandler

import bot
import database
import notifications


class FakeBotHarness:
    """Drives a real PTB Application with mocked Telegram API calls and isolated SQLite DB."""

    def __init__(self, db_path: str, admin_ids=None):
        self.db_path = db_path
        self.sent_messages: list[dict] = []
        self.sent_photos: list[dict] = []
        self.sent_documents: list[dict] = []
        self.callback_answers: list[dict] = []
        self.edited_markups: list[dict] = []
        self.sent_emails: list[dict] = []
        self._msg_id = 100

        self.app: Application = Application.builder().token("123456:TESTTOKEN").build()
        self.bot_user = User(
            id=999999,
            first_name="ORBITSTACK Support",
            is_bot=True,
            username="OrbitstackSupportBot",
        )
        bot_cls = type(self.app.bot)
        self._bot_patches = [
            patch.object(bot_cls, "get_me", AsyncMock(return_value=self.bot_user)),
            patch.object(bot_cls, "send_message", AsyncMock(side_effect=self._record_send_message)),
            patch.object(bot_cls, "send_photo", AsyncMock(side_effect=self._record_send_photo)),
            patch.object(bot_cls, "send_document", AsyncMock(side_effect=self._record_send_document)),
            patch.object(bot_cls, "answer_callback_query", AsyncMock(side_effect=self._record_cb_answer)),
            patch.object(bot_cls, "edit_message_reply_markup", AsyncMock(side_effect=self._record_edit_markup)),
        ]
        for p in self._bot_patches:
            p.start()
        self.app.bot._unfreeze()
        self.app.bot._bot_user = self.bot_user
        self.app._initialized = True

        self.conversation: ConversationHandler = bot.register_handlers(self.app)
        self.admin_ids = set(admin_ids if admin_ids is not None else [9001])

    def close(self):
        for p in reversed(self._bot_patches):
            p.stop()

    def _next_msg_id(self) -> int:
        self._msg_id += 1
        return self._msg_id

    async def _record_send_message(self, chat_id, text, **kwargs):
        msg_id = self._next_msg_id()
        record = {"chat_id": chat_id, "text": text, "message_id": msg_id, **kwargs}
        self.sent_messages.append(record)
        msg = Message(
            message_id=msg_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=chat_id, type="private"),
            from_user=self.bot_user,
            text=text,
        )
        msg.set_bot(self.app.bot)
        return msg

    async def _record_send_photo(self, chat_id, photo, **kwargs):
        msg_id = self._next_msg_id()
        record = {"chat_id": chat_id, "photo": photo, "message_id": msg_id, **kwargs}
        self.sent_photos.append(record)
        msg = Message(
            message_id=msg_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=chat_id, type="private"),
            from_user=self.bot_user,
            caption=kwargs.get("caption"),
        )
        msg.set_bot(self.app.bot)
        return msg

    async def _record_send_document(self, chat_id, document, **kwargs):
        msg_id = self._next_msg_id()
        record = {"chat_id": chat_id, "document": document, "message_id": msg_id, **kwargs}
        self.sent_documents.append(record)
        msg = Message(
            message_id=msg_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=chat_id, type="private"),
            from_user=self.bot_user,
            caption=kwargs.get("caption"),
        )
        msg.set_bot(self.app.bot)
        return msg

    async def _record_cb_answer(self, callback_query_id, **kwargs):
        self.callback_answers.append({"callback_query_id": callback_query_id, **kwargs})
        return True

    async def _record_edit_markup(self, **kwargs):
        self.edited_markups.append(kwargs)
        return True

    def last_reply_for(self, chat_id: int) -> dict:
        msgs = [m for m in self.sent_messages if m["chat_id"] == chat_id]
        assert msgs, f"No messages sent to chat {chat_id}"
        return msgs[-1]

    def replies_for(self, chat_id: int) -> list[dict]:
        return [m for m in self.sent_messages if m["chat_id"] == chat_id]

    async def send_text(
        self,
        text: str,
        *,
        user_id: int = 1001,
        chat_id: int = 1001,
        username: str = "testuser",
        first_name: str = "Test",
    ):
        user = User(id=user_id, first_name=first_name, is_bot=False, username=username)
        chat = Chat(id=chat_id, type="private")
        entities = ()
        if text.startswith("/"):
            cmd_len = len(text.split()[0])
            entities = (MessageEntity(type=MessageEntityType.BOT_COMMAND, offset=0, length=cmd_len),)
        msg = Message(
            message_id=self._next_msg_id(),
            date=datetime.now(timezone.utc),
            chat=chat,
            from_user=user,
            text=text,
            entities=entities,
        )
        msg.set_bot(self.app.bot)
        update = Update(update_id=self._next_msg_id(), message=msg)
        await self.app.process_update(update)

    async def send_photo(
        self,
        file_id: str,
        *,
        user_id: int = 1001,
        chat_id: int = 1001,
        username: str = "testuser",
        first_name: str = "Test",
    ):
        user = User(id=user_id, first_name=first_name, is_bot=False, username=username)
        chat = Chat(id=chat_id, type="private")
        photo = PhotoSize(
            file_id=file_id,
            file_unique_id=f"uniq_{file_id}",
            width=800,
            height=600,
            file_size=12345,
        )
        msg = Message(
            message_id=self._next_msg_id(),
            date=datetime.now(timezone.utc),
            chat=chat,
            from_user=user,
            photo=[photo],
        )
        msg.set_bot(self.app.bot)
        update = Update(update_id=self._next_msg_id(), message=msg)
        await self.app.process_update(update)

    async def send_sticker(self, *, user_id: int = 1001, chat_id: int = 1001):
        user = User(id=user_id, first_name="Test", is_bot=False, username="testuser")
        chat = Chat(id=chat_id, type="private")
        # Empty message with no text/photo triggers ~filters.COMMAND fallback
        msg = Message(
            message_id=self._next_msg_id(),
            date=datetime.now(timezone.utc),
            chat=chat,
            from_user=user,
        )
        msg.set_bot(self.app.bot)
        update = Update(update_id=self._next_msg_id(), message=msg)
        await self.app.process_update(update)

    async def click_callback(
        self,
        data: str,
        *,
        user_id: int = 1001,
        chat_id: int = 1001,
        username: str = "testuser",
    ):
        user = User(id=user_id, first_name="Test", is_bot=False, username=username)
        chat = Chat(id=chat_id, type="private")
        prompt_msg = Message(
            message_id=self._next_msg_id(),
            date=datetime.now(timezone.utc),
            chat=chat,
            from_user=self.bot_user,
            text="Prompt",
        )
        prompt_msg.set_bot(self.app.bot)
        cb = CallbackQuery(
            id=f"cb_{self._next_msg_id()}",
            from_user=user,
            chat_instance=str(chat_id),
            message=prompt_msg,
            data=data,
        )
        cb.set_bot(self.app.bot)
        update = Update(update_id=self._next_msg_id(), callback_query=cb)
        await self.app.process_update(update)


class OrbitstackSupportBotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "test_support.db")
        database.init_db(self.db_path)

        self.patches = [
            patch.object(bot, "DATABASE_PATH", self.db_path),
            patch.object(bot, "ADMIN_IDS", {9001}),
            patch.object(bot, "ADMIN_EMAIL", "deepakchoudhary@orbitstack.in"),
            patch.object(bot, "SMTP_HOST", "smtppro.zoho.com"),
            patch.object(bot, "SMTP_PORT", 587),
            patch.object(bot, "SMTP_USER", "orbitstack@jsrevtech.in"),
            patch.object(bot, "SMTP_PASSWORD", "test-secret"),
            patch.object(bot, "SMTP_FROM", "orbitstack@jsrevtech.in"),
            patch.object(bot, "WEBSITE_URL", "https://tools.orbitstack.in"),
        ]
        for p in self.patches:
            p.start()

        self.harness = FakeBotHarness(self.db_path, admin_ids=[9001])

    def tearDown(self):
        self.harness.close()
        for p in reversed(self.patches):
            p.stop()
        self.tmpdir.cleanup()

    async def test_1_contact_support_flow(self):
        with patch.object(notifications, "send_email_sync", return_value=True) as mock_email:
            await self.harness.send_text("/start", user_id=101, chat_id=101)
            self.assertIn("Welcome to ORBITSTACK Support", self.harness.last_reply_for(101)["text"])

            await self.harness.send_text(bot.BTN_CONTACT, user_id=101, chat_id=101)
            self.assertIn("What name should our support team use?", self.harness.last_reply_for(101)["text"])

            # Critical regression check: entering name must transition to EMAIL, NOT main menu fallback
            await self.harness.send_text("Alice Johnson", user_id=101, chat_id=101)
            reply = self.harness.last_reply_for(101)["text"]
            self.assertIn("email address", reply.lower())
            self.assertNotIn("Please choose one of the menu buttons", reply)

            await self.harness.send_text("alice@example.com", user_id=101, chat_id=101)
            self.assertIn("message", self.harness.last_reply_for(101)["text"].lower())

            await self.harness.send_text("Need help with billing invoice.", user_id=101, chat_id=101)
            final = self.harness.last_reply_for(101)["text"]
            self.assertIn("Ticket ID:</b> #1", final)
            mock_email.assert_called_once()

        row = database.get_ticket(self.db_path, 1)
        self.assertIsNotNone(row)
        self.assertEqual(row["category"], "contact")
        self.assertEqual(row["full_name"], "Alice Johnson")
        self.assertEqual(row["email"], "alice@example.com")
        self.assertEqual(row["details"], "Need help with billing invoice.")

    async def test_2_report_bug_flow_with_screenshot(self):
        with patch.object(notifications, "send_email_sync", return_value=True):
            await self.harness.send_text("/start", user_id=102, chat_id=102)
            await self.harness.send_text(bot.BTN_BUG, user_id=102, chat_id=102)
            await self.harness.send_text("Bob Smith", user_id=102, chat_id=102)
            await self.harness.send_text("skip", user_id=102, chat_id=102)
            self.assertIn("tool or page", self.harness.last_reply_for(102)["text"].lower())

            await self.harness.send_text("JSON Formatter", user_id=102, chat_id=102)
            self.assertIn("what happened", self.harness.last_reply_for(102)["text"].lower())

            await self.harness.send_text("Clicking Format freezes the tab.", user_id=102, chat_id=102)
            self.assertIn("expect", self.harness.last_reply_for(102)["text"].lower())

            await self.harness.send_text("Expected formatted JSON; actual blank page.", user_id=102, chat_id=102)
            self.assertIn("screenshot", self.harness.last_reply_for(102)["text"].lower())

            await self.harness.send_photo("FILE_ID_BUG_123", user_id=102, chat_id=102)
            self.assertIn("Ticket ID:</b> #1", self.harness.last_reply_for(102)["text"])

        row = database.get_ticket(self.db_path, 1)
        self.assertEqual(row["category"], "bug")
        self.assertEqual(row["tool_name"], "JSON Formatter")
        self.assertEqual(row["screenshot_file_id"], "FILE_ID_BUG_123")
        self.assertIn("Expected vs. Actual", row["details"])

        # Admin received screenshot photo with ticket ID
        admin_photos = [p for p in self.harness.sent_photos if p["chat_id"] == 9001]
        self.assertEqual(len(admin_photos), 1)
        self.assertEqual(admin_photos[0]["photo"], "FILE_ID_BUG_123")
        self.assertIn("#1", admin_photos[0]["caption"])

    async def test_3_suggest_new_tool_flow(self):
        with patch.object(notifications, "send_email_sync", return_value=True):
            await self.harness.send_text("/start", user_id=103, chat_id=103)
            await self.harness.send_text(bot.BTN_SUGGEST, user_id=103, chat_id=103)
            await self.harness.send_text("Carol", user_id=103, chat_id=103)
            await self.harness.send_text("carol@example.com", user_id=103, chat_id=103)
            self.assertIn("proposed tool name", self.harness.last_reply_for(103)["text"].lower())

            await self.harness.send_text("Regex Tester Pro", user_id=103, chat_id=103)
            self.assertIn("what should this new tool do", self.harness.last_reply_for(103)["text"].lower())

            await self.harness.send_text("Test Python and JS regexes live.", user_id=103, chat_id=103)
            self.assertIn("Ticket ID:</b> #1", self.harness.last_reply_for(103)["text"])

        row = database.get_ticket(self.db_path, 1)
        self.assertEqual(row["category"], "suggestion")
        self.assertEqual(row["tool_name"], "Regex Tester Pro")

    async def test_4_technical_assistance_flow(self):
        with patch.object(notifications, "send_email_sync", return_value=True):
            await self.harness.send_text("/start", user_id=104, chat_id=104)
            await self.harness.send_text(bot.BTN_TECHNICAL, user_id=104, chat_id=104)
            await self.harness.send_text("Dave", user_id=104, chat_id=104)
            await self.harness.send_text("dave@example.com", user_id=104, chat_id=104)
            await self.harness.send_text("API Client", user_id=104, chat_id=104)
            await self.harness.send_text("Getting CORS 403 error on POST.", user_id=104, chat_id=104)
            self.assertIn("Ticket ID:</b> #1", self.harness.last_reply_for(104)["text"])

        row = database.get_ticket(self.db_path, 1)
        self.assertEqual(row["category"], "technical")
        self.assertEqual(row["tool_name"], "API Client")

    async def test_5_customer_support_flow(self):
        with patch.object(notifications, "send_email_sync", return_value=True):
            await self.harness.send_text("/start", user_id=105, chat_id=105)
            await self.harness.send_text(bot.BTN_CUSTOMER, user_id=105, chat_id=105)
            await self.harness.send_text("Eve Miller", user_id=105, chat_id=105)
            await self.harness.send_text("eve@example.com", user_id=105, chat_id=105)
            await self.harness.send_text("How do I export my saved presets?", user_id=105, chat_id=105)
            self.assertIn("Ticket ID:</b> #1", self.harness.last_reply_for(105)["text"])

        row = database.get_ticket(self.db_path, 1)
        self.assertEqual(row["category"], "customer")

    async def test_6_open_orbitstack_tools_does_not_start_conversation(self):
        await self.harness.send_text("/start", user_id=106, chat_id=106)
        await self.harness.send_text(bot.BTN_WEBSITE, user_id=106, chat_id=106)
        reply = self.harness.last_reply_for(106)
        self.assertIn("Open the ORBITSTACK Tools website", reply["text"])
        markup = reply["reply_markup"]
        self.assertEqual(markup.inline_keyboard[0][0].url, "https://tools.orbitstack.in/")
        self.assertNotIn((106, 106), self.harness.conversation._conversations)

    async def test_7_cancel_during_conversation_returns_to_menu(self):
        await self.harness.send_text("/start", user_id=107, chat_id=107)
        await self.harness.send_text(bot.BTN_CONTACT, user_id=107, chat_id=107)
        await self.harness.send_text("Frank", user_id=107, chat_id=107)
        self.assertIn((107, 107), self.harness.conversation._conversations)

        # Cancel via inline Cancel button
        await self.harness.click_callback("nav:cancel", user_id=107, chat_id=107)
        self.assertIn("Request cancelled", self.harness.last_reply_for(107)["text"])
        self.assertNotIn((107, 107), self.harness.conversation._conversations)
        self.assertEqual(database.get_stats(self.db_path)["total"], 0)

        # Also verify /cancel and /start clear active conversations cleanly
        await self.harness.send_text(bot.BTN_CONTACT, user_id=107, chat_id=107)
        await self.harness.send_text("/start", user_id=107, chat_id=107)
        self.assertNotIn((107, 107), self.harness.conversation._conversations)
        self.assertIn("Welcome to ORBITSTACK Support", self.harness.last_reply_for(107)["text"])

    async def test_8_concurrent_users_remain_isolated(self):
        with patch.object(notifications, "send_email_sync", return_value=True):
            # User A starts Bug Report; User B starts Contact Support interleaved
            await self.harness.send_text(bot.BTN_BUG, user_id=201, chat_id=201, username="userA")
            await self.harness.send_text(bot.BTN_CONTACT, user_id=202, chat_id=202, username="userB")

            await self.harness.send_text("User Alpha", user_id=201, chat_id=201, username="userA")
            await self.harness.send_text("User Beta", user_id=202, chat_id=202, username="userB")

            await self.harness.send_text("alpha@test.com", user_id=201, chat_id=201, username="userA")
            await self.harness.send_text("beta@test.com", user_id=202, chat_id=202, username="userB")

            await self.harness.send_text("PDF Merger", user_id=201, chat_id=201, username="userA")
            await self.harness.send_text("General inquiry from Beta.", user_id=202, chat_id=202, username="userB")

            # User B ticket #1 created while User A still in DETAILS
            self.assertIn("Ticket ID:</b> #1", self.harness.last_reply_for(202)["text"])

            await self.harness.send_text("Upload stalls at 50%.", user_id=201, chat_id=201, username="userA")
            await self.harness.send_text("Should complete in 2s.", user_id=201, chat_id=201, username="userA")
            await self.harness.click_callback("nav:skip:SCREENSHOT", user_id=201, chat_id=201, username="userA")
            self.assertIn("Ticket ID:</b> #2", self.harness.last_reply_for(201)["text"])

        t1 = database.get_ticket(self.db_path, 1)
        t2 = database.get_ticket(self.db_path, 2)
        self.assertEqual(t1["full_name"], "User Beta")
        self.assertEqual(t1["category"], "contact")
        self.assertEqual(t1["tool_name"], "")
        self.assertEqual(t2["full_name"], "User Alpha")
        self.assertEqual(t2["category"], "bug")
        self.assertEqual(t2["tool_name"], "PDF Merger")

    async def test_9_admin_telegram_and_smtp_notifications(self):
        with patch("notifications.smtplib.SMTP") as mock_smtp:
            smtp_instance = MagicMock()
            mock_smtp.return_value.__enter__.return_value = smtp_instance

            await self.harness.send_text(bot.BTN_CONTACT, user_id=301, chat_id=301, username="notifyuser")
            await self.harness.send_text("Grace", user_id=301, chat_id=301, username="notifyuser")
            await self.harness.send_text("grace@example.com", user_id=301, chat_id=301, username="notifyuser")
            await self.harness.send_text("Please check my account.", user_id=301, chat_id=301, username="notifyuser")

            # Verify Telegram notification fields
            admin_msgs = self.harness.replies_for(9001)
            self.assertEqual(len(admin_msgs), 1)
            text = admin_msgs[0]["text"]
            for expected in [
                "NEW ORBITSTACK SUPPORT REQUEST",
                "Ticket ID:</b> #1",
                "Category:</b> Contact Support",
                "Customer Name:</b> Grace",
                "Email:</b> grace@example.com",
                "Telegram Username:</b> @notifyuser",
                "Telegram User ID:</b> <code>301</code>",
                "Affected Tool:</b> Not specified",
                "Description:",
                "Submission Time:",
                "Status:</b> OPEN",
            ]:
                self.assertIn(expected, text)

            # Verify SMTP STARTTLS on port 587
            mock_smtp.assert_called_once_with("smtppro.zoho.com", 587, timeout=20)
            smtp_instance.starttls.assert_called_once()
            smtp_instance.login.assert_called_once_with("orbitstack@jsrevtech.in", "test-secret")
            smtp_instance.send_message.assert_called_once()

    async def test_10_admin_reply_and_commands_and_auth(self):
        with patch.object(notifications, "send_email_sync", return_value=True):
            await self.harness.send_text(bot.BTN_CONTACT, user_id=401, chat_id=401, username="cust401")
            await self.harness.send_text("Henry", user_id=401, chat_id=401, username="cust401")
            await self.harness.send_text("skip", user_id=401, chat_id=401, username="cust401")
            await self.harness.send_text("Hello team!", user_id=401, chat_id=401, username="cust401")

        # Non-admin rejected
        await self.harness.send_text("/stats", user_id=401, chat_id=401)
        self.assertIn("admins only", self.harness.last_reply_for(401)["text"].lower())

        # Admin replies to ticket #1
        await self.harness.send_text("/reply 1 Hi Henry, we fixed it!", user_id=9001, chat_id=9001)
        self.assertIn("Reply sent for ticket #1", self.harness.last_reply_for(9001)["text"])
        self.assertIn("Hi Henry, we fixed it!", self.harness.last_reply_for(401)["text"])
        self.assertEqual(database.get_ticket(self.db_path, 1)["admin_reply"], "Hi Henry, we fixed it!")

        # Admin /close, /stats, /requests, /ticket, /reopen
        await self.harness.send_text("/close 1", user_id=9001, chat_id=9001)
        self.assertEqual(database.get_ticket(self.db_path, 1)["status"], "closed")
        await self.harness.send_text("/stats", user_id=9001, chat_id=9001)
        self.assertIn("Closed: 1", self.harness.last_reply_for(9001)["text"])
        await self.harness.send_text("/reopen 1", user_id=9001, chat_id=9001)
        self.assertEqual(database.get_ticket(self.db_path, 1)["status"], "open")
        await self.harness.send_text("/requests", user_id=9001, chat_id=9001)
        self.assertIn("#1", self.harness.last_reply_for(9001)["text"])
        await self.harness.send_text("/ticket 1", user_id=9001, chat_id=9001)
        self.assertIn("Henry", self.harness.last_reply_for(9001)["text"])

    async def test_navigation_back_unexpected_media_category_switch_and_smtp_resilience(self):
        # Back button + unexpected media + category switch + SMTP failure resilience
        await self.harness.send_text(bot.BTN_CONTACT, user_id=501, chat_id=501)
        # Unexpected media in NAME state
        await self.harness.send_sticker(user_id=501, chat_id=501)
        self.assertIn("name as text", self.harness.last_reply_for(501)["text"].lower())

        # Clicking Open ORBITSTACK Tools mid-conversation keeps conversation alive
        await self.harness.send_text(bot.BTN_WEBSITE, user_id=501, chat_id=501)
        self.assertIn((501, 501), self.harness.conversation._conversations)

        await self.harness.send_text("Ivan", user_id=501, chat_id=501)
        # Back from EMAIL to NAME
        await self.harness.click_callback("nav:back:EMAIL", user_id=501, chat_id=501)
        self.assertIn("What name", self.harness.last_reply_for(501)["text"])

        # Switch category mid-conversation -> must not mix data
        await self.harness.send_text(bot.BTN_SUGGEST, user_id=501, chat_id=501)
        await self.harness.send_text("Ivan Updated", user_id=501, chat_id=501)
        await self.harness.send_text("skip", user_id=501, chat_id=501)
        await self.harness.send_text("CSV Viewer", user_id=501, chat_id=501)

        # Simulate SMTP failure: ticket must STILL be saved!
        with patch("notifications.smtplib.SMTP", side_effect=OSError("SMTP down")):
            await self.harness.send_text("Fast browser CSV preview.", user_id=501, chat_id=501)
            self.assertIn("Ticket ID:</b> #1", self.harness.last_reply_for(501)["text"])

        row = database.get_ticket(self.db_path, 1)
        self.assertEqual(row["category"], "suggestion")
        self.assertEqual(row["full_name"], "Ivan Updated")
        self.assertEqual(row["tool_name"], "CSV Viewer")

    def test_existing_sqlite_records_preserved_and_duplicates_prevented(self):
        legacy_db = os.path.join(self.tmpdir.name, "legacy.db")
        with closing(sqlite3.connect(legacy_db)) as con:
            with con:
                con.execute(
                    """
                    CREATE TABLE tickets (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        created_at TEXT NOT NULL,
                        telegram_id INTEGER NOT NULL,
                        username TEXT,
                        full_name TEXT NOT NULL,
                        email TEXT,
                        category TEXT NOT NULL,
                        tool_name TEXT,
                        details TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'open',
                        admin_reply TEXT
                    )
                    """
                )
                con.execute(
                    "INSERT INTO tickets (created_at, telegram_id, username, full_name, email, category, tool_name, details) "
                    "VALUES ('2026-01-01T00:00:00+00:00', 777, 'legacy', 'Legacy User', '', 'contact', '', 'Old ticket')"
                )

        database.init_db(legacy_db)
        old = database.get_ticket(legacy_db, 1)
        self.assertIsNotNone(old)
        self.assertEqual(old["full_name"], "Legacy User")

        tid1, created1, _ = database.create_ticket(
            legacy_db,
            telegram_id=888,
            username="dup",
            full_name="Dup User",
            email="",
            category="contact",
            tool_name="",
            details="Same payload",
            request_token="tok-1",
        )
        tid2, created2, _ = database.create_ticket(
            legacy_db,
            telegram_id=888,
            username="dup",
            full_name="Dup User",
            email="",
            category="contact",
            tool_name="",
            details="Same payload",
            request_token="tok-1",
        )
        tid3, created3, _ = database.create_ticket(
            legacy_db,
            telegram_id=888,
            username="dup",
            full_name="Dup User",
            email="",
            category="contact",
            tool_name="",
            details="Same payload",
            request_token="tok-2",
        )
        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertFalse(created3)
        self.assertEqual(tid1, tid2)
        self.assertEqual(tid1, tid3)


if __name__ == "__main__":
    unittest.main()
