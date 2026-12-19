import asyncio
import datetime
import html
import io
import json
import re
import time
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

EMBED_COLOR = discord.Color(0x2B2D31)
MAX_PANELS_PER_GUILD = 25
TRANSCRIPT_COOLDOWN_SEC = 15 * 60
MAX_TRANSCRIPT_MESSAGES = 500
CUSTOM_EMOJI_RE = re.compile(r"^<a?:[A-Za-z0-9_]{2,32}:\d{17,22}>$")

PRIORITY_BADGES = {
    "high": "🔴 High",
    "medium": "🟡 Medium",
    "low": "🟢 Low",
}


def sanitize_emoji(raw: Optional[str], fallback: str = "🎫") -> str:
    s = (raw or "").strip()
    if not s:
        return fallback
    if CUSTOM_EMOJI_RE.fullmatch(s):
        return s
    if (
        any(ord(ch) > 127 for ch in s)
        and len(s) <= 32
        and not any(ch.isspace() for ch in s)
        and not s.isalpha()
    ):
        return s
    return fallback


def ensure_ticket_tables(bot: commands.Bot, guild_id: int) -> None:
    conn = bot.get_db(guild_id)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS ticket_panels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            description TEXT NOT NULL,
            emoji TEXT NOT NULL DEFAULT '🎫',
            mode TEXT NOT NULL DEFAULT 'channel',
            category_id INTEGER,
            parent_channel_id INTEGER,
            support_role_id INTEGER,
            log_channel_id INTEGER,
            ticket_limit INTEGER NOT NULL DEFAULT 1,
            save_transcripts INTEGER NOT NULL DEFAULT 1,
            questions_json TEXT NOT NULL DEFAULT '[]',
            naming_prefix TEXT NOT NULL DEFAULT 'ticket'
        );
        CREATE TABLE IF NOT EXISTS tickets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            panel_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL UNIQUE,
            is_thread INTEGER NOT NULL DEFAULT 0,
            opener_id INTEGER NOT NULL,
            claimed_by INTEGER,
            priority TEXT NOT NULL DEFAULT 'medium',
            status TEXT NOT NULL DEFAULT 'open',
            close_reason TEXT,
            pending_close_reason TEXT,
            closed_by INTEGER,
            created_at TEXT NOT NULL,
            closed_at TEXT,
            last_transcript_at REAL NOT NULL DEFAULT 0,
            notes_thread_id INTEGER,
            rating INTEGER,
            answers_json TEXT NOT NULL DEFAULT '[]',
            request_close_at REAL,
            request_close_reason TEXT,
            request_close_by INTEGER
        );
        CREATE TABLE IF NOT EXISTS ticket_dropdowns (
            message_id INTEGER PRIMARY KEY,
            channel_id INTEGER NOT NULL,
            panel_ids_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS ticket_statusboards (
            channel_id INTEGER PRIMARY KEY,
            message_id INTEGER NOT NULL
        );
    """)
    conn.commit()


def is_ticket_staff(
    guild: discord.Guild,
    member: discord.abc.User,
    panel_support_role_id: Optional[int],
) -> bool:
    if not isinstance(member, discord.Member):
        return False
    if member.id == guild.owner_id:
        return True
    perms = member.guild_permissions
    if perms.administrator or perms.manage_guild or perms.manage_channels:
        return True
    if panel_support_role_id and member.get_role(panel_support_role_id):
        return True
    return False


def slugify(text: str, max_len: int = 30) -> str:
    cleaned = re.sub(r"[^a-z0-9-]+", "-", text.lower()).strip("-")
    return (cleaned or "ticket")[:max_len]


def get_panel(bot: commands.Bot, guild_id: int, panel_id: int) -> Optional[dict]:
    ensure_ticket_tables(bot, guild_id)
    cur = bot.get_db(guild_id).cursor()
    cur.execute(
        "SELECT id, name, description, emoji, mode, category_id, parent_channel_id, "
        "support_role_id, log_channel_id, ticket_limit, save_transcripts, questions_json, naming_prefix "
        "FROM ticket_panels WHERE id = ?",
        (panel_id,),
    )
    row = cur.fetchone()
    if not row:
        return None
    return {
        "id": row[0],
        "name": row[1],
        "description": row[2],
        "emoji": row[3],
        "mode": row[4],
        "category_id": row[5],
        "parent_channel_id": row[6],
        "support_role_id": row[7],
        "log_channel_id": row[8],
        "ticket_limit": row[9],
        "save_transcripts": bool(row[10]),
        "questions": json.loads(row[11] or "[]"),
        "naming_prefix": row[12],
    }


def list_panels(bot: commands.Bot, guild_id: int) -> list[dict]:
    ensure_ticket_tables(bot, guild_id)
    cur = bot.get_db(guild_id).cursor()
    cur.execute("SELECT id FROM ticket_panels ORDER BY id ASC")
    return [p for (pid,) in cur.fetchall() if (p := get_panel(bot, guild_id, pid)) is not None]


def _row_to_ticket(row) -> dict:
    return {
        "id": row[0],
        "panel_id": row[1],
        "channel_id": row[2],
        "is_thread": bool(row[3]),
        "opener_id": row[4],
        "claimed_by": row[5],
        "priority": row[6],
        "status": row[7],
        "close_reason": row[8],
        "pending_close_reason": row[9],
        "closed_by": row[10],
        "created_at": row[11],
        "closed_at": row[12],
        "last_transcript_at": row[13],
        "notes_thread_id": row[14],
        "rating": row[15],
        "answers": json.loads(row[16] or "[]"),
        "request_close_at": row[17],
        "request_close_reason": row[18],
        "request_close_by": row[19],
    }


def get_ticket_by_channel(bot: commands.Bot, guild_id: int, channel_id: int) -> Optional[dict]:
    ensure_ticket_tables(bot, guild_id)
    cur = bot.get_db(guild_id).cursor()
    cur.execute(
        "SELECT id, panel_id, channel_id, is_thread, opener_id, claimed_by, priority, status, "
        "close_reason, pending_close_reason, closed_by, created_at, closed_at, last_transcript_at, "
        "notes_thread_id, rating, answers_json, request_close_at, request_close_reason, request_close_by "
        "FROM tickets WHERE channel_id = ?",
        (channel_id,),
    )
    row = cur.fetchone()
    return _row_to_ticket(row) if row else None


def get_ticket_by_id(bot: commands.Bot, guild_id: int, ticket_id: int) -> Optional[dict]:
    ensure_ticket_tables(bot, guild_id)
    cur = bot.get_db(guild_id).cursor()
    cur.execute(
        "SELECT id, panel_id, channel_id, is_thread, opener_id, claimed_by, priority, status, "
        "close_reason, pending_close_reason, closed_by, created_at, closed_at, last_transcript_at, "
        "notes_thread_id, rating, answers_json, request_close_at, request_close_reason, request_close_by "
        "FROM tickets WHERE id = ?",
        (ticket_id,),
    )
    row = cur.fetchone()
    return _row_to_ticket(row) if row else None


async def build_transcript_bytes(
    channel: discord.abc.Messageable,
    ticket: dict,
    panel_name: str,
    guild_name: str,
) -> tuple[str, bytes]:
    messages: list[discord.Message] = []
    async for msg in channel.history(limit=MAX_TRANSCRIPT_MESSAGES, oldest_first=True):
        messages.append(msg)

    rows_html = []
    for msg in messages:
        ts = msg.created_at.strftime("%Y-%m-%d %H:%M UTC")
        author = html.escape(f"{msg.author} ({msg.author.id})")
        body = html.escape(msg.content).replace("\n", "<br>") if msg.content else ""

        attachments = "".join(
            f'<div class="att"><a href="{html.escape(a.url, quote=True)}" target="_blank" rel="noopener noreferrer">'
            f"📎 {html.escape(a.filename)}</a></div>"
            for a in msg.attachments
            if a.url.startswith(("http://", "https://"))
        )

        embed_blocks = []
        for e in msg.embeds:
            title_html = f"<strong>{html.escape(e.title)}</strong>" if e.title else ""
            desc_html = (
                f'<div>{html.escape(e.description).replace(chr(10), "<br>")}</div>'
                if e.description
                else ""
            )
            fields_html = "".join(
                f'<div class="field"><em>{html.escape(f.name)}:</em> '
                f'{html.escape(f.value).replace(chr(10), "<br>")}</div>'
                for f in e.fields
            )
            if title_html or desc_html or fields_html:
                embed_blocks.append(f'<div class="emb">{title_html}{desc_html}{fields_html}</div>')

        rows_html.append(
            f'<div class="msg"><div class="meta"><span class="author">{author}</span>'
            f'<span class="time">{ts}</span></div>'
            f'<div class="body">{body}{"".join(embed_blocks)}{attachments}</div></div>'
        )

    doc = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>Ticket #{ticket['id']} — {html.escape(guild_name)}</title>
<style>
body{{background:#1e1f22;color:#dbdee1;font-family:system-ui,sans-serif;max-width:900px;margin:24px auto;padding:0 16px}}
h1{{margin:0 0 6px;color:#fff}} .sub{{color:#949ba4;margin-bottom:20px;font-size:14px}}
.msg{{background:#2b2d31;border-radius:8px;padding:12px 14px;margin-bottom:10px}}
.meta{{display:flex;justify-content:space-between;font-size:13px;margin-bottom:6px;gap:12px}}
.author{{color:#fff;font-weight:600}} .time{{color:#949ba4;white-space:nowrap}}
.body{{line-height:1.45;word-break:break-word}}
.emb{{background:#1e1f22;border-left:3px solid #5865f2;padding:8px 10px;margin-top:6px;border-radius:4px}}
.field{{margin-top:4px;font-size:13px}}
.att a{{color:#00a8fc;text-decoration:none;display:inline-block;margin-top:4px}}
</style></head><body>
<h1>Ticket #{ticket['id']} — {html.escape(panel_name)}</h1>
<div class="sub">Server: {html.escape(guild_name)} | Opened by: {ticket['opener_id']} | Priority: {html.escape(ticket['priority'])} | Messages: {len(messages)}</div>
{"".join(rows_html) or "<p>No messages recorded.</p>"}
</body></html>"""

    return f"transcript-ticket-{ticket['id']}.html", doc.encode("utf-8")


async def generate_html_transcript(
    channel: discord.abc.Messageable,
    ticket: dict,
    panel_name: str,
    guild_name: str,
) -> discord.File:
    filename, raw_bytes = await build_transcript_bytes(channel, ticket, panel_name, guild_name)
    return discord.File(io.BytesIO(raw_bytes), filename=filename)


def build_ticket_control_view(ticket_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(TicketControlButton("claim", ticket_id))
    view.add_item(TicketControlButton("unclaim", ticket_id))
    view.add_item(TicketControlButton("notes", ticket_id))
    view.add_item(TicketControlButton("transcript", ticket_id))
    view.add_item(TicketControlButton("close", ticket_id))
    return view


def build_rating_view(guild_id: int, ticket_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for stars in range(1, 6):
        view.add_item(TicketRateButton(guild_id, ticket_id, stars))
    return view


def build_close_confirm_view(ticket_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(TicketCloseConfirmButton(ticket_id))
    view.add_item(TicketCloseCancelButton(ticket_id))
    return view


def build_ticket_info_embed(ticket: dict, panel: dict) -> discord.Embed:
    claimed = f"<@{ticket['claimed_by']}>" if ticket["claimed_by"] else "Unclaimed"
    embed = discord.Embed(
        title=f"{panel['emoji']} Ticket #{ticket['id']} — {panel['name']}",
        color=EMBED_COLOR,
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name="Opened By", value=f"<@{ticket['opener_id']}>", inline=True)
    embed.add_field(name="Claimed By", value=claimed, inline=True)
    embed.add_field(name="Priority", value=PRIORITY_BADGES.get(ticket["priority"], ticket["priority"]), inline=True)
    if ticket["answers"]:
        qa = "\n\n".join(f"**{q}**\n{a or '—'}" for q, a in ticket["answers"])
        embed.add_field(name="Submitted Form", value=qa[:1024], inline=False)
    embed.set_footer(text=f"Ticket ID: {ticket['id']} • Panel ID: {panel['id']}")
    return embed


async def refresh_statusboards(bot: commands.Bot, guild: discord.Guild) -> None:
    ensure_ticket_tables(bot, guild.id)
    conn = bot.get_db(guild.id)
    cur = conn.cursor()
    cur.execute("SELECT channel_id, message_id FROM ticket_statusboards")
    boards = cur.fetchall()
    if not boards:
        return

    cur.execute("SELECT COUNT(*) FROM tickets WHERE status = 'open'")
    open_count = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM tickets WHERE status = 'open' AND claimed_by IS NOT NULL")
    claimed_count = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM tickets WHERE status = 'closed'")
    closed_count = cur.fetchone()[0]

    panels = list_panels(bot, guild.id)
    panel_lines = []
    for p in panels[:15]:
        cur.execute("SELECT COUNT(*) FROM tickets WHERE status = 'open' AND panel_id = ?", (p["id"],))
        cnt = cur.fetchone()[0]
        panel_lines.append(f"{p['emoji']} **{p['name']}**: `{cnt}` open")

    embed = discord.Embed(
        title=f"Live Ticket Status Board • {guild.name}",
        color=EMBED_COLOR,
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name="Open", value=f"**{open_count}**", inline=True)
    embed.add_field(name="Claimed", value=f"**{claimed_count}**", inline=True)
    embed.add_field(name="Unclaimed", value=f"**{max(0, open_count - claimed_count)}**", inline=True)
    embed.add_field(name="Closed Total", value=f"**{closed_count}**", inline=True)
    if panel_lines:
        embed.add_field(name="By Panel", value="\n".join(panel_lines), inline=False)

    stale_channels = []
    for cid, mid in boards:
        ch = guild.get_channel(cid)
        if not isinstance(ch, discord.TextChannel):
            stale_channels.append(cid)
            continue
        try:
            msg = await ch.fetch_message(mid)
            await msg.edit(embed=embed)
        except discord.NotFound:
            stale_channels.append(cid)
        except (discord.Forbidden, discord.HTTPException):
            continue

    if stale_channels:
        conn.executemany("DELETE FROM ticket_statusboards WHERE channel_id = ?", [(c,) for c in stale_channels])
        conn.commit()


async def open_ticket(
    bot: commands.Bot,
    guild: discord.Guild,
    panel: dict,
    opener: discord.Member,
    answers: list[list[str]] | None = None,
    context_note: Optional[str] = None,
    fallback_channel: Optional[discord.TextChannel] = None,
) -> tuple[bool, str, Optional[discord.abc.Messageable]]:
    ensure_ticket_tables(bot, guild.id)
    cog = bot.get_cog("Tickets")
    open_key = (guild.id, panel["id"], opener.id)
    if cog and open_key in cog.opening_tickets:
        return False, "Your ticket is already being created — please wait.", None
    if cog:
        cog.opening_tickets.add(open_key)

    try:
        conn = bot.get_db(guild.id)
        cur = conn.cursor()

        cur.execute(
            "SELECT COUNT(*) FROM tickets WHERE panel_id = ? AND opener_id = ? AND status = 'open'",
            (panel["id"], opener.id),
        )
        existing_open = cur.fetchone()[0]
        if existing_open >= panel["ticket_limit"]:
            return (
                False,
                f"You already have **{existing_open}** open ticket(s) in **{panel['name']}** (limit: {panel['ticket_limit']}).",
                None,
            )

        support_role = guild.get_role(panel["support_role_id"]) if panel["support_role_id"] else None
        cur.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM tickets")
        next_num = cur.fetchone()[0]
        ch_name = f"{slugify(panel['naming_prefix'], 16)}-{next_num}-{slugify(opener.name, 12)}"[:95]

        is_thread = panel["mode"] == "thread"
        created_target = None

        try:
            if is_thread:
                parent_id = panel["parent_channel_id"] or (fallback_channel.id if fallback_channel else None)
                parent = guild.get_channel(parent_id) if parent_id else None
                if not isinstance(parent, discord.TextChannel):
                    return False, "Thread-mode panel needs a valid parent text channel.", None
                thread = await parent.create_thread(
                    name=ch_name,
                    type=discord.ChannelType.private_thread,
                    auto_archive_duration=1440,
                    invitable=False,
                    reason=f"Ticket #{next_num} opened by {opener}",
                )
                await thread.add_user(opener)
                created_target = thread
            else:
                category = guild.get_channel(panel["category_id"]) if panel["category_id"] else None
                if category is not None and not isinstance(category, discord.CategoryChannel):
                    category = None
                overwrites = {
                    guild.default_role: discord.PermissionOverwrite(view_channel=False),
                    opener: discord.PermissionOverwrite(
                        view_channel=True,
                        send_messages=True,
                        read_message_history=True,
                        attach_files=True,
                        embed_links=True,
                    ),
                }
                if guild.me:
                    overwrites[guild.me] = discord.PermissionOverwrite(
                        view_channel=True,
                        send_messages=True,
                        read_message_history=True,
                        manage_channels=True,
                        manage_messages=True,
                        manage_threads=True,
                        attach_files=True,
                    )
                if support_role:
                    overwrites[support_role] = discord.PermissionOverwrite(
                        view_channel=True,
                        send_messages=True,
                        read_message_history=True,
                        attach_files=True,
                        embed_links=True,
                    )
                created_target = await guild.create_text_channel(
                    name=ch_name,
                    category=category,
                    overwrites=overwrites,
                    topic=f"Ticket #{next_num} | Panel: {panel['name']} | Opener: {opener.id}",
                    reason=f"Ticket #{next_num} opened by {opener}",
                )
        except discord.HTTPException as exc:
            if is_thread:
                return (
                    False,
                    f"Could not create private thread ({exc}). Discord usually ties private threads to Boost Level 2 "
                    "and `Create Private Threads` permission — switch this panel to `channel` mode if needed.",
                    None,
                )
            return False, f"Could not create ticket channel: {exc}", None

        now = discord.utils.utcnow().isoformat()
        cur.execute(
            "INSERT INTO tickets (panel_id, channel_id, is_thread, opener_id, priority, status, created_at, answers_json) "
            "VALUES (?, ?, ?, ?, 'medium', 'open', ?, ?)",
            (panel["id"], created_target.id, int(is_thread), opener.id, now, json.dumps(answers or [])),
        )
        ticket_id = cur.lastrowid
        conn.commit()

        ticket = get_ticket_by_id(bot, guild.id, ticket_id)
        pings = opener.mention + (f" {support_role.mention}" if support_role else "")
        embed = build_ticket_info_embed(ticket, panel)
        if context_note:
            embed.description = context_note[:2000]
        try:
            await created_target.send(
                content=pings,
                embed=embed,
                view=build_ticket_control_view(ticket_id),
                allowed_mentions=discord.AllowedMentions(users=True, roles=True, everyone=False),
            )
        except (discord.Forbidden, discord.HTTPException):
            pass

        if panel["log_channel_id"]:
            log_ch = guild.get_channel(panel["log_channel_id"])
            if isinstance(log_ch, discord.TextChannel):
                try:
                    await log_ch.send(
                        embed=discord.Embed(
                            title=f"Ticket #{ticket_id} Opened",
                            description=(
                                f"**Panel:** {panel['name']}\n"
                                f"**Opened by:** {opener.mention}\n"
                                f"**Channel:** {created_target.mention}"
                            ),
                            color=EMBED_COLOR,
                            timestamp=discord.utils.utcnow(),
                        )
                    )
                except (discord.Forbidden, discord.HTTPException):
                    pass

        await refresh_statusboards(bot, guild)
        return True, f"Opened ticket: {created_target.mention}", created_target
    finally:
        if cog:
            cog.opening_tickets.discard(open_key)


async def close_ticket(
    bot: commands.Bot,
    guild: discord.Guild,
    ticket_id: int,
    closed_by_id: int,
    reason: str = "Resolved",
) -> tuple[bool, str]:
    cog = bot.get_cog("Tickets")
    close_key = (guild.id, ticket_id)
    if cog and close_key in cog.closing_tickets:
        return False, "This ticket is already being closed."
    if cog:
        cog.closing_tickets.add(close_key)

    try:
        ticket = get_ticket_by_id(bot, guild.id, ticket_id)
        if not ticket or ticket["status"] == "closed":
            return False, "This ticket is already closed."

        panel = get_panel(bot, guild.id, ticket["panel_id"]) or {
            "id": ticket["panel_id"],
            "name": "Deleted Panel",
            "log_channel_id": None,
            "save_transcripts": True,
        }
        channel = guild.get_channel_or_thread(ticket["channel_id"])
        reason_clean = (reason or "Resolved").strip()[:200]

        transcript_bytes: Optional[tuple[str, bytes]] = None
        if panel["save_transcripts"] and channel is not None:
            try:
                transcript_bytes = await build_transcript_bytes(channel, ticket, panel["name"], guild.name)
            except (discord.Forbidden, discord.HTTPException):
                transcript_bytes = None

        conn = bot.get_db(guild.id)
        cur = conn.execute(
            "UPDATE tickets SET status='closed', close_reason=?, pending_close_reason=NULL, "
            "closed_by=?, closed_at=?, request_close_at=NULL WHERE id=? AND status='open'",
            (reason_clean, closed_by_id, discord.utils.utcnow().isoformat(), ticket_id),
        )
        if cur.rowcount == 0:
            return False, "This ticket is already closed."
        conn.commit()

        if cog:
            for k in [k for k in cog.pending_close_reasons if k[0] == guild.id and k[1] == ticket_id]:
                cog.pending_close_reasons.pop(k, None)

        # Log to panel log channel
        if panel["log_channel_id"]:
            log_ch = guild.get_channel(panel["log_channel_id"])
            if isinstance(log_ch, discord.TextChannel):
                log_embed = discord.Embed(
                    title=f"Ticket #{ticket_id} Closed",
                    description=(
                        f"**Panel:** {panel['name']}\n"
                        f"**Opened by:** <@{ticket['opener_id']}>\n"
                        f"**Closed by:** <@{closed_by_id}>\n"
                        f"**Reason:** {reason_clean}"
                    ),
                    color=EMBED_COLOR,
                    timestamp=discord.utils.utcnow(),
                )
                try:
                    if transcript_bytes:
                        await log_ch.send(
                            embed=log_embed,
                            file=discord.File(io.BytesIO(transcript_bytes[1]), filename=transcript_bytes[0]),
                        )
                    else:
                        await log_ch.send(embed=log_embed)
                except (discord.Forbidden, discord.HTTPException):
                    pass

        # DM opener with transcript + 1-5 star rating buttons
        opener_user = bot.get_user(ticket["opener_id"])
        if opener_user is None:
            try:
                opener_user = await bot.fetch_user(ticket["opener_id"])
            except (discord.NotFound, discord.HTTPException):
                opener_user = None
        if opener_user is not None:
            dm_embed = discord.Embed(
                title=f"Ticket #{ticket_id} Closed • {guild.name}",
                description=f"**Panel:** {panel['name']}\n**Reason:** {reason_clean}\n\nHow would you rate our support?",
                color=EMBED_COLOR,
                timestamp=discord.utils.utcnow(),
            )
            try:
                kwargs = {"embed": dm_embed, "view": build_rating_view(guild.id, ticket_id)}
                if transcript_bytes:
                    kwargs["file"] = discord.File(io.BytesIO(transcript_bytes[1]), filename=transcript_bytes[0])
                await opener_user.send(**kwargs)
            except (discord.Forbidden, discord.HTTPException):
                pass

        await refresh_statusboards(bot, guild)

        if channel is not None:
            try:
                await channel.send(f"🔒 Closing ticket in 3 seconds… (Reason: {reason_clean})")
            except (discord.Forbidden, discord.HTTPException):
                pass
            await asyncio.sleep(3)
            try:
                await channel.delete(reason=f"Ticket #{ticket_id} closed by {closed_by_id}")
            except (discord.Forbidden, discord.HTTPException):
                pass

        return True, f"Ticket **#{ticket_id}** closed."
    finally:
        if cog:
            cog.closing_tickets.discard(close_key)


# ================= MODALS =================
class TicketIntakeModal(discord.ui.Modal):
    def __init__(self, guild_id: int, panel: dict, context_note: Optional[str] = None):
        super().__init__(title=panel["name"][:45], timeout=300)
        self.guild_id = guild_id
        self.panel_id = panel["id"]
        self.questions = panel["questions"][:5]
        self.context_note = context_note
        self.inputs: list[discord.ui.TextInput] = []
        for q in self.questions:
            ti = discord.ui.TextInput(
                label=q[:45],
                placeholder=(q[:100] if len(q) > 45 else "Enter your answer…"),
                style=discord.TextStyle.paragraph,
                required=True,
                max_length=500,
            )
            self.inputs.append(ti)
            self.add_item(ti)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        guild = interaction.client.get_guild(self.guild_id)
        if not guild:
            await interaction.followup.send("Server not found.", ephemeral=True)
            return
        member = guild.get_member(interaction.user.id)
        panel = get_panel(interaction.client, guild.id, self.panel_id)
        if not member or not panel:
            await interaction.followup.send("Panel no longer exists.", ephemeral=True)
            return
        answers = [[q, inp.value.strip()] for q, inp in zip(self.questions, self.inputs)]
        fallback = interaction.channel if isinstance(interaction.channel, discord.TextChannel) else None
        ok, msg, _ = await open_ticket(
            interaction.client,
            guild,
            panel,
            member,
            answers=answers,
            context_note=self.context_note,
            fallback_channel=fallback,
        )
        await interaction.followup.send(msg if ok else f"❌ {msg}", ephemeral=True)


class TicketCloseReasonModal(discord.ui.Modal, title="Close Ticket"):
    reason = discord.ui.TextInput(
        label="Reason (optional)",
        placeholder="Resolved, duplicate, inactive...",
        required=False,
        max_length=200,
    )

    def __init__(self, ticket_id: int):
        super().__init__(timeout=180)
        self.ticket_id = ticket_id

    async def on_submit(self, interaction: discord.Interaction):
        if not interaction.guild:
            return
        reason_text = self.reason.value.strip() or "Resolved"
        cog = interaction.client.get_cog("Tickets")
        if cog:
            cog.pending_close_reasons[(interaction.guild.id, self.ticket_id, interaction.user.id)] = reason_text
        conn = interaction.client.get_db(interaction.guild.id)
        conn.execute("UPDATE tickets SET pending_close_reason = ? WHERE id = ?", (reason_text, self.ticket_id))
        conn.commit()
        await interaction.response.send_message(
            f"Confirm closing ticket **#{self.ticket_id}**?\nReason: *{reason_text}*",
            view=build_close_confirm_view(self.ticket_id),
            ephemeral=True,
        )


# ================= PERSISTENT DYNAMIC ITEMS =================
class TicketOpenButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"tky:open:(?P<panel_id>\d+)",
):
    def __init__(self, panel_id: int, label: str = "Open Ticket", emoji: Optional[str] = "🎫"):
        super().__init__(
            discord.ui.Button(
                label=label[:80],
                emoji=sanitize_emoji(emoji) if emoji else None,
                style=discord.ButtonStyle.primary,
                custom_id=f"tky:open:{panel_id}",
            )
        )
        self.panel_id = panel_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /):
        return cls(
            int(match["panel_id"]),
            label=item.label or "Open Ticket",
            emoji=str(item.emoji) if item.emoji else None,
        )

    async def callback(self, interaction: discord.Interaction):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("Run this inside a server.", ephemeral=True)
            return
        panel = get_panel(interaction.client, interaction.guild.id, self.panel_id)
        if not panel:
            await interaction.response.send_message("This ticket panel was deleted.", ephemeral=True)
            return
        if panel["questions"]:
            await interaction.response.send_modal(TicketIntakeModal(interaction.guild.id, panel))
            return
        await interaction.response.defer(ephemeral=True)
        fallback = interaction.channel if isinstance(interaction.channel, discord.TextChannel) else None
        ok, msg, _ = await open_ticket(
            interaction.client,
            interaction.guild,
            panel,
            interaction.user,
            fallback_channel=fallback,
        )
        await interaction.followup.send(msg if ok else f"❌ {msg}", ephemeral=True)


class TicketRequestOpenButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"tky:reqopen:(?P<guild_id>\d+):(?P<panel_id>\d+)",
):
    def __init__(self, guild_id: int, panel_id: int):
        super().__init__(
            discord.ui.Button(
                label="Open Requested Ticket",
                emoji="🎫",
                style=discord.ButtonStyle.success,
                custom_id=f"tky:reqopen:{guild_id}:{panel_id}",
            )
        )
        self.guild_id = guild_id
        self.panel_id = panel_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /):
        return cls(int(match["guild_id"]), int(match["panel_id"]))

    async def callback(self, interaction: discord.Interaction):
        guild = interaction.client.get_guild(self.guild_id)
        if not guild:
            await interaction.response.send_message("Server unavailable.", ephemeral=True)
            return
        member = guild.get_member(interaction.user.id)
        panel = get_panel(interaction.client, guild.id, self.panel_id)
        if not member or not panel:
            await interaction.response.send_message("You must be in the server and the panel must exist.", ephemeral=True)
            return
        if panel["questions"]:
            await interaction.response.send_modal(TicketIntakeModal(guild.id, panel))
            return
        await interaction.response.defer(ephemeral=True)
        ok, msg, _ = await open_ticket(interaction.client, guild, panel, member)
        await interaction.followup.send(msg if ok else f"❌ {msg}", ephemeral=True)


class TicketControlButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"tky:act:(?P<action>claim|unclaim|close|notes|transcript):(?P<ticket_id>\d+)",
):
    META = {
        "claim": ("Claim", "🙋", discord.ButtonStyle.success),
        "unclaim": ("Unclaim", "↩️", discord.ButtonStyle.secondary),
        "notes": ("Staff Notes", "📝", discord.ButtonStyle.secondary),
        "transcript": ("Transcript", "📄", discord.ButtonStyle.primary),
        "close": ("Close", "🔒", discord.ButtonStyle.danger),
    }

    def __init__(self, action: str, ticket_id: int):
        label, emoji, style = self.META[action]
        super().__init__(
            discord.ui.Button(
                label=label,
                emoji=emoji,
                style=style,
                custom_id=f"tky:act:{action}:{ticket_id}",
            )
        )
        self.action = action
        self.ticket_id = ticket_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /):
        return cls(match["action"], int(match["ticket_id"]))

    async def callback(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return
        ticket = get_ticket_by_id(interaction.client, guild.id, self.ticket_id)
        if not ticket or ticket["status"] != "open":
            await interaction.response.send_message("Ticket is already closed.", ephemeral=True)
            return
        panel = get_panel(interaction.client, guild.id, ticket["panel_id"])
        staff = is_ticket_staff(guild, interaction.user, panel["support_role_id"] if panel else None)

        if self.action == "close":
            if interaction.user.id != ticket["opener_id"] and not staff:
                await interaction.response.send_message(
                    "Only the ticket opener or staff can close this ticket.",
                    ephemeral=True,
                )
                return
            await interaction.response.send_modal(TicketCloseReasonModal(self.ticket_id))
            return

        if not staff:
            await interaction.response.send_message("Only ticket staff can use this button.", ephemeral=True)
            return

        conn = interaction.client.get_db(guild.id)
        if self.action == "claim":
            cur = conn.execute(
                "UPDATE tickets SET claimed_by=? WHERE id=? AND status='open' AND claimed_by IS NULL",
                (interaction.user.id, self.ticket_id),
            )
            conn.commit()
            if cur.rowcount == 0:
                latest = get_ticket_by_id(interaction.client, guild.id, self.ticket_id)
                holder = f"<@{latest['claimed_by']}>" if latest and latest["claimed_by"] else "another staff member"
                await interaction.response.send_message(f"Already claimed by {holder}.", ephemeral=True)
                return
            await refresh_statusboards(interaction.client, guild)
            await interaction.response.send_message(f"✅ {interaction.user.mention} claimed this ticket.")
        elif self.action == "unclaim":
            conn.execute("UPDATE tickets SET claimed_by=NULL WHERE id=?", (self.ticket_id,))
            conn.commit()
            await refresh_statusboards(interaction.client, guild)
            await interaction.response.send_message(f"↩️ {interaction.user.mention} released this ticket back to staff.")
        elif self.action == "notes":
            if ticket["is_thread"] or not isinstance(interaction.channel, discord.TextChannel):
                await interaction.response.send_message(
                    "Notes threads are only supported on channel-mode tickets.",
                    ephemeral=True,
                )
                return
            if ticket["notes_thread_id"]:
                existing = guild.get_thread(ticket["notes_thread_id"])
                if existing:
                    await interaction.response.send_message(f"Staff notes thread: {existing.mention}", ephemeral=True)
                    return
            await interaction.response.defer(ephemeral=True)
            try:
                note_thread = await interaction.channel.create_thread(
                    name=f"staff-notes-{self.ticket_id}",
                    type=discord.ChannelType.private_thread,
                    invitable=False,
                    auto_archive_duration=1440,
                )
                await note_thread.add_user(interaction.user)
                conn.execute("UPDATE tickets SET notes_thread_id=? WHERE id=?", (note_thread.id, self.ticket_id))
                conn.commit()
                await note_thread.send("Private staff notes thread — the ticket opener cannot see messages here.")
                await interaction.followup.send(f"Created staff notes thread: {note_thread.mention}", ephemeral=True)
            except discord.HTTPException as exc:
                await interaction.followup.send(f"Could not create private notes thread: {exc}", ephemeral=True)
        elif self.action == "transcript":
            now = time.time()
            rem = int(TRANSCRIPT_COOLDOWN_SEC - (now - ticket["last_transcript_at"]))
            if rem > 0:
                await interaction.response.send_message(
                    f"⏳ Transcript cooldown active — try again in **{rem // 60}m {rem % 60}s**.",
                    ephemeral=True,
                )
                return
            await interaction.response.defer(ephemeral=True)
            try:
                t_file = await generate_html_transcript(
                    interaction.channel,
                    ticket,
                    panel["name"] if panel else "Ticket",
                    guild.name,
                )
            except (discord.Forbidden, discord.HTTPException) as exc:
                await interaction.followup.send(f"❌ Could not generate transcript: {exc}", ephemeral=True)
                return
            conn.execute("UPDATE tickets SET last_transcript_at=? WHERE id=?", (now, self.ticket_id))
            conn.commit()
            await interaction.followup.send(
                content=f"📄 Transcript saved for Ticket **#{self.ticket_id}**:",
                file=t_file,
                ephemeral=True,
            )


class TicketCloseConfirmButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"tky:closeok:(?P<ticket_id>\d+)",
):
    def __init__(self, ticket_id: int):
        super().__init__(
            discord.ui.Button(
                label="Confirm Close",
                style=discord.ButtonStyle.danger,
                custom_id=f"tky:closeok:{ticket_id}",
            )
        )
        self.ticket_id = ticket_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /):
        return cls(int(match["ticket_id"]))

    async def callback(self, interaction: discord.Interaction):
        if not interaction.guild:
            return
        await interaction.response.defer(ephemeral=True)
        ticket = get_ticket_by_id(interaction.client, interaction.guild.id, self.ticket_id)
        if not ticket or ticket["status"] != "open":
            await interaction.followup.send("This ticket is already closed.", ephemeral=True)
            return
        panel = get_panel(interaction.client, interaction.guild.id, ticket["panel_id"])
        if interaction.user.id != ticket["opener_id"] and not is_ticket_staff(
            interaction.guild, interaction.user, panel["support_role_id"] if panel else None
        ):
            await interaction.followup.send("Only the ticket opener or staff can close this ticket.", ephemeral=True)
            return

        cog = interaction.client.get_cog("Tickets")
        reason = (
            (cog.pending_close_reasons.pop((interaction.guild.id, self.ticket_id, interaction.user.id), None) if cog else None)
            or ticket["pending_close_reason"]
            or "Resolved"
        )
        await interaction.followup.send(f"🔒 Closing Ticket **#{self.ticket_id}**…", ephemeral=True)
        ok, msg = await close_ticket(interaction.client, interaction.guild, self.ticket_id, interaction.user.id, reason)
        if not ok:
            try:
                await interaction.followup.send(f"❌ {msg}", ephemeral=True)
            except (discord.NotFound, discord.HTTPException):
                pass


class TicketCloseCancelButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"tky:closecancel:(?P<ticket_id>\d+)",
):
    def __init__(self, ticket_id: int):
        super().__init__(
            discord.ui.Button(
                label="Cancel",
                style=discord.ButtonStyle.secondary,
                custom_id=f"tky:closecancel:{ticket_id}",
            )
        )
        self.ticket_id = ticket_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /):
        return cls(int(match["ticket_id"]))

    async def callback(self, interaction: discord.Interaction):
        if not interaction.guild:
            return
        cog = interaction.client.get_cog("Tickets")
        if cog:
            cog.pending_close_reasons.pop((interaction.guild.id, self.ticket_id, interaction.user.id), None)
        conn = interaction.client.get_db(interaction.guild.id)
        conn.execute("UPDATE tickets SET pending_close_reason=NULL WHERE id=?", (self.ticket_id,))
        conn.commit()
        await interaction.response.edit_message(content="Close cancelled.", view=None)


class TicketReqCloseButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"tky:rc:(?P<choice>accept|cancel):(?P<ticket_id>\d+)",
):
    def __init__(self, choice: str, ticket_id: int):
        super().__init__(
            discord.ui.Button(
                label="Accept & Close" if choice == "accept" else "Keep Open",
                style=discord.ButtonStyle.danger if choice == "accept" else discord.ButtonStyle.secondary,
                custom_id=f"tky:rc:{choice}:{ticket_id}",
            )
        )
        self.choice = choice
        self.ticket_id = ticket_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /):
        return cls(match["choice"], int(match["ticket_id"]))

    async def callback(self, interaction: discord.Interaction):
        if not interaction.guild:
            return
        ticket = get_ticket_by_id(interaction.client, interaction.guild.id, self.ticket_id)
        if not ticket or ticket["status"] != "open":
            await interaction.response.send_message("Ticket is already closed.", ephemeral=True)
            return
        panel = get_panel(interaction.client, interaction.guild.id, ticket["panel_id"])
        is_allowed = interaction.user.id == ticket["opener_id"] or is_ticket_staff(
            interaction.guild, interaction.user, panel["support_role_id"] if panel else None
        )
        if not is_allowed:
            await interaction.response.send_message("Only the ticket opener or staff can respond.", ephemeral=True)
            return
        if self.choice == "accept":
            if interaction.user.id != ticket["opener_id"]:
                await interaction.response.send_message(
                    "Only the ticket opener can accept a close request (use `/ticket close` directly).",
                    ephemeral=True,
                )
                return
            await interaction.response.defer(ephemeral=True)
            await interaction.followup.send(f"🔒 Closing Ticket **#{self.ticket_id}**…", ephemeral=True)
            ok, msg = await close_ticket(
                interaction.client,
                interaction.guild,
                self.ticket_id,
                interaction.user.id,
                ticket["request_close_reason"] or "Close request accepted",
            )
            if not ok:
                try:
                    await interaction.followup.send(f"❌ {msg}", ephemeral=True)
                except (discord.NotFound, discord.HTTPException):
                    pass
        else:
            conn = interaction.client.get_db(interaction.guild.id)
            conn.execute(
                "UPDATE tickets SET request_close_at=NULL, request_close_reason=NULL, request_close_by=NULL WHERE id=?",
                (self.ticket_id,),
            )
            conn.commit()
            await interaction.response.edit_message(
                content=f"Close request cancelled by {interaction.user.mention}.",
                view=None,
            )


class TicketRateButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"tky:rate:(?P<guild_id>\d+):(?P<ticket_id>\d+):(?P<stars>[1-5])",
):
    def __init__(self, guild_id: int, ticket_id: int, stars: int):
        super().__init__(
            discord.ui.Button(
                label=f"{stars}⭐",
                style=discord.ButtonStyle.secondary,
                custom_id=f"tky:rate:{guild_id}:{ticket_id}:{stars}",
            )
        )
        self.guild_id = guild_id
        self.ticket_id = ticket_id
        self.stars = stars

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /):
        return cls(int(match["guild_id"]), int(match["ticket_id"]), int(match["stars"]))

    async def callback(self, interaction: discord.Interaction):
        ticket = get_ticket_by_id(interaction.client, self.guild_id, self.ticket_id)
        if not ticket:
            await interaction.response.send_message("Ticket record not found.", ephemeral=True)
            return
        if interaction.user.id != ticket["opener_id"]:
            await interaction.response.send_message("Only the ticket opener can rate this ticket.", ephemeral=True)
            return
        conn = interaction.client.get_db(self.guild_id)
        cur = conn.execute(
            "UPDATE tickets SET rating=? WHERE id=? AND rating IS NULL",
            (self.stars, self.ticket_id),
        )
        conn.commit()
        if cur.rowcount == 0:
            latest = get_ticket_by_id(interaction.client, self.guild_id, self.ticket_id)
            prev = latest["rating"] if latest else self.stars
            await interaction.response.send_message(f"You already rated this ticket **{prev}⭐**.", ephemeral=True)
            return
        await interaction.response.edit_message(view=None)
        await interaction.followup.send(f"Thanks! Recorded your rating: **{self.stars}⭐**.", ephemeral=True)


