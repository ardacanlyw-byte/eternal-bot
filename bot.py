import os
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

# --- RENDER PORT UYARISINI ÇÖZMEK İÇİN WEB SUNUCUSU ---
app = Flask('')

@app.route('/')
def home():
    return "Bot aktif ve çalışıyor!"

def run_web():
    port = int(os.environ.get("PORT", 8080))
    app.run(host='0.0.0.0', port=port)

def keep_alive():
    threading.Thread(target=run_web, daemon=True).start()
# -----------------------------------------------------

load_dotenv()
TOKEN = os.getenv('DISCORD_TOKEN')

LOG_CHANNEL_NAME = "︰꒷❗・log"
PARTNER_KEYWORD = "partners"

AUTO_TIMEOUT_WARNS = 3      # Bu kadar uyarıda otomatik timeout
AUTO_TIMEOUT_MINUTES = 60   # Otomatik timeout süresi
XP_COOLDOWN = 60            # XP kazanma bekleme süresi (sn)
SPAM_LIMIT = 6              # 6 saniyede bu kadar mesaj = spam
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
        # Kapanmadan (deploy/yeniden başlatma) önce son bir yedek al
        try:
            await asyncio.wait_for(do_backup(force=True), timeout=15)
        except Exception as e:
            print("Kapanış yedeği alınamadı:", e)
        await super().close()

bot = EternalBot(command_prefix="!", intents=intents,
                 allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True, replied_user=False))

def now():
    return datetime.datetime.now(datetime.timezone.utc)

def get_log_channel(guild):
    if guild is None:
        return None
    return discord.utils.get(guild.text_channels, name=LOG_CHANNEL_NAME)

async def send_log(guild, embed):
    ch = get_log_channel(guild)
    if ch:
        try:
            await ch.send(embed=embed)
        except Exception as e:
            print("Log gönderilemedi:", e)

def log_embed(title, color):
    return discord.Embed(title=title, color=color, timestamp=now())

# =====================================================
# VERİ DEPOLAMA (data.json)
# Not: Render ücretsiz planda dosyalar yeniden başlatmada sıfırlanır.
# =====================================================
DATA_FILE = "data.json"
db = {
    "guilds": {},      # sunucu ayarları
    "xp": {},          # xp[gid][uid] = xp
    "warns": {},       # warns[gid][uid] = [sebepler]
    "afk": {},         # afk[gid][uid] = sebep
    "level_roles": {}, # level_roles[gid][seviye] = rol_id
    "giveaways": [],
    "tempbans": [],
}
dirty = False
backup_dirty = False   # Discord yedeği gerekiyor mu?
backup_ready = False   # Geri yükleme başarılı olmadan yedek alınmaz (veri ezilmesin diye)

def load_db():
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                db.update(saved)
        except Exception as e:
            print("data.json okunamadı:", e)

def save_db():
    global dirty
    try:
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(db, f, ensure_ascii=False, indent=2)
        dirty = False
    except Exception as e:
        print("data.json yazılamadı:", e)

def mark():
    global dirty, backup_dirty
    dirty = True
    backup_dirty = True

def gcfg(gid):
    return db["guilds"].setdefault(str(gid), {})

load_db()

# --- PARTNER VERİSİ ---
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

# --- SEVİYE HESABI ---
def level_from_xp(xp):
    return int((xp / 50) ** 0.5)

def xp_for_level(level):
    return 50 * level * level

# Bellek içi takipçiler
spam_tracker = defaultdict(list)
last_xp_time = {}
snipes = {}

# =====================================================
# ÜCRETSİZ YEDEKLEME (Discord'daki gizli kanala)
# Render yeniden başlayınca dosyalar silinir; bot verileri bu kanaldan geri yükler.
# =====================================================
BACKUP_CHANNEL_NAME = "bot-yedek"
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
        topic="Bot veri yedeği - bu kanalı silme!", reason="Bot veri yedeği"
    )

async def restore_backup():
    global backup_ready
    try:
        ch = await get_backup_channel(create=True)
        if ch is None:
            print("Yedek kanalı için sunucu bulunamadı.")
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
                with open(DATA_FILE, "w", encoding="utf-8") as f:
                    f.write(raw.decode("utf-8"))
            if "partners.json" in files:
                raw = await files["partners.json"].read()
                json.loads(raw.decode("utf-8"))  # geçerli mi kontrol et
                with open(PARTNERS_FILE, "w", encoding="utf-8") as f:
                    f.write(raw.decode("utf-8"))
            print("Yedek başarıyla geri yüklendi.")
            break
        backup_ready = True
    except Exception as e:
        # Hata olursa yedek almayı kapalı tut ki eski yedek ezilmesin
        print("Yedek geri yüklenemedi, yedekleme kapalı:", e)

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
        await ch.send(content=f"📦 Yedek • {discord.utils.format_dt(now(), 'f')}", files=files)
        # Son 2 yedek kalsın, eskileri sil
        mine = [m async for m in ch.history(limit=15) if m.author.id == bot.user.id]
        for m in mine[2:]:
            try:
                await m.delete()
            except Exception:
                pass
        return True
    except Exception as e:
        backup_dirty = True
        print("Yedek alınamadı:", e)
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
    print(f'{bot.user} aktif ve çalışıyor!')
    if not startup_done:
        startup_done = True
        await restore_backup()   # önce yedeği geri yükle, sonra görevleri başlat
    try:
        synced = await bot.tree.sync()
        print(f"{len(synced)} adet slash komutu senkronize edildi.")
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
# ARKA PLAN GÖREVLERİ (otomatik kayıt, tempban, çekiliş)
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
    embed = discord.Embed(title=f"🎉 {g['prize']}", color=discord.Color.dark_gray(), timestamp=now())
    if winners:
        mentions = ", ".join(w.mention for w in winners)
        embed.description = f"**Çekiliş bitti!**\nKazanan(lar): {mentions}"
        await ch.send(f"🎊 Tebrikler {mentions}! **{g['prize']}** kazandınız!", reference=msg)
    else:
        embed.description = "**Çekiliş bitti!**\nYeterli katılım olmadı."
        await ch.send("Çekilişe kimse katılmadığı için kazanan yok.", reference=msg)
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
                    await guild.unban(discord.Object(id=tb["user_id"]), reason="Tempban süresi doldu")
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
                await send_log(g, log_embed("✅ Raid Modu Sona Erdi", discord.Color.green()))

# =====================================================
# LOG SİSTEMLERİ
# =====================================================

@bot.event
async def on_message_delete(message):
    if message.guild is None or (message.author and message.author.bot):
        return
    if message.content:
        snipes[message.channel.id] = (message.content, message.author, now())
    e = log_embed("🗑️ Mesaj Silindi", discord.Color.red())
    e.add_field(name="Kanal", value=message.channel.mention, inline=True)
    e.add_field(name="Yazar", value=message.author.mention if message.author else "Bilinmiyor", inline=True)
    e.add_field(name="İçerik", value=(message.content or "İçerik yok (Medya vb.)")[:1024], inline=False)
    await send_log(message.guild, e)

@bot.event
async def on_message_edit(before, after):
    if before.guild is None or before.author.bot or before.content == after.content:
        return
    e = log_embed("✏️ Mesaj Düzenlendi", discord.Color.orange())
    e.add_field(name="Kanal", value=before.channel.mention, inline=True)
    e.add_field(name="Yazar", value=before.author.mention, inline=True)
    e.add_field(name="Eski", value=(before.content or "-")[:1024], inline=False)
    e.add_field(name="Yeni", value=(after.content or "-")[:1024], inline=False)
    e.add_field(name="Mesaja Git", value=f"[Tıkla]({after.jump_url})", inline=False)
    await send_log(before.guild, e)

@bot.event
async def on_member_ban(guild, user):
    e = log_embed("🔨 Kullanıcı Yasaklandı (Ban)", discord.Color.dark_red())
    e.add_field(name="Kullanıcı", value=f"{user} ({user.id})", inline=False)
    try:
        async for entry in guild.audit_logs(limit=5, action=discord.AuditLogAction.ban):
            if entry.target and entry.target.id == user.id:
                e.add_field(name="Yetkili", value=entry.user.mention, inline=True)
                e.add_field(name="Sebep", value=entry.reason or "Belirtilmedi", inline=True)
                break
    except Exception:
        pass
    await send_log(guild, e)

@bot.event
async def on_member_unban(guild, user):
    e = log_embed("🔓 Yasak Kaldırıldı (Unban)", discord.Color.green())
    e.add_field(name="Kullanıcı", value=f"{user} ({user.id})", inline=False)
    await send_log(guild, e)

def fmt_text(text, member):
    return (text.replace("{user}", member.mention)
                .replace("{name}", member.name)
                .replace("{server}", member.guild.name)
                .replace("{count}", str(member.guild.member_count)))

@bot.event
async def on_member_join(member):
    if await antiraid_check(member):
        return
    e = log_embed("📥 Üye Katıldı", discord.Color.green())
    e.add_field(name="Üye", value=f"{member.mention} ({member.id})", inline=False)
    e.add_field(name="Hesap Tarihi", value=member.created_at.strftime("%d-%m-%Y"), inline=True)
    e.set_thumbnail(url=member.display_avatar.url)
    await send_log(member.guild, e)

    cfg = gcfg(member.guild.id)
    # Otomatik rol
    if cfg.get("autorole") and not member.bot:
        role = member.guild.get_role(cfg["autorole"])
        if role:
            try:
                await member.add_roles(role, reason="Otomatik rol")
            except Exception as ex:
                print("Otomatik rol verilemedi:", ex)
    # Hoş geldin mesajı
    if cfg.get("welcome_channel"):
        ch = member.guild.get_channel(cfg["welcome_channel"])
        if ch:
            text = cfg.get("welcome_message") or "Hoş geldin {user}! **{server}** sunucusunun **{count}.** üyesisin 🎉"
            we = discord.Embed(description=fmt_text(text, member), color=discord.Color.green(), timestamp=now())
            we.set_author(name="Yeni Üye!", icon_url=member.display_avatar.url)
            we.set_thumbnail(url=member.display_avatar.url)
            try:
                await ch.send(content=member.mention, embed=we)
            except Exception:
                pass

