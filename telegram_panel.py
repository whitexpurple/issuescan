"""Private, administrator-only Telegram setup for Discord."""

import asyncio
import os
import sqlite3
import time
import logging
import math
from collections import Counter, defaultdict
from datetime import datetime, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError
from telegram.ext import CommandHandler, CallbackQueryHandler, MessageHandler, filters

from discord_session import DiscordConnectionError, login_request
from delivery import chunks
from database import get_connection
from ai_classifier import configured_api_key
from rule_translations import RuleTranslator
from support_feedback import BUTTON_TTL_SECONDS, feedback_markup, save_feedback

SETUP_TTL = 300
BULK_RULE_LIMIT = 100
RULES_PANEL_TTL = 10 * 60
RULE_MANAGE_TTL = 5 * 60
RULE_CATEGORIES = {"topic", "problem", "help", "detail", "resolution"}
logger = logging.getLogger(__name__)
def is_authorized(update):
    try:
        admin = int(os.getenv("TELEGRAM_CHAT_ID", ""))
    except ValueError:
        return False
    return bool(update.effective_chat and update.effective_user
                and update.effective_chat.type == "private"
                and update.effective_chat.id == admin
                and update.effective_user.id == admin)


def clear_setup(context):
    state = context.user_data.pop("discord_setup", None)
    if state:
        state.clear()
    task = context.user_data.pop("setup_expiry", None)
    if task:
        task.cancel()


def begin_setup(context, step="email"):
    clear_setup(context)
    context.user_data.pop("bulk_ruleadd", None)
    context.user_data.pop("rule_manage", None)
    state = {"step": step, "expires": time.monotonic() + SETUP_TTL}
    context.user_data["discord_setup"] = state

    async def expire():
        await asyncio.sleep(SETUP_TTL)
        if context.user_data.get("discord_setup") is state:
            context.user_data.pop("discord_setup", None)
            context.user_data.pop("setup_expiry", None)
            state.clear()
            logger.info("Discord setup expired; send /connect to restart.")

    context.user_data["setup_expiry"] = asyncio.create_task(expire())


async def start(update, context):
    if not is_authorized(update):
        return
    clear_setup(context)
    context.user_data.pop("bulk_ruleadd", None)
    context.user_data.pop("rule_manage", None)
    await update.effective_message.reply_text(
        "IssueScan\n\nLive support-request matching across connected Discord accounts.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("Connect Discord", callback_data="connect")],
            [InlineKeyboardButton("Add Discord token", callback_data="addtoken")],
            [InlineKeyboardButton("Discord accounts", callback_data="accounts")],
            [InlineKeyboardButton("Matching rules", callback_data="rules")],
            [InlineKeyboardButton("Activity report", callback_data="report")],
            [InlineKeyboardButton("Connection status", callback_data="status")],
            [InlineKeyboardButton("My servers", callback_data="servers")],
        ]),
    )


async def connect(update, context):
    logger.info("Telegram /connect received.")
    if not is_authorized(update):
        logger.warning("Discord setup denied: use the private Telegram account matching TELEGRAM_CHAT_ID.")
        return
    begin_setup(context)
    logger.info("Discord setup started: waiting for email.")
    await update.effective_message.reply_text(
        "Connect Discord\n\nSend your Discord email address. "
        "Next I will ask for your password and, if needed, a two-factor code. "
        "I will attempt to delete those messages; email/password are not saved to disk. "
        "The session token is stored in the restricted local account store, not .env.\n\n"
        "Setup expires in 5 minutes. Use /cancel to stop. Add token instead: /addtoken."
    )


async def addtoken(update, context):
    logger.info("Telegram /addtoken received.")
    if not is_authorized(update):
        logger.warning("Discord token setup denied: private administrator chat required.")
        return
    begin_setup(context, "token")
    await update.effective_message.reply_text(
        "Add Discord account token\n\nSend the token as your next message. "
        "IssueScan will delete that message, validate the token, and save the account "
        "in the protected local account store, not .env. Setup expires in 5 minutes. Use /cancel to stop."
    )


async def cancel(update, context):
    if not is_authorized(update):
        return
    clear_setup(context)
    context.user_data.pop("bulk_ruleadd", None)
    context.user_data.pop("rule_manage", None)
    logger.info("Discord setup cancelled by administrator.")
    await update.effective_message.reply_text("Pending setup or rule operation cancelled. Your current connection is unchanged.")


async def reconnect(update, context):
    if not is_authorized(update):
        return
    clear_setup(context)
    context.user_data.pop("bulk_ruleadd", None)
    context.user_data.pop("rule_manage", None)
    manager = context.application.bot_data["discord_session"]
    disconnected = [item for item in manager.summaries() if not item["connected"]]
    if not disconnected:
        await update.effective_message.reply_text("All saved Discord accounts are connected.")
        return
    results = []
    for account in disconnected:
        try:
            _, username = await manager.reconnect(account["id"])
            results.append(f"Connected: {username}")
        except DiscordConnectionError as error:
            results.append(f"Failed: {account['username']} ({error})")
    await update.effective_message.reply_text("\n".join(results))


