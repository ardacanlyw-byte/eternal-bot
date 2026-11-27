import os
import sys
import json
import time
import random
import asyncio
import datetime
import threading
from collections import defaultdict
from flask import Flask
import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

# --- WEB SERVER (keeps Render's port check happy) ---
app = Flask('')

@app.route('/')
def home():
    return "Eternal is online!"

def run_web():
    port = int(os.environ.get("PORT", 8080))
    app.run(host='0.0.0.0', port=port)

def keep_alive():
    threading.Thread(target=run_web, daemon=True).start()
# ----------------------------------------------------

load_dotenv()
TOKEN = os.getenv('DISCORD_TOKEN')

try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

LOG_CHANNEL_NAME = "︰꒷❗・log"   # fallback if /log-channel was never used
PARTNER_KEYWORD = "partners"

AUTO_TIMEOUT_WARNS = 3      # warnings before an automatic timeout
AUTO_TIMEOUT_MINUTES = 60   # automatic timeout length
SPAM_LIMIT = 6              # this many messages in 6 seconds = spam
START_TIME = time.time()

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True
intents.moderation = True
intents.voice_states = True
intents.reactions = True

class EternalBot(commands.Bot):
    async def close(self):
        # Take one last backup before shutting down (deploy / restart)
        try:
            await asyncio.wait_for(do_backup(force=True), timeout=15)
        except Exception as e:
            print("Shutdown backup failed:", e)
        await super().close()

bot = EternalBot(command_prefix="!", intents=intents,
                 allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True, replied_user=False))

# =====================================================
# THEME / LOOK
# =====================================================
class C:
    MAIN = discord.Color(0x5865F2)
    OK = discord.Color(0x57F287)
    ERR = discord.Color(0xED4245)
    WARN = discord.Color(0xFEE75C)
    ORANGE = discord.Color(0xF59E42)
    GOLD = discord.Color(0xF1C40F)
    DARK = discord.Color(0x2B2D31)
    PURPLE = discord.Color(0x9B59B6)

BRAND = "Eternal • Guard & Community"
ICONS = {"ok": "✅", "err": "❌", "warn": "⚠️", "info": "ℹ️"}
KIND_COLORS = {"ok": C.OK, "err": C.ERR, "warn": C.WARN, "info": C.MAIN}

def now():
    return datetime.datetime.now(datetime.timezone.utc)

def make_embed(title=None, desc=None, color=C.MAIN):
    e = discord.Embed(title=title, description=desc, color=color, timestamp=now())
    e.set_footer(text=BRAND)
    return e

def log_embed(title, color):
    return make_embed(title, None, color)

async def reply(interaction, text, kind="ok", ephemeral=True, view=None):
    """Sends a clean one-line embed answer (works before or after the first response)."""
    e = discord.Embed(description=f"{ICONS[kind]}  {text}", color=KIND_COLORS[kind])
    kwargs = {"embed": e, "ephemeral": ephemeral}
    if view is not None:
        kwargs["view"] = view
    if interaction.response.is_done():
        await interaction.followup.send(**kwargs)
    else:
        await interaction.response.send_message(**kwargs)

# =====================================================
# DATA STORAGE (data.json)
# Note: on Render's free plan local files reset on restart; see the Discord backup below.
# =====================================================
DATA_FILE = "data.json"
db = {
    "guilds": {},      # per-server settings
    "warns": {},       # warns[gid][uid] = [reasons]
    "afk": {},         # afk[gid][uid] = reason
    "giveaways": [],
    "tempbans": [],
}
dirty = False
backup_dirty = False
backup_ready = False   # no backups until a restore succeeded (so old data is never overwritten)

def load_db():
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                db.update(saved)
        except Exception as e:
            print("Could not read data.json:", e)
    # The level system was removed: drop its old data
    db.pop("xp", None)
    db.pop("level_roles", None)

def save_db():
    global dirty
    try:
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(db, f, ensure_ascii=False, indent=2)
        dirty = False
    except Exception as e:
        print("Could not write data.json:", e)

def mark():
    global dirty, backup_dirty
    dirty = True
    backup_dirty = True

def gcfg(gid):
    return db["guilds"].setdefault(str(gid), {})

load_db()

# --- PARTNER DATA ---
PARTNERS_FILE = "partners.json"

def default_partner_data():
    today = now().date()
    return {
        "daily": 0, "weekly": 0, "total": 0,
        "last_day": today.isoformat(),
        "last_week": today.isocalendar()[1],
    }

def load_partner_data():
    data = default_partner_data()
    if os.path.exists(PARTNERS_FILE):
        try:
            with open(PARTNERS_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                data.update(saved)
        except Exception:
            pass
    return data

def save_partner_data(data):
    global backup_dirty
    with open(PARTNERS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=4)
    backup_dirty = True

# In-memory trackers
spam_tracker = defaultdict(list)
snipes = {}

# =====================================================
# LOG CHANNEL HELPERS
# =====================================================
def get_log_channel(guild):
    if guild is None:
        return None
    cid = gcfg(guild.id).get("log_channel")
    if cid:
        ch = guild.get_channel(cid)
        if ch:
            return ch
    return discord.utils.get(guild.text_channels, name=LOG_CHANNEL_NAME)

async def send_log(guild, embed):
    ch = get_log_channel(guild)
    if ch:
        try:
            await ch.send(embed=embed)
        except Exception as e:
            print("Could not send log:", e)

async def mod_log(guild, title, color, target, moderator, reason=None, extra=None):
    e = log_embed(title, color)
    mention = getattr(target, "mention", f"<@{target.id}>")
    e.add_field(name="Target", value=f"{mention} (`{target.id}`)", inline=True)
    e.add_field(name="Moderator", value=moderator.mention, inline=True)
    if reason:
        e.add_field(name="Reason", value=reason[:1000], inline=False)
    if extra:
        e.add_field(name=extra[0], value=extra[1], inline=True)
    await send_log(guild, e)

async def dm_user(member, guild, action, reason):
    try:
        e = make_embed(f"You were {action} in {guild.name}", None, C.ERR)
        e.add_field(name="Reason", value=reason[:1000], inline=False)
        await member.send(embed=e)
    except Exception:
        pass

# =====================================================
# FREE BACKUP (hidden Discord channel)
# Render wipes files on restart; the bot restores its data from this channel.
# =====================================================
BACKUP_CHANNEL_NAME = "bot-yedek"   # kept as-is so your existing backups are still found
startup_done = False

def get_backup_guild():
    for g in bot.guilds:
        if get_log_channel(g):
            return g
    return bot.guilds[0] if bot.guilds else None

async def get_backup_channel(create=True):
    guild = get_backup_guild()
    if guild is None:
        return None
    ch = discord.utils.get(guild.text_channels, name=BACKUP_CHANNEL_NAME)
    if ch or not create:
        return ch
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                              attach_files=True, read_message_history=True, manage_messages=True),
    }
    return await guild.create_text_channel(
        BACKUP_CHANNEL_NAME, overwrites=overwrites,
        topic="Bot data backup - do not delete this channel!", reason="Bot data backup"
    )

async def restore_backup():
    global backup_ready
    try:
        ch = await get_backup_channel(create=True)
        if ch is None:
            print("No server found for the backup channel.")
            return
        async for msg in ch.history(limit=20):
            if msg.author.id != bot.user.id:
                continue
            files = {a.filename: a for a in msg.attachments}
            if "data.json" not in files and "partners.json" not in files:
                continue
            if "data.json" in files:
                raw = await files["data.json"].read()
                saved = json.loads(raw.decode("utf-8"))
                if isinstance(saved, dict):
                    db.update(saved)
                    db.pop("xp", None)
                    db.pop("level_roles", None)
                with open(DATA_FILE, "w", encoding="utf-8") as f:
                    f.write(raw.decode("utf-8"))
            if "partners.json" in files:
                raw = await files["partners.json"].read()
                json.loads(raw.decode("utf-8"))
                with open(PARTNERS_FILE, "w", encoding="utf-8") as f:
                    f.write(raw.decode("utf-8"))
            print("Backup restored successfully.")
            break
        backup_ready = True
    except Exception as e:
        print("Backup restore failed, backups disabled:", e)

async def do_backup(force=False):
    global backup_dirty
    if not backup_ready or (not backup_dirty and not force):
        return False
    backup_dirty = False
    try:
        save_db()
        if not os.path.exists(PARTNERS_FILE):
            save_partner_data(load_partner_data())
            backup_dirty = False
        ch = await get_backup_channel()
        if ch is None:
            backup_dirty = True
            return False
        files = [discord.File(DATA_FILE, filename="data.json"),
                 discord.File(PARTNERS_FILE, filename="partners.json")]
        await ch.send(content=f"📦 Backup • {discord.utils.format_dt(now(), 'f')}", files=files)
        mine = [m async for m in ch.history(limit=15) if m.author.id == bot.user.id]
        for m in mine[2:]:
            try:
                await m.delete()
            except Exception:
                pass
        return True
    except Exception as e:
        backup_dirty = True
        print("Backup failed:", e)
        return False

@tasks.loop(seconds=120)
async def backup_loop():
    await do_backup()

# =====================================================
# ON READY
# =====================================================
@bot.event
async def on_ready():
    global startup_done
    print(f'{bot.user} is online!')
    if not startup_done:
        startup_done = True
        await restore_backup()
    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} slash commands.")
    except Exception as e:
        print(e)
    if not autosave.is_running():
        autosave.start()
    if not timed_tasks.is_running():
        timed_tasks.start()
    if not backup_loop.is_running():
        backup_loop.start()
    await bot.change_presence(activity=discord.Activity(type=discord.ActivityType.watching, name="Eternal | /help"))

# =====================================================
# BACKGROUND TASKS (autosave, tempbans, giveaways)
# =====================================================
@tasks.loop(seconds=30)
async def autosave():
    if dirty:
        save_db()

async def finish_giveaway(g):
    try:
        ch = bot.get_channel(g["channel"]) or await bot.fetch_channel(g["channel"])
        msg = await ch.fetch_message(g["message"])
    except Exception:
        return
    reaction = discord.utils.get(msg.reactions, emoji="🎉")
    users = []
    if reaction:
        users = [u async for u in reaction.users() if not u.bot]
    winners = random.sample(users, min(g["winners"], len(users))) if users else []
    embed = make_embed(f"🎉 {g['prize']}", None, C.DARK)
    if winners:
        mentions = ", ".join(w.mention for w in winners)
        embed.description = f"**Giveaway ended!**\nWinner(s): {mentions}"
        await ch.send(f"🎊 Congratulations {mentions}! You won **{g['prize']}**!", reference=msg)
    else:
        embed.description = "**Giveaway ended!**\nNot enough entries."
        await ch.send("Nobody entered the giveaway, so there is no winner.", reference=msg)
    try:
        await msg.edit(embed=embed)
    except Exception:
        pass

@tasks.loop(seconds=20)
async def timed_tasks():
    ts = time.time()
    for tb in list(db["tempbans"]):
        if tb["end"] <= ts:
            guild = bot.get_guild(tb["guild"])
            if guild:
                try:
                    await guild.unban(discord.Object(id=tb["user_id"]), reason="Tempban expired")
                except Exception:
                    pass
            db["tempbans"].remove(tb)
            mark()
    for g in list(db["giveaways"]):
        if g["end"] <= ts:
            await finish_giveaway(g)
            db["giveaways"].remove(g)
            mark()
    for gid, until in list(raid_until.items()):
        if until <= ts:
            raid_until.pop(gid, None)
            g = bot.get_guild(gid)
            if g:
                await send_log(g, log_embed("✅ Raid Mode Ended", C.OK))

