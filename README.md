# OSRS Clan Boss Points Bot — Reusable Template

An independently hosted Discord bot for an OSRS clan. Each clan runs its own Discord application, Wise Old Man group, Railway service, environment variables, and SQLite database.

## Features

- Polls the Wise Old Man group bulk Hiscores snapshot.
- Awards points for positive boss KC increases using `config.json`.
- Establishes a baseline on first observation; historical KC is **not** awarded.
- Permanent point totals and an event history in SQLite.
- `/link`, `/points`, `/leaderboard`, and `/bosskills`.
- `/setlogchannel` for point announcements.
- `/setleaderboard` and `/refreshleaderboard` for an automatically edited leaderboard post.
- `/sync` to manually poll and update linked names.
- `/admin_adjust` to add or remove a member's points.
- `/syncnicknames` to update linked members to `OSRSName | 1,234`.
- SQLite persistence when deployed with a Railway Volume.

## 1. Create your Discord application

1. Go to <https://discord.com/developers/applications> and create an application.
2. Open **Bot**, create/reset the bot token, and copy it privately. Never commit the token to GitHub or share it.
3. In **OAuth2 → URL Generator**, select `bot` and `applications.commands`.
4. Grant View Channels, Send Messages, Embed Links, Read Message History, and (if using nickname syncing) Manage Nicknames.
5. Invite the bot to your own Discord server. For nickname syncing, place the bot role above the members it should rename. Discord server owners and members with a higher role cannot be renamed by the bot.

## 2. Create your Wise Old Man group

1. Create or use your clan group at <https://wiseoldman.net/>.
2. Add/verify your clan members in that group.
3. Copy the numeric group ID from the group page URL.

## 3. Configure the bot

1. Edit `config.json` and change `clan_name`.
2. Review the `bosses` object and adjust points per kill if you want a different scoring system. The keys must match Wise Old Man metric names.
3. Copy `.env.example` values into your host's environment-variable settings. At minimum set:
   - `DISCORD_TOKEN` — your own bot token.
   - `WOM_GROUP_ID` — your own Wise Old Man group ID.
   - `DISCORD_GUILD_ID` — your own Discord server ID (recommended).
4. Optional: set `CLAN_NAME`, `POLL_MINUTES` (minimum 15), and `DATABASE_PATH`.

Do not put real secrets in `.env.example` or commit a real `.env` file.

## 4. Deploy on Railway

1. Create a private GitHub repository and upload the project files.
2. Create a Railway project and deploy from that repository.
3. Add the environment variables above in the Railway service's **Variables** tab.
4. Add a Railway Volume to the bot service and set its mount path to `/app/data`.
5. Set `DATABASE_PATH` to `/app/data/points.db`.
6. Confirm the start command is `python bot.py` (the included Procfile uses `worker: python bot.py`).
7. Check deployment logs for a successful Discord login and a successful initial Wise Old Man sync.

## 5. First sync and important KC behaviour

The first successful poll records the current KC as the baseline and does not award those existing kills. Later positive KC differences award points. This avoids granting points for a player's entire historical account KC. Wise Old Man data refresh timing controls when new kills become visible; this is not live kill-event tracking.

Once the first poll has completed, members can use `/link` with the exact OSRS name in the Wise Old Man group. Admins can then run `/sync`, configure `/setlogchannel` and `/setleaderboard`, and optionally run `/syncnicknames`.

## Slash commands

| Command | Purpose |
|---|---|
| `/link` | Link Discord account to OSRS account |
| `/points` | View your permanent points |
| `/leaderboard` | Display top 15 members |
| `/bosskills` | View recorded boss KC |
| `/sync` | Admin: poll Wise Old Man and sync nicknames/leaderboard |
| `/setlogchannel` | Admin: choose points announcement channel |
| `/setleaderboard` | Admin: create automatic leaderboard message |
| `/refreshleaderboard` | Admin: refresh leaderboard now |
| `/admin_adjust` | Admin: manually adjust linked member points |
| `/syncnicknames` | Admin: update linked member nicknames |

## Data and isolation

Every clan must use its own bot token, Wise Old Man group ID, Discord server ID, Railway service, and database volume. Do not share a database between clans. Keep the Railway Volume mounted at `/app/data`; deleting it deletes the stored points and KC history. Back up the database before making infrastructure changes.