@bot.event
async def on_member_remove(member):
    e = log_embed("📤 Üye Ayrıldı", discord.Color.dark_orange())
    e.add_field(name="Üye", value=f"{member} ({member.id})", inline=False)
    e.set_thumbnail(url=member.display_avatar.url)
    await send_log(member.guild, e)

    cfg = gcfg(member.guild.id)
    if cfg.get("welcome_channel"):
        ch = member.guild.get_channel(cfg["welcome_channel"])
        if ch:
            le = discord.Embed(description=f"👋 **{member.name}** sunucudan ayrıldı. Kalan üye: **{member.guild.member_count}**",
                               color=discord.Color.dark_orange())
            try:
                await ch.send(embed=le)
            except Exception:
                pass

@bot.event
async def on_member_update(before, after):
    if before.roles != after.roles:
        added = [r.mention for r in after.roles if r not in before.roles]
        removed = [r.mention for r in before.roles if r not in after.roles]
        e = log_embed("🎭 Roller Güncellendi", discord.Color.blurple())
        e.add_field(name="Üye", value=after.mention, inline=False)
        if added:
            e.add_field(name="Eklenen", value=", ".join(added), inline=False)
        if removed:
            e.add_field(name="Kaldırılan", value=", ".join(removed), inline=False)
        await send_log(after.guild, e)
    if before.nick != after.nick:
        e = log_embed("📝 Takma Ad Değişti", discord.Color.blue())
        e.add_field(name="Üye", value=after.mention, inline=False)
        e.add_field(name="Eski", value=before.nick or "Yok", inline=True)
        e.add_field(name="Yeni", value=after.nick or "Yok", inline=True)
        await send_log(after.guild, e)
    if before.timed_out_until != after.timed_out_until:
        if after.timed_out_until:
            e = log_embed("🔇 Üye Susturuldu (Timeout)", discord.Color.dark_gold())
            e.add_field(name="Üye", value=after.mention, inline=True)
            e.add_field(name="Bitiş", value=discord.utils.format_dt(after.timed_out_until, "R"), inline=True)
        else:
            e = log_embed("🔊 Susturma Kaldırıldı", discord.Color.green())
            e.add_field(name="Üye", value=after.mention, inline=True)
        await send_log(after.guild, e)

@bot.event
async def on_voice_state_update(member, before, after):
    if before.channel == after.channel:
        return
    if before.channel is None:
        desc = f"{member.mention} → {after.channel.mention} kanalına girdi"
        title, color = "🎙️ Ses Kanalına Giriş", discord.Color.green()
    elif after.channel is None:
        desc = f"{member.mention} → {before.channel.mention} kanalından çıktı"
        title, color = "🎙️ Ses Kanalından Çıkış", discord.Color.red()
    else:
        desc = f"{member.mention}: {before.channel.mention} → {after.channel.mention}"
        title, color = "🎙️ Ses Kanalı Değişti", discord.Color.orange()
    e = log_embed(title, color)
    e.description = desc
    await send_log(member.guild, e)

@bot.event
async def on_guild_channel_create(channel):
    e = log_embed("📁 Kanal Oluşturuldu", discord.Color.green())
    e.add_field(name="Kanal", value=f"{channel.mention} ({channel.name})", inline=False)
    await send_log(channel.guild, e)

@bot.event
async def on_guild_channel_delete(channel):
    info = snapshot_channel(channel)
    if info:
        channel_cache[channel.id] = info
        while len(channel_cache) > 300:
            channel_cache.pop(next(iter(channel_cache)))
    e = log_embed("🗑️ Kanal Silindi", discord.Color.red())
    e.add_field(name="Kanal", value=channel.name, inline=False)
    await send_log(channel.guild, e)

@bot.event
async def on_guild_role_create(role):
    e = log_embed("🆕 Rol Oluşturuldu", discord.Color.green())
    e.add_field(name="Rol", value=f"{role.mention} ({role.name})", inline=False)
    await send_log(role.guild, e)

@bot.event
async def on_guild_role_delete(role):
    role_cache[role.id] = {"name": role.name, "permissions": role.permissions.value,
                           "color": role.colour.value, "hoist": role.hoist, "mentionable": role.mentionable}
    while len(role_cache) > 300:
        role_cache.pop(next(iter(role_cache)))
    e = log_embed("🗑️ Rol Silindi", discord.Color.red())
    e.add_field(name="Rol", value=role.name, inline=False)
    await send_log(role.guild, e)

# =====================================================
# ANTI-NUKE + ANTI-RAID KORUMASI
# =====================================================
RAID_JOIN_LIMIT = 6        # Bu kadar üye...
RAID_WINDOW = 10           # ...bu kadar saniyede girerse raid sayılır
RAID_MODE_SECONDS = 600    # Raid modu süresi (10 dk)

# (isim, limit, saniye): bir kişi bu sürede limiti aşarsa cezalandırılır
NUKE_LIMITS = {
    discord.AuditLogAction.channel_delete: ("kanal silme", 3, 10),
    discord.AuditLogAction.channel_create: ("kanal oluşturma", 6, 10),
    discord.AuditLogAction.role_delete: ("rol silme", 3, 10),
    discord.AuditLogAction.role_create: ("rol oluşturma", 6, 10),
    discord.AuditLogAction.ban: ("üye yasaklama", 4, 10),
    discord.AuditLogAction.kick: ("üye atma", 4, 10),
    discord.AuditLogAction.webhook_create: ("webhook oluşturma", 3, 10),
}

nuke_tracker = defaultdict(list)
nuke_punished = {}
join_tracker = defaultdict(list)
raid_until = {}

def is_safe_user(guild, user_id):
    """Sunucu sahibi, botun kendisi ve güvenli listedekiler cezalandırılmaz."""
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
        results.append("Yasaklandı")
    except Exception:
        results.append("Yasaklanamadı")
        member = guild.get_member(user.id)
        if member:
            removable = [r for r in member.roles if not r.is_default() and not r.managed and r < guild.me.top_role]
            try:
                if removable:
                    await member.remove_roles(*removable, reason="Anti-Nuke")
                    results.append("Rolleri alındı")
            except Exception:
                results.append("Roller alınamadı")
    return ", ".join(results)

# --- Nuke sonrası geri yükleme ---
deleted_by = defaultdict(list)   # (guild_id, kullanıcı_id) -> [(tür, id, zaman)]
channel_cache = {}               # silinen kanal bilgileri
role_cache = {}                  # silinen rol bilgileri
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
    """Saldırganın sildiği kanal ve rolleri yeniden oluşturur. (kanal sayısı, rol sayısı) döner."""
    t = time.time()
    items = [x for x in deleted_by.get((guild.id, user_id), [])
             if t - x[2] < 300 and x[1] not in restored_ids]
    if not items:
        return 0, 0
    for _, i, _ in items:
        restored_ids.add(i)
    role_map, r_count, c_count = {}, 0, 0

    # Önce roller
    for kind, i, _ in items:
        if kind != "role" or i not in role_cache:
            continue
        info = role_cache[i]
        try:
            new = await guild.create_role(
                name=info["name"], permissions=discord.Permissions(info["permissions"]),
                colour=discord.Colour(info["color"]), hoist=info["hoist"],
                mentionable=info["mentionable"], reason="Anti-Nuke: silinen rol geri yüklendi")
            role_map[i] = new
            r_count += 1
        except Exception as ex:
            print("Rol geri yüklenemedi:", ex)

    # Sonra kanallar (önce kategoriler)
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
                ch = await guild.create_category(info["name"], overwrites=ow, reason="Anti-Nuke: geri yüklendi")
                cat_map[info["id"]] = ch
            elif info["kind"] == "text":
                ch = await guild.create_text_channel(
                    info["name"], category=category, topic=info.get("topic"), nsfw=info.get("nsfw", False),
                    slowmode_delay=info.get("slowmode", 0), overwrites=ow, reason="Anti-Nuke: geri yüklendi")
            else:
                ch = await guild.create_voice_channel(
                    info["name"], category=category,
                    bitrate=min(info.get("bitrate", 64000), guild.bitrate_limit),
                    user_limit=info.get("user_limit", 0), overwrites=ow, reason="Anti-Nuke: geri yüklendi")
            try:
                await ch.edit(position=info["position"])
            except Exception:
                pass
            c_count += 1
        except Exception as ex:
            print("Kanal geri yüklenemedi:", ex)
    return c_count, r_count

async def late_restore(guild, user_id):
    """Saldırgan banlandıktan sonra gecikmeli gelen silmeleri de geri yükler."""
    await asyncio.sleep(6)
    c, r = await restore_after_nuke(guild, user_id)
    if c or r:
        e = log_embed("♻️ Anti-Nuke: Ek Geri Yükleme", discord.Color.green())
        e.add_field(name="Sonuç", value=f"{c} kanal, {r} rol yeniden oluşturuldu", inline=False)
        await send_log(guild, e)