# =====================================================
# LOG EVENTS
# =====================================================
@bot.event
async def on_message_delete(message):
    if message.guild is None or (message.author and message.author.bot):
        return
    if message.content:
        snipes[message.channel.id] = (message.content, message.author, now())
    e = log_embed("🗑️ Message Deleted", C.ERR)
    e.add_field(name="Channel", value=message.channel.mention, inline=True)
    e.add_field(name="Author", value=message.author.mention if message.author else "Unknown", inline=True)
    e.add_field(name="Content", value=(message.content or "No text (media, etc.)")[:1024], inline=False)
    await send_log(message.guild, e)

@bot.event
async def on_message_edit(before, after):
    if before.guild is None or before.author.bot or before.content == after.content:
        return
    e = log_embed("✏️ Message Edited", C.ORANGE)
    e.add_field(name="Channel", value=before.channel.mention, inline=True)
    e.add_field(name="Author", value=before.author.mention, inline=True)
    e.add_field(name="Before", value=(before.content or "-")[:1024], inline=False)
    e.add_field(name="After", value=(after.content or "-")[:1024], inline=False)
    e.add_field(name="Jump", value=f"[Go to message]({after.jump_url})", inline=False)
    await send_log(before.guild, e)

@bot.event
async def on_member_ban(guild, user):
    e = log_embed("🔨 Member Banned", discord.Color.dark_red())
    e.add_field(name="User", value=f"{user} (`{user.id}`)", inline=False)
    try:
        async for entry in guild.audit_logs(limit=5, action=discord.AuditLogAction.ban):
            if entry.target and entry.target.id == user.id:
                e.add_field(name="Moderator", value=entry.user.mention, inline=True)
                e.add_field(name="Reason", value=entry.reason or "No reason provided", inline=True)
                break
    except Exception:
        pass
    await send_log(guild, e)

@bot.event
async def on_member_unban(guild, user):
    e = log_embed("🔓 Member Unbanned", C.OK)
    e.add_field(name="User", value=f"{user} (`{user.id}`)", inline=False)
    await send_log(guild, e)

# --- Welcome / Goodbye (Mimu-style: greet text + customizable embed) ---
GREET_DEFAULTS = {
    "welcome": {
        "title": "Welcome to {server}!",
        "description": "Hey {user}, glad to have you here!\nYou are member **#{count}**.",
        "message": "{user}",
        "color": C.OK,
    },
    "goodbye": {
        "title": "Goodbye!",
        "description": "**{username}** has left **{server}**.\nWe are now **{count}** members.",
        "message": None,
        "color": C.ORANGE,
    },
}

def fmt_text(text, member):
    if not text:
        return text
    return (text.replace("\\n", "\n")
                .replace("{user}", member.mention)
                .replace("{username}", member.name)
                .replace("{name}", member.name)
                .replace("{server}", member.guild.name)
                .replace("{count}", str(member.guild.member_count)))

def greet_block(guild_id, kind):
    cfg = gcfg(guild_id)
    block = cfg.get(kind)
    if not block and cfg.get("welcome_channel"):   # old single-channel setup still works
        block = {"channel": cfg["welcome_channel"]}
    return block

def build_greet(block, member, kind):
    d = GREET_DEFAULTS[kind]
    title = fmt_text(block.get("title") or d["title"], member)
    desc = fmt_text(block.get("description") or d["description"], member)
    e = discord.Embed(title=title, description=desc, color=d["color"], timestamp=now())
    e.set_author(name=member.display_name, icon_url=member.display_avatar.url)
    if member.guild.icon:
        e.set_thumbnail(url=member.guild.icon.url)
    if block.get("image"):
        e.set_image(url=block["image"])
    e.set_footer(text=f"{member.guild.name} • {member.guild.member_count} members")
    content = fmt_text(block.get("message") if block.get("message") is not None else d["message"], member)
    return content, e

async def send_greet(member, kind):
    block = greet_block(member.guild.id, kind)
    if not block or not block.get("channel"):
        return
    ch = member.guild.get_channel(block["channel"])
    if not ch:
        return
    content, e = build_greet(block, member, kind)
    try:
        await ch.send(content=content or None, embed=e,
                      allowed_mentions=discord.AllowedMentions(users=True))
    except Exception as ex:
        print(f"Could not send {kind} message:", ex)

@bot.event
async def on_member_join(member):
    if await antiraid_check(member):
        return
    e = log_embed("📥 Member Joined", C.OK)
    e.add_field(name="Member", value=f"{member.mention} (`{member.id}`)", inline=False)
    e.add_field(name="Account Created", value=discord.utils.format_dt(member.created_at, "R"), inline=True)
    e.set_thumbnail(url=member.display_avatar.url)
    await send_log(member.guild, e)

    cfg = gcfg(member.guild.id)
    if cfg.get("autorole") and not member.bot:
        role = member.guild.get_role(cfg["autorole"])
        if role:
            try:
                await member.add_roles(role, reason="Auto role")
            except Exception as ex:
                print("Could not give auto role:", ex)
    await send_greet(member, "welcome")

@bot.event
async def on_member_remove(member):
    e = log_embed("📤 Member Left", C.ORANGE)
    e.add_field(name="Member", value=f"{member} (`{member.id}`)", inline=False)
    e.set_thumbnail(url=member.display_avatar.url)
    await send_log(member.guild, e)
    await send_greet(member, "goodbye")

@bot.event
async def on_member_update(before, after):
    if before.roles != after.roles:
        added = [r.mention for r in after.roles if r not in before.roles]
        removed = [r.mention for r in before.roles if r not in after.roles]
        e = log_embed("🎭 Roles Updated", C.MAIN)
        e.add_field(name="Member", value=after.mention, inline=False)
        if added:
            e.add_field(name="Added", value=", ".join(added), inline=False)
        if removed:
            e.add_field(name="Removed", value=", ".join(removed), inline=False)
        await send_log(after.guild, e)
    if before.nick != after.nick:
        e = log_embed("📝 Nickname Changed", C.MAIN)
        e.add_field(name="Member", value=after.mention, inline=False)
        e.add_field(name="Before", value=before.nick or "None", inline=True)
        e.add_field(name="After", value=after.nick or "None", inline=True)
        await send_log(after.guild, e)
    if before.timed_out_until != after.timed_out_until:
        if after.timed_out_until:
            e = log_embed("🔇 Member Timed Out", C.WARN)
            e.add_field(name="Member", value=after.mention, inline=True)
            e.add_field(name="Ends", value=discord.utils.format_dt(after.timed_out_until, "R"), inline=True)
        else:
            e = log_embed("🔊 Timeout Removed", C.OK)
            e.add_field(name="Member", value=after.mention, inline=True)
        await send_log(after.guild, e)

@bot.event
async def on_voice_state_update(member, before, after):
    if before.channel == after.channel:
        return
    if before.channel is None:
        desc = f"{member.mention} joined {after.channel.mention}"
        title, color = "🎙️ Voice Join", C.OK
    elif after.channel is None:
        desc = f"{member.mention} left {before.channel.mention}"
        title, color = "🎙️ Voice Leave", C.ERR
    else:
        desc = f"{member.mention}: {before.channel.mention} → {after.channel.mention}"
        title, color = "🎙️ Voice Move", C.ORANGE
    e = log_embed(title, color)
    e.description = desc
    await send_log(member.guild, e)

@bot.event
async def on_guild_channel_create(channel):
    e = log_embed("📁 Channel Created", C.OK)
    e.add_field(name="Channel", value=f"{channel.mention} ({channel.name})", inline=False)
    await send_log(channel.guild, e)

@bot.event
async def on_guild_channel_delete(channel):
    info = snapshot_channel(channel)
    if info:
        channel_cache[channel.id] = info
        while len(channel_cache) > 300:
            channel_cache.pop(next(iter(channel_cache)))
    e = log_embed("🗑️ Channel Deleted", C.ERR)
    e.add_field(name="Channel", value=channel.name, inline=False)
    await send_log(channel.guild, e)

@bot.event
async def on_guild_role_create(role):
    e = log_embed("🆕 Role Created", C.OK)
    e.add_field(name="Role", value=f"{role.mention} ({role.name})", inline=False)
    await send_log(role.guild, e)

@bot.event
async def on_guild_role_delete(role):
    role_cache[role.id] = {"name": role.name, "permissions": role.permissions.value,
                           "color": role.colour.value, "hoist": role.hoist, "mentionable": role.mentionable}
    while len(role_cache) > 300:
        role_cache.pop(next(iter(role_cache)))
    e = log_embed("🗑️ Role Deleted", C.ERR)
    e.add_field(name="Role", value=role.name, inline=False)
    await send_log(role.guild, e)

# =====================================================
# ANTI-NUKE + ANTI-RAID
# =====================================================
RAID_JOIN_LIMIT = 6        # this many joins...
RAID_WINDOW = 10           # ...within this many seconds = raid
RAID_MODE_SECONDS = 600    # raid mode length (10 min)

# (label, limit, seconds): exceeding the limit in that time gets the executor punished
NUKE_LIMITS = {
    discord.AuditLogAction.channel_delete: ("channel deletions", 3, 10),
    discord.AuditLogAction.channel_create: ("channel creations", 6, 10),
    discord.AuditLogAction.role_delete: ("role deletions", 3, 10),
    discord.AuditLogAction.role_create: ("role creations", 6, 10),
    discord.AuditLogAction.ban: ("member bans", 4, 10),
    discord.AuditLogAction.kick: ("member kicks", 4, 10),
    discord.AuditLogAction.webhook_create: ("webhook creations", 3, 10),
}

nuke_tracker = defaultdict(list)
nuke_punished = {}
join_tracker = defaultdict(list)
raid_until = {}

def is_safe_user(guild, user_id):
    """Server owner, the bot itself and trusted users are never punished."""
    if user_id == guild.owner_id or user_id == bot.user.id:
        return True
    return user_id in gcfg(guild.id).get("trusted", [])

def in_raid_mode(gid):
    return raid_until.get(gid, 0) > time.time()

async def notify_owner(guild, embed):
    await send_log(guild, embed)
    try:
        owner = guild.owner or await guild.fetch_member(guild.owner_id)
        await owner.send(embed=embed)
    except Exception:
        pass

async def punish_executor(guild, user, reason):
    results = []
    try:
        await guild.ban(user, reason=f"Anti-Nuke: {reason}"[:500])
        results.append("Banned")
    except Exception:
        results.append("Could not ban")
        member = guild.get_member(user.id)
        if member:
            removable = [r for r in member.roles if not r.is_default() and not r.managed and r < guild.me.top_role]
            try:
                if removable:
                    await member.remove_roles(*removable, reason="Anti-Nuke")
                    results.append("Roles removed")
            except Exception:
                results.append("Could not remove roles")
    return ", ".join(results)

# --- Restore after a nuke ---
deleted_by = defaultdict(list)   # (guild_id, user_id) -> [(kind, id, time)]
channel_cache = {}
role_cache = {}
restored_ids = set()

def snapshot_channel(channel):
    ow = []
    for target, perm in channel.overwrites.items():
        allow, deny = perm.pair()
        ow.append({"id": target.id, "role": isinstance(target, discord.Role),
                   "allow": allow.value, "deny": deny.value})
    info = {"id": channel.id, "name": channel.name, "position": channel.position,
            "overwrites": ow, "category_id": getattr(channel, "category_id", None)}
    if isinstance(channel, discord.CategoryChannel):
        info["kind"] = "category"
    elif isinstance(channel, discord.TextChannel):
        info.update(kind="text", topic=channel.topic, nsfw=channel.nsfw, slowmode=channel.slowmode_delay)
    elif isinstance(channel, discord.VoiceChannel):
        info.update(kind="voice", bitrate=channel.bitrate, user_limit=channel.user_limit)
    else:
        return None
    return info