async def status(update, context):
    if not is_authorized(update):
        return
    session = context.application.bot_data["discord_session"]
    if hasattr(session, "summaries"):
        accounts = session.summaries()
    else:
        client = session.client
        accounts = ([{"id": str((client.user or {}).get("id", "unknown")),
                      "username": (client.user or {}).get("username", "Discord account"),
                      "session": session, "guilds": client.guilds_list,
                      "connected": client.ready.is_set()}] if client else [])
    if not accounts:
        text = "No Discord accounts are connected. Use /connect to add one."
    else:
        lines = [f"Discord accounts: {len(accounts)}"]
        for account in accounts:
            lines.append(f"\n{account['username']} ({account['id']})"
                         f"\nGateway: {'connected' if account['connected'] else 'disconnected'}"
                         f"\nServers: {len(account['guilds'])}")
            monitor = account["session"].support_monitor if account["session"] else None
            if monitor:
                lines.append(f"Messages checked live: {monitor.scanned_messages}; support alerts: {monitor.alert_count}")
                if monitor.last_error:
                    lines.append(f"Classifier status: {monitor.last_error}")
        text = "\n".join(lines)
    if session.connection_error:
        text += f"\nGateway error: {session.connection_error}"
    if session.events:
        text += f"\nPending Discord events: {session.events.pending_count()}"
        if session.events.last_error:
            text += f"\nEvent processing error: {session.events.last_error} (will retry)"
    outbox = context.application.bot_data.get("notification_outbox")
    if outbox:
        text += f"\nPending notifications: {outbox.pending_count()}"
        if outbox.last_error:
            text += f"\nDelivery error: {outbox.last_error} (will retry)"
        if outbox.last_success:
            text += "\nLast delivery: " + datetime.fromtimestamp(outbox.last_success, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    await update.effective_message.reply_text(text)


async def rules(update, context):
    if not is_authorized(update):
        return
    conn = get_connection()
    try:
        threshold = conn.execute("SELECT value FROM support_settings WHERE setting='threshold'").fetchone()[0]
        rows = conn.execute("SELECT id,phrase,weight,exclusion,enabled,category FROM support_rules ORDER BY id").fetchall()
    finally:
        conn.close()
    threshold_label = "literal (any matched rule can alert)" if str(threshold).lower() == "literal" else threshold
    lines = [f"Support matching threshold: {threshold_label}",
             "Rules (numbers are current list positions; one strongest weight per category; resolution lowers the total):"]
    lines.extend(f"{number}. {'EXCLUDE' if row[3] else row[5].upper()} · {row[1]} · {row[2]} · {'ON' if row[4] else 'OFF'}"
                 for number, row in enumerate(rows, 1))
    lines.extend(["", "/ruleadd <category> <weight> <phrase>",
                  "Categories: topic, problem, help, detail, resolution",
                  "/ruleadd * (paste multiple /ruleadd commands)",
                  "/ruleadd <weight> <phrase> (defaults to topic)",
                  "/ruleexclude <phrase>", "/ruledel <number1> [number2 ...] or /ruledel all",
                  "/threshold <score> or /threshold literal",
                  "/lookback [hours] (explicit scan of recent messages)"])
    await context.application.bot_data["server_lists"].show(
        update, "\n".join(lines),
        InlineKeyboardMarkup([
            [InlineKeyboardButton("Add rule", callback_data="rules:add"),
             InlineKeyboardButton("Edit rule", callback_data="rules:edit"),
             InlineKeyboardButton("Delete rule", callback_data="rules:delete")],
            [InlineKeyboardButton("Close", callback_data="rules:close")],
        ]),
        ttl=RULES_PANEL_TTL,
    )


def parse_rule_definition(text):
    parts = str(text or "").strip().split(None, 2)
    if len(parts) >= 2 and parts[0].lower() == "exclude":
        phrase = " ".join(parts[1:]).strip()
        if not phrase or len(phrase) > 100:
            raise ValueError("Use: exclude <phrase> (up to 100 characters).")
        return "topic", 0, 1, phrase
    if len(parts) < 3 or parts[0].lower() not in RULE_CATEGORIES:
        raise ValueError("Use: <topic|problem|help|detail|resolution> <weight 1-20> <phrase>.")
    category, raw_weight, phrase = parts[0].lower(), parts[1], parts[2].strip()
    try:
        weight = int(raw_weight)
    except ValueError as error:
        raise ValueError("Weight must be a number from 1 to 20.") from error
    if not 1 <= weight <= 20 or not phrase or len(phrase) > 100:
        raise ValueError("Weight must be 1-20 and phrase must be 1-100 characters.")
    return category, weight, 0, phrase


def current_rule_at_position(conn, position):
    return conn.execute("SELECT id,phrase,weight,exclusion,enabled,category FROM support_rules "
                        "ORDER BY id LIMIT 1 OFFSET ?", (position - 1,)).fetchone()


async def handle_rule_management_message(update, context, text):
    state = context.user_data.get("rule_manage")
    if not state:
        return False
    if time.monotonic() >= state["expires"]:
        context.user_data.pop("rule_manage", None)
        await update.effective_message.reply_text("Rule editing expired. Start again with /rules.")
        return True
    value = str(text or "").strip()
    if value.lower() == "cancel":
        context.user_data.pop("rule_manage", None)
        await update.effective_message.reply_text("Rule change cancelled.")
        return True
    step = state["step"]
    if step in ("edit_number", "delete_number"):
        try:
            position = int(value)
            if position < 1:
                raise ValueError
        except ValueError:
            await update.effective_message.reply_text("Send a positive rule number from /rules, or /cancel.")
            return True
        conn = get_connection()
        try:
            row = current_rule_at_position(conn, position)
            if not row:
                await update.effective_message.reply_text("That rule number is not in the current list. Try another number or /cancel.")
                return True
            if step == "delete_number":
                with conn:
                    conn.execute("DELETE FROM support_rules WHERE id=?", (row[0],))
                context.user_data.pop("rule_manage", None)
                await update.effective_message.reply_text(
                    f"Deleted rule {position}: {row[1]}. The remaining rule numbers have shifted. Use /rules to view them.")
                return True
            state.update(step="edit_definition", rule_id=row[0])
            old_definition = (f"exclude {row[1]}" if row[3]
                              else f"{row[5]} {row[2]} {row[1]}")
            await update.effective_message.reply_text(
                f"Rule {position} is: {old_definition}\nSend its replacement in the same format, or /cancel.")
            return True
        finally:
            conn.close()

    if step in ("add_definition", "edit_definition"):
        try:
            category, weight, exclusion, phrase = parse_rule_definition(value)
        except ValueError as error:
            await update.effective_message.reply_text(f"{error} Send /cancel to stop.")
            return True
        conn = get_connection()
        try:
            with conn:
                if step == "add_definition":
                    conn.execute("INSERT INTO support_rules(phrase,weight,exclusion,category) VALUES (?,?,?,?) "
                                 "ON CONFLICT(phrase) DO UPDATE SET weight=excluded.weight,"
                                 "exclusion=excluded.exclusion,category=excluded.category,enabled=1",
                                 (phrase, weight, exclusion, category))
                    confirmation = (f"Exclusion saved: {phrase}." if exclusion else
                                    f"Rule saved: {category} · {phrase} · weight {weight}.")
                else:
                    conn.execute("UPDATE support_rules SET phrase=?,weight=?,exclusion=?,category=?,enabled=1 WHERE id=?",
                                 (phrase, weight, exclusion, category, state["rule_id"]))
                    confirmation = (f"Rule updated to exclusion: {phrase}." if exclusion else
                                    f"Rule updated: {category} · {phrase} · weight {weight}.")
        except sqlite3.IntegrityError:
            # Preserve the pending edit when a duplicate phrase violates the unique rule constraint.
            await update.effective_message.reply_text(
                "A rule with that phrase already exists. Choose a different phrase or /cancel.")
            return True
        finally:
            conn.close()
        context.user_data.pop("rule_manage", None)
        await update.effective_message.reply_text(confirmation + " Use /rules to view the updated list.")
        return True
    context.user_data.pop("rule_manage", None)
    return False


def parse_bulk_rules(text):
    categories = {"topic", "problem", "help", "detail", "resolution"}
    parsed, errors = {}, []
    for line_number, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("```") or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if parts and parts[0].split("@", 1)[0].lower() == "/ruleadd":
            line = parts[1].strip() if len(parts) > 1 else ""
        parts = line.split(None, 2)
        if len(parts) >= 3 and parts[0].lower() in categories:
            category, weight_text, phrase = parts[0].lower(), parts[1], parts[2].strip()
        else:
            legacy = line.split(None, 1)
            if len(legacy) < 2:
                errors.append((line_number, "expected category, weight, and phrase"))
                continue
            category, weight_text, phrase = "topic", legacy[0], legacy[1].strip()
        try:
            weight = int(weight_text)
            if category not in categories or not 1 <= weight <= 20 or not phrase or len(phrase) > 100:
                raise ValueError
        except ValueError:
            errors.append((line_number, "invalid category, weight (1-20), or phrase length"))
            continue
        parsed[phrase.casefold()] = (category, weight, phrase)
    return list(parsed.values()), errors


async def accept_bulk_rule_paste(update, context, text):
    state = context.user_data.get("bulk_ruleadd")
    if not state or state.get("stage") != "paste":
        return False
    if time.monotonic() >= state["expires"]:
        context.user_data.pop("bulk_ruleadd", None)
        await update.effective_message.reply_text("Bulk rule entry expired. Start again with /ruleadd *.")
        return True
    rules, errors = parse_bulk_rules(text)
    if len(rules) > BULK_RULE_LIMIT:
        await update.effective_message.reply_text(
            f"Please paste no more than {BULK_RULE_LIMIT} valid rules at a time.")
        context.user_data.pop("bulk_ruleadd", None)
        return True
    if not rules:
        context.user_data.pop("bulk_ruleadd", None)
        await update.effective_message.reply_text("I couldn't find valid rules in that paste. Start again with /ruleadd *.")
        return True
    state.update(stage="confirm", rules=rules, errors=errors)
    preview = [f"Ready to add or update {len(rules)} rules:"]
    preview.extend(f"• {category} {weight} {phrase}" for category, weight, phrase in rules[:15])
    if len(rules) > 15:
        preview.append(f"…and {len(rules) - 15} more.")
    if errors:
        preview.append(f"Skipped {len(errors)} invalid line(s): " + "; ".join(
            f"line {number}: {reason}" for number, reason in errors[:8]))
        if len(errors) > 8:
            preview.append(f"…and {len(errors) - 8} more invalid line(s).")
    preview.append("Save these rules?")
    await update.effective_message.reply_text(
        "\n".join(preview),
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("Save rules", callback_data="rulebulk:save"),
            InlineKeyboardButton("Cancel", callback_data="rulebulk:cancel"),
        ]]),
    )
    return True


