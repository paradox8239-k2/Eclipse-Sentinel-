import asyncio
from collections import defaultdict, deque
from datetime import timedelta
import json
import os
import random
import re
import sqlite3
import string
import time
import traceback
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks


# ================= ENV LOADER (FOR LOCAL VS CODE TESTING) =================
def load_local_env(path: str = ".env") -> None:
    """Loads KEY=VALUE lines from .env only if not already set in os.environ."""
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                    value = value[1:-1]
                if key:
                    os.environ.setdefault(key, value)
    except OSError:
        pass


load_local_env()

# ================= CONFIGURATION =================
# Store your token in Wispbyte / Bot-Hosting's Environment tab as DISCORD_TOKEN
# (or inside a git-ignored .env file for local VS Code tests).
# Never hardcode your token in this file.
BOT_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError(
        "DISCORD_TOKEN is not set. Add it in your host's Environment tab "
        "or in a local .env file (excluded by .gitignore)."
    )

# Developer / Bot Owner Discord User IDs (full owner-level override everywhere)
BOT_OWNER_IDS: set[int] = {
    1245270975407194175,
}

DATA_DIR = "data"
DEFAULT_PREFIX = "pr!"
MAX_BACKUPS_PER_GUILD = 5
MAX_WINDOW_KEYS = 5000
EMBED_COLOR = discord.Color(0x2B2D31)

COGS = (
    "cogs.tickets",
    "cogs.applications",
    "cogs.giveaways",
    "cogs.welcomer",
    "cogs.autoresponder",
    "cogs.repeater",
)
# =================================================

DANGEROUS_PERM_NAMES = (
    "administrator",
    "manage_guild",
    "manage_roles",
    "manage_channels",
    "manage_webhooks",
    "ban_members",
    "kick_members",
    "mention_everyone",
    "moderate_members",
    "manage_messages",
    "manage_nicknames",
    "manage_threads",
)


def compute_dangerous_mask() -> int:
    mask = 0
    for name in DANGEROUS_PERM_NAMES:
        if hasattr(discord.Permissions, name):
            mask |= discord.Permissions(**{name: True}).value
    return mask


DANGEROUS_MASK = compute_dangerous_mask()

LINK_RE = re.compile(r"(https?://\S+|discord\.gg/\S+|discord\.com/invite/\S+)", re.IGNORECASE)
GIF_RE = re.compile(r"(tenor\.com|giphy\.com|\.gif(\?|$))", re.IGNORECASE)

DEFAULT_AUTOMOD_RULES = {
    "spam": True,
    "links": True,
    "gifs": False,
    "swears": False,
    "pings": True,
}

# Antinuke thresholds: action_key -> (limit, window_seconds)
ANTINUKE_LIMITS: dict[str, tuple[int, int]] = {
    "channel_delete": (3, 15),
    "channel_create": (3, 15),
    "channel_update": (3, 15),
    "category_delete": (3, 15),
    "category_create": (3, 15),
    "category_update": (3, 15),
    "role_delete": (3, 15),
    "role_create": (3, 15),
    "role_perms": (3, 20),
    "webhook_create": (3, 15),
    "kick": (3, 15),
    "ban": (3, 15),
    "large_ping": (3, 15),
}