# ================= DROPDOWN & EPHEMERAL VIEWS =================
class PanelDropdownView(discord.ui.View):
    def __init__(
        self,
        bot: commands.Bot,
        panels: list[dict],
        custom_id: str = "tky:panel_select",
        timeout: Optional[float] = None,
    ):
        super().__init__(timeout=timeout)
        self.bot = bot
        options = [
            discord.SelectOption(
                label=p["name"][:100],
                value=str(p["id"]),
                description=(p["description"][:100] or None),
                emoji=sanitize_emoji(p["emoji"]) if p["emoji"] else None,
            )
            for p in panels[:25]
        ]
        sel = discord.ui.Select(placeholder="Select a ticket category…", options=options, custom_id=custom_id)
        sel.callback = self.on_select
        self.add_item(sel)

    async def on_select(self, interaction: discord.Interaction):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return
        panel_id = int(interaction.data["values"][0])
        panel = get_panel(self.bot, interaction.guild.id, panel_id)
        if not panel:
            await interaction.response.send_message("That panel no longer exists.", ephemeral=True)
            return
        if panel["questions"]:
            await interaction.response.send_modal(TicketIntakeModal(interaction.guild.id, panel))
            return
        await interaction.response.defer(ephemeral=True)
        fallback = interaction.channel if isinstance(interaction.channel, discord.TextChannel) else None
        ok, msg, _ = await open_ticket(self.bot, interaction.guild, panel, interaction.user, fallback_channel=fallback)
        await interaction.followup.send(msg if ok else f"❌ {msg}", ephemeral=True)


class MessageToTicketSelectView(discord.ui.View):
    def __init__(self, bot: commands.Bot, panels: list[dict], target_member: discord.Member, quote_text: str):
        super().__init__(timeout=120)
        self.bot = bot
        self.target_member = target_member
        self.quote_text = quote_text
        options = [
            discord.SelectOption(
                label=p["name"][:100],
                value=str(p["id"]),
                description=(p["description"][:100] or None),
                emoji=sanitize_emoji(p["emoji"]) if p["emoji"] else None,
            )
            for p in panels[:25]
        ]
        sel = discord.ui.Select(placeholder="Pick a panel for this message…", options=options)
        sel.callback = self.on_select
        self.add_item(sel)

    async def on_select(self, interaction: discord.Interaction):
        if not interaction.guild:
            return
        await interaction.response.defer(ephemeral=True)
        panel_id = int(interaction.data["values"][0])
        panel = get_panel(self.bot, interaction.guild.id, panel_id)
        if not panel:
            await interaction.followup.send("Panel missing.", ephemeral=True)
            return
        fallback = interaction.channel if isinstance(interaction.channel, discord.TextChannel) else None
        ok, msg, _ = await open_ticket(
            self.bot,
            interaction.guild,
            panel,
            self.target_member,
            context_note=self.quote_text,
            fallback_channel=fallback,
        )
        await interaction.followup.send(msg if ok else f"❌ {msg}", ephemeral=True)