async def ruleadd(update, context):
    if not is_authorized(update):
        return
    args = context.args or []
    if await accept_bulk_rule_paste(update, context, update.effective_message.text or ""):
        return
    if args == ["*"]:
        if context.user_data.get("discord_setup"):
            await update.effective_message.reply_text("Finish or cancel the Discord setup before starting bulk rule entry.")
            return
        context.user_data["bulk_ruleadd"] = {"stage": "paste", "expires": time.monotonic() + SETUP_TTL}
        await update.effective_message.reply_text(
            "Paste one rule per line, for example:\n"
            "/ruleadd topic 1 wallet\n/ruleadd problem 2 transaction stuck\n"
            "/ruleadd help 3 can anyone help\n\n"
            "Categories: topic, problem, help, detail, resolution. "
            "You can paste up to 100 rules. I’ll preview them before saving."
        )
        return
    categories = {"topic", "problem", "help", "detail", "resolution"}
    try:
        if args and args[0].lower() in categories:
            if len(args) < 3:
                raise ValueError
            category = args[0].lower()
            weight = int(args[1])
            phrase = " ".join(args[2:]).strip()
        else:
            category = "topic"
            weight = int(args[0])
            phrase = " ".join(args[1:]).strip()
        if not phrase or not 1 <= weight <= 20 or len(phrase) > 100:
            raise ValueError
    except (ValueError, IndexError):
        await update.effective_message.reply_text(
            "Usage: /ruleadd <topic|problem|help|detail|resolution> <weight 1-20> <phrase>")
        return
    conn = get_connection()
    try:
        with conn:
            conn.execute("INSERT INTO support_rules(phrase,weight,exclusion,category) VALUES (?,?,0,?) "
                         "ON CONFLICT(phrase) DO UPDATE SET weight=excluded.weight,exclusion=0,"
                         "category=excluded.category,enabled=1", (phrase, weight, category))
    finally:
        conn.close()
    await update.effective_message.reply_text(
        f"{category.title()} rule saved: {phrase} (weight {weight}).")


async def ruleexclude(update, context):
    if not is_authorized(update):
        return
    phrase = " ".join(context.args or []).strip()
    if not phrase or len(phrase) > 100:
        await update.effective_message.reply_text("Usage: /ruleexclude <phrase>")
        return
    conn = get_connection()
    try:
        with conn:
            conn.execute("INSERT INTO support_rules(phrase,weight,exclusion) VALUES (?,0,1) "
                         "ON CONFLICT(phrase) DO UPDATE SET weight=0,exclusion=1,enabled=1", (phrase,))
    finally:
        conn.close()
    await update.effective_message.reply_text(f"Exclusion saved: messages containing ‘{phrase}’ will not alert.")


async def ruledel(update, context):
    if not is_authorized(update):
        return
    args = context.args or []
    if not args or (any(arg.lower() == "all" for arg in args) and len(args) != 1):
        await update.effective_message.reply_text("Usage: /ruledel <number1> [number2 ...] | /ruledel all")
        return
    if len(args) == 1 and args[0].lower() == "all":
        conn = get_connection()
        try:
            with conn:
                count = conn.execute("SELECT COUNT(*) FROM support_rules").fetchone()[0]
                conn.execute("DELETE FROM support_rules")
        finally:
            conn.close()
        await update.effective_message.reply_text(f"Deleted all {count} rule(s).")
        return
    try:
        positions = list(dict.fromkeys(int(arg) for arg in args))
        if any(position <= 0 for position in positions):
            raise ValueError
    except ValueError:
        await update.effective_message.reply_text("Usage: /ruledel <positive number1> [number2 ...] | /ruledel all")
        return
    conn = get_connection()
    try:
        with conn:
            ordered = conn.execute("SELECT id FROM support_rules ORDER BY id").fetchall()
            rule_ids = [ordered[position - 1][0] for position in positions if position <= len(ordered)]
            for rule_id in rule_ids:
                conn.execute("DELETE FROM support_rules WHERE id=?", (rule_id,))
    finally:
        conn.close()
    deleted = len(rule_ids)
    missing = [str(position) for position in positions if position > len(ordered)]
    response = f"Deleted {deleted} rule(s)."
    if missing:
        response += " Unknown rule number(s): " + ", ".join(missing) + "."
    await update.effective_message.reply_text(response)