@bot.event
async def on_audit_log_entry_create(entry):
    guild = entry.guild
    if guild is None or entry.user is None:
        return
    cfg = gcfg(guild.id)

    # --- Yetkisiz bot ekleme koruması ---
    if entry.action == discord.AuditLogAction.bot_add:
        if cfg.get("antibot", True) and not is_safe_user(guild, entry.user.id):
            target_id = getattr(entry.target, "id", None)
            kicked = False
            if target_id:
                try:
                    await guild.kick(discord.Object(id=target_id), reason="Anti-Bot: yetkisiz bot ekleme")
                    kicked = True
                except Exception:
                    pass
            e = log_embed("🤖 Yetkisiz Bot Ekleme Engellendi", discord.Color.red())
            e.add_field(name="Ekleyen", value=f"{entry.user.mention} ({entry.user.id})", inline=False)
            e.add_field(name="Bot", value=f"<@{target_id}>" if target_id else "?", inline=True)
            e.add_field(name="Sonuç", value="Bot atıldı" if kicked else "Bot atılamadı, elle kontrol et!", inline=True)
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
    result = await punish_executor(guild, entry.user, f"{secs} sn içinde {count}+ {name}")
    e = log_embed("🚨 ANTI-NUKE: Saldırı Engellendi", discord.Color.red())
    e.add_field(name="Kişi", value=f"{entry.user.mention} ({entry.user.id})", inline=False)
    e.add_field(name="Sebep", value=f"{secs} saniyede {count}+ {name}", inline=False)
    e.add_field(name="Uygulanan Ceza", value=result, inline=False)
    r_ch, r_roles = await restore_after_nuke(guild, entry.user.id)
    if r_ch or r_roles:
        e.add_field(name="Geri Yükleme", value=f"{r_ch} kanal, {r_roles} rol yeniden oluşturuldu", inline=False)
    await notify_owner(guild, e)
    asyncio.create_task(late_restore(guild, entry.user.id))

async def kick_member(member, reason):
    try:
        await member.send(f"**{member.guild.name}** sunucusuna şu an giriş yapılamıyor ({reason}). Daha sonra tekrar dene.")
    except Exception:
        pass
    try:
        await member.kick(reason=f"Anti-Raid: {reason}")
        return True
    except Exception:
        return False

async def antiraid_check(member):
    """Üye atıldıysa True döner."""
    guild = member.guild
    cfg = gcfg(guild.id)
    if not cfg.get("antiraid", True) or member.bot or is_safe_user(guild, member.id):
        return False
    t = time.time()

    # Yeni hesap filtresi
    min_age = cfg.get("min_age", 0)
    if min_age > 0:
        age_days = (now() - member.created_at).days
        if age_days < min_age:
            await kick_member(member, f"hesap {min_age} günden yeni olmalı")
            e = log_embed("🛡️ Anti-Raid: Yeni Hesap Engellendi", discord.Color.orange())
            e.add_field(name="Üye", value=f"{member} ({member.id})", inline=False)
            e.add_field(name="Hesap Yaşı", value=f"{age_days} gün", inline=True)
            await send_log(guild, e)
            return True

    # Raid modu aktifse herkes engellenir
    if in_raid_mode(guild.id):
        await kick_member(member, "sunucu şu an raid korumasında")
        return True

    # Ani katılım patlaması
    recent = [x for x in join_tracker[guild.id] if t - x[0] < RAID_WINDOW] + [(t, member.id)]
    join_tracker[guild.id] = recent
    if len(recent) >= RAID_JOIN_LIMIT:
        join_tracker[guild.id] = []
        raid_until[guild.id] = t + RAID_MODE_SECONDS
        kicked = 0
        for _, uid in recent:
            m = guild.get_member(uid)
            if m and await kick_member(m, "toplu giriş algılandı"):
                kicked += 1
        e = log_embed("🚨 ANTI-RAID: Raid Algılandı", discord.Color.red())
        e.add_field(name="Durum", value=f"{RAID_WINDOW} saniyede {len(recent)} üye girdi", inline=False)
        e.add_field(name="Atılan Üye", value=str(kicked), inline=True)
        e.add_field(name="Raid Modu", value=f"{RAID_MODE_SECONDS // 60} dk boyunca yeni girişler engellenecek", inline=False)
        await notify_owner(guild, e)
        return True
    return False

def owner_check(interaction):
    return interaction.user.id == interaction.guild.owner_id

@bot.tree.command(name="koruma", description="Anti-Nuke, Anti-Bot ve Anti-Raid korumalarını açar/kapatır (sadece sunucu sahibi).")
@app_commands.guild_only()
@app_commands.describe(feature="Koruma türü", enabled="Açık mı?")
@app_commands.choices(feature=[
    app_commands.Choice(name="Anti-Nuke (toplu silme/ban saldırısı)", value="antinuke"),
    app_commands.Choice(name="Anti-Bot (yetkisiz bot ekleme)", value="antibot"),
    app_commands.Choice(name="Anti-Raid (toplu giriş)", value="antiraid"),
])
async def koruma(interaction: discord.Interaction, feature: app_commands.Choice[str], enabled: bool):
    if not owner_check(interaction):
        return await interaction.response.send_message("Bu komutu sadece sunucu sahibi kullanabilir.", ephemeral=True)
    gcfg(interaction.guild.id)[feature.value] = enabled
    mark()
    await interaction.response.send_message(f"**{feature.name}** {'açıldı ✅' if enabled else 'kapatıldı ❌'}", ephemeral=True)

@bot.tree.command(name="antiraid-ayar", description="Yeni hesapların girişini engelle (kaç günden yeni hesaplar atılsın, 0 = kapalı).")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def antiraid_ayar(interaction: discord.Interaction, min_account_days: app_commands.Range[int, 0, 365]):
    gcfg(interaction.guild.id)["min_age"] = min_account_days
    mark()
    txt = "kapatıldı" if min_account_days == 0 else f"{min_account_days} günden yeni hesaplar sunucuya giremeyecek"
    await interaction.response.send_message(f"Yeni hesap filtresi: {txt}.", ephemeral=True)

@bot.tree.command(name="raid-modu", description="Raid modunu elle açar veya kapatır.")
@app_commands.guild_only()
@app_commands.describe(enabled="Açık mı?", minutes="Kaç dakika sürsün (açarken)")
@app_commands.checks.has_permissions(administrator=True)
async def raid_modu(interaction: discord.Interaction, enabled: bool, minutes: app_commands.Range[int, 1, 1440] = 10):
    if enabled:
        raid_until[interaction.guild.id] = time.time() + minutes * 60
        await interaction.response.send_message(f"🚨 Raid modu {minutes} dakika açıldı. Yeni girişler engellenecek.", ephemeral=True)
    else:
        raid_until.pop(interaction.guild.id, None)
        await interaction.response.send_message("✅ Raid modu kapatıldı.", ephemeral=True)

@bot.tree.command(name="guvenli-ekle", description="Kullanıcıyı koruma sisteminden muaf tutar (sadece sunucu sahibi).")
@app_commands.guild_only()
async def guvenli_ekle(interaction: discord.Interaction, user: discord.User):
    if not owner_check(interaction):
        return await interaction.response.send_message("Bu komutu sadece sunucu sahibi kullanabilir.", ephemeral=True)
    trusted = gcfg(interaction.guild.id).setdefault("trusted", [])
    if user.id not in trusted:
        trusted.append(user.id)
        mark()
    await interaction.response.send_message(f"{user.mention} güvenli listeye eklendi.", ephemeral=True)

@bot.tree.command(name="guvenli-sil", description="Kullanıcıyı güvenli listeden çıkarır (sadece sunucu sahibi).")
@app_commands.guild_only()
async def guvenli_sil(interaction: discord.Interaction, user: discord.User):
    if not owner_check(interaction):
        return await interaction.response.send_message("Bu komutu sadece sunucu sahibi kullanabilir.", ephemeral=True)
    trusted = gcfg(interaction.guild.id).setdefault("trusted", [])
    if user.id in trusted:
        trusted.remove(user.id)
        mark()
    await interaction.response.send_message(f"{user.mention} güvenli listeden çıkarıldı.", ephemeral=True)