def build_overwrites(guild, ow_list, role_map):
    result = {}
    for o in ow_list:
        target = (role_map.get(o["id"]) or guild.get_role(o["id"])) if o["role"] else guild.get_member(o["id"])
        if target is None:
            continue
        result[target] = discord.PermissionOverwrite.from_pair(
            discord.Permissions(o["allow"]), discord.Permissions(o["deny"]))
    return result

async def restore_after_nuke(guild, user_id):
    """Recreates channels and roles deleted by the attacker. Returns (channels, roles)."""
    t = time.time()
    items = [x for x in deleted_by.get((guild.id, user_id), [])
             if t - x[2] < 300 and x[1] not in restored_ids]
    if not items:
        return 0, 0
    for _, i, _ in items:
        restored_ids.add(i)
    role_map, r_count, c_count = {}, 0, 0

    for kind, i, _ in items:
        if kind != "role" or i not in role_cache:
            continue
        info = role_cache[i]
        try:
            new = await guild.create_role(
                name=info["name"], permissions=discord.Permissions(info["permissions"]),
                colour=discord.Colour(info["color"]), hoist=info["hoist"],
                mentionable=info["mentionable"], reason="Anti-Nuke: deleted role restored")
            role_map[i] = new
            r_count += 1
        except Exception as ex:
            print("Could not restore role:", ex)

    infos = [channel_cache[i] for k, i, _ in items if k == "channel" and i in channel_cache]
    infos.sort(key=lambda x: 0 if x["kind"] == "category" else 1)
    cat_map = {}
    for info in infos:
        try:
            ow = build_overwrites(guild, info["overwrites"], role_map)
            category = cat_map.get(info["category_id"])
            if category is None and info["category_id"]:
                found = guild.get_channel(info["category_id"])
                category = found if isinstance(found, discord.CategoryChannel) else None
            if info["kind"] == "category":
                ch = await guild.create_category(info["name"], overwrites=ow, reason="Anti-Nuke: restored")
                cat_map[info["id"]] = ch
            elif info["kind"] == "text":
                ch = await guild.create_text_channel(
                    info["name"], category=category, topic=info.get("topic"), nsfw=info.get("nsfw", False),
                    slowmode_delay=info.get("slowmode", 0), overwrites=ow, reason="Anti-Nuke: restored")
            else:
                ch = await guild.create_voice_channel(
                    info["name"], category=category,
                    bitrate=min(info.get("bitrate", 64000), guild.bitrate_limit),
                    user_limit=info.get("user_limit", 0), overwrites=ow, reason="Anti-Nuke: restored")
            try:
                await ch.edit(position=info["position"])
            except Exception:
                pass
            c_count += 1
        except Exception as ex:
            print("Could not restore channel:", ex)
    return c_count, r_count

async def late_restore(guild, user_id):
    """Restores deletions that arrive late, after the attacker was banned."""
    await asyncio.sleep(6)
    c, r = await restore_after_nuke(guild, user_id)
    if c or r:
        e = log_embed("♻️ Anti-Nuke: Extra Restore", C.OK)
        e.add_field(name="Result", value=f"{c} channels, {r} roles recreated", inline=False)
        await send_log(guild, e)

@bot.event
async def on_audit_log_entry_create(entry):
    guild = entry.guild
    if guild is None or entry.user is None:
        return
    cfg = gcfg(guild.id)

    # --- Unauthorized bot protection ---
    if entry.action == discord.AuditLogAction.bot_add:
        if cfg.get("antibot", True) and not is_safe_user(guild, entry.user.id):
            target_id = getattr(entry.target, "id", None)
            kicked = False
            if target_id:
                try:
                    await guild.kick(discord.Object(id=target_id), reason="Anti-Bot: unauthorized bot")
                    kicked = True
                except Exception:
                    pass
            e = log_embed("🤖 Unauthorized Bot Blocked", C.ERR)
            e.add_field(name="Added by", value=f"{entry.user.mention} (`{entry.user.id}`)", inline=False)
            e.add_field(name="Bot", value=f"<@{target_id}>" if target_id else "?", inline=True)
            e.add_field(name="Result", value="Bot kicked" if kicked else "Could not kick, check manually!", inline=True)
            await notify_owner(guild, e)
        return

    # --- Anti-Nuke ---
    if not cfg.get("antinuke", True):
        return
    limit = NUKE_LIMITS.get(entry.action)
    if not limit or is_safe_user(guild, entry.user.id):
        return
    name, count, secs = limit
    if entry.action in (discord.AuditLogAction.channel_delete, discord.AuditLogAction.role_delete):
        target_id = getattr(entry.target, "id", None)
        if target_id:
            kind = "channel" if entry.action == discord.AuditLogAction.channel_delete else "role"
            lst = deleted_by[(guild.id, entry.user.id)]
            lst.append((kind, target_id, time.time()))
            deleted_by[(guild.id, entry.user.id)] = [x for x in lst if time.time() - x[2] < 300]
    key = (guild.id, entry.user.id, entry.action.name)
    t = time.time()
    nuke_tracker[key] = [x for x in nuke_tracker[key] if t - x < secs] + [t]
    if len(nuke_tracker[key]) < count:
        return
    nuke_tracker[key] = []
    pkey = (guild.id, entry.user.id)
    if t - nuke_punished.get(pkey, 0) < 60:
        return
    nuke_punished[pkey] = t
    result = await punish_executor(guild, entry.user, f"{count}+ {name} in {secs}s")
    e = log_embed("🚨 ANTI-NUKE: Attack Blocked", C.ERR)
    e.add_field(name="User", value=f"{entry.user.mention} (`{entry.user.id}`)", inline=False)
    e.add_field(name="Reason", value=f"{count}+ {name} in {secs} seconds", inline=False)
    e.add_field(name="Punishment", value=result, inline=False)
    r_ch, r_roles = await restore_after_nuke(guild, entry.user.id)
    if r_ch or r_roles:
        e.add_field(name="Restore", value=f"{r_ch} channels, {r_roles} roles recreated", inline=False)
    await notify_owner(guild, e)
    asyncio.create_task(late_restore(guild, entry.user.id))

async def kick_member(member, reason):
    try:
        await member.send(f"You can't join **{member.guild.name}** right now ({reason}). Please try again later.")
    except Exception:
        pass
    try:
        await member.kick(reason=f"Anti-Raid: {reason}")
        return True
    except Exception:
        return False

async def antiraid_check(member):
    """Returns True if the member was kicked."""
    guild = member.guild
    cfg = gcfg(guild.id)
    if not cfg.get("antiraid", True) or member.bot or is_safe_user(guild, member.id):
        return False
    t = time.time()

    min_age = cfg.get("min_age", 0)
    if min_age > 0:
        age_days = (now() - member.created_at).days
        if age_days < min_age:
            await kick_member(member, f"accounts must be at least {min_age} days old")
            e = log_embed("🛡️ Anti-Raid: New Account Blocked", C.ORANGE)
            e.add_field(name="Member", value=f"{member} (`{member.id}`)", inline=False)
            e.add_field(name="Account Age", value=f"{age_days} days", inline=True)
            await send_log(guild, e)
            return True

    if in_raid_mode(guild.id):
        await kick_member(member, "the server is under raid protection")
        return True

    recent = [x for x in join_tracker[guild.id] if t - x[0] < RAID_WINDOW] + [(t, member.id)]
    join_tracker[guild.id] = recent
    if len(recent) >= RAID_JOIN_LIMIT:
        join_tracker[guild.id] = []
        raid_until[guild.id] = t + RAID_MODE_SECONDS
        kicked = 0
        for _, uid in recent:
            m = guild.get_member(uid)
            if m and await kick_member(m, "mass join detected"):
                kicked += 1
        e = log_embed("🚨 ANTI-RAID: Raid Detected", C.ERR)
        e.add_field(name="Status", value=f"{len(recent)} members joined in {RAID_WINDOW} seconds", inline=False)
        e.add_field(name="Kicked", value=str(kicked), inline=True)
        e.add_field(name="Raid Mode", value=f"New joins blocked for {RAID_MODE_SECONDS // 60} min", inline=False)
        await notify_owner(guild, e)
        return True
    return False

def owner_check(interaction):
    return interaction.user.id == interaction.guild.owner_id

async def owner_toggle(interaction, key, label, enabled):
    if not owner_check(interaction):
        return await reply(interaction, "Only the server owner can use this command.", "err")
    gcfg(interaction.guild.id)[key] = enabled
    mark()
    await reply(interaction, f"**{label}** is now **{'enabled' if enabled else 'disabled'}**.", "ok" if enabled else "warn")

@bot.tree.command(name="antinuke", description="Turn Anti-Nuke (mass delete/ban protection) on or off. Owner only.")
@app_commands.guild_only()
async def antinuke(interaction: discord.Interaction, enabled: bool):
    await owner_toggle(interaction, "antinuke", "Anti-Nuke", enabled)

@bot.tree.command(name="antibot", description="Turn Anti-Bot (blocks unauthorized bot adds) on or off. Owner only.")
@app_commands.guild_only()
async def antibot(interaction: discord.Interaction, enabled: bool):
    await owner_toggle(interaction, "antibot", "Anti-Bot", enabled)

@bot.tree.command(name="antiraid", description="Turn Anti-Raid (mass join protection) on or off. Owner only.")
@app_commands.guild_only()
async def antiraid(interaction: discord.Interaction, enabled: bool):
    await owner_toggle(interaction, "antiraid", "Anti-Raid", enabled)

@bot.tree.command(name="min-account-age", description="Kick accounts newer than this many days on join (0 = off).")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def min_account_age(interaction: discord.Interaction, days: app_commands.Range[int, 0, 365]):
    gcfg(interaction.guild.id)["min_age"] = days
    mark()
    txt = "disabled" if days == 0 else f"accounts younger than **{days} days** can't join"
    await reply(interaction, f"New account filter: {txt}.")

@bot.tree.command(name="raid-mode", description="Manually turn raid mode on or off.")
@app_commands.guild_only()
@app_commands.describe(enabled="Enable it?", minutes="How long it lasts when enabling")
@app_commands.checks.has_permissions(administrator=True)
async def raid_mode(interaction: discord.Interaction, enabled: bool, minutes: app_commands.Range[int, 1, 1440] = 10):
    if enabled:
        raid_until[interaction.guild.id] = time.time() + minutes * 60
        await reply(interaction, f"🚨 Raid mode enabled for **{minutes} minutes**. New joins will be blocked.", "warn")
    else:
        raid_until.pop(interaction.guild.id, None)
        await reply(interaction, "Raid mode disabled.")

@bot.tree.command(name="trust-add", description="Exempt a user from the protection systems. Owner only.")
@app_commands.guild_only()
async def trust_add(interaction: discord.Interaction, user: discord.User):
    if not owner_check(interaction):
        return await reply(interaction, "Only the server owner can use this command.", "err")
    trusted = gcfg(interaction.guild.id).setdefault("trusted", [])
    if user.id not in trusted:
        trusted.append(user.id)
        mark()
    await reply(interaction, f"{user.mention} was added to the trusted list.")