# ================= BOT CLASS & PER-SERVER DB ISOLATION =================
class SecurityBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.members = True
        intents.message_content = True
        intents.moderation = True  # Required for on_audit_log_entry_create
        super().__init__(
            command_prefix=dynamic_prefix,
            intents=intents,
            help_command=None,
        )
        self.start_time = time.time()
        self.guild_dbs: dict[int, sqlite3.Connection] = {}
        self.prefixes: dict[int, str] = {}
        self.action_windows: dict[tuple[int, int, str], deque[float]] = defaultdict(deque)
        self.spam_windows: dict[tuple[int, int], deque[float]] = defaultdict(deque)
        self.punishing_users: set[tuple[int, int]] = set()
        self.restore_locks: dict[int, asyncio.Lock] = {}
        self.rto_running: set[int] = set()

    def get_db(self, guild_id: int) -> sqlite3.Connection:
        conn = self.guild_dbs.get(guild_id)
        if conn is not None:
            return conn
        os.makedirs(DATA_DIR, exist_ok=True)
        path = os.path.join(DATA_DIR, f"guild_{guild_id}.db")
        conn = sqlite3.connect(path)
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS config (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS extra_owners (
                user_id INTEGER PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS whitelist (
                scope TEXT NOT NULL,
                target_type TEXT NOT NULL,
                target_id INTEGER NOT NULL,
                PRIMARY KEY (scope, target_type, target_id)
            );
            CREATE TABLE IF NOT EXISTS warnings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                moderator_id INTEGER NOT NULL,
                reason TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS quarantined (
                user_id INTEGER PRIMARY KEY,
                saved_roles TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS stripped (
                user_id INTEGER PRIMARY KEY,
                saved_roles TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS buster_backup (
                role_id INTEGER PRIMARY KEY,
                permissions_value INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS backups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                payload TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS forced_nicks (
                user_id INTEGER PRIMARY KEY,
                nickname TEXT NOT NULL
            );
        """)
        conn.commit()
        self.guild_dbs[guild_id] = conn
        return conn

    def close_db(self, guild_id: int) -> None:
        self.prefixes.pop(guild_id, None)
        conn = self.guild_dbs.pop(guild_id, None)
        if conn is not None:
            conn.close()

    def get_restore_lock(self, guild_id: int) -> asyncio.Lock:
        lock = self.restore_locks.get(guild_id)
        if lock is None:
            lock = asyncio.Lock()
            self.restore_locks[guild_id] = lock
        return lock

    async def setup_hook(self):
        self.add_view(VerifyView())

        loaded: list[str] = []
        failed: list[str] = []
        for ext in COGS:
            try:
                await self.load_extension(ext)
                loaded.append(ext)
            except Exception as exc:
                failed.append(ext)
                print(f"[ERROR] Failed to load {ext}: {exc}")
                traceback.print_exc()

        synced = await self.tree.sync()
        status = f"Loaded {len(loaded)}/{len(COGS)} cog(s) and synced {len(synced)} global slash command(s)."
        if failed:
            status += f" Failed cogs: {', '.join(failed)}"
        print(status)

    async def close(self):
        if daily_backup_loop.is_running():
            daily_backup_loop.cancel()
        self.action_windows.clear()
        self.spam_windows.clear()
        self.punishing_users.clear()
        self.rto_running.clear()
        for gid in list(self.guild_dbs.keys()):
            self.close_db(gid)
        await super().close()


def dynamic_prefix(bot_instance: SecurityBot, message: discord.Message):
    if not message.guild:
        return commands.when_mentioned_or(DEFAULT_PREFIX)(bot_instance, message)
    gid = message.guild.id
    prefix = bot_instance.prefixes.get(gid)
    if prefix is None:
        prefix = get_cfg(gid, "prefix", DEFAULT_PREFIX)
        bot_instance.prefixes[gid] = prefix
    return commands.when_mentioned_or(prefix)(bot_instance, message)


bot = SecurityBot()


# ================= DB & PERMISSION HELPERS =================
def get_cfg(guild_id: int, key: str, default: str = "") -> str:
    cur = bot.get_db(guild_id).cursor()
    cur.execute("SELECT value FROM config WHERE key = ?", (key,))
    row = cur.fetchone()
    return row[0] if row else default


def set_cfg(guild_id: int, key: str, value: str) -> None:
    str_val = str(value)
    conn = bot.get_db(guild_id)
    conn.execute(
        "INSERT INTO config (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str_val),
    )
    conn.commit()
    if key == "prefix":
        bot.prefixes[guild_id] = str_val


def del_cfg(guild_id: int, key: str) -> None:
    conn = bot.get_db(guild_id)
    conn.execute("DELETE FROM config WHERE key = ?", (key,))
    conn.commit()
    if key == "prefix":
        bot.prefixes.pop(guild_id, None)


def get_bool(guild_id: int, key: str, default: bool = False) -> bool:
    raw = get_cfg(guild_id, key, "1" if default else "0")
    return raw == "1"


def get_int(guild_id: int, key: str) -> Optional[int]:
    raw = get_cfg(guild_id, key, "")
    return int(raw) if raw.isdigit() else None


def get_automod_rules(guild_id: int) -> dict[str, bool]:
    raw = get_cfg(guild_id, "automod_rules", "")
    rules = dict(DEFAULT_AUTOMOD_RULES)
    if raw:
        try:
            loaded = json.loads(raw)
            for k in rules:
                if k in loaded:
                    rules[k] = bool(loaded[k])
        except json.JSONDecodeError:
            pass
    return rules


def set_automod_rules(guild_id: int, rules: dict[str, bool]) -> None:
    set_cfg(guild_id, "automod_rules", json.dumps(rules))


def get_bad_words(guild_id: int) -> list[str]:
    raw = get_cfg(guild_id, "bad_words", "")
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return [str(w).lower() for w in data if str(w).strip()]
    except json.JSONDecodeError:
        return []


def prune_windows(store: dict, max_age: float, now: float) -> None:
    if len(store) <= MAX_WINDOW_KEYS:
        return
    stale = [k for k, dq in store.items() if not dq or (now - dq[-1]) > max_age]
    for k in stale:
        store.pop(k, None)


def is_bot_owner(user_id: int) -> bool:
    return user_id in BOT_OWNER_IDS


def is_guild_owner(guild: discord.Guild, user_id: int) -> bool:
    return user_id == guild.owner_id or is_bot_owner(user_id)


def is_extra_owner(guild_id: int, user_id: int) -> bool:
    if is_bot_owner(user_id):
        return True
    cur = bot.get_db(guild_id).cursor()
    cur.execute("SELECT 1 FROM extra_owners WHERE user_id = ?", (user_id,))
    return cur.fetchone() is not None


def is_owner_or_extra(guild: discord.Guild, user_id: int) -> bool:
    return is_guild_owner(guild, user_id) or is_extra_owner(guild.id, user_id)


def is_whitelisted(
    guild: discord.Guild,
    user_id: int,
    scope: str,
    member: Optional[discord.Member] = None,
    channel_id: Optional[int] = None,
) -> bool:
    if is_bot_owner(user_id):
        return True
    cur = bot.get_db(guild.id).cursor()
    cur.execute(
        "SELECT 1 FROM whitelist WHERE scope = ? AND target_type = 'user' AND target_id = ?",
        (scope, user_id),
    )
    if cur.fetchone():
        return True

    if channel_id is not None:
        cur.execute(
            "SELECT 1 FROM whitelist WHERE scope = ? AND target_type = 'channel' AND target_id = ?",
            (scope, channel_id),
        )
        if cur.fetchone():
            return True

    resolved = member or guild.get_member(user_id)
    if resolved is not None and resolved.roles:
        role_ids = [r.id for r in resolved.roles if r is not None]
        if role_ids:
            placeholders = ",".join("?" for _ in role_ids)
            cur.execute(
                f"SELECT 1 FROM whitelist WHERE scope = ? AND target_type = 'role' AND target_id IN ({placeholders})",
                (scope, *role_ids),
            )
            if cur.fetchone():
                return True
    return False


def count_whitelist(guild_id: int, scope: str, target_type: str) -> int:
    cur = bot.get_db(guild_id).cursor()
    cur.execute(
        "SELECT COUNT(*) FROM whitelist WHERE scope = ? AND target_type = ?",
        (scope, target_type),
    )
    return cur.fetchone()[0]


def make_embed(
    title: str,
    description: str = "",
    color: discord.Color = EMBED_COLOR,
) -> discord.Embed:
    return discord.Embed(
        title=title,
        description=description,
        color=color,
        timestamp=discord.utils.utcnow(),
    )


async def send_log(guild: discord.Guild, title: str, description: str) -> None:
    log_cid = get_int(guild.id, "log_channel_id")
    if not log_cid:
        return
    channel = guild.get_channel(log_cid)
    if not isinstance(channel, discord.TextChannel):
        return
    try:
        await channel.send(embed=make_embed(title, description))
    except (discord.Forbidden, discord.HTTPException):
        pass


def check_quarantine_hierarchy(guild: discord.Guild) -> tuple[bool, float, float, str]:
    me = guild.me
    if me is None:
        return False, 0.0, 100.0, "Bot member is not loaded yet."

    bot_top = me.top_role
    if bot_top is None:
        return False, 0.0, 100.0, "Bot role cache isn't ready yet. Wait a few seconds and try again."

    bot_pos = bot_top.position
    other_roles = [r for r in guild.roles if r is not None and not r.is_default() and r.id != bot_top.id]
    below = sum(1 for r in other_roles if r.position < bot_pos)
    role_pct = (below / len(other_roles) * 100.0) if other_roles else 100.0

    humans = [m for m in guild.members if m is not None and not m.bot]
    above = sum(
        1 for m in humans
        if m.top_role is not None and m.top_role.position > bot_pos
    )
    member_pct = (above / len(humans) * 100.0) if humans else 0.0

    ok = role_pct > 80.0 and member_pct <= 5.0
    detail = (
        f"Roles below bot: **{role_pct:.1f}%** (need > 80%)\n"
        f"Members above bot: **{member_pct:.1f}%** (need ≤ 5%)"
    )
    return ok, role_pct, member_pct, detail


def can_moderate_target(
    guild: discord.Guild,
    actor: discord.Member,
    target: discord.Member,
) -> Optional[str]:
    if target.id == guild.owner_id:
        return "Cannot moderate the server owner."
    if is_bot_owner(target.id):
        return "Cannot moderate a bot owner."
    me = guild.me
    if me is None or me.top_role is None:
        return "Bot member/role cache is not loaded yet."
    if target.id == me.id:
        return "Cannot moderate myself."
    if (
        not is_guild_owner(guild, actor.id)
        and actor.top_role is not None
        and target.top_role is not None
        and target.top_role >= actor.top_role
    ):
        return "Your highest role must be above the target member."
    if target.top_role is not None and target.top_role >= me.top_role:
        return "My highest role must be above the target member."
    return None


def validate_assignable_role(guild: discord.Guild, role: discord.Role) -> Optional[str]:
    if role.is_default() or role.managed:
        return "Cannot assign or remove `@everyone` or managed integration roles."
    me = guild.me
    if me is None or me.top_role is None or role >= me.top_role:
        return "My highest role must be above that role."
    return None


# ================= BACKUP & RESTORE =================
def build_backup_payload(guild: discord.Guild) -> str:
    roles_data = []
    for role in sorted((r for r in guild.roles if r is not None), key=lambda r: r.position):
        if role.is_default() or role.managed:
            continue
        roles_data.append({
            "id": role.id,
            "name": role.name,
            "color": role.colour.value,
            "hoist": role.hoist,
            "mentionable": role.mentionable,
            "permissions": role.permissions.value,
            "position": role.position,
        })

    def serialize_overwrites(ch: discord.abc.GuildChannel) -> list[dict]:
        out = []
        for target, ow in ch.overwrites.items():
            allow, deny = ow.pair()
            if isinstance(target, discord.Role):
                out.append({
                    "kind": "role",
                    "id": target.id,
                    "name": target.name,
                    "is_default": target.is_default(),
                    "allow": allow.value,
                    "deny": deny.value,
                })
            elif isinstance(target, discord.Member):
                out.append({
                    "kind": "member",
                    "id": target.id,
                    "allow": allow.value,
                    "deny": deny.value,
                })
        return out

    categories_data = []
    for cat in sorted(guild.categories, key=lambda c: c.position):
        categories_data.append({
            "id": cat.id,
            "name": cat.name,
            "position": cat.position,
            "overwrites": serialize_overwrites(cat),
        })

    channels_data = []
    for ch in sorted(guild.channels, key=lambda c: c.position):
        if isinstance(ch, discord.CategoryChannel):
            continue
        if isinstance(ch, discord.TextChannel):
            ctype = "text"
            topic = ch.topic
        elif isinstance(ch, discord.VoiceChannel):
            ctype = "voice"
            topic = None
        else:
            continue
        channels_data.append({
            "id": ch.id,
            "name": ch.name,
            "type": ctype,
            "category_name": ch.category.name if ch.category else None,
            "position": ch.position,
            "topic": topic,
            "overwrites": serialize_overwrites(ch),
        })

    return json.dumps({
        "name": guild.name,
        "roles": roles_data,
        "categories": categories_data,
        "channels": channels_data,
    })


def save_backup(guild: discord.Guild) -> int:
    conn = bot.get_db(guild.id)
    now = discord.utils.utcnow().isoformat()
    payload = build_backup_payload(guild)
    cur = conn.execute(
        "INSERT INTO backups (created_at, payload) VALUES (?, ?)",
        (now, payload),
    )
    backup_id = cur.lastrowid
    conn.execute(
        "DELETE FROM backups WHERE id NOT IN ("
        "  SELECT id FROM backups ORDER BY id DESC LIMIT ?"
        ")",
        (MAX_BACKUPS_PER_GUILD,),
    )
    conn.commit()
    return backup_id


async def restore_from_backup(
    guild: discord.Guild,
    backup_id: Optional[int] = None,
) -> tuple[bool, str]:
    lock = bot.get_restore_lock(guild.id)
    if lock.locked():
        return False, "A restore is already running in this server."

    async with lock:
        cur = bot.get_db(guild.id).cursor()
        if backup_id is not None:
            cur.execute("SELECT id, payload FROM backups WHERE id = ?", (backup_id,))
        else:
            cur.execute("SELECT id, payload FROM backups ORDER BY id DESC LIMIT 1")
        row = cur.fetchone()
        if not row:
            return False, "No backup found for this server."

        used_id, raw_payload = row
        data = json.loads(raw_payload)

        def map_overwrites(raw_ows: list[dict], role_map: dict[int, discord.Role]) -> dict:
            overwrites = {}
            for item in raw_ows:
                allow = discord.Permissions(item["allow"])
                deny = discord.Permissions(item["deny"])
                ow = discord.PermissionOverwrite.from_pair(allow, deny)
                if item["kind"] == "role":
                    if item.get("is_default"):
                        overwrites[guild.default_role] = ow
                    else:
                        role = role_map.get(item["id"]) or guild.get_role(item["id"])
                        if role is None:
                            role = discord.utils.get(guild.roles, name=item.get("name"))
                        if role is not None:
                            overwrites[role] = ow
                elif item["kind"] == "member":
                    member = guild.get_member(item["id"])
                    if member is not None:
                        overwrites[member] = ow
            return overwrites

        roles_created = 0
        cats_created = 0
        chans_created = 0
        role_map: dict[int, discord.Role] = {}

        for rdata in data.get("roles", []):
            existing = guild.get_role(rdata["id"]) or discord.utils.get(guild.roles, name=rdata["name"])
            if existing is not None:
                role_map[rdata["id"]] = existing
                continue
            try:
                perms = discord.Permissions(rdata["permissions"])
                if guild.me is not None:
                    perms = discord.Permissions(perms.value & guild.me.guild_permissions.value)
                new_role = await guild.create_role(
                    name=rdata["name"],
                    permissions=perms,
                    colour=discord.Colour(rdata["color"]),
                    hoist=rdata["hoist"],
                    mentionable=rdata["mentionable"],
                    reason=f"Eclipse Sentinel restore from backup #{used_id}",
                )
                role_map[rdata["id"]] = new_role
                roles_created += 1
                await asyncio.sleep(0.5)
            except (discord.Forbidden, discord.HTTPException):
                continue

        cat_map: dict[str, discord.CategoryChannel] = {c.name: c for c in guild.categories}
        for cdata in data.get("categories", []):
            existing = guild.get_channel(cdata["id"]) or cat_map.get(cdata["name"])
            if isinstance(existing, discord.CategoryChannel):
                cat_map[cdata["name"]] = existing
                continue
            try:
                ows = map_overwrites(cdata.get("overwrites", []), role_map)
                new_cat = await guild.create_category(
                    name=cdata["name"],
                    overwrites=ows,
                    reason=f"Eclipse Sentinel restore from backup #{used_id}",
                )
                cat_map[cdata["name"]] = new_cat
                cats_created += 1
                await asyncio.sleep(0.5)
            except (discord.Forbidden, discord.HTTPException):
                continue

        for chdata in data.get("channels", []):
            existing = guild.get_channel(chdata["id"])
            if existing is not None:
                continue
            cat = cat_map.get(chdata["category_name"]) if chdata.get("category_name") else None
            if chdata["type"] == "text":
                match = discord.utils.get(guild.text_channels, name=chdata["name"], category=cat)
                if match is not None:
                    continue
                try:
                    ows = map_overwrites(chdata.get("overwrites", []), role_map)
                    await guild.create_text_channel(
                        name=chdata["name"],
                        category=cat,
                        topic=chdata.get("topic"),
                        overwrites=ows,
                        reason=f"Eclipse Sentinel restore from backup #{used_id}",
                    )
                    chans_created += 1
                    await asyncio.sleep(0.5)
                except (discord.Forbidden, discord.HTTPException):
                    continue
            elif chdata["type"] == "voice":
                match = discord.utils.get(guild.voice_channels, name=chdata["name"], category=cat)
                if match is not None:
                    continue
                try:
                    ows = map_overwrites(chdata.get("overwrites", []), role_map)
                    await guild.create_voice_channel(
                        name=chdata["name"],
                        category=cat,
                        overwrites=ows,
                        reason=f"Eclipse Sentinel restore from backup #{used_id}",
                    )
                    chans_created += 1
                    await asyncio.sleep(0.5)
                except (discord.Forbidden, discord.HTTPException):
                    continue

        return (
            True,
            f"Restored from backup **#{used_id}**.\n"
            f"• Roles recreated: **{roles_created}**\n"
            f"• Categories recreated: **{cats_created}**\n"
            f"• Channels recreated: **{chans_created}**",
        )


@tasks.loop(hours=24)
async def daily_backup_loop():
    if daily_backup_loop.current_loop == 0:
        return
    for guild in bot.guilds:
        if get_bool(guild.id, "antinuke_enabled"):
            try:
                save_backup(guild)
            except Exception as exc:
                print(f"[{guild.id}] Daily backup error: {exc}")


@daily_backup_loop.before_loop
async def before_daily_backup():
    await bot.wait_until_ready()


# ================= ANTINUKE ENGINE =================
async def trigger_antinuke(guild: discord.Guild, actor_id: int, action_key: str) -> None:
    if not get_bool(guild.id, "antinuke_enabled"):
        return
    if is_guild_owner(guild, actor_id) or (bot.user and actor_id == bot.user.id):
        return
    if is_extra_owner(guild.id, actor_id):
        return
    if is_whitelisted(guild, actor_id, "antinuke"):
        return

    limit, window = ANTINUKE_LIMITS[action_key]
    now = time.monotonic()
    prune_windows(bot.action_windows, 30.0, now)

    key = (guild.id, actor_id, action_key)
    dq = bot.action_windows[key]
    dq.append(now)
    while dq and (now - dq[0]) > window:
        dq.popleft()

    if len(dq) < limit:
        return
    dq.clear()

    lock_key = (guild.id, actor_id)
    if lock_key in bot.punishing_users:
        return
    bot.punishing_users.add(lock_key)

    try:
        reason = f"Antinuke: {action_key} exceeded ({limit} in {window}s)"
        banned = False
        try:
            await guild.ban(discord.Object(id=actor_id), reason=reason)
            banned = True
        except (discord.Forbidden, discord.HTTPException):
            banned = False

        status = "Banned" if banned else "Could not ban (check bot role hierarchy)"
        await send_log(
            guild,
            "🚨 Antinuke Triggered",
            f"**Actor:** <@{actor_id}> (`{actor_id}`)\n"
            f"**Trigger:** `{action_key}` ({limit} actions in {window}s)\n"
            f"**Action:** {status}",
        )

        if action_key in ("channel_delete", "category_delete", "role_delete"):
            ok, msg = await restore_from_backup(guild)
            if ok:
                await send_log(guild, "🛠️ Auto-Restore Finished", msg)
    finally:
        await asyncio.sleep(5.0)
        bot.punishing_users.discard(lock_key)


@bot.event
async def on_audit_log_entry_create(entry: discord.AuditLogEntry):
    guild = entry.guild
    actor_id = entry.user_id
    if not guild or not actor_id:
        return
    if not get_bool(guild.id, "antinuke_enabled"):
        return

    is_category = isinstance(entry.target, discord.CategoryChannel)
    if not is_category:
        ch_type = getattr(entry.before, "type", None) or getattr(entry.after, "type", None)
        is_category = ch_type in (discord.ChannelType.category, 4)

    action = entry.action
    action_key: Optional[str] = None

    if action == discord.AuditLogAction.channel_create:
        action_key = "category_create" if is_category else "channel_create"
    elif action == discord.AuditLogAction.channel_delete:
        action_key = "category_delete" if is_category else "channel_delete"
    elif action == discord.AuditLogAction.channel_update:
        action_key = "category_update" if is_category else "channel_update"
    elif action == discord.AuditLogAction.role_create:
        action_key = "role_create"
    elif action == discord.AuditLogAction.role_delete:
        action_key = "role_delete"
    elif action == discord.AuditLogAction.role_update:
        before_perms = getattr(entry.before, "permissions", None)
        after_perms = getattr(entry.after, "permissions", None)
        if before_perms is not None and after_perms is not None and before_perms != after_perms:
            action_key = "role_perms"
    elif action == discord.AuditLogAction.webhook_create:
        action_key = "webhook_create"
    elif action == discord.AuditLogAction.kick:
        action_key = "kick"
    elif action == discord.AuditLogAction.ban:
        action_key = "ban"

    if action_key:
        await trigger_antinuke(guild, actor_id, action_key)


# ================= QUARANTINE HELPERS =================
async def ensure_quarantine_role(guild: discord.Guild, sync_channels: bool = True) -> discord.Role:
    rid = get_int(guild.id, "quarantine_role_id")
    role = guild.get_role(rid) if rid else None
    created = False
    if role is None:
        role = discord.utils.get(guild.roles, name="Quarantined")
    if role is None:
        role = await guild.create_role(name="Quarantined", reason="Quarantine system role")
        created = True
    set_cfg(guild.id, "quarantine_role_id", str(role.id))

    if sync_channels or created:
        for ch in guild.channels:
            try:
                await ch.set_permissions(
                    role,
                    send_messages=False,
                    add_reactions=False,
                    speak=False,
                    reason="Quarantine channel restriction",
                )
            except (discord.Forbidden, discord.HTTPException):
                continue
    return role


async def apply_quarantine(
    guild: discord.Guild,
    member: discord.Member,
    reason: str,
) -> tuple[bool, str]:
    if not get_bool(guild.id, "quarantine_enabled"):
        return False, "Quarantine is not enabled. Owner can run `/quarantine` first."
    if is_guild_owner(guild, member.id) or (bot.user and member.id == bot.user.id):
        return False, "Cannot quarantine the server owner, bot owner, or the bot."
    if is_whitelisted(guild, member.id, "quarantine", member):
        return False, f"{member.mention} is whitelisted from Quarantine."
    me = guild.me
    bot_top = me.top_role if me is not None else None
    if bot_top is not None and member.top_role is not None and member.top_role >= bot_top:
        return False, "My highest role must be above that member."

    conn = bot.get_db(guild.id)
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM quarantined WHERE user_id = ?", (member.id,))
    if cur.fetchone():
        return False, f"{member.mention} is already quarantined."

    q_role = await ensure_quarantine_role(guild, sync_channels=False)
    removable = [
        r for r in member.roles
        if r is not None and not r.is_default() and not r.managed and r.id != q_role.id
        and (bot_top is None or r < bot_top)
    ]
    conn.execute(
        "INSERT INTO quarantined (user_id, saved_roles) VALUES (?, ?)",
        (member.id, json.dumps([r.id for r in removable])),
    )
    conn.commit()

    removed_ok = False
    try:
        if removable:
            await member.remove_roles(*removable, reason=reason)
            removed_ok = True
        await member.add_roles(q_role, reason=reason)
    except (discord.Forbidden, discord.HTTPException) as exc:
        if removed_ok:
            try:
                await member.add_roles(*removable, reason="Quarantine rollback")
            except (discord.Forbidden, discord.HTTPException):
                pass
        conn.execute("DELETE FROM quarantined WHERE user_id = ?", (member.id,))
        conn.commit()
        return False, f"Failed to apply quarantine: {exc}"

    await send_log(
        guild,
        "🔒 Member Quarantined",
        f"**Member:** {member.mention} (`{member.id}`)\n**Reason:** {reason}",
    )
    return True, f"Quarantined {member.mention}."


async def release_quarantine(
    guild: discord.Guild,
    member: discord.Member,
    reason: str,
) -> tuple[bool, str]:
    conn = bot.get_db(guild.id)
    cur = conn.cursor()
    cur.execute("SELECT saved_roles FROM quarantined WHERE user_id = ?", (member.id,))
    row = cur.fetchone()
    rid = get_int(guild.id, "quarantine_role_id")
    q_role = guild.get_role(rid) if rid else discord.utils.get(guild.roles, name="Quarantined")
    has_q_role = bool(q_role and q_role in member.roles)

    if not row and not has_q_role:
        return False, f"{member.mention} is not currently quarantined."

    me = guild.me
    bot_top = me.top_role if me is not None else None
    roles_to_add = []
    if row:
        for saved_id in json.loads(row[0]):
            r = guild.get_role(saved_id)
            if r is not None and not r.is_default() and not r.managed and (bot_top is None or r < bot_top):
                roles_to_add.append(r)

    try:
        if has_q_role and q_role is not None:
            await member.remove_roles(q_role, reason=reason)
        if roles_to_add:
            await member.add_roles(*roles_to_add, reason=reason)
    except (discord.Forbidden, discord.HTTPException) as exc:
        return False, f"Failed to release quarantine: {exc}"

    conn.execute("DELETE FROM quarantined WHERE user_id = ?", (member.id,))
    conn.commit()
    await send_log(
        guild,
        "🔓 Member Released from Quarantine",
        f"**Member:** {member.mention} (`{member.id}`)\n**Reason:** {reason}",
    )
    return True, f"Released {member.mention} and restored **{len(roles_to_add)}** role(s)."


# ================= PERSISTENT VERIFICATION UI =================
def generate_captcha(difficulty: str) -> str:
    if difficulty == "easy":
        return "".join(random.choices(string.digits, k=5))
    if difficulty == "hard":
        return "".join(random.choices(string.ascii_letters + string.digits, k=8))
    return "".join(random.choices(string.ascii_uppercase + string.digits, k=6))


async def complete_verification(interaction: discord.Interaction) -> None:
    guild = interaction.guild
    member = interaction.user
    if not guild or not isinstance(member, discord.Member):
        return
    role_id = get_int(guild.id, "verify_role_id")
    role = guild.get_role(role_id) if role_id else None
    if role is None:
        await interaction.response.send_message(
            "Verification role is missing. Ask an admin to run `/verification-fix`.",
            ephemeral=True,
        )
        return
    role_err = validate_assignable_role(guild, role)
    if role_err:
        await interaction.response.send_message(f"❌ {role_err}", ephemeral=True)
        return
    try:
        await member.add_roles(role, reason="Verification completed")
    except (discord.Forbidden, discord.HTTPException):
        await interaction.response.send_message(
            "Could not assign your verified role. Check my role hierarchy.",
            ephemeral=True,
        )
        return

    count = int(get_cfg(guild.id, "verify_count", "0")) + 1
    set_cfg(guild.id, "verify_count", str(count))
    if get_bool(guild.id, "verify_log_events", False):
        await send_log(guild, "✅ Member Verified", f"{member.mention} (`{member.id}`) completed verification.")
    await interaction.response.send_message(
        f"✅ You are now verified and received {role.mention}.",
        ephemeral=True,
    )


class CaptchaModal(discord.ui.Modal, title="Server Verification"):
    def __init__(self, expected_code: str):
        super().__init__(timeout=180)
        self.expected_code = expected_code
        self.answer = discord.ui.TextInput(
            label=f"Type code: {expected_code}",
            placeholder="Enter the exact code shown above",
            min_length=len(expected_code),
            max_length=len(expected_code),
            required=True,
        )
        self.add_item(self.answer)

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return
        if self.answer.value.strip() == self.expected_code:
            await complete_verification(interaction)
            return

        fails = int(get_cfg(guild.id, "verify_fail_count", "0")) + 1
        set_cfg(guild.id, "verify_fail_count", str(fails))
        action = get_cfg(guild.id, "verify_failure_action", "none")

        if get_bool(guild.id, "verify_log_events", False):
            await send_log(
                guild,
                "⚠️ Verification Failed",
                f"{interaction.user.mention} (`{interaction.user.id}`) entered the wrong captcha code.",
            )

        if action == "kick" and isinstance(interaction.user, discord.Member):
            try:
                await interaction.response.send_message("❌ Wrong code. You are being kicked.", ephemeral=True)
                await interaction.user.kick(reason="Failed verification captcha")
                return
            except (discord.Forbidden, discord.HTTPException):
                pass
        await interaction.response.send_message("❌ Wrong code. Click **Verify** to try again.", ephemeral=True)


class VerifyView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Verify",
        style=discord.ButtonStyle.success,
        emoji="✅",
        custom_id="securitybot_verify_btn",
    )
    async def verify_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = interaction.guild
        if not guild or not isinstance(interaction.user, discord.Member):
            return
        role_id = get_int(guild.id, "verify_role_id")
        if role_id and interaction.user.get_role(role_id):
            await interaction.response.send_message("You are already verified.", ephemeral=True)
            return

        method = get_cfg(guild.id, "verify_method", "button")
        if method == "captcha":
            difficulty = get_cfg(guild.id, "verify_difficulty", "medium")
            await interaction.response.send_modal(CaptchaModal(generate_captcha(difficulty)))
        else:
            await complete_verification(interaction)


# ================= EVENTS & ERROR HANDLERS =================
@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} across {len(bot.guilds)} server(s).")
    if not daily_backup_loop.is_running():
        daily_backup_loop.start()


@bot.event
async def on_guild_remove(guild: discord.Guild):
    bot.close_db(guild.id)
    bot.restore_locks.pop(guild.id, None)
    bot.rto_running.discard(guild.id)
    for store in (bot.action_windows, bot.spam_windows):
        for k in [k for k in store if k[0] == guild.id]:
            store.pop(k, None)
    bot.punishing_users = {k for k in bot.punishing_users if k[0] != guild.id}


@bot.event
async def on_member_update(before: discord.Member, after: discord.Member):
    if before.nick == after.nick:
        return
    guild = after.guild
    cur = bot.get_db(guild.id).cursor()
    cur.execute("SELECT nickname FROM forced_nicks WHERE user_id = ?", (after.id,))
    row = cur.fetchone()
    if not row:
        return

    locked_nick = row[0]
    if after.nick == locked_nick:
        return

    me = guild.me
    if me is None or me.top_role is None:
        return
    if after.top_role is not None and after.top_role >= me.top_role:
        return
    try:
        await after.edit(nick=locked_nick, reason="Forced nickname enforced")
    except (discord.Forbidden, discord.HTTPException):
        pass


@bot.event
async def on_message(message: discord.Message):
    guild = message.guild
    if not guild:
        return

    # 1. TripWire (deletes ALL messages/attachments except the warning banner)
    tw_cid = get_int(guild.id, "tripwire_channel_id")
    if tw_cid and message.channel.id == tw_cid:
        panel_mid = get_int(guild.id, "tripwire_panel_msg_id")
        if panel_mid and message.id == panel_mid:
            return
        try:
            await message.delete()
        except (discord.Forbidden, discord.HTTPException):
            pass

        if message.author.bot or message.webhook_id is not None:
            return
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return
        if is_guild_owner(guild, message.author.id) or is_extra_owner(guild.id, message.author.id):
            return
        if not isinstance(message.author, discord.Member):
            return
        if is_whitelisted(guild, message.author.id, "tripwire", message.author):
            return

        admincheck = get_bool(guild.id, "tripwire_admincheck", False)
        if not admincheck and message.author.guild_permissions.administrator:
            return

        punishment = get_cfg(guild.id, "tripwire_punishment", "softban")
        try:
            await message.author.send(
                f"You triggered the **TripWire** security channel in **{guild.name}** (action: `{punishment}`)."
            )
        except (discord.Forbidden, discord.HTTPException):
            pass

        caught = int(get_cfg(guild.id, "tripwire_caught", "0")) + 1
        set_cfg(guild.id, "tripwire_caught", str(caught))

        acted = False
        try:
            if punishment == "kick":
                await message.author.kick(reason="Triggered TripWire channel")
                acted = True
            else:
                await guild.ban(
                    message.author,
                    delete_message_seconds=86400,
                    reason="Triggered TripWire channel (softban)",
                )
                await guild.unban(message.author, reason="TripWire softban release")
                acted = True
        except (discord.Forbidden, discord.HTTPException):
            acted = False

        if get_bool(guild.id, "tripwire_logs", False):
            status = f"{punishment} executed" if acted else f"{punishment} failed (check role hierarchy)"
            await send_log(
                guild,
                "🕸️ TripWire Triggered",
                f"**Member:** {message.author.mention} (`{message.author.id}`)\n**Action:** {status}",
            )
        return

    if message.author.bot:
        return

    # 2. Antinuke Large Pings (3 in 15s)
    if get_bool(guild.id, "antinuke_enabled"):
        large_role_ping = any(len(r.members) >= 20 for r in message.role_mentions)
        if message.mention_everyone or large_role_ping:
            await trigger_antinuke(guild, message.author.id, "large_ping")

    # 3. Automod (ignores owner, bot owner, extra owners, and automod whitelist)
    if (
        get_bool(guild.id, "automod_enabled")
        and isinstance(message.author, discord.Member)
        and not is_owner_or_extra(guild, message.author.id)
        and not is_whitelisted(guild, message.author.id, "automod", message.author, message.channel.id)
    ):
        rules = get_automod_rules(guild.id)
        violation: Optional[str] = None
        content = message.content or ""

        if rules.get("pings") and (len(message.mentions) + len(message.role_mentions)) >= 5:
            violation = "Mass mention"
        elif rules.get("links") and LINK_RE.search(content):
            violation = "Link / invite blocked"
        elif rules.get("gifs") and (
            GIF_RE.search(content)
            or any(a.filename.lower().endswith(".gif") for a in message.attachments)
        ):
            violation = "GIF blocked"
        elif rules.get("swears"):
            words = get_bad_words(guild.id)
            if words:
                lowered = content.lower()
                if any(re.search(rf"(?<!\w){re.escape(w)}(?!\w)", lowered) for w in words):
                    violation = "Filtered word"

        if not violation and rules.get("spam"):
            now = time.monotonic()
            prune_windows(bot.spam_windows, 10.0, now)
            dq = bot.spam_windows[(guild.id, message.author.id)]
            dq.append(now)
            while dq and (now - dq[0]) > 5.0:
                dq.popleft()
            if len(dq) >= 5:
                dq.clear()
                violation = "Spam detected (5-minute timeout)"
                try:
                    await message.author.timeout(
                        discord.utils.utcnow() + timedelta(minutes=5),
                        reason="Automod: spam",
                    )
                except (discord.Forbidden, discord.HTTPException):
                    pass

        if violation:
            try:
                await message.delete()
            except (discord.Forbidden, discord.HTTPException):
                pass
            try:
                await message.channel.send(
                    f"{message.author.mention} — blocked by Automod (**{violation}**).",
                    delete_after=5,
                )
            except (discord.Forbidden, discord.HTTPException):
                pass
            await send_log(
                guild,
                "🛡️ Automod Action",
                f"**Member:** {message.author.mention} (`{message.author.id}`)\n"
                f"**Channel:** {message.channel.mention}\n"
                f"**Reason:** {violation}",
            )
            return

    await bot.process_commands(message)


@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.MissingPermissions):
        await ctx.send("❌ You don't have permission to use this command.")
        return
    if isinstance(error, commands.BotMissingPermissions):
        await ctx.send(f"❌ I'm missing permissions: {error}")
        return
    if isinstance(error, (commands.MissingRequiredArgument, commands.BadArgument)):
        await ctx.send(f"⚠️ {error}")
        return
    print(f"[Prefix command error] {ctx.command}: {error}")


@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError,
):
    if isinstance(error, app_commands.MissingPermissions):
        msg = "❌ You don't have permission to use this command."
    elif isinstance(error, app_commands.BotMissingPermissions):
        msg = f"❌ I'm missing permissions: {error}"
    else:
        orig = getattr(error, "original", error)
        if isinstance(orig, discord.Forbidden):
            msg = "❌ I don't have permission to do that (check my role position and permissions)."
        else:
            msg = f"⚠️ {orig}"
            print(f"[Slash command error] {interaction.command}: {orig}")

    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except (discord.NotFound, discord.HTTPException):
        pass


# ================= SETUP, INFO, LOGS & PREFIX =================
async def run_quick_setup(guild: discord.Guild, actor_id: int) -> discord.Embed:
    if not is_guild_owner(guild, actor_id):
        return make_embed("Owner Only", "Only the server owner or bot owner can run Quick Setup.")

    lines = []
    if not get_bool(guild.id, "antinuke_enabled"):
        set_cfg(guild.id, "antinuke_enabled", "1")
        bid = save_backup(guild)
        lines.append(f"1. **Antinuke:** Enabled and created initial backup **#{bid}**.")
    else:
        lines.append("1. **Antinuke:** Already enabled.")

    ok, _, _, detail = check_quarantine_hierarchy(guild)
    if ok:
        try:
            await ensure_quarantine_role(guild, sync_channels=True)
            set_cfg(guild.id, "quarantine_enabled", "1")
            lines.append(f"2. **Quarantine:** Enabled.\n{detail}")
            set_cfg(guild.id, "automod_enabled", "1")
            lines.append("3. **Automod:** Enabled.")
        except (discord.Forbidden, discord.HTTPException) as exc:
            lines.append(f"2. **Quarantine:** Failed ({exc}). Grant `Manage Roles` and retry.")
            lines.append("3. **Automod:** Waiting for Quarantine (or enable directly via `/automod`).")
    else:
        lines.append(f"2. **Quarantine:** Skipped (move bot role higher first).\n{detail}")
        lines.append("3. **Automod:** Waiting for Quarantine (or enable directly via `/automod`).")

    log_id = get_int(guild.id, "log_channel_id")
    if log_id:
        lines.append(f"4. **Logs:** Set to <#{log_id}>.")
    else:
        lines.append("4. **Logs:** Run `/logs #channel` to choose a log channel.")

    pfx = get_cfg(guild.id, "prefix", DEFAULT_PREFIX)
    lines.append(f"\n**Next:** Run `/whitelist` (or `{pfx}whitelist`) to exempt trusted admins and bots.")
    return make_embed("Quick Setup Complete", "\n".join(lines))


@bot.tree.command(name="setup", description="Run 4-step Quick Setup (Owner / Bot Owner)")
@app_commands.guild_only()
async def setup_slash(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    embed = await run_quick_setup(interaction.guild, interaction.user.id)
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.command(name="setup")
@commands.guild_only()
async def setup_prefix(ctx: commands.Context):
    embed = await run_quick_setup(ctx.guild, ctx.author.id)
    await ctx.send(embed=embed)


@bot.tree.command(name="help", description="Show available security, moderation, and utility commands")
@app_commands.guild_only()
async def help_slash(interaction: discord.Interaction):
    pfx = get_cfg(interaction.guild.id, "prefix", DEFAULT_PREFIX)
    desc = (
        f"**Prefix:** `{pfx}` (slash commands also supported)\n\n"
        "**Setup & Info:** `/setup`, `/logs`, `/setprefix`, `/manage`, `/whitelist`, `/botstats`, `/serverinfo`, `/userinfo`\n"
        "**Security:** `/antinuke`, `/automod`, `/backup`, `/restore`, `/quarantine`, `/add-quarantine`, `/remove-quarantine`, `/strip`, `/unstrip`, `/buster-call`, `/rewoke-call`, `/buster-clear`\n"
        "**TripWire:** `/tripwire setup|channel|punishment|admincheck|logs|fix|config|disable`\n"
        "**Verification:** `/verification-setup`, `/verification-method`, `/verification-difficulty`, `/verification-failure-action`, `/verification-role`, `/verification-channel`, `/verification-status`, `/verification-stats`, `/verification-logs`, `/verification-fix`, `/verify`, `/unverify`\n"
        "**Moderation:** `/timeout`, `/untimeout`, `/ban`, `/unban`, `/kick`, `/warn add|list|remove|clear`, `/purge`, `/role`, `/lock`, `/unlock`, `/slowmode`, `/nick`, `/forcenick set|remove|list`\n"
        "**Tickets & Apps:** `/panel`, `/ticket`, `/new`, `/force-ticket`, `/request-ticket`, `/statusboard`, `/appform`, `/app`\n"
        "**Utilities:** `/giveaway`, `/messages`, `/welcome`, `/autoresponder`, `/repeat`"
    )
    await interaction.response.send_message(embed=make_embed("Eclipse Sentinel Commands", desc), ephemeral=True)


@bot.command(name="help")
@commands.guild_only()
async def help_prefix(ctx: commands.Context):
    pfx = get_cfg(ctx.guild.id, "prefix", DEFAULT_PREFIX)
    desc = (
        f"**Prefix:** `{pfx}`\n"
        f"`{pfx}setup` • `{pfx}antinuke [disable]` • `{pfx}automod` • `{pfx}logs #channel`\n"
        f"`{pfx}whitelist` • `{pfx}quarantine @user` • `{pfx}quarantine remove @user`\n"
        f"`{pfx}rto all` • `{pfx}setprefix <prefix>` • `{pfx}tripwire disable`\n"
        "Use `/help` for the full list of slash commands and cog modules."
    )
    await ctx.send(embed=make_embed("Prefix Commands", desc))


@bot.tree.command(name="botstats", description="View bot performance and statistics")
@app_commands.guild_only()
async def botstats(interaction: discord.Interaction):
    uptime_s = int(time.time() - bot.start_time)
    embed = make_embed("Bot Stats")
    embed.add_field(name="Servers", value=f"**{len(bot.guilds)}**", inline=True)
    embed.add_field(name="Latency", value=f"**{round(bot.latency * 1000)} ms**", inline=True)
    embed.add_field(name="Uptime", value=f"**{uptime_s // 3600}h {(uptime_s % 3600) // 60}m**", inline=True)
    embed.add_field(name="Loaded Cogs", value=f"**{len(bot.cogs)}**", inline=True)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="serverinfo", description="View information about this server")
@app_commands.guild_only()
async def serverinfo(interaction: discord.Interaction):
    g = interaction.guild
    embed = make_embed(g.name)
    if g.icon:
        embed.set_thumbnail(url=g.icon.url)
    embed.add_field(name="Server ID", value=f"`{g.id}`", inline=True)
    embed.add_field(name="Owner", value=f"<@{g.owner_id}>", inline=True)
    embed.add_field(name="Members", value=f"**{g.member_count}**", inline=True)
    embed.add_field(name="Roles", value=f"**{len(g.roles)}**", inline=True)
    embed.add_field(name="Channels", value=f"**{len(g.channels)}**", inline=True)
    embed.add_field(name="Prefix", value=f"`{get_cfg(g.id, 'prefix', DEFAULT_PREFIX)}`", inline=True)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="userinfo", description="View details about a member")
@app_commands.guild_only()
async def userinfo_slash(interaction: discord.Interaction, member: Optional[discord.Member] = None):
    target = member or interaction.user
    roles = [r.mention for r in reversed(target.roles) if not r.is_default()]
    embed = make_embed(f"{target} ({target.display_name})")
    embed.set_thumbnail(url=target.display_avatar.url)
    embed.add_field(name="User ID", value=f"`{target.id}`", inline=True)
    embed.add_field(name="Account Created", value=discord.utils.format_dt(target.created_at, style="R"), inline=True)
    if target.joined_at:
        embed.add_field(name="Joined Server", value=discord.utils.format_dt(target.joined_at, style="R"), inline=True)
    embed.add_field(name=f"Roles ({len(roles)})", value=" ".join(roles[:15]) if roles else "None", inline=False)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="logs", description="Set or view the moderation & security log channel")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
async def logs_slash(interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None):
    if channel is None:
        cid = get_int(interaction.guild.id, "log_channel_id")
        txt = f"Current log channel: <#{cid}>" if cid else "No log channel set yet."
        await interaction.response.send_message(txt, ephemeral=True)
        return
    set_cfg(interaction.guild.id, "log_channel_id", str(channel.id))
    await interaction.response.send_message(f"✅ Logs will be sent to {channel.mention}.", ephemeral=True)


@bot.command(name="logs")
@commands.guild_only()
@commands.has_permissions(manage_guild=True)
async def logs_prefix(ctx: commands.Context, channel: Optional[discord.TextChannel] = None):
    if channel is None:
        cid = get_int(ctx.guild.id, "log_channel_id")
        await ctx.send(f"Current log channel: <#{cid}>" if cid else "No log channel set yet.")
        return
    set_cfg(ctx.guild.id, "log_channel_id", str(channel.id))
    await ctx.send(f"✅ Logs will be sent to {channel.mention}.")


@bot.tree.command(name="setprefix", description="Change the prefix for message commands in this server")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
async def setprefix_slash(interaction: discord.Interaction, prefix: str):
    cleaned = prefix.strip()[:5]
    if not cleaned:
        await interaction.response.send_message("Prefix cannot be empty.", ephemeral=True)
        return
    set_cfg(interaction.guild.id, "prefix", cleaned)
    await interaction.response.send_message(f"✅ Server prefix updated to `{cleaned}`.", ephemeral=True)


@bot.command(name="setprefix")
@commands.guild_only()
@commands.has_permissions(manage_guild=True)
async def setprefix_prefix(ctx: commands.Context, prefix: str):
    cleaned = prefix.strip()[:5]
    if not cleaned:
        await ctx.send("Prefix cannot be empty.")
        return
    set_cfg(ctx.guild.id, "prefix", cleaned)
    await ctx.send(f"✅ Server prefix updated to `{cleaned}`.")


# ================= MANAGE (EXTRA OWNERS) & WHITELIST =================
@bot.tree.command(name="manage", description="Manage Extra Owners for this server (Owner / Bot Owner)")
@app_commands.guild_only()
@app_commands.choices(action=[
    app_commands.Choice(name="list", value="list"),
    app_commands.Choice(name="add", value="add"),
    app_commands.Choice(name="remove", value="remove"),
])
async def manage_slash(
    interaction: discord.Interaction,
    action: app_commands.Choice[str],
    user: Optional[discord.Member] = None,
):
    if not is_guild_owner(interaction.guild, interaction.user.id):
        await interaction.response.send_message("Only the server owner or bot owner can manage Extra Owners.", ephemeral=True)
        return
    conn = bot.get_db(interaction.guild.id)
    if action.value == "list":
        cur = conn.cursor()
        cur.execute("SELECT user_id FROM extra_owners")
        rows = [f"• <@{r[0]}> (`{r[0]}`)" for r in cur.fetchall()]
        desc = "\n".join(rows) if rows else "No Extra Owners added."
        await interaction.response.send_message(embed=make_embed("Extra Owners", desc), ephemeral=True)
        return
    if user is None:
        await interaction.response.send_message("Select a user for add/remove.", ephemeral=True)
        return
    if action.value == "add":
        conn.execute("INSERT OR IGNORE INTO extra_owners (user_id) VALUES (?)", (user.id,))
        conn.commit()
        await interaction.response.send_message(f"✅ Added {user.mention} as an Extra Owner.", ephemeral=True)
    else:
        conn.execute("DELETE FROM extra_owners WHERE user_id = ?", (user.id,))
        conn.commit()
        await interaction.response.send_message(f"✅ Removed {user.mention} from Extra Owners.", ephemeral=True)


@bot.tree.command(name="whitelist", description="Manage whitelist exemptions per security system")
@app_commands.guild_only()
@app_commands.choices(
    scope=[
        app_commands.Choice(name="antinuke", value="antinuke"),
        app_commands.Choice(name="automod", value="automod"),
        app_commands.Choice(name="quarantine", value="quarantine"),
        app_commands.Choice(name="tripwire", value="tripwire"),
    ],
    action=[
        app_commands.Choice(name="list", value="list"),
        app_commands.Choice(name="add", value="add"),
        app_commands.Choice(name="remove", value="remove"),
    ],
)
async def whitelist_slash(
    interaction: discord.Interaction,
    scope: app_commands.Choice[str],
    action: app_commands.Choice[str],
    user: Optional[discord.User] = None,
    role: Optional[discord.Role] = None,
    channel: Optional[discord.TextChannel] = None,
):
    if not is_owner_or_extra(interaction.guild, interaction.user.id):
        await interaction.response.send_message(
            "Only the server owner, bot owner, or Extra Owners can edit whitelists.",
            ephemeral=True,
        )
        return

    conn = bot.get_db(interaction.guild.id)
    sc = scope.value

    if action.value == "list":
        cur = conn.cursor()
        cur.execute("SELECT target_type, target_id FROM whitelist WHERE scope = ?", (sc,))
        lines = []
        for ttype, tid in cur.fetchall():
            if ttype == "user":
                lines.append(f"• User: <@{tid}> (`{tid}`)")
            elif ttype == "role":
                lines.append(f"• Role: <@&{tid}> (`{tid}`)")
            else:
                lines.append(f"• Channel: <#{tid}> (`{tid}`)")
        desc = "\n".join(lines) if lines else f"No entries in `{sc}` whitelist."
        await interaction.response.send_message(embed=make_embed(f"Whitelist • {sc}", desc), ephemeral=True)
        return

    chosen = [("user", user.id)] if user else []
    if role:
        chosen.append(("role", role.id))
    if channel:
        chosen.append(("channel", channel.id))
    if len(chosen) != 1:
        await interaction.response.send_message("Specify exactly one of `user`, `role`, or `channel`.", ephemeral=True)
        return

    ttype, tid = chosen[0]
    if action.value == "add":
        if sc == "tripwire" and ttype == "channel":
            await interaction.response.send_message("TripWire bypass supports users and roles only.", ephemeral=True)
            return
        if sc == "tripwire" and count_whitelist(interaction.guild.id, "tripwire", ttype) >= 10:
            await interaction.response.send_message(f"TripWire bypass limit reached (max 10 {ttype}s).", ephemeral=True)
            return
        conn.execute(
            "INSERT OR IGNORE INTO whitelist (scope, target_type, target_id) VALUES (?, ?, ?)",
            (sc, ttype, tid),
        )
        conn.commit()
        await interaction.response.send_message(f"✅ Added `{ttype}` `{tid}` to `{sc}` whitelist.", ephemeral=True)
    else:
        conn.execute(
            "DELETE FROM whitelist WHERE scope = ? AND target_type = ? AND target_id = ?",
            (sc, ttype, tid),
        )
        conn.commit()
        await interaction.response.send_message(f"✅ Removed `{ttype}` `{tid}` from `{sc}` whitelist.", ephemeral=True)


@bot.command(name="whitelist")
@commands.guild_only()
async def whitelist_prefix(ctx: commands.Context):
    await ctx.send(
        "Use `/whitelist scope:<antinuke|automod|quarantine|tripwire> action:<list|add|remove>` to manage exemptions."
    )


# ================= ANTINUKE, AUTOMOD & BACKUP COMMANDS =================
@bot.tree.command(name="antinuke", description="Enable, disable, or view Antinuke status (Owner / Bot Owner)")
@app_commands.guild_only()
@app_commands.choices(action=[
    app_commands.Choice(name="status", value="status"),
    app_commands.Choice(name="enable", value="enable"),
    app_commands.Choice(name="disable", value="disable"),
])
async def antinuke_slash(
    interaction: discord.Interaction,
    action: Optional[app_commands.Choice[str]] = None,
):
    if not is_guild_owner(interaction.guild, interaction.user.id):
        await interaction.response.send_message("Only the server owner or bot owner can manage Antinuke.", ephemeral=True)
        return
    mode = action.value if action else "status"
    if mode == "enable":
        set_cfg(interaction.guild.id, "antinuke_enabled", "1")
        bid = save_backup(interaction.guild)
        await interaction.response.send_message(
            f"✅ Antinuke **enabled**. Initial backup **#{bid}** saved (daily backups active).",
            ephemeral=True,
        )
    elif mode == "disable":
        set_cfg(interaction.guild.id, "antinuke_enabled", "0")
        await interaction.response.send_message("🛑 Antinuke **disabled**.", ephemeral=True)
    else:
        enabled = get_bool(interaction.guild.id, "antinuke_enabled")
        await interaction.response.send_message(
            f"Antinuke status: **{'ON' if enabled else 'OFF'}**",
            ephemeral=True,
        )


@bot.group(name="antinuke", invoke_without_command=True)
@commands.guild_only()
async def antinuke_prefix(ctx: commands.Context):
    if not is_guild_owner(ctx.guild, ctx.author.id):
        await ctx.send("Only the server owner or bot owner can manage Antinuke.")
        return
    if not get_bool(ctx.guild.id, "antinuke_enabled"):
        set_cfg(ctx.guild.id, "antinuke_enabled", "1")
        bid = save_backup(ctx.guild)
        await ctx.send(f"✅ Antinuke enabled and backup **#{bid}** created.")
    else:
        await ctx.send("Antinuke status: **ON**")


@antinuke_prefix.command(name="disable")
@commands.guild_only()
async def antinuke_disable_prefix(ctx: commands.Context):
    if not is_guild_owner(ctx.guild, ctx.author.id):
        await ctx.send("Only the server owner or bot owner can manage Antinuke.")
        return
    set_cfg(ctx.guild.id, "antinuke_enabled", "0")
    await ctx.send("🛑 Antinuke **disabled**.")


@bot.tree.command(name="automod", description="Configure Automod status, rules, and bad-word list")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
@app_commands.choices(
    action=[
        app_commands.Choice(name="status", value="status"),
        app_commands.Choice(name="enable", value="enable"),
        app_commands.Choice(name="disable", value="disable"),
        app_commands.Choice(name="toggle-rule", value="toggle"),
        app_commands.Choice(name="set-words", value="words"),
    ],
    rule=[
        app_commands.Choice(name="spam", value="spam"),
        app_commands.Choice(name="links", value="links"),
        app_commands.Choice(name="gifs", value="gifs"),
        app_commands.Choice(name="swears", value="swears"),
        app_commands.Choice(name="pings", value="pings"),
    ],
)
async def automod_slash(
    interaction: discord.Interaction,
    action: Optional[app_commands.Choice[str]] = None,
    rule: Optional[app_commands.Choice[str]] = None,
    value: Optional[str] = None,
):
    gid = interaction.guild.id
    mode = action.value if action else "status"

    if mode == "enable":
        set_cfg(gid, "automod_enabled", "1")
        await interaction.response.send_message("✅ Automod **enabled**.", ephemeral=True)
    elif mode == "disable":
        set_cfg(gid, "automod_enabled", "0")
        await interaction.response.send_message("🛑 Automod **disabled**.", ephemeral=True)
    elif mode == "toggle":
        if not rule:
            await interaction.response.send_message("Pick a `rule` to toggle.", ephemeral=True)
            return
        rules = get_automod_rules(gid)
        rules[rule.value] = not rules[rule.value]
        set_automod_rules(gid, rules)
        await interaction.response.send_message(
            f"✅ Rule `{rule.value}` is now **{'ON' if rules[rule.value] else 'OFF'}**.",
            ephemeral=True,
        )
    elif mode == "words":
        words = [w.strip().lower() for w in (value or "").split(",") if w.strip()]
        set_cfg(gid, "bad_words", json.dumps(words))
        await interaction.response.send_message(f"✅ Saved **{len(words)}** filtered word(s).", ephemeral=True)
    else:
        enabled = get_bool(gid, "automod_enabled")
        rules = get_automod_rules(gid)
        words = get_bad_words(gid)
        desc = f"**Status:** {'ON' if enabled else 'OFF'}\n" + "\n".join(
            f"• `{k}`: **{'ON' if v else 'OFF'}**" for k, v in rules.items()
        )
        desc += f"\n• Filtered words: **{len(words)}**"
        await interaction.response.send_message(embed=make_embed("Automod Panel", desc), ephemeral=True)


@bot.command(name="automod")
@commands.guild_only()
@commands.has_permissions(manage_guild=True)
async def automod_prefix(ctx: commands.Context):
    enabled = get_bool(ctx.guild.id, "automod_enabled")
    rules = get_automod_rules(ctx.guild.id)
    desc = f"**Status:** {'ON' if enabled else 'OFF'}\n" + "\n".join(
        f"• `{k}`: **{'ON' if v else 'OFF'}**" for k, v in rules.items()
    )
    await ctx.send(embed=make_embed("Automod Panel", desc))


@bot.tree.command(name="backup", description="Create a server backup snapshot (Owner/Extra Owner only)")
@app_commands.guild_only()
async def backup_slash(interaction: discord.Interaction):
    if not is_owner_or_extra(interaction.guild, interaction.user.id):
        await interaction.response.send_message(
            "Only the server owner, bot owner, or Extra Owners can create backups.",
            ephemeral=True,
        )
        return
    bid = save_backup(interaction.guild)
    await interaction.response.send_message(
        f"✅ Saved backup **#{bid}** (keeps latest {MAX_BACKUPS_PER_GUILD} per server).",
        ephemeral=True,
    )


@bot.tree.command(name="restore", description="Restore missing roles and channels from a backup (Owner / Bot Owner)")
@app_commands.guild_only()
async def restore_slash(interaction: discord.Interaction, backup_id: Optional[int] = None):
    if not is_guild_owner(interaction.guild, interaction.user.id):
        await interaction.response.send_message("Only the server owner or bot owner can restore backups.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    ok, msg = await restore_from_backup(interaction.guild, backup_id)
    await interaction.followup.send(msg if ok else f"❌ {msg}", ephemeral=True)


# ================= QUARANTINE, STRIP & BUSTER CALL =================
@bot.tree.command(name="quarantine", description="Enable Quarantine and prepare its role (Owner / Bot Owner)")
@app_commands.guild_only()
async def quarantine_enable_slash(interaction: discord.Interaction):
    if not is_guild_owner(interaction.guild, interaction.user.id):
        await interaction.response.send_message("Only the server owner or bot owner can enable Quarantine.", ephemeral=True)
        return
    ok, _, _, detail = check_quarantine_hierarchy(interaction.guild)
    if not ok:
        await interaction.response.send_message(
            f"❌ Role hierarchy check failed. Move my role higher first.\n{detail}",
            ephemeral=True,
        )
        return
    await interaction.response.defer(ephemeral=True)
    try:
        role = await ensure_quarantine_role(interaction.guild, sync_channels=True)
    except (discord.Forbidden, discord.HTTPException) as exc:
        await interaction.followup.send(f"❌ Failed to set up Quarantine role: {exc}", ephemeral=True)
        return
    set_cfg(interaction.guild.id, "quarantine_enabled", "1")
    await interaction.followup.send(f"✅ Quarantine enabled using {role.mention}.\n{detail}", ephemeral=True)


@bot.tree.command(name="add-quarantine", description="Quarantine a member by User ID")
@app_commands.guild_only()
@app_commands.default_permissions(manage_roles=True)
async def add_quarantine_slash(
    interaction: discord.Interaction,
    user_id: str,
    reason: str = "Manual quarantine",
):
    if not user_id.isdigit():
        await interaction.response.send_message("Enter a valid numeric User ID.", ephemeral=True)
        return
    member = interaction.guild.get_member(int(user_id))
    if member is None:
        await interaction.response.send_message("Member not found in this server.", ephemeral=True)
        return
    ok, msg = await apply_quarantine(interaction.guild, member, reason)
    await interaction.response.send_message(f"{'✅' if ok else '❌'} {msg}", ephemeral=True)


@bot.tree.command(name="remove-quarantine", description="Release a quarantined member by User ID")
@app_commands.guild_only()
@app_commands.default_permissions(manage_roles=True)
async def remove_quarantine_slash(interaction: discord.Interaction, user_id: str):
    if not user_id.isdigit():
        await interaction.response.send_message("Enter a valid numeric User ID.", ephemeral=True)
        return
    member = interaction.guild.get_member(int(user_id))
    if member is None:
        await interaction.response.send_message("Member not found in this server.", ephemeral=True)
        return
    ok, msg = await release_quarantine(interaction.guild, member, "Released from quarantine")
    await interaction.response.send_message(f"{'✅' if ok else '❌'} {msg}", ephemeral=True)


@bot.group(name="quarantine", invoke_without_command=True)
@commands.guild_only()
@commands.has_permissions(manage_roles=True)
async def quarantine_prefix(
    ctx: commands.Context,
    member: discord.Member,
    *,
    reason: str = "Quarantined",
):
    ok, msg = await apply_quarantine(ctx.guild, member, reason)
    await ctx.send(f"{'✅' if ok else '❌'} {msg}")


@quarantine_prefix.command(name="remove")
@commands.guild_only()
@commands.has_permissions(manage_roles=True)
async def quarantine_remove_prefix(ctx: commands.Context, member: discord.Member):
    ok, msg = await release_quarantine(ctx.guild, member, "Released from quarantine")
    await ctx.send(f"{'✅' if ok else '❌'} {msg}")


@bot.tree.command(name="strip", description="Remove a member's roles with dangerous permissions")
@app_commands.guild_only()
@app_commands.default_permissions(manage_roles=True)
async def strip_slash(interaction: discord.Interaction, member: discord.Member):
    err = can_moderate_target(interaction.guild, interaction.user, member)
    if err:
        await interaction.response.send_message(f"❌ {err}", ephemeral=True)
        return
    me = interaction.guild.me
    bot_top = me.top_role if me is not None else None
    if bot_top is None:
        await interaction.response.send_message("Bot role cache is not ready yet.", ephemeral=True)
        return
    bad_roles = [
        r for r in member.roles
        if r is not None and not r.is_default() and not r.managed
        and (r.permissions.value & DANGEROUS_MASK) != 0
        and r < bot_top
    ]
    if not bad_roles:
        await interaction.response.send_message(f"{member.mention} has no removable dangerous roles.", ephemeral=True)
        return

    try:
        await member.remove_roles(*bad_roles, reason="Stripped dangerous permissions")
    except (discord.Forbidden, discord.HTTPException):
        await interaction.response.send_message("Failed to remove roles.", ephemeral=True)
        return

    conn = bot.get_db(interaction.guild.id)
    cur = conn.cursor()
    cur.execute("SELECT saved_roles FROM stripped WHERE user_id = ?", (member.id,))
    prev_row = cur.fetchone()
    prev_ids = json.loads(prev_row[0]) if prev_row else []
    merged_ids = sorted(set(prev_ids) | {r.id for r in bad_roles})
    conn.execute(
        "INSERT INTO stripped (user_id, saved_roles) VALUES (?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET saved_roles = excluded.saved_roles",
        (member.id, json.dumps(merged_ids)),
    )
    conn.commit()
    await send_log(
        interaction.guild,
        "⚠️ Member Stripped",
        f"{member.mention} had **{len(bad_roles)}** role(s) removed by {interaction.user.mention}.",
    )
    await interaction.response.send_message(
        f"✅ Stripped **{len(bad_roles)}** dangerous role(s) from {member.mention}.",
        ephemeral=True,
    )


@bot.tree.command(name="unstrip", description="Restore roles removed by /strip")
@app_commands.guild_only()
@app_commands.default_permissions(manage_roles=True)
async def unstrip_slash(interaction: discord.Interaction, member: discord.Member):
    me = interaction.guild.me
    bot_top = me.top_role if me is not None else None
    if bot_top is None:
        await interaction.response.send_message("Bot member/role cache not loaded yet.", ephemeral=True)
        return
    conn = bot.get_db(interaction.guild.id)
    cur = conn.cursor()
    cur.execute("SELECT saved_roles FROM stripped WHERE user_id = ?", (member.id,))
    row = cur.fetchone()
    if not row:
        await interaction.response.send_message(f"No stripped roles saved for {member.mention}.", ephemeral=True)
        return
    roles = [
        r for rid in json.loads(row[0])
        if (r := interaction.guild.get_role(rid)) is not None
        and not r.is_default() and not r.managed and r < bot_top
    ]
    if roles:
        try:
            await member.add_roles(*roles, reason="Unstripped permissions")
        except (discord.Forbidden, discord.HTTPException):
            await interaction.response.send_message("Failed to restore roles.", ephemeral=True)
            return
    conn.execute("DELETE FROM stripped WHERE user_id = ?", (member.id,))
    conn.commit()
    await interaction.response.send_message(f"✅ Restored **{len(roles)}** role(s) to {member.mention}.", ephemeral=True)


@bot.tree.command(
    name="buster-call",
    description="Emergency: strip dangerous perms from all editable roles (Owner / Bot Owner)",
)
@app_commands.guild_only()
async def buster_call_slash(interaction: discord.Interaction):
    if not is_guild_owner(interaction.guild, interaction.user.id):
        await interaction.response.send_message("Only the server owner or bot owner can trigger Buster Call.", ephemeral=True)
        return
    me = interaction.guild.me
    bot_top = me.top_role if me is not None else None
    if bot_top is None:
        await interaction.response.send_message("Bot member/role cache not loaded yet.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    conn = bot.get_db(guild.id)
    changed = 0
    for role in guild.roles:
        if role is None or role.is_default() or role.managed or role >= bot_top:
            continue
        if (role.permissions.value & DANGEROUS_MASK) == 0:
            continue
        conn.execute(
            "INSERT OR IGNORE INTO buster_backup (role_id, permissions_value) VALUES (?, ?)",
            (role.id, role.permissions.value),
        )
        new_perms = discord.Permissions(role.permissions.value & ~DANGEROUS_MASK)
        try:
            await role.edit(permissions=new_perms, reason="Buster Call emergency lock")
            changed += 1
            await asyncio.sleep(0.4)
        except (discord.Forbidden, discord.HTTPException):
            continue
    conn.commit()
    await send_log(guild, "🚨 Buster Call Activated", f"Stripped dangerous permissions from **{changed}** role(s).")
    await interaction.followup.send(
        f"🚨 Buster Call complete — updated **{changed}** role(s). Use `/rewoke-call` to restore.",
        ephemeral=True,
    )


@bot.tree.command(name="rewoke-call", description="Restore permissions saved by Buster Call (Owner / Bot Owner)")
@app_commands.guild_only()
async def rewoke_call_slash(interaction: discord.Interaction):
    if not is_guild_owner(interaction.guild, interaction.user.id):
        await interaction.response.send_message("Only the server owner or bot owner can run this.", ephemeral=True)
        return
    me = interaction.guild.me
    bot_top = me.top_role if me is not None else None
    if bot_top is None:
        await interaction.response.send_message("Bot member/role cache not loaded yet.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    conn = bot.get_db(guild.id)
    cur = conn.cursor()
    cur.execute("SELECT role_id, permissions_value FROM buster_backup")
    rows = cur.fetchall()
    if not rows:
        await interaction.followup.send("No Buster Call backup found.", ephemeral=True)
        return
    restored = 0
    for rid, pval in rows:
        role = guild.get_role(rid)
        if role is None or role >= bot_top:
            continue
        try:
            await role.edit(permissions=discord.Permissions(pval), reason="Rewoke Call restore")
            restored += 1
            await asyncio.sleep(0.4)
        except (discord.Forbidden, discord.HTTPException):
            continue
    await send_log(guild, "✅ Buster Call Reverted", f"Restored permissions on **{restored}** role(s).")
    await interaction.followup.send(
        f"✅ Restored **{restored}** role(s). Use `/buster-clear` once verified.",
        ephemeral=True,
    )


@bot.tree.command(name="buster-clear", description="Clear saved Buster Call permission backup (Owner / Bot Owner)")
@app_commands.guild_only()
async def buster_clear_slash(interaction: discord.Interaction):
    if not is_guild_owner(interaction.guild, interaction.user.id):
        await interaction.response.send_message("Only the server owner or bot owner can run this.", ephemeral=True)
        return
    conn = bot.get_db(interaction.guild.id)
    conn.execute("DELETE FROM buster_backup")
    conn.commit()
    await interaction.response.send_message("✅ Cleared Buster Call backup.", ephemeral=True)


# ================= TRIPWIRE COMMAND GROUP =================
tripwire_group = app_commands.Group(
    name="tripwire",
    description="Configure the TripWire security channel",
    guild_only=True,
    default_permissions=discord.Permissions(manage_guild=True),
)


@tripwire_group.command(name="setup", description="Create or configure a dedicated TripWire channel")
async def tw_setup(interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None):
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    if channel is None:
        try:
            channel = await guild.create_text_channel("tripwire", reason="TripWire setup")
        except (discord.Forbidden, discord.HTTPException) as exc:
            await interaction.followup.send(f"❌ Could not create `#tripwire`: {exc}", ephemeral=True)
            return
    else:
        count = 0
        try:
            async for _ in channel.history(limit=41):
                count += 1
        except (discord.Forbidden, discord.HTTPException):
            await interaction.followup.send("❌ I need View Channel and Read Message History there.", ephemeral=True)
            return
        if count > 40:
            await interaction.followup.send(
                "❌ TripWire refuses channels with **more than 40 messages**. Choose an empty/dedicated channel.",
                ephemeral=True,
            )
            return

    del_cfg(guild.id, "tripwire_channel_id")
    del_cfg(guild.id, "tripwire_panel_msg_id")
    try:
        panel_msg = await channel.send(
            embed=make_embed(
                "⚠️ Do Not Post Here",
                "Any message posted in this channel is deleted and triggers moderation action.",
            )
        )
        set_cfg(guild.id, "tripwire_panel_msg_id", str(panel_msg.id))
    except (discord.Forbidden, discord.HTTPException):
        pass

    set_cfg(guild.id, "tripwire_channel_id", str(channel.id))
    if not get_cfg(guild.id, "tripwire_punishment"):
        set_cfg(guild.id, "tripwire_punishment", "softban")
    await interaction.followup.send(f"✅ TripWire is now active in {channel.mention}.", ephemeral=True)


@tripwire_group.command(name="channel", description="Move TripWire to another existing text channel")
async def tw_channel(interaction: discord.Interaction, channel: discord.TextChannel):
    count = 0
    try:
        async for _ in channel.history(limit=41):
            count += 1
    except (discord.Forbidden, discord.HTTPException):
        await interaction.response.send_message(
            "❌ I need View Channel and Read Message History in that channel.",
            ephemeral=True,
        )
        return
    if count > 40:
        await interaction.response.send_message("❌ Target channel has more than 40 messages.", ephemeral=True)
        return
    del_cfg(interaction.guild.id, "tripwire_panel_msg_id")
    set_cfg(interaction.guild.id, "tripwire_channel_id", str(channel.id))
    await interaction.response.send_message(f"✅ TripWire moved to {channel.mention}.", ephemeral=True)


@tripwire_group.command(name="punishment", description="Set TripWire punishment (softban or kick)")
@app_commands.choices(action=[
    app_commands.Choice(name="softban", value="softban"),
    app_commands.Choice(name="kick", value="kick"),
])
async def tw_punishment(interaction: discord.Interaction, action: app_commands.Choice[str]):
    set_cfg(interaction.guild.id, "tripwire_punishment", action.value)
    await interaction.response.send_message(f"✅ TripWire punishment set to `{action.value}`.", ephemeral=True)


@tripwire_group.command(name="admincheck", description="Toggle punishing administrators below bot role")
async def tw_admincheck(interaction: discord.Interaction, enabled: bool):
    set_cfg(interaction.guild.id, "tripwire_admincheck", "1" if enabled else "0")
    await interaction.response.send_message(f"✅ TripWire admin check: **{'ON' if enabled else 'OFF'}**.", ephemeral=True)


@tripwire_group.command(name="logs", description="Toggle TripWire logging to the server log channel")
async def tw_logs(interaction: discord.Interaction, enabled: bool):
    set_cfg(interaction.guild.id, "tripwire_logs", "1" if enabled else "0")
    await interaction.response.send_message(f"✅ TripWire logging: **{'ON' if enabled else 'OFF'}**.", ephemeral=True)


@tripwire_group.command(name="fix", description="Repair TripWire channel and clear stray messages")
async def tw_fix(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    cid = get_int(guild.id, "tripwire_channel_id")
    ch = guild.get_channel(cid) if cid else None
    del_cfg(guild.id, "tripwire_channel_id")
    del_cfg(guild.id, "tripwire_panel_msg_id")

    if not isinstance(ch, discord.TextChannel):
        try:
            ch = await guild.create_text_channel("tripwire", reason="TripWire repair")
        except (discord.Forbidden, discord.HTTPException) as exc:
            await interaction.followup.send(f"❌ Could not recreate `#tripwire`: {exc}", ephemeral=True)
            return
    else:
        try:
            await ch.purge(limit=50)
        except (discord.Forbidden, discord.HTTPException):
            pass

    try:
        panel_msg = await ch.send(
            embed=make_embed(
                "⚠️ Do Not Post Here",
                "Any message posted in this channel is deleted and triggers moderation action.",
            )
        )
        set_cfg(guild.id, "tripwire_panel_msg_id", str(panel_msg.id))
    except (discord.Forbidden, discord.HTTPException):
        pass
    set_cfg(guild.id, "tripwire_channel_id", str(ch.id))
    await interaction.followup.send(f"✅ TripWire repaired in {ch.mention}.", ephemeral=True)


@tripwire_group.command(name="config", description="View TripWire settings and stats")
async def tw_config(interaction: discord.Interaction):
    gid = interaction.guild.id
    cid = get_int(gid, "tripwire_channel_id")
    desc = (
        f"• Channel: {f'<#{cid}>' if cid else 'Not set'}\n"
        f"• Punishment: `{get_cfg(gid, 'tripwire_punishment', 'softban')}`\n"
        f"• Admin Check: **{'ON' if get_bool(gid, 'tripwire_admincheck') else 'OFF'}**\n"
        f"• Logs: **{'ON' if get_bool(gid, 'tripwire_logs') else 'OFF'}**\n"
        f"• Bypass users/roles: **{count_whitelist(gid, 'tripwire', 'user')}/10** users, "
        f"**{count_whitelist(gid, 'tripwire', 'role')}/10** roles\n"
        f"• Total caught: **{get_cfg(gid, 'tripwire_caught', '0')}**"
    )
    await interaction.response.send_message(embed=make_embed("TripWire Config", desc), ephemeral=True)


@tripwire_group.command(name="disable", description="Disable TripWire and clear its settings")
async def tw_disable(interaction: discord.Interaction):
    for key in (
        "tripwire_channel_id",
        "tripwire_panel_msg_id",
        "tripwire_punishment",
        "tripwire_admincheck",
        "tripwire_logs",
    ):
        del_cfg(interaction.guild.id, key)
    await interaction.response.send_message("🛑 TripWire disabled and cleared.", ephemeral=True)


bot.tree.add_command(tripwire_group)


@bot.group(name="tripwire", invoke_without_command=True)
@commands.guild_only()
@commands.has_permissions(manage_guild=True)
async def tripwire_prefix(ctx: commands.Context):
    cid = get_int(ctx.guild.id, "tripwire_channel_id")
    await ctx.send(f"TripWire channel: {f'<#{cid}>' if cid else 'Not set'} | Use `/tripwire config` for full settings.")


@tripwire_prefix.command(name="disable")
@commands.guild_only()
@commands.has_permissions(manage_guild=True)
async def tripwire_disable_prefix(ctx: commands.Context):
    for key in (
        "tripwire_channel_id",
        "tripwire_panel_msg_id",
        "tripwire_punishment",
        "tripwire_admincheck",
        "tripwire_logs",
    ):
        del_cfg(ctx.guild.id, key)
    await ctx.send("🛑 TripWire disabled.")


# ================= VERIFICATION COMMANDS =================
@bot.tree.command(name="verification-setup", description="Post the verification panel in a channel")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
async def v_setup(interaction: discord.Interaction, channel: discord.TextChannel, role: discord.Role):
    role_err = validate_assignable_role(interaction.guild, role)
    if role_err:
        await interaction.response.send_message(f"❌ {role_err}", ephemeral=True)
        return
    gid = interaction.guild.id
    set_cfg(gid, "verify_channel_id", str(channel.id))
    set_cfg(gid, "verify_role_id", str(role.id))
    method = get_cfg(gid, "verify_method", "button")
    await channel.send(
        embed=make_embed(
            "Server Verification",
            f"Click **Verify** below to unlock access to **{interaction.guild.name}** (method: `{method}`).",
        ),
        view=VerifyView(),
    )
    await interaction.response.send_message(
        f"✅ Verification panel posted in {channel.mention} for {role.mention}.",
        ephemeral=True,
    )


@bot.tree.command(name="verification-method", description="Choose Button or Captcha verification")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
@app_commands.choices(method=[
    app_commands.Choice(name="button", value="button"),
    app_commands.Choice(name="captcha", value="captcha"),
])
async def v_method(interaction: discord.Interaction, method: app_commands.Choice[str]):
    set_cfg(interaction.guild.id, "verify_method", method.value)
    await interaction.response.send_message(f"✅ Verification method set to `{method.value}`.", ephemeral=True)


@bot.tree.command(name="verification-difficulty", description="Choose Easy, Medium, or Hard captcha difficulty")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
@app_commands.choices(level=[
    app_commands.Choice(name="easy", value="easy"),
    app_commands.Choice(name="medium", value="medium"),
    app_commands.Choice(name="hard", value="hard"),
])
async def v_diff(interaction: discord.Interaction, level: app_commands.Choice[str]):
    set_cfg(interaction.guild.id, "verify_difficulty", level.value)
    await interaction.response.send_message(f"✅ Captcha difficulty set to `{level.value}`.", ephemeral=True)


@bot.tree.command(name="verification-failure-action", description="Action when a member fails captcha verification")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
@app_commands.choices(action=[
    app_commands.Choice(name="none", value="none"),
    app_commands.Choice(name="kick", value="kick"),
])
async def v_fail_action(interaction: discord.Interaction, action: app_commands.Choice[str]):
    set_cfg(interaction.guild.id, "verify_failure_action", action.value)
    await interaction.response.send_message(f"✅ Failure action set to `{action.value}`.", ephemeral=True)


@bot.tree.command(name="verification-role", description="Set the role awarded upon verification")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
async def v_role(interaction: discord.Interaction, role: discord.Role):
    role_err = validate_assignable_role(interaction.guild, role)
    if role_err:
        await interaction.response.send_message(f"❌ {role_err}", ephemeral=True)
        return
    set_cfg(interaction.guild.id, "verify_role_id", str(role.id))
    await interaction.response.send_message(f"✅ Verification role set to {role.mention}.", ephemeral=True)


@bot.tree.command(name="verification-channel", description="Set the verification channel")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
async def v_channel(interaction: discord.Interaction, channel: discord.TextChannel):
    set_cfg(interaction.guild.id, "verify_channel_id", str(channel.id))
    await interaction.response.send_message(f"✅ Verification channel set to {channel.mention}.", ephemeral=True)


@bot.tree.command(name="verification-status", description="View current verification settings")
@app_commands.guild_only()
async def v_status(interaction: discord.Interaction):
    gid = interaction.guild.id
    cid = get_int(gid, "verify_channel_id")
    rid = get_int(gid, "verify_role_id")
    desc = (
        f"• Channel: {f'<#{cid}>' if cid else 'Not set'}\n"
        f"• Role: {f'<@&{rid}>' if rid else 'Not set'}\n"
        f"• Method: `{get_cfg(gid, 'verify_method', 'button')}`\n"
        f"• Difficulty: `{get_cfg(gid, 'verify_difficulty', 'medium')}`\n"
        f"• Failure action: `{get_cfg(gid, 'verify_failure_action', 'none')}`\n"
        f"• Logs: **{'ON' if get_bool(gid, 'verify_log_events') else 'OFF'}**"
    )
    await interaction.response.send_message(embed=make_embed("Verification Status", desc), ephemeral=True)


@bot.tree.command(name="verification-stats", description="View verification totals")
@app_commands.guild_only()
async def v_stats(interaction: discord.Interaction):
    gid = interaction.guild.id
    desc = (
        f"• Verified total: **{get_cfg(gid, 'verify_count', '0')}**\n"
        f"• Failed attempts: **{get_cfg(gid, 'verify_fail_count', '0')}**"
    )
    await interaction.response.send_message(embed=make_embed("Verification Stats", desc), ephemeral=True)


@bot.tree.command(name="verification-logs", description="Toggle verification logging")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
async def v_logs(interaction: discord.Interaction, enabled: bool):
    set_cfg(interaction.guild.id, "verify_log_events", "1" if enabled else "0")
    await interaction.response.send_message(f"✅ Verification logs: **{'ON' if enabled else 'OFF'}**.", ephemeral=True)


@bot.tree.command(name="verification-fix", description="Repost the verification panel in the configured channel")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
async def v_fix(interaction: discord.Interaction):
    cid = get_int(interaction.guild.id, "verify_channel_id")
    ch = interaction.guild.get_channel(cid) if cid else None
    if not isinstance(ch, discord.TextChannel):
        await interaction.response.send_message(
            "No valid verification channel saved. Run `/verification-setup`.",
            ephemeral=True,
        )
        return
    await ch.send(
        embed=make_embed("Server Verification", "Click **Verify** below to gain access."),
        view=VerifyView(),
    )
    await interaction.response.send_message(f"✅ Reposted panel in {ch.mention}.", ephemeral=True)


@bot.tree.command(name="verify", description="Manually mark a member as verified")
@app_commands.guild_only()
@app_commands.default_permissions(manage_roles=True)
async def verify_manual(interaction: discord.Interaction, member: discord.Member):
    rid = get_int(interaction.guild.id, "verify_role_id")
    role = interaction.guild.get_role(rid) if rid else None
    if role is None:
        await interaction.response.send_message("Verification role is not set.", ephemeral=True)
        return
    role_err = validate_assignable_role(interaction.guild, role)
    if role_err:
        await interaction.response.send_message(f"❌ {role_err}", ephemeral=True)
        return
    try:
        await member.add_roles(role, reason=f"Manually verified by {interaction.user}")
    except (discord.Forbidden, discord.HTTPException) as exc:
        await interaction.response.send_message(f"❌ Failed to verify {member.mention}: {exc}", ephemeral=True)
        return
    await interaction.response.send_message(f"✅ Verified {member.mention}.", ephemeral=True)


@bot.tree.command(name="unverify", description="Manually remove verified role from a member")
@app_commands.guild_only()
@app_commands.default_permissions(manage_roles=True)
async def unverify_manual(interaction: discord.Interaction, member: discord.Member):
    rid = get_int(interaction.guild.id, "verify_role_id")
    role = interaction.guild.get_role(rid) if rid else None
    if role is None:
        await interaction.response.send_message("Verification role is not set.", ephemeral=True)
        return
    role_err = validate_assignable_role(interaction.guild, role)
    if role_err:
        await interaction.response.send_message(f"❌ {role_err}", ephemeral=True)
        return
    try:
        await member.remove_roles(role, reason=f"Unverified by {interaction.user}")
    except (discord.Forbidden, discord.HTTPException) as exc:
        await interaction.response.send_message(f"❌ Failed to unverify {member.mention}: {exc}", ephemeral=True)
        return
    await interaction.response.send_message(f"✅ Unverified {member.mention}.", ephemeral=True)


# ================= MODERATION COMMANDS =================
@bot.tree.command(name="timeout", description="Timeout a member")
@app_commands.guild_only()
@app_commands.default_permissions(moderate_members=True)
async def timeout_slash(
    interaction: discord.Interaction,
    member: discord.Member,
    minutes: app_commands.Range[int, 1, 10080],
    reason: str = "No reason provided",
):
    err = can_moderate_target(interaction.guild, interaction.user, member)
    if err:
        await interaction.response.send_message(f"❌ {err}", ephemeral=True)
        return
    await member.timeout(discord.utils.utcnow() + timedelta(minutes=minutes), reason=reason)
    await send_log(
        interaction.guild,
        "⏳ Timeout",
        f"{member.mention} timed out for **{minutes}m** by {interaction.user.mention}.\n**Reason:** {reason}",
    )
    await interaction.response.send_message(f"✅ Timed out {member.mention} for **{minutes}m**.")


async def run_mass_untimeout(guild: discord.Guild) -> tuple[bool, str]:
    if guild.id in bot.rto_running:
        return False, "A mass untimeout is already running in this server."
    bot.rto_running.add(guild.id)
    now = discord.utils.utcnow()
    removed = 0
    try:
        for m in guild.members:
            if m.timed_out_until and m.timed_out_until > now:
                try:
                    await m.timeout(None, reason="Mass untimeout")
                    removed += 1
                    await asyncio.sleep(0.3)
                except (discord.Forbidden, discord.HTTPException):
                    continue
        return True, f"Removed timeouts from **{removed}** member(s)."
    finally:
        bot.rto_running.discard(guild.id)


@bot.tree.command(name="untimeout", description="Remove timeout from one member or all timed-out members")
@app_commands.guild_only()
@app_commands.default_permissions(moderate_members=True)
async def untimeout_slash(
    interaction: discord.Interaction,
    all: bool = False,
    member: Optional[discord.Member] = None,
):
    if all:
        await interaction.response.defer(ephemeral=True)
        ok, msg = await run_mass_untimeout(interaction.guild)
        await interaction.followup.send(f"{'✅' if ok else '⏳'} {msg}", ephemeral=True)
        return
    if member is None:
        await interaction.response.send_message("Select a `member` or set `all:True`.", ephemeral=True)
        return
    err = can_moderate_target(interaction.guild, interaction.user, member)
    if err:
        await interaction.response.send_message(f"❌ {err}", ephemeral=True)
        return
    await member.timeout(None, reason=f"Timeout removed by {interaction.user}")
    await interaction.response.send_message(f"✅ Removed timeout from {member.mention}.")


@bot.command(name="rto")
@commands.guild_only()
@commands.has_permissions(moderate_members=True)
async def rto_prefix(ctx: commands.Context, target: str):
    if target.lower() == "all":
        ok, msg = await run_mass_untimeout(ctx.guild)
        await ctx.send(f"{'✅' if ok else '⏳'} {msg}")
        return
    await ctx.send("Usage: `rto all` (or use `/untimeout` for a single member).")


@bot.tree.command(name="ban", description="Ban a member from the server")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
async def ban_slash(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided",
):
    err = can_moderate_target(interaction.guild, interaction.user, member)
    if err:
        await interaction.response.send_message(f"❌ {err}", ephemeral=True)
        return
    await member.ban(reason=reason)
    await send_log(
        interaction.guild,
        "🔨 Ban",
        f"{member.mention} (`{member.id}`) banned by {interaction.user.mention}.\n**Reason:** {reason}",
    )
    await interaction.response.send_message(f"✅ Banned {member.mention}.")


@bot.tree.command(name="unban", description="Unban a user by User ID")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
async def unban_slash(interaction: discord.Interaction, user_id: str, reason: str = "Unbanned"):
    if not user_id.isdigit():
        await interaction.response.send_message("Enter a valid numeric User ID.", ephemeral=True)
        return
    try:
        await interaction.guild.unban(discord.Object(id=int(user_id)), reason=reason)
    except discord.NotFound:
        await interaction.response.send_message(f"❌ User `{user_id}` is not banned.", ephemeral=True)
        return
    await interaction.response.send_message(f"✅ Unbanned user `{user_id}`.")


@bot.tree.command(name="kick", description="Kick a member from the server")
@app_commands.guild_only()
@app_commands.default_permissions(kick_members=True)
async def kick_slash(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided",
):
    err = can_moderate_target(interaction.guild, interaction.user, member)
    if err:
        await interaction.response.send_message(f"❌ {err}", ephemeral=True)
        return
    await member.kick(reason=reason)
    await send_log(
        interaction.guild,
        "👢 Kick",
        f"{member.mention} (`{member.id}`) kicked by {interaction.user.mention}.\n**Reason:** {reason}",
    )
    await interaction.response.send_message(f"✅ Kicked {member.mention}.")


@bot.tree.command(name="purge", description="Delete recent messages in this channel")
@app_commands.guild_only()
@app_commands.default_permissions(manage_messages=True)
async def purge_slash(interaction: discord.Interaction, amount: app_commands.Range[int, 1, 100]):
    if not isinstance(interaction.channel, discord.TextChannel):
        await interaction.response.send_message("Run this inside a text channel.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        deleted = await interaction.channel.purge(limit=amount)
    except discord.HTTPException as exc:
        await interaction.followup.send(f"❌ Could not purge messages: {exc}", ephemeral=True)
        return
    await interaction.followup.send(f"✅ Deleted **{len(deleted)}** message(s).", ephemeral=True)


@bot.tree.command(name="role", description="Add or remove a role from a member")
@app_commands.guild_only()
@app_commands.default_permissions(manage_roles=True)
@app_commands.choices(action=[
    app_commands.Choice(name="add", value="add"),
    app_commands.Choice(name="remove", value="remove"),
])
async def role_slash(
    interaction: discord.Interaction,
    action: app_commands.Choice[str],
    member: discord.Member,
    role: discord.Role,
):
    role_err = validate_assignable_role(interaction.guild, role)
    if role_err:
        await interaction.response.send_message(f"❌ {role_err}", ephemeral=True)
        return
    if (
        not is_guild_owner(interaction.guild, interaction.user.id)
        and interaction.user.top_role is not None
        and role >= interaction.user.top_role
    ):
        await interaction.response.send_message("❌ Your highest role must be above that role.", ephemeral=True)
        return
    if action.value == "add":
        await member.add_roles(role, reason=f"Role added by {interaction.user}")
        await interaction.response.send_message(f"✅ Added {role.mention} to {member.mention}.", ephemeral=True)
    else:
        await member.remove_roles(role, reason=f"Role removed by {interaction.user}")
        await interaction.response.send_message(f"✅ Removed {role.mention} from {member.mention}.", ephemeral=True)


# ================= WARN COMMAND GROUP =================
warn_group = app_commands.Group(
    name="warn",
    description="Manage member warnings",
    guild_only=True,
    default_permissions=discord.Permissions(moderate_members=True),
)


@warn_group.command(name="add", description="Issue a warning to a member")
async def warn_add(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided",
):
    err = can_moderate_target(interaction.guild, interaction.user, member)
    if err:
        await interaction.response.send_message(f"❌ {err}", ephemeral=True)
        return
    conn = bot.get_db(interaction.guild.id)
    cur = conn.execute(
        "INSERT INTO warnings (user_id, moderator_id, reason, created_at) VALUES (?, ?, ?, ?)",
        (member.id, interaction.user.id, reason, discord.utils.utcnow().isoformat()),
    )
    wid = cur.lastrowid
    conn.commit()
    total = conn.execute("SELECT COUNT(*) FROM warnings WHERE user_id = ?", (member.id,)).fetchone()[0]
    await send_log(
        interaction.guild,
        "⚠️ Warning Issued",
        f"**Warn ID:** `#{wid}`\n**Member:** {member.mention}\n"
        f"**By:** {interaction.user.mention}\n**Reason:** {reason}\n**Total:** {total}",
    )
    await interaction.response.send_message(f"⚠️ Warned {member.mention} (`#{wid}`, total: **{total}**): {reason}")


@warn_group.command(name="list", description="View warnings for a member")
async def warn_list(interaction: discord.Interaction, member: discord.Member):
    cur = bot.get_db(interaction.guild.id).cursor()
    cur.execute(
        "SELECT id, moderator_id, reason, created_at FROM warnings WHERE user_id = ? ORDER BY id DESC LIMIT 15",
        (member.id,),
    )
    rows = cur.fetchall()
    if not rows:
        await interaction.response.send_message(f"{member.mention} has no warnings.", ephemeral=True)
        return
    lines = [
        f"`#{wid}` — {reason} *(by <@{mid}>, {ts[:10]})*"
        for wid, mid, reason, ts in rows
    ]
    await interaction.response.send_message(
        embed=make_embed(f"Warnings • {member.display_name}", "\n".join(lines)),
        ephemeral=True,
    )


@warn_group.command(name="remove", description="Remove a single warning by ID")
async def warn_remove(interaction: discord.Interaction, warn_id: int):
    conn = bot.get_db(interaction.guild.id)
    cur = conn.execute("DELETE FROM warnings WHERE id = ?", (warn_id,))
    conn.commit()
    if cur.rowcount == 0:
        await interaction.response.send_message(f"❌ Warning `#{warn_id}` not found.", ephemeral=True)
        return
    await send_log(
        interaction.guild,
        "✅ Warning Removed",
        f"Warning `#{warn_id}` removed by {interaction.user.mention}.",
    )
    await interaction.response.send_message(f"✅ Removed warning `#{warn_id}`.", ephemeral=True)


@warn_group.command(name="clear", description="Clear all warnings for a member")
async def warn_clear(interaction: discord.Interaction, member: discord.Member):
    conn = bot.get_db(interaction.guild.id)
    cur = conn.execute("DELETE FROM warnings WHERE user_id = ?", (member.id,))
    conn.commit()
    await send_log(
        interaction.guild,
        "🧹 Warnings Cleared",
        f"Cleared **{cur.rowcount}** warning(s) for {member.mention} (by {interaction.user.mention}).",
    )
    await interaction.response.send_message(
        f"✅ Cleared **{cur.rowcount}** warning(s) for {member.mention}.",
        ephemeral=True,
    )


bot.tree.add_command(warn_group)


# ================= FORCED NICKNAME COMMAND GROUP =================
forcenick_group = app_commands.Group(
    name="forcenick",
    description="Lock or unlock a member's nickname",
    guild_only=True,
    default_permissions=discord.Permissions(manage_nicknames=True),
)


@forcenick_group.command(name="set", description="Force a member's nickname so they cannot change it")
async def fn_set(interaction: discord.Interaction, member: discord.Member, nickname: str):
    err = can_moderate_target(interaction.guild, interaction.user, member)
    if err:
        await interaction.response.send_message(f"❌ {err}", ephemeral=True)
        return
    nick = nickname.strip()[:32]
    if not nick:
        await interaction.response.send_message("Nickname cannot be empty.", ephemeral=True)
        return
    conn = bot.get_db(interaction.guild.id)
    conn.execute(
        "INSERT INTO forced_nicks (user_id, nickname) VALUES (?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET nickname = excluded.nickname",
        (member.id, nick),
    )
    conn.commit()
    try:
        await member.edit(nick=nick, reason=f"Forced nickname set by {interaction.user}")
    except (discord.Forbidden, discord.HTTPException) as exc:
        await interaction.response.send_message(f"⚠️ Saved lock, but couldn't update nickname now: {exc}", ephemeral=True)
        return
    await send_log(
        interaction.guild,
        "🔒 Forced Nickname Set",
        f"{member.mention} locked to **`{nick}`** by {interaction.user.mention}.",
    )
    await interaction.response.send_message(f"🔒 {member.mention}'s nickname is now locked to **`{nick}`**.", ephemeral=True)


@forcenick_group.command(name="remove", description="Remove a member's forced nickname lock")
async def fn_remove(interaction: discord.Interaction, member: discord.Member, reset_nick: bool = False):
    conn = bot.get_db(interaction.guild.id)
    cur = conn.execute("DELETE FROM forced_nicks WHERE user_id = ?", (member.id,))
    conn.commit()
    if cur.rowcount == 0:
        await interaction.response.send_message(f"{member.mention} does not have a forced nickname.", ephemeral=True)
        return
    if reset_nick:
        try:
            await member.edit(nick=None, reason=f"Forced nickname removed by {interaction.user}")
        except (discord.Forbidden, discord.HTTPException):
            pass
    await send_log(
        interaction.guild,
        "🔓 Forced Nickname Removed",
        f"Unlocked nickname for {member.mention} (by {interaction.user.mention}).",
    )
    await interaction.response.send_message(f"🔓 Removed forced nickname lock from {member.mention}.", ephemeral=True)


@forcenick_group.command(name="list", description="List all members with forced nicknames")
async def fn_list(interaction: discord.Interaction):
    cur = bot.get_db(interaction.guild.id).cursor()
    cur.execute("SELECT user_id, nickname FROM forced_nicks")
    rows = cur.fetchall()
    if not rows:
        await interaction.response.send_message("No forced nicknames active in this server.", ephemeral=True)
        return
    desc = "\n".join(f"• <@{uid}> → **`{nick}`**" for uid, nick in rows[:25])
    await interaction.response.send_message(embed=make_embed("Forced Nicknames", desc), ephemeral=True)


bot.tree.add_command(forcenick_group)


# ================= CHANNEL LOCK, SLOWMODE & NICK =================
@bot.tree.command(name="lock", description="Lock a channel so @everyone cannot send messages")
@app_commands.guild_only()
@app_commands.default_permissions(manage_channels=True)
async def lock_slash(
    interaction: discord.Interaction,
    channel: Optional[discord.TextChannel] = None,
    reason: str = "Channel locked by moderator",
):
    target = channel or interaction.channel
    if not isinstance(target, discord.TextChannel):
        await interaction.response.send_message("Run this in or select a text channel.", ephemeral=True)
        return
    overwrite = target.overwrites_for(interaction.guild.default_role)
    overwrite.send_messages = False
    try:
        await target.set_permissions(interaction.guild.default_role, overwrite=overwrite, reason=reason)
    except (discord.Forbidden, discord.HTTPException) as exc:
        await interaction.response.send_message(f"❌ Could not lock {target.mention}: {exc}", ephemeral=True)
        return
    await send_log(
        interaction.guild,
        "🔒 Channel Locked",
        f"{target.mention} locked by {interaction.user.mention}.\n**Reason:** {reason}",
    )
    await interaction.response.send_message(f"🔒 Locked {target.mention}.")


@bot.tree.command(name="unlock", description="Unlock a channel so @everyone can send messages again")
@app_commands.guild_only()
@app_commands.default_permissions(manage_channels=True)
async def unlock_slash(
    interaction: discord.Interaction,
    channel: Optional[discord.TextChannel] = None,
    reason: str = "Channel unlocked by moderator",
):
    target = channel or interaction.channel
    if not isinstance(target, discord.TextChannel):
        await interaction.response.send_message("Run this in or select a text channel.", ephemeral=True)
        return
    overwrite = target.overwrites_for(interaction.guild.default_role)
    overwrite.send_messages = None
    try:
        await target.set_permissions(interaction.guild.default_role, overwrite=overwrite, reason=reason)
    except (discord.Forbidden, discord.HTTPException) as exc:
        await interaction.response.send_message(f"❌ Could not unlock {target.mention}: {exc}", ephemeral=True)
        return
    await send_log(
        interaction.guild,
        "🔓 Channel Unlocked",
        f"{target.mention} unlocked by {interaction.user.mention}.\n**Reason:** {reason}",
    )
    await interaction.response.send_message(f"🔓 Unlocked {target.mention}.")


@bot.tree.command(name="slowmode", description="Set or disable slowmode in a text channel (0 to disable)")
@app_commands.guild_only()
@app_commands.default_permissions(manage_channels=True)
async def slowmode_slash(
    interaction: discord.Interaction,
    seconds: app_commands.Range[int, 0, 21600],
    channel: Optional[discord.TextChannel] = None,
):
    target = channel or interaction.channel
    if not isinstance(target, discord.TextChannel):
        await interaction.response.send_message("Run this in or select a text channel.", ephemeral=True)
        return
    try:
        await target.edit(slowmode_delay=seconds, reason=f"Slowmode set by {interaction.user}")
    except (discord.Forbidden, discord.HTTPException) as exc:
        await interaction.response.send_message(f"❌ Could not set slowmode: {exc}", ephemeral=True)
        return
    msg = f"⏱️ Slowmode disabled in {target.mention}." if seconds == 0 else f"⏱️ Slowmode set to **{seconds}s** in {target.mention}."
    await interaction.response.send_message(msg)


@bot.tree.command(name="nick", description="Change or reset a member's nickname (without locking it)")
@app_commands.guild_only()
@app_commands.default_permissions(manage_nicknames=True)
async def nick_slash(
    interaction: discord.Interaction,
    member: discord.Member,
    nickname: Optional[str] = None,
):
    err = can_moderate_target(interaction.guild, interaction.user, member)
    if err:
        await interaction.response.send_message(f"❌ {err}", ephemeral=True)
        return
    new_nick = nickname.strip()[:32] if nickname else None
    try:
        await member.edit(nick=new_nick, reason=f"Nickname changed by {interaction.user}")
    except (discord.Forbidden, discord.HTTPException) as exc:
        await interaction.response.send_message(f"❌ Could not change nickname: {exc}", ephemeral=True)
        return
    txt = f"Reset {member.mention}'s nickname." if new_nick is None else f"Changed {member.mention}'s nickname to **`{new_nick}`**."
    await interaction.response.send_message(f"✅ {txt}", ephemeral=True)


if __name__ == "__main__":
    bot.run(BOT_TOKEN)