async def threshold(update, context):
    if not is_authorized(update):
        return
    args = context.args or []
    if len(args) == 1 and args[0].lower() == "literal":
        conn = get_connection()
        try:
            with conn:
                conn.execute("INSERT INTO support_settings(setting,value) VALUES ('threshold','literal') "
                             "ON CONFLICT(setting) DO UPDATE SET value='literal'")
        finally:
            conn.close()
        await update.effective_message.reply_text(
            "Literal mode enabled. Any enabled rule match is eligible to alert, including topic and detail rules. "
            "If AI is enabled, it still classifies messages and applies its confidence threshold. "
            "Exclusions still block alerts, and resolved issues stay suppressed. "
            "Use /threshold 3 (or another score) to return to scored mode.")
        return
    try:
        if len(args) != 1:
            raise ValueError
        value = int(args[0])
        if not 1 <= value <= 100:
            raise ValueError
    except ValueError:
        await update.effective_message.reply_text("Usage: /threshold <score 1-100> | /threshold literal")
        return
    conn = get_connection()
    try:
        with conn:
            conn.execute("INSERT INTO support_settings(setting,value) VALUES ('threshold',?) "
                         "ON CONFLICT(setting) DO UPDATE SET value=excluded.value", (str(value),))
    finally:
        conn.close()
    await update.effective_message.reply_text(f"Support alert threshold set to {value}.")


async def translations(update, context):
    if not is_authorized(update):
        return
    if context.args and [arg.lower() for arg in context.args] != ["status"]:
        await update.effective_message.reply_text("Usage: /translations status")
        return
    translator = RuleTranslator()
    stats = translator.status()
    pending = stats["total"] - stats["completed"]
    if not translator.enabled:
        state = "Disabled"
    elif not translator.languages:
        state = "No languages configured"
    elif not translator.key:
        state = "Waiting for AI API key"
    elif not pending:
        state = "Up to date"
    elif stats["cooldown"] > 0:
        state = "Paused for API cooldown"
    elif stats["day"] >= translator.budget.daily:
        state = "Waiting for daily budget"
    elif stats["minute"] >= translator.budget.rpm or stats["tokens"] >= translator.budget.tpm:
        state = "Waiting for minute budget"
    else:
        state = "Processing or queued"
    cooldown = (f"{math.ceil(stats['cooldown'] / 60)} min remaining"
                if stats["cooldown"] > 0 else "None")
    await update.effective_message.reply_text(
        f"🌍 Translation Status\n"
        f"Status: {state}\n"
        f"Languages: {len(translator.languages)} ({', '.join(translator.languages) or 'None'})\n"
        f"Rules translated: {stats['completed']}/{stats['total']}\n"
        f"Pending rules: {pending}\n"
        f"Rules awaiting retry: {stats['deferred']}\n\n"
        f"Requests last minute: {stats['minute']}/{translator.budget.rpm}\n"
        f"Requests last 24h: {stats['day']}/{translator.budget.daily}\n"
        f"Estimated input tokens last minute: {stats['tokens']}/{translator.budget.tpm}\n"
        f"API cooldown: {cooldown}\n\n"
        "Counts cover translation requests only.")


async def ai(update, context):
    if not is_authorized(update):
        return
    args = context.args or ["status"]
    action = args[0].lower()
    conn = get_connection()
    try:
        if action == "status" and len(args) == 1:
            enabled = (conn.execute("SELECT value FROM support_settings WHERE setting='ai_classifier'")
                       .fetchone() or ("off",))[0].lower() == "on"
            confidence = (conn.execute("SELECT value FROM support_settings WHERE setting='ai_confidence'")
                          .fetchone() or ("0.75",))[0]
            configured = bool(configured_api_key())
            state = "enabled" if enabled else "disabled"
            readiness = "API key configured" if configured else "API key missing"
            await update.effective_message.reply_text(
                f"AI classifier: {state}\n{readiness}\n"
                f"Minimum confidence: {float(confidence):.0%}\n"
                "When enabled, AI verifies rule matches and related follow-ups; exclusions block alerts.")
            return
        if action in ("on", "off") and len(args) == 1:
            if action == "on" and not configured_api_key():
                await update.effective_message.reply_text(
                    "AI cannot be enabled yet. Add AI_API_KEY to .env and restart IssueScan, "
                    "then use /ai on.")
                return
            with conn:
                conn.execute("INSERT INTO support_settings(setting,value) VALUES ('ai_classifier',?) "
                             "ON CONFLICT(setting) DO UPDATE SET value=excluded.value", (action,))
            if action == "on":
                await update.effective_message.reply_text(
                    "AI classifier enabled. Rule matches and related follow-ups will be verified. "
                    "Messages without a match or related context are not sent to AI. Exclusions block alerts; "
                    "only confident unresolved problems and help requests will be sent to Telegram.")
            else:
                await update.effective_message.reply_text(
                    "AI classifier disabled. IssueScan is using its existing rule and score behavior.")
            return
        if action == "confidence" and len(args) == 2:
            value = float(args[1])
            if not 0.5 <= value <= 1.0:
                raise ValueError
            with conn:
                conn.execute("INSERT INTO support_settings(setting,value) VALUES ('ai_confidence',?) "
                             "ON CONFLICT(setting) DO UPDATE SET value=excluded.value", (str(value),))
            await update.effective_message.reply_text(
                f"AI minimum confidence set to {value:.0%}. Lower values send more alerts; higher values are stricter.")
            return
        raise ValueError
    except ValueError:
        await update.effective_message.reply_text(
            "Usage: /ai [status|on|off|confidence 0.50-1.00]")
    finally:
        conn.close()


async def lookback(update, context):
    if not is_authorized(update):
        return
    try:
        hours = int((context.args or ["6"])[0])
        if not 1 <= hours <= 24:
            raise ValueError
    except ValueError:
        await update.effective_message.reply_text("Usage: /lookback [hours 1-24]")
        return
    accounts = context.application.bot_data["discord_session"].summaries()
    checked = found = failed = 0
    for account in accounts:
        monitor = account["session"].support_monitor if account["session"] else None
        if monitor:
            counts = await monitor.lookback(hours)
            checked += counts[0]; found += counts[1]; failed += counts[2]
    await update.effective_message.reply_text(
        f"Lookback finished ({hours}h): checked {checked} messages, queued {found} alerts; {failed} server channel lists unavailable.")


