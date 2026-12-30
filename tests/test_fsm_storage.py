import tempfile
import unittest
from pathlib import Path

from aiogram.fsm.storage.base import StorageKey

from storage import SQLiteStorage


class SQLiteStorageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = str(Path(self.temp_dir.name) / "fsm.sqlite3")
        self.key = StorageKey(bot_id=100, chat_id=200, user_id=300)

    async def asyncTearDown(self):
        self.temp_dir.cleanup()

    async def test_state_and_data_survive_storage_recreation(self):
        first = SQLiteStorage(self.database)
        await first.setup()
        await first.set_state(self.key, "UserFlow.video_proof")
        await first.set_data(self.key, {"account_id": 7, "video_url": "https://example.com/v"})
        await first.close()
        second = SQLiteStorage(self.database)
        await second.setup()
        self.assertEqual(await second.get_state(self.key), "UserFlow.video_proof")
        self.assertEqual(await second.get_data(self.key), {
            "account_id": 7, "video_url": "https://example.com/v"
        })
        await second.close()

    async def test_state_and_data_updates_do_not_overwrite_each_other(self):
        storage = SQLiteStorage(self.database)
        await storage.setup()
        await storage.set_data(self.key, {"submission_id": 42})
        await storage.set_state(self.key, "AdminFlow.review_views")
        self.assertEqual(await storage.get_state(self.key), "AdminFlow.review_views")
        self.assertEqual(await storage.get_data(self.key), {"submission_id": 42})
        await storage.close()

    async def test_storage_keys_are_isolated_by_user(self):
        storage = SQLiteStorage(self.database)
        await storage.setup()
        another = StorageKey(bot_id=100, chat_id=200, user_id=301)
        await storage.set_data(self.key, {"value": "first"})
        await storage.set_data(another, {"value": "second"})
        self.assertEqual(await storage.get_data(self.key), {"value": "first"})
        self.assertEqual(await storage.get_data(another), {"value": "second"})
        await storage.close()


if __name__ == "__main__":
    unittest.main()
