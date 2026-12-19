import asyncio
import json
import random
import re
import time
from typing import Optional
from urllib.parse import urlparse

import discord
from discord import app_commands
from discord.ext import commands, tasks

EMBED_COLOR = discord.Color(0x2B2D31)
HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")
DURATION_RE = re.compile(r"(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", re.IGNORECASE)
CUSTOM_EMOJI_RE = re.compile(r"^<a?:[A-Za-z0-9_]{2,32}:\d{17,22}>$")
RNG = random.SystemRandom()

MAX_DURATION_SEC = 100 * 86400      # 100 days
MIN_CLAIM_SEC = 5                   # 5 seconds
MAX_CLAIM_SEC = 30 * 86400          # 30 days
MIN_REPEAT_SEC = 300                # 5 minutes
MAX_SCHEDULE_AHEAD_SEC = 100 * 86400
MAX_EXTRA_ENTRIES = 250
PREVIEW_TIMEOUT_SEC = 900           # 15 minutes

GW_COLS = (
    "message_id", "channel_id", "prize", "description", "winners_count",
    "host_id", "ends_at", "ended", "is_drop", "min_account_days",
    "min_server_days", "min_msg_day", "min_msg_week", "min_msg_month",
    "min_msg_total", "required_role_id", "blacklist_role_id", "bypass_role_id",
    "winner_role_id", "entry_captcha", "secret_code", "claim_seconds",
    "claim_panel_id", "color_int", "image_url", "thumbnail_url",
    "button_emoji", "winners_json", "created_at",
)

GW_MIGRATIONS = (
    ("is_drop", "INTEGER NOT NULL DEFAULT 0"),
    ("min_msg_day", "INTEGER NOT NULL DEFAULT 0"),
    ("min_msg_week", "INTEGER NOT NULL DEFAULT 0"),
    ("min_msg_month", "INTEGER NOT NULL DEFAULT 0"),
    ("min_msg_total", "INTEGER NOT NULL DEFAULT 0"),
    ("blacklist_role_id", "INTEGER"),
    ("bypass_role_id", "INTEGER"),
    ("winner_role_id", "INTEGER"),
    ("entry_captcha", "INTEGER NOT NULL DEFAULT 0"),
    ("secret_code", "TEXT"),
    ("claim_seconds", "INTEGER NOT NULL DEFAULT 0"),
    ("color_int", "INTEGER"),
    ("image_url", "TEXT"),
    ("thumbnail_url", "TEXT"),
    ("button_emoji", "TEXT NOT NULL DEFAULT '🎉'"),
    ("created_at", "REAL NOT NULL DEFAULT 0"),
)

TPL_COLS = (
    "name", "prize", "duration_seconds", "winners_count", "description",
    "is_drop", "min_account_days", "min_server_days", "min_msg_day",
    "min_msg_week", "min_msg_month", "min_msg_total", "required_role_id",
    "blacklist_role_id", "bypass_role_id", "winner_role_id", "entry_captcha",
    "secret_code", "claim_seconds", "claim_panel_id", "color_int",
    "image_url", "thumbnail_url", "button_emoji",
)


# ================= HELPERS =================
def parse_duration(raw: str) -> Optional[int]:
    s = raw.strip().lower()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    m = DURATION_RE.fullmatch(s)
    if not m or not any(m.groups()):
        return None
    d, h, mi, sec = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + sec


def fmt_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    parts = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        val, seconds = divmod(seconds, size)
        if val:
            parts.append(f"{val}{unit}")
    return "".join(parts) or "0s"


def parse_hex_color(raw: Optional[str]) -> Optional[int]:
    if not raw:
        return None
    m = HEX_RE.fullmatch(raw.strip())
    return int(m.group(1), 16) if m else None


