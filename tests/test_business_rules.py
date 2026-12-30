import unittest
from decimal import Decimal

from main import parse_money, platform_from_url, referral_token_from_payload, round_views


class MediaBotBusinessRulesTests(unittest.TestCase):
    def test_view_tiers_round_down(self):
        cases = {
            10_000: 10_000, 33_000: 30_000, 50_000: 50_000,
            50_001: 50_000, 99_999: 75_000, 100_000: 100_000,
            999_999: 900_000, 1_000_000: 1_000_000,
            1_499_999: 1_000_000, 1_500_000: 1_500_000,
        }
        for raw, expected in cases.items():
            with self.subTest(raw_views=raw):
                self.assertEqual(round_views(raw), expected)

    def test_platform_detection(self):
        self.assertEqual(platform_from_url("https://www.tiktok.com/@author/video/1"), "TikTok")
        self.assertEqual(platform_from_url("https://www.instagram.com/reel/abc/"), "Instagram")
        self.assertEqual(platform_from_url("https://youtube.com/shorts/abc"), "YouTube")
        self.assertEqual(platform_from_url("https://youtu.be/abc"), "YouTube")
        self.assertIsNone(platform_from_url("https://example.com/video"))

    def test_primary_referral_deep_link_format(self):
        self.assertEqual(referral_token_from_payload("ref_123456789"), "123456789")
        self.assertEqual(referral_token_from_payload("123456789"), "123456789")
        self.assertEqual(referral_token_from_payload("src_u_legacy-code"), "legacy-code")
        self.assertIsNone(referral_token_from_payload("ref_not-a-number"))
        self.assertIsNone(referral_token_from_payload("unrelated"))

    def test_money_parsing(self):
        self.assertEqual(parse_money("500"), Decimal("500.00"))
        self.assertEqual(parse_money("1 250,50"), Decimal("1250.50"))
        self.assertIsNone(parse_money("abc"))
        self.assertEqual(parse_money("-10"), Decimal("-10.00"))


class SQLiteConnectionLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_query_connection_can_be_opened_and_closed_repeatedly(self):
        import tempfile
        from pathlib import Path

        import main

        original_path = main.DB_PATH
        with tempfile.TemporaryDirectory() as directory:
            main.DB_PATH = str(Path(directory) / "test.sqlite3")
            try:
                for expected in range(3):
                    async with main.connect_db() as db:
                        cursor = await db.execute("SELECT ?", (expected,))
                        row = await cursor.fetchone()
                        await cursor.close()
                        self.assertEqual(row[0], expected)
            finally:
                main.DB_PATH = original_path


if __name__ == "__main__":
    unittest.main()