@bot.tree.command(name="trust-remove", description="Remove a user from the trusted list. Owner only.")
@app_commands.guild_only()
async def trust_remove(interaction: discord.Interaction, user: discord.User):
    if not owner_check(interaction):
        return await reply(interaction, "Only the server owner can use this command.", "err")
    trusted = gcfg(interaction.guild.id).setdefault("trusted", [])
    if user.id in trusted:
        trusted.remove(user.id)
        mark()
    await reply(interaction, f"{user.mention} was removed from the trusted list.")

@bot.tree.command(name="security-status", description="Show the status of all protection systems.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def security_status(interaction: discord.Interaction):
    cfg = gcfg(interaction.guild.id)
    def st(k, default=True):
        return "🟢 On" if cfg.get(k, default) else "🔴 Off"
    embed = make_embed("🛡️ Security Status", "Current state of every protection module.", C.MAIN)
    embed.add_field(name="Anti-Nuke", value=st("antinuke"), inline=True)
    embed.add_field(name="Anti-Bot", value=st("antibot"), inline=True)
    embed.add_field(name="Anti-Raid", value=st("antiraid"), inline=True)
    age = cfg.get("min_age", 0)
    embed.add_field(name="Account Age Filter", value=f"{age} days" if age else "Off", inline=True)
    embed.add_field(name="Raid Mode", value="🚨 ACTIVE" if in_raid_mode(interaction.guild.id) else "Off", inline=True)
    embed.add_field(name="Spam", value=st("am_spam", False), inline=True)
    embed.add_field(name="Invite Block", value=st("am_invite", False), inline=True)
    embed.add_field(name="Bad Words", value=st("am_badwords", False), inline=True)
    embed.add_field(name="Mass Mentions", value=st("am_mention", False), inline=True)
    trusted = cfg.get("trusted", [])
    embed.add_field(name="Trusted Users", value=" ".join(f"<@{u}>" for u in trusted) or "None (server owner only)", inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True)

# =====================================================
# AUTOMOD
# =====================================================
async def run_automod(message):
    """Returns True if the message was deleted."""
    if message.author.guild_permissions.manage_messages:
        return False
    cfg = gcfg(message.guild.id)
    content = message.content.lower()
    in_partner = PARTNER_KEYWORD in message.channel.name.lower()

    if cfg.get("am_invite") and not in_partner:
        if "discord.gg/" in content or "discord.com/invite/" in content:
            try:
                await message.delete()
                await message.channel.send(f"{message.author.mention} you can't post invite links here.", delete_after=6)
            except Exception:
                pass
            e = log_embed("🛡️ Automod: Invite Link", C.ORANGE)
            e.add_field(name="Member", value=message.author.mention, inline=True)
            e.add_field(name="Channel", value=message.channel.mention, inline=True)
            await send_log(message.guild, e)
            return True

    if cfg.get("am_badwords"):
        words = cfg.get("badwords", [])
        if any(w in content for w in words):
            try:
                await message.delete()
                await message.channel.send(f"{message.author.mention} please watch your language.", delete_after=6)
            except Exception:
                pass
            e = log_embed("🛡️ Automod: Bad Word", C.ORANGE)
            e.add_field(name="Member", value=message.author.mention, inline=True)
            e.add_field(name="Channel", value=message.channel.mention, inline=True)
            await send_log(message.guild, e)
            return True

    if cfg.get("am_mention"):
        mention_count = len({m.id for m in message.mentions}) + len(message.role_mentions)
        if mention_count >= 5:
            try:
                await message.delete()
                await message.author.timeout(datetime.timedelta(minutes=10), reason="Automod: mass mention")
                await message.channel.send(f"{message.author.mention} was timed out for 10 minutes (mass mention).", delete_after=8)
            except Exception:
                pass
            e = log_embed("🛡️ Automod: Mass Mention", C.ORANGE)
            e.add_field(name="Member", value=message.author.mention, inline=True)
            e.add_field(name="Punishment", value="10 min timeout", inline=True)
            await send_log(message.guild, e)
            return True

    if cfg.get("am_spam"):
        key = (message.guild.id, message.author.id)
        t = time.time()
        spam_tracker[key] = [x for x in spam_tracker[key] if t - x < 6] + [t]
        if len(spam_tracker[key]) >= SPAM_LIMIT:
            spam_tracker[key] = []
            try:
                await message.author.timeout(datetime.timedelta(minutes=5), reason="Automod: spam")
                await message.channel.send(f"{message.author.mention} was timed out for 5 minutes (spam).", delete_after=8)
            except Exception:
                pass
            e = log_embed("🛡️ Automod: Spam", C.ORANGE)
            e.add_field(name="Member", value=message.author.mention, inline=True)
            e.add_field(name="Punishment", value="5 min timeout", inline=True)
            await send_log(message.guild, e)
    return False

# =====================================================
# ON MESSAGE (AFK + AUTOMOD + PARTNER)
# =====================================================
@bot.event
async def on_message(message):
    if message.author.bot or message.guild is None:
        return

    gid = str(message.guild.id)
    uid = str(message.author.id)

    # --- AFK ---
    afk = db["afk"].setdefault(gid, {})
    if uid in afk:
        del afk[uid]
        mark()
        await message.channel.send(f"👋 Welcome back {message.author.mention}, your AFK status was removed.", delete_after=8)
    for m in message.mentions:
        if str(m.id) in afk:
            await message.channel.send(f"💤 **{m.display_name}** is AFK: {afk[str(m.id)]}", delete_after=10)

    # --- Automod ---
    if await run_automod(message):
        return

    # --- Partner system ---
    if PARTNER_KEYWORD in message.channel.name.lower():
        content = message.content.lower()
        if "discord.gg/" in content or "discord.com/invite/" in content:
            data = load_partner_data()
            today = now().date()

            if data["last_day"] != today.isoformat():
                data["daily"] = 0
                data["last_day"] = today.isoformat()
            if data["last_week"] != today.isocalendar()[1]:
                data["weekly"] = 0
                data["last_week"] = today.isocalendar()[1]

            data["daily"] += 1
            data["weekly"] += 1
            data["total"] += 1
            save_partner_data(data)

            embed = discord.Embed(color=C.OK, timestamp=now())
            embed.set_author(name="Partner Record", icon_url=message.author.display_avatar.url)
            embed.description = f"| {message.author.mention} sent a partner message!"
            embed.add_field(name="📅 Today", value=f"{data['daily']} partner", inline=False)
            embed.add_field(name="📊 This Week", value=f"{data['weekly']} partner", inline=False)
            embed.add_field(name="🏆 All Time", value=f"{data['total']} partner", inline=False)
            embed.set_footer(text=f"ID: {message.id}")
            try:
                await message.channel.send(embed=embed)
            except Exception as e:
                print("Could not send partner message:", e)

    await bot.process_commands(message)

# =====================================================
# BUTTON INTERACTIONS (Tickets + Role panel)
# =====================================================
@bot.event
async def on_interaction(interaction: discord.Interaction):
    if interaction.type != discord.InteractionType.component:
        return
    cid = (interaction.data or {}).get("custom_id", "")
    try:
        if cid == "ticket_open":
            await handle_ticket_open(interaction)
        elif cid == "ticket_close":
            await handle_ticket_close(interaction)
        elif cid.startswith("rp:"):
            await handle_role_button(interaction, int(cid.split(":")[1]))
    except Exception as e:
        print("Button error:", e)

async def handle_ticket_open(interaction):
    guild, user = interaction.guild, interaction.user
    cfg = gcfg(guild.id)
    for ch in guild.text_channels:
        if ch.topic == f"ticket:{user.id}":
            return await reply(interaction, f"You already have an open ticket: {ch.mention}", "warn")

    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        user: discord.PermissionOverwrite(view_channel=True, send_messages=True, attach_files=True, read_message_history=True),
        guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True),
    }
    staff = guild.get_role(cfg["ticket_staff"]) if cfg.get("ticket_staff") else None
    if staff:
        overwrites[staff] = discord.PermissionOverwrite(view_channel=True, send_messages=True, attach_files=True, read_message_history=True)
    category = guild.get_channel(cfg["ticket_category"]) if cfg.get("ticket_category") else None

    channel = await guild.create_text_channel(
        name=f"ticket-{user.name}"[:90], category=category,
        overwrites=overwrites, topic=f"ticket:{user.id}"
    )
    embed = make_embed(
        "🎫 Support Ticket",
        f"Hello {user.mention}! Describe your issue and a staff member will help you shortly.\nUse the button below to close this ticket.",
        C.MAIN)
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="Close Ticket", style=discord.ButtonStyle.danger, emoji="🔒", custom_id="ticket_close"))
    ping = staff.mention if staff else ""
    await channel.send(content=f"{user.mention} {ping}", embed=embed, view=view,
                       allowed_mentions=discord.AllowedMentions(users=True, roles=True))
    await reply(interaction, f"Ticket opened: {channel.mention}")

    e = log_embed("🎫 Ticket Opened", C.OK)
    e.add_field(name="Member", value=user.mention, inline=True)
    e.add_field(name="Channel", value=channel.mention, inline=True)
    await send_log(guild, e)

async def handle_ticket_close(interaction):
    channel = interaction.channel
    if not channel.topic or not channel.topic.startswith("ticket:"):
        return await reply(interaction, "This is not a ticket channel.", "err")
    owner_id = int(channel.topic.split(":")[1])
    if interaction.user.id != owner_id and not interaction.user.guild_permissions.manage_channels:
        return await reply(interaction, "You can't close this ticket.", "err")
    await reply(interaction, "🔒 This ticket will be closed in 5 seconds...", "info", ephemeral=False)
    e = log_embed("🔒 Ticket Closed", C.ERR)
    e.add_field(name="Channel", value=channel.name, inline=True)
    e.add_field(name="Closed by", value=interaction.user.mention, inline=True)
    await send_log(interaction.guild, e)
    await asyncio.sleep(5)
    try:
        await channel.delete(reason=f"Ticket closed: {interaction.user}")
    except Exception:
        pass

async def handle_role_button(interaction, role_id):
    role = interaction.guild.get_role(role_id)
    if not role:
        return await reply(interaction, "This role no longer exists.", "err")
    member = interaction.user
    if is_dangerous_role(role):
        return await reply(interaction, "This role has staff permissions and can't be taken from the panel.", "err")
    try:
        if role in member.roles:
            await member.remove_roles(role, reason="Role panel")
            await reply(interaction, f"{role.mention} was removed from you.", "warn")
        else:
            await member.add_roles(role, reason="Role panel")
            await reply(interaction, f"{role.mention} was given to you.")
    except discord.Forbidden:
        await reply(interaction, "I can't manage this role (my role may be below it).", "err")

# =====================================================
# ERROR HANDLING
# =====================================================
@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        msg = "You don't have permission to use this command."
    elif isinstance(error, app_commands.CommandInvokeError) and isinstance(error.original, discord.Forbidden):
        msg = "I don't have enough permissions or my role is too low for that."
    else:
        msg = "Something went wrong. Please try again later."
        print(error)
    try:
        await reply(interaction, msg, "err")
    except Exception:
        pass