async def report(update, context):
    if not is_authorized(update):
        return
    try:
        hours = int((context.args or ["24"])[0])
        if not 1 <= hours <= 168:
            raise ValueError
    except ValueError:
        await update.effective_message.reply_text("Usage: /report [hours 1-168]")
        return

    cutoff = time.time() - hours * 3600
    bucket_cutoff = int(cutoff // 300) * 300
    conn = get_connection()
    try:
        activity = conn.execute("""SELECT guild_id,SUM(message_count),MAX(last_message_at)
            FROM support_activity WHERE bucket_start>=? GROUP BY guild_id ORDER BY SUM(message_count) DESC""",
            (bucket_cutoff,)).fetchall()
        alerts = conn.execute("""SELECT guild_id,guild_name,channel_id,channel_name,author_id,
            author_name,score,matched,excerpt,message_id,message_at,issue_type FROM support_alerts
            WHERE message_at>=? ORDER BY message_at DESC LIMIT 8""", (cutoff,)).fetchall()
        issue_counts = dict(conn.execute("SELECT guild_id,COUNT(*) FROM support_alerts "
                                         "WHERE message_at>=? GROUP BY guild_id", (cutoff,)).fetchall())
        feedback_counts = dict(conn.execute("SELECT feedback,COUNT(*) FROM support_feedback "
                                            "WHERE created_at>=? GROUP BY feedback", (cutoff,)).fetchall())
        with conn:
            conn.execute("DELETE FROM support_activity WHERE bucket_start<?", (int((time.time() - 30 * 86400) // 300) * 300,))
            conn.execute("DELETE FROM support_scanned_messages WHERE scanned_at<?", (time.time() - 30 * 86400,))
            conn.execute("DELETE FROM support_alerts WHERE message_at<?", (time.time() - 30 * 86400,))
            conn.execute("DELETE FROM support_feedback WHERE created_at<?", (time.time() - 30 * 86400,))
    finally:
        conn.close()

    guild_names = {}
    manager = context.application.bot_data.get("discord_session")
    if manager and hasattr(manager, "summaries"):
        for account in manager.summaries():
            for guild in account["guilds"]:
                guild_names[str(guild.get("id"))] = guild.get("name") or str(guild.get("id"))

    total_messages = sum(row[1] or 0 for row in activity)
    total_issues = sum(issue_counts.values())
    lines = [f"IssueScan activity report · last {hours} hours",
             f"Messages checked: {total_messages} · Active servers: {len(activity)} · Likely issues: {total_issues}",
             f"Alert feedback: {feedback_counts.get('useful', 0)} useful · "
             f"{feedback_counts.get('noise', 0)} not an issue · {feedback_counts.get('spam', 0)} spam"]
    if activity:
        lines.append("\nActive servers:")
        for guild_id, count, _last_seen in activity[:20]:
            name = guild_names.get(str(guild_id), f"Server {guild_id}")
            lines.append(f"• {name}: {count} messages · {issue_counts.get(guild_id, 0)} likely issue(s)")
        if len(activity) > 20:
            lines.append(f"…and {len(activity) - 20} more active server(s).")
    else:
        lines.append("\nNo readable server messages were processed in this period.")
    if alerts:
        lines.append("\nRecent likely issues:")
        for row in alerts:
            guild_id, saved_guild, channel_id, channel_name, author_id, author_name, score, matched, excerpt, message_id, _message_at, issue_type = row
            guild_name = guild_names.get(str(guild_id), saved_guild or f"Server {guild_id}")
            link = f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}"
            lines.append(f"\n• {guild_name} · #{channel_name or channel_id} · "
                         f"{author_name or author_id} · score {score}\n"
                         f"Type: {issue_type.title()}\n"
                         f"Keywords detected: {matched}\n{excerpt}\n{link}")
    else:
        lines.append("\nNo likely support requests matched the current rules.")

    for part in chunks("\n".join(lines)):
        await update.effective_message.reply_text(part, disable_web_page_preview=True)


async def feedback(update, context):
    if not is_authorized(update):
        return
    try:
        limit = int((context.args or ["10"])[0])
        if not 1 <= limit <= 20:
            raise ValueError
    except ValueError:
        await update.effective_message.reply_text("Usage: /feedback [1-20]")
        return
    conn = get_connection()
    try:
        rows = conn.execute("""SELECT f.feedback,a.guild_name,a.channel_name,a.author_name,
            a.issue_type,a.score,a.matched,a.excerpt FROM support_feedback f
            JOIN support_alerts a ON a.message_id=f.message_id
            ORDER BY f.created_at DESC LIMIT ?""", (limit,)).fetchall()
        labeled_matches = conn.execute("""SELECT f.feedback,a.matched FROM support_feedback f
            JOIN support_alerts a ON a.message_id=f.message_id
            ORDER BY f.created_at DESC LIMIT 500""").fetchall()
    finally:
        conn.close()
    if not rows:
        await update.effective_message.reply_text(
            "No alert feedback yet. New alerts include Useful issue and Not an issue buttons. "
            "IssueScan uses those votes to adjust future matching.")
        return
    noisy = Counter(phrase.strip() for label, matches in labeled_matches if label == "noise"
                    for phrase in (matches or "").split(",") if phrase.strip())
    useful = Counter(phrase.strip() for label, matches in labeled_matches if label == "useful"
                     for phrase in (matches or "").split(",") if phrase.strip())
    lines = ["Recent alert feedback:",
             "Votes automatically adjust future matching for the same matched-rule combinations."]
    if noisy:
        lines.append("Most common phrases in ‘Not an issue’ labels: " +
                     ", ".join(f"{phrase} ({count})" for phrase, count in noisy.most_common(5)))
    if useful:
        lines.append("Most common phrases in ‘Useful issue’ labels: " +
                     ", ".join(f"{phrase} ({count})" for phrase, count in useful.most_common(5)))
    for label, guild, channel, author, issue_type, score, matched, excerpt in rows:
        lines.append(f"\n• {label.replace('_', ' ').title()} · {guild} · #{channel} · {author}")
        lines.append(f"Type: {issue_type.title()} · score {score} · matched: {matched}")
        lines.append(excerpt)
    for part in chunks("\n".join(lines)):
        await update.effective_message.reply_text(part, disable_web_page_preview=True)


def server_page(client, page=0):
    guilds = sorted(client.guilds_list, key=lambda guild: (
        str(guild.get("name") or "Unknown server").casefold(), str(guild.get("id", ""))))
    total = len(guilds)
    page_size = 15
    pages = max(1, (total + page_size - 1) // page_size)
    page = min(max(0, page), pages - 1)
    lines = [f"My Discord servers: {total}"]
    if not client.ready.is_set():
        lines.append("Discord is reconnecting; showing the cached list.")
    if not guilds:
        lines.append("No servers are currently available in the account's server list.")
    for number, guild in enumerate(guilds[page * page_size:(page + 1) * page_size], page * page_size + 1):
        name = " ".join(str(guild.get("name") or "Unknown server").split())[:100]
        guild_id = str(guild.get("id", "Unknown"))[:20]
        unavailable = " (unavailable)" if guild.get("unavailable") else ""
        lines.append(f"\n{number}. {name}{unavailable}\nID: {guild_id}")
    buttons = []
    if page > 0:
        buttons.append(InlineKeyboardButton("Previous", callback_data=f"servers:{page - 1}"))
    if page + 1 < pages:
        buttons.append(InlineKeyboardButton("Next", callback_data=f"servers:{page + 1}"))
    if pages > 1:
        lines.append(f"\nPage {page + 1} of {pages}")
    keyboard = [buttons] if buttons else []
    keyboard.append([InlineKeyboardButton("Close", callback_data="servers:close")])
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


async def servers(update, context, page=0):
    if not is_authorized(update):
        return
    session = context.application.bot_data.get("discord_session")
    if session and not hasattr(session, "summaries"):
        client = session.client
        if client is None:
            text = "Discord is disconnected. Use /connect to sign in."
            markup = InlineKeyboardMarkup([[InlineKeyboardButton("Close", callback_data="servers:close")]])
        else:
            text, markup = server_page(client, page)
        await context.application.bot_data["server_lists"].show(update, text, markup)
        return
    accounts = session.summaries() if session else []
    aggregate = {}
    for account in accounts:
        for guild in account["guilds"]:
            item = aggregate.setdefault(str(guild.get("id")), {"guild": guild, "accounts": []})
            item["accounts"].append(account["username"])
    entries = sorted(aggregate.values(), key=lambda item: str(item["guild"].get("name", "")).casefold())
    text, markup = server_entries_page(entries, page, "All Discord servers")
    await context.application.bot_data["server_lists"].show(update, text, markup)


def server_entries_page(entries, page, title, callback_prefix="servers"):
    page_size = 15
    total = len(entries)
    pages = max(1, (total + page_size - 1) // page_size)
    page = min(max(0, page), pages - 1)
    lines = [f"{title}: {total}"]
    if not total:
        lines.append("No servers are currently available.")
    for index, item in enumerate(entries[page * page_size:(page + 1) * page_size], page * page_size + 1):
        guild = item["guild"]
        name = " ".join(str(guild.get("name") or "Unknown server").split())[:100]
        lines.append(f"\n{index}. {name}\nID: {guild.get('id', 'Unknown')}\nAccount: {', '.join(item['accounts'])}")
    buttons = []
    if page:
        buttons.append(InlineKeyboardButton("Previous", callback_data=f"{callback_prefix}:{page - 1}"))
    if page + 1 < pages:
        buttons.append(InlineKeyboardButton("Next", callback_data=f"{callback_prefix}:{page + 1}"))
    keyboard = [buttons] if buttons else []
    if pages > 1:
        lines.append(f"\nPage {page + 1} of {pages}")
    keyboard.append([InlineKeyboardButton("Close", callback_data="servers:close")])
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


async def accounts(update, context):
    if not is_authorized(update):
        return
    items = context.application.bot_data["discord_session"].summaries()
    lines = [f"Discord accounts: {len(items)}"]
    keyboard = [[InlineKeyboardButton("Add account", callback_data="connect")]]
    for item in items:
        state = "connected" if item["connected"] else "disconnected"
        lines.append(f"\n{item['username']} · {state} · {len(item['guilds'])} servers\nID: {item['id']}")
        keyboard.append([InlineKeyboardButton(f"Remove {item['username'][:30]}",
                                               callback_data=f"account:remove:{item['id']}")])
    keyboard.append([InlineKeyboardButton("Close", callback_data="accounts:close")])
    await context.application.bot_data["server_lists"].show(update, "\n".join(lines), InlineKeyboardMarkup(keyboard))


async def server_account_picker(update, context):
    if not is_authorized(update):
        return
    items = context.application.bot_data["discord_session"].summaries()
    keyboard = [[InlineKeyboardButton(item["username"][:50], callback_data=f"server-account:{item['id']}")]
                for item in items]
    keyboard.append([InlineKeyboardButton("Close", callback_data="servers:close")])
    await context.application.bot_data["server_lists"].show(
        update, "Choose a Discord account to view its servers:", InlineKeyboardMarkup(keyboard))


def feedback_keyboard(message_id):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(button["text"], callback_data=button["callback_data"]) for button in row]
        for row in feedback_markup(message_id)
    ])


async def remove_feedback_buttons(query):
    message = getattr(query, "message", None)
    chat_id = getattr(message, "chat_id", None)
    telegram_id = getattr(message, "message_id", None)
    if chat_id is not None and telegram_id is not None:
        conn = get_connection()
        try:
            with conn:
                conn.execute("UPDATE feedback_buttons SET expires_at=0,next_attempt=0 "
                             "WHERE chat_id=? AND telegram_message_id=?", (str(chat_id), telegram_id))
        finally:
            conn.close()
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except TelegramError:
        logger.warning("Could not remove feedback buttons.")
        return
    if chat_id is not None and telegram_id is not None:
        conn = get_connection()
        try:
            with conn:
                conn.execute("DELETE FROM feedback_buttons WHERE chat_id=? AND telegram_message_id=?",
                             (str(chat_id), telegram_id))
        finally:
            conn.close()


async def button_handler(update, context):
    action = update.callback_query.data
    if not is_authorized(update):
        await update.callback_query.answer()
        if action == "connect":
            logger.warning("Telegram Connect Discord button denied: private administrator chat required.")
        return
    if not action.startswith(("feedback:", "rulebulk:")) and action not in {
            "rules:add", "rules:edit", "rules:delete"}:
        await update.callback_query.answer()
    if action.startswith("rulebulk:"):
        state = context.user_data.get("bulk_ruleadd")
        if not state or state.get("stage") != "confirm" or time.monotonic() >= state["expires"]:
            context.user_data.pop("bulk_ruleadd", None)
            await update.callback_query.answer("This bulk rule preview expired. Start again with /ruleadd *.",
                                              show_alert=True)
            return
        if action == "rulebulk:cancel":
            context.user_data.pop("bulk_ruleadd", None)
            await update.callback_query.answer("Bulk rule entry cancelled.")
            await update.callback_query.edit_message_text("Bulk rule entry cancelled.")
            return
        if action != "rulebulk:save":
            await update.callback_query.answer("Unknown bulk rule action.", show_alert=True)
            return
        conn = get_connection()
        try:
            with conn:
                for category, weight, phrase in state["rules"]:
                    conn.execute("INSERT INTO support_rules(phrase,weight,exclusion,category) VALUES (?,?,0,?) "
                                 "ON CONFLICT(phrase) DO UPDATE SET weight=excluded.weight,exclusion=0,"
                                 "category=excluded.category,enabled=1", (phrase, weight, category))
        finally:
            conn.close()
        count = len(state["rules"])
        context.user_data.pop("bulk_ruleadd", None)
        await update.callback_query.answer(f"Saved {count} rules.")
        await update.callback_query.edit_message_text(f"Saved or updated {count} rules.")
    elif action.startswith("feedback:"):
        parts = action.split(":", 2)
        if len(parts) != 3 or parts[1] not in ("useful", "noise", "spam", "spamconfirm", "spamcancel"):
            await update.callback_query.answer("Invalid feedback button.", show_alert=True)
            return
        _, value, message_id = parts
        message = getattr(update.callback_query, "message", None)
        sent_at = getattr(message, "date", None)
        if sent_at and time.time() >= sent_at.timestamp() + BUTTON_TTL_SECONDS:
            await update.callback_query.answer("Feedback buttons expired.", show_alert=True)
            await remove_feedback_buttons(update.callback_query)
            return
        if value == "spam":
            await update.callback_query.answer("Confirm before marking this message as spam.")
            await update.callback_query.edit_message_reply_markup(reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("Confirm spam", callback_data=f"feedback:spamconfirm:{message_id}"),
                InlineKeyboardButton("Cancel", callback_data=f"feedback:spamcancel:{message_id}"),
            ]]))
            return
        if value == "spamcancel":
            await update.callback_query.answer("Spam marking cancelled.")
            await update.callback_query.edit_message_reply_markup(reply_markup=feedback_keyboard(message_id))
            return
        if value == "spamconfirm":
            value = "spam"
        conn = get_connection()
        try:
            result = save_feedback(conn, message_id, value)
        finally:
            conn.close()
        if result == "missing":
            await update.callback_query.answer("This alert is no longer available.", show_alert=True)
            return
        try:
            await update.callback_query.answer(
                "Feedback already saved." if result == "unchanged" else
                "Spam saved; this older alert cannot filter repeats." if result == "saved_spam_no_pattern" else
                "Spam saved. Matching repeats from this user will be hidden for 7 days." if value == "spam" else
                "Feedback saved.")
        except TelegramError:
            logger.warning("Could not acknowledge feedback callback.")
        await remove_feedback_buttons(update.callback_query)
    elif action in {"rules:add", "rules:edit", "rules:delete"}:
        if context.user_data.get("discord_setup"):
            await update.callback_query.answer("Finish or cancel Discord setup first.", show_alert=True)
            return
        steps = {"rules:add": "add_definition", "rules:edit": "edit_number",
                 "rules:delete": "delete_number"}
        prompts = {
            "rules:add": "Send a rule as `<category> <weight> <phrase>`, for example `problem 2 transaction stuck`. "
                         "You may also send `exclude <phrase>`. Use /cancel to stop.",
            "rules:edit": "Send the current rule number shown in /rules that you want to edit. Use /cancel to stop.",
            "rules:delete": "Send the current rule number shown in /rules that you want to delete. Use /cancel to stop.",
        }
        context.user_data["rule_manage"] = {
            "step": steps[action], "expires": time.monotonic() + RULE_MANAGE_TTL,
        }
        await update.callback_query.answer()
        await update.effective_message.reply_text(prompts[action])
    elif action == "connect":
        await connect(update, context)
    elif action == "addtoken":
        await addtoken(update, context)
    elif action == "accounts":
        await accounts(update, context)
    elif action == "accounts:close":
        message = update.effective_message
        await context.application.bot_data["server_lists"].close(message.chat_id, message.message_id)
    elif action == "rules:close":
        message = update.effective_message
        closed = await context.application.bot_data["server_lists"].close(message.chat_id, message.message_id)
        if not closed:
            await message.reply_text("Could not close the rules panel yet. I will retry automatically.")
    elif action == "rules":
        await rules(update, context)
    elif action == "report":
        await report(update, context)
    elif action.startswith("account:remove:"):
        account_id = action.rsplit(":", 1)[-1]
        record = next((item for item in context.application.bot_data["discord_session"].summaries()
                       if item["id"] == account_id), None)
        if not record:
            await update.effective_message.reply_text("That account is no longer connected.")
            return
        await update.effective_message.reply_text(
            f"Remove {record['username']}? This disconnects it and deletes its saved token. "
            "It does not leave servers. Support alert history stays in the database.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("Confirm removal", callback_data=f"account:confirm-remove:{account_id}"),
                InlineKeyboardButton("Cancel", callback_data="accounts"),
            ]]))
    elif action.startswith("account:confirm-remove:"):
        account_id = action.rsplit(":", 1)[-1]
        manager = context.application.bot_data["discord_session"]
        record = next((item for item in manager.summaries() if item["id"] == account_id), None)
        username = record["username"] if record else "Discord account"
        removed = await manager.remove(account_id)
        await update.effective_message.edit_text(
            f"Removed {username}. Support alert history was retained." if removed
            else "That account was already removed.")
    elif action == "status":
        await status(update, context)
    elif action == "servers:close":
        message = update.effective_message
        closed = await context.application.bot_data["server_lists"].close(message.chat_id, message.message_id)
        if not closed:
            await message.reply_text("Could not close the list yet. I will retry automatically.")
    elif action == "servers" or action.startswith("servers:"):
        try:
            page = int(action.split(":", 1)[1]) if ":" in action else 0
        except ValueError:
            page = 0
        await servers(update, context, page)
    elif action == "server-picker":
        await server_account_picker(update, context)
    elif action.startswith("server-page:"):
        _, account_id, page_value = (action.split(":", 2) + ["0"])[:3]
        try:
            page = int(page_value)
        except ValueError:
            page = 0
        account = next((item for item in context.application.bot_data["discord_session"].summaries()
                        if item["id"] == account_id), None)
        if not account:
            await update.effective_message.reply_text("That account is no longer available.")
            return
        entries = [{"guild": guild, "accounts": [account["username"]]} for guild in account["guilds"]]
        text, markup = server_entries_page(
            entries, page, f"{account['username']} servers", f"server-page:{account_id}"
        )
        await context.application.bot_data["server_lists"].show(update, text, markup)
    elif action.startswith("server-account:"):
        account_id = action.split(":", 1)[1]
        account = next((item for item in context.application.bot_data["discord_session"].summaries()
                        if item["id"] == account_id), None)
        if not account:
            await update.effective_message.reply_text("That account is no longer available.")
            return
        entries = [{"guild": guild, "accounts": [account["username"]]} for guild in account["guilds"]]
        text, markup = server_entries_page(
            entries, 0, f"{account['username']} servers", f"server-page:{account_id}"
        )
        await context.application.bot_data["server_lists"].show(update, text, markup)
    else:
        await update.effective_message.reply_text("Manual category setup is no longer needed. Use /start.")


