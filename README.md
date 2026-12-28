# IssueScan

IssueScan watches new messages received by connected Discord accounts and sends Telegram alerts for likely requests for help. It evaluates messages as Discord delivers them; it does not poll channel history in the background.

## Install

On an Ubuntu VPS, from the project directory:

```bash
sudo apt update
sudo apt install -y python3-venv
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
sudo python3 install_service.py
```

Configure `TELEGRAM_TOKEN` and `TELEGRAM_CHAT_ID` in `.env` (see `.env.example`). The Telegram chat ID also identifies the sole authorized administrator. Connect Discord accounts using `/connect` or `/addtoken` in that administrator's private Telegram chat.

The service installer creates or updates the `issuescan` systemd service. Use `sudo systemctl status issuescan --no-pager`, `sudo journalctl -u issuescan -f`, and `sudo systemctl restart issuescan` to manage it. Do not run two IssueScan instances against the same database.

## Matching rules

`/rules` lists the current rules with continuous position numbers and Add, Edit, and Delete buttons. Those positions are used by `/ruledel` and the panel's edit/delete prompts; they shift when rules are deleted. The panel closes after 10 minutes. Rules are grouped as `topic`, `problem`, `help`, `detail`, or `resolution`. Defaults include topic signals like `login` (1), problem signals like `can't` (2) and `error` (2), help requests like `need help` (3), details like `error code` (1), and resolution phrases like `fixed` (3). The default alert threshold is 3.

- `/ruleadd topic 1 login` adds or updates a topic signal.
- `/ruleadd problem 2 can't` adds or updates a problem signal.
- `/ruleadd help 2 can anyone help` adds or updates a help-request signal.
- `/ruleadd detail 1 error code` adds or updates a useful-detail signal.
- `/ruleadd resolution 3 works now` adds a phrase that reduces the score.
- `/ruleadd *` starts a bulk prompt. Paste one `/ruleadd ...` command per line; IssueScan previews the parsed rules and asks before saving (up to 100 lines).
- `/ruleadd 5 login` remains supported and treats the phrase as a topic signal.
- `/ruleexclude solved` suppresses alerts for messages containing that phrase.
- `/ruledel 3 8` deletes current list positions 3 and 8; `/ruledel all` deletes every configured rule.
- `/threshold 4` changes the score required to alert.
- `/threshold literal` alerts on any enabled rule match, including topic and detail rules; exclusions and resolved-issue suppression still apply. Use `/threshold 3` to return to scored mode.
- `/ai status` shows the AI classifier configuration; `/ai on` and `/ai off` enable or disable it.
- `/ai confidence 0.80` sets the minimum AI confidence required to alert (allowed range: 0.50-1.00).

Matching is case-insensitive and requires whole-word or whole-phrase boundaries. For each signal category, only its strongest matched weight contributes, so overlapping phrases do not inflate the score. Resolution weight is subtracted, and an exclusion phrase suppresses the alert. A bare topic such as `login` is informational and scores low; `can't log in` combines problem and topic signals, while a help request such as `can anyone help` adds another signal. Messages are classified as unresolved problems, help requests, informational mentions, resolved issues, or noise; scored mode alerts only on likely unresolved problems and help requests that reach the threshold. Literal mode alerts on any enabled matching rule, including topic or detail rules; exclusions and resolved issues remain suppressed.

## Automatic rule translation

With `AI_API_KEY` configured, a background worker translates existing enabled rules and new rules as they are added or edited. It requests a natural translation and up to one conversational variation per target language. Translations inherit the original rule's category, weight, and exclusion setting. Original rules remain unchanged.

Translations are cached in `data/bot.db` and matched locally against incoming messages. Translation requests contain rule phrases, not Discord messages. The separate optional AI classifier can still verify rule-matched messages as described below. Translation requires API requests and may use quota or incur charges on a billed project. Failed translations are retried after an hour; check `sudo journalctl -u issuescan -f` for progress.

Configure these in `.env` and restart IssueScan after changes:

```dotenv
RULE_TRANSLATION_ENABLED=on
RULE_TRANSLATION_LANGUAGES=es,fr,pt,de,ru,uk,ar,tr,hi,id,vi,zh,ja,ko,th
AI_TRANSLATION_MODEL=gemini-3.5-flash-lite
```

Also supported are `it`, `fa`, `pl`, and `tl`. Set `RULE_TRANSLATION_ENABLED=off` to disable translated matching and generation. Changing the language list or translation model regenerates translations. Matching uses phrase boundaries for spaced languages and substring matching for scripts commonly written without spaces. Translations can miss slang or produce overly broad matches, especially for exclusions; review alert quality when enabling them.

### Translation rate limits

