
import os
import json
import logging
import sqlite3
from datetime import datetime, timezone

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("osrs-boss-points")

ROOT = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.getenv("DATABASE_PATH", os.path.join(ROOT, "boss_points.sqlite3"))
os.makedirs(os.path.dirname(DB_PATH) or ROOT, exist_ok=True)
CONFIG_PATH = os.path.join(ROOT, "config.json")
WOM_BASE = "https://api.wiseoldman.net/v2"

with open(CONFIG_PATH, "r", encoding="utf-8") as f:
    CONFIG = json.load(f)

BOSS_POINTS = CONFIG["bosses"]
GROUP_ID = os.getenv("WOM_GROUP_ID", "").strip()
TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
POLL_MINUTES = max(15, int(os.getenv("POLL_MINUTES", "30")))
GUILD_ID = os.getenv("DISCORD_GUILD_ID", "").strip()
CLAN_NAME = os.getenv("CLAN_NAME", CONFIG.get("clan_name", "Your Clan")).strip() or "Your Clan"

if not TOKEN:
    raise RuntimeError("Set DISCORD_TOKEN in your environment.")
if not GROUP_ID.isdigit():
    raise RuntimeError("Set WOM_GROUP_ID to the numeric ID of your Wise Old Man group.")
if not BOSS_POINTS:
    raise RuntimeError("The bosses list in config.json is empty.")

