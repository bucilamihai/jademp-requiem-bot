# Roadmap — jade.mp Requiem Clan Bot

Core workflow: **Plan -> Build small -> Verify with tests -> Commit.**

## Progress Overview
- [x] **Step 0** — Workspace Prep (`GEMINI.md`, sanitized UCP HTML fixture, `.venv`)
- [x] **Phase 1** — Repo Setup & HTML Parser (`src/scraper.py`, `tests/test_scraper.py`)
- [x] **Phase 2** — SQLite Database, Snapshots & Rank-Up Logic (`src/database.py`, `src/logic.py`, `tests/test_logic.py`)
- [x] **Phase 3** — Discord Bot & Staff Channel Guards (`src/config.py`, `src/cogs/clan.py`, `src/main.py`, `tests/test_bot.py`)
- [x] **Phase 4** — Live UCP Fetching & Weekly Schedule (`src/scraper.py`, `src/config.py`, `src/cogs/clan.py`, `src/main.py`, `tests/test_phase4.py`)

---

## Step 0: Prep Your Workspace — DONE
- [x] Create `GEMINI.md` in repo root with stack, test rules, secret guardrails, and module separation.
- [x] Save real UCP HTML page, sanitize it, and store at `tests/fixtures/sample_ucp.html` (raw browser save kept in gitignored `local_samples/`).
- [x] Create Python virtual environment at `.venv` and install dependencies.

---

## Phase 1: Repo Setup & HTML Parser — DONE (ready to commit)
- [x] Initial project structure (`src/`, `tests/`), `.gitignore`, `.env.example`, and `requirements.txt` (`discord.py==2.7.1`, `httpx`, `beautifulsoup4`, `python-dotenv`, `pytest`).
- [x] `src/scraper.py` with `Member(ign, rank, days, total_deposited)`, `parse_clan_members(html: str)`, and CLI entrypoint (`python -m src.scraper`).
- [x] `tests/test_scraper.py` covering real fixture (68 Requiem members), comma/dot/space number formatting, coin separation, dash (`–`) zero deposits, timestamp/relative days, and CLI output (**44 tests passing**).

**Verify & Commit:**
```bash
.venv/bin/pytest -v
.venv/bin/python -m src.scraper
git add . && git commit -m "Phase 1: project setup and UCP HTML parser"
```

---

## Phase 2: SQLite Database, Snapshots & Rank-Up Logic — NEXT
Run `/clear` in `agy` to start with a fresh context window, then prompt:

> Build `src/database.py` (SQLite) and `src/logic.py` with no Discord code yet. Include:
> 1. Tables for `snapshots` (period type: `start`/`end`/`manual`, timestamp, member rows), `member_overrides` (`ign -> discord_id`, plus `ignored_in_reports` flag), and `rank_rules` (configurable days + money per rank).
> 2. Delta calculation comparing two snapshots (marking members missing from the start snapshot as `NEW`, and skipping `ignored_in_reports` accounts).
> 3. Normalized IGN-to-Discord nickname matching (lowercase, stripping clan tags, with override table fallback).
> 4. Rank-up eligibility checker.
> Write comprehensive pytest tests in `tests/test_logic.py` and run them.

**Your check:** Review test cases to verify edge cases (new members, ignored bot account, rank-up thresholds) match Requiem clan rules. Commit when green:
```bash
git add . && git commit -m "Phase 2: SQLite database, snapshot deltas, and rank-up logic"
```

---

## Phase 3: Discord Bot & Staff Channel Guards
**Prep first:** Create the bot in Discord Developer Portal, enable **Server Members Intent**, invite it to your test server, and set `DISCORD_TOKEN` and `ALLOWED_STAFF_CHANNELS` in `.env`.

Run `/clear` in `agy`, then prompt:

> Build `src/config.py`, `src/main.py`, and `src/cogs/clan.py` using `discord.py` slash commands (`@app_commands.command` + `bot.tree.sync()`).
> 1. Add a strict check on every command verifying `interaction.channel_id in ALLOWED_STAFF_CHANNELS` and Leader/Co-leader role; reply with an ephemeral error if unauthorized.
> 2. Implement `/makesnapshot [type]`, `/raport [start_id] [end_id]`, `/sync-members`, `/rankups`, `/config-rank`, and `/import-text` (manual HTML/text paste fallback).
> 3. For now, wire `/makesnapshot` to read from `@tests/fixtures/sample_ucp.html` so I can test all commands end-to-end in Discord without hitting the live UCP.

**Your check:** Run `.venv/bin/python -m src.main`, test every slash command in Discord, and confirm commands are blocked outside the staff channel. Commit when working:
```bash
git add . && git commit -m "Phase 3: Discord bot, slash commands, and staff guards"
```

---

## Phase 4: Live UCP Fetching & Weekly Schedule
Run `/clear` in `agy`, then prompt:

> Update `src/scraper.py` to fetch the live UCP clan page using `httpx` with a session cookie from `.env` (plus a 5-minute in-memory cache and graceful error handling if the cookie expires). Add a `discord.ext.tasks` weekly scheduler in `src/main.py` for automatic start/end snapshots.

> **Note for Phase 4:** `ucp.jade.mp` is an Angular SPA (`<ucp-root>`), so inspect whether the clan roster is served via a JSON API endpoint or server-rendered HTML when wiring live fetching.

**Your check:** Test `/makesnapshot` against the live UCP, verify expired cookies produce a clean staff alert instead of crashing, and commit:
```bash
git add . && git commit -m "Phase 4: live UCP fetching and weekly snapshot scheduler"
```

---

## Useful WSL & Antigravity CLI Habits
- **Run tests:** `.venv/bin/pytest -v`
- **Inspect fixture parse:** `.venv/bin/python -m src.scraper`
- Use `/clear` between phases to keep the context window focused.
- Use `/rewind` or `/undo` to cleanly roll back both chat and file edits if needed.
- Switch `/model` to Gemini Carbon for stubborn bugs, then back to Gemini Neon for normal building.