@bot.tree.command(name="guvenlik-durum", description="Koruma sistemlerinin durumunu gösterir.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def guvenlik_durum(interaction: discord.Interaction):
    cfg = gcfg(interaction.guild.id)
    def st(k):
        return "✅ Açık" if cfg.get(k, True) else "❌ Kapalı"
    embed = discord.Embed(title="🛡️ Güvenlik Durumu", color=discord.Color.blurple())
    embed.add_field(name="Anti-Nuke", value=st("antinuke"), inline=True)
    embed.add_field(name="Anti-Bot", value=st("antibot"), inline=True)
    embed.add_field(name="Anti-Raid", value=st("antiraid"), inline=True)
    age = cfg.get("min_age", 0)
    embed.add_field(name="Yeni Hesap Filtresi", value=f"{age} gün" if age else "Kapalı", inline=True)
    embed.add_field(name="Raid Modu", value="🚨 AKTİF" if in_raid_mode(interaction.guild.id) else "Kapalı", inline=True)
    trusted = cfg.get("trusted", [])
    embed.add_field(name="Güvenli Kullanıcılar", value=" ".join(f"<@{u}>" for u in trusted) or "Yok (sadece sunucu sahibi)", inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True)

# =====================================================
# AUTOMOD
# =====================================================
async def run_automod(message):
    """Mesaj silindiyse True döner."""
    if message.author.guild_permissions.manage_messages:
        return False
    cfg = gcfg(message.guild.id)
    content = message.content.lower()
    in_partner = PARTNER_KEYWORD in message.channel.name.lower()

    # Davet linki engeli (partner kanalı hariç)
    if cfg.get("am_invite") and not in_partner:
        if "discord.gg/" in content or "discord.com/invite/" in content:
            try:
                await message.delete()
                await message.channel.send(f"{message.author.mention} bu kanalda davet linki paylaşamazsın.", delete_after=6)
            except Exception:
                pass
            e = log_embed("🛡️ Automod: Davet Linki", discord.Color.orange())
            e.add_field(name="Üye", value=message.author.mention, inline=True)
            e.add_field(name="Kanal", value=message.channel.mention, inline=True)
            await send_log(message.guild, e)
            return True

    # Küfür filtresi
    if cfg.get("am_badwords"):
        words = cfg.get("badwords", [])
        if any(w in content for w in words):
            try:
                await message.delete()
                await message.channel.send(f"{message.author.mention} lütfen küfür etme.", delete_after=6)
            except Exception:
                pass
            e = log_embed("🛡️ Automod: Küfür Filtresi", discord.Color.orange())
            e.add_field(name="Üye", value=message.author.mention, inline=True)
            e.add_field(name="Kanal", value=message.channel.mention, inline=True)
            await send_log(message.guild, e)
            return True

    # Toplu etiket koruması
    if cfg.get("am_mention"):
        mention_count = len({m.id for m in message.mentions}) + len(message.role_mentions)
        if mention_count >= 5:
            try:
                await message.delete()
                await message.author.timeout(datetime.timedelta(minutes=10), reason="Automod: toplu etiket")
                await message.channel.send(f"{message.author.mention} toplu etiket yaptığın için 10 dakika susturuldun.", delete_after=8)
            except Exception:
                pass
            e = log_embed("🛡️ Automod: Toplu Etiket", discord.Color.orange())
            e.add_field(name="Üye", value=message.author.mention, inline=True)
            e.add_field(name="Ceza", value="10 dk timeout", inline=True)
            await send_log(message.guild, e)
            return True

    # Spam koruması
    if cfg.get("am_spam"):
        key = (message.guild.id, message.author.id)
        t = time.time()
        spam_tracker[key] = [x for x in spam_tracker[key] if t - x < 6] + [t]
        if len(spam_tracker[key]) >= SPAM_LIMIT:
            spam_tracker[key] = []
            try:
                await message.author.timeout(datetime.timedelta(minutes=5), reason="Automod: Spam")
                await message.channel.send(f"{message.author.mention} spam yaptığın için 5 dakika susturuldun.", delete_after=8)
            except Exception:
                pass
            e = log_embed("🛡️ Automod: Spam", discord.Color.orange())
            e.add_field(name="Üye", value=message.author.mention, inline=True)
            e.add_field(name="Ceza", value="5 dk timeout", inline=True)
            await send_log(message.guild, e)
            return False
    return False

# =====================================================
# ON MESSAGE (AFK + AUTOMOD + PARTNER + XP)
# =====================================================
@bot.event
async def on_message(message):
    if message.author.bot or message.guild is None:
        return

    gid = str(message.guild.id)
    uid = str(message.author.id)

    # --- AFK sistemi ---
    afk = db["afk"].setdefault(gid, {})
    if uid in afk:
        del afk[uid]
        mark()
        await message.channel.send(f"👋 Hoş geldin {message.author.mention}, AFK modundan çıkarıldın.", delete_after=8)
    for m in message.mentions:
        if str(m.id) in afk:
            await message.channel.send(f"💤 **{m.display_name}** şu an AFK: {afk[str(m.id)]}", delete_after=10)

    # --- Automod ---
    if await run_automod(message):
        return

    # --- Partner sistemi ---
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

            embed = discord.Embed(color=discord.Color.green(), timestamp=now())
            embed.set_author(name="Partner Record", icon_url=message.author.display_avatar.url)
            embed.description = f"| {message.author.mention} sent a partner message!"
            embed.add_field(name="📅 Today", value=f"{data['daily']} partner", inline=False)
            embed.add_field(name="📊 This Week", value=f"{data['weekly']} partner", inline=False)
            embed.add_field(name="🏆 All Time", value=f"{data['total']} partner", inline=False)
            embed.set_footer(text=f"ID: {message.id}")
            try:
                await message.channel.send(embed=embed)
            except Exception as e:
                print("Partner mesajı gönderilemedi:", e)

    # --- XP / Seviye sistemi ---
    key = (message.guild.id, message.author.id)
    t = time.time()
    if t - last_xp_time.get(key, 0) >= XP_COOLDOWN:
        last_xp_time[key] = t
        xp_table = db["xp"].setdefault(gid, {})
        old = xp_table.get(uid, 0)
        new = old + random.randint(15, 25)
        xp_table[uid] = new
        mark()
        old_lvl, new_lvl = level_from_xp(old), level_from_xp(new)
        if new_lvl > old_lvl:
            try:
                await message.channel.send(f"🎉 {message.author.mention} seviye atladı! Yeni seviye: **{new_lvl}**")
            except Exception:
                pass
            for lvl, rid in db["level_roles"].get(gid, {}).items():
                if int(lvl) <= new_lvl:
                    role = message.guild.get_role(rid)
                    if role and role not in message.author.roles:
                        try:
                            await message.author.add_roles(role, reason="Seviye ödülü")
                        except Exception:
                            pass

    await bot.process_commands(message)

# =====================================================
# BUTON ETKİLEŞİMLERİ (Ticket + Rol paneli)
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
        print("Buton hatası:", e)

async def handle_ticket_open(interaction):
    guild, user = interaction.guild, interaction.user
    cfg = gcfg(guild.id)
    for ch in guild.text_channels:
        if ch.topic == f"ticket:{user.id}":
            return await interaction.response.send_message(f"Zaten açık bir ticket'ın var: {ch.mention}", ephemeral=True)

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
    embed = discord.Embed(
        title="🎫 Destek Talebi",
        description=f"Merhaba {user.mention}! Sorununu yaz, yetkililer en kısa sürede ilgilenecek.\nKapatmak için aşağıdaki butonu kullan.",
        color=discord.Color.blurple(), timestamp=now()
    )
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="Ticket'ı Kapat", style=discord.ButtonStyle.danger, emoji="🔒", custom_id="ticket_close"))
    ping = staff.mention if staff else ""
    await channel.send(content=f"{user.mention} {ping}", embed=embed, view=view,
                       allowed_mentions=discord.AllowedMentions(users=True, roles=True))
    await interaction.response.send_message(f"Ticket açıldı: {channel.mention}", ephemeral=True)

    e = log_embed("🎫 Ticket Açıldı", discord.Color.green())
    e.add_field(name="Üye", value=user.mention, inline=True)
    e.add_field(name="Kanal", value=channel.mention, inline=True)
    await send_log(guild, e)

async def handle_ticket_close(interaction):
    channel = interaction.channel
    if not channel.topic or not channel.topic.startswith("ticket:"):
        return await interaction.response.send_message("Bu bir ticket kanalı değil.", ephemeral=True)
    owner_id = int(channel.topic.split(":")[1])
    if interaction.user.id != owner_id and not interaction.user.guild_permissions.manage_channels:
        return await interaction.response.send_message("Bu ticket'ı kapatma yetkin yok.", ephemeral=True)
    await interaction.response.send_message("🔒 Ticket 5 saniye içinde kapatılıyor...")
    e = log_embed("🔒 Ticket Kapatıldı", discord.Color.red())
    e.add_field(name="Kanal", value=channel.name, inline=True)
    e.add_field(name="Kapatan", value=interaction.user.mention, inline=True)
    await send_log(interaction.guild, e)
    await asyncio.sleep(5)
    try:
        await channel.delete(reason=f"Ticket kapatıldı: {interaction.user}")
    except Exception:
        pass

async def handle_role_button(interaction, role_id):
    role = interaction.guild.get_role(role_id)
    if not role:
        return await interaction.response.send_message("Bu rol artık mevcut değil.", ephemeral=True)
    member = interaction.user
    if is_dangerous_role(role):
        return await interaction.response.send_message("Bu rol yetkili bir rol olduğu için panelden alınamaz.", ephemeral=True)
    try:
        if role in member.roles:
            await member.remove_roles(role, reason="Rol paneli")
            await interaction.response.send_message(f"❌ {role.mention} rolü senden alındı.", ephemeral=True)
        else:
            await member.add_roles(role, reason="Rol paneli")
            await interaction.response.send_message(f"✅ {role.mention} rolü verildi.", ephemeral=True)
    except discord.Forbidden:
        await interaction.response.send_message("Bu rolü verme yetkim yok (rolüm bu rolün altında olabilir).", ephemeral=True)

# =====================================================
# HATA YÖNETİMİ
# =====================================================
@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        msg = "Bu komutu kullanmak için yetkin yok."
    else:
        msg = "Bir hata oluştu. Lütfen daha sonra tekrar dene."
        print(error)
    if interaction.response.is_done():
        await interaction.followup.send(msg, ephemeral=True)
    else:
        await interaction.response.send_message(msg, ephemeral=True)

