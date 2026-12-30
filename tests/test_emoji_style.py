import unittest

from bot_emojis import PROFILE, emoji, strip_custom_emoji


class PremiumEmojiTests(unittest.TestCase):
    def test_profile_uses_the_requested_primary_pack(self):
        self.assertEqual(PROFILE["primary_pack"], "TgAndroidIcons")
        self.assertGreaterEqual(len(PROFILE["roles"]), 10)

    def test_known_role_renders_custom_emoji_with_unicode_fallback(self):
        rendered = emoji("video")
        self.assertIn('emoji-id="6005986106703613755"', rendered)
        self.assertIn("🎥", rendered)
        self.assertTrue(rendered.startswith("<tg-emoji "))

    def test_unknown_role_uses_safe_unicode_fallback(self):
        self.assertEqual(emoji("not_a_role"), "✨")

    def test_custom_emoji_fallback_stripping_preserves_message(self):
        value = '<h2><tg-emoji emoji-id="123">✅</tg-emoji> Готово</h2>'
        self.assertEqual(strip_custom_emoji(value), "<h2>✅ Готово</h2>")


if __name__ == "__main__":
    unittest.main()
