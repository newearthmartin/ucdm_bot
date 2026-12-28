# AGENTS.md

## Project Overview

This repository is a Django 5.2 project for a Telegram bot that sends daily *A COURSE IN MIRACLES* workbook lessons. The active app is `lessons`; `ucdm_bot` contains Django project settings; `acim_workbook` contains lesson markdown content in `es` and `en`; `marto_python` is a local utility package used by the project.

The bot uses `python-telegram-bot` v22 async APIs, SQLite for local persistence, and secrets from `secrets.toml` or environment variables. User-facing bot text is in Spanish.

`acim_workbook` and `marto_python` are **git submodules** (separate repos, see `.gitmodules`). Changes inside them are committed in their own repos, not here. On a fresh clone run `git submodule update --init`.

## Important Paths

- `ucdm_bot/settings.py`: Django settings, Telegram/email secrets, database, logging.
- `lessons/models.py`: `Chat` model tracking Telegram chat state.
- `lessons/bot.py`: lesson sending logic, send cadence checks, Telegram message splitting.
- `lessons/bot_updates.py`: Telegram command handlers and conversation state.
- `lessons/bot_loop.py`: polling loop and periodic send-all loop.
- `lessons/workbook.py`: workbook file loading and day-to-lesson mapping.
- `acim_workbook/workbook_structure.json`: ordered lesson file groups.
- `acim_workbook/es`, `acim_workbook/en`: lesson markdown files.
- `marto_python/secrets.py`: secret loading helper.
- `fabfile.py` / `fabric.yml`: deployment via Fabric (re-exports `marto_python.fabfile_django`) to a remote host running a `ucdm` systemd service.

## Environment

- Python requirement is `>=3.13`.
- Dependencies are managed with `uv` and declared in `pyproject.toml` / `uv.lock`.
- Activate virtual environment before running commands with:

```bash
source .venv/bin/activate
```

## Secrets And Local State

Do not commit or print secret values. This project reads sensitive values from `secrets.toml` or environment variables (`DJANGO_SECRET_KEY`, `TELEGRAM_TOKEN`, `TELEGRAM_SECRET_TOKEN`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `PRODUCTION`, `WORKBOOK_LANGUAGE`). `db.sqlite3` holds real chat data; don't modify or delete it.

## Development Commands

- Run the bot polling loop locally only when Telegram credentials are configured:

```bash
./ucdm.py
```

ucdm.py has a shebang that specifies the django settings module

- Other commands:

```bash
./manage.py migrate        # apply migrations to db.sqlite3
./manage.py test lessons   # run this app's tests (plain `test` also loads marto_python, which fails to import)
./manage.py test lessons.tests.SomeTest.test_x   # single test
./ucdm_admin.sh            # runserver on :8000 for the Django admin
```

- There is no linter configured.

## Architecture

Single process, one asyncio loop (`ucdm.py` -> `lessons.bot_loop.run_bot_loop`) doing two things concurrently:

1. **Polling for commands**: `bot_updates.initialize_bot()` builds the `Application`, registers handlers, and stores the application/bot in module globals of `lessons/bot.py` (`bot_module.bot`). Functions in `bot.py` send through that global, so `initialize_bot()` must run before anything sends.
2. **Send loop**: `send_all_loop` calls `bot.try_send_all()` every 5 minutes. It selects `Chat.send_lesson=True` rows where `can_send_now` holds (not already sent today and hour 8-22 server time), re-reading each chat just before sending to it.

Command flow lives in `bot_updates.py` as `ConversationHandler`s (`/start`, `/modo`, `/idioma`, `/stop`) plus one-shot shortcuts (`/cal`, `/leccion`, `/lesson`, per-language shortcuts). `/leccion` or `/lesson` without a number calls `do_send_now` at once, at any hour and whether or not the lesson was already sent today; with a number it sets own mode from that lesson and also sends at once. `/cal`, `/es` and `/en` also send at once. All of these reply if the lesson could not be sent. Handlers that reply before sending change the `Chat` row through helpers in `bot.py` (`set_lesson_mode`, `set_language`, `set_send_lesson`), which reset `last_sent` and call `send_today_shortly` (3s delayed task) to send immediately instead of waiting for the loop.