# =====================================================
# YARDIM MENÜSÜ (/help) - açılır menülü
# =====================================================
HELP_PAGES = {
    "🏠 Ana Sayfa": "Aşağıdaki menüden bir kategori seç.\n\n🛡️ Moderasyon\n⚠️ Uyarı Sistemi\n💬 Sohbet ve Bilgi\n⚙️ Kurulum\n🚨 Koruma\n🤖 Automod\n⭐ Seviye Sistemi\n🎁 Etkinlik\n🎲 Eğlence ve Araçlar",
    "🛡️ Moderasyon": (
        "`/ban` - Kullanıcıyı kalıcı yasaklar.\n"
        "`/tempban` - Süreli yasaklar.\n"
        "`/unban` - Yasak kaldırma.\n"
        "`/kick` - Kullanıcıyı atar.\n"
        "`/mute` / `/tempmute` - Susturma işlemleri.\n"
        "`/unmute` - Susturmayı kaldırır.\n"
        "`/role-add` / `/role-remove` - Rol verir / alır.\n"
        "`/lock` / `/unlock` - Kanalı kilitler / açar."
    ),
    "⚠️ Uyarı Sistemi": (
        "`/warn` - Kullanıcıya uyarı verir.\n"
        "`/infractions` - Uyarı geçmişini gösterir.\n"
        "`/unwarn` - Tek bir uyarıyı siler.\n"
        "`/clear-all-infractions` - Tüm uyarıları temizler.\n"
        f"Not: {AUTO_TIMEOUT_WARNS} uyarıda otomatik {AUTO_TIMEOUT_MINUTES} dk timeout uygulanır."
    ),
    "💬 Sohbet ve Bilgi": (
        "`/clear` - Toplu mesaj siler.\n"
        "`/slowmode` - Yavaş mod ayarlar.\n"
        "`/user-info` - Kullanıcı bilgisi.\n"
        "`/role-info` - Rol bilgisi.\n"
        "`/server-info` - Sunucu bilgisi.\n"
        "`/avatar` - Profil fotoğrafı.\n"
        "`/bot-info` - Bot bilgisi.\n"
        "`/ping` - Gecikme.\n"
        "`/snipe` - Son silinen mesaj.\n"
        "`/afk` - AFK moduna geç.\n"
        "`/partner-stats` - Partner istatistikleri."
    ),
    "⚙️ Kurulum": (
        "`/setup-welcome` - Hoş geldin/ayrılış kanalı.\n"
        "`/setup-autorole` - Yeni üyeye otomatik rol.\n"
        "`/setup-tickets` - Butonlu ticket paneli.\n"
        "`/rol-panel` - Butonlarla rol alma paneli.\n"
        "`/partner-reset` - Partner sayaçlarını sıfırlar.\n"
        "`/backup-now` - Verileri hemen yedekler."
    ),
    "🚨 Koruma": (
        "`/koruma` - Anti-Nuke / Anti-Bot / Anti-Raid aç-kapat (sunucu sahibi).\n"
        "`/antiraid-ayar` - Çok yeni hesapların girişini engeller.\n"
        "`/raid-modu` - Raid modunu elle açar/kapatır.\n"
        "`/guvenli-ekle` / `/guvenli-sil` - Korumadan muaf kullanıcılar (sunucu sahibi).\n"
        "`/guvenlik-durum` - Tüm koruma durumunu gösterir.\n"
        "Saldırıda silinen kanal ve roller otomatik geri oluşturulur."
    ),
    "🤖 Automod": (
        "`/automod` - Spam / davet / küfür / toplu etiket korumasını aç-kapat.\n"
        "`/badword-add` - Yasaklı kelime ekler.\n"
        "`/badword-remove` - Yasaklı kelime siler.\n"
        "`/badword-list` - Listeyi gösterir."
    ),
    "⭐ Seviye Sistemi": (
        "Mesaj yazdıkça XP kazanılır.\n"
        "`/rank` - Seviye kartı.\n"
        "`/leaderboard` - İlk 10 sıralama.\n"
        "`/level-role` - Seviyeye rol ödülü ayarlar."
    ),
    "🎁 Etkinlik": (
        "`/cekilis` - Çekiliş başlatır.\n"
        "`/oylama` - Reaksiyonlu oylama başlatır."
    ),
    "🎲 Eğlence ve Araçlar": (
        "`/zar` - Zar atar.\n"
        "`/yazitura` - Yazı tura.\n"
        "`/8ball` - Soruna cevap verir.\n"
        "`/say` - Botla mesaj yollar."
    ),
}

def build_help_embed(page, user):
    embed = discord.Embed(
        title="✨ Eternal Bot - Komut Menüsü",
        description=f"**{page}**\n\n{HELP_PAGES[page]}",
        color=discord.Color.blurple(), timestamp=now()
    )
    embed.set_thumbnail(url=bot.user.display_avatar.url)
    embed.set_footer(text=f"İsteyen: {user.name}", icon_url=user.display_avatar.url)
    return embed

class HelpSelect(discord.ui.Select):
    def __init__(self, user):
        self.user = user
        options = [discord.SelectOption(label=name, value=name) for name in HELP_PAGES]
        super().__init__(placeholder="Kategori seç...", options=options)

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.edit_message(embed=build_help_embed(self.values[0], self.user), view=self.view)

class HelpView(discord.ui.View):
    def __init__(self, user):
        super().__init__(timeout=180)
        self.add_item(HelpSelect(user))

@bot.tree.command(name="help", description="Botun modern kategorize edilmiş komut listesini gösterir.")
async def help_command(interaction: discord.Interaction):
    page = "🏠 Ana Sayfa"
    await interaction.response.send_message(embed=build_help_embed(page, interaction.user), view=HelpView(interaction.user), ephemeral=True)

# =====================================================
# ÜYE İŞLEMLERİ (MODERASYON)
# =====================================================

DANGEROUS_PERMS = ("administrator", "manage_guild", "manage_roles", "manage_channels",
                   "ban_members", "kick_members", "moderate_members", "manage_messages",
                   "manage_webhooks", "mention_everyone")

def is_dangerous_role(role):
    perms = role.permissions
    return any(getattr(perms, p, False) for p in DANGEROUS_PERMS)

def check_target(interaction, target):
    """Moderasyon hedefi uygun değilse hata mesajı döndürür, uygunsa None."""
    guild = interaction.guild
    if target.id == interaction.user.id:
        return "Kendine işlem yapamazsın."
    if target.id == bot.user.id:
        return "Bota işlem yapamazsın."
    if target.id == guild.owner_id:
        return "Sunucu sahibine işlem yapılamaz."
    if interaction.user.id != guild.owner_id and target.top_role >= interaction.user.top_role:
        return "Rolü senden yüksek veya eşit olan birine işlem yapamazsın."
    if target.top_role >= guild.me.top_role:
        return "Bu üyenin rolü benim rolümden yüksek veya eşit, işlem yapamam."
    return None

def check_role(interaction, role):
    """Rol atama/panel gibi işlemlerde rolün uygunluğunu denetler."""
    guild = interaction.guild
    if role.is_default() or role.managed:
        return "Bu rol kullanılamaz (everyone veya bot/entegrasyon rolü)."
    if interaction.user.id != guild.owner_id and role >= interaction.user.top_role:
        return "Kendi rolünden yüksek veya eşit bir rolü ayarlayamazsın."
    if role >= guild.me.top_role:
        return "Bu rol benim rolümden yüksek veya eşit, yönetemem."
    if not interaction.user.guild_permissions.administrator and is_dangerous_role(role):
        return "Yetkili (moderasyon/yönetici) roller sadece yöneticiler tarafından ayarlanabilir."
    return None

