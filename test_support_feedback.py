import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import telegram_panel
from support_feedback import save_feedback


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.uri = "file:feedback-test?mode=memory&cache=shared"
        conn = sqlite3.connect(self.uri, uri=True)
        self.addCleanup(conn.close)
        conn.executescript("""
            CREATE TABLE support_alerts(message_id TEXT PRIMARY KEY, match_signature TEXT, matched TEXT,
                guild_id TEXT, author_id TEXT, content_signature TEXT, excerpt TEXT);
            CREATE TABLE support_feedback(message_id TEXT PRIMARY KEY, feedback TEXT, created_at REAL);
            CREATE TABLE support_learning_patterns(match_signature TEXT PRIMARY KEY,
                useful_count INTEGER, noise_count INTEGER, updated_at REAL);
            CREATE TABLE support_spam_patterns(guild_id TEXT, author_id TEXT, content_signature TEXT,
                expires_at REAL, PRIMARY KEY(guild_id,author_id,content_signature));
            INSERT INTO support_alerts VALUES
                ('1','pattern','wallet','guild','author','hash','wallet help'),
                ('2','pattern','wallet','guild','author','hash','wallet help');
        """)

    def test_votes_remove_buttons_and_count_once(self):
        def vote(action):
            query = SimpleNamespace(data=action, answer=AsyncMock(),
                                    edit_message_reply_markup=AsyncMock())
            with self.assertRaises(StopIteration):
                telegram_panel.button_handler(SimpleNamespace(callback_query=query), None).send(None)
            query.answer.assert_awaited_once()
            query.edit_message_reply_markup.assert_awaited_once_with(reply_markup=None)

        with patch.object(telegram_panel, "is_authorized", return_value=True), patch.object(
            telegram_panel, "get_connection", side_effect=lambda: sqlite3.connect(self.uri, uri=True)
        ):
            for action in ("feedback:useful:1", "feedback:noise:2", "feedback:noise:1"):
                vote(action)
        conn = sqlite3.connect(self.uri, uri=True)
        try:
            self.assertEqual(conn.execute("SELECT feedback FROM support_feedback ORDER BY message_id").fetchall(),
                             [("useful",), ("noise",)])
            self.assertEqual(conn.execute("SELECT useful_count,noise_count FROM support_learning_patterns").fetchone(),
                             (1, 1))
            self.assertEqual(save_feedback(conn, "missing", "useful"), "missing")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
