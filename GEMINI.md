# Project Rules — jade.mp Requiem Clan Bot

## Tech Stack
- **Python**: 3.12+ (developed in `.venv`)
- **Discord**: `discord.py==2.7.1` (slash commands via `app_commands`)
- **HTTP & Parsing**: `httpx`, `beautifulsoup4`
- **Database**: SQLite (`sqlite3` standard library)
- **Config**: `python-dotenv` (`.env`)
- **Testing**: `pytest`

## Engineering Guardrails
1. **Test-Driven Verification**: Always write `pytest` unit tests for new or modified logic and run `.venv/bin/pytest` after every change until all tests pass.
2. **No Hardcoded Secrets or IDs**: Never hardcode Discord tokens, UCP session cookies, channel IDs, or role IDs. Always load them from `.env` via `src/config.py`.
3. **Strict Separation of Concerns**: Keep layers decoupled in separate modules:
   - `src/scraper.py`: UCP fetching and HTML parsing only (no SQLite, no Discord imports).
   - `src/database.py`: SQLite schema and persistence only (no Discord imports).
   - `src/logic.py`: Snapshot deltas, IGN-to-Discord normalization/matching, and rank-up eligibility only (no Discord imports).
   - `src/config.py`, `src/main.py`, `src/cogs/`: Discord bot, slash commands, staff channel/role guards, and scheduled tasks.
4. **Small, Verifiable Phases**: Plan -> Build small -> Verify with tests -> Commit.

## UCP Data Notes (`ucp.jade.mp`)
- Fixture lives at `tests/fixtures/sample_ucp.html` (captured from `https://ucp.jade.mp/clans/48`, Requiem clan).
- Clan member table columns: `Player`, `Rank`, `Level`, `Joined`, `Deposited`.
- `Joined` cells carry an exact timestamp in the `title` attribute (e.g., `19 Dec 2026, 13:03`) alongside relative text (e.g., `last week`, `6 days ago`, `6 hours ago`).
- `Deposited` cells may show money (`$57,567,278`), money plus coins (`$57,567,278 · 86,291`), or an en-dash (`–`) for `$0`. Only the dollar amount counts toward `total_deposited`.
- Note: `ucp.jade.mp` is an Angular SPA, so Phase 4 live fetching should inspect whether the clan roster is served via an API endpoint or rendered HTML.