@bot.tree.command(name="ban", description="Kullanıcıyı sunucudan kalıcı yasaklar.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(ban_members=True)
async def ban(interaction: discord.Interaction, member: discord.Member, reason: app_commands.Range[str, 1, 300] = "Sebep belirtilmedi"):
    deny = check_target(interaction, member)
    if deny:
        return await interaction.response.send_message(deny, ephemeral=True)
    await member.ban(reason=f"{reason} | Yetkili: {interaction.user}"[:500])
    await interaction.response.send_message(f"Başarıyla yasaklandı: {member.mention}", ephemeral=True)

@bot.tree.command(name="tempban", description="Kullanıcıyı belirli süreliğine yasaklar (saat cinsinden).")
@app_commands.guild_only()
@app_commands.checks.has_permissions(ban_members=True)
async def tempban(interaction: discord.Interaction, member: discord.Member, hours: app_commands.Range[int, 1, 8760],
                  reason: app_commands.Range[str, 1, 300] = "Sebep belirtilmedi"):
    deny = check_target(interaction, member)
    if deny:
        return await interaction.response.send_message(deny, ephemeral=True)
    await member.ban(reason=f"Tempban {hours}s: {reason} | Yetkili: {interaction.user}"[:500])
    db["tempbans"].append({"guild": interaction.guild.id, "user_id": member.id, "end": time.time() + hours * 3600})
    mark()
    await interaction.response.send_message(f"{member.mention} {hours} saat süreyle yasaklandı.", ephemeral=True)

@bot.tree.command(name="kick", description="Kullanıcıyı sunucudan atar.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(kick_members=True)
async def kick(interaction: discord.Interaction, member: discord.Member, reason: app_commands.Range[str, 1, 300] = "Sebep belirtilmedi"):
    deny = check_target(interaction, member)
    if deny:
        return await interaction.response.send_message(deny, ephemeral=True)
    await member.kick(reason=f"{reason} | Yetkili: {interaction.user}"[:500])
    await interaction.response.send_message(f"Başarıyla atıldı: {member.mention}", ephemeral=True)
    e = log_embed("👢 Üye Atıldı (Kick)", discord.Color.dark_orange())
    e.add_field(name="Üye", value=f"{member} ({member.id})", inline=False)
    e.add_field(name="Yetkili", value=interaction.user.mention, inline=True)
    e.add_field(name="Sebep", value=reason, inline=True)
    await send_log(interaction.guild, e)

@bot.tree.command(name="unban", description="Kullanıcının yasaklamasını kaldırır.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(ban_members=True)
async def unban(interaction: discord.Interaction, user_id: str):
    if not user_id.strip().isdigit():
        return await interaction.response.send_message("Geçerli bir kullanıcı ID'si gir.", ephemeral=True)
    try:
        user = await bot.fetch_user(int(user_id))
        await interaction.guild.unban(user)
    except discord.NotFound:
        return await interaction.response.send_message("Bu kullanıcı bulunamadı veya yasaklı değil.", ephemeral=True)
    await interaction.response.send_message(f"Yasak kaldırıldı: {user}", ephemeral=True)

@bot.tree.command(name="mute", description="Kullanıcıyı süresiz susturur (Timeout).")
@app_commands.guild_only()
@app_commands.checks.has_permissions(moderate_members=True)
async def mute(interaction: discord.Interaction, member: discord.Member, reason: app_commands.Range[str, 1, 300] = "Sebep yok"):
    deny = check_target(interaction, member)
    if deny:
        return await interaction.response.send_message(deny, ephemeral=True)
    await member.timeout(datetime.timedelta(days=27), reason=reason)
    await interaction.response.send_message(f"{member.mention} susturuldu.", ephemeral=True)

@bot.tree.command(name="tempmute", description="Kullanıcıyı belirli süreliğine susturur (dakika cinsinden).")
@app_commands.guild_only()
@app_commands.checks.has_permissions(moderate_members=True)
async def tempmute(interaction: discord.Interaction, member: discord.Member, minutes: app_commands.Range[int, 1, 38880],
                   reason: app_commands.Range[str, 1, 300] = "Sebep yok"):
    deny = check_target(interaction, member)
    if deny:
        return await interaction.response.send_message(deny, ephemeral=True)
    await member.timeout(datetime.timedelta(minutes=minutes), reason=reason)
    await interaction.response.send_message(f"{member.mention} {minutes} dakika süreyle susturuldu.", ephemeral=True)

@bot.tree.command(name="unmute", description="Kullanıcının susturmasını kaldırır.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(moderate_members=True)
async def unmute(interaction: discord.Interaction, member: discord.Member):
    deny = check_target(interaction, member)
    if deny:
        return await interaction.response.send_message(deny, ephemeral=True)
    await member.timeout(None)
    await interaction.response.send_message(f"{member.mention} adlı kullanıcının susturması kaldırıldı.", ephemeral=True)

@bot.tree.command(name="role-add", description="Kullanıcıya rol verir.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_roles=True)
async def role_add(interaction: discord.Interaction, member: discord.Member, role: discord.Role):
    deny = check_role(interaction, role)
    if not deny and member.id != interaction.user.id:
        deny = check_target(interaction, member)
    if deny:
        return await interaction.response.send_message(deny, ephemeral=True)
    try:
        await member.add_roles(role, reason=f"Yetkili: {interaction.user}")
        await interaction.response.send_message(f"{role.mention} rolü {member.mention} kullanıcısına verildi.", ephemeral=True)
    except discord.Forbidden:
        await interaction.response.send_message("Bu rolü verme yetkim yok (rolüm bu rolün altında).", ephemeral=True)

@bot.tree.command(name="role-remove", description="Kullanıcıdan rol alır.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_roles=True)
async def role_remove(interaction: discord.Interaction, member: discord.Member, role: discord.Role):
    deny = check_role(interaction, role)
    if not deny and member.id != interaction.user.id:
        deny = check_target(interaction, member)
    if deny:
        return await interaction.response.send_message(deny, ephemeral=True)
    try:
        await member.remove_roles(role, reason=f"Yetkili: {interaction.user}")
        await interaction.response.send_message(f"{role.mention} rolü {member.mention} kullanıcısından alındı.", ephemeral=True)
    except discord.Forbidden:
        await interaction.response.send_message("Bu rolü alma yetkim yok (rolüm bu rolün altında).", ephemeral=True)

@bot.tree.command(name="lock", description="Bulunduğun kanalı @everyone için kilitler.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_channels=True)
async def lock(interaction: discord.Interaction):
    await interaction.channel.set_permissions(interaction.guild.default_role, send_messages=False)
    await interaction.response.send_message("🔒 Kanal kilitlendi.")

@bot.tree.command(name="unlock", description="Kanalın kilidini açar.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_channels=True)
async def unlock(interaction: discord.Interaction):
    await interaction.channel.set_permissions(interaction.guild.default_role, send_messages=None)
    await interaction.response.send_message("🔓 Kanalın kilidi açıldı.")

# =====================================================
# UYARI VE İHLAL YÖNETİMİ
# =====================================================

@bot.tree.command(name="warn", description="Kullanıcıya uyarı verir.")
@app_commands.checks.has_permissions(manage_messages=True)
async def warn(interaction: discord.Interaction, member: discord.Member, reason: app_commands.Range[str, 1, 300]):
    deny = check_target(interaction, member)
    if deny:
        return await interaction.response.send_message(deny, ephemeral=True)
    gid, uid = str(interaction.guild.id), str(member.id)
    warns = db["warns"].setdefault(gid, {}).setdefault(uid, [])
    warns.append(reason)
    mark()
    msg = f"{member.mention} uyarıldı. Sebep: {reason} (Toplam: {len(warns)})"
    if len(warns) >= AUTO_TIMEOUT_WARNS:
        try:
            await member.timeout(datetime.timedelta(minutes=AUTO_TIMEOUT_MINUTES), reason=f"{len(warns)} uyarı")
            msg += f"\n⚠️ {len(warns)} uyarıya ulaştığı için {AUTO_TIMEOUT_MINUTES} dk susturuldu."
        except Exception:
            pass
    await interaction.response.send_message(msg, ephemeral=True)
    e = log_embed("⚠️ Uyarı Verildi", discord.Color.yellow())
    e.add_field(name="Üye", value=member.mention, inline=True)
    e.add_field(name="Yetkili", value=interaction.user.mention, inline=True)
    e.add_field(name="Sebep", value=reason, inline=False)
    e.add_field(name="Toplam Uyarı", value=str(len(warns)), inline=True)
    await send_log(interaction.guild, e)
    try:
        await member.send(f"**{interaction.guild.name}** sunucusunda uyarıldın.\nSebep: {reason}")
    except Exception:
        pass

@bot.tree.command(name="infractions", description="Kullanıcının uyarı geçmişini gösterir.")
@app_commands.checks.has_permissions(manage_messages=True)
async def infractions(interaction: discord.Interaction, member: discord.Member):
    user_warns = db["warns"].get(str(interaction.guild.id), {}).get(str(member.id), [])
    if not user_warns:
        await interaction.response.send_message(f"{member.mention} için hiç uyarı kaydı bulunmuyor.", ephemeral=True)
    else:
        text = "\n".join(f"{i+1}. {w}" for i, w in enumerate(user_warns))
        embed = discord.Embed(title=f"{member.name} - Uyarı Geçmişi", description=text, color=discord.Color.yellow())
        await interaction.response.send_message(embed=embed, ephemeral=True)

@bot.tree.command(name="unwarn", description="Kullanıcının belirli bir uyarısını siler (numara ile).")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_messages=True)
async def unwarn(interaction: discord.Interaction, member: discord.Member, number: int):
    warns = db["warns"].get(str(interaction.guild.id), {}).get(str(member.id), [])
    if number < 1 or number > len(warns):
        return await interaction.response.send_message("Geçersiz uyarı numarası. /infractions ile bakabilirsin.", ephemeral=True)
    removed = warns.pop(number - 1)
    mark()
    await interaction.response.send_message(f"{member.mention} kullanıcısının **{removed}** uyarısı silindi.", ephemeral=True)

@bot.tree.command(name="clear-all-infractions", description="Kullanıcının tüm ihlal kayıtlarını temizler.")
@app_commands.checks.has_permissions(administrator=True)
async def clear_all_infractions(interaction: discord.Interaction, member: discord.Member):
    db["warns"].get(str(interaction.guild.id), {}).pop(str(member.id), None)
    mark()
    await interaction.response.send_message(f"{member.mention} adlı kullanıcının tüm uyarıları temizlendi.", ephemeral=True)

# =====================================================
# SOHBET VE BİLGİ KOMUTLARI
# =====================================================

@bot.tree.command(name="clear", description="Kanaldaki mesajları toplu olarak siler.")
@app_commands.checks.has_permissions(manage_messages=True)
async def clear(interaction: discord.Interaction, amount: app_commands.Range[int, 1, 100]):
    await interaction.response.defer(ephemeral=True)
    deleted = await interaction.channel.purge(limit=amount)
    await interaction.followup.send(f"{len(deleted)} adet mesaj silindi.", ephemeral=True)

@bot.tree.command(name="slowmode", description="Kanal için yavaş mod süresini saniye cinsinden ayarlar.")
@app_commands.checks.has_permissions(manage_channels=True)
async def slowmode(interaction: discord.Interaction, seconds: app_commands.Range[int, 0, 21600]):
    await interaction.channel.edit(slowmode_delay=seconds)
    await interaction.response.send_message(f"Yavaş mod {seconds} olarak ayarlandı.", ephemeral=True)

@bot.tree.command(name="user-info", description="Kullanıcı hakkında bilgi gösterir.")
async def user_info(interaction: discord.Interaction, member: discord.Member = None):
    m = member or interaction.user
    embed = discord.Embed(title=f"Kullanıcı Bilgisi: {m.name}", color=discord.Color.blue())
    embed.add_field(name="ID", value=m.id, inline=True)
    embed.add_field(name="Kayıt Tarihi", value=m.created_at.strftime("%d-%m-%Y"), inline=True)
    if m.joined_at:
        embed.add_field(name="Sunucuya Katılım", value=m.joined_at.strftime("%d-%m-%Y"), inline=True)
    roles = [r.mention for r in m.roles if r != interaction.guild.default_role]
    if roles:
        embed.add_field(name="Roller", value=" ".join(roles[-10:]), inline=False)
    embed.set_thumbnail(url=m.display_avatar.url)
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="server-info", description="Sunucu hakkında bilgi gösterir.")
async def server_info(interaction: discord.Interaction):
    guild = interaction.guild
    embed = discord.Embed(title=f"Sunucu Bilgisi: {guild.name}", color=discord.Color.purple())
    embed.add_field(name="Üye Sayısı", value=guild.member_count, inline=True)
    embed.add_field(name="Kuruluş Tarihi", value=guild.created_at.strftime("%d-%m-%Y"), inline=True)
    embed.add_field(name="Kanal Sayısı", value=len(guild.channels), inline=True)
    embed.add_field(name="Rol Sayısı", value=len(guild.roles), inline=True)
    embed.add_field(name="Sahip", value=guild.owner.mention if guild.owner else "?", inline=True)
    if guild.icon:
        embed.set_thumbnail(url=guild.icon.url)
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="role-info", description="Rol hakkında bilgi gösterir.")
async def role_info(interaction: discord.Interaction, role: discord.Role):
    embed = discord.Embed(title=f"Rol Bilgisi: {role.name}", color=role.color)
    embed.add_field(name="Rol ID", value=role.id, inline=True)
    embed.add_field(name="Üye Sayısı", value=len(role.members), inline=True)
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="avatar", description="Kullanıcının profil fotoğrafını gösterir.")
async def avatar(interaction: discord.Interaction, member: discord.Member = None):
    m = member or interaction.user
    embed = discord.Embed(title=f"{m.name} - Avatar", color=discord.Color.blurple())
    embed.set_image(url=m.display_avatar.url)
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="ping", description="Botun gecikmesini gösterir.")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message(f"🏓 Pong! `{round(bot.latency * 1000)} ms`", ephemeral=True)

@bot.tree.command(name="bot-info", description="Bot hakkında bilgi gösterir.")
async def bot_info(interaction: discord.Interaction):
    up = int(time.time() - START_TIME)
    d, rem = divmod(up, 86400)
    h, rem = divmod(rem, 3600)
    m, _ = divmod(rem, 60)
    embed = discord.Embed(title="🤖 Eternal Bot", color=discord.Color.blurple())
    embed.add_field(name="Sunucu", value=len(bot.guilds), inline=True)
    embed.add_field(name="Kullanıcı", value=sum(g.member_count or 0 for g in bot.guilds), inline=True)
    embed.add_field(name="Gecikme", value=f"{round(bot.latency * 1000)} ms", inline=True)
    embed.add_field(name="Çalışma Süresi", value=f"{d}g {h}s {m}dk", inline=True)
    embed.add_field(name="discord.py", value=discord.__version__, inline=True)
    embed.set_thumbnail(url=bot.user.display_avatar.url)
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="snipe", description="Kanalda en son silinen mesajı gösterir.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_messages=True)
async def snipe(interaction: discord.Interaction):
    data = snipes.get(interaction.channel.id)
    if not data:
        return await interaction.response.send_message("Bu kanalda yakın zamanda silinen mesaj yok.", ephemeral=True)
    content, author, when = data
    embed = discord.Embed(description=content[:2000], color=discord.Color.red(), timestamp=when)
    embed.set_author(name=str(author), icon_url=author.display_avatar.url)
    await interaction.response.send_message(embed=embed, ephemeral=True)

@bot.tree.command(name="afk", description="AFK moduna geçersin, etiketlenince bilgi verilir.")
@app_commands.guild_only()
async def afk_cmd(interaction: discord.Interaction, reason: app_commands.Range[str, 1, 100] = "AFK"):
    db["afk"].setdefault(str(interaction.guild.id), {})[str(interaction.user.id)] = reason
    mark()
    await interaction.response.send_message(f"💤 AFK moduna geçtin: {reason}", ephemeral=True)

@bot.tree.command(name="partner-stats", description="Partner istatistiklerini gösterir.")
async def partner_stats(interaction: discord.Interaction):
    data = load_partner_data()
    embed = discord.Embed(title="🤝 Partner İstatistikleri", color=discord.Color.green(), timestamp=now())
    embed.add_field(name="📅 Bugün", value=data["daily"], inline=True)
    embed.add_field(name="📊 Bu Hafta", value=data["weekly"], inline=True)
    embed.add_field(name="🏆 Toplam", value=data["total"], inline=True)
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="backup-now", description="Bot verilerini hemen yedekler.")
@app_commands.checks.has_permissions(administrator=True)
async def backup_now(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    if not backup_ready:
        return await interaction.followup.send("Yedekleme şu an kapalı (başlangıçta geri yükleme başarısız olmuş). Render loglarına bak.", ephemeral=True)
    ok = await do_backup(force=True)
    await interaction.followup.send("✅ Yedek alındı." if ok else "❌ Yedek alınamadı, loglara bak.", ephemeral=True)

@bot.tree.command(name="partner-reset", description="Partner sayaçlarını sıfırlar.")
@app_commands.checks.has_permissions(administrator=True)
async def partner_reset(interaction: discord.Interaction):
    save_partner_data(default_partner_data())
    await interaction.response.send_message("Partner sayaçları sıfırlandı.", ephemeral=True)

# =====================================================
# KURULUM KOMUTLARI
# =====================================================

@bot.tree.command(name="setup-welcome", description="Hoş geldin / ayrılış mesajlarının kanalını ayarlar.")
@app_commands.guild_only()
@app_commands.describe(channel="Mesajların gideceği kanal", message="Özel mesaj: {user} {name} {server} {count} kullanılabilir")
@app_commands.checks.has_permissions(manage_guild=True)
async def setup_welcome(interaction: discord.Interaction, channel: discord.TextChannel, message: str = None):
    cfg = gcfg(interaction.guild.id)
    cfg["welcome_channel"] = channel.id
    cfg["welcome_message"] = message
    mark()
    await interaction.response.send_message(f"Hoş geldin kanalı {channel.mention} olarak ayarlandı.", ephemeral=True)

@bot.tree.command(name="setup-autorole", description="Yeni gelen üyelere otomatik verilecek rolü ayarlar.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def setup_autorole(interaction: discord.Interaction, role: discord.Role):
    deny = check_role(interaction, role)
    if deny:
        return await interaction.response.send_message(deny, ephemeral=True)
    gcfg(interaction.guild.id)["autorole"] = role.id
    mark()
    await interaction.response.send_message(f"Otomatik rol {role.mention} olarak ayarlandı.", ephemeral=True)

@bot.tree.command(name="setup-tickets", description="Butonlu ticket panelini bir kanala gönderir.")
@app_commands.guild_only()
@app_commands.describe(channel="Panelin gönderileceği kanal", staff_role="Ticketları görecek yetkili rolü", category="Ticketların açılacağı kategori")
@app_commands.checks.has_permissions(manage_guild=True)
async def setup_tickets(interaction: discord.Interaction, channel: discord.TextChannel,
                        staff_role: discord.Role = None, category: discord.CategoryChannel = None):
    cfg = gcfg(interaction.guild.id)
    cfg["ticket_staff"] = staff_role.id if staff_role else None
    cfg["ticket_category"] = category.id if category else None
    mark()
    embed = discord.Embed(
        title="🎫 Destek Sistemi",
        description="Yardıma mı ihtiyacın var? Aşağıdaki butona tıklayarak özel bir destek kanalı açabilirsin.",
        color=discord.Color.blurple()
    )
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="Ticket Aç", style=discord.ButtonStyle.primary, emoji="🎫", custom_id="ticket_open"))
    await channel.send(embed=embed, view=view)
    await interaction.response.send_message(f"Ticket paneli {channel.mention} kanalına gönderildi.", ephemeral=True)

@bot.tree.command(name="rol-panel", description="Butonla rol alınabilen bir panel oluşturur.")
@app_commands.guild_only()
@app_commands.describe(title="Panel başlığı", role1="1. rol", role2="2. rol", role3="3. rol", role4="4. rol", role5="5. rol")
@app_commands.checks.has_permissions(manage_roles=True)
async def rol_panel(interaction: discord.Interaction, title: app_commands.Range[str, 1, 100], role1: discord.Role,
                    role2: discord.Role = None, role3: discord.Role = None,
                    role4: discord.Role = None, role5: discord.Role = None):
    roles = [r for r in (role1, role2, role3, role4, role5) if r]
    for r in roles:
        deny = check_role(interaction, r)
        if deny:
            return await interaction.response.send_message(f"{r.name}: {deny}", ephemeral=True)
    embed = discord.Embed(
        title=f"🎭 {title}",
        description="Rol almak veya bırakmak için butonlara tıkla:\n\n" + "\n".join(r.mention for r in roles),
        color=discord.Color.blurple()
    )
    view = discord.ui.View(timeout=None)
    for r in roles:
        view.add_item(discord.ui.Button(label=r.name, style=discord.ButtonStyle.secondary, custom_id=f"rp:{r.id}"))
    await interaction.channel.send(embed=embed, view=view)
    await interaction.response.send_message("Rol paneli oluşturuldu.", ephemeral=True)

# =====================================================
# AUTOMOD KOMUTLARI
# =====================================================

@bot.tree.command(name="automod", description="Otomatik moderasyon özelliklerini açar/kapatır.")
@app_commands.guild_only()
@app_commands.describe(feature="Özellik", enabled="Açık mı?")
@app_commands.choices(feature=[
    app_commands.Choice(name="Spam koruması", value="am_spam"),
    app_commands.Choice(name="Davet linki engeli", value="am_invite"),
    app_commands.Choice(name="Küfür filtresi", value="am_badwords"),
    app_commands.Choice(name="Toplu etiket koruması", value="am_mention"),
])
@app_commands.checks.has_permissions(manage_guild=True)
async def automod(interaction: discord.Interaction, feature: app_commands.Choice[str], enabled: bool):
    gcfg(interaction.guild.id)[feature.value] = enabled
    mark()
    durum = "açıldı ✅" if enabled else "kapatıldı ❌"
    await interaction.response.send_message(f"**{feature.name}** {durum}", ephemeral=True)

@bot.tree.command(name="badword-add", description="Yasaklı kelime ekler.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def badword_add(interaction: discord.Interaction, word: str):
    words = gcfg(interaction.guild.id).setdefault("badwords", [])
    w = word.lower().strip()
    if w in words:
        return await interaction.response.send_message("Bu kelime zaten listede.", ephemeral=True)
    words.append(w)
    mark()
    await interaction.response.send_message(f"`{w}` yasaklı kelimelere eklendi.", ephemeral=True)

@bot.tree.command(name="badword-remove", description="Yasaklı kelime siler.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def badword_remove(interaction: discord.Interaction, word: str):
    words = gcfg(interaction.guild.id).setdefault("badwords", [])
    w = word.lower().strip()
    if w not in words:
        return await interaction.response.send_message("Bu kelime listede yok.", ephemeral=True)
    words.remove(w)
    mark()
    await interaction.response.send_message(f"`{w}` listeden silindi.", ephemeral=True)

@bot.tree.command(name="badword-list", description="Yasaklı kelime listesini gösterir.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def badword_list(interaction: discord.Interaction):
    words = gcfg(interaction.guild.id).get("badwords", [])
    text = ", ".join(f"`{w}`" for w in words) if words else "Liste boş."
    await interaction.response.send_message(text[:1900], ephemeral=True)

# =====================================================
# SEVİYE SİSTEMİ
# =====================================================

@bot.tree.command(name="rank", description="Seviye ve XP durumunu gösterir.")
@app_commands.guild_only()
async def rank(interaction: discord.Interaction, member: discord.Member = None):
    m = member or interaction.user
    gid = str(interaction.guild.id)
    table = db["xp"].get(gid, {})
    xp = table.get(str(m.id), 0)
    lvl = level_from_xp(xp)
    cur, nxt = xp_for_level(lvl), xp_for_level(lvl + 1)
    progress = int((xp - cur) / (nxt - cur) * 10)
    bar = "🟩" * progress + "⬜" * (10 - progress)
    ordered = sorted(table.items(), key=lambda x: x[1], reverse=True)
    pos = next((i + 1 for i, (u, _) in enumerate(ordered) if u == str(m.id)), "-")
    embed = discord.Embed(title=f"⭐ {m.name} - Seviye Kartı", color=discord.Color.gold())
    embed.add_field(name="Seviye", value=lvl, inline=True)
    embed.add_field(name="Sıralama", value=f"#{pos}", inline=True)
    embed.add_field(name="XP", value=f"{xp} / {nxt}", inline=True)
    embed.add_field(name="İlerleme", value=bar, inline=False)
    embed.set_thumbnail(url=m.display_avatar.url)
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="leaderboard", description="Sunucunun en yüksek seviyeli 10 üyesini gösterir.")
@app_commands.guild_only()
async def leaderboard(interaction: discord.Interaction):
    table = db["xp"].get(str(interaction.guild.id), {})
    ordered = sorted(table.items(), key=lambda x: x[1], reverse=True)[:10]
    if not ordered:
        return await interaction.response.send_message("Henüz kimse XP kazanmamış.", ephemeral=True)
    medals = ["🥇", "🥈", "🥉"]
    lines = []
    for i, (uid, xp) in enumerate(ordered):
        prefix = medals[i] if i < 3 else f"`{i+1}.`"
        lines.append(f"{prefix} <@{uid}> - Seviye **{level_from_xp(xp)}** ({xp} XP)")
    embed = discord.Embed(title="🏆 Liderlik Tablosu", description="\n".join(lines), color=discord.Color.gold())
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="level-role", description="Belirli seviyeye ulaşanlara verilecek rolü ayarlar.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_roles=True)
async def level_role(interaction: discord.Interaction, level: app_commands.Range[int, 1, 1000], role: discord.Role):
    deny = check_role(interaction, role)
    if deny:
        return await interaction.response.send_message(deny, ephemeral=True)
    db["level_roles"].setdefault(str(interaction.guild.id), {})[str(level)] = role.id
    mark()
    await interaction.response.send_message(f"Seviye **{level}** ulaşanlara {role.mention} rolü verilecek.", ephemeral=True)

# =====================================================
# ETKİNLİK: ÇEKİLİŞ + OYLAMA
# =====================================================

@bot.tree.command(name="cekilis", description="Çekiliş başlatır.")
@app_commands.guild_only()
@app_commands.describe(minutes="Süre (dakika)", prize="Ödül", winners="Kazanan sayısı")
@app_commands.checks.has_permissions(manage_guild=True)
async def cekilis(interaction: discord.Interaction, minutes: app_commands.Range[int, 1, 10080],
                  prize: app_commands.Range[str, 1, 100], winners: app_commands.Range[int, 1, 20] = 1):
    end = time.time() + minutes * 60
    embed = discord.Embed(
        title=f"🎉 {prize}",
        description=f"Katılmak için 🎉 tepkisine tıkla!\n\nBitiş: {discord.utils.format_dt(datetime.datetime.fromtimestamp(end, datetime.timezone.utc), 'R')}\nKazanan sayısı: **{winners}**\nDüzenleyen: {interaction.user.mention}",
        color=discord.Color.gold(), timestamp=now()
    )
    await interaction.response.send_message("Çekiliş başlatıldı!", ephemeral=True)
    msg = await interaction.channel.send(embed=embed)
    await msg.add_reaction("🎉")
    db["giveaways"].append({"guild": interaction.guild.id, "channel": interaction.channel.id,
                            "message": msg.id, "end": end, "prize": prize, "winners": max(1, winners)})
    mark()

@bot.tree.command(name="oylama", description="Reaksiyonlu oylama başlatır.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_messages=True)
async def oylama(interaction: discord.Interaction, question: str, option1: str = None,
                 option2: str = None, option3: str = None, option4: str = None):
    options = [o for o in (option1, option2, option3, option4) if o]
    if len(options) == 1:
        return await interaction.response.send_message("En az 2 seçenek girmelisin (ya da hiç girme: Evet/Hayır olur).", ephemeral=True)
    embed = discord.Embed(title=f"📊 {question}", color=discord.Color.blurple(), timestamp=now())
    embed.set_footer(text=f"Oylamayı başlatan: {interaction.user.name}")
    if options:
        emojis = ["1️⃣", "2️⃣", "3️⃣", "4️⃣"]
        embed.description = "\n".join(f"{emojis[i]} {o}" for i, o in enumerate(options))
    else:
        emojis = ["✅", "❌"]
        embed.description = "✅ Evet\n❌ Hayır"
    await interaction.response.send_message("Oylama oluşturuldu.", ephemeral=True)
    msg = await interaction.channel.send(embed=embed)
    for em in emojis[:len(options) or 2]:
        await msg.add_reaction(em)

# =====================================================
# EĞLENCE VE ARAÇLAR
# =====================================================

@bot.tree.command(name="zar", description="Zar atar.")
async def zar(interaction: discord.Interaction, sides: int = 6):
    sides = max(2, min(sides, 1000))
    await interaction.response.send_message(f"🎲 {interaction.user.mention} zar attı: **{random.randint(1, sides)}** (1-{sides})")

@bot.tree.command(name="yazitura", description="Yazı tura atar.")
async def yazitura(interaction: discord.Interaction):
    await interaction.response.send_message(f"🪙 {random.choice(['Yazı', 'Tura'])}!")

@bot.tree.command(name="8ball", description="Sorduğun soruya cevap verir.")
async def eightball(interaction: discord.Interaction, question: app_commands.Range[str, 1, 200]):
    answers = ["Kesinlikle evet.", "Bence evet.", "Olabilir.", "Şu an belli değil.", "Pek sanmıyorum.", "Hayır.", "Kesinlikle hayır.", "Tekrar sor."]
    await interaction.response.send_message(f"🎱 **{question}**\n{random.choice(answers)}")

@bot.tree.command(name="say", description="Botun belirttiğin mesajı yazmasını sağlar.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_messages=True)
async def say(interaction: discord.Interaction, message: str, channel: discord.TextChannel = None):
    target = channel or interaction.channel
    await target.send(message, allowed_mentions=discord.AllowedMentions.none())
    await interaction.response.send_message("Mesaj gönderildi.", ephemeral=True)

# Flask sunucusunu başlat ve botu çalıştır
if __name__ == "__main__":
    keep_alive()
    bot.run(TOKEN)