# =====================================================
# HELP MENU (/help) - Turkish / English
# =====================================================
HELP = {
    "en": {
        "intro": "Every feature has its own command. Pick a language from the menu below.",
        "cats": [
            ("🛡️ Moderation",
             "`/ban` Ban a member\n`/tempban` Ban for a set time\n`/unban` Unban by ID\n`/softban` Ban + unban to wipe messages\n"
             "`/kick` Kick a member\n`/mute` Timeout (long)\n`/tempmute` Timeout for minutes\n`/unmute` Remove timeout\n"
             "`/nick` Change a nickname\n`/banlist` Show banned users\n`/vckick` Disconnect from voice\n`/vcmute` Server-mute in voice\n"
             "`/vcunmute` Remove voice mute\n`/role-add` Give a role\n`/role-remove` Take a role"),
            ("🔒 Channels & Chat",
             "`/lock` `/unlock` Lock/unlock this channel\n`/hide` `/unhide` Hide/show this channel\n"
             "`/lockdown` Lock every channel\n`/unlockdown` Undo lockdown\n`/slowmode` Set slowmode\n"
             "`/clear` Delete messages\n`/clear-user` Delete one member's messages"),
            ("⚠️ Warnings",
             "`/warn` Warn a member\n`/warnings` Show warnings\n`/unwarn` Remove one warning\n`/clear-warnings` Remove all warnings\n"
             f"Auto timeout after {AUTO_TIMEOUT_WARNS} warnings ({AUTO_TIMEOUT_MINUTES} min)."),
            ("📢 Community",
             "`/announce` Post an embed announcement\n`/say` Send a plain message\n`/giveaway` Start a giveaway\n"
             "`/poll` Start a poll\n`/afk` Set AFK status\n`/snipe` Last deleted message"),
            ("👋 Setup",
             "`/welcome-setup` `/welcome-test` `/welcome-disable`\n`/goodbye-setup` `/goodbye-test` `/goodbye-disable`\n"
             "`/autorole` Role for new members\n`/ticket-setup` Ticket panel\n`/role-panel` Button role panel\n"
             "`/log-channel` Set the log channel\n`/partner-stats` `/partner-reset`\n`/backup-now` Back up data"),
            ("🚨 Protection",
             "`/antinuke` `/antibot` `/antiraid` Toggle (owner)\n`/raid-mode` Manual raid mode\n"
             "`/min-account-age` New account filter\n`/trust-add` `/trust-remove` Trusted users\n`/security-status` Overview"),
            ("🤖 Automod",
             "`/automod-spam` `/automod-invites`\n`/automod-badwords` `/automod-mentions`\n"
             "`/badword-add` `/badword-remove` `/badword-list`"),
            ("ℹ️ Info & Fun",
             "`/user-info` `/role-info` `/server-info`\n`/avatar` `/bot-info` `/ping`\n`/dice` `/coinflip` `/8ball`"),
        ],
    },
    "tr": {
        "intro": "Her özelliğin kendi komutu vardır. Aşağıdaki menüden dil seç.",
        "cats": [
            ("🛡️ Moderasyon",
             "`/ban` Üyeyi yasaklar\n`/tempban` Süreli yasak\n`/unban` ID ile yasağı kaldırır\n`/softban` Ban + unban (mesajları siler)\n"
             "`/kick` Üyeyi atar\n`/mute` Uzun süreli timeout\n`/tempmute` Dakikalık timeout\n`/unmute` Timeout kaldırır\n"
             "`/nick` Takma ad değiştirir\n`/banlist` Yasaklıları gösterir\n`/vckick` Ses kanalından atar\n`/vcmute` Seste susturur\n"
             "`/vcunmute` Ses susturmasını kaldırır\n`/role-add` Rol verir\n`/role-remove` Rol alır"),
            ("🔒 Kanal ve Sohbet",
             "`/lock` `/unlock` Kanalı kilitler/açar\n`/hide` `/unhide` Kanalı gizler/gösterir\n"
             "`/lockdown` Tüm kanalları kilitler\n`/unlockdown` Kilitleri kaldırır\n`/slowmode` Yavaş mod\n"
             "`/clear` Mesaj siler\n`/clear-user` Bir üyenin mesajlarını siler"),
            ("⚠️ Uyarılar",
             "`/warn` Uyarı verir\n`/warnings` Uyarıları gösterir\n`/unwarn` Tek uyarıyı siler\n`/clear-warnings` Tüm uyarıları siler\n"
             f"{AUTO_TIMEOUT_WARNS} uyarıda otomatik {AUTO_TIMEOUT_MINUTES} dk timeout."),
            ("📢 Topluluk",
             "`/announce` Embed duyuru paylaşır\n`/say` Düz mesaj yollar\n`/giveaway` Çekiliş başlatır\n"
             "`/poll` Oylama başlatır\n`/afk` AFK moduna geçer\n`/snipe` Son silinen mesaj"),
            ("👋 Kurulum",
             "`/welcome-setup` `/welcome-test` `/welcome-disable`\n`/goodbye-setup` `/goodbye-test` `/goodbye-disable`\n"
             "`/autorole` Yeni üyeye rol\n`/ticket-setup` Ticket paneli\n`/role-panel` Butonlu rol paneli\n"
             "`/log-channel` Log kanalını ayarlar\n`/partner-stats` `/partner-reset`\n`/backup-now` Verileri yedekler"),
            ("🚨 Koruma",
             "`/antinuke` `/antibot` `/antiraid` Aç/kapat (sahip)\n`/raid-mode` Elle raid modu\n"
             "`/min-account-age` Yeni hesap filtresi\n`/trust-add` `/trust-remove` Güvenli kullanıcılar\n`/security-status` Genel durum"),
            ("🤖 Automod",
             "`/automod-spam` `/automod-invites`\n`/automod-badwords` `/automod-mentions`\n"
             "`/badword-add` `/badword-remove` `/badword-list`"),
            ("ℹ️ Bilgi ve Eğlence",
             "`/user-info` `/role-info` `/server-info`\n`/avatar` `/bot-info` `/ping`\n`/dice` `/coinflip` `/8ball`"),
        ],
    },
}

def build_help_embed(lang, user):
    data = HELP[lang]
    flag = "🇬🇧" if lang == "en" else "🇹🇷"
    title = "✨ Eternal • Command Guide" if lang == "en" else "✨ Eternal • Komut Rehberi"
    embed = make_embed(title, f"{flag} {data['intro']}", C.MAIN)
    for name, text in data["cats"]:
        embed.add_field(name=name, value=text, inline=False)
    embed.set_thumbnail(url=bot.user.display_avatar.url)
    embed.set_footer(text=f"{BRAND} • {user.name}", icon_url=user.display_avatar.url)
    return embed

class HelpSelect(discord.ui.Select):
    def __init__(self, user, lang="en"):
        self.user = user
        options = [
            discord.SelectOption(label="English", value="en", emoji="🇬🇧",
                                 description="Command list in English", default=(lang == "en")),
            discord.SelectOption(label="Türkçe", value="tr", emoji="🇹🇷",
                                 description="Komutların Türkçe açıklaması", default=(lang == "tr")),
        ]
        super().__init__(placeholder="Language / Dil", options=options)

    async def callback(self, interaction: discord.Interaction):
        lang = self.values[0]
        view = HelpView(self.user, lang)
        await interaction.response.edit_message(embed=build_help_embed(lang, self.user), view=view)

class HelpView(discord.ui.View):
    def __init__(self, user, lang="en"):
        super().__init__(timeout=180)
        self.add_item(HelpSelect(user, lang))

@bot.tree.command(name="help", description="Show all commands (English / Türkçe).")
async def help_command(interaction: discord.Interaction):
    await interaction.response.send_message(embed=build_help_embed("en", interaction.user),
                                            view=HelpView(interaction.user, "en"), ephemeral=True)

# =====================================================
# MODERATION HELPERS
# =====================================================
DANGEROUS_PERMS = ("administrator", "manage_guild", "manage_roles", "manage_channels",
                   "ban_members", "kick_members", "moderate_members", "manage_messages",
                   "manage_webhooks", "mention_everyone")

def is_dangerous_role(role):
    perms = role.permissions
    return any(getattr(perms, p, False) for p in DANGEROUS_PERMS)

def check_target(interaction, target):
    """Returns an error text if the target isn't valid, else None."""
    guild = interaction.guild
    if target.id == interaction.user.id:
        return "You can't do that to yourself."
    if target.id == bot.user.id:
        return "You can't do that to me."
    if target.id == guild.owner_id:
        return "You can't do that to the server owner."
    if interaction.user.id != guild.owner_id and target.top_role >= interaction.user.top_role:
        return "That member's top role is equal to or higher than yours."
    if target.top_role >= guild.me.top_role:
        return "That member's top role is equal to or higher than mine."
    return None

def check_role(interaction, role):
    guild = interaction.guild
    if role.is_default() or role.managed:
        return "This role can't be used (@everyone or a bot/integration role)."
    if interaction.user.id != guild.owner_id and role >= interaction.user.top_role:
        return "You can't manage a role equal to or higher than your top role."
    if role >= guild.me.top_role:
        return "That role is equal to or higher than my top role."
    if not interaction.user.guild_permissions.administrator and is_dangerous_role(role):
        return "Staff roles can only be managed by administrators."
    return None

NO_REASON = "No reason provided"

# =====================================================
# MODERATION COMMANDS
# =====================================================
@bot.tree.command(name="ban", description="Permanently ban a member.")
@app_commands.guild_only()
@app_commands.describe(member="Member to ban", reason="Reason", delete_days="Days of messages to delete (0-7)")
@app_commands.checks.has_permissions(ban_members=True)
async def ban(interaction: discord.Interaction, member: discord.Member,
              reason: app_commands.Range[str, 1, 300] = NO_REASON, delete_days: app_commands.Range[int, 0, 7] = 0):
    deny = check_target(interaction, member)
    if deny:
        return await reply(interaction, deny, "err")
    await dm_user(member, interaction.guild, "banned", reason)
    await member.ban(reason=f"{reason} | By {interaction.user}"[:500], delete_message_seconds=delete_days * 86400)
    await reply(interaction, f"{member.mention} was banned.")