The background worker spaces requests evenly and persists its usage and cooldown across restarts. Defaults are deliberately conservative.

```dotenv
RULE_TRANSLATION_RPM=5
RULE_TRANSLATION_REQUESTS_PER_DAY=100
RULE_TRANSLATION_INPUT_TPM=10000
```

The daily cap uses a rolling 24-hour window. Input tokens are estimated conservatively from the request size. Failed attempts also count. On rate limits or temporary failures, the worker backs off exponentially and honors the server's `Retry-After` header when supplied. Pending rules remain queued.

Check your project's actual limits in [AI Studio](https://aistudio.google.com/rate-limit) and leave headroom for other applications and the separate message classifier. These settings limit translation traffic only. Restart IssueScan after changing them.

The optional AI classifier verifies messages selected by the local rules. IssueScan sends a new non-bot text message to the AI service only when it matches an enabled topic, problem, help, or detail rule, or is a recognized follow-up to a recent rule-matched issue. Exclusion rules block it. Messages with no matching rule or related follow-up are not sent. A rule match is not proof of an issue: AI still decides whether it is an unresolved problem or help request. For a follow-up, AI receives the related message from the two-minute memory window; IssueScan does not save that context as history.

Set `AI_API_KEY` in `.env`, restart IssueScan, then use `/ai on`. The AI service returns a category and confidence, which IssueScan uses to decide whether to alert. The AI confidence setting takes precedence over `/threshold`, including literal mode. `/ai off` returns to local rule and score behavior. The free API tier has quotas and may use submitted content to improve its products; review the service's data terms before enabling it for server messages.

IssueScan keeps up to six recent messages per channel in memory for two minutes. A short follow-up such as `same here` can inherit the likely-issue context from a nearby message. This context is not saved as a conversation history. Each alert has `Useful issue`, `Not an issue`, and `Spam` buttons. The buttons disappear after a vote or 24 hours after delivery. Spam asks for confirmation; cancel restores the buttons. A confirmed spam vote hides repeats of the same normalized text from that author in that server for seven days. It does not ban the author or hide other users' messages. Older alerts without a complete message signature may not support repeat filtering.

Useful and Not an issue votes adjust future scoring for the same matched-rule combination by up to two points; in literal mode, a combination is suppressed after its negative votes exceed positive votes by at least two. Spam votes do not change broad rule scores. Feedback labels are retained with alert metadata for 30 days, and aggregate pattern counts are stored for learning. `/feedback [1-20]` shows recent labeled examples and common phrases. Automatic button expiry applies to alerts delivered after this feature is installed.

Use `/translations status` or `/translations` in the authorized private Telegram chat to see translation progress, pending retries, recent request counts, estimated input tokens, and cooldown. Viewing status makes no AI request.

Qualifying non-English alerts can include a `Translation` field below the original message. IssueScan checks language locally first, then uses the configured translation model when needed. It translates the displayed excerpt. Set `ALERT_ENGLISH_TRANSLATION=off` to disable this. If the API is unavailable or the shared translation budget is exhausted, the original alert is still delivered without a translation. Alert translations count toward the translation request and estimated input-token limits.

## Alerts and lookback

Alerts include server, channel, author, message link, matched phrases, score, and a short excerpt. Alert records retain only the message ID, metadata, matched phrases, excerpt, and timestamp. The durable event inbox temporarily holds incoming event payloads until processed; it is cleared after processing. Telegram delivery is queued with retry and deduplication. Delivery is at least once if a send outcome is ambiguous.

There is no automatic history scan. An administrator can explicitly run `/lookback [hours]` to inspect up to 25 recent messages in each of up to 100 readable text or announcement channels per connected account (6 hours by default, maximum 24 hours). Existing message IDs are deduplicated against prior alerts. This can take time because Discord REST requests are rate limited.

`/report [hours]` summarizes activity from the last 24 hours by default (maximum 168). It counts all processed guild messages for active-server totals, then separately reports likely support requests that matched the rules, including type, recent excerpts, and links, plus recent alert feedback totals. Message IDs and flagged issue details are retained for 30 days to keep activity counts accurate across duplicate gateway events; full message bodies are not retained.

Only messages delivered to the connected account by Discord can be matched live. Access depends on that account's channel permissions and Discord gateway configuration. Message content is required for text matching.

## Local data

`data/bot.db` stores matching rules, alert metadata, temporary gateway events, Telegram delivery state, and expiring server-list records. Keep it when updating the service. Discord session tokens are stored in `data/discord_accounts.json` with restricted permissions where supported; protect that file and its backups as credentials.

The service uses `websockets`, `python-telegram-bot`, `python-dotenv`, and `httpx` from `requirements.txt`.
