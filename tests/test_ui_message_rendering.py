import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import main


class PersistentUiMessageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_db_path = main.DB_PATH
        self.original_bot = getattr(main, "bot", None)
        main.DB_PATH = str(Path(self.temp_dir.name) / "media.sqlite3")
        await main.init_db()

        self.send_rich_message = AsyncMock(
            return_value=SimpleNamespace(message_id=321)
        )
        self.edit_message_text = AsyncMock(return_value=True)
        main.bot = SimpleNamespace(
            send_rich_message=self.send_rich_message,
            edit_message_text=self.edit_message_text,
        )

    async def asyncTearDown(self):
        main.DB_PATH = self.original_db_path
        if self.original_bot is None:
            delattr(main, "bot")
        else:
            main.bot = self.original_bot
        self.temp_dir.cleanup()

    async def test_first_screen_is_created_once_and_next_screen_edits_it(self):
        await main.send_rich_chat(12345, "<h2>Главное меню</h2>")
        await main.send_rich_chat(12345, "<h2>Аккаунты</h2>")

        self.send_rich_message.assert_awaited_once()
        self.edit_message_text.assert_awaited_once()
        edit_args = self.edit_message_text.await_args.kwargs
        self.assertEqual(edit_args["chat_id"], 12345)
        self.assertEqual(edit_args["message_id"], 321)

    async def test_concurrent_first_renders_still_create_only_one_message(self):
        import asyncio

        await asyncio.gather(
            main.send_rich_chat(54321, "<h2>Первый экран</h2>"),
            main.send_rich_chat(54321, "<h2>Второй экран</h2>"),
            main.send_rich_chat(54321, "<h2>Третий экран</h2>"),
        )

        self.send_rich_message.assert_awaited_once()
        self.assertEqual(self.edit_message_text.await_count, 2)

    async def test_callback_message_is_adopted_and_edited_without_sending(self):
        await main.remember_ui_message(12345, 654)

        await main.send_rich_chat(12345, "<h2>Раздел</h2>")

        self.send_rich_message.assert_not_awaited()
        self.edit_message_text.assert_awaited_once()
        self.assertEqual(self.edit_message_text.await_args.kwargs["message_id"], 654)

    async def test_bot_handlers_do_not_reply_with_new_messages_or_delete_screens(self):
        import inspect

        source = inspect.getsource(main)
        self.assertNotIn("await message.answer(", source)
        self.assertNotIn("await callback.message.delete()", source)
        self.assertEqual(source.count("bot.send_rich_message("), 1)


if __name__ == "__main__":
    unittest.main()