@bot.tree.command(name="tempban", description="Ban a member for a set number of hours.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(ban_members=True)
async def tempban(interaction: discord.Interaction, member: discord.Member, hours: app_commands.Range[int, 1, 8760],
                  reason: app_commands.Range[str, 1, 300] = NO_REASON):
    deny = check_target(interaction, member)
    if deny:
        return await reply(interaction, deny, "err")
    await dm_user(member, interaction.guild, f"banned for {hours}h", reason)
    await member.ban(reason=f"Tempban {hours}h: {reason} | By {interaction.user}"[:500])
    db["tempbans"].append({"guild": interaction.guild.id, "user_id": member.id, "end": time.time() + hours * 3600})
    mark()
    await reply(interaction, f"{member.mention} was banned for **{hours} hours**.")

@bot.tree.command(name="unban", description="Unban a user by ID.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(ban_members=True)
async def unban(interaction: discord.Interaction, user_id: str):
    if not user_id.strip().isdigit():
        return await reply(interaction, "Enter a valid user ID.", "err")
    try:
        user = await bot.fetch_user(int(user_id))
        await interaction.guild.unban(user)
    except discord.NotFound:
        return await reply(interaction, "That user wasn't found or isn't banned.", "err")
    await reply(interaction, f"**{user}** was unbanned.")

@bot.tree.command(name="softban", description="Ban and instantly unban a member to delete their recent messages.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(ban_members=True)
async def softban(interaction: discord.Interaction, member: discord.Member,
                  reason: app_commands.Range[str, 1, 300] = NO_REASON):
    deny = check_target(interaction, member)
    if deny:
        return await reply(interaction, deny, "err")
    await dm_user(member, interaction.guild, "softbanned", reason)
    await interaction.guild.ban(member, reason=f"Softban: {reason} | By {interaction.user}"[:500], delete_message_seconds=86400)
    await interaction.guild.unban(member, reason="Softban")
    await reply(interaction, f"{member.mention} was softbanned (messages from the last day deleted).")
    await mod_log(interaction.guild, "🧹 Member Softbanned", C.ORANGE, member, interaction.user, reason)

@bot.tree.command(name="kick", description="Kick a member.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(kick_members=True)
async def kick(interaction: discord.Interaction, member: discord.Member,
               reason: app_commands.Range[str, 1, 300] = NO_REASON):
    deny = check_target(interaction, member)
    if deny:
        return await reply(interaction, deny, "err")
    await dm_user(member, interaction.guild, "kicked", reason)
    await member.kick(reason=f"{reason} | By {interaction.user}"[:500])
    await reply(interaction, f"{member.mention} was kicked.")
    await mod_log(interaction.guild, "👢 Member Kicked", C.ORANGE, member, interaction.user, reason)

@bot.tree.command(name="mute", description="Timeout a member for the maximum time (27 days).")
@app_commands.guild_only()
@app_commands.checks.has_permissions(moderate_members=True)
async def mute(interaction: discord.Interaction, member: discord.Member,
               reason: app_commands.Range[str, 1, 300] = NO_REASON):
    deny = check_target(interaction, member)
    if deny:
        return await reply(interaction, deny, "err")
    await member.timeout(datetime.timedelta(days=27), reason=reason)
    await reply(interaction, f"{member.mention} was muted.")

@bot.tree.command(name="tempmute", description="Timeout a member for a number of minutes.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(moderate_members=True)
async def tempmute(interaction: discord.Interaction, member: discord.Member, minutes: app_commands.Range[int, 1, 38880],
                   reason: app_commands.Range[str, 1, 300] = NO_REASON):
    deny = check_target(interaction, member)
    if deny:
        return await reply(interaction, deny, "err")
    await dm_user(member, interaction.guild, f"timed out for {minutes} min", reason)
    await member.timeout(datetime.timedelta(minutes=minutes), reason=reason)
    await reply(interaction, f"{member.mention} was muted for **{minutes} minutes**.")

@bot.tree.command(name="unmute", description="Remove a member's timeout.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(moderate_members=True)
async def unmute(interaction: discord.Interaction, member: discord.Member):
    deny = check_target(interaction, member)
    if deny:
        return await reply(interaction, deny, "err")
    await member.timeout(None)
    await reply(interaction, f"{member.mention} was unmuted.")

@bot.tree.command(name="nick", description="Change or reset a member's nickname.")
@app_commands.guild_only()
@app_commands.describe(nickname="New nickname (leave empty to reset)")
@app_commands.checks.has_permissions(manage_nicknames=True)
async def nick(interaction: discord.Interaction, member: discord.Member, nickname: app_commands.Range[str, 1, 32] = None):
    if member.id != interaction.user.id:
        deny = check_target(interaction, member)
        if deny:
            return await reply(interaction, deny, "err")
    await member.edit(nick=nickname, reason=f"By {interaction.user}")
    await reply(interaction, f"{member.mention}'s nickname was {'set to **' + nickname + '**' if nickname else 'reset'}.")

@bot.tree.command(name="banlist", description="Show the latest banned users.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(ban_members=True)
async def banlist(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    entries = [b async for b in interaction.guild.bans(limit=25)]
    if not entries:
        return await reply(interaction, "Nobody is banned.", "info")
    lines = [f"`{b.user.id}` **{b.user}** — {(b.reason or NO_REASON)[:60]}" for b in entries]
    embed = make_embed(f"🔨 Banned Users ({len(entries)} shown)", "\n".join(lines)[:4000], C.ERR)
    await interaction.followup.send(embed=embed, ephemeral=True)

@bot.tree.command(name="vckick", description="Disconnect a member from their voice channel.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(move_members=True)
async def vckick(interaction: discord.Interaction, member: discord.Member):
    deny = check_target(interaction, member)
    if deny:
        return await reply(interaction, deny, "err")
    if not member.voice:
        return await reply(interaction, "That member isn't in a voice channel.", "err")
    await member.move_to(None, reason=f"By {interaction.user}")
    await reply(interaction, f"{member.mention} was disconnected from voice.")

@bot.tree.command(name="vcmute", description="Server-mute a member in voice.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(mute_members=True)
async def vcmute(interaction: discord.Interaction, member: discord.Member):
    deny = check_target(interaction, member)
    if deny:
        return await reply(interaction, deny, "err")
    await member.edit(mute=True, reason=f"By {interaction.user}")
    await reply(interaction, f"{member.mention} was muted in voice.")

@bot.tree.command(name="vcunmute", description="Remove a member's voice server-mute.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(mute_members=True)
async def vcunmute(interaction: discord.Interaction, member: discord.Member):
    await member.edit(mute=False, reason=f"By {interaction.user}")
    await reply(interaction, f"{member.mention} was unmuted in voice.")

@bot.tree.command(name="role-add", description="Give a role to a member.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_roles=True)
async def role_add(interaction: discord.Interaction, member: discord.Member, role: discord.Role):
    deny = check_role(interaction, role)
    if not deny and member.id != interaction.user.id:
        deny = check_target(interaction, member)
    if deny:
        return await reply(interaction, deny, "err")
    await member.add_roles(role, reason=f"By {interaction.user}")
    await reply(interaction, f"{role.mention} was given to {member.mention}.")

@bot.tree.command(name="role-remove", description="Take a role from a member.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_roles=True)
async def role_remove(interaction: discord.Interaction, member: discord.Member, role: discord.Role):
    deny = check_role(interaction, role)
    if not deny and member.id != interaction.user.id:
        deny = check_target(interaction, member)
    if deny:
        return await reply(interaction, deny, "err")
    await member.remove_roles(role, reason=f"By {interaction.user}")
    await reply(interaction, f"{role.mention} was taken from {member.mention}.")

# =====================================================
# CHANNEL & CHAT COMMANDS
# =====================================================
@bot.tree.command(name="lock", description="Lock this channel for @everyone.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_channels=True)
async def lock(interaction: discord.Interaction):
    await interaction.channel.set_permissions(interaction.guild.default_role, send_messages=False)
    await reply(interaction, "🔒 This channel is now locked.", "warn", ephemeral=False)

@bot.tree.command(name="unlock", description="Unlock this channel.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_channels=True)
async def unlock(interaction: discord.Interaction):
    await interaction.channel.set_permissions(interaction.guild.default_role, send_messages=None)
    await reply(interaction, "🔓 This channel is now unlocked.", "ok", ephemeral=False)

@bot.tree.command(name="hide", description="Hide this channel from @everyone.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_channels=True)
async def hide(interaction: discord.Interaction):
    await interaction.channel.set_permissions(interaction.guild.default_role, view_channel=False)
    await reply(interaction, "🙈 This channel is now hidden.", "warn")

@bot.tree.command(name="unhide", description="Make this channel visible to @everyone again.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_channels=True)
async def unhide(interaction: discord.Interaction):
    await interaction.channel.set_permissions(interaction.guild.default_role, view_channel=None)
    await reply(interaction, "👀 This channel is visible again.")

@bot.tree.command(name="lockdown", description="Lock every text channel for @everyone.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def lockdown(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    cfg = gcfg(guild.id)
    locked = cfg.setdefault("locked", [])
    count = 0
    for ch in guild.text_channels:
        if ch.overwrites_for(guild.default_role).send_messages is False:
            continue
        try:
            await ch.set_permissions(guild.default_role, send_messages=False, reason=f"Lockdown by {interaction.user}")
            if ch.id not in locked:
                locked.append(ch.id)
            count += 1
        except Exception:
            pass
    mark()
    await reply(interaction, f"🚨 Lockdown active: **{count}** channels locked. Use `/unlockdown` to undo.", "warn")
    await mod_log(guild, "🚨 Server Lockdown", C.ERR, interaction.user, interaction.user, extra=("Channels", str(count)))

@bot.tree.command(name="unlockdown", description="Unlock the channels locked by /lockdown.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def unlockdown(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    cfg = gcfg(guild.id)
    count = 0
    for cid in cfg.get("locked", []):
        ch = guild.get_channel(cid)
        if ch:
            try:
                await ch.set_permissions(guild.default_role, send_messages=None, reason=f"Unlockdown by {interaction.user}")
                count += 1
            except Exception:
                pass
    cfg["locked"] = []
    mark()
    await reply(interaction, f"✅ Lockdown lifted: **{count}** channels unlocked.")
    await mod_log(guild, "✅ Lockdown Lifted", C.OK, interaction.user, interaction.user, extra=("Channels", str(count)))

@bot.tree.command(name="slowmode", description="Set slowmode for this channel (seconds, 0 = off).")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_channels=True)
async def slowmode(interaction: discord.Interaction, seconds: app_commands.Range[int, 0, 21600]):
    await interaction.channel.edit(slowmode_delay=seconds)
    await reply(interaction, f"Slowmode set to **{seconds}s**." if seconds else "Slowmode disabled.")

@bot.tree.command(name="clear", description="Delete messages in bulk.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_messages=True)
async def clear(interaction: discord.Interaction, amount: app_commands.Range[int, 1, 100]):
    await interaction.response.defer(ephemeral=True)
    deleted = await interaction.channel.purge(limit=amount)
    await reply(interaction, f"Deleted **{len(deleted)}** messages.")

@bot.tree.command(name="clear-user", description="Delete a member's recent messages in this channel.")
@app_commands.guild_only()
@app_commands.describe(member="Member whose messages to delete", scan="How many recent messages to scan (max 100)")
@app_commands.checks.has_permissions(manage_messages=True)
async def clear_user(interaction: discord.Interaction, member: discord.Member, scan: app_commands.Range[int, 1, 100] = 100):
    await interaction.response.defer(ephemeral=True)
    deleted = await interaction.channel.purge(limit=scan, check=lambda m: m.author.id == member.id)
    await reply(interaction, f"Deleted **{len(deleted)}** messages from {member.mention}.")

# =====================================================
# WARNINGS
# =====================================================
@bot.tree.command(name="warn", description="Warn a member.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_messages=True)
async def warn(interaction: discord.Interaction, member: discord.Member, reason: app_commands.Range[str, 1, 300]):
    deny = check_target(interaction, member)
    if deny:
        return await reply(interaction, deny, "err")
    gid, uid = str(interaction.guild.id), str(member.id)
    warns = db["warns"].setdefault(gid, {}).setdefault(uid, [])
    warns.append(reason)
    mark()
    msg = f"{member.mention} was warned. Reason: {reason} (total: **{len(warns)}**)"
    if len(warns) >= AUTO_TIMEOUT_WARNS:
        try:
            await member.timeout(datetime.timedelta(minutes=AUTO_TIMEOUT_MINUTES), reason=f"{len(warns)} warnings")
            msg += f"\nReached {len(warns)} warnings: timed out for {AUTO_TIMEOUT_MINUTES} min."
        except Exception:
            pass
    await reply(interaction, msg, "warn")
    await mod_log(interaction.guild, "⚠️ Member Warned", C.WARN, member, interaction.user, reason,
                  extra=("Total Warnings", str(len(warns))))
    await dm_user(member, interaction.guild, "warned", reason)

@bot.tree.command(name="warnings", description="Show a member's warnings.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_messages=True)
async def warnings(interaction: discord.Interaction, member: discord.Member):
    user_warns = db["warns"].get(str(interaction.guild.id), {}).get(str(member.id), [])
    if not user_warns:
        return await reply(interaction, f"{member.mention} has no warnings.", "info")
    text = "\n".join(f"**{i + 1}.** {w}" for i, w in enumerate(user_warns))
    embed = make_embed(f"⚠️ Warnings • {member.name}", text, C.WARN)
    embed.set_thumbnail(url=member.display_avatar.url)
    await interaction.response.send_message(embed=embed, ephemeral=True)

@bot.tree.command(name="unwarn", description="Remove one warning by its number.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_messages=True)
async def unwarn(interaction: discord.Interaction, member: discord.Member, number: int):
    user_warns = db["warns"].get(str(interaction.guild.id), {}).get(str(member.id), [])
    if number < 1 or number > len(user_warns):
        return await reply(interaction, "Invalid warning number. Check `/warnings`.", "err")
    removed = user_warns.pop(number - 1)
    mark()
    await reply(interaction, f"Removed warning **{removed}** from {member.mention}.")

@bot.tree.command(name="clear-warnings", description="Remove all of a member's warnings.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def clear_warnings(interaction: discord.Interaction, member: discord.Member):
    db["warns"].get(str(interaction.guild.id), {}).pop(str(member.id), None)
    mark()
    await reply(interaction, f"All warnings for {member.mention} were cleared.")

# =====================================================
# COMMUNITY: ANNOUNCE, SAY, GIVEAWAY, POLL, AFK, SNIPE
# =====================================================
ANNOUNCE_COLORS = {
    "blue": C.MAIN, "green": C.OK, "red": C.ERR, "gold": C.GOLD, "purple": C.PURPLE, "dark": C.DARK,
}

@bot.tree.command(name="announce", description="Post an announcement as an embed.")
@app_commands.guild_only()
@app_commands.describe(
    channel="Where to post it", title="Announcement title",
    message="Text (write \\n for a new line)", color="Embed color",
    image_url="Optional big image link", ping="Optional mention above the embed")
@app_commands.choices(
    color=[app_commands.Choice(name=n.title(), value=n) for n in ANNOUNCE_COLORS],
    ping=[app_commands.Choice(name="No ping", value="none"),
          app_commands.Choice(name="@everyone", value="everyone"),
          app_commands.Choice(name="@here", value="here")])
@app_commands.checks.has_permissions(manage_guild=True)
async def announce(interaction: discord.Interaction, channel: discord.TextChannel,
                   title: app_commands.Range[str, 1, 200], message: app_commands.Range[str, 1, 3500],
                   color: app_commands.Choice[str] = None, image_url: str = None,
                   ping: app_commands.Choice[str] = None):
    col = ANNOUNCE_COLORS[color.value] if color else C.MAIN
    embed = discord.Embed(title=f"📢 {title}", description=message.replace("\\n", "\n"), color=col, timestamp=now())
    embed.set_author(name=interaction.user.display_name, icon_url=interaction.user.display_avatar.url)
    if interaction.guild.icon:
        embed.set_thumbnail(url=interaction.guild.icon.url)
    if image_url and image_url.startswith(("http://", "https://")):
        embed.set_image(url=image_url)
    embed.set_footer(text=f"{interaction.guild.name} • Announcement")

    content = None
    allow = discord.AllowedMentions.none()
    if ping and ping.value != "none":
        if interaction.user.guild_permissions.mention_everyone:
            content = "@everyone" if ping.value == "everyone" else "@here"
            allow = discord.AllowedMentions(everyone=True)
        else:
            return await reply(interaction, "You need the **Mention Everyone** permission to ping.", "err")
    try:
        await channel.send(content=content, embed=embed, allowed_mentions=allow)
    except discord.Forbidden:
        return await reply(interaction, f"I can't send messages in {channel.mention}.", "err")
    await reply(interaction, f"Announcement posted in {channel.mention}.")

@bot.tree.command(name="say", description="Make the bot send a plain message.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_messages=True)
async def say(interaction: discord.Interaction, message: str, channel: discord.TextChannel = None):
    target = channel or interaction.channel
    await target.send(message, allowed_mentions=discord.AllowedMentions.none())
    await reply(interaction, "Message sent.")

@bot.tree.command(name="giveaway", description="Start a giveaway.")
@app_commands.guild_only()
@app_commands.describe(minutes="Duration in minutes", prize="Prize", winners="Number of winners")
@app_commands.checks.has_permissions(manage_guild=True)
async def giveaway(interaction: discord.Interaction, minutes: app_commands.Range[int, 1, 10080],
                   prize: app_commands.Range[str, 1, 100], winners: app_commands.Range[int, 1, 20] = 1):
    end = time.time() + minutes * 60
    end_dt = datetime.datetime.fromtimestamp(end, datetime.timezone.utc)
    embed = make_embed(
        f"🎉 {prize}",
        f"React with 🎉 to enter!\n\n⏰ Ends: {discord.utils.format_dt(end_dt, 'R')}\n🏆 Winners: **{winners}**\n👤 Hosted by: {interaction.user.mention}",
        C.GOLD)
    await reply(interaction, "Giveaway started!")
    msg = await interaction.channel.send(embed=embed)
    await msg.add_reaction("🎉")
    db["giveaways"].append({"guild": interaction.guild.id, "channel": interaction.channel.id,
                            "message": msg.id, "end": end, "prize": prize, "winners": max(1, winners)})
    mark()

@bot.tree.command(name="poll", description="Start a reaction poll.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_messages=True)
async def poll(interaction: discord.Interaction, question: str, option1: str = None,
               option2: str = None, option3: str = None, option4: str = None):
    options = [o for o in (option1, option2, option3, option4) if o]
    if len(options) == 1:
        return await reply(interaction, "Add at least 2 options (or none for a Yes/No poll).", "err")
    embed = make_embed(f"📊 {question}", None, C.MAIN)
    embed.set_footer(text=f"Poll by {interaction.user.name}")
    if options:
        emojis = ["1️⃣", "2️⃣", "3️⃣", "4️⃣"]
        embed.description = "\n".join(f"{emojis[i]} {o}" for i, o in enumerate(options))
    else:
        emojis = ["✅", "❌"]
        embed.description = "✅ Yes\n❌ No"
    await reply(interaction, "Poll created.")
    msg = await interaction.channel.send(embed=embed)
    for em in emojis[:len(options) or 2]:
        await msg.add_reaction(em)

@bot.tree.command(name="afk", description="Set your AFK status; people who mention you are told.")
@app_commands.guild_only()
async def afk_cmd(interaction: discord.Interaction, reason: app_commands.Range[str, 1, 100] = "AFK"):
    db["afk"].setdefault(str(interaction.guild.id), {})[str(interaction.user.id)] = reason
    mark()
    await reply(interaction, f"💤 You're now AFK: {reason}", "info")

@bot.tree.command(name="snipe", description="Show the last deleted message in this channel.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_messages=True)
async def snipe(interaction: discord.Interaction):
    data = snipes.get(interaction.channel.id)
    if not data:
        return await reply(interaction, "No recently deleted messages in this channel.", "info")
    content, author, when = data
    embed = discord.Embed(description=content[:2000], color=C.ERR, timestamp=when)
    embed.set_author(name=str(author), icon_url=author.display_avatar.url)
    await interaction.response.send_message(embed=embed, ephemeral=True)

# =====================================================
# INFO COMMANDS
# =====================================================
@bot.tree.command(name="user-info", description="Show information about a user.")
@app_commands.guild_only()
async def user_info(interaction: discord.Interaction, member: discord.Member = None):
    m = member or interaction.user
    embed = make_embed(f"👤 {m.display_name}", None, m.color if m.color.value else C.MAIN)
    embed.add_field(name="Username", value=f"{m} (`{m.id}`)", inline=False)
    embed.add_field(name="Created", value=discord.utils.format_dt(m.created_at, "D"), inline=True)
    if m.joined_at:
        embed.add_field(name="Joined", value=discord.utils.format_dt(m.joined_at, "D"), inline=True)
    embed.add_field(name="Top Role", value=m.top_role.mention if not m.top_role.is_default() else "None", inline=True)
    warn_count = len(db["warns"].get(str(interaction.guild.id), {}).get(str(m.id), []))
    if warn_count and interaction.user.guild_permissions.manage_messages:
        embed.add_field(name="Warnings", value=str(warn_count), inline=True)
    roles = [r.mention for r in m.roles if r != interaction.guild.default_role]
    if roles:
        embed.add_field(name="Roles", value=" ".join(roles[-10:]), inline=False)
    embed.set_thumbnail(url=m.display_avatar.url)
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="server-info", description="Show information about this server.")
@app_commands.guild_only()
async def server_info(interaction: discord.Interaction):
    guild = interaction.guild
    embed = make_embed(f"🏰 {guild.name}", guild.description, C.PURPLE)
    embed.add_field(name="Members", value=str(guild.member_count), inline=True)
    embed.add_field(name="Created", value=discord.utils.format_dt(guild.created_at, "D"), inline=True)
    embed.add_field(name="Owner", value=guild.owner.mention if guild.owner else "?", inline=True)
    embed.add_field(name="Channels", value=str(len(guild.channels)), inline=True)
    embed.add_field(name="Roles", value=str(len(guild.roles)), inline=True)
    embed.add_field(name="Boosts", value=str(guild.premium_subscription_count or 0), inline=True)
    if guild.icon:
        embed.set_thumbnail(url=guild.icon.url)
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="role-info", description="Show information about a role.")
@app_commands.guild_only()
async def role_info(interaction: discord.Interaction, role: discord.Role):
    embed = make_embed(f"🎭 {role.name}", None, role.color if role.color.value else C.MAIN)
    embed.add_field(name="ID", value=str(role.id), inline=True)
    embed.add_field(name="Members", value=str(len(role.members)), inline=True)
    embed.add_field(name="Color", value=str(role.color), inline=True)
    embed.add_field(name="Mentionable", value="Yes" if role.mentionable else "No", inline=True)
    embed.add_field(name="Hoisted", value="Yes" if role.hoist else "No", inline=True)
    embed.add_field(name="Created", value=discord.utils.format_dt(role.created_at, "D"), inline=True)
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="avatar", description="Show a user's avatar.")
async def avatar(interaction: discord.Interaction, member: discord.Member = None):
    m = member or interaction.user
    embed = make_embed(f"🖼️ {m.display_name}", None, C.MAIN)
    embed.set_image(url=m.display_avatar.url)
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="ping", description="Show the bot's latency.")
async def ping(interaction: discord.Interaction):
    await reply(interaction, f"🏓 Pong! `{round(bot.latency * 1000)} ms`", "info")

@bot.tree.command(name="bot-info", description="Show information about the bot.")
async def bot_info(interaction: discord.Interaction):
    up = int(time.time() - START_TIME)
    d, rem = divmod(up, 86400)
    h, rem = divmod(rem, 3600)
    m, _ = divmod(rem, 60)
    embed = make_embed("🤖 Eternal", "Moderation, protection and community tools.", C.MAIN)
    embed.add_field(name="Servers", value=str(len(bot.guilds)), inline=True)
    embed.add_field(name="Users", value=str(sum(g.member_count or 0 for g in bot.guilds)), inline=True)
    embed.add_field(name="Latency", value=f"{round(bot.latency * 1000)} ms", inline=True)
    embed.add_field(name="Uptime", value=f"{d}d {h}h {m}m", inline=True)
    embed.add_field(name="discord.py", value=discord.__version__, inline=True)
    embed.set_thumbnail(url=bot.user.display_avatar.url)
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="partner-stats", description="Show partner statistics.")
async def partner_stats(interaction: discord.Interaction):
    data = load_partner_data()
    embed = make_embed("🤝 Partner Statistics", None, C.OK)
    embed.add_field(name="📅 Today", value=str(data["daily"]), inline=True)
    embed.add_field(name="📊 This Week", value=str(data["weekly"]), inline=True)
    embed.add_field(name="🏆 All Time", value=str(data["total"]), inline=True)
    await interaction.response.send_message(embed=embed)

# =====================================================
# SETUP COMMANDS
# =====================================================
@bot.tree.command(name="log-channel", description="Choose the channel where logs are sent.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def log_channel(interaction: discord.Interaction, channel: discord.TextChannel):
    gcfg(interaction.guild.id)["log_channel"] = channel.id
    mark()
    await reply(interaction, f"Logs will now be sent to {channel.mention}.")

@bot.tree.command(name="backup-now", description="Back up the bot's data right now.")
@app_commands.checks.has_permissions(administrator=True)
async def backup_now(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    if not backup_ready:
        return await reply(interaction, "Backups are off (the restore at startup failed). Check the Render logs.", "err")
    ok = await do_backup(force=True)
    await reply(interaction, "Backup saved." if ok else "Backup failed, check the logs.", "ok" if ok else "err")

@bot.tree.command(name="partner-reset", description="Reset the partner counters.")
@app_commands.checks.has_permissions(administrator=True)
async def partner_reset(interaction: discord.Interaction):
    save_partner_data(default_partner_data())
    await reply(interaction, "Partner counters were reset.")

# --- Welcome / Goodbye setup ---
GREET_HELP = "Placeholders: {user} {username} {server} {count} — write \\n for a new line"

async def save_greet(interaction, kind, channel, title, description, image_url, greet_message):
    if image_url and not image_url.startswith(("http://", "https://")):
        return await reply(interaction, "The image must be a direct link starting with http:// or https://", "err")
    cfg = gcfg(interaction.guild.id)
    cfg[kind] = {"channel": channel.id, "title": title, "description": description,
                 "image": image_url, "message": greet_message}
    mark()
    await reply(interaction, f"{kind.title()} message is set to {channel.mention}. Preview below.")
    content, e = build_greet(cfg[kind], interaction.user, kind)
    await interaction.followup.send(content=content or None, embed=e, ephemeral=True)

async def test_greet(interaction, kind):
    block = greet_block(interaction.guild.id, kind)
    if not block or not block.get("channel"):
        return await reply(interaction, f"No {kind} message is set up. Use `/{kind}-setup` first.", "err")
    ch = interaction.guild.get_channel(block["channel"])
    if not ch:
        return await reply(interaction, "The saved channel no longer exists. Run the setup again.", "err")
    content, e = build_greet(block, interaction.user, kind)
    await ch.send(content=content or None, embed=e, allowed_mentions=discord.AllowedMentions(users=True))
    await reply(interaction, f"Test {kind} message sent to {ch.mention}.")

async def disable_greet(interaction, kind):
    cfg = gcfg(interaction.guild.id)
    cfg.pop(kind, None)
    if cfg.get("welcome_channel"):
        cfg.pop("welcome_channel", None)
    mark()
    await reply(interaction, f"{kind.title()} messages are now disabled.", "warn")

@bot.tree.command(name="welcome-setup", description="Set up the welcome message (greet text + embed).")
@app_commands.guild_only()
@app_commands.describe(
    channel="Channel for welcome messages",
    title="Embed title",
    description=f"Embed text. {GREET_HELP}",
    image_url="Big image link shown in the embed",
    greet_message="Text above the embed (default: {user} ping)")
@app_commands.checks.has_permissions(manage_guild=True)
async def welcome_setup(interaction: discord.Interaction, channel: discord.TextChannel,
                        title: app_commands.Range[str, 1, 200] = None,
                        description: app_commands.Range[str, 1, 1500] = None,
                        image_url: str = None, greet_message: app_commands.Range[str, 1, 500] = None):
    await save_greet(interaction, "welcome", channel, title, description, image_url, greet_message)

@bot.tree.command(name="welcome-test", description="Send a test welcome message as yourself.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def welcome_test(interaction: discord.Interaction):
    await test_greet(interaction, "welcome")

@bot.tree.command(name="welcome-disable", description="Turn off welcome messages.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def welcome_disable(interaction: discord.Interaction):
    await disable_greet(interaction, "welcome")

@bot.tree.command(name="goodbye-setup", description="Set up the goodbye message (greet text + embed).")
@app_commands.guild_only()
@app_commands.describe(
    channel="Channel for goodbye messages",
    title="Embed title",
    description=f"Embed text. {GREET_HELP}",
    image_url="Big image link shown in the embed",
    greet_message="Optional text above the embed")
@app_commands.checks.has_permissions(manage_guild=True)
async def goodbye_setup(interaction: discord.Interaction, channel: discord.TextChannel,
                        title: app_commands.Range[str, 1, 200] = None,
                        description: app_commands.Range[str, 1, 1500] = None,
                        image_url: str = None, greet_message: app_commands.Range[str, 1, 500] = None):
    await save_greet(interaction, "goodbye", channel, title, description, image_url, greet_message)

@bot.tree.command(name="goodbye-test", description="Send a test goodbye message as yourself.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def goodbye_test(interaction: discord.Interaction):
    await test_greet(interaction, "goodbye")

@bot.tree.command(name="goodbye-disable", description="Turn off goodbye messages.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def goodbye_disable(interaction: discord.Interaction):
    await disable_greet(interaction, "goodbye")

@bot.tree.command(name="autorole", description="Set the role given automatically to new members.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def autorole(interaction: discord.Interaction, role: discord.Role):
    deny = check_role(interaction, role)
    if deny:
        return await reply(interaction, deny, "err")
    gcfg(interaction.guild.id)["autorole"] = role.id
    mark()
    await reply(interaction, f"New members will receive {role.mention}.")

@bot.tree.command(name="ticket-setup", description="Send the ticket panel to a channel.")
@app_commands.guild_only()
@app_commands.describe(channel="Where to send the panel", staff_role="Role that can see tickets", category="Category for new tickets")
@app_commands.checks.has_permissions(manage_guild=True)
async def ticket_setup(interaction: discord.Interaction, channel: discord.TextChannel,
                       staff_role: discord.Role = None, category: discord.CategoryChannel = None):
    cfg = gcfg(interaction.guild.id)
    cfg["ticket_staff"] = staff_role.id if staff_role else None
    cfg["ticket_category"] = category.id if category else None
    mark()
    embed = make_embed("🎫 Support Center",
                       "Need help? Press the button below to open a private support channel.", C.MAIN)
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="Open Ticket", style=discord.ButtonStyle.primary, emoji="🎫", custom_id="ticket_open"))
    await channel.send(embed=embed, view=view)
    await reply(interaction, f"Ticket panel sent to {channel.mention}.")

@bot.tree.command(name="role-panel", description="Create a panel where members get roles with buttons.")
@app_commands.guild_only()
@app_commands.describe(title="Panel title", role1="Role 1", role2="Role 2", role3="Role 3", role4="Role 4", role5="Role 5")
@app_commands.checks.has_permissions(manage_roles=True)
async def role_panel(interaction: discord.Interaction, title: app_commands.Range[str, 1, 100], role1: discord.Role,
                     role2: discord.Role = None, role3: discord.Role = None,
                     role4: discord.Role = None, role5: discord.Role = None):
    roles = [r for r in (role1, role2, role3, role4, role5) if r]
    for r in roles:
        deny = check_role(interaction, r)
        if deny:
            return await reply(interaction, f"{r.name}: {deny}", "err")
    embed = make_embed(f"🎭 {title}", "Press a button to get or drop a role:\n\n" + "\n".join(r.mention for r in roles), C.MAIN)
    view = discord.ui.View(timeout=None)
    for r in roles:
        view.add_item(discord.ui.Button(label=r.name, style=discord.ButtonStyle.secondary, custom_id=f"rp:{r.id}"))
    await interaction.channel.send(embed=embed, view=view)
    await reply(interaction, "Role panel created.")

# =====================================================
# AUTOMOD TOGGLES + BAD WORDS
# =====================================================
async def am_toggle(interaction, key, label, enabled):
    gcfg(interaction.guild.id)[key] = enabled
    mark()
    await reply(interaction, f"**{label}** is now **{'enabled' if enabled else 'disabled'}**.", "ok" if enabled else "warn")

@bot.tree.command(name="automod-spam", description="Turn spam protection on or off.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def automod_spam(interaction: discord.Interaction, enabled: bool):
    await am_toggle(interaction, "am_spam", "Spam protection", enabled)

@bot.tree.command(name="automod-invites", description="Turn the invite link blocker on or off.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def automod_invites(interaction: discord.Interaction, enabled: bool):
    await am_toggle(interaction, "am_invite", "Invite link blocker", enabled)

@bot.tree.command(name="automod-badwords", description="Turn the bad word filter on or off.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def automod_badwords(interaction: discord.Interaction, enabled: bool):
    await am_toggle(interaction, "am_badwords", "Bad word filter", enabled)

@bot.tree.command(name="automod-mentions", description="Turn mass mention protection on or off.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def automod_mentions(interaction: discord.Interaction, enabled: bool):
    await am_toggle(interaction, "am_mention", "Mass mention protection", enabled)

@bot.tree.command(name="badword-add", description="Add a banned word.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def badword_add(interaction: discord.Interaction, word: str):
    words = gcfg(interaction.guild.id).setdefault("badwords", [])
    w = word.lower().strip()
    if w in words:
        return await reply(interaction, "That word is already in the list.", "warn")
    words.append(w)
    mark()
    await reply(interaction, f"`{w}` was added to the banned words.")

@bot.tree.command(name="badword-remove", description="Remove a banned word.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def badword_remove(interaction: discord.Interaction, word: str):
    words = gcfg(interaction.guild.id).setdefault("badwords", [])
    w = word.lower().strip()
    if w not in words:
        return await reply(interaction, "That word isn't in the list.", "err")
    words.remove(w)
        mark()
    await reply(interaction, f"`{w}` was removed from the banned words.")

@bot.tree.command(name="badword-list", description="Show the banned words.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def badword_list(interaction: discord.Interaction):
    words = gcfg(interaction.guild.id).get("badwords", [])
    if not words:
        return await reply(interaction, "The banned word list is empty.", "info")
    await reply(interaction, "Banned words: " + ", ".join(f"`{w}`" for w in words), "info")

@bot.tree.command(name="dice", description="Roll a dice.")
async def dice(interaction: discord.Interaction, sides: app_commands.Range[int, 2, 1000] = 6):
    await reply(interaction, f"🎲 You rolled **{random.randint(1, sides)}** (1-{sides})", "info", ephemeral=False)

@bot.tree.command(name="coinflip", description="Flip a coin.")
async def coinflip(interaction: discord.Interaction):
    await reply(interaction, f"🪙 **{random.choice(['Heads', 'Tails'])}**", "info", ephemeral=False)

@bot.tree.command(name="8ball", description="Ask the magic 8-ball.")
async def eight_ball(interaction: discord.Interaction, question: str):
    answers = ["Yes.", "No.", "Maybe.", "Definitely!", "Not likely.", "Ask again later.", "Without a doubt.", "I wouldn't count on it."]
    await reply(interaction, f"🎱 {random.choice(answers)}", "info", ephemeral=False)

# =====================================================
# START
# =====================================================
if __name__ == "__main__":
    if not TOKEN:
        print("DISCORD_TOKEN is missing! Add it in Render > Environment.")
        sys.exit(1)
    keep_alive()
    bot.run(TOKEN)
