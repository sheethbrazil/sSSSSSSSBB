import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, date
from typing import Optional, List, Tuple

import discord
from discord import app_commands


# =========================
# Config
# =========================

@dataclass(frozen=True)
class Config:
    token: str
    guild_id: int

    live_channel_id: int
    level_channel_id: int
    voice_channel_id: int

    admin_role_id: int
    mod_role_id: int
    member_role_id: int

    embed_color: int


def load_config() -> Config:
    def must_int(name: str) -> int:
        v = os.getenv(name, "").strip()
        if not v.isdigit():
            raise RuntimeError(f"Missing/invalid env var {name}")
        return int(v)

    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Missing env var DISCORD_TOKEN")

    color_hex = os.getenv("EMBED_COLOR", "7208f5").strip().lstrip("#")
    embed_color = int(color_hex, 16)

    return Config(
        token=token,
        guild_id=must_int("GUILD_ID"),
        live_channel_id=must_int("LIVE_CHANNEL_ID"),
        level_channel_id=must_int("LEVEL_CHANNEL_ID"),
        voice_channel_id=must_int("VOICE_CHANNEL_ID"),
        admin_role_id=must_int("ADMIN_ROLE_ID"),
        mod_role_id=must_int("MOD_ROLE_ID"),
        member_role_id=must_int("MEMBER_ROLE_ID"),
        embed_color=embed_color,
    )


CFG = load_config()


# =========================
# Database (SQLite)
# =========================

DB_PATH = os.getenv("DB_PATH", "bot.db").strip()


def db_connect() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.execute("PRAGMA journal_mode=WAL;")
    con.execute("PRAGMA synchronous=NORMAL;")
    return con