async def setup_message(update, context):
    if not is_authorized(update):
        return
    if await handle_rule_management_message(update, context, update.effective_message.text or ""):
        return
    if await accept_bulk_rule_paste(update, context, update.effective_message.text or ""):
        return
    state = context.user_data.get("discord_setup")
    if not state:
        logger.info("Telegram setup message received without an active login; send /connect first.")
        await update.effective_message.reply_text("Use /connect to sign in or /status to check live monitoring.")
        return
    value = update.effective_message.text or ""
    step = state["step"]
    try:
        await update.effective_message.delete()
    except TelegramError:
        logger.warning("Could not delete a Telegram setup message.")
        if step == "token":
            clear_setup(context)
            await update.effective_message.reply_text(
                "I could not delete that message, so I did not use the token. Delete it manually and retry /addtoken."
            )
            return
        await update.effective_message.reply_text("I could not delete your setup message. Delete it from this chat.")
    if not state or time.monotonic() >= state["expires"]:
        clear_setup(context)
        await update.effective_message.reply_text("Setup expired. Use /connect again.")
        return
    logger.info("Discord setup input received: stage=%s (content omitted).", step)
    if step == "token":
        token = value.strip()
        if not token or len(token) > 2048 or any(character.isspace() for character in token):
            await update.effective_message.reply_text("That token format is not valid. Send the token again or /cancel.")
            return
        clear_setup(context)
        manager = context.application.bot_data["discord_session"]
        await update.effective_message.reply_text("Validating the Discord token...")
        try:
            if hasattr(manager, "add"):
                _account_id, username = await manager.add(token)
            else:
                username = await manager.connect(token)
        except DiscordConnectionError as error:
            logger.warning("Discord token setup failed: %s", error)
            await update.effective_message.reply_text(
                "The token could not be connected or saved. Check that it is valid, then use /addtoken again."
            )
            return
        except Exception as error:
            logger.error("Discord token setup failed: exception_type=%s", type(error).__name__)
            await update.effective_message.reply_text(
                "The token could not be connected. Check it and use /addtoken again."
            )
            return
        finally:
            token = ""
            value = ""
        await update.effective_message.reply_text(
            f"Added {username}. Live support matching is active across its readable servers."
        )
        return
    if step == "email":
        if "@" not in value or len(value) > 320:
            logger.info("Discord setup email format rejected; waiting for another email.")
            await update.effective_message.reply_text("Send a valid email address or /cancel.")
            return
        state.update(step="password", email=value.strip())
        logger.info("Discord setup: waiting for password.")
        await update.effective_message.reply_text("Send your Discord password.")
        return
    try:
        if step == "password":
            result = await login_request("login", {"login": state["email"], "password": value,
                                                    "undelete": False})
        elif step == "mfa":
            code = value.strip().replace("-", "")
            if not (len(code) == 6 and code.isdigit()) and not (len(code) == 8 and code.isalnum()):
                logger.info("Discord setup verification code format rejected; waiting for another code.")
                await update.effective_message.reply_text("Send a six-digit authenticator code or an eight-character backup code.")
                return
            method = "totp" if len(code) == 6 and code.isdigit() else "backup"
            result = await login_request(f"mfa/{method}", {"ticket": state["ticket"], "code": code})
        else:
            return
        if not state or time.monotonic() >= state["expires"]:
            clear_setup(context)
            await update.effective_message.reply_text("Setup expired. Use /connect again.")
            return
        if result.get("ticket"):
            state.pop("email", None)
            state.update(step="mfa", ticket=result["ticket"])
            logger.info("Discord setup: waiting for two-factor or backup code.")
            await update.effective_message.reply_text("Send your authenticator code or Discord backup code.")
            return
        if result.get("error"):
            logger.warning("Discord setup request unsuccessful: stage=%s retry_allowed=%s.",
                           step, bool(result.get("retry")))
            if not result.get("retry"):
                clear_setup(context)
            await update.effective_message.reply_text(result["error"])
            return
        clear_setup(context)
        await update.effective_message.reply_text("Signing in to Discord...")
        manager = context.application.bot_data["discord_session"]
        if hasattr(manager, "add"):
            _account_id, username = await manager.add(result["token"])
        else:
            username = await manager.connect(result["token"])
        result.clear()
        await update.effective_message.reply_text(
            f"Added {username}. Live support matching is active across its readable servers."
        )
    except DiscordConnectionError as error:
        logger.warning("Discord setup connection failed: %s", error)
        clear_setup(context)
        await update.effective_message.reply_text(str(error) + " Existing accounts remain unchanged. Use /accounts to review them.")
    except Exception as error:
        logger.error("Discord setup failed: stage=%s exception_type=%s", step, type(error).__name__)
        clear_setup(context)
        await update.effective_message.reply_text(
            "Discord setup could not finish. Check your login and connection, then use /connect again. "
            "Existing accounts remain unchanged."
        )


async def telegram_error_handler(update, context):
    # Exception strings and Update objects can contain credentials or token URLs.
    logger.error("Telegram update/polling failed: exception_type=%s (details omitted).",
                 type(context.error).__name__)


def register_handlers(application):
    application.add_error_handler(telegram_error_handler)
    for command, handler in (("start", start), ("connect", connect), ("addtoken", addtoken),
                             ("reconnect", reconnect),
                             ("cancel", cancel), ("status", status), ("report", report), ("feedback", feedback),
                             ("rules", rules), ("ruleadd", ruleadd), ("ruleexclude", ruleexclude),
                             ("ruledel", ruledel), ("threshold", threshold), ("ai", ai),
                             ("translations", translations),
                             ("lookback", lookback),
                             ("servers", servers), ("accounts", accounts),
                             ("server", server_account_picker)):
        application.add_handler(CommandHandler(command, handler))
    application.add_handler(CallbackQueryHandler(button_handler))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, setup_message))