Lesson selection (`bot.do_send_now`): calendar mode uses `workbook.get_day_lesson_number(today)`; otherwise `last_lesson_sent` if it was already sent today (repeat), else `last_lesson_sent + 1`, wrapping to 0 outside 0-364. `send_lesson` updates `last_sent`/`last_lesson_sent` after going through all texts of the day. On `Forbidden` (blocked, kicked) it sets `send_lesson=False` for that chat; `BadRequest`/`ChatMigrated` are logged and that text is skipped; any other `TelegramError` (e.g. timeouts) leaves the lesson unsent so the send loop retries it, which can repeat texts already delivered. `do_send_now` and `send_lesson` return whether the lesson was marked as sent.

Content: `workbook_structure.json` is a list indexed by 0-based day; each entry lists markdown files in `acim_workbook/<lang>/`. One day can be several files (intro/review days), each sent as separate message(s). Lesson text is Telegram legacy Markdown (`*bold*`, `_italic_`) sent with `ParseMode.MARKDOWN`, so unbalanced `*`/`_` makes Telegram reject the message.

## Coding Conventions

- Follow the existing compact Python style: small module-level async functions, single quotes, and minimal comments.
- Keep Telegram interaction code async. Use Django async ORM calls (`afirst`, `asave`, async iteration) in bot paths.
- Keep lesson numbers internally 0-based and user-facing lesson numbers 1-based.
- Respect Telegram's 4096-character message limit; use or update `split_for_telegram` instead of sending long text directly.
- Avoid changing workbook markdown content unless the task is specifically about lesson text or structure.
- Avoid broad refactors in `marto_python`; it is a shared local utility package and much of it is unrelated to this bot.
- Commit messages: no attribution lines (e.g. `Co-Authored-By`), and keep everything in one line when possible.

## Operational Notes

- Production-like behavior is controlled by `PRODUCTION=true` (it inverts `DEBUG`).
- `ucdm.py` sets `DJANGO_SETTINGS_MODULE=ucdm_bot.settings` and starts `lessons.bot_loop.run_bot_loop()`.
- The send loop checks every 5 minutes and sends lessons only between 08:00 and 23:00 local server time.
- Calendar mode maps January 1 to lesson 1 and clamps leap-year day 366 to lesson 365.
- Non-calendar mode advances from `Chat.last_lesson_sent`.

## Production Server

- Deployed on the `phoenix` host: `ssh phoenix`. App lives in `~/ucdm_bot`, logs go to `~/ucdm_bot/ucdm.log` (~100 MB; use `grep -a`, it contains binary bytes). Server time is America/Argentina/Buenos_Aires (-03).
- Log lines for a chat look like `<time> INFO lessons.bot_updates - chat_<telegram_id>[_<username>] - <event>`; grep by chat id to trace a user. `sqlite3` CLI is not installed there; read `db.sqlite3` with Python `sqlite3` in read-only mode (`file:db.sqlite3?mode=ro`).
- ERROR logs are emailed to the admins (`mail_admins` handler), e.g. `telegram.error.TimedOut` from handlers, through `bot_updates.on_error`. `Forbidden` (bot blocked or kicked) is only logged as a warning there.

## Known Code Caveats

- `lessons/bot_updates.py` references `LessonType.OWN`, but `LessonType` defines `FIRST`, `CALENDAR`, and `OTHER`. Be careful around this branch if editing lesson-mode flow.
- `lessons/workbook.py` caches workbook content process-wide by language and day. Tests that mutate workbook files need to clear `workbook_cache` and possibly `workbook_structure`.
- `bot.set_language` rewinds `last_lesson_sent` by 1 to resend the same lesson in non-calendar mode (marked FIXME); it is easy to get off by one.
