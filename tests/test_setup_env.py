import base64
import unittest

from setup_env import generate_fernet_key, is_valid_fernet_key, parse_admin_ids, set_env_value


class SetupEnvTests(unittest.TestCase):
    def test_generated_fernet_key_is_valid(self):
        key = generate_fernet_key()
        self.assertTrue(is_valid_fernet_key(key))
        self.assertEqual(len(base64.urlsafe_b64decode(key)), 32)

    def test_rejects_invalid_fernet_keys(self):
        for key in ("", "not-a-key", "A" * 44, "short"):
            with self.subTest(key=key):
                self.assertFalse(is_valid_fernet_key(key))

    def test_admin_ids_must_be_positive_numeric_ids(self):
        self.assertTrue(parse_admin_ids("123456,987654"))
        self.assertFalse(parse_admin_ids(""))
        self.assertFalse(parse_admin_ids("123,abc"))
        self.assertFalse(parse_admin_ids("0"))
        self.assertFalse(parse_admin_ids("123,"))

    def test_env_value_update_preserves_other_lines(self):
        lines = ["# keep this comment", "BOT_TOKEN=old", "ADMIN_IDS=123"]
        updated = set_env_value(lines, "BOT_TOKEN", "new")
        updated = set_env_value(updated, "PAYOUT_ENCRYPTION_KEY", "secret")
        self.assertEqual(
            updated,
            ["# keep this comment", "BOT_TOKEN=new", "ADMIN_IDS=123",
             "PAYOUT_ENCRYPTION_KEY=secret"],
        )


if __name__ == "__main__":
    unittest.main()