def db_init():
    con = db_connect()
    cur = con.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            total_messages INTEGER NOT NULL DEFAULT 0,
            level INTEGER NOT NULL DEFAULT 0
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS warnings (
            user_id INTEGER PRIMARY KEY,
            count INTEGER NOT NULL DEFAULT 0
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS daily_counts (
            user_id INTEGER NOT NULL,
            day TEXT NOT NULL,
            count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, day)
        )
    """)

    con.commit()
    con.close()


def utc_day_str(d: date) -> str:
    return d.isoformat()


def today_utc() -> date:
    return datetime.utcnow().date()


def prune_daily_counts(con: sqlite3.Connection, keep_days: int = 7):
    cutoff = today_utc() - timedelta(days=keep_days - 1)
    con.execute("DELETE FROM daily_counts WHERE day < ?", (utc_day_str(cutoff),))
    con.commit()


def get_or_create_user(con: sqlite3.Connection, user_id: int) -> Tuple[int, int]:
    row = con.execute(
        "SELECT total_messages, level FROM users WHERE user_id = ?",
        (user_id,)
    ).fetchone()

    if row:
        return int(row[0]), int(row[1])

    con.execute("INSERT INTO users(user_id, total_messages, level) VALUES (?, 0, 0)", (user_id,))
    con.commit()
    return 0, 0


def calc_level(total_messages: int) -> int:
    # Level 100 = 100,000 رسالة
    lvl = total_messages // 1000
    return min(lvl, 100)


def increment_message(user_id: int) -> Optional[int]:
    """
    يزيد رسالة واحدة لعضو:
    - users.total_messages
    - daily_counts لآخر 7 أيام (weekly)
    يرجع مستوى جديد إذا تغير، وإلا None
    """
    con = db_connect()
    try:
        prune_daily_counts(con, keep_days=7)

        total, old_level = get_or_create_user(con, user_id)
        total += 1
        new_level = calc_level(total)

        con.execute(
            "UPDATE users SET total_messages = ?, level = ? WHERE user_id = ?",
            (total, new_level, user_id)
        )

        day = utc_day_str(today_utc())
        con.execute("""
            INSERT INTO daily_counts(user_id, day, count) VALUES (?, ?, 1)
            ON CONFLICT(user_id, day) DO UPDATE SET count = count + 1
        """, (user_id, day))

        con.commit()
        return new_level if new_level != old_level else None
    finally:
        con.close()


def user_level(user_id: int) -> Tuple[int, int]:
    con = db_connect()
    try:
        total, lvl = get_or_create_user(con, user_id)
        return total, lvl
    finally:
        con.close()


def warnings_get(user_id: int) -> int:
    con = db_connect()
    try:
        row = con.execute("SELECT count FROM warnings WHERE user_id = ?", (user_id,)).fetchone()
        return int(row[0]) if row else 0
    finally:
        con.close()


def warnings_set(user_id: int, count: int):
    con = db_connect()
    try:
        con.execute("""
            INSERT INTO warnings(user_id, count) VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET count = excluded.count
        """, (user_id, max(0, count)))
        con.commit()
    finally:
        con.close()


def weekly_best(limit: int = 10) -> List[Tuple[int, int]]:
    """أفضل أعضاء آخر 7 أيام حسب الرسائل (UTC)."""
    con = db_connect()
    try:
        prune_daily_counts(con, keep_days=7)
        cutoff = today_utc() - timedelta(days=6)
        rows = con.execute("""
            SELECT user_id, SUM(count) AS s
            FROM daily_counts
            WHERE day >= ?
            GROUP BY user_id
            ORDER BY s DESC
            LIMIT ?
        """, (utc_day_str(cutoff), limit)).fetchall()
        return [(int(r[0]), int(r[1])) for r in rows]
    finally:
        con.close()


# =========================
# Discord
# =========================

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True  # لازم تفعّلها من Developer Portal

client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)

GUILD = discord.Object(id=CFG.guild_id)


def mk_embed(title: str, description: str = "") -> discord.Embed:
    return discord.Embed(title=title, description=description, color=CFG.embed_color)


def is_member(interaction: discord.Interaction) -> bool:
    return isinstance(interaction.user, discord.Member)


def has_role(member: discord.Member, role_id: int) -> bool:
    return any(r.id == role_id for r in member.roles)


def is_mod(interaction: discord.Interaction) -> bool:
    if not is_member(interaction):
        return False
    m: discord.Member = interaction.user
    return has_role(m, CFG.admin_role_id) or has_role(m, CFG.mod_role_id)


async def ensure_voice_247(guild: discord.Guild):
    """يدخل روم الصوت المحدد ويظل فيه (24/7)"""
    ch = guild.get_channel(CFG.voice_channel_id)
    if not isinstance(ch, discord.VoiceChannel):
        return

    me = guild.me
    if me and me.voice and me.voice.channel and me.voice.channel.id == CFG.voice_channel_id:
        return

    try:
        await ch.connect(reconnect=True, timeout=10)
    except Exception:
        pass


@client.event
async def on_ready():
    db_init()

    try:
        await tree.sync(guild=GUILD)  # سلاش داخل هذا السيرفر فقط
    except Exception:
        pass

    guild = client.get_guild(CFG.guild_id)
    if guild:
        await ensure_voice_247(guild)

    print(f"Logged in as {client.user} | Guild: {CFG.guild_id}")


@client.event
async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
    # إذا البوت طلع من الصوت يرجع يدخل
    if client.user and member.id == client.user.id and after.channel is None:
        await ensure_voice_247(member.guild)


@client.event
async def on_member_join(member: discord.Member):
    # Autorole: يعطي رتبة الممبر
    if member.guild.id != CFG.guild_id:
        return
    try:
        role = member.guild.get_role(CFG.member_role_id)
        if role:
            await member.add_roles(role, reason="AutoRole: Member")
    except Exception:
        pass


@client.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return
    if not message.guild or message.guild.id != CFG.guild_id:
        return

    new_level = increment_message(message.author.id)
    if new_level is not None:
        # إعلان الترقية في روم اللفلات (بدون ذكر عدد الرسائل)
        try:
            ch = message.guild.get_channel(CFG.level_channel_id)
            if isinstance(ch, discord.TextChannel):
                e = mk_embed("🎉 Level Up!", f"مبروك! العضو {message.author.mention} وصل إلى **Level {new_level}** 👏🔥")
                await ch.send(embed=e)
        except Exception:
            pass


# =========================
# Commands
# =========================

@tree.command(name="live", description="Announce that you are live (embed + @everyone).", guild=GUILD)
@app_commands.describe(description="Stream description", link="Stream link")
async def live_cmd(interaction: discord.Interaction, description: str, link: str):
    if not is_mod(interaction):
        await interaction.response.send_message("❌ ما عندك صلاحية.", ephemeral=True)
        return
    if not interaction.guild:
        await interaction.response.send_message("❌ خطأ.", ephemeral=True)
        return

    ch = interaction.guild.get_channel(CFG.live_channel_id)
    if not isinstance(ch, discord.TextChannel):
        await interaction.response.send_message("❌ روم اللايف غير صحيح.", ephemeral=True)
        return

    e = mk_embed("🎥 Live Now", description)
    e.add_field(name="🔗 Stream Link", value=link, inline=False)

    await ch.send(embed=e)
    await ch.send("@everyone")
    await interaction.response.send_message("✅ تم إعلان اللايف.", ephemeral=True)


@tree.command(name="level", description="Show your level (or someone else's).", guild=GUILD)
@app_commands.describe(user="Target user (optional)")
async def level_cmd(interaction: discord.Interaction, user: Optional[discord.Member] = None):
    target = user or interaction.user
    _, lvl = user_level(target.id)
    e = mk_embed("📈 Level", f"لفلك هو **{lvl}**، استمر! 💪🔥")
    await interaction.response.send_message(embed=e)


@tree.command(name="best", description="Best member of the week (last 7 days).", guild=GUILD)
async def best_cmd(interaction: discord.Interaction):
    top = weekly_best(limit=1)
    if not top:
        await interaction.response.send_message(embed=mk_embed("🏆 Best This Week", "لا يوجد بيانات كفاية لهذا الأسبوع."))
        return

    user_id, score = top[0]
    member = interaction.guild.get_member(user_id) if interaction.guild else None
    mention = member.mention if member else f"<@{user_id}>"

    e = mk_embed("🏆 Best This Week", f"أفضل عضو هذا الأسبوع هو: {mention}\n\n**Messages:** {score}")
    await interaction.response.send_message(embed=e)


# -------- Warnings --------

@tree.command(name="warn", description="Warn a user.", guild=GUILD)
@app_commands.describe(user="User to warn", reason="Reason")
async def warn_cmd(interaction: discord.Interaction, user: discord.Member, reason: str):
    if not is_mod(interaction):
        await interaction.response.send_message("❌ ما عندك صلاحية.", ephemeral=True)
        return

    c = warnings_get(user.id) + 1
    warnings_set(user.id, c)
    e = mk_embed("⚠️ Warn", f"تم تحذير {user.mention}\n**Warnings:** {c}\n**Reason:** {reason}")
    await interaction.response.send_message(embed=e)


@tree.command(name="warnings", description="Show warnings for a user.", guild=GUILD)
@app_commands.describe(user="User")
async def warnings_cmd(interaction: discord.Interaction, user: discord.Member):
    c = warnings_get(user.id)
    await interaction.response.send_message(embed=mk_embed("⚠️ Warnings", f"{user.mention} لديه **{c}** تحذير."))


@tree.command(name="unwarn", description="Remove one warning from a user.", guild=GUILD)
@app_commands.describe(user="User")
async def unwarn_cmd(interaction: discord.Interaction, user: discord.Member):
    if not is_mod(interaction):
        await interaction.response.send_message("❌ ما عندك صلاحية.", ephemeral=True)
        return

    c = max(0, warnings_get(user.id) - 1)
    warnings_set(user.id, c)
    await interaction.response.send_message(embed=mk_embed("✅ Unwarn", f"تم إزالة تحذير من {user.mention}\n**Warnings:** {c}"))


@tree.command(name="clearwarnings", description="Clear all warnings for a user.", guild=GUILD)
@app_commands.describe(user="User")
async def clearwarnings_cmd(interaction: discord.Interaction, user: discord.Member):
    if not is_mod(interaction):
        await interaction.response.send_message("❌ ما عندك صلاحية.", ephemeral=True)
        return

    warnings_set(user.id, 0)
    await interaction.response.send_message(embed=mk_embed("🧹 Clear Warnings", f"تم مسح كل تحذيرات {user.mention}."))


# -------- Chat Control (هذا الروم فقط) --------

@tree.command(name="lock", description="Lock current text channel.", guild=GUILD)
async def lock_cmd(interaction: discord.Interaction):
    if not is_mod(interaction):
        await interaction.response.send_message("❌ ما عندك صلاحية.", ephemeral=True)
        return
    if not interaction.guild or not isinstance(interaction.channel, discord.TextChannel):
        await interaction.response.send_message("❌ هذا الأمر للرومات الكتابية فقط.", ephemeral=True)
        return

    ch: discord.TextChannel = interaction.channel
    overwrite = ch.overwrites_for(interaction.guild.default_role)
    overwrite.send_messages = False
    await ch.set_permissions(interaction.guild.default_role, overwrite=overwrite)
    await interaction.response.send_message(embed=mk_embed("🔒 Locked", "تم قفل الدردشة في هذا الروم."))


@tree.command(name="unlock", description="Unlock current text channel.", guild=GUILD)
async def unlock_cmd(interaction: discord.Interaction):
    if not is_mod(interaction):
        await interaction.response.send_message("❌ ما عندك صلاحية.", ephemeral=True)
        return
    if not interaction.guild or not isinstance(interaction.channel, discord.TextChannel):
        await interaction.response.send_message("❌ هذا الأمر للرومات الكتابية فقط.", ephemeral=True)
        return

    ch: discord.TextChannel = interaction.channel
    overwrite = ch.overwrites_for(interaction.guild.default_role)
    overwrite.send_messages = None
    await ch.set_permissions(interaction.guild.default_role, overwrite=overwrite)
    await interaction.response.send_message(embed=mk_embed("🔓 Unlocked", "تم فتح الدردشة في هذا الروم."))


@tree.command(name="slowmode", description="Set slowmode for current channel (seconds).", guild=GUILD)
@app_commands.describe(seconds="0 to disable")
async def slowmode_cmd(interaction: discord.Interaction, seconds: int):
    if not is_mod(interaction):
        await interaction.response.send_message("❌ ما عندك صلاحية.", ephemeral=True)
        return
    if not isinstance(interaction.channel, discord.TextChannel):
        await interaction.response.send_message("❌ هذا الأمر للرومات الكتابية فقط.", ephemeral=True)
        return

    seconds = max(0, min(seconds, 21600))
    await interaction.channel.edit(slowmode_delay=seconds)
    await interaction.response.send_message(embed=mk_embed("🐢 Slowmode", f"تم ضبط السلو مود على **{seconds}** ثانية."))


@tree.command(name="clear", description="Delete messages in current channel.", guild=GUILD)
@app_commands.describe(amount="1-100")
async def clear_cmd(interaction: discord.Interaction, amount: int):
    if not is_mod(interaction):
        await interaction.response.send_message("❌ ما عندك صلاحية.", ephemeral=True)
        return
    if not isinstance(interaction.channel, discord.TextChannel):
        await interaction.response.send_message("❌ هذا الأمر للرومات الكتابية فقط.", ephemeral=True)
        return

    amount = max(1, min(amount, 100))
    await interaction.response.defer(ephemeral=True)
    deleted = await interaction.channel.purge(limit=amount)
    await interaction.followup.send(f"✅ تم حذف {len(deleted)} رسالة.", ephemeral=True)


# -------- Voice Control --------

def get_voice_channel(member: discord.Member) -> Optional[discord.VoiceChannel]:
    if member.voice and isinstance(member.voice.channel, discord.VoiceChannel):
        return member.voice.channel
    return None


@tree.command(name="move", description="Move a member to another voice channel.", guild=GUILD)
@app_commands.describe(user="Member", channel="Target voice channel")
async def move_cmd(interaction: discord.Interaction, user: discord.Member, channel: discord.VoiceChannel):
    if not is_mod(interaction):
        await interaction.response.send_message("❌ ما عندك صلاحية.", ephemeral=True)
        return
    if get_voice_channel(user) is None:
        await interaction.response.send_message("❌ العضو مو داخل روم صوتي.", ephemeral=True)
        return
    await user.move_to(channel)
    await interaction.response.send_message(embed=mk_embed("🔊 Move", f"تم سحب {user.mention} إلى **{channel.name}**."))


@tree.command(name="moveall", description="Move everyone from your current voice channel to target channel.", guild=GUILD)
@app_commands.describe(channel="Target voice channel")
async def moveall_cmd(interaction: discord.Interaction, channel: discord.VoiceChannel):
    if not is_mod(interaction):
        await interaction.response.send_message("❌ ما عندك صلاحية.", ephemeral=True)
        return
    if not is_member(interaction):
        await interaction.response.send_message("❌ خطأ.", ephemeral=True)
        return

    src = get_voice_channel(interaction.user)
    if src is None:
        await interaction.response.send_message("❌ لازم تكون داخل روم صوتي.", ephemeral=True)
        return

    moved = 0
    for m in list(src.members):
        if m.bot:
            continue
        try:
            await m.move_to(channel)
            moved += 1
        except Exception:
            pass

    await interaction.response.send_message(embed=mk_embed("🔊 MoveAll", f"تم سحب **{moved}** أعضاء إلى **{channel.name}**."))


@tree.command(name="mute", description="Mute a member in voice.", guild=GUILD)
@app_commands.describe(user="Member")
async def mute_cmd(interaction: discord.Interaction, user: discord.Member):
    if not is_mod(interaction):
        await interaction.response.send_message("❌ ما عندك صلاحية.", ephemeral=True)
        return
    if get_voice_channel(user) is None:
        await interaction.response.send_message("❌ العضو مو داخل روم صوتي.", ephemeral=True)
        return
    await user.edit(mute=True)
    await interaction.response.send_message(embed=mk_embed("🔇 Mute", f"تم كتم {user.mention}."))


@tree.command(name="unmute", description="Unmute a member in voice.", guild=GUILD)
@app_commands.describe(user="Member")
async def unmute_cmd(interaction: discord.Interaction, user: discord.Member):
    if not is_mod(interaction):
        await interaction.response.send_message("❌ ما عندك صلاحية.", ephemeral=True)
        return
    await user.edit(mute=False)
    await interaction.response.send_message(embed=mk_embed("🔊 Unmute", f"تم فك كتم {user.mention}."))


@tree.command(name="muteall", description="Mute everyone in your current voice channel.", guild=GUILD)
async def muteall_cmd(interaction: discord.Interaction):
    if not is_mod(interaction):
        await interaction.response.send_message("❌ ما عندك صلاحية.", ephemeral=True)
        return
    if not is_member(interaction):
        await interaction.response.send_message("❌ خطأ.", ephemeral=True)
        return

    vc = get_voice_channel(interaction.user)
    if vc is None:
        await interaction.response.send_message("❌ لازم تكون داخل روم صوتي.", ephemeral=True)
        return

    count = 0
    for m in list(vc.members):
        if m.bot:
            continue
        try:
            await m.edit(mute=True)
            count += 1
        except Exception:
            pass

    await interaction.response.send_message(embed=mk_embed("🔇 MuteAll", f"تم كتم **{count}** أعضاء في رومك الحالي."))


@tree.command(name="unmuteall", description="Unmute everyone in your current voice channel.", guild=GUILD)
async def unmuteall_cmd(interaction: discord.Interaction):
    if not is_mod(interaction):
        await interaction.response.send_message("❌ ما عندك صلاحية.", ephemeral=True)
        return
    if not is_member(interaction):
        await interaction.response.send_message("❌ خطأ.", ephemeral=True)
        return

    vc = get_voice_channel(interaction.user)
    if vc is None:
        await interaction.response.send_message("❌ لازم تكون داخل روم صوتي.", ephemeral=True)
        return

    count = 0
    for m in list(vc.members):
        if m.bot:
            continue
        try:
            await m.edit(mute=False)
            count += 1
        except Exception:
            pass

    await interaction.response.send_message(embed=mk_embed("🔊 UnmuteAll", f"تم فك كتم **{count}** أعضاء في رومك الحالي."))


@tree.command(name="deafen", description="Deafen a member in voice.", guild=GUILD)
@app_commands.describe(user="Member")
async def deafen_cmd(interaction: discord.Interaction, user: discord.Member):
    if not is_mod(interaction):
        await interaction.response.send_message("❌ ما عندك صلاحية.", ephemeral=True)
        return
    if get_voice_channel(user) is None:
        await interaction.response.send_message("❌ العضو مو داخل روم صوتي.", ephemeral=True)
        return
    await user.edit(deafen=True)
    await interaction.response.send_message(embed=mk_embed("🔇 Deafen", f"تم كتم السمع عن {user.mention}."))


@tree.command(name="undeafen", description="Undeafen a member in voice.", guild=GUILD)
@app_commands.describe(user="Member")
async def undeafen_cmd(interaction: discord.Interaction, user: discord.Member):
    if not is_mod(interaction):
        await interaction.response.send_message("❌ ما عندك صلاحية.", ephemeral=True)
        return
    await user.edit(deafen=False)
    await interaction.response.send_message(embed=mk_embed("🔊 Undeafen", f"تم فك كتم السمع عن {user.mention}."))


# =========================
# Run
# =========================

client.run(CFG.token)