# Deployment & Clan Server Integration Guide

This guide covers:
1. How Rank 6–7 staff save and upload the UCP clan HTML file.
2. How to hide the bot from Rank 1–5 members and restrict it to the Rank 6–7 staff category.
3. How to deploy the bot 24/7 with hosted HTML report links and persistent SQLite storage.

---

## 1. How Staff Save the Clan HTML Page (Weekly Workflow)

> **Important:** `ucp.jade.mp` is an Angular app, so saving as *"Webpage, HTML Only"* saves an empty page without the member table.

1. Log into `https://ucp.jade.mp/clans/48` with a Requiem clan account (needed so deposit amounts are visible).
2. Wait until the clan member table finishes loading on screen.
3. Press **`Ctrl+S`** → choose **"Webpage, Complete"** → Save.
   - Your browser saves one `.html` file (`jade.mp - user control panel.html`) and a `_files/` folder.
   - **You only need the `.html` file** — you can ignore or delete the `_files/` folder.
4. In your staff channel, run:
   - `/report file:<upload the .html file> label:Week 1 Start`
   - The bot assigns a code (e.g. `RPT-0001`), records the timestamp & who created it, and posts a formatted Embed + HTML link into your dedicated report channel.
5. At the end of the week, upload a second HTML file with `/report` (gets `RPT-0002`), then run:
   - `/compare start_report:RPT-0001 end_report:RPT-0002 label:Week 1 Diff`
   - The bot posts the deposit difference summary + a filterable HTML link (with `Deposited > $0` and `$0 Deposited` filters).

---

## 2. Restricting the Bot to Rank 6–7 (Clan Server Integration)

To make the bot **completely invisible** to Rank 1–5 members while accessible across your Rank 6–7 category:

### A. Discord Server Permissions
1. Invite the bot with scopes **`bot`** + **`applications.commands`** and permissions:
   - `View Channels`, `Send Messages`, `Send Messages in Threads`, `Create Public Threads`, `Embed Links`, `Attach Files`, `Read Message History`.
2. Make sure the bot's role does **NOT** have `Administrator` and does **NOT** have `View Channels` globally on `@everyone` / public channels.
3. Edit your **Rank 6–7 Staff Category → Permissions**:
   - `@everyone`: `View Channel` = **Deny**
   - Rank 6 (`Co-leader`) & Rank 7 (`Leader`) roles: `View Channel` = **Allow**
   - Bot role (`Requiem Bot`): `View Channel`, `Send Messages`, `Embed Links`, `Attach Files`, `Create Public Threads`, `Send Messages in Threads` = **Allow**
   - Sync the channels inside that category with the category permissions.
4. Restrict Slash Command visibility in **Server Settings → Integrations → Requiem Bot**:
   - Under **Roles & Members**: Deny `@everyone`, Allow Rank 6 & Rank 7 roles.
   - Under **Channels**: Deny All Channels, Allow the channels inside your Rank 6–7 category.

### B. Bot `.env` Guard (Defense in Depth)
Enable Discord **Developer Mode** (User Settings → Advanced → Developer Mode) and copy:
- Server ID → `DISCORD_GUILD_ID`
- Rank 6–7 Category ID (right-click the category name) → `ALLOWED_STAFF_CATEGORIES`
- Dedicated Report Channel ID (Text Channel **or** Forum Channel inside that category) → `REPORT_OUTPUT_CHANNEL_ID`
- Rank 6 & Rank 7 role IDs or names → `STAFF_ROLE_IDS` / `STAFF_ROLE_NAMES`

```env
DISCORD_TOKEN=your_bot_token
DISCORD_GUILD_ID=your_clan_server_id
ALLOWED_STAFF_CATEGORIES=your_rank67_category_id
STAFF_ROLE_NAMES=Leader,Co-leader
REPORT_OUTPUT_CHANNEL_ID=your_dedicated_reports_channel_id
DATABASE_PATH=/app/data/clan.db
PUBLIC_BASE_URL=https://your-deployed-bot-domain
```

---

## 3. Deploying 24/7 (With Hosted HTML Links)

The repo includes a ready-to-run [Dockerfile](file:///mnt/e/Programming/jademp-requiem-bot/Dockerfile) that runs both the Discord bot and the built-in HTML web server (`/health`, `/reports/<token>`, `/comparisons/<token>`).

### Option A: Railway (Fastest GitHub Deploy)
1. Push your repo to GitHub (`git push origin main`).
2. Create a new project in Railway → **Deploy from GitHub repo** (auto-detects `Dockerfile`).
3. Add a **Persistent Volume** mounted at **`/app/data`** (critical so SQLite reports survive redeploys!).
4. Under **Settings → Networking**, click **Generate Domain** to get your HTTPS URL (e.g. `https://requiem-bot-production.up.railway.app`).
5. Under **Variables**, add all `.env` keys above, setting:
   - `DATABASE_PATH=/app/data/clan.db`
   - `PUBLIC_BASE_URL=https://requiem-bot-production.up.railway.app`
   *(Railway injects `PORT` automatically and the bot binds to it automatically.)*

### Option B: Fly.io / Render
- Same setup: deploy from `Dockerfile`, attach a persistent disk mounted at `/app/data`, expose port `8080` over HTTPS, and set `PUBLIC_BASE_URL` to your app's public HTTPS URL.

### Option C: Linux VPS (Docker or `systemd`)
With Docker:
```bash
docker build -t requiem-bot .
docker run -d --name requiem-bot --restart unless-stopped \
  --env-file .env \
  -p 8080:8080 \
  -v $(pwd)/data:/app/data \
  requiem-bot
```
Put Caddy or Nginx in front of port `8080` for HTTPS and set `PUBLIC_BASE_URL=https://reports.yourdomain.com`.
