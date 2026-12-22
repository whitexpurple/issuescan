"""Record the first feedback vote per support alert."""

import hashlib
import time

from support_learning import match_signature, normalize_phrase

SPAM_REPEAT_SECONDS = 7 * 86400
BUTTON_TTL_SECONDS = 24 * 3600


def content_signature(content):
    return hashlib.sha256(normalize_phrase(content).encode("utf-8")).hexdigest()


def feedback_markup(message_id):
    return [
        [{"text": "Useful issue", "callback_data": f"feedback:useful:{message_id}"},
         {"text": "Not an issue", "callback_data": f"feedback:noise:{message_id}"}],
        [{"text": "Spam", "callback_data": f"feedback:spam:{message_id}"}],
    ]


def is_spam_repeat(conn, guild_id, author_id, signature, now):
    return bool(conn.execute("""SELECT 1 FROM support_spam_patterns
        WHERE guild_id=? AND author_id=? AND content_signature=? AND expires_at>?""",
        (guild_id, author_id, signature, now)).fetchone())

def save_feedback(conn, message_id, value):
    """Return 'saved', 'unchanged', or 'missing' after an atomic update."""
    if value not in ("useful", "noise", "spam"):
        raise ValueError("Unknown feedback value")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        alert = conn.execute("SELECT match_signature,matched,guild_id,author_id,content_signature,excerpt "
                             "FROM support_alerts WHERE message_id=?",
                             (message_id,)).fetchone()
        if not alert:
            return "missing"
        signature = alert[0] or match_signature(
            phrase.strip() for phrase in (alert[1] or "").split(",") if phrase.strip())
        previous = conn.execute("SELECT feedback FROM support_feedback WHERE message_id=?",
                                (message_id,)).fetchone()
        if previous:
            return "unchanged"
        now = time.time()
        spam_hash = alert[4] or (content_signature(alert[5]) if len(alert[5]) < 280 else "")
        if value == "spam" and spam_hash and alert[3] != "unknown":
            conn.execute("DELETE FROM support_spam_patterns WHERE expires_at<=?", (now,))
            conn.execute("""INSERT INTO support_spam_patterns
                (guild_id,author_id,content_signature,expires_at) VALUES (?,?,?,?)
                ON CONFLICT(guild_id,author_id,content_signature)
                DO UPDATE SET expires_at=excluded.expires_at""",
                (alert[2], alert[3], spam_hash, now + SPAM_REPEAT_SECONDS))
        elif value != "spam" and signature:
            conn.execute("INSERT OR IGNORE INTO support_learning_patterns "
                         "(match_signature,useful_count,noise_count,updated_at) VALUES (?,0,0,?)",
                         (signature, now))
            new_column = "useful_count" if value == "useful" else "noise_count"
            conn.execute(f"UPDATE support_learning_patterns SET {new_column}={new_column}+1,updated_at=? "
                         "WHERE match_signature=?", (now, signature))
        conn.execute("""INSERT INTO support_feedback(message_id,feedback,created_at) VALUES(?,?,?)
            ON CONFLICT(message_id) DO UPDATE SET feedback=excluded.feedback,created_at=excluded.created_at""",
            (message_id, value, now))
    return "saved_spam_no_pattern" if value == "spam" and (not spam_hash or alert[3] == "unknown") else "saved"