def connect():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    with connect() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS wom_players (
            player_id INTEGER PRIMARY KEY,
            username TEXT NOT NULL,
            display_name TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS discord_links (
            discord_id INTEGER PRIMARY KEY,
            player_id INTEGER UNIQUE NOT NULL,
            linked_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS kc_snapshots (
            player_id INTEGER NOT NULL,
            metric TEXT NOT NULL,
            kc INTEGER NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (player_id, metric)
        );
        CREATE TABLE IF NOT EXISTS points (
            discord_id INTEGER PRIMARY KEY,
            total INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS point_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            discord_id INTEGER NOT NULL,
            player_id INTEGER,
            metric TEXT NOT NULL,
            boss_name TEXT NOT NULL,
            kills INTEGER NOT NULL DEFAULT 0,
            points INTEGER NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """)

def norm(value):
    return "".join(str(value).lower().split())

async def wom_get(session, path):
    headers = {"User-Agent": "OSRSClanBossPoints/1.0 (Discord clan bot)"}
    async with session.get(f"{WOM_BASE}{path}", headers=headers, timeout=30) as resp:
        if resp.status == 429:
            raise RuntimeError("Wise Old Man rate limit reached. Try again later.")
        resp.raise_for_status()
        return await resp.json()

def get_log_channel_id():
    with connect() as con:
        row = con.execute("SELECT value FROM settings WHERE key='log_channel_id'").fetchone()
        return int(row["value"]) if row else None

async def announce(bot, message):
    channel_id = get_log_channel_id()
    if not channel_id:
        return
    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except Exception:
            log.exception("Could not fetch configured announcement channel")
            return
    try:
        await channel.send(message)
    except Exception:
        log.exception("Could not send points announcement")


def get_setting(key):
    with connect() as con:
        row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None


def save_setting(key, value):
    with connect() as con:
        con.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value))
        )
        con.commit()


def build_leaderboard_embed():
    with connect() as con:
        rows = con.execute(
            """SELECT l.discord_id, w.username, COALESCE(p.total,0) AS total
               FROM discord_links l
               JOIN wom_players w ON w.player_id=l.player_id
               LEFT JOIN points p ON p.discord_id=l.discord_id
               ORDER BY total DESC, w.username COLLATE NOCASE ASC LIMIT 15"""
        ).fetchall()

    if not rows:
        description = "No linked members yet. Use `/link` to join the leaderboard."
    else:
        medals = ["🥇", "🥈", "🥉"]
        lines = []
        for i, row in enumerate(rows, start=1):
            rank = medals[i - 1] if i <= 3 else f"`{i}.`"
            lines.append(
                f"{rank} **{row['username']}** | {int(row['total']):,} "
                f"(<@{row['discord_id']}>)"
            )
        description = "\n".join(lines)

    embed = discord.Embed(
        title=f"🍺 {CLAN_NAME} — Boss Points",
        description=description,
        color=discord.Color.gold()
    )
    embed.set_footer(text=f"{CLAN_NAME} standings • Points never reset")
    embed.timestamp = datetime.now(timezone.utc)
    return embed


async def refresh_leaderboard(bot):
    """Edit the configured leaderboard message, creating it if it no longer exists."""
    channel_id = get_setting("leaderboard_channel_id")
    if not channel_id:
        return False

    try:
        channel = bot.get_channel(int(channel_id)) or await bot.fetch_channel(int(channel_id))
        message_id = get_setting("leaderboard_message_id")
        embed = build_leaderboard_embed()

        if message_id:
            try:
                message = await channel.fetch_message(int(message_id))
                await message.edit(embed=embed)
                return True
            except discord.NotFound:
                log.warning("Saved leaderboard message was deleted; creating a replacement.")

        message = await channel.send(embed=embed)
        save_setting("leaderboard_message_id", message.id)
        return True
    except (discord.Forbidden, discord.HTTPException, ValueError):
        log.exception("Could not refresh the automatic leaderboard.")
        return False

async def poll_group(bot, announce_changes=True):
    """Fetch one bulk group snapshot; award only positive KC deltas after baseline."""
    async with aiohttp.ClientSession() as session:
        rows = await wom_get(session, f"/groups/{GROUP_ID}/bulk-hiscores")

    now = datetime.now(timezone.utc).isoformat()
    awards = []
    baseline_count = 0

    with connect() as con:
        for row in rows:
            player = row.get("player") or {}
            snapshot = row.get("data") or {}
            stats = (snapshot.get("data") or {})
            bosses = stats.get("bosses") or {}
            player_id = player.get("id")
            username = player.get("username") or ""
            display_name = player.get("displayName") or username
            if not player_id or not username:
                continue

            con.execute(
                """INSERT INTO wom_players(player_id, username, display_name)
                   VALUES(?,?,?)
                   ON CONFLICT(player_id) DO UPDATE SET
                   username=excluded.username, display_name=excluded.display_name""",
                (int(player_id), username, display_name)
            )

            link = con.execute(
                "SELECT discord_id FROM discord_links WHERE player_id=?",
                (int(player_id),)
            ).fetchone()

            for metric, stat in bosses.items():
                if metric not in BOSS_POINTS:
                    continue
                try:
                    current_kc = int(stat.get("kills", -1))
                except (TypeError, ValueError):
                    continue
                if current_kc < 0:
                    continue

                previous = con.execute(
                    "SELECT kc FROM kc_snapshots WHERE player_id=? AND metric=?",
                    (int(player_id), metric)
                ).fetchone()

                if previous is None:
                    # First observation is a baseline: never award historic KC.
                    con.execute(
                        "INSERT INTO kc_snapshots(player_id,metric,kc,updated_at) VALUES(?,?,?,?)",
                        (int(player_id), metric, current_kc, now)
                    )
                    baseline_count += 1
                    continue

                old_kc = int(previous["kc"])
                delta = current_kc - old_kc
                con.execute(
                    "UPDATE kc_snapshots SET kc=?, updated_at=? WHERE player_id=? AND metric=?",
                    (current_kc, now, int(player_id), metric)
                )

                # KC decreases/resets never subtract points or create negative awards.
                if delta <= 0 or not link:
                    continue

                discord_id = int(link["discord_id"])
                cfg = BOSS_POINTS[metric]
                points_per_kill = int(cfg["points"])
                earned = delta * points_per_kill
                con.execute(
                    """INSERT INTO points(discord_id,total) VALUES(?,?)
                       ON CONFLICT(discord_id) DO UPDATE SET total=total+excluded.total""",
                    (discord_id, earned)
                )
                con.execute(
                    """INSERT INTO point_events
                       (discord_id,player_id,metric,boss_name,kills,points,created_at)
                       VALUES(?,?,?,?,?,?,?)""",
                    (discord_id, int(player_id), metric, cfg["name"], delta, earned, now)
                )
                awards.append({
                    "discord_id": discord_id,
                    "username": display_name,
                    "boss": cfg["name"],
                    "kills": delta,
                    "points": earned
                })
        con.commit()

    if announce_changes:
        for award in awards:
            await announce(
                bot,
                f"🍺 **{award['username']}** earned **+{award['points']} points** "
                f"for **{award['kills']} {award['boss']}** kill(s)! "
                f"<@{award['discord_id']}>"
            )
    return len(awards), baseline_count


def target_guild(bot):
    """Return configured server, or the only server the bot belongs to."""
    if GUILD_ID.isdigit():
        return bot.get_guild(int(GUILD_ID))
    if len(bot.guilds) == 1:
        return bot.guilds[0]
    if len(bot.guilds) > 1:
        log.warning("Set DISCORD_GUILD_ID because the bot is in multiple servers.")
    return None


async def update_member_nickname(guild, discord_id, osrs_name, total):
    """Set a linked member's nickname to 'PlayerName | 1,234'."""
    try:
        member = guild.get_member(int(discord_id))
        if member is None:
            member = await guild.fetch_member(int(discord_id))
        if member.id == guild.owner_id or member.bot:
            return False
        suffix = f" | {int(total):,}"
        nickname = f"{osrs_name[:max(1, 32 - len(suffix))]}{suffix}"
        if member.nick == nickname:
            return True
        await member.edit(nick=nickname, reason=f"{CLAN_NAME} PVM points leaderboard sync")
        return True
    except discord.NotFound:
        log.info("Linked Discord member %s is no longer in the server.", discord_id)
    except discord.Forbidden:
        log.warning(
            "Cannot change nickname for Discord member %s. Check Manage Nicknames "
            "permission and make sure the bot's role is above that member's roles.",
            discord_id
        )
    except discord.HTTPException:
        log.exception("Discord rejected nickname update for member %s.", discord_id)
    return False


async def sync_all_nicknames(bot):
    """Synchronise nicknames for all members who linked an OSRS account."""
    guild = target_guild(bot)
    if guild is None:
        log.warning("Nickname sync skipped: no target server. Set DISCORD_GUILD_ID in Railway.")
        return 0
    with connect() as con:
        rows = con.execute(
            """SELECT l.discord_id, w.username, COALESCE(p.total, 0) AS total
               FROM discord_links l
               JOIN wom_players w ON w.player_id=l.player_id
               LEFT JOIN points p ON p.discord_id=l.discord_id"""
        ).fetchall()
    updated = 0
    for row in rows:
        if await update_member_nickname(guild, row["discord_id"], row["username"], row["total"]):
            updated += 1
    log.info("Nickname sync complete: %s of %s linked members processed.", updated, len(rows))
    return updated


class OldCrowBot(commands.Bot):
    async def setup_hook(self):
        init_db()
        if GUILD_ID.isdigit():
            guild = discord.Object(id=int(GUILD_ID))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()
        poll_loop.start()

    async def close(self):
        if poll_loop.is_running():
            poll_loop.cancel()
        await super().close()

intents = discord.Intents.default()
bot = OldCrowBot(command_prefix="!", intents=intents)

@tasks.loop(minutes=POLL_MINUTES)
async def poll_loop():
    try:
        awards, baselines = await poll_group(bot)
        log.info("WOM poll complete: %s awards; %s baseline values.", awards, baselines)
        await sync_all_nicknames(bot)
        await refresh_leaderboard(bot)
    except Exception:
        log.exception("Scheduled Wise Old Man poll failed")

@poll_loop.before_loop
async def before_poll():
    await bot.wait_until_ready()
    # First successful poll establishes the starting baseline.
    try:
        awards, baselines = await poll_group(bot, announce_changes=False)
        log.info("Initial sync complete: %s awards; %s baseline values.", awards, baselines)
        await sync_all_nicknames(bot)
        await refresh_leaderboard(bot)
    except Exception:
        log.exception("Initial Wise Old Man sync failed")

def is_admin(interaction: discord.Interaction):
    return interaction.user.guild_permissions.manage_guild or interaction.user.guild_permissions.administrator

@bot.tree.command(name="link", description="Link your Discord account to your OSRS name in the clan WOM group.")
@app_commands.describe(rs_name="Your exact OSRS username as shown on Wise Old Man")
async def link(interaction: discord.Interaction, rs_name: str):
    await interaction.response.defer(ephemeral=True)
    wanted = norm(rs_name)
    with connect() as con:
        matches = con.execute("SELECT player_id, username FROM wom_players").fetchall()
        found = next((r for r in matches if norm(r["username"]) == wanted), None)
        if not found:
            await interaction.followup.send(
                f"I couldn't find that name in the latest {CLAN_NAME} Wise Old Man group snapshot. "
                "Check the spelling, make sure the account is in the group, and ask an admin to run `/sync`.",
                ephemeral=True
            )
            return
        con.execute(
            "INSERT INTO discord_links(discord_id,player_id,linked_at) VALUES(?,?,?) "
            "ON CONFLICT(discord_id) DO UPDATE SET player_id=excluded.player_id, linked_at=excluded.linked_at",
            (interaction.user.id, int(found["player_id"]), datetime.now(timezone.utc).isoformat())
        )
        con.commit()
        points_row = con.execute(
            "SELECT total FROM points WHERE discord_id=?", (interaction.user.id,)
        ).fetchone()
        current_total = int(points_row["total"]) if points_row else 0
    await interaction.followup.send(f"🍺 Linked your Discord account to **{found['username']}**.", ephemeral=True)
    if interaction.guild is not None:
        await update_member_nickname(
            interaction.guild, interaction.user.id, found["username"], current_total
        )

@bot.tree.command(name="points", description="Check your permanent clan boss points.")
async def points(interaction: discord.Interaction):
    with connect() as con:
        link_row = con.execute(
            "SELECT p.total, w.username FROM discord_links l "
            "LEFT JOIN points p ON p.discord_id=l.discord_id "
            "JOIN wom_players w ON w.player_id=l.player_id WHERE l.discord_id=?",
            (interaction.user.id,)
        ).fetchone()
    if not link_row:
        await interaction.response.send_message("Link your OSRS account first with `/link`.", ephemeral=True)
        return
    total = int(link_row["total"] or 0)
    await interaction.response.send_message(
        f"🍺 **{link_row['username']}** has **{total:,} permanent boss points**.", ephemeral=True
    )

@bot.tree.command(name="leaderboard", description="Show the permanent clan boss points leaderboard.")
async def leaderboard(interaction: discord.Interaction):
    with connect() as con:
        rows = con.execute(
            """SELECT l.discord_id, w.username, COALESCE(p.total,0) AS total
               FROM discord_links l
               JOIN wom_players w ON w.player_id=l.player_id
               LEFT JOIN points p ON p.discord_id=l.discord_id
               ORDER BY total DESC, w.username COLLATE NOCASE ASC LIMIT 15"""
        ).fetchall()
    if not rows:
        await interaction.response.send_message("No linked members yet. Use `/link` to join the leaderboard.")
        return
    medals = ["🥇", "🥈", "🥉"]
    lines = []
    for i, row in enumerate(rows, start=1):
        medal = medals[i-1] if i <= 3 else f"`{i}.`"
        lines.append(f"{medal} **{row['username']}** | {int(row['total']):,} (<@{row['discord_id']}>)")
    embed = discord.Embed(
        title=f"🍺 {CLAN_NAME} — Boss Points",
        description="\n".join(lines),
        color=discord.Color.gold()
    )
    embed.set_footer(text=f"{CLAN_NAME} standings • Points never reset")
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="bosskills", description="Show your recorded boss kill counts.")
async def bosskills(interaction: discord.Interaction):
    with connect() as con:
        link_row = con.execute("SELECT player_id FROM discord_links WHERE discord_id=?", (interaction.user.id,)).fetchone()
        if not link_row:
            await interaction.response.send_message("Link your OSRS account first with `/link`.", ephemeral=True)
            return
        rows = con.execute(
            "SELECT metric,kc FROM kc_snapshots WHERE player_id=? AND metric IN (%s) ORDER BY kc DESC"
            % ",".join("?" for _ in BOSS_POINTS),
            (int(link_row["player_id"]), *BOSS_POINTS.keys())
        ).fetchall()
    if not rows:
        await interaction.response.send_message("No boss stats have been recorded for your account yet.", ephemeral=True)
        return
    lines = []
    for row in rows[:20]:
        cfg = BOSS_POINTS[row["metric"]]
        lines.append(f"**{cfg['name']}** — {int(row['kc']):,} KC · {cfg['points']} pts/kill")
    embed = discord.Embed(title="📜 Your Boss KC", description="\n".join(lines), color=discord.Color.blurple())
    await interaction.response.send_message(embed=embed, ephemeral=True)

@bot.tree.command(name="setlogchannel", description="Set the channel for automatic boss point announcements (admins).")
@app_commands.describe(channel="Channel where points announcements should appear")
async def setlogchannel(interaction: discord.Interaction, channel: discord.TextChannel):
    if not is_admin(interaction):
        await interaction.response.send_message("You need Manage Server permission.", ephemeral=True)
        return
    with connect() as con:
        con.execute(
            "INSERT INTO settings(key,value) VALUES('log_channel_id',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(channel.id),)
        )
        con.commit()
    await interaction.response.send_message(f"🍺 Point announcements will be posted in {channel.mention}.", ephemeral=True)

@bot.tree.command(name="setleaderboard", description="Set the channel for the automatically updating PVM leaderboard (admins).")
@app_commands.describe(channel="Channel where the permanent leaderboard message should stay")
async def setleaderboard(interaction: discord.Interaction, channel: discord.TextChannel):
    if not is_admin(interaction):
        await interaction.response.send_message("You need Manage Server permission.", ephemeral=True)
        return

    save_setting("leaderboard_channel_id", channel.id)
    save_setting("leaderboard_message_id", "")
    await interaction.response.defer(ephemeral=True)
    success = await refresh_leaderboard(bot)
    if success:
        await interaction.followup.send(
            f"🍺 Automatic PVM leaderboard set up in {channel.mention}. "
            "I'll edit this same message after each automatic points sync.",
            ephemeral=True
        )
    else:
        await interaction.followup.send(
            "I saved the channel, but couldn't post the leaderboard. "
            "Check that I have View Channel, Send Messages, and Embed Links permissions.",
            ephemeral=True
        )


@bot.tree.command(name="refreshleaderboard", description="Manually refresh the automatic PVM leaderboard (admins).")
async def refreshleaderboard_command(interaction: discord.Interaction):
    if not is_admin(interaction):
        await interaction.response.send_message("You need Manage Server permission.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    success = await refresh_leaderboard(bot)
    await interaction.followup.send(
        "Leaderboard refreshed." if success else
        "Couldn't refresh it. Run `/setleaderboard` first and check the bot's channel permissions.",
        ephemeral=True
    )


@bot.tree.command(name="sync", description="Fetch the latest saved Wise Old Man group stats (admins).")
async def sync(interaction: discord.Interaction):
    if not is_admin(interaction):
        await interaction.response.send_message("You need Manage Server permission.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        awards, baselines = await poll_group(bot)
        nicknames = await sync_all_nicknames(bot)
        await refresh_leaderboard(bot)
        await interaction.followup.send(
            f"Sync complete. New award events: **{awards}**. New baseline values: **{baselines}**. "
            f"Nickname sync processed **{nicknames}** linked members.\n"
            "This reads the latest saved Wise Old Man snapshot; it does not force an OSRS Hiscores refresh.",
            ephemeral=True
        )
    except Exception as exc:
        await interaction.followup.send(f"Sync failed: `{exc}`", ephemeral=True)

@bot.tree.command(name="admin_adjust", description="Add or remove permanent points from a member (admins).")
@app_commands.describe(member="Discord member", amount="Positive to add, negative to remove", reason="Reason for adjustment")
async def admin_adjust(interaction: discord.Interaction, member: discord.Member, amount: int, reason: str):
    if not is_admin(interaction):
        await interaction.response.send_message("You need Manage Server permission.", ephemeral=True)
        return
    with connect() as con:
        linked = con.execute("SELECT player_id FROM discord_links WHERE discord_id=?", (member.id,)).fetchone()
        if not linked:
            await interaction.response.send_message("That member must link an OSRS account first.", ephemeral=True)
            return
        con.execute(
            "INSERT INTO points(discord_id,total) VALUES(?,0) "
            "ON CONFLICT(discord_id) DO NOTHING",
            (member.id,)
        )
        con.execute(
            "UPDATE points SET total=MAX(0,total+?) WHERE discord_id=?",
            (amount, member.id)
        )
        con.execute(
            "INSERT INTO point_events(discord_id,player_id,metric,boss_name,kills,points,created_at) "
            "VALUES(?,?,'admin_adjustment',?,0,?,?)",
            (member.id, int(linked["player_id"]), reason[:100], amount, datetime.now(timezone.utc).isoformat())
        )
        con.commit()
        current = con.execute("SELECT total FROM points WHERE discord_id=?", (member.id,)).fetchone()["total"]
    await refresh_leaderboard(bot)
    await interaction.response.send_message(
        f"Updated {member.mention}'s points. Current total: **{int(current):,}**. Reason: {reason}",
        ephemeral=True
    )

@bot.tree.command(name="syncnicknames", description="Update linked members' nicknames with their PVM points (admins).")
async def syncnicknames(interaction: discord.Interaction):
    if not is_admin(interaction):
        await interaction.response.send_message("You need Manage Server permission.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    count = await sync_all_nicknames(bot)
    await interaction.followup.send(
        f"Nickname synchronisation finished. **{count}** linked members processed.",
        ephemeral=True
    )


@bot.event
async def on_ready():
    log.info("Logged in as %s (%s)", bot.user, bot.user.id)

bot.run(TOKEN)