# ================= COG =================
class TicketsCog(commands.Cog, name="Tickets"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.opening_tickets: set[tuple[int, int, int]] = set()
        self.closing_tickets: set[tuple[int, int]] = set()
        self.pending_close_reasons: dict[tuple[int, int, int], str] = {}
        self._views_loaded = False

        self.ctx_msg = app_commands.ContextMenu(
            name="Create Ticket From Message",
            callback=self.create_ticket_from_message,
        )

        self.panel_group = app_commands.Group(
            name="panel",
            description="Create and send Tickety-style ticket panels",
            guild_only=True,
            default_permissions=discord.Permissions(manage_guild=True),
        )
        self.panel_group.command(name="create", description="Create a new ticket panel (max 25)")(self.panel_create)
        self.panel_group.command(name="list", description="List all ticket panels in this server")(self.panel_list)
        self.panel_group.command(name="delete", description="Delete a ticket panel by ID")(self.panel_delete)
        self.panel_group.command(name="send", description="Send a button or dropdown panel message")(self.panel_send)

        self.ticket_group = app_commands.Group(
            name="ticket",
            description="Manage tickets (claim, close, priority, transfer, transcript)",
            guild_only=True,
        )
        self.ticket_group.command(name="claim", description="Claim the current ticket")(self.t_claim)
        self.ticket_group.command(name="unclaim", description="Release your claim on this ticket")(self.t_unclaim)
        self.ticket_group.command(name="close", description="Close the current ticket with confirmation")(self.t_close)
        self.ticket_group.command(name="requestclose", description="Ask the opener to confirm closing")(self.t_requestclose)
        self.ticket_group.command(name="add", description="Add a member or role to this ticket")(self.t_add)
        self.ticket_group.command(name="remove", description="Remove a member or role from this ticket")(self.t_remove)
        self.ticket_group.command(name="info", description="Show details about this ticket")(self.t_info)
        self.ticket_group.command(name="priority", description="Set ticket priority (High/Medium/Low)")(self.t_priority)
        self.ticket_group.command(name="rename", description="Rename the current ticket channel/thread")(self.t_rename)
        self.ticket_group.command(name="move", description="Move a channel ticket into another category")(self.t_move)
        self.ticket_group.command(name="transfer", description="Transfer ticket to another panel")(self.t_transfer)
        self.ticket_group.command(name="notes", description="Open a private staff-only notes thread")(self.t_notes)
        self.ticket_group.command(name="transcript", description="Save an HTML transcript (15m cooldown)")(self.t_transcript)
        self.ticket_group.command(name="stats", description="View staff ticket stats and ratings")(self.t_stats)

        self._dynamic_items = (
            TicketOpenButton,
            TicketRequestOpenButton,
            TicketControlButton,
            TicketCloseConfirmButton,
            TicketCloseCancelButton,
            TicketReqCloseButton,
            TicketRateButton,
        )

    async def cog_load(self):
        self.bot.add_dynamic_items(*self._dynamic_items)
        self.bot.tree.add_command(self.panel_group)
        self.bot.tree.add_command(self.ticket_group)
        self.bot.tree.add_command(self.ctx_msg)
        if not self.requestclose_loop.is_running():
            self.requestclose_loop.start()

    async def cog_unload(self):
        if self.requestclose_loop.is_running():
            self.requestclose_loop.cancel()
        self.bot.remove_dynamic_items(*self._dynamic_items)
        self.bot.tree.remove_command(self.panel_group.name)
        self.bot.tree.remove_command(self.ticket_group.name)
        self.bot.tree.remove_command(self.ctx_msg.name, type=self.ctx_msg.type)

    @commands.Cog.listener()
    async def on_ready(self):
        if self._views_loaded:
            return
        self._views_loaded = True
        for guild in self.bot.guilds:
            ensure_ticket_tables(self.bot, guild.id)
            cur = self.bot.get_db(guild.id).cursor()
            cur.execute("SELECT message_id, panel_ids_json FROM ticket_dropdowns")
            for msg_id, raw_ids in cur.fetchall():
                pids = json.loads(raw_ids or "[]")
                panels = [p for pid in pids if (p := get_panel(self.bot, guild.id, pid)) is not None]
                if panels:
                    self.bot.add_view(PanelDropdownView(self.bot, panels), message_id=msg_id)

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild):
        self.opening_tickets = {k for k in self.opening_tickets if k[0] != guild.id}
        self.closing_tickets = {k for k in self.closing_tickets if k[0] != guild.id}
        self.pending_close_reasons = {
            k: v for k, v in self.pending_close_reasons.items() if k[0] != guild.id
        }

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        ensure_ticket_tables(self.bot, member.guild.id)
        cur = self.bot.get_db(member.guild.id).cursor()
        cur.execute("SELECT id FROM tickets WHERE opener_id=? AND status='open'", (member.id,))
        bot_id = self.bot.user.id if self.bot.user else 0
        for (tid,) in cur.fetchall():
            try:
                await close_ticket(self.bot, member.guild, tid, bot_id, "Ticket creator left the server")
            except Exception as exc:
                print(f"[{member.guild.id}] Auto-close on leave error ({tid}): {exc}")

    @tasks.loop(seconds=30)
    async def requestclose_loop(self):
        now = time.time()
        bot_id = self.bot.user.id if self.bot.user else 0
        for guild in self.bot.guilds:
            ensure_ticket_tables(self.bot, guild.id)
            cur = self.bot.get_db(guild.id).cursor()
            cur.execute(
                "SELECT id, request_close_by, request_close_reason FROM tickets "
                "WHERE status='open' AND request_close_at IS NOT NULL AND request_close_at <= ?",
                (now,),
            )
            for tid, by_id, reason in cur.fetchall():
                try:
                    await close_ticket(
                        self.bot,
                        guild,
                        tid,
                        by_id or bot_id,
                        reason or "Close request timed out",
                    )
                except Exception as exc:
                    print(f"[{guild.id}] Request-close timeout error ({tid}): {exc}")

    @requestclose_loop.before_loop
    async def before_rc_loop(self):
        await self.bot.wait_until_ready()

    # ----- Context menu -----
    async def create_ticket_from_message(self, interaction: discord.Interaction, message: discord.Message):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("Run this in a server.", ephemeral=True)
            return
        if not (interaction.user.guild_permissions.manage_channels or interaction.user.guild_permissions.manage_guild):
            await interaction.response.send_message("You need Manage Channels permission.", ephemeral=True)
            return
        target = interaction.guild.get_member(message.author.id)
        if not target or target.bot:
            await interaction.response.send_message("Cannot open a ticket for a bot or a user who left.", ephemeral=True)
            return
        panels = list_panels(self.bot, interaction.guild.id)
        if not panels:
            await interaction.response.send_message("Create a panel first with `/panel create`.", ephemeral=True)
            return
        quote = f"**Opened from message:** {message.jump_url}\n> {(message.content or '(attachment/embed)')[:800]}"
        await interaction.response.send_message(
            f"Select which panel to open for {target.mention}:",
            view=MessageToTicketSelectView(self.bot, panels, target, quote),
            ephemeral=True,
        )

    # ----- Top-level commands -----
    @app_commands.command(name="new", description="Open a new ticket from a private list of panels")
    @app_commands.guild_only()
    async def new_ticket(self, interaction: discord.Interaction):
        panels = list_panels(self.bot, interaction.guild.id)
        if not panels:
            await interaction.response.send_message("No ticket panels are configured yet.", ephemeral=True)
            return
        await interaction.response.send_message(
            "Choose a category below to open a ticket:",
            view=PanelDropdownView(self.bot, panels, custom_id=f"tky:new:{interaction.id}", timeout=180),
            ephemeral=True,
        )

    @app_commands.command(name="force-ticket", description="Open a ticket on a member's behalf (Staff)")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    async def force_ticket(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        panel_id: int,
        reason: str = "Opened by staff",
    ):
        panel = get_panel(self.bot, interaction.guild.id, panel_id)
        if not panel:
            await interaction.response.send_message("Panel ID not found.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        fallback = interaction.channel if isinstance(interaction.channel, discord.TextChannel) else None
        ok, msg, _ = await open_ticket(
            self.bot,
            interaction.guild,
            panel,
            member,
            context_note=f"**Force-opened by** {interaction.user.mention}\n**Reason:** {reason}",
            fallback_channel=fallback,
        )
        await interaction.followup.send(msg if ok else f"❌ {msg}", ephemeral=True)

    @app_commands.command(name="request-ticket", description="DM a member asking them to open a ticket (Staff)")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    async def request_ticket(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        panel_id: int,
        reason: str = "Staff requested to speak with you.",
    ):
        panel = get_panel(self.bot, interaction.guild.id, panel_id)
        if not panel:
            await interaction.response.send_message("Panel ID not found.", ephemeral=True)
            return
        view = discord.ui.View(timeout=None)
        view.add_item(TicketRequestOpenButton(interaction.guild.id, panel_id))
        embed = discord.Embed(
            title=f"Ticket Requested • {interaction.guild.name}",
            description=f"{interaction.user.mention} asked you to open a **{panel['name']}** ticket.\n\n**Reason:** {reason}",
            color=EMBED_COLOR,
        )
        try:
            await member.send(embed=embed, view=view)
            await interaction.response.send_message(f"✅ Sent ticket request DM to {member.mention}.", ephemeral=True)
        except (discord.Forbidden, discord.HTTPException):
            await interaction.response.send_message(f"❌ Could not DM {member.mention} (DMs disabled).", ephemeral=True)

    @app_commands.command(name="statusboard", description="Post a live-updating ticket status board")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def statusboard(self, interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None):
        target = channel or interaction.channel
        if not isinstance(target, discord.TextChannel):
            await interaction.response.send_message("Choose a text channel.", ephemeral=True)
            return
        ensure_ticket_tables(self.bot, interaction.guild.id)
        try:
            msg = await target.send(embed=discord.Embed(title="Loading Ticket Status Board…", color=EMBED_COLOR))
        except (discord.Forbidden, discord.HTTPException) as exc:
            await interaction.response.send_message(f"❌ Could not post status board in {target.mention}: {exc}", ephemeral=True)
            return
        conn = self.bot.get_db(interaction.guild.id)
        conn.execute(
            "INSERT OR REPLACE INTO ticket_statusboards (channel_id, message_id) VALUES (?, ?)",
            (target.id, msg.id),
        )
        conn.commit()
        await refresh_statusboards(self.bot, interaction.guild)
        await interaction.response.send_message(f"✅ Live status board posted in {target.mention}.", ephemeral=True)

    # ----- /panel callbacks -----
    @app_commands.choices(mode=[
        app_commands.Choice(name="channel", value="channel"),
        app_commands.Choice(name="thread", value="thread"),
    ])
    async def panel_create(
        self,
        interaction: discord.Interaction,
        name: str,
        description: str,
        mode: app_commands.Choice[str],
        category: Optional[discord.CategoryChannel] = None,
        parent_channel: Optional[discord.TextChannel] = None,
        support_role: Optional[discord.Role] = None,
        log_channel: Optional[discord.TextChannel] = None,
        emoji: str = "🎫",
        ticket_limit: app_commands.Range[int, 1, 10] = 1,
        save_transcripts: bool = True,
        questions: Optional[str] = None,
        naming_prefix: str = "ticket",
    ):
        panels = list_panels(self.bot, interaction.guild.id)
        if len(panels) >= MAX_PANELS_PER_GUILD:
            await interaction.response.send_message(f"Limit reached ({MAX_PANELS_PER_GUILD} panels per server).", ephemeral=True)
            return
        clean_emoji = sanitize_emoji(emoji)
        q_list = [q.strip() for q in (questions or "").split("|") if q.strip()][:5]
        conn = self.bot.get_db(interaction.guild.id)
        cur = conn.execute(
            "INSERT INTO ticket_panels (name, description, emoji, mode, category_id, parent_channel_id, "
            "support_role_id, log_channel_id, ticket_limit, save_transcripts, questions_json, naming_prefix) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                name[:80],
                description[:200],
                clean_emoji,
                mode.value,
                category.id if category else None,
                parent_channel.id if parent_channel else None,
                support_role.id if support_role else None,
                log_channel.id if log_channel else None,
                ticket_limit,
                int(save_transcripts),
                json.dumps(q_list),
                slugify(naming_prefix, 16),
            ),
        )
        pid = cur.lastrowid
        conn.commit()
        await interaction.response.send_message(
            f"✅ Created panel **`#{pid}` — {clean_emoji} {name}** (`{mode.value}` mode, {len(q_list)} form question(s)).\n"
            f"Use `/panel send channel:#your-channel panel_ids:{pid} style:buttons` to post it.",
            ephemeral=True,
        )

    async def panel_list(self, interaction: discord.Interaction):
        panels = list_panels(self.bot, interaction.guild.id)
        if not panels:
            await interaction.response.send_message("No panels yet. Create one with `/panel create`.", ephemeral=True)
            return
        lines = [
            f"`#{p['id']}` {p['emoji']} **{p['name']}** — `{p['mode']}` | limit `{p['ticket_limit']}` | form `{len(p['questions'])}Q`"
            for p in panels
        ]
        await interaction.response.send_message(
            embed=discord.Embed(title="Ticket Panels", description="\n".join(lines), color=EMBED_COLOR),
            ephemeral=True,
        )

    async def panel_delete(self, interaction: discord.Interaction, panel_id: int):
        ensure_ticket_tables(self.bot, interaction.guild.id)
        conn = self.bot.get_db(interaction.guild.id)
        cur = conn.execute("DELETE FROM ticket_panels WHERE id = ?", (panel_id,))
        conn.commit()
        if cur.rowcount == 0:
            await interaction.response.send_message(f"❌ Panel `#{panel_id}` not found.", ephemeral=True)
            return
        await interaction.response.send_message(f"✅ Deleted panel `#{panel_id}`.", ephemeral=True)

    @app_commands.choices(style=[
        app_commands.Choice(name="buttons", value="buttons"),
        app_commands.Choice(name="dropdown", value="dropdown"),
    ])
    async def panel_send(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        panel_ids: str,
        style: app_commands.Choice[str],
        title: str = "Support Tickets",
        description: str = "Pick a category below to open a private ticket with our team.",
    ):
        ids = list(dict.fromkeys(int(x.strip()) for x in panel_ids.split(",") if x.strip().isdigit()))
        panels = [p for pid in ids if (p := get_panel(self.bot, interaction.guild.id, pid)) is not None][:25]
        if not panels:
            await interaction.response.send_message("Pass valid comma-separated panel IDs (e.g. `1,2`).", ephemeral=True)
            return
        embed = discord.Embed(title=title, description=description, color=EMBED_COLOR)
        for p in panels:
            embed.add_field(name=f"{p['emoji']} {p['name']}", value=p["description"], inline=False)

        try:
            if style.value == "dropdown":
                view = PanelDropdownView(self.bot, panels, timeout=None)
                msg = await channel.send(embed=embed, view=view)
                conn = self.bot.get_db(interaction.guild.id)
                conn.execute(
                    "INSERT OR REPLACE INTO ticket_dropdowns (message_id, channel_id, panel_ids_json) VALUES (?, ?, ?)",
                    (msg.id, channel.id, json.dumps([p["id"] for p in panels])),
                )
                conn.commit()
                self.bot.add_view(view, message_id=msg.id)
            else:
                view = discord.ui.View(timeout=None)
                for p in panels:
                    view.add_item(TicketOpenButton(p["id"], label=p["name"], emoji=p["emoji"]))
                await channel.send(embed=embed, view=view)
        except (discord.Forbidden, discord.HTTPException) as exc:
            await interaction.response.send_message(f"❌ Could not post panel in {channel.mention}: {exc}", ephemeral=True)
            return
        await interaction.response.send_message(f"✅ Posted ticket panel in {channel.mention}.", ephemeral=True)

    # ----- /ticket callbacks -----
    def _ctx_ticket(self, interaction: discord.Interaction) -> Optional[tuple[dict, Optional[dict]]]:
        ticket = get_ticket_by_channel(self.bot, interaction.guild.id, interaction.channel_id)
        if not ticket or ticket["status"] != "open":
            return None
        panel = get_panel(self.bot, interaction.guild.id, ticket["panel_id"])
        return ticket, panel

    async def t_claim(self, interaction: discord.Interaction):
        data = self._ctx_ticket(interaction)
        if not data:
            await interaction.response.send_message("Run this inside an open ticket.", ephemeral=True)
            return
        ticket, panel = data
        if not is_ticket_staff(interaction.guild, interaction.user, panel["support_role_id"] if panel else None):
            await interaction.response.send_message("Staff only.", ephemeral=True)
            return
        conn = self.bot.get_db(interaction.guild.id)
        cur = conn.execute(
            "UPDATE tickets SET claimed_by=? WHERE id=? AND status='open' AND claimed_by IS NULL",
            (interaction.user.id, ticket["id"]),
        )
        conn.commit()
        if cur.rowcount == 0:
            latest = get_ticket_by_id(self.bot, interaction.guild.id, ticket["id"])
            holder = f"<@{latest['claimed_by']}>" if latest and latest["claimed_by"] else "another staff member"
            await interaction.response.send_message(f"Already claimed by {holder}.", ephemeral=True)
            return
        await refresh_statusboards(self.bot, interaction.guild)
        await interaction.response.send_message(f"✅ Claimed by {interaction.user.mention}.")

    async def t_unclaim(self, interaction: discord.Interaction):
        data = self._ctx_ticket(interaction)
        if not data:
            await interaction.response.send_message("Run this inside an open ticket.", ephemeral=True)
            return
        ticket, panel = data
        if not is_ticket_staff(interaction.guild, interaction.user, panel["support_role_id"] if panel else None):
            await interaction.response.send_message("Staff only.", ephemeral=True)
            return
        conn = self.bot.get_db(interaction.guild.id)
        conn.execute("UPDATE tickets SET claimed_by=NULL WHERE id=?", (ticket["id"],))
        conn.commit()
        await refresh_statusboards(self.bot, interaction.guild)
        await interaction.response.send_message(f"↩️ Unclaimed by {interaction.user.mention}.")

    async def t_close(self, interaction: discord.Interaction, reason: str = "Resolved"):
        data = self._ctx_ticket(interaction)
        if not data:
            await interaction.response.send_message("Run this inside an open ticket.", ephemeral=True)
            return
        ticket, panel = data
        if interaction.user.id != ticket["opener_id"] and not is_ticket_staff(
            interaction.guild, interaction.user, panel["support_role_id"] if panel else None
        ):
            await interaction.response.send_message("Only the ticket opener or staff can close this ticket.", ephemeral=True)
            return
        clean_reason = reason.strip()[:200] or "Resolved"
        self.pending_close_reasons[(interaction.guild.id, ticket["id"], interaction.user.id)] = clean_reason
        conn = self.bot.get_db(interaction.guild.id)
        conn.execute("UPDATE tickets SET pending_close_reason=? WHERE id=?", (clean_reason, ticket["id"]))
        conn.commit()
        await interaction.response.send_message(
            f"Confirm closing Ticket **#{ticket['id']}**?\nReason: *{clean_reason}*",
            view=build_close_confirm_view(ticket["id"]),
            ephemeral=True,
        )

    async def t_requestclose(
        self,
        interaction: discord.Interaction,
        reason: str = "Is there anything else we can help with?",
        timeout_minutes: Optional[app_commands.Range[int, 1, 10080]] = None,
    ):
        data = self._ctx_ticket(interaction)
        if not data:
            await interaction.response.send_message("Run this inside an open ticket.", ephemeral=True)
            return
        ticket, panel = data
        if not is_ticket_staff(interaction.guild, interaction.user, panel["support_role_id"] if panel else None):
            await interaction.response.send_message("Staff only.", ephemeral=True)
            return
        close_at = (time.time() + timeout_minutes * 60) if timeout_minutes else None
        conn = self.bot.get_db(interaction.guild.id)
        conn.execute(
            "UPDATE tickets SET request_close_at=?, request_close_reason=?, request_close_by=? WHERE id=?",
            (close_at, reason[:200], interaction.user.id, ticket["id"]),
        )
        conn.commit()
        view = discord.ui.View(timeout=None)
        view.add_item(TicketReqCloseButton("accept", ticket["id"]))
        view.add_item(TicketReqCloseButton("cancel", ticket["id"]))
        extra = f"\nAuto-closes <t:{int(close_at)}:R> unless cancelled." if close_at else ""
        await interaction.response.send_message(
            content=f"<@{ticket['opener_id']}>, {interaction.user.mention} requested to close this ticket.\n**Reason:** {reason[:200]}{extra}",
            view=view,
        )

    async def t_add(
        self,
        interaction: discord.Interaction,
        member: Optional[discord.Member] = None,
        role: Optional[discord.Role] = None,
    ):
        data = self._ctx_ticket(interaction)
        if not data:
            await interaction.response.send_message("Run this inside an open ticket.", ephemeral=True)
            return
        ticket, panel = data
        if not is_ticket_staff(interaction.guild, interaction.user, panel["support_role_id"] if panel else None):
            await interaction.response.send_message("Staff only.", ephemeral=True)
            return
        if not member and not role:
            await interaction.response.send_message("Specify a `member` or `role`.", ephemeral=True)
            return
        try:
            if ticket["is_thread"]:
                if not member:
                    await interaction.response.send_message("Thread tickets can add members only, not roles.", ephemeral=True)
                    return
                await interaction.channel.add_user(member)
                await interaction.response.send_message(f"✅ Added {member.mention} to this ticket thread.")
                return
            if member:
                await interaction.channel.set_permissions(member, view_channel=True, send_messages=True, read_message_history=True)
            if role:
                await interaction.channel.set_permissions(role, view_channel=True, send_messages=True, read_message_history=True)
        except (discord.Forbidden, discord.HTTPException) as exc:
            await interaction.response.send_message(f"❌ Failed to update access: {exc}", ephemeral=True)
            return
        added = ", ".join(x.mention for x in (member, role) if x)
        await interaction.response.send_message(f"✅ Added {added} to this ticket.")

    async def t_remove(
        self,
        interaction: discord.Interaction,
        member: Optional[discord.Member] = None,
        role: Optional[discord.Role] = None,
    ):
        data = self._ctx_ticket(interaction)
        if not data:
            await interaction.response.send_message("Run this inside an open ticket.", ephemeral=True)
            return
        ticket, panel = data
        if not is_ticket_staff(interaction.guild, interaction.user, panel["support_role_id"] if panel else None):
            await interaction.response.send_message("Staff only.", ephemeral=True)
            return
        if not member and not role:
            await interaction.response.send_message("Specify a `member` or `role`.", ephemeral=True)
            return
        try:
            if ticket["is_thread"]:
                if not member:
                    await interaction.response.send_message("Thread tickets can remove members only.", ephemeral=True)
                    return
                await interaction.channel.remove_user(member)
                await interaction.response.send_message(f"✅ Removed {member.mention} from this ticket thread.")
                return
            if member:
                await interaction.channel.set_permissions(member, overwrite=None)
            if role:
                await interaction.channel.set_permissions(role, overwrite=None)
        except (discord.Forbidden, discord.HTTPException) as exc:
            await interaction.response.send_message(f"❌ Failed to update access: {exc}", ephemeral=True)
            return
        removed = ", ".join(x.mention for x in (member, role) if x)
        await interaction.response.send_message(f"✅ Removed {removed} from this ticket.")

    async def t_info(self, interaction: discord.Interaction):
        data = self._ctx_ticket(interaction)
        if not data:
            await interaction.response.send_message("Run this inside an open ticket.", ephemeral=True)
            return
        ticket, panel = data
        if not panel:
            panel = {"id": ticket["panel_id"], "name": "Deleted Panel", "emoji": "🎫"}
        embed = build_ticket_info_embed(ticket, panel)
        try:
            dt = datetime.datetime.fromisoformat(ticket["created_at"])
            opened_text = f"<t:{int(dt.timestamp())}:F> (<t:{int(dt.timestamp())}:R>)"
        except ValueError:
            opened_text = f"`{ticket['created_at'][:19]} UTC`"
        embed.add_field(name="Opened At", value=opened_text, inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.choices(level=[
        app_commands.Choice(name="High", value="high"),
        app_commands.Choice(name="Medium", value="medium"),
        app_commands.Choice(name="Low", value="low"),
    ])
    async def t_priority(self, interaction: discord.Interaction, level: app_commands.Choice[str]):
        data = self._ctx_ticket(interaction)
        if not data:
            await interaction.response.send_message("Run this inside an open ticket.", ephemeral=True)
            return
        ticket, panel = data
        if not is_ticket_staff(interaction.guild, interaction.user, panel["support_role_id"] if panel else None):
            await interaction.response.send_message("Staff only.", ephemeral=True)
            return
        conn = self.bot.get_db(interaction.guild.id)
        conn.execute("UPDATE tickets SET priority=? WHERE id=?", (level.value, ticket["id"]))
        conn.commit()
        await interaction.response.send_message(f"✅ Priority updated to **{PRIORITY_BADGES[level.value]}**.")

    async def t_rename(self, interaction: discord.Interaction, name: str):
        data = self._ctx_ticket(interaction)
        if not data:
            await interaction.response.send_message("Run this inside an open ticket.", ephemeral=True)
            return
        _, panel = data
        if not is_ticket_staff(interaction.guild, interaction.user, panel["support_role_id"] if panel else None):
            await interaction.response.send_message("Staff only.", ephemeral=True)
            return
        clean = name.strip()[:100]
        if not clean:
            await interaction.response.send_message("❌ Name cannot be empty.", ephemeral=True)
            return
        try:
            await interaction.channel.edit(name=clean)
        except (discord.Forbidden, discord.HTTPException) as exc:
            await interaction.response.send_message(f"❌ Could not rename ticket: {exc}", ephemeral=True)
            return
        await interaction.response.send_message(f"✅ Renamed ticket to **{clean}**.")

    async def t_move(self, interaction: discord.Interaction, category: discord.CategoryChannel):
        data = self._ctx_ticket(interaction)
        if not data:
            await interaction.response.send_message("Run this inside an open ticket.", ephemeral=True)
            return
        ticket, panel = data
        if not is_ticket_staff(interaction.guild, interaction.user, panel["support_role_id"] if panel else None):
            await interaction.response.send_message("Staff only.", ephemeral=True)
            return
        if ticket["is_thread"] or not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message("Cannot move thread tickets to a category.", ephemeral=True)
            return
        try:
            await interaction.channel.edit(category=category)
        except (discord.Forbidden, discord.HTTPException) as exc:
            await interaction.response.send_message(f"❌ Could not move ticket: {exc}", ephemeral=True)
            return
        await interaction.response.send_message(f"✅ Moved ticket to **{category.name}**.")

    async def t_transfer(self, interaction: discord.Interaction, panel_id: int, move: bool = True):
        data = self._ctx_ticket(interaction)
        if not data:
            await interaction.response.send_message("Run this inside an open ticket.", ephemeral=True)
            return
        ticket, old_panel = data
        if not is_ticket_staff(interaction.guild, interaction.user, old_panel["support_role_id"] if old_panel else None):
            await interaction.response.send_message("Staff only.", ephemeral=True)
            return
        new_panel = get_panel(self.bot, interaction.guild.id, panel_id)
        if not new_panel:
            await interaction.response.send_message("Target panel ID not found.", ephemeral=True)
            return
        conn = self.bot.get_db(interaction.guild.id)
        conn.execute("UPDATE tickets SET panel_id=?, claimed_by=NULL WHERE id=?", (new_panel["id"], ticket["id"]))
        conn.commit()
        if not ticket["is_thread"] and isinstance(interaction.channel, discord.TextChannel):
            try:
                if old_panel and old_panel["support_role_id"]:
                    old_r = interaction.guild.get_role(old_panel["support_role_id"])
                    if old_r:
                        await interaction.channel.set_permissions(old_r, overwrite=None)
                if new_panel["support_role_id"]:
                    new_r = interaction.guild.get_role(new_panel["support_role_id"])
                    if new_r:
                        await interaction.channel.set_permissions(
                            new_r,
                            view_channel=True,
                            send_messages=True,
                            read_message_history=True,
                        )
                if move and new_panel["category_id"]:
                    cat = interaction.guild.get_channel(new_panel["category_id"])
                    if isinstance(cat, discord.CategoryChannel):
                        await interaction.channel.edit(category=cat)
            except (discord.Forbidden, discord.HTTPException):
                pass
        await refresh_statusboards(self.bot, interaction.guild)
        await interaction.response.send_message(f"✅ Transferred ticket to **{new_panel['emoji']} {new_panel['name']}**.")

    async def t_notes(self, interaction: discord.Interaction):
        data = self._ctx_ticket(interaction)
        if not data:
            await interaction.response.send_message("Run this inside an open ticket.", ephemeral=True)
            return
        ticket, panel = data
        if not is_ticket_staff(interaction.guild, interaction.user, panel["support_role_id"] if panel else None):
            await interaction.response.send_message("Staff only.", ephemeral=True)
            return
        if ticket["is_thread"] or not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message("Notes threads require channel-mode tickets.", ephemeral=True)
            return
        if ticket["notes_thread_id"]:
            existing = interaction.guild.get_thread(ticket["notes_thread_id"])
            if existing:
                await interaction.response.send_message(f"Notes thread: {existing.mention}", ephemeral=True)
                return
        await interaction.response.defer(ephemeral=True)
        try:
            thread = await interaction.channel.create_thread(
                name=f"staff-notes-{ticket['id']}",
                type=discord.ChannelType.private_thread,
                invitable=False,
                auto_archive_duration=1440,
            )
            await thread.add_user(interaction.user)
            conn = self.bot.get_db(interaction.guild.id)
            conn.execute("UPDATE tickets SET notes_thread_id=? WHERE id=?", (thread.id, ticket["id"]))
            conn.commit()
            await thread.send("Private staff notes thread — the opener cannot see messages here.")
            await interaction.followup.send(f"Created {thread.mention}", ephemeral=True)
        except discord.HTTPException as exc:
            await interaction.followup.send(f"Could not create notes thread: {exc}", ephemeral=True)

    async def t_transcript(self, interaction: discord.Interaction):
        data = self._ctx_ticket(interaction)
        if not data:
            await interaction.response.send_message("Run this inside an open ticket.", ephemeral=True)
            return
        ticket, panel = data
        if not is_ticket_staff(interaction.guild, interaction.user, panel["support_role_id"] if panel else None):
            await interaction.response.send_message("Staff only.", ephemeral=True)
            return
        now = time.time()
        rem = int(TRANSCRIPT_COOLDOWN_SEC - (now - ticket["last_transcript_at"]))
        if rem > 0:
            await interaction.response.send_message(f"⏳ Transcript cooldown: wait **{rem // 60}m {rem % 60}s**.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            t_file = await generate_html_transcript(
                interaction.channel,
                ticket,
                panel["name"] if panel else "Ticket",
                interaction.guild.name,
            )
        except (discord.Forbidden, discord.HTTPException) as exc:
            await interaction.followup.send(f"❌ Could not generate transcript: {exc}", ephemeral=True)
            return
        conn = self.bot.get_db(interaction.guild.id)
        conn.execute("UPDATE tickets SET last_transcript_at=? WHERE id=?", (now, ticket["id"]))
        conn.commit()
        await interaction.followup.send(f"📄 Transcript for Ticket **#{ticket['id']}**:", file=t_file, ephemeral=True)

    async def t_stats(self, interaction: discord.Interaction, member: Optional[discord.Member] = None):
        ensure_ticket_tables(self.bot, interaction.guild.id)
        cur = self.bot.get_db(interaction.guild.id).cursor()
        if member:
            cur.execute("SELECT COUNT(*), AVG(rating) FROM tickets WHERE claimed_by=? AND status='closed'", (member.id,))
            handled, avg = cur.fetchone()
            rating_str = f"{avg:.2f}⭐" if avg is not None else "No ratings yet"
            await interaction.response.send_message(
                embed=discord.Embed(
                    title=f"Ticket Stats • {member.display_name}",
                    description=f"**Handled (closed):** {handled}\n**Average Rating:** {rating_str}",
                    color=EMBED_COLOR,
                ),
                ephemeral=True,
            )
            return
        cur.execute("SELECT COUNT(*) FROM tickets WHERE status='open'")
        open_c = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*), AVG(rating) FROM tickets WHERE status='closed'")
        closed_c, avg = cur.fetchone()
        rating_str = f"{avg:.2f}⭐" if avg is not None else "No ratings yet"
        await interaction.response.send_message(
            embed=discord.Embed(
                title=f"Server Ticket Stats • {interaction.guild.name}",
                description=f"**Open:** {open_c}\n**Closed:** {closed_c}\n**Average Rating:** {rating_str}",
                color=EMBED_COLOR,
            )
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(TicketsCog(bot))
