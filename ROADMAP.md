# Roadmap — jade.mp Requiem Clan Bot (Focused v2)

Core workflow: **Plan -> Build small -> Verify with tests -> Commit.**

## Scope
Streamlined with the clan leader to focus on three core priorities:
1. **24/7 Deployment** — Always-on Discord bot + built-in HTTP server for hosted HTML reports (`Dockerfile` + persistent SQLite volume).
2. **Rank 6–7 Server Integration** — Bot restricted to the Leader / Co-leader roles and dedicated staff category (channels + category ID guard + Discord Integration permissions).
3. **HTML Weekly Reports & Deposit Diffs** — Staff upload the saved UCP clan `.html` page; the bot posts a rich Embed + hosted HTML link to a dedicated report channel (Text or Forum) and computes deposit differences between any two reports by code (`RPT-0001`, `RPT-0002`).

## Progress Overview
- [x] **Step 0 & Phase 1** — Workspace Prep & UCP HTML Parser (`src/scraper.py`, `tests/test_scraper.py`)
- [x] **Phase 2** — SQLite Database & Delta Logic (`src/database.py`, `src/logic.py`, `tests/test_logic.py`)
- [x] **Phase 3** — Focused Report Workflow, Category Guards & Built-in HTML Web Server (`src/web.py`, `src/config.py`, `src/cogs/clan.py`, `src/main.py`)
- [x] **Phase 4** — 24/7 Deployment (`Dockerfile`, `.dockerignore`, `DEPLOY.md`)

---

## Staff Commands (Rank 6–7 Only)
| Command | Purpose |
| --- | --- |
| `/report <file> [label]` | Upload saved UCP clan `.html` file → stores report (`RPT-0001`), posts rich Embed + HTML link to the dedicated report channel. |
| `/compare <start_report> <end_report> [label]` | Compare two reports by code/ID (e.g. `RPT-0001` & `RPT-0002`) → computes deposited money difference, new/left members, and posts rich Embed + HTML diff link. |
| `/reports [limit]` | List recent saved reports with codes, dates, authors, and links. |
| `/ignore-member <ign> <ignored>` | Exclude/include an IGN (e.g. clan bot/alt) in comparison reports. |

## Saving the Clan HTML File from `ucp.jade.mp`
- Log into `https://ucp.jade.mp/clans/48` with a Requiem clan account (required so deposit amounts are visible).
- Press `Ctrl+S` and choose **"Webpage, Complete"** (not "HTML Only", because `ucp.jade.mp` is an Angular SPA and "HTML Only" saves an empty shell).
- Upload **only** the single `.html` file (`jade.mp - user control panel.html`) to `/report` — the accompanying `_files/` folder is not needed.

## Useful Commands
- **Run tests:** `.venv/bin/pytest -v`
- **Run bot locally:** `.venv/bin/python -m src.main`
- **Inspect fixture parse:** `.venv/bin/python -m src.scraper`