def safe_url(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    s = raw.strip()
    try:
        parsed = urlparse(s)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            return s
    except ValueError:
        pass
    return None


def safe_emoji(raw: Optional[str]) -> str:
    candidate = (raw or "🎉").strip()
    if not candidate:
        return "🎉"
    if CUSTOM_EMOJI_RE.fullmatch(candidate):
        return candidate
    if (
        any(ord(ch) > 127 for ch in candidate)
        and len(candidate) <= 32
        and not any(ch.isspace() for ch in candidate)
        and not candidate.isalpha()
    ):
        return candidate
    return "🎉"


def period_keys() -> tuple[str, str, str]:
    now = discord.utils.utcnow()
    iso = now.isocalendar()
    return (
        now.strftime("%Y-%m-%d"),
        f"{iso.year}-W{iso.week:02d}",
        now.strftime("%Y-%m"),
    )


def ensure_gw_tables(bot: commands.Bot, guild_id: int) -> None:
    conn = bot.get_db(guild_id)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS giveaways (
            message_id INTEGER PRIMARY KEY,
            channel_id INTEGER NOT NULL,
            prize TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            winners_count INTEGER NOT NULL,
            host_id INTEGER NOT NULL,
            ends_at REAL NOT NULL,
            ended INTEGER NOT NULL DEFAULT 0,
            is_drop INTEGER NOT NULL DEFAULT 0,
            min_account_days INTEGER NOT NULL DEFAULT 0,
            min_server_days INTEGER NOT NULL DEFAULT 0,
            min_msg_day INTEGER NOT NULL DEFAULT 0,
            min_msg_week INTEGER NOT NULL DEFAULT 0,
            min_msg_month INTEGER NOT NULL DEFAULT 0,
            min_msg_total INTEGER NOT NULL DEFAULT 0,
            required_role_id INTEGER,
            blacklist_role_id INTEGER,
            bypass_role_id INTEGER,
            winner_role_id INTEGER,
            entry_captcha INTEGER NOT NULL DEFAULT 0,
            secret_code TEXT,
            claim_seconds INTEGER NOT NULL DEFAULT 0,
            claim_panel_id INTEGER,
            color_int INTEGER,
            image_url TEXT,
            thumbnail_url TEXT,
            button_emoji TEXT NOT NULL DEFAULT '🎉',
            winners_json TEXT NOT NULL DEFAULT '[]',
            created_at REAL NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS giveaway_entries (
            message_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            PRIMARY KEY (message_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS giveaway_winners (
            message_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            claimed INTEGER NOT NULL DEFAULT 0,
            claim_deadline REAL,
            claim_ticket_id INTEGER,
            active INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (message_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS giveaway_extra_entries (
            role_id INTEGER PRIMARY KEY,
            extra_entries INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS giveaway_templates (
            name TEXT PRIMARY KEY,
            prize TEXT NOT NULL,
            duration_seconds INTEGER NOT NULL,
            winners_count INTEGER NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            is_drop INTEGER NOT NULL DEFAULT 0,
            min_account_days INTEGER NOT NULL DEFAULT 0,
            min_server_days INTEGER NOT NULL DEFAULT 0,
            min_msg_day INTEGER NOT NULL DEFAULT 0,
            min_msg_week INTEGER NOT NULL DEFAULT 0,
            min_msg_month INTEGER NOT NULL DEFAULT 0,
            min_msg_total INTEGER NOT NULL DEFAULT 0,
            required_role_id INTEGER,
            blacklist_role_id INTEGER,
            bypass_role_id INTEGER,
            winner_role_id INTEGER,
            entry_captcha INTEGER NOT NULL DEFAULT 0,
            secret_code TEXT,
            claim_seconds INTEGER NOT NULL DEFAULT 0,
            claim_panel_id INTEGER,
            color_int INTEGER,
            image_url TEXT,
            thumbnail_url TEXT,
            button_emoji TEXT NOT NULL DEFAULT '🎉'
        );
        CREATE TABLE IF NOT EXISTS giveaway_schedules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            template_name TEXT NOT NULL,
            channel_id INTEGER NOT NULL,
            host_id INTEGER NOT NULL,
            next_run_at REAL NOT NULL,
            repeat_seconds INTEGER NOT NULL DEFAULT 0,
            remaining_runs INTEGER
        );
        CREATE TABLE IF NOT EXISTS gw_message_stats (
            user_id INTEGER PRIMARY KEY,
            total INTEGER NOT NULL DEFAULT 0,
            day_key TEXT NOT NULL DEFAULT '',
            day_count INTEGER NOT NULL DEFAULT 0,
            week_key TEXT NOT NULL DEFAULT '',
            week_count INTEGER NOT NULL DEFAULT 0,
            month_key TEXT NOT NULL DEFAULT '',
            month_count INTEGER NOT NULL DEFAULT 0
        );
    """)
    cur = conn.cursor()
    cur.execute("PRAGMA table_info(giveaways)")
    existing = {r[1] for r in cur.fetchall()}
    for col, definition in GW_MIGRATIONS:
        if col not in existing:
            conn.execute(f"ALTER TABLE giveaways ADD COLUMN {col} {definition}")
    conn.commit()


def _get_cfg(bot: commands.Bot, guild_id: int, key: str, default: str = "") -> str:
    cur = bot.get_db(guild_id).cursor()
    cur.execute("SELECT value FROM config WHERE key = ?", (key,))
    row = cur.fetchone()
    return row[0] if row else default


def _set_cfg(bot: commands.Bot, guild_id: int, key: str, value: str) -> None:
    conn = bot.get_db(guild_id)
    conn.execute(
        "INSERT INTO config (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )
    conn.commit()


def _get_bool(bot: commands.Bot, guild_id: int, key: str, default: bool = False) -> bool:
    return _get_cfg(bot, guild_id, key, "1" if default else "0") == "1"


def _get_int(bot: commands.Bot, guild_id: int, key: str) -> Optional[int]:
    raw = _get_cfg(bot, guild_id, key, "")
    return int(raw) if raw.isdigit() else None


def is_gw_manager(bot: commands.Bot, guild: discord.Guild, user: discord.abc.User) -> bool:
    if not isinstance(user, discord.Member):
        return False
    if user.id == guild.owner_id:
        return True
    perms = user.guild_permissions
    if perms.administrator or perms.manage_guild:
        return True
    mgr_rid = _get_int(bot, guild.id, "gw_manager_role_id")
    return bool(mgr_rid and user.get_role(mgr_rid))


def validate_winner_role(role: Optional[discord.Role]) -> Optional[str]:
    if role is None:
        return None
    if role.is_default() or role.managed:
        return "`winner_role` cannot be `@everyone` or a managed integration role."
    return None


def validate_visuals(
    color: Optional[str],
    image_url: Optional[str],
    thumbnail_url: Optional[str],
) -> Optional[str]:
    if color and parse_hex_color(color) is None:
        return "`color` must be a 6-digit hex code like `#2B2D31`."
    if image_url and safe_url(image_url) is None:
        return "`image_url` must start with `http://` or `https://` and include a valid host."
    if thumbnail_url and safe_url(thumbnail_url) is None:
        return "`thumbnail_url` must start with `http://` or `https://` and include a valid host."
    return None


def get_gw(bot: commands.Bot, guild_id: int, msg_id: int) -> Optional[dict]:
    ensure_gw_tables(bot, guild_id)
    cur = bot.get_db(guild_id).cursor()
    cur.execute(f"SELECT {', '.join(GW_COLS)} FROM giveaways WHERE message_id = ?", (msg_id,))
    row = cur.fetchone()
    return dict(zip(GW_COLS, row)) if row else None


def get_extra_entries_map(bot: commands.Bot, guild_id: int) -> dict[int, int]:
    ensure_gw_tables(bot, guild_id)
    cur = bot.get_db(guild_id).cursor()
    cur.execute("SELECT role_id, extra_entries FROM giveaway_extra_entries")
    return dict(cur.fetchall())


def get_template(bot: commands.Bot, guild_id: int, name: str) -> Optional[dict]:
    ensure_gw_tables(bot, guild_id)
    cur = bot.get_db(guild_id).cursor()
    cur.execute(
        f"SELECT {', '.join(TPL_COLS)} FROM giveaway_templates WHERE LOWER(name) = LOWER(?)",
        (name.strip(),),
    )
    row = cur.fetchone()
    return dict(zip(TPL_COLS, row)) if row else None


def get_member_msg_counts(bot: commands.Bot, guild_id: int, user_id: int) -> dict[str, int]:
    ensure_gw_tables(bot, guild_id)
    cur = bot.get_db(guild_id).cursor()
    cur.execute(
        "SELECT total, day_key, day_count, week_key, week_count, month_key, month_count "
        "FROM gw_message_stats WHERE user_id = ?",
        (user_id,),
    )
    row = cur.fetchone()
    if not row:
        return {"day": 0, "week": 0, "month": 0, "total": 0}
    total, dk, dc, wk, wc, mk, mc = row
    cur_d, cur_w, cur_m = period_keys()
    return {
        "day": dc if dk == cur_d else 0,
        "week": wc if wk == cur_w else 0,
        "month": mc if mk == cur_m else 0,
        "total": total,
    }


def compute_entry_count(member: discord.Member, extras: dict[int, int], stack: bool) -> int:
    if not extras:
        return 1
    matched = [extras[r.id] for r in member.roles if r.id in extras]
    if not matched:
        return 1
    return 1 + (sum(matched) if stack else max(matched))


def weighted_draw(pool_items: list[tuple[int, int]], k: int) -> list[int]:
    """Weighted sample without replacement using exact integer entry counts."""
    pool = [(uid, max(1, int(w))) for uid, w in pool_items]
    winners: list[int] = []
    for _ in range(min(k, len(pool))):
        total = sum(w for _, w in pool)
        pick = RNG.randrange(total)
        acc = 0
        chosen_idx = 0
        for idx, (_, w) in enumerate(pool):
            acc += w
            if pick < acc:
                chosen_idx = idx
                break
        winners.append(pool.pop(chosen_idx)[0])
    return winners


def check_eligibility(
    bot: commands.Bot,
    guild: discord.Guild,
    member: discord.Member,
    gw: dict,
) -> Optional[str]:
    if gw.get("blacklist_role_id") and member.get_role(gw["blacklist_role_id"]):
        return f"You have the blacklisted role <@&{gw['blacklist_role_id']}> and cannot enter."

    # Bypass role skips requirements (blacklist above still blocks)
    if gw.get("bypass_role_id") and member.get_role(gw["bypass_role_id"]):
        return None

    reasons = []
    now = discord.utils.utcnow()
    if gw.get("required_role_id") and not member.get_role(gw["required_role_id"]):
        reasons.append(f"• Must have role <@&{gw['required_role_id']}>")
    if gw.get("min_account_days", 0) > 0:
        age = (now - member.created_at).days
        if age < gw["min_account_days"]:
            reasons.append(f"• Account age: **{age}/{gw['min_account_days']}** day(s)")
    if gw.get("min_server_days", 0) > 0 and member.joined_at:
        stay = (now - member.joined_at).days
        if stay < gw["min_server_days"]:
            reasons.append(f"• Days in server: **{stay}/{gw['min_server_days']}** day(s)")

    if any(gw.get(k, 0) > 0 for k in ("min_msg_day", "min_msg_week", "min_msg_month", "min_msg_total")):
        counts = get_member_msg_counts(bot, guild.id, member.id)
        if gw.get("min_msg_day", 0) > 0 and counts["day"] < gw["min_msg_day"]:
            reasons.append(f"• Messages today: **{counts['day']}/{gw['min_msg_day']}**")
        if gw.get("min_msg_week", 0) > 0 and counts["week"] < gw["min_msg_week"]:
            reasons.append(f"• Messages this week: **{counts['week']}/{gw['min_msg_week']}**")
        if gw.get("min_msg_month", 0) > 0 and counts["month"] < gw["min_msg_month"]:
            reasons.append(f"• Messages this month: **{counts['month']}/{gw['min_msg_month']}**")
        if gw.get("min_msg_total", 0) > 0 and counts["total"] < gw["min_msg_total"]:
            reasons.append(f"• Total messages: **{counts['total']}/{gw['min_msg_total']}**")

    if reasons:
        return "You don't meet the requirements for this giveaway:\n" + "\n".join(reasons)
    return None


def needs_captcha(bot: commands.Bot, guild: discord.Guild, member: discord.Member, gw: dict) -> bool:
    if gw.get("bypass_role_id") and member.get_role(gw["bypass_role_id"]):
        return False
    return bool(gw.get("entry_captcha")) or _get_bool(bot, guild.id, "gw_default_captcha", False)


async def send_gw_log(bot: commands.Bot, guild: discord.Guild, title: str, description: str) -> None:
    log_cid = _get_int(bot, guild.id, "gw_log_channel_id")
    if not log_cid:
        return
    ch = guild.get_channel(log_cid)
    if not isinstance(ch, discord.TextChannel):
        return
    try:
        await ch.send(
            embed=discord.Embed(
                title=title,
                description=description[:4096],
                color=EMBED_COLOR,
                timestamp=discord.utils.utcnow(),
            )
        )
    except (discord.Forbidden, discord.HTTPException):
        pass


def get_active_winners_rows(bot: commands.Bot, guild_id: int, msg_id: int) -> list[tuple]:
    ensure_gw_tables(bot, guild_id)
    cur = bot.get_db(guild_id).cursor()
    cur.execute(
        "SELECT user_id, claimed, claim_deadline, claim_ticket_id "
        "FROM giveaway_winners WHERE message_id=? AND active=1 ORDER BY rowid ASC",
        (msg_id,),
    )
    return cur.fetchall()


def build_giveaway_embed(
    gw: dict,
    entry_count: int,
    extras: dict[int, int],
    winner_rows: list[tuple] | None = None,
    preview: bool = False,
) -> discord.Embed:
    color_val = gw.get("color_int")
    color = discord.Color(color_val) if color_val is not None else EMBED_COLOR
    title_prefix = "📋 [PREVIEW] " if preview else "🎉 "
    embed = discord.Embed(
        title=f"{title_prefix}{gw['prize']}"[:256],
        description=(gw.get("description") or "")[:4000] or None,
        color=color,
        timestamp=discord.utils.utcnow(),
    )

    lines = [
        f"**Winners:** {gw['winners_count']}",
        f"**Hosted by:** <@{gw['host_id']}>",
    ]
    if gw.get("ended"):
        lines.append(f"**Ended:** <t:{int(gw['ends_at'])}:R> (<t:{int(gw['ends_at'])}:f>)")
    elif gw.get("is_drop"):
        lines.append(f"**Mode:** Giveaway Drop — first **{gw['winners_count']}** to enter win!")
    elif preview and gw.get("duration_seconds"):
        lines.append(f"**Duration:** `{fmt_duration(gw['duration_seconds'])}`")
    else:
        lines.append(f"**Ends:** <t:{int(gw['ends_at'])}:R> (<t:{int(gw['ends_at'])}:f>)")

    if gw.get("claim_seconds", 0) > 0:
        lines.append(f"**Claim Time:** `{fmt_duration(gw['claim_seconds'])}` (auto-rerolls unclaimed)")
    elif gw.get("claim_panel_id"):
        lines.append("**Prize Claim:** Open a claim ticket via the **Claim Prize** button after end")

    embed.add_field(name="Giveaway Info", value="\n".join(lines), inline=False)

    # Extra entries (GiveawayBoat additive style)
    if extras:
        bonus_lines = [
            f"<@&{rid}>: **+{cnt}** entr{'y' if cnt == 1 else 'ies'}"
            for rid, cnt in sorted(extras.items(), key=lambda x: -x[1])
        ]
        embed.add_field(name="Extra Entries", value="\n".join(bonus_lines[:10]), inline=False)

    # Requirements
    reqs = []
    if gw.get("required_role_id"):
        reqs.append(f"• Must have role: <@&{gw['required_role_id']}>")
    if gw.get("blacklist_role_id"):
        reqs.append(f"• Must not have role: <@&{gw['blacklist_role_id']}>")
    if gw.get("min_msg_day", 0) > 0:
        reqs.append(f"• Messages today: **{gw['min_msg_day']}+**")
    if gw.get("min_msg_week", 0) > 0:
        reqs.append(f"• Messages this week: **{gw['min_msg_week']}+**")
    if gw.get("min_msg_month", 0) > 0:
        reqs.append(f"• Messages this month: **{gw['min_msg_month']}+**")
    if gw.get("min_msg_total", 0) > 0:
        reqs.append(f"• Total messages: **{gw['min_msg_total']}+**")
    if gw.get("min_account_days", 0) > 0:
        reqs.append(f"• Account age: **{gw['min_account_days']}+** day(s)")
    if gw.get("min_server_days", 0) > 0:
        reqs.append(f"• Time in server: **{gw['min_server_days']}+** day(s)")
    if gw.get("entry_captcha"):
        reqs.append("• Entry verification captcha required")
    if gw.get("secret_code"):
        reqs.append("• Secret entry code required")
    if gw.get("bypass_role_id"):
        reqs.append(f"• Bypass role: <@&{gw['bypass_role_id']}>")
    if reqs:
        embed.add_field(name="Requirements", value="\n".join(reqs), inline=False)

    if gw.get("ended"):
        if winner_rows:
            wlines = []
            for uid, claimed, dl, tid in winner_rows:
                tag = ""
                if claimed:
                    tag = " — ✅ Claimed" + (f" (Ticket **#{tid}**)" if tid else "")
                elif dl:
                    tag = f" — ⏳ Claim <t:{int(dl)}:R>"
                wlines.append(f"<@{uid}>{tag}")
            acc = []
            total_len = 0
            for idx, line in enumerate(wlines):
                add_len = len(line) + (1 if acc else 0)
                if total_len + add_len > 990:
                    acc.append(f"…and {len(wlines) - idx} more")
                    break
                acc.append(line)
                total_len += add_len
            wtext = "\n".join(acc)
        else:
            wlist = json.loads(gw.get("winners_json") or "[]")
            wtext = ", ".join(f"<@{uid}>" for uid in wlist) if wlist else "No eligible participants."
            if len(wtext) > 1020:
                wtext = wtext[:1017] + "…"
        embed.add_field(name="Winners", value=wtext, inline=False)

    img_u = safe_url(gw.get("image_url"))
    thumb_u = safe_url(gw.get("thumbnail_url"))
    if img_u:
        embed.set_image(url=img_u)
    if thumb_u:
        embed.set_thumbnail(url=thumb_u)

    footer_extra = " • Preview expires in 15m" if preview else f" • {entry_count} participant(s)"
    embed.set_footer(text=f"Giveaway{footer_extra}")
    return embed


def build_active_view(guild_id: int, entry_count: int, emoji: str = "🎉") -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(GiveawayEnterButton(guild_id, emoji=emoji))
    view.add_item(GiveawayParticipantsButton(guild_id, entry_count))
    return view


def build_ended_view(guild_id: int, msg_id: int, entry_count: int, show_claim: bool) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    if show_claim:
        view.add_item(GiveawayClaimButton(guild_id, msg_id))
    view.add_item(GiveawayParticipantsButton(guild_id, entry_count))
    return view


def _gen_captcha_code() -> str:
    return "".join(RNG.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(5))


# ================= ENTRY LOGIC & MODALS =================
async def _finalize_entry(
    bot: commands.Bot,
    interaction: discord.Interaction,
    guild: discord.Guild,
    member: discord.Member,
    msg_id: int,
) -> None:
    cog = bot.get_cog("Giveaways")
    lock = cog.get_msg_lock(guild.id, msg_id) if cog else asyncio.Lock()

    async def reply(text: str) -> None:
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)

    should_end_drop = False
    gw: Optional[dict] = None
    cnt = 0
    extras: dict[int, int] = {}
    total_entries = 1

    async with lock:
        gw = get_gw(bot, guild.id, msg_id)
        if not gw or gw["ended"]:
            await reply("This giveaway has already ended.")
            return

        err = check_eligibility(bot, guild, member, gw)
        if err:
            await reply(f"❌ {err}")
            return

        conn = bot.get_db(guild.id)
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM giveaway_entries WHERE message_id=? AND user_id=?", (msg_id, member.id))
        if cur.fetchone():
            await reply("You are already entered in this giveaway.")
            return

        conn.execute(
            "INSERT OR IGNORE INTO giveaway_entries (message_id, user_id) VALUES (?, ?)",
            (msg_id, member.id),
        )
        conn.commit()

        cur.execute("SELECT COUNT(*) FROM giveaway_entries WHERE message_id=?", (msg_id,))
        cnt = cur.fetchone()[0]
        extras = get_extra_entries_map(bot, guild.id)
        stack = _get_bool(bot, guild.id, "gw_stack_extra", True)
        total_entries = compute_entry_count(member, extras, stack)

        if gw["is_drop"] and cnt >= gw["winners_count"]:
            should_end_drop = True

    # Acknowledge the interaction FIRST before any message.edit REST call
    await reply(f"✅ You entered **{gw['prize']}** with **{total_entries}** entr{'y' if total_entries == 1 else 'ies'}!")

    if should_end_drop:
        await end_giveaway(bot, guild, msg_id)
        return

    ch = guild.get_channel(gw["channel_id"])
    if isinstance(ch, discord.TextChannel):
        try:
            gmsg = await ch.fetch_message(msg_id)
            await gmsg.edit(
                embed=build_giveaway_embed(gw, cnt, extras),
                view=build_active_view(guild.id, cnt, gw["button_emoji"]),
            )
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass


class EntryGateModal(discord.ui.Modal, title="Verify Giveaway Entry"):
    def __init__(
        self,
        guild_id: int,
        msg_id: int,
        expected_code: Optional[str],
        expected_captcha: Optional[str],
    ):
        super().__init__(timeout=180)
        self.guild_id = guild_id
        self.msg_id = msg_id
        self.expected_code = expected_code
        self.expected_captcha = expected_captcha
        self.code_input: Optional[discord.ui.TextInput] = None
        self.captcha_input: Optional[discord.ui.TextInput] = None

        if expected_code:
            self.code_input = discord.ui.TextInput(
                label="Secret Entry Code",
                placeholder="Enter the secret code for this giveaway",
                required=True,
                max_length=100,
            )
            self.add_item(self.code_input)
        if expected_captcha:
            self.captcha_input = discord.ui.TextInput(
                label=f"Anti-bot code: {expected_captcha}",
                placeholder="Type the 5-character code shown above",
                min_length=len(expected_captcha),
                max_length=len(expected_captcha),
                required=True,
            )
            self.add_item(self.captcha_input)

    async def on_submit(self, interaction: discord.Interaction):
        if self.expected_code and self.code_input:
            if self.code_input.value.strip().lower() != self.expected_code.strip().lower():
                await interaction.response.send_message("❌ Incorrect secret code.", ephemeral=True)
                return
        if self.expected_captcha and self.captcha_input:
            if self.captcha_input.value.strip().upper() != self.expected_captcha.upper():
                await interaction.response.send_message(
                    "❌ Captcha code didn't match. Click Enter to try again.",
                    ephemeral=True,
                )
                return
        guild = interaction.client.get_guild(self.guild_id)
        member = guild.get_member(interaction.user.id) if guild else None
        if not guild or not member:
            await interaction.response.send_message("Could not verify server membership.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        await _finalize_entry(interaction.client, interaction, guild, member, self.msg_id)


# ================= PERSISTENT DYNAMIC ITEMS =================
class GiveawayEnterButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"gwy:enter:(?P<guild_id>\d+)",
):
    def __init__(self, guild_id: int, emoji: str = "🎉"):
        super().__init__(
            discord.ui.Button(
                label="Enter",
                emoji=safe_emoji(emoji),
                style=discord.ButtonStyle.success,
                custom_id=f"gwy:enter:{guild_id}",
            )
        )
        self.guild_id = guild_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /):
        return cls(int(match["guild_id"]), emoji=str(item.emoji) if item.emoji else "🎉")

    async def callback(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("Run this inside a server.", ephemeral=True)
            return
        msg_id = interaction.message.id
        cog = interaction.client.get_cog("Giveaways")
        lock = cog.get_msg_lock(guild.id, msg_id) if cog else asyncio.Lock()

        left = False
        cnt = 0
        extras: dict[int, int] = {}
        async with lock:
            gw = get_gw(interaction.client, guild.id, msg_id)
            if not gw:
                await interaction.response.send_message("Giveaway not found.", ephemeral=True)
                return
            if gw["ended"]:
                await interaction.response.send_message("This giveaway has already ended.", ephemeral=True)
                return

            conn = interaction.client.get_db(guild.id)
            cur = conn.cursor()
            cur.execute("SELECT 1 FROM giveaway_entries WHERE message_id=? AND user_id=?", (msg_id, interaction.user.id))
            if cur.fetchone():
                conn.execute("DELETE FROM giveaway_entries WHERE message_id=? AND user_id=?", (msg_id, interaction.user.id))
                conn.commit()
                cur.execute("SELECT COUNT(*) FROM giveaway_entries WHERE message_id=?", (msg_id,))
                cnt = cur.fetchone()[0]
                extras = get_extra_entries_map(interaction.client, guild.id)
                left = True

        if left:
            await interaction.response.send_message("↩️ You left this giveaway.", ephemeral=True)
            try:
                await interaction.message.edit(
                    embed=build_giveaway_embed(gw, cnt, extras),
                    view=build_active_view(guild.id, cnt, gw["button_emoji"]),
                )
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass
            return

        # Eligibility checks run BEFORE modal (modals must be the initial response)
        err = check_eligibility(interaction.client, guild, interaction.user, gw)
        if err:
            await interaction.response.send_message(f"❌ {err}", ephemeral=True)
            return

        sec_code = gw.get("secret_code") or None
        cap_code = _gen_captcha_code() if needs_captcha(interaction.client, guild, interaction.user, gw) else None
        if sec_code or cap_code:
            await interaction.response.send_modal(EntryGateModal(guild.id, msg_id, sec_code, cap_code))
            return

        await _finalize_entry(interaction.client, interaction, guild, interaction.user, msg_id)


class GiveawayParticipantsButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"gwy:parts:(?P<guild_id>\d+)",
):
    def __init__(self, guild_id: int, count: int = 0):
        super().__init__(
            discord.ui.Button(
                label=f"Participants ({count})"[:80],
                emoji="👥",
                style=discord.ButtonStyle.secondary,
                custom_id=f"gwy:parts:{guild_id}",
            )
        )
        self.guild_id = guild_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /):
        btn = cls(int(match["guild_id"]), 0)
        btn.item.label = (item.label or "Participants")[:80]
        return btn

    async def callback(self, interaction: discord.Interaction):
        guild = interaction.client.get_guild(self.guild_id)
        if not guild:
            await interaction.response.send_message("Server unavailable.", ephemeral=True)
            return
        msg_id = interaction.message.id
        gw = get_gw(interaction.client, guild.id, msg_id)
        if not gw:
            await interaction.response.send_message("Giveaway not found.", ephemeral=True)
            return
        cur = interaction.client.get_db(guild.id).cursor()
        cur.execute("SELECT user_id FROM giveaway_entries WHERE message_id=? ORDER BY rowid ASC", (msg_id,))
        uids = [r[0] for r in cur.fetchall()]
        if not uids:
            await interaction.response.send_message("No participants yet.", ephemeral=True)
            return

        extras = get_extra_entries_map(interaction.client, guild.id)
        stack = _get_bool(interaction.client, guild.id, "gw_stack_extra", True)
        lines = []
        total_tickets = 0
        for uid in uids:
            member = guild.get_member(uid)
            w = compute_entry_count(member, extras, stack) if member else 1
            total_tickets += w
            if len(lines) < 35:
                bonus_note = f" (+{w - 1} bonus)" if w > 1 else ""
                lines.append(f"• <@{uid}> — **{w}**{bonus_note}")
        extra_count = len(uids) - len(lines)
        if extra_count > 0:
            lines.append(f"\n*…and **{extra_count}** more participant(s).*")
        embed = discord.Embed(
            title=f"Participants • {gw['prize']}"[:256],
            description="\n".join(lines),
            color=EMBED_COLOR,
        )
        embed.set_footer(text=f"{len(uids)} unique participant(s) • {total_tickets} total entry tickets")
        await interaction.response.send_message(
            embed=embed,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class GiveawayClaimButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"gwy:claim:(?P<guild_id>\d+):(?P<msg_id>\d+)",
):
    def __init__(self, guild_id: int, msg_id: int):
        super().__init__(
            discord.ui.Button(
                label="Claim Prize",
                emoji="🎁",
                style=discord.ButtonStyle.primary,
                custom_id=f"gwy:claim:{guild_id}:{msg_id}",
            )
        )
        self.guild_id = guild_id
        self.msg_id = msg_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /):
        return cls(int(match["guild_id"]), int(match["msg_id"]))

    async def callback(self, interaction: discord.Interaction):
        guild = interaction.client.get_guild(self.guild_id)
        if not guild:
            await interaction.response.send_message("Server is unavailable right now.", ephemeral=True)
            return
        member = guild.get_member(interaction.user.id)
        if not member:
            await interaction.response.send_message("You must be in the server to claim this prize.", ephemeral=True)
            return

        cog = interaction.client.get_cog("Giveaways")
        claim_key = (self.guild_id, self.msg_id, member.id)
        if cog and claim_key in cog.claiming_locks:
            await interaction.response.send_message("Your claim is already being processed.", ephemeral=True)
            return
        if cog:
            cog.claiming_locks.add(claim_key)

        try:
            gw = get_gw(interaction.client, guild.id, self.msg_id)
            if not gw:
                await interaction.response.send_message("Giveaway record missing.", ephemeral=True)
                return

            conn = interaction.client.get_db(guild.id)
            cur = conn.cursor()
            cur.execute(
                "SELECT claimed, claim_deadline, claim_ticket_id, active "
                "FROM giveaway_winners WHERE message_id=? AND user_id=?",
                (self.msg_id, member.id),
            )
            wrow = cur.fetchone()
            if not wrow or not wrow[3]:
                await interaction.response.send_message(
                    "Only active winners can claim this prize (or your claim window expired).",
                    ephemeral=True,
                )
                return

            claimed, deadline, ticket_id, _ = wrow
            if claimed:
                note = f" (Ticket **#{ticket_id}**)" if ticket_id else ""
                await interaction.response.send_message(f"✅ You already claimed this prize{note}.", ephemeral=True)
                return
            if deadline and time.time() > deadline:
                await interaction.response.send_message("⌛ Your claim window has expired.", ephemeral=True)
                return

            await interaction.response.defer(ephemeral=True)
            opened_ticket_id: Optional[int] = None
            open_msg = ""

            if gw.get("claim_panel_id"):
                try:
                    from cogs.tickets import get_panel, get_ticket_by_channel, open_ticket
                except ImportError:
                    await interaction.followup.send(
                        "❌ Tickets module (`cogs/tickets.py`) is not loaded.",
                        ephemeral=True,
                    )
                    return

                panel = get_panel(interaction.client, guild.id, gw["claim_panel_id"])
                if not panel:
                    await interaction.followup.send(
                        "❌ The linked prize-claim ticket panel no longer exists. Contact server staff.",
                        ephemeral=True,
                    )
                    return

                jump = f"https://discord.com/channels/{guild.id}/{gw['channel_id']}/{self.msg_id}"
                ok, open_msg, created_target = await open_ticket(
                    interaction.client,
                    guild,
                    panel,
                    member,
                    context_note=(
                        f"🎁 **Giveaway Prize Claim**\n"
                        f"**Prize:** {gw['prize']}\n"
                        f"**Giveaway:** [Jump to Giveaway]({jump}) (`{self.msg_id}`)"
                    ),
                )
                if not ok:
                    await interaction.followup.send(f"❌ Could not open claim ticket: {open_msg}", ephemeral=True)
                    return
                if created_target is not None:
                    trow = get_ticket_by_channel(interaction.client, guild.id, created_target.id)
                    if trow:
                        opened_ticket_id = trow["id"]

            cur = conn.execute(
                "UPDATE giveaway_winners SET claimed=1, claim_deadline=NULL, claim_ticket_id=? "
                "WHERE message_id=? AND user_id=? AND active=1 AND claimed=0",
                (opened_ticket_id, self.msg_id, member.id),
            )
            if cur.rowcount == 0:
                await interaction.followup.send(
                    "⌛ Your claim status changed before completing (already claimed or expired).",
                    ephemeral=True,
                )
                return
            conn.commit()

            await refresh_ended_message(interaction.client, guild, self.msg_id)
            t_info = f" • Ticket **#{opened_ticket_id}**" if opened_ticket_id else ""
            await send_gw_log(
                interaction.client,
                guild,
                "🎁 Giveaway Prize Claimed",
                f"**Prize:** {gw['prize']}\n**Winner:** {member.mention} (`{member.id}`){t_info}",
            )

            if open_msg:
                await interaction.followup.send(f"✅ Prize claimed! {open_msg}", ephemeral=True)
            else:
                await interaction.followup.send(
                    f"✅ Marked your win for **{gw['prize']}** as claimed! Staff have been notified.",
                    ephemeral=True,
                )
        finally:
            if cog:
                cog.claiming_locks.discard(claim_key)


# ================= INTERACTIVE CREATE & PREVIEW =================
class GiveawaySetupModal(discord.ui.Modal, title="Create Giveaway"):
    def __init__(self, spec: dict, preview_msg_callback=None):
        super().__init__(timeout=300)
        self.spec = spec
        self.preview_msg_callback = preview_msg_callback

        dur_default = "drop" if spec.get("is_drop") else fmt_duration(spec.get("duration_seconds", 3600))
        self.prize_in = discord.ui.TextInput(
            label="Prize",
            placeholder="e.g. Discord Nitro, Robux, Steam Key",
            default=(spec.get("prize") or "")[:200] or None,
            required=True,
            max_length=200,
        )
        self.duration_in = discord.ui.TextInput(
            label="Duration (or type 'drop')",
            placeholder="e.g. 30m, 2h, 1d12h, or drop",
            default=dur_default[:40],
            required=True,
            max_length=40,
        )
        self.winners_in = discord.ui.TextInput(
            label="Winners (1–25)",
            default=str(spec.get("winners_count", 1)),
            required=True,
            max_length=3,
        )
        self.desc_in = discord.ui.TextInput(
            label="Description (optional)",
            style=discord.TextStyle.paragraph,
            default=(spec.get("description") or "")[:1000] or None,
            required=False,
            max_length=1000,
        )
        self.secret_in = discord.ui.TextInput(
            label="Secret Entry Code (optional)",
            placeholder="Leave blank for none",
            default=(spec.get("secret_code") or "")[:100] or None,
            required=False,
            max_length=100,
        )
        for item in (self.prize_in, self.duration_in, self.winners_in, self.desc_in, self.secret_in):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        prize_clean = self.prize_in.value.strip()[:200]
        if not prize_clean:
            await interaction.response.send_message("❌ Prize cannot be empty.", ephemeral=True)
            return

        raw_dur = self.duration_in.value.strip().lower()
        is_drop = raw_dur == "drop"
        if is_drop:
            dur_sec = 0
        else:
            parsed = parse_duration(raw_dur)
            if not parsed or parsed < 10 or parsed > MAX_DURATION_SEC:
                await interaction.response.send_message(
                    "❌ Duration must be between `10s` and `100d` (or type `drop` for a Giveaway Drop).",
                    ephemeral=True,
                )
                return
            dur_sec = parsed

        if not self.winners_in.value.strip().isdigit():
            await interaction.response.send_message("❌ Winners must be a number from `1` to `25`.", ephemeral=True)
            return
        winners = max(1, min(25, int(self.winners_in.value.strip())))

        self.spec["prize"] = prize_clean
        self.spec["is_drop"] = int(is_drop)
        self.spec["duration_seconds"] = dur_sec
        self.spec["winners_count"] = winners
        self.spec["description"] = self.desc_in.value.strip()[:1000]
        self.spec["secret_code"] = self.secret_in.value.strip()[:100] or None

        extras = get_extra_entries_map(interaction.client, interaction.guild.id)
        embed = build_giveaway_embed(self.spec, 0, extras, preview=True)
        view = GiveawayPreviewView(interaction.client, interaction.user.id, self.spec)

        if self.preview_msg_callback:
            await self.preview_msg_callback(interaction, embed, view)
        else:
            await interaction.response.send_message(
                content=f"Preview for <#{self.spec['channel_id']}> — press **Start** to publish:",
                embed=embed,
                view=view,
                ephemeral=True,
            )


class GiveawayPreviewView(discord.ui.View):
    def __init__(self, bot: commands.Bot, creator_id: int, spec: dict):
        super().__init__(timeout=PREVIEW_TIMEOUT_SEC)
        self.bot = bot
        self.creator_id = creator_id
        self.spec = spec

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.creator_id:
            await interaction.response.send_message("Only the creator can control this preview.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Start", emoji="✅", style=discord.ButtonStyle.success)
    async def start_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        self.stop()
        ok, msg, _ = await publish_giveaway(self.bot, interaction.guild, self.spec)
        try:
            await interaction.edit_original_response(content=msg if ok else f"❌ {msg}", embed=None, view=None)
        except (discord.NotFound, discord.HTTPException):
            await interaction.followup.send(msg if ok else f"❌ {msg}", ephemeral=True)

    @discord.ui.button(label="Edit", emoji="✏️", style=discord.ButtonStyle.primary)
    async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        async def update_preview(sub_inter: discord.Interaction, embed: discord.Embed, new_view: discord.ui.View):
            self.stop()
            await sub_inter.response.edit_message(
                content=f"Updated preview for <#{self.spec['channel_id']}> — press **Start** to publish:",
                embed=embed,
                view=new_view,
            )

        await interaction.response.send_modal(GiveawaySetupModal(dict(self.spec), preview_msg_callback=update_preview))

    @discord.ui.button(label="Cancel", emoji="🗑️", style=discord.ButtonStyle.danger)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="Giveaway creation cancelled.", embed=None, view=None)


# ================= PUBLISH / END / REROLL ENGINE =================
async def publish_giveaway(
    bot: commands.Bot,
    guild: discord.Guild,
    spec: dict,
) -> tuple[bool, str, Optional[int]]:
    ensure_gw_tables(bot, guild.id)
    ch = guild.get_channel(spec["channel_id"])
    if not isinstance(ch, discord.TextChannel):
        return False, "Target channel not found or is not a text channel.", None

    now = time.time()
    is_drop = bool(spec.get("is_drop"))
    ends_at = (now + MAX_DURATION_SEC) if is_drop else (now + int(spec.get("duration_seconds", 3600)))
    color_int = spec.get("color_int")
    if color_int is None:
        raw_def = _get_cfg(bot, guild.id, "gw_default_color", "")
        color_int = parse_hex_color(raw_def)
    emoji = safe_emoji(spec.get("button_emoji") or _get_cfg(bot, guild.id, "gw_button_emoji", "🎉"))

    gw_data = {
        "message_id": 0,
        "channel_id": ch.id,
        "prize": spec["prize"][:200],
        "description": (spec.get("description") or "")[:1000],
        "winners_count": max(1, min(25, int(spec.get("winners_count", 1)))),
        "host_id": spec["host_id"],
        "ends_at": ends_at,
        "ended": 0,
        "is_drop": int(is_drop),
        "min_account_days": int(spec.get("min_account_days", 0)),
        "min_server_days": int(spec.get("min_server_days", 0)),
        "min_msg_day": int(spec.get("min_msg_day", 0)),
        "min_msg_week": int(spec.get("min_msg_week", 0)),
        "min_msg_month": int(spec.get("min_msg_month", 0)),
        "min_msg_total": int(spec.get("min_msg_total", 0)),
        "required_role_id": spec.get("required_role_id"),
        "blacklist_role_id": spec.get("blacklist_role_id"),
        "bypass_role_id": spec.get("bypass_role_id"),
        "winner_role_id": spec.get("winner_role_id"),
        "entry_captcha": int(bool(spec.get("entry_captcha"))),
        "secret_code": spec.get("secret_code") or None,
        "claim_seconds": int(spec.get("claim_seconds", 0)),
        "claim_panel_id": spec.get("claim_panel_id"),
        "color_int": color_int,
        "image_url": safe_url(spec.get("image_url")),
        "thumbnail_url": safe_url(spec.get("thumbnail_url")),
        "button_emoji": emoji,
        "winners_json": "[]",
        "created_at": now,
    }

    extras = get_extra_entries_map(bot, guild.id)
    try:
        msg = await ch.send(
            embed=build_giveaway_embed(gw_data, 0, extras),
            view=build_active_view(guild.id, 0, emoji),
        )
    except (discord.Forbidden, discord.HTTPException) as exc:
        return False, f"Could not send giveaway in {ch.mention}: {exc}", None

    gw_data["message_id"] = msg.id
    conn = bot.get_db(guild.id)
    placeholders = ", ".join("?" for _ in GW_COLS)
    conn.execute(
        f"INSERT INTO giveaways ({', '.join(GW_COLS)}) VALUES ({placeholders})",
        tuple(gw_data[c] for c in GW_COLS),
    )
    conn.commit()

    await send_gw_log(
        bot,
        guild,
        "🎉 Giveaway Started",
        f"**Prize:** {gw_data['prize']}\n**Channel:** {ch.mention}\n**Host:** <@{gw_data['host_id']}>\n**ID:** `{msg.id}`",
    )
    return True, f"✅ Giveaway started in {ch.mention} (ID: `{msg.id}`).", msg.id


async def refresh_ended_message(bot: commands.Bot, guild: discord.Guild, msg_id: int) -> None:
    gw = get_gw(bot, guild.id, msg_id)
    if not gw:
        return
    ch = guild.get_channel(gw["channel_id"])
    if not isinstance(ch, discord.TextChannel):
        return
    cur = bot.get_db(guild.id).cursor()
    cur.execute("SELECT COUNT(*) FROM giveaway_entries WHERE message_id=?", (msg_id,))
    entry_count = cur.fetchone()[0]
    extras = get_extra_entries_map(bot, guild.id)
    winner_rows = get_active_winners_rows(bot, guild.id, msg_id)
    show_claim = bool(winner_rows) and bool(gw.get("claim_panel_id") or gw.get("claim_seconds", 0) > 0)
    try:
        msg = await ch.fetch_message(msg_id)
        await msg.edit(
            embed=build_giveaway_embed(gw, entry_count, extras, winner_rows=winner_rows),
            view=build_ended_view(guild.id, msg_id, entry_count, show_claim=show_claim),
        )
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        pass


async def _notify_winners_dm(
    bot: commands.Bot,
    guild: discord.Guild,
    gw: dict,
    winner_ids: list[int],
    deadline: Optional[float],
) -> None:
    if not _get_bool(bot, guild.id, "gw_dm_winners", True):
        return
    jump = f"https://discord.com/channels/{guild.id}/{gw['channel_id']}/{gw['message_id']}"
    show_claim = bool(gw.get("claim_panel_id") or gw.get("claim_seconds", 0) > 0)
    dl_line = f"\n**Claim deadline:** <t:{int(deadline)}:R> (<t:{int(deadline)}:f>)" if deadline else ""

    for uid in winner_ids:
        member = guild.get_member(uid)
        if not member:
            continue
        embed = discord.Embed(
            title=f"🎉 You won a giveaway in {guild.name}!",
            description=f"**Prize:** {gw['prize']}\n**Link:** [Jump to Giveaway]({jump}){dl_line}",
            color=EMBED_COLOR,
            timestamp=discord.utils.utcnow(),
        )
        view = None
        if show_claim:
            view = discord.ui.View(timeout=None)
            view.add_item(GiveawayClaimButton(guild.id, gw["message_id"]))
        try:
            await member.send(embed=embed, view=view)
        except (discord.Forbidden, discord.HTTPException):
            pass


async def _grant_winner_role(guild: discord.Guild, role_id: Optional[int], user_ids: list[int]) -> None:
    if not role_id:
        return
    role = guild.get_role(role_id)
    if not role or role.is_default() or role.managed or (guild.me and role >= guild.me.top_role):
        return
    for uid in user_ids:
        m = guild.get_member(uid)
        if m:
            try:
                await m.add_roles(role, reason="Giveaway winner")
            except (discord.Forbidden, discord.HTTPException):
                pass


async def _remove_winner_role(guild: discord.Guild, role_id: Optional[int], user_id: int) -> None:
    if not role_id:
        return
    role = guild.get_role(role_id)
    if not role or role.is_default() or role.managed or (guild.me and role >= guild.me.top_role):
        return
    m = guild.get_member(user_id)
    if m:
        try:
            await m.remove_roles(role, reason="Giveaway claim expired (auto-rerolled)")
        except (discord.Forbidden, discord.HTTPException):
            pass


async def end_giveaway(bot: commands.Bot, guild: discord.Guild, msg_id: int) -> tuple[bool, str]:
    cog = bot.get_cog("Giveaways")
    lock = cog.get_msg_lock(guild.id, msg_id) if cog else asyncio.Lock()

    async with lock:
        gw = get_gw(bot, guild.id, msg_id)
        if not gw:
            return False, "Giveaway not found."
        if gw["ended"]:
            return False, "Giveaway already ended."

        conn = bot.get_db(guild.id)
        cur = conn.cursor()
        cur.execute("SELECT user_id FROM giveaway_entries WHERE message_id=?", (msg_id,))
        entry_ids = [r[0] for r in cur.fetchall()]
        extras = get_extra_entries_map(bot, guild.id)
        stack = _get_bool(bot, guild.id, "gw_stack_extra", True)

        pool = []
        for uid in entry_ids:
            m = guild.get_member(uid)
            if m and not m.bot:
                pool.append((uid, compute_entry_count(m, extras, stack)))

        winners = weighted_draw(pool, gw["winners_count"])
        now = time.time()
        claim_dl = (now + gw["claim_seconds"]) if (gw.get("claim_seconds", 0) > 0 and winners) else None

        cur.execute(
            "UPDATE giveaways SET ended=1, ends_at=?, winners_json=? WHERE message_id=? AND ended=0",
            (now, json.dumps(winners), msg_id),
        )
        if cur.rowcount == 0:
            return False, "Giveaway already ended."

        for uid in winners:
            conn.execute(
                "INSERT OR REPLACE INTO giveaway_winners "
                "(message_id, user_id, claimed, claim_deadline, claim_ticket_id, active) "
                "VALUES (?, ?, 0, ?, NULL, 1)",
                (msg_id, uid, claim_dl),
            )
        conn.commit()

        gw["ended"] = 1
        gw["ends_at"] = now
        gw["winners_json"] = json.dumps(winners)

    await _grant_winner_role(guild, gw.get("winner_role_id"), winners)
    await refresh_ended_message(bot, guild, msg_id)

    ch = guild.get_channel(gw["channel_id"])
    if isinstance(ch, discord.TextChannel):
        if winners:
            mentions = ", ".join(f"<@{uid}>" for uid in winners)
            claim_note = ""
            if gw.get("claim_panel_id") and claim_dl:
                claim_note = f"\nClick **Claim Prize** above (or in your DM) before <t:{int(claim_dl)}:R> to open your claim ticket!"
            elif gw.get("claim_panel_id"):
                claim_note = "\nClick **Claim Prize** above (or in your DM) to open your claim ticket!"
            elif claim_dl:
                claim_note = f"\nClick **Claim Prize** above (or in your DM) before <t:{int(claim_dl)}:R> to confirm!"
            try:
                await ch.send(f"🎉 Congratulations {mentions}! You won **{gw['prize']}**!{claim_note}")
            except (discord.Forbidden, discord.HTTPException):
                pass
        else:
            try:
                await ch.send(f"Giveaway for **{gw['prize']}** ended with no eligible winners.")
            except (discord.Forbidden, discord.HTTPException):
                pass

    await _notify_winners_dm(bot, guild, gw, winners, claim_dl)

    if _get_bool(bot, guild.id, "gw_dm_host", True):
        host = guild.get_member(gw["host_id"])
        if host:
            wtext = ", ".join(f"<@{uid}>" for uid in winners) if winners else "No eligible winners"
            try:
                await host.send(
                    embed=discord.Embed(
                        title=f"Your Giveaway Ended • {guild.name}",
                        description=f"**Prize:** {gw['prize']}\n**Participants:** {len(entry_ids)}\n**Winners:** {wtext}",
                        color=EMBED_COLOR,
                    )
                )
            except (discord.Forbidden, discord.HTTPException):
                pass

    await send_gw_log(
        bot,
        guild,
        "🏁 Giveaway Ended",
        f"**Prize:** {gw['prize']}\n**Participants:** {len(entry_ids)}\n"
        f"**Winners:** {', '.join(f'<@{u}>' for u in winners) or 'None'}\n**ID:** `{msg_id}`",
    )
    return True, f"Ended **{gw['prize']}** ({len(winners)} winner(s))."


async def reroll_giveaway(
    bot: commands.Bot,
    guild: discord.Guild,
    msg_id: int,
    count: int = 1,
    replace_user_id: Optional[int] = None,
    reason_prefix: str = "Rerolled",
    is_auto_expire: bool = False,
) -> tuple[bool, str, list[int]]:
    cog = bot.get_cog("Giveaways")
    lock = cog.get_msg_lock(guild.id, msg_id) if cog else asyncio.Lock()

    removed_role_for: Optional[int] = None
    async with lock:
        gw = get_gw(bot, guild.id, msg_id)
        if not gw or not gw["ended"]:
            return False, "Giveaway not found or has not ended yet.", []

        conn = bot.get_db(guild.id)
        cur = conn.cursor()

        if replace_user_id is not None:
            if is_auto_expire:
                cur.execute(
                    "UPDATE giveaway_winners SET active=0, claim_deadline=NULL "
                    "WHERE message_id=? AND user_id=? AND active=1 AND claimed=0 "
                    "AND claim_deadline IS NOT NULL AND claim_deadline <= ?",
                    (msg_id, replace_user_id, time.time()),
                )
            else:
                cur.execute(
                    "UPDATE giveaway_winners SET active=0, claim_deadline=NULL "
                    "WHERE message_id=? AND user_id=? AND active=1",
                    (msg_id, replace_user_id),
                )
            if cur.rowcount == 0:
                return False, "That user is no longer an active unclaimed winner.", []
            removed_role_for = replace_user_id

        cur.execute("SELECT user_id FROM giveaway_winners WHERE message_id=?", (msg_id,))
        already_drawn = {r[0] for r in cur.fetchall()}

        cur.execute("SELECT user_id FROM giveaway_entries WHERE message_id=?", (msg_id,))
        entry_ids = [r[0] for r in cur.fetchall() if r[0] not in already_drawn]
        extras = get_extra_entries_map(bot, guild.id)
        stack = _get_bool(bot, guild.id, "gw_stack_extra", True)

        pool = []
        for uid in entry_ids:
            m = guild.get_member(uid)
            if m and not m.bot:
                pool.append((uid, compute_entry_count(m, extras, stack)))

        new_winners = weighted_draw(pool, count)
        claim_dl = (time.time() + gw["claim_seconds"]) if (gw.get("claim_seconds", 0) > 0 and new_winners) else None

        for uid in new_winners:
            conn.execute(
                "INSERT OR REPLACE INTO giveaway_winners "
                "(message_id, user_id, claimed, claim_deadline, claim_ticket_id, active) "
                "VALUES (?, ?, 0, ?, NULL, 1)",
                (msg_id, uid, claim_dl),
            )

        cur.execute(
            "SELECT user_id FROM giveaway_winners WHERE message_id=? AND active=1 ORDER BY rowid ASC",
            (msg_id,),
        )
        active_ids = [r[0] for r in cur.fetchall()]
        conn.execute("UPDATE giveaways SET winners_json=? WHERE message_id=?", (json.dumps(active_ids), msg_id))
        conn.commit()

    if removed_role_for is not None:
        await _remove_winner_role(guild, gw.get("winner_role_id"), removed_role_for)
    await _grant_winner_role(guild, gw.get("winner_role_id"), new_winners)
    await refresh_ended_message(bot, guild, msg_id)

    ch = guild.get_channel(gw["channel_id"])
    if isinstance(ch, discord.TextChannel):
        if new_winners:
            mentions = ", ".join(f"<@{uid}>" for uid in new_winners)
            dl_note = f" — claim before <t:{int(claim_dl)}:R>!" if claim_dl else "!"
            try:
                await ch.send(f"🔁 **{reason_prefix}:** New winner(s) for **{gw['prize']}**: {mentions}{dl_note}")
            except (discord.Forbidden, discord.HTTPException):
                pass
        elif replace_user_id is not None:
            try:
                await ch.send(
                    f"🔁 **{reason_prefix}:** <@{replace_user_id}> missed claim time, and no eligible entrants remain."
                )
            except (discord.Forbidden, discord.HTTPException):
                pass

    if new_winners:
        await _notify_winners_dm(bot, guild, gw, new_winners, claim_dl)

    await send_gw_log(
        bot,
        guild,
        f"🔁 Giveaway {reason_prefix}",
        f"**Prize:** {gw['prize']}\n"
        + (f"**Replaced:** <@{replace_user_id}>\n" if replace_user_id else "")
        + f"**New winner(s):** {', '.join(f'<@{u}>' for u in new_winners) or 'None'}\n**ID:** `{msg_id}`",
    )
    return True, f"{reason_prefix}: drew **{len(new_winners)}** new winner(s).", new_winners


# ================= COG =================
class GiveawaysCog(commands.Cog, name="Giveaways"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.msg_locks: dict[tuple[int, int], asyncio.Lock] = {}
        self.claiming_locks: set[tuple[int, int, int]] = set()
        self._dynamic_items = (GiveawayEnterButton, GiveawayParticipantsButton, GiveawayClaimButton)

        self.ctx_reroll = app_commands.ContextMenu(
            name="Reroll Giveaway",
            callback=self.reroll_context_menu,
        )

        self.gw_group = app_commands.Group(
            name="giveaway",
            description="GiveawayBoat-style giveaways with drops, requirements, templates & claim tickets",
            guild_only=True,
            default_permissions=discord.Permissions(manage_guild=True),
        )
        self.gw_group.command(name="create", description="Interactive modal + live preview before posting")(self.gw_create)
        self.gw_group.command(name="start", description="Quick-start a giveaway directly without preview")(self.gw_start)
        self.gw_group.command(name="drop", description="Start a first-come, first-served Giveaway Drop")(self.gw_drop)
        self.gw_group.command(name="edit", description="Edit an active giveaway's details or claim ticket panel")(self.gw_edit)
        self.gw_group.command(name="end", description="End an active giveaway immediately")(self.gw_end)
        self.gw_group.command(name="delete", description="Delete a giveaway without picking winners")(self.gw_delete)
        self.gw_group.command(name="reroll", description="Reroll winner(s) for an ended giveaway")(self.gw_reroll)
        self.gw_group.command(name="list", description="List active giveaways in this server")(self.gw_list)
        self.gw_group.command(name="participants", description="View entrants and bonus entries for a giveaway")(self.gw_participants)
        self.gw_group.command(name="extra-entries", description="Manage +N bonus entries per role (up to 250)")(self.gw_extra_entries)
        self.gw_group.command(name="config", description="Configure logs, manager role, default color, DMs & captcha")(self.gw_config)

        self.tpl_group = app_commands.Group(name="template", description="Save and reuse giveaway templates")
        self.tpl_group.command(name="save", description="Save a reusable giveaway template")(self.tpl_save)
        self.tpl_group.command(name="list", description="List saved giveaway templates")(self.tpl_list)
        self.tpl_group.command(name="view", description="Inspect a saved template")(self.tpl_view)
        self.tpl_group.command(name="delete", description="Delete a saved template")(self.tpl_delete)
        self.tpl_group.command(name="use", description="Launch a giveaway from a saved template")(self.tpl_use)
        self.gw_group.add_command(self.tpl_group)

        self.sch_group = app_commands.Group(name="schedule", description="Schedule giveaways from templates")
        self.sch_group.command(name="create", description="Schedule a template giveaway up to 100 days ahead")(self.sch_create)
        self.sch_group.command(name="list", description="List scheduled giveaways")(self.sch_list)
        self.sch_group.command(name="delete", description="Delete a scheduled giveaway by ID")(self.sch_delete)
        self.gw_group.add_command(self.sch_group)

    def get_msg_lock(self, guild_id: int, msg_id: int) -> asyncio.Lock:
        key = (guild_id, msg_id)
        lock = self.msg_locks.get(key)
        if lock is None:
            if len(self.msg_locks) > 1000:
                self.msg_locks = {k: v for k, v in self.msg_locks.items() if v.locked()}
            lock = asyncio.Lock()
            self.msg_locks[key] = lock
        return lock

    async def cog_load(self):
        self.bot.add_dynamic_items(*self._dynamic_items)
        self.bot.tree.add_command(self.gw_group)
        self.bot.tree.add_command(self.ctx_reroll)
        if not self.gw_loop.is_running():
            self.gw_loop.start()

    async def cog_unload(self):
        if self.gw_loop.is_running():
            self.gw_loop.cancel()
        self.bot.remove_dynamic_items(*self._dynamic_items)
        self.bot.tree.remove_command(self.gw_group.name)
        self.bot.tree.remove_command(self.ctx_reroll.name, type=self.ctx_reroll.type)

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild):
        self.msg_locks = {k: v for k, v in self.msg_locks.items() if k[0] != guild.id}
        self.claiming_locks = {k for k in self.claiming_locks if k[0] != guild.id}

    # ----- Lightweight message counter (for message requirements) -----
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if not message.guild or message.author.bot or message.webhook_id is not None:
            return
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return
        tw_raw = _get_cfg(self.bot, message.guild.id, "tripwire_channel_id", "")
        if tw_raw.isdigit() and message.channel.id == int(tw_raw):
            return
        prefixes = getattr(self.bot, "prefixes", {})
        prefix = prefixes.get(message.guild.id)
        if prefix is None:
            prefix = _get_cfg(self.bot, message.guild.id, "prefix", "b2!")
        if prefix and message.content.startswith(prefix):
            return

        ensure_gw_tables(self.bot, message.guild.id)
        day_k, week_k, month_k = period_keys()
        conn = self.bot.get_db(message.guild.id)
        conn.execute(
            """
            INSERT INTO gw_message_stats (user_id, total, day_key, day_count, week_key, week_count, month_key, month_count)
            VALUES (?, 1, ?, 1, ?, 1, ?, 1)
            ON CONFLICT(user_id) DO UPDATE SET
                total = total + 1,
                day_count = CASE WHEN day_key = excluded.day_key THEN day_count + 1 ELSE 1 END,
                day_key = excluded.day_key,
                week_count = CASE WHEN week_key = excluded.week_key THEN week_count + 1 ELSE 1 END,
                week_key = excluded.week_key,
                month_count = CASE WHEN month_key = excluded.month_key THEN month_count + 1 ELSE 1 END,
                month_key = excluded.month_key
            """,
            (message.author.id, day_k, week_k, month_k),
        )
        conn.commit()

    # ----- Background loop: end timed giveaways, auto-reroll expired claims, post schedules -----
    @tasks.loop(seconds=10)
    async def gw_loop(self):
        now = time.time()
        for guild in self.bot.guilds:
            ensure_gw_tables(self.bot, guild.id)
            conn = self.bot.get_db(guild.id)
            cur = conn.cursor()

            # 1. End due timed giveaways
            cur.execute("SELECT message_id FROM giveaways WHERE ended=0 AND is_drop=0 AND ends_at <= ?", (now,))
            for (mid,) in cur.fetchall():
                try:
                    await end_giveaway(self.bot, guild, mid)
                except Exception as exc:
                    print(f"[{guild.id}] Giveaway end error ({mid}): {exc}")

            # 2. Auto-reroll expired unclaimed winners
            cur.execute(
                "SELECT message_id, user_id FROM giveaway_winners "
                "WHERE active=1 AND claimed=0 AND claim_deadline IS NOT NULL AND claim_deadline <= ?",
                (now,),
            )
            for mid, uid in cur.fetchall():
                try:
                    await reroll_giveaway(
                        self.bot,
                        guild,
                        mid,
                        count=1,
                        replace_user_id=uid,
                        reason_prefix=f"Claim Expired (<@{uid}>)",
                        is_auto_expire=True,
                    )
                except Exception as exc:
                    print(f"[{guild.id}] Auto-reroll error ({mid}/{uid}): {exc}")

            # 3. Fire due scheduled giveaways
            cur.execute(
                "SELECT id, template_name, channel_id, host_id, repeat_seconds, remaining_runs "
                "FROM giveaway_schedules WHERE next_run_at <= ?",
                (now,),
            )
            for sid, tpl_name, cid, host_id, rep_sec, rem_runs in cur.fetchall():
                tpl = get_template(self.bot, guild.id, tpl_name)
                if not tpl:
                    conn.execute("DELETE FROM giveaway_schedules WHERE id=?", (sid,))
                    conn.commit()
                    await send_gw_log(
                        self.bot,
                        guild,
                        "⚠️ Scheduled Giveaway Removed",
                        f"Schedule **`#{sid}`** was removed because template `{tpl_name}` no longer exists.",
                    )
                    continue

                spec = dict(tpl)
                spec["channel_id"] = cid
                spec["host_id"] = host_id
                try:
                    await publish_giveaway(self.bot, guild, spec)
                except Exception as exc:
                    print(f"[{guild.id}] Scheduled giveaway error ({sid}): {exc}")

                if rep_sec > 0 and (rem_runs is None or rem_runs > 1):
                    new_rem = (rem_runs - 1) if rem_runs is not None else None
                    conn.execute(
                        "UPDATE giveaway_schedules SET next_run_at=?, remaining_runs=? WHERE id=?",
                        (now + rep_sec, new_rem, sid),
                    )
                else:
                    conn.execute("DELETE FROM giveaway_schedules WHERE id=?", (sid,))
                conn.commit()

    @gw_loop.before_loop
    async def before_gw_loop(self):
        await self.bot.wait_until_ready()

    # ----- Top-level /messages + right-click Reroll Giveaway -----
    @app_commands.command(name="messages", description="Check tracked messages (today, week, month, total) for giveaways")
    @app_commands.guild_only()
    async def messages_cmd(self, interaction: discord.Interaction, member: Optional[discord.Member] = None):
        target = member or interaction.user
        counts = get_member_msg_counts(self.bot, interaction.guild.id, target.id)
        embed = discord.Embed(title=f"Message Activity • {target.display_name}", color=EMBED_COLOR)
        embed.add_field(name="Today", value=f"**{counts['day']}**", inline=True)
        embed.add_field(name="This Week", value=f"**{counts['week']}**", inline=True)
        embed.add_field(name="This Month", value=f"**{counts['month']}**", inline=True)
        embed.add_field(name="All-Time", value=f"**{counts['total']}**", inline=True)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def reroll_context_menu(self, interaction: discord.Interaction, message: discord.Message):
        if not interaction.guild or not is_gw_manager(self.bot, interaction.guild, interaction.user):
            await interaction.response.send_message(
                "Only giveaway managers or admins can reroll giveaways.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        ok, msg, _ = await reroll_giveaway(self.bot, interaction.guild, message.id, count=1)
        await interaction.followup.send(f"{'✅' if ok else '❌'} {msg}", ephemeral=True)

    # ----- /giveaway callbacks -----
    def _ensure_mgr(self, interaction: discord.Interaction) -> bool:
        return is_gw_manager(self.bot, interaction.guild, interaction.user)

    def _parse_claim_time(self, raw: Optional[str]) -> tuple[bool, int]:
        if not raw:
            return True, 0
        if raw.strip().lower() in ("0", "0s", "off", "none"):
            return True, 0
        secs = parse_duration(raw)
        if secs is None or secs < MIN_CLAIM_SEC or secs > MAX_CLAIM_SEC:
            return False, 0
        return True, secs

    async def gw_create(
        self,
        interaction: discord.Interaction,
        channel: Optional[discord.TextChannel] = None,
        required_role: Optional[discord.Role] = None,
        blacklist_role: Optional[discord.Role] = None,
        bypass_role: Optional[discord.Role] = None,
        winner_role: Optional[discord.Role] = None,
        min_messages_today: app_commands.Range[int, 0, 10000] = 0,
        min_messages_week: app_commands.Range[int, 0, 50000] = 0,
        min_messages_month: app_commands.Range[int, 0, 200000] = 0,
        min_messages_total: app_commands.Range[int, 0, 1000000] = 0,
        min_account_days: app_commands.Range[int, 0, 3650] = 0,
        min_server_days: app_commands.Range[int, 0, 3650] = 0,
        entry_captcha: bool = False,
        claim_time: Optional[str] = None,
        claim_panel_id: Optional[int] = None,
        drop: bool = False,
        color: Optional[str] = None,
        image_url: Optional[str] = None,
        thumbnail_url: Optional[str] = None,
        button_emoji: Optional[str] = None,
        host: Optional[discord.Member] = None,
    ):
        if not self._ensure_mgr(interaction):
            await interaction.response.send_message(
                "Only giveaway managers or admins can create giveaways.",
                ephemeral=True,
            )
            return
        target = channel or interaction.channel
        if not isinstance(target, discord.TextChannel):
            await interaction.response.send_message("Select a text channel.", ephemeral=True)
            return
        ok_ct, claim_secs = self._parse_claim_time(claim_time)
        if not ok_ct:
            await interaction.response.send_message(
                "❌ `claim_time` must be between `5s` and `30d` (e.g. `10m`, `1h`, `1d`).",
                ephemeral=True,
            )
            return
        role_err = validate_winner_role(winner_role)
        if role_err:
            await interaction.response.send_message(f"❌ {role_err}", ephemeral=True)
            return
        vis_err = validate_visuals(color, image_url, thumbnail_url)
        if vis_err:
            await interaction.response.send_message(f"❌ {vis_err}", ephemeral=True)
            return

        spec = {
            "channel_id": target.id,
            "host_id": (host or interaction.user).id,
            "is_drop": int(drop),
            "duration_seconds": 3600,
            "winners_count": 1,
            "required_role_id": required_role.id if required_role else None,
            "blacklist_role_id": blacklist_role.id if blacklist_role else None,
            "bypass_role_id": bypass_role.id if bypass_role else None,
            "winner_role_id": winner_role.id if winner_role else None,
            "min_msg_day": min_messages_today,
            "min_msg_week": min_messages_week,
            "min_msg_month": min_messages_month,
            "min_msg_total": min_messages_total,
            "min_account_days": min_account_days,
            "min_server_days": min_server_days,
            "entry_captcha": int(entry_captcha),
            "claim_seconds": claim_secs,
            "claim_panel_id": (claim_panel_id if claim_panel_id and claim_panel_id > 0 else None),
            "color_int": parse_hex_color(color),
            "image_url": image_url,
            "thumbnail_url": thumbnail_url,
            "button_emoji": button_emoji,
        }
        await interaction.response.send_modal(GiveawaySetupModal(spec))

    async def gw_start(
        self,
        interaction: discord.Interaction,
        prize: str,
        duration: str,
        winners: app_commands.Range[int, 1, 25] = 1,
        channel: Optional[discord.TextChannel] = None,
        description: str = "",
        required_role: Optional[discord.Role] = None,
        blacklist_role: Optional[discord.Role] = None,
        bypass_role: Optional[discord.Role] = None,
        winner_role: Optional[discord.Role] = None,
        min_messages_today: app_commands.Range[int, 0, 10000] = 0,
        min_messages_week: app_commands.Range[int, 0, 50000] = 0,
        min_messages_month: app_commands.Range[int, 0, 200000] = 0,
        min_messages_total: app_commands.Range[int, 0, 1000000] = 0,
        min_account_days: app_commands.Range[int, 0, 3650] = 0,
        min_server_days: app_commands.Range[int, 0, 3650] = 0,
        entry_captcha: bool = False,
        secret_code: Optional[str] = None,
        claim_time: Optional[str] = None,
        claim_panel_id: Optional[int] = None,
        color: Optional[str] = None,
        image_url: Optional[str] = None,
        thumbnail_url: Optional[str] = None,
        button_emoji: Optional[str] = None,
        host: Optional[discord.Member] = None,
    ):
        if not self._ensure_mgr(interaction):
            await interaction.response.send_message(
                "Only giveaway managers or admins can start giveaways.",
                ephemeral=True,
            )
            return
        if not prize.strip():
            await interaction.response.send_message("❌ Prize cannot be empty.", ephemeral=True)
            return
        dur = parse_duration(duration)
        if not dur or dur < 10 or dur > MAX_DURATION_SEC:
            await interaction.response.send_message(
                "❌ Duration must be between `10s` and `100d` (e.g. `10m`, `2h`, `1d`).",
                ephemeral=True,
            )
            return
        ok_ct, claim_secs = self._parse_claim_time(claim_time)
        if not ok_ct:
            await interaction.response.send_message("❌ `claim_time` must be between `5s` and `30d`.", ephemeral=True)
            return
        role_err = validate_winner_role(winner_role)
        if role_err:
            await interaction.response.send_message(f"❌ {role_err}", ephemeral=True)
            return
        vis_err = validate_visuals(color, image_url, thumbnail_url)
        if vis_err:
            await interaction.response.send_message(f"❌ {vis_err}", ephemeral=True)
            return
        target = channel or interaction.channel
        if not isinstance(target, discord.TextChannel):
            await interaction.response.send_message("Select a text channel.", ephemeral=True)
            return

        spec = {
            "channel_id": target.id,
            "host_id": (host or interaction.user).id,
            "prize": prize.strip(),
            "description": description.strip(),
            "winners_count": winners,
            "duration_seconds": dur,
            "is_drop": 0,
            "required_role_id": required_role.id if required_role else None,
            "blacklist_role_id": blacklist_role.id if blacklist_role else None,
            "bypass_role_id": bypass_role.id if bypass_role else None,
            "winner_role_id": winner_role.id if winner_role else None,
            "min_msg_day": min_messages_today,
            "min_msg_week": min_messages_week,
            "min_msg_month": min_messages_month,
            "min_msg_total": min_messages_total,
            "min_account_days": min_account_days,
            "min_server_days": min_server_days,
            "entry_captcha": int(entry_captcha),
            "secret_code": (secret_code.strip() if secret_code and secret_code.strip() else None),
            "claim_seconds": claim_secs,
            "claim_panel_id": (claim_panel_id if claim_panel_id and claim_panel_id > 0 else None),
            "color_int": parse_hex_color(color),
            "image_url": image_url,
            "thumbnail_url": thumbnail_url,
            "button_emoji": button_emoji,
        }
        await interaction.response.defer(ephemeral=True)
        ok, msg, _ = await publish_giveaway(self.bot, interaction.guild, spec)
        await interaction.followup.send(msg if ok else f"❌ {msg}", ephemeral=True)

    async def gw_drop(
        self,
        interaction: discord.Interaction,
        prize: str,
        winners: app_commands.Range[int, 1, 25] = 1,
        channel: Optional[discord.TextChannel] = None,
        description: str = "",
        required_role: Optional[discord.Role] = None,
        blacklist_role: Optional[discord.Role] = None,
        bypass_role: Optional[discord.Role] = None,
        winner_role: Optional[discord.Role] = None,
        min_messages_today: app_commands.Range[int, 0, 10000] = 0,
        min_messages_week: app_commands.Range[int, 0, 50000] = 0,
        min_messages_month: app_commands.Range[int, 0, 200000] = 0,
        min_messages_total: app_commands.Range[int, 0, 1000000] = 0,
        min_account_days: app_commands.Range[int, 0, 3650] = 0,
        min_server_days: app_commands.Range[int, 0, 3650] = 0,
        entry_captcha: bool = False,
        secret_code: Optional[str] = None,
        claim_time: Optional[str] = None,
        claim_panel_id: Optional[int] = None,
        color: Optional[str] = None,
        button_emoji: Optional[str] = None,
        host: Optional[discord.Member] = None,
    ):
        if not self._ensure_mgr(interaction):
            await interaction.response.send_message(
                "Only giveaway managers or admins can start drops.",
                ephemeral=True,
            )
            return
        if not prize.strip():
            await interaction.response.send_message("❌ Prize cannot be empty.", ephemeral=True)
            return
        ok_ct, claim_secs = self._parse_claim_time(claim_time)
        if not ok_ct:
            await interaction.response.send_message("❌ `claim_time` must be between `5s` and `30d`.", ephemeral=True)
            return
        role_err = validate_winner_role(winner_role)
        if role_err:
            await interaction.response.send_message(f"❌ {role_err}", ephemeral=True)
            return
        vis_err = validate_visuals(color, None, None)
        if vis_err:
            await interaction.response.send_message(f"❌ {vis_err}", ephemeral=True)
            return
        target = channel or interaction.channel
        if not isinstance(target, discord.TextChannel):
            await interaction.response.send_message("Select a text channel.", ephemeral=True)
            return

        spec = {
            "channel_id": target.id,
            "host_id": (host or interaction.user).id,
            "prize": prize.strip(),
            "description": description.strip(),
            "winners_count": winners,
            "duration_seconds": 0,
            "is_drop": 1,
            "required_role_id": required_role.id if required_role else None,
            "blacklist_role_id": blacklist_role.id if blacklist_role else None,
            "bypass_role_id": bypass_role.id if bypass_role else None,
            "winner_role_id": winner_role.id if winner_role else None,
            "min_msg_day": min_messages_today,
            "min_msg_week": min_messages_week,
            "min_msg_month": min_messages_month,
            "min_msg_total": min_messages_total,
            "min_account_days": min_account_days,
            "min_server_days": min_server_days,
            "entry_captcha": int(entry_captcha),
            "secret_code": (secret_code.strip() if secret_code and secret_code.strip() else None),
            "claim_seconds": claim_secs,
            "claim_panel_id": (claim_panel_id if claim_panel_id and claim_panel_id > 0 else None),
            "color_int": parse_hex_color(color),
            "button_emoji": button_emoji,
        }
        await interaction.response.defer(ephemeral=True)
        ok, msg, _ = await publish_giveaway(self.bot, interaction.guild, spec)
        await interaction.followup.send(msg if ok else f"❌ {msg}", ephemeral=True)

    async def gw_edit(
        self,
        interaction: discord.Interaction,
        message_id: str,
        prize: Optional[str] = None,
        duration: Optional[str] = None,
        winners: Optional[app_commands.Range[int, 1, 25]] = None,
        description: Optional[str] = None,
        host: Optional[discord.Member] = None,
        color: Optional[str] = None,
        image_url: Optional[str] = None,
        thumbnail_url: Optional[str] = None,
        claim_time: Optional[str] = None,
        claim_panel_id: Optional[int] = None,
    ):
        if not self._ensure_mgr(interaction) or not message_id.isdigit():
            await interaction.response.send_message("Invalid permission or message ID.", ephemeral=True)
            return
        mid = int(message_id)
        async with self.get_msg_lock(interaction.guild.id, mid):
            gw = get_gw(self.bot, interaction.guild.id, mid)
            if not gw:
                await interaction.response.send_message("Giveaway not found.", ephemeral=True)
                return

            updates: dict = {}
            if prize is not None:
                if not prize.strip():
                    await interaction.response.send_message("❌ Prize cannot be empty.", ephemeral=True)
                    return
                updates["prize"] = prize.strip()[:200]
            if winners is not None:
                updates["winners_count"] = winners
            if description is not None:
                updates["description"] = description.strip()[:1000]
            if host is not None:
                updates["host_id"] = host.id
            if color is not None:
                cval = parse_hex_color(color)
                if cval is None:
                    await interaction.response.send_message("❌ Invalid hex color (e.g. `#2B2D31`).", ephemeral=True)
                    return
                updates["color_int"] = cval
            if image_url is not None:
                if image_url.strip().lower() in ("", "none", "clear"):
                    updates["image_url"] = None
                else:
                    clean_img = safe_url(image_url)
                    if not clean_img:
                        await interaction.response.send_message("❌ Invalid `image_url`.", ephemeral=True)
                        return
                    updates["image_url"] = clean_img
            if thumbnail_url is not None:
                if thumbnail_url.strip().lower() in ("", "none", "clear"):
                    updates["thumbnail_url"] = None
                else:
                    clean_th = safe_url(thumbnail_url)
                    if not clean_th:
                        await interaction.response.send_message("❌ Invalid `thumbnail_url`.", ephemeral=True)
                        return
                    updates["thumbnail_url"] = clean_th
            if claim_time is not None:
                ok_ct, csec = self._parse_claim_time(claim_time)
                if not ok_ct:
                    await interaction.response.send_message(
                        "❌ Invalid `claim_time` (`5s`–`30d`, or `0`/`off` to clear).",
                        ephemeral=True,
                    )
                    return
                updates["claim_seconds"] = csec
            if claim_panel_id is not None:
                updates["claim_panel_id"] = None if claim_panel_id <= 0 else claim_panel_id
            if duration is not None:
                if gw["ended"]:
                    await interaction.response.send_message(
                        "❌ Cannot change duration on an ended giveaway.",
                        ephemeral=True,
                    )
                    return
                if gw["is_drop"]:
                    await interaction.response.send_message(
                        "❌ Drops don't have a timer (use `/giveaway end` to end early).",
                        ephemeral=True,
                    )
                    return
                raw_d = duration.strip()
                if raw_d.startswith("+"):
                    add_s = parse_duration(raw_d[1:])
                    if not add_s or add_s < 1:
                        await interaction.response.send_message(
                            "❌ Invalid duration extension (e.g. `+30m`).",
                            ephemeral=True,
                        )
                        return
                    updates["ends_at"] = max(time.time(), gw["ends_at"]) + add_s
                else:
                    set_s = parse_duration(raw_d)
                    if not set_s or set_s < 10 or set_s > MAX_DURATION_SEC:
                        await interaction.response.send_message(
                            "❌ Duration must be between `10s` and `100d`.",
                            ephemeral=True,
                        )
                        return
                    updates["ends_at"] = time.time() + set_s

            if not updates:
                await interaction.response.send_message("Pass at least one field to edit.", ephemeral=True)
                return

            set_sql = ", ".join(f"{k}=?" for k in updates)
            conn = self.bot.get_db(interaction.guild.id)
            conn.execute(f"UPDATE giveaways SET {set_sql} WHERE message_id=?", (*updates.values(), mid))
            conn.commit()
            updated = get_gw(self.bot, interaction.guild.id, mid)

        if updated["ended"]:
            await refresh_ended_message(self.bot, interaction.guild, mid)
        else:
            cur = self.bot.get_db(interaction.guild.id).cursor()
            cur.execute("SELECT COUNT(*) FROM giveaway_entries WHERE message_id=?", (mid,))
            cnt = cur.fetchone()[0]
            ch = interaction.guild.get_channel(updated["channel_id"])
            if isinstance(ch, discord.TextChannel):
                try:
                    msg = await ch.fetch_message(mid)
                    await msg.edit(
                        embed=build_giveaway_embed(updated, cnt, get_extra_entries_map(self.bot, interaction.guild.id)),
                        view=build_active_view(interaction.guild.id, cnt, updated["button_emoji"]),
                    )
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass

        await send_gw_log(
            self.bot,
            interaction.guild,
            "✏️ Giveaway Edited",
            f"**ID:** `{mid}`\n**By:** {interaction.user.mention}",
        )
        await interaction.response.send_message(f"✅ Updated giveaway `{mid}`.", ephemeral=True)

    async def gw_end(self, interaction: discord.Interaction, message_id: str):
        if not self._ensure_mgr(interaction) or not message_id.isdigit():
            await interaction.response.send_message("Invalid permission or message ID.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        ok, msg = await end_giveaway(self.bot, interaction.guild, int(message_id))
        await interaction.followup.send(f"{'✅' if ok else '❌'} {msg}", ephemeral=True)

    async def gw_delete(self, interaction: discord.Interaction, message_id: str):
        if not self._ensure_mgr(interaction) or not message_id.isdigit():
            await interaction.response.send_message("Invalid permission or message ID.", ephemeral=True)
            return
        mid = int(message_id)
        async with self.get_msg_lock(interaction.guild.id, mid):
            gw = get_gw(self.bot, interaction.guild.id, mid)
            if not gw:
                await interaction.response.send_message("Giveaway not found.", ephemeral=True)
                return
            ch = interaction.guild.get_channel(gw["channel_id"])
            if isinstance(ch, discord.TextChannel):
                try:
                    msg = await ch.fetch_message(mid)
                    await msg.delete()
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass
            conn = self.bot.get_db(interaction.guild.id)
            conn.execute("DELETE FROM giveaway_entries WHERE message_id=?", (mid,))
            conn.execute("DELETE FROM giveaway_winners WHERE message_id=?", (mid,))
            conn.execute("DELETE FROM giveaways WHERE message_id=?", (mid,))
            conn.commit()
        await send_gw_log(
            self.bot,
            interaction.guild,
            "🗑️ Giveaway Deleted",
            f"**Prize:** {gw['prize']}\n**ID:** `{mid}`",
        )
        await interaction.response.send_message(f"🗑️ Deleted giveaway `{mid}` without picking winners.", ephemeral=True)

    async def gw_reroll(
        self,
        interaction: discord.Interaction,
        message_id: str,
        count: app_commands.Range[int, 1, 25] = 1,
        replace_user: Optional[discord.Member] = None,
    ):
        if not self._ensure_mgr(interaction) or not message_id.isdigit():
            await interaction.response.send_message("Invalid permission or message ID.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        ok, msg, _ = await reroll_giveaway(
            self.bot,
            interaction.guild,
            int(message_id),
            count=count,
            replace_user_id=replace_user.id if replace_user else None,
        )
        await interaction.followup.send(f"{'✅' if ok else '❌'} {msg}", ephemeral=True)

    async def gw_list(self, interaction: discord.Interaction):
        ensure_gw_tables(self.bot, interaction.guild.id)
        cur = self.bot.get_db(interaction.guild.id).cursor()
        cur.execute(
            "SELECT message_id, channel_id, prize, ends_at, is_drop, winners_count "
            "FROM giveaways WHERE ended=0 ORDER BY ends_at ASC"
        )
        rows = cur.fetchall()
        if not rows:
            await interaction.response.send_message("No active giveaways.", ephemeral=True)
            return
        lines = []
        for mid, cid, prize, ea, is_drop, wc in rows:
            timing = f"Drop ({wc} spot(s))" if is_drop else f"Ends <t:{int(ea)}:R>"
            lines.append(f"• **{prize}** in <#{cid}> — {timing} (`{mid}`)")
        await interaction.response.send_message(
            embed=discord.Embed(title="Active Giveaways", description="\n".join(lines[:25]), color=EMBED_COLOR),
            ephemeral=True,
        )

    async def gw_participants(self, interaction: discord.Interaction, message_id: str):
        if not message_id.isdigit():
            await interaction.response.send_message("Enter a valid message ID.", ephemeral=True)
            return
        mid = int(message_id)
        gw = get_gw(self.bot, interaction.guild.id, mid)
        if not gw:
            await interaction.response.send_message("Giveaway not found.", ephemeral=True)
            return
        cur = self.bot.get_db(interaction.guild.id).cursor()
        cur.execute("SELECT user_id FROM giveaway_entries WHERE message_id=? ORDER BY rowid ASC", (mid,))
        uids = [r[0] for r in cur.fetchall()]
        extras = get_extra_entries_map(self.bot, interaction.guild.id)
        stack = _get_bool(self.bot, interaction.guild.id, "gw_stack_extra", True)
        lines = []
        total_t = 0
        for uid in uids:
            m = interaction.guild.get_member(uid)
            w = compute_entry_count(m, extras, stack) if m else 1
            total_t += w
            if len(lines) < 35:
                lines.append(f"• <@{uid}> — **{w}** entr{'y' if w == 1 else 'ies'}")
        embed = discord.Embed(
            title=f"Participants • {gw['prize']}"[:256],
            description="\n".join(lines) or "No participants yet.",
            color=EMBED_COLOR,
        )
        embed.set_footer(text=f"{len(uids)} unique • {total_t} total tickets")
        await interaction.response.send_message(
            embed=embed,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.choices(action=[
        app_commands.Choice(name="add", value="add"),
        app_commands.Choice(name="remove", value="remove"),
        app_commands.Choice(name="list", value="list"),
    ])
    async def gw_extra_entries(
        self,
        interaction: discord.Interaction,
        action: app_commands.Choice[str],
        role: Optional[discord.Role] = None,
        entries: Optional[app_commands.Range[int, 1, MAX_EXTRA_ENTRIES]] = None,
    ):
        if not self._ensure_mgr(interaction):
            await interaction.response.send_message("Giveaway managers or admins only.", ephemeral=True)
            return
        ensure_gw_tables(self.bot, interaction.guild.id)
        conn = self.bot.get_db(interaction.guild.id)
        if action.value == "list":
            cur = conn.cursor()
            cur.execute("SELECT role_id, extra_entries FROM giveaway_extra_entries ORDER BY extra_entries DESC")
            rows = cur.fetchall()
            desc = (
                "\n".join(f"• <@&{rid}>: **+{cnt}** entr{'y' if cnt == 1 else 'ies'}" for rid, cnt in rows)
                or "No bonus-entry roles set."
            )
            await interaction.response.send_message(
                embed=discord.Embed(title="Extra Entries Roles", description=desc, color=EMBED_COLOR),
                ephemeral=True,
            )
            return
        if not role:
            await interaction.response.send_message("Specify a `role`.", ephemeral=True)
            return
        if action.value == "add":
            if role.is_default():
                await interaction.response.send_message("❌ Cannot assign extra entries to `@everyone`.", ephemeral=True)
                return
            amt = entries or 1
            conn.execute(
                "INSERT OR REPLACE INTO giveaway_extra_entries (role_id, extra_entries) VALUES (?, ?)",
                (role.id, amt),
            )
            conn.commit()
            await interaction.response.send_message(
                f"✅ {role.mention} now grants **+{amt}** extra entr{'y' if amt == 1 else 'ies'}.",
                ephemeral=True,
            )
        else:
            cur = conn.execute("DELETE FROM giveaway_extra_entries WHERE role_id=?", (role.id,))
            conn.commit()
            if cur.rowcount == 0:
                await interaction.response.send_message(f"❌ {role.mention} has no extra entries configured.", ephemeral=True)
                return
            await interaction.response.send_message(f"✅ Removed extra entries from {role.mention}.", ephemeral=True)

    async def gw_config(
        self,
        interaction: discord.Interaction,
        log_channel: Optional[discord.TextChannel] = None,
        manager_role: Optional[discord.Role] = None,
        default_color: Optional[str] = None,
        button_emoji: Optional[str] = None,
        stack_extra_entries: Optional[bool] = None,
        dm_winners: Optional[bool] = None,
        dm_host: Optional[bool] = None,
        default_captcha: Optional[bool] = None,
    ):
        if not interaction.user.guild_permissions.manage_guild and interaction.user.id != interaction.guild.owner_id:
            await interaction.response.send_message("Manage Server permission required.", ephemeral=True)
            return
        gid = interaction.guild.id
        if log_channel is not None:
            _set_cfg(self.bot, gid, "gw_log_channel_id", str(log_channel.id))
        if manager_role is not None:
            _set_cfg(self.bot, gid, "gw_manager_role_id", str(manager_role.id))
        if default_color is not None:
            if parse_hex_color(default_color) is None:
                await interaction.response.send_message("❌ Invalid hex color.", ephemeral=True)
                return
            _set_cfg(self.bot, gid, "gw_default_color", "#" + default_color.strip().lstrip("#").upper())
        if button_emoji is not None:
            _set_cfg(self.bot, gid, "gw_button_emoji", safe_emoji(button_emoji))
        if stack_extra_entries is not None:
            _set_cfg(self.bot, gid, "gw_stack_extra", "1" if stack_extra_entries else "0")
        if dm_winners is not None:
            _set_cfg(self.bot, gid, "gw_dm_winners", "1" if dm_winners else "0")
        if dm_host is not None:
            _set_cfg(self.bot, gid, "gw_dm_host", "1" if dm_host else "0")
        if default_captcha is not None:
            _set_cfg(self.bot, gid, "gw_default_captcha", "1" if default_captcha else "0")

        log_cid = _get_int(self.bot, gid, "gw_log_channel_id")
        mgr_rid = _get_int(self.bot, gid, "gw_manager_role_id")
        desc = (
            f"• Log Channel: {f'<#{log_cid}>' if log_cid else 'Not set'}\n"
            f"• Manager Role: {f'<@&{mgr_rid}>' if mgr_rid else 'Not set'} "
            "*(grant access in Server Settings → Integrations if non-admin)*\n"
            f"• Default Color: `{_get_cfg(self.bot, gid, 'gw_default_color', '#2B2D31')}`\n"
            f"• Entry Button Emoji: {_get_cfg(self.bot, gid, 'gw_button_emoji', '🎉')}\n"
            f"• Stack Extra Entries: **{'ON' if _get_bool(self.bot, gid, 'gw_stack_extra', True) else 'OFF'}**\n"
            f"• DM Winners: **{'ON' if _get_bool(self.bot, gid, 'gw_dm_winners', True) else 'OFF'}**\n"
            f"• DM Host: **{'ON' if _get_bool(self.bot, gid, 'gw_dm_host', True) else 'OFF'}**\n"
            f"• Default Entry Captcha: **{'ON' if _get_bool(self.bot, gid, 'gw_default_captcha', False) else 'OFF'}**"
        )
        await interaction.response.send_message(
            embed=discord.Embed(title="Giveaway Settings", description=desc, color=EMBED_COLOR),
            ephemeral=True,
        )

    # ----- /giveaway template callbacks -----
    async def tpl_save(
        self,
        interaction: discord.Interaction,
        name: str,
        prize: str,
        duration: str = "1h",
        winners: app_commands.Range[int, 1, 25] = 1,
        description: str = "",
        drop: bool = False,
        required_role: Optional[discord.Role] = None,
        blacklist_role: Optional[discord.Role] = None,
        bypass_role: Optional[discord.Role] = None,
        winner_role: Optional[discord.Role] = None,
        min_messages_today: app_commands.Range[int, 0, 10000] = 0,
        min_messages_week: app_commands.Range[int, 0, 50000] = 0,
        min_messages_month: app_commands.Range[int, 0, 200000] = 0,
        min_messages_total: app_commands.Range[int, 0, 1000000] = 0,
        min_account_days: app_commands.Range[int, 0, 3650] = 0,
        min_server_days: app_commands.Range[int, 0, 3650] = 0,
        entry_captcha: bool = False,
        secret_code: Optional[str] = None,
        claim_time: Optional[str] = None,
        claim_panel_id: Optional[int] = None,
        color: Optional[str] = None,
        image_url: Optional[str] = None,
        thumbnail_url: Optional[str] = None,
        button_emoji: Optional[str] = None,
    ):
        if not self._ensure_mgr(interaction):
            await interaction.response.send_message("Giveaway managers or admins only.", ephemeral=True)
            return
        clean_name = name.strip()[:40]
        if not clean_name or not prize.strip():
            await interaction.response.send_message("❌ Template `name` and `prize` cannot be empty.", ephemeral=True)
            return
        dur_sec = 0 if drop else (parse_duration(duration) or 0)
        if not drop and (dur_sec < 10 or dur_sec > MAX_DURATION_SEC):
            await interaction.response.send_message("❌ Duration must be between `10s` and `100d`.", ephemeral=True)
            return
        ok_ct, claim_secs = self._parse_claim_time(claim_time)
        if not ok_ct:
            await interaction.response.send_message("❌ `claim_time` must be between `5s` and `30d`.", ephemeral=True)
            return
        role_err = validate_winner_role(winner_role)
        if role_err:
            await interaction.response.send_message(f"❌ {role_err}", ephemeral=True)
            return
        vis_err = validate_visuals(color, image_url, thumbnail_url)
        if vis_err:
            await interaction.response.send_message(f"❌ {vis_err}", ephemeral=True)
            return

        ensure_gw_tables(self.bot, interaction.guild.id)
        conn = self.bot.get_db(interaction.guild.id)
        values = (
            clean_name, prize.strip()[:200], dur_sec, winners, description.strip()[:1000], int(drop),
            min_account_days, min_server_days, min_messages_today, min_messages_week,
            min_messages_month, min_messages_total,
            required_role.id if required_role else None,
            blacklist_role.id if blacklist_role else None,
            bypass_role.id if bypass_role else None,
            winner_role.id if winner_role else None,
            int(entry_captcha),
            (secret_code.strip() if secret_code and secret_code.strip() else None),
            claim_secs,
            (claim_panel_id if claim_panel_id and claim_panel_id > 0 else None),
            parse_hex_color(color), safe_url(image_url), safe_url(thumbnail_url),
            safe_emoji(button_emoji),
        )
        placeholders = ", ".join("?" for _ in TPL_COLS)
        conn.execute(f"INSERT OR REPLACE INTO giveaway_templates ({', '.join(TPL_COLS)}) VALUES ({placeholders})", values)
        conn.commit()
        await interaction.response.send_message(f"✅ Saved template **`{clean_name}`**.", ephemeral=True)

    async def tpl_list(self, interaction: discord.Interaction):
        ensure_gw_tables(self.bot, interaction.guild.id)
        cur = self.bot.get_db(interaction.guild.id).cursor()
        cur.execute("SELECT name, prize, duration_seconds, winners_count, is_drop FROM giveaway_templates ORDER BY name ASC")
        rows = cur.fetchall()
        if not rows:
            await interaction.response.send_message("No saved templates yet.", ephemeral=True)
            return
        lines = [
            f"• **`{n}`** — {p} ({wc}w • {'Drop' if dr else fmt_duration(ds)})"
            for n, p, ds, wc, dr in rows[:25]
        ]
        await interaction.response.send_message(
            embed=discord.Embed(title="Giveaway Templates", description="\n".join(lines), color=EMBED_COLOR),
            ephemeral=True,
        )

    async def tpl_view(self, interaction: discord.Interaction, name: str):
        tpl = get_template(self.bot, interaction.guild.id, name)
        if not tpl:
            await interaction.response.send_message("Template not found.", ephemeral=True)
            return
        tpl["host_id"] = interaction.user.id
        tpl["ends_at"] = 0
        tpl["ended"] = 0
        extras = get_extra_entries_map(self.bot, interaction.guild.id)
        await interaction.response.send_message(embed=build_giveaway_embed(tpl, 0, extras, preview=True), ephemeral=True)

    async def tpl_delete(self, interaction: discord.Interaction, name: str):
        if not self._ensure_mgr(interaction):
            await interaction.response.send_message("Giveaway managers or admins only.", ephemeral=True)
            return
        ensure_gw_tables(self.bot, interaction.guild.id)
        conn = self.bot.get_db(interaction.guild.id)
        cur = conn.execute("DELETE FROM giveaway_templates WHERE LOWER(name)=LOWER(?)", (name.strip(),))
        conn.commit()
        if cur.rowcount == 0:
            await interaction.response.send_message(f"❌ Template `{name.strip()}` not found.", ephemeral=True)
            return
        await interaction.response.send_message(f"✅ Deleted template `{name.strip()}`.", ephemeral=True)

    async def tpl_use(
        self,
        interaction: discord.Interaction,
        name: str,
        channel: Optional[discord.TextChannel] = None,
        preview: bool = True,
    ):
        if not self._ensure_mgr(interaction):
            await interaction.response.send_message("Giveaway managers or admins only.", ephemeral=True)
            return
        tpl = get_template(self.bot, interaction.guild.id, name)
        if not tpl:
            await interaction.response.send_message("Template not found.", ephemeral=True)
            return
        target = channel or interaction.channel
        if not isinstance(target, discord.TextChannel):
            await interaction.response.send_message("Select a text channel.", ephemeral=True)
            return
        spec = dict(tpl)
        spec["channel_id"] = target.id
        spec["host_id"] = interaction.user.id
        if preview:
            extras = get_extra_entries_map(self.bot, interaction.guild.id)
            await interaction.response.send_message(
                content=f"Preview for {target.mention} (from template `{tpl['name']}`):",
                embed=build_giveaway_embed(spec, 0, extras, preview=True),
                view=GiveawayPreviewView(self.bot, interaction.user.id, spec),
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        ok, msg, _ = await publish_giveaway(self.bot, interaction.guild, spec)
        await interaction.followup.send(msg if ok else f"❌ {msg}", ephemeral=True)

    # ----- /giveaway schedule callbacks -----
    async def sch_create(
        self,
        interaction: discord.Interaction,
        template_name: str,
        channel: discord.TextChannel,
        start_in: str,
        repeat_every: Optional[str] = None,
        max_runs: Optional[app_commands.Range[int, 1, 1000]] = None,
    ):
        if not self._ensure_mgr(interaction):
            await interaction.response.send_message("Giveaway managers or admins only.", ephemeral=True)
            return
        if not get_template(self.bot, interaction.guild.id, template_name):
            await interaction.response.send_message(
                "Template not found. Save one with `/giveaway template save` first.",
                ephemeral=True,
            )
            return
        delay = parse_duration(start_in)
        if not delay or delay < 10 or delay > MAX_SCHEDULE_AHEAD_SEC:
            await interaction.response.send_message("❌ `start_in` must be between `10s` and `100d`.", ephemeral=True)
            return
        rep_sec = 0
        if repeat_every:
            rep_parsed = parse_duration(repeat_every)
            if not rep_parsed or rep_parsed < MIN_REPEAT_SEC or rep_parsed > MAX_SCHEDULE_AHEAD_SEC:
                await interaction.response.send_message(
                    "❌ `repeat_every` must be between `5m` and `100d`.",
                    ephemeral=True,
                )
                return
            rep_sec = rep_parsed

        run_at = time.time() + delay
        conn = self.bot.get_db(interaction.guild.id)
        cur = conn.execute(
            "INSERT INTO giveaway_schedules (template_name, channel_id, host_id, next_run_at, repeat_seconds, remaining_runs) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (template_name.strip(), channel.id, interaction.user.id, run_at, rep_sec, max_runs if rep_sec else 1),
        )
        sid = cur.lastrowid
        conn.commit()
        rep_note = f" • repeats every `{fmt_duration(rep_sec)}`" if rep_sec else " • one-time"
        await interaction.response.send_message(
            f"✅ Scheduled **`#{sid}`** (`{template_name.strip()}`) in {channel.mention} starting <t:{int(run_at)}:R>{rep_note}.",
            ephemeral=True,
        )

    async def sch_list(self, interaction: discord.Interaction):
        ensure_gw_tables(self.bot, interaction.guild.id)
        cur = self.bot.get_db(interaction.guild.id).cursor()
        cur.execute(
            "SELECT id, template_name, channel_id, next_run_at, repeat_seconds, remaining_runs "
            "FROM giveaway_schedules ORDER BY next_run_at ASC"
        )
        rows = cur.fetchall()
        if not rows:
            await interaction.response.send_message("No scheduled giveaways.", ephemeral=True)
            return
        lines = []
        for sid, tn, cid, nra, rs, rem in rows:
            extra = f" • every `{fmt_duration(rs)}` ({'∞' if rem is None else rem} left)" if rs else ""
            lines.append(f"`#{sid}` **`{tn}`** in <#{cid}> — <t:{int(nra)}:R>{extra}")
        await interaction.response.send_message(
            embed=discord.Embed(title="Scheduled Giveaways", description="\n".join(lines), color=EMBED_COLOR),
            ephemeral=True,
        )

    async def sch_delete(self, interaction: discord.Interaction, schedule_id: int):
        if not self._ensure_mgr(interaction):
            await interaction.response.send_message("Giveaway managers or admins only.", ephemeral=True)
            return
        ensure_gw_tables(self.bot, interaction.guild.id)
        conn = self.bot.get_db(interaction.guild.id)
        cur = conn.execute("DELETE FROM giveaway_schedules WHERE id=?", (schedule_id,))
        conn.commit()
        if cur.rowcount == 0:
            await interaction.response.send_message(f"❌ Schedule `#{schedule_id}` not found.", ephemeral=True)
            return
        await interaction.response.send_message(f"🗑️ Deleted schedule `#{schedule_id}`.", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(GiveawaysCog(bot))
