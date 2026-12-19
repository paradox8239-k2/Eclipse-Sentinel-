import json
import re
import time
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

EMBED_COLOR = discord.Color(0x2B2D31)
MAX_FORMS_PER_GUILD = 25
CUSTOM_EMOJI_RE = re.compile(r"^<a?:[A-Za-z0-9_]{2,32}:\d{17,22}>$")

STATUS_BADGES = {
    "pending": "🟡 Pending Review",
    "interview": "🔵 Interview Stage",
    "accepted": "🟢 Accepted",
    "denied": "🔴 Denied",
    "withdrawn": "⚪ Withdrawn",
}


def sanitize_emoji(raw: Optional[str], fallback: str = "📋") -> str:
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


def _safe_json_list(raw: Optional[str]) -> list:
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


def validate_assignable_role(role: Optional[discord.Role], label: str) -> Optional[str]:
    if role is None:
        return None
    if role.is_default() or role.managed:
        return f"`{label}` cannot be `@everyone` or a managed integration role."
    return None


def ensure_app_tables(bot: commands.Bot, guild_id: int) -> None:
    conn = bot.get_db(guild_id)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS app_forms (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            description TEXT NOT NULL,
            emoji TEXT NOT NULL DEFAULT '📋',
            review_channel_id INTEGER NOT NULL,
            reviewer_role_id INTEGER,
            accept_role_id INTEGER,
            remove_role_id INTEGER,
            log_channel_id INTEGER,
            interview_panel_id INTEGER,
            cooldown_hours INTEGER NOT NULL DEFAULT 24,
            min_account_days INTEGER NOT NULL DEFAULT 0,
            min_server_days INTEGER NOT NULL DEFAULT 0,
            questions_json TEXT NOT NULL DEFAULT '[]',
            enabled INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS applications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            form_id INTEGER NOT NULL,
            applicant_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            answers_json TEXT NOT NULL DEFAULT '[]',
            review_channel_id INTEGER,
            review_message_id INTEGER,
            interview_ticket_id INTEGER,
            decided_by INTEGER,
            decision_reason TEXT,
            created_at REAL NOT NULL,
            decided_at REAL
        );
        CREATE TABLE IF NOT EXISTS app_votes (
            app_id INTEGER NOT NULL,
            voter_id INTEGER NOT NULL,
            vote TEXT NOT NULL,
            PRIMARY KEY (app_id, voter_id)
        );
        CREATE TABLE IF NOT EXISTS app_dropdowns (
            message_id INTEGER PRIMARY KEY,
            channel_id INTEGER NOT NULL,
            form_ids_json TEXT NOT NULL
        );
    """)
    conn.commit()


def get_form(bot: commands.Bot, guild_id: int, form_id: int) -> Optional[dict]:
    ensure_app_tables(bot, guild_id)
    cur = bot.get_db(guild_id).cursor()
    cur.execute(
        "SELECT id, name, description, emoji, review_channel_id, reviewer_role_id, "
        "accept_role_id, remove_role_id, log_channel_id, interview_panel_id, "
        "cooldown_hours, min_account_days, min_server_days, questions_json, enabled "
        "FROM app_forms WHERE id = ?",
        (form_id,),
    )
    row = cur.fetchone()
    if not row:
        return None
    return {
        "id": row[0],
        "name": row[1],
        "description": row[2],
        "emoji": row[3],
        "review_channel_id": row[4],
        "reviewer_role_id": row[5],
        "accept_role_id": row[6],
        "remove_role_id": row[7],
        "log_channel_id": row[8],
        "interview_panel_id": row[9],
        "cooldown_hours": row[10],
        "min_account_days": row[11],
        "min_server_days": row[12],
        "questions": _safe_json_list(row[13]),
        "enabled": bool(row[14]),
    }


def list_forms(bot: commands.Bot, guild_id: int) -> list[dict]:
    ensure_app_tables(bot, guild_id)
    cur = bot.get_db(guild_id).cursor()
    cur.execute("SELECT id FROM app_forms ORDER BY id ASC")
    return [f for (fid,) in cur.fetchall() if (f := get_form(bot, guild_id, fid)) is not None]


def get_application(bot: commands.Bot, guild_id: int, app_id: int) -> Optional[dict]:
    ensure_app_tables(bot, guild_id)
    cur = bot.get_db(guild_id).cursor()
    cur.execute(
        "SELECT id, form_id, applicant_id, status, answers_json, review_channel_id, "
        "review_message_id, interview_ticket_id, decided_by, decision_reason, created_at, decided_at "
        "FROM applications WHERE id = ?",
        (app_id,),
    )
    row = cur.fetchone()
    if not row:
        return None
    return {
        "id": row[0],
        "form_id": row[1],
        "applicant_id": row[2],
        "status": row[3],
        "answers": _safe_json_list(row[4]),
        "review_channel_id": row[5],
        "review_message_id": row[6],
        "interview_ticket_id": row[7],
        "decided_by": row[8],
        "decision_reason": row[9],
        "created_at": row[10],
        "decided_at": row[11],
    }


def get_vote_counts(bot: commands.Bot, guild_id: int, app_id: int) -> tuple[int, int]:
    cur = bot.get_db(guild_id).cursor()
    cur.execute("SELECT vote, COUNT(*) FROM app_votes WHERE app_id = ? GROUP BY vote", (app_id,))
    counts = dict(cur.fetchall())
    return counts.get("up", 0), counts.get("down", 0)


def is_reviewer(
    guild: discord.Guild,
    member: discord.abc.User,
    reviewer_role_id: Optional[int],
) -> bool:
    if not isinstance(member, discord.Member):
        return False
    if member.id == guild.owner_id:
        return True
    perms = member.guild_permissions
    if perms.administrator or perms.manage_guild:
        return True
    if reviewer_role_id and member.get_role(reviewer_role_id):
        return True
    return False


def check_eligibility(
    bot: commands.Bot,
    guild: discord.Guild,
    member: discord.Member,
    form: dict,
) -> Optional[str]:
    if not form["enabled"]:
        return f"**{form['name']}** applications are currently closed."

    now = discord.utils.utcnow()
    if form["min_account_days"] > 0 and (now - member.created_at).days < form["min_account_days"]:
        return f"Your Discord account must be at least **{form['min_account_days']}** day(s) old to apply."
    if form["min_server_days"] > 0 and member.joined_at and (now - member.joined_at).days < form["min_server_days"]:
        return f"You must be in **{guild.name}** for at least **{form['min_server_days']}** day(s) to apply."

    cur = bot.get_db(guild.id).cursor()
    cur.execute(
        "SELECT id, status FROM applications WHERE form_id=? AND applicant_id=? AND status IN ('pending', 'interview')",
        (form["id"], member.id),
    )
    active = cur.fetchone()
    if active:
        return f"You already have an active application (**#{active[0]}**, status: `{active[1]}`) for **{form['name']}**."

    if form["cooldown_hours"] > 0:
        cur.execute(
            "SELECT decided_at, created_at FROM applications "
            "WHERE form_id=? AND applicant_id=? AND status IN ('denied', 'withdrawn', 'accepted') "
            "ORDER BY id DESC LIMIT 1",
            (form["id"], member.id),
        )
        last = cur.fetchone()
        if last:
            ref_ts = last[0] or last[1]
            rem = int((ref_ts + form["cooldown_hours"] * 3600) - time.time())
            if rem > 0:
                hrs, mins = divmod(rem // 60, 60)
                return f"Cooldown active — you can reapply in **{hrs}h {mins}m**."
    return None


def build_review_embed(
    bot: commands.Bot,
    guild: discord.Guild,
    app: dict,
    form: Optional[dict],
) -> discord.Embed:
    form_name = form["name"] if form else f"Deleted Form #{app['form_id']}"
    emoji = form["emoji"] if form else "📋"
    up, down = get_vote_counts(bot, guild.id, app["id"])
    member = guild.get_member(app["applicant_id"])

    color = EMBED_COLOR
    if app["status"] == "accepted":
        color = discord.Color.green()
    elif app["status"] == "denied":
        color = discord.Color.red()
    elif app["status"] == "interview":
        color = discord.Color.blurple()

    embed = discord.Embed(
        title=f"{emoji} Application #{app['id']} — {form_name}"[:256],
        color=color,
        timestamp=discord.utils.utcnow(),
    )
    if member:
        embed.set_thumbnail(url=member.display_avatar.url)
        acct_info = f"Joined <t:{int(member.joined_at.timestamp())}:R>" if member.joined_at else "In server"
        acct_line = f"{member.mention} (`{member.id}`)\nCreated <t:{int(member.created_at.timestamp())}:R> • {acct_info}"
    else:
        acct_line = f"<@{app['applicant_id']}> (`{app['applicant_id']}`)\n*(No longer in server)*"

    embed.add_field(name="Applicant", value=acct_line, inline=False)
    embed.add_field(name="Status", value=STATUS_BADGES.get(app["status"], app["status"]), inline=True)
    embed.add_field(name="Reviewer Votes", value=f"👍 **{up}**  |  👎 **{down}**", inline=True)
    embed.add_field(name="Submitted", value=f"<t:{int(app['created_at'])}:R>", inline=True)

    if app["interview_ticket_id"]:
        embed.add_field(name="Interview Ticket", value=f"Ticket **#{app['interview_ticket_id']}**", inline=True)

    for q, a in app["answers"][:5]:
        embed.add_field(name=(str(q)[:256] or "Question"), value=(str(a).strip() or "—")[:1020], inline=False)

    if app["decided_by"]:
        decision_val = f"By <@{app['decided_by']}>"
        if app["decided_at"]:
            decision_val += f" (<t:{int(app['decided_at'])}:R>)"
        if app["decision_reason"]:
            decision_val += f"\n**Note:** {app['decision_reason'][:500]}"
        embed.add_field(name="Decision", value=decision_val, inline=False)

    embed.set_footer(text=f"Application ID: {app['id']} • Form ID: {app['form_id']}")
    return embed


def build_review_view(app_id: int, status: str) -> Optional[discord.ui.View]:
    if status not in ("pending", "interview"):
        return None
    view = discord.ui.View(timeout=None)
    view.add_item(AppActionButton("accept", app_id))
    view.add_item(AppActionButton("deny", app_id))
    if status == "pending":
        view.add_item(AppActionButton("interview", app_id))
    view.add_item(AppActionButton("up", app_id))
    view.add_item(AppActionButton("down", app_id))
    return view


async def refresh_review_message(bot: commands.Bot, guild: discord.Guild, app_id: int) -> None:
    app = get_application(bot, guild.id, app_id)
    if not app or not app["review_channel_id"] or not app["review_message_id"]:
        return
    ch = guild.get_channel(app["review_channel_id"])
    if not isinstance(ch, discord.TextChannel):
        return
    form = get_form(bot, guild.id, app["form_id"])
    try:
        msg = await ch.fetch_message(app["review_message_id"])
        await msg.edit(
            embed=build_review_embed(bot, guild, app, form),
            view=build_review_view(app_id, app["status"]),
        )
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        pass


async def finalize_decision(
    bot: commands.Bot,
    guild: discord.Guild,
    app_id: int,
    decision: str,  # "accepted" or "denied"
    decided_by_id: int,
    reason: str = "",
) -> tuple[bool, str]:
    app = get_application(bot, guild.id, app_id)
    if not app:
        return False, "Application not found."
    if app["status"] not in ("pending", "interview"):
        return False, f"Application **#{app_id}** is already `{app['status']}`."

    form = get_form(bot, guild.id, app["form_id"])
    reason_clean = reason.strip()[:500]
    conn = bot.get_db(guild.id)
    cur = conn.execute(
        "UPDATE applications SET status=?, decided_by=?, decision_reason=?, decided_at=? "
        "WHERE id=? AND status IN ('pending', 'interview')",
        (decision, decided_by_id, reason_clean or None, time.time(), app_id),
    )
    if cur.rowcount == 0:
        return False, f"Application **#{app_id}** was already decided."
    conn.commit()

    role_notes = []
    member = guild.get_member(app["applicant_id"])
    if decision == "accepted" and form:
        if member is None:
            role_notes.append("Applicant left the server (role changes skipped).")
        else:
            if form["accept_role_id"]:
                role = guild.get_role(form["accept_role_id"])
                if role and not role.is_default() and not role.managed:
                    if guild.me is None or role < guild.me.top_role:
                        try:
                            await member.add_roles(role, reason=f"Application #{app_id} accepted")
                            role_notes.append(f"Granted {role.mention}.")
                        except (discord.Forbidden, discord.HTTPException):
                            role_notes.append(f"Could not grant {role.mention} (check permissions).")
                    else:
                        role_notes.append(f"Skipped {role.mention} (above my highest role).")
            if form["remove_role_id"]:
                rem_role = guild.get_role(form["remove_role_id"])
                if rem_role and not rem_role.is_default() and not rem_role.managed:
                    if guild.me is None or rem_role < guild.me.top_role:
                        try:
                            await member.remove_roles(rem_role, reason=f"Application #{app_id} accepted")
                            role_notes.append(f"Removed {rem_role.mention}.")
                        except (discord.Forbidden, discord.HTTPException):
                            role_notes.append(f"Could not remove {rem_role.mention}.")
                    else:
                        role_notes.append(f"Skipped removing {rem_role.mention} (above my highest role).")

    await refresh_review_message(bot, guild, app_id)

    # Notify applicant via DM
    form_name = form["name"] if form else f"Form #{app['form_id']}"
    user = bot.get_user(app["applicant_id"])
    if user is None:
        try:
            user = await bot.fetch_user(app["applicant_id"])
        except (discord.NotFound, discord.HTTPException):
            user = None
    if user is not None:
        title = f"Application Accepted • {guild.name}" if decision == "accepted" else f"Application Update • {guild.name}"
        dm_desc = (
            f"Your **{form_name}** application (**#{app_id}**) was **{decision.upper()}**."
            + (f"\n\n**Note from staff:** {reason_clean}" if reason_clean else "")
        )
        try:
            await user.send(
                embed=discord.Embed(
                    title=title,
                    description=dm_desc,
                    color=discord.Color.green() if decision == "accepted" else discord.Color.red(),
                    timestamp=discord.utils.utcnow(),
                )
            )
        except (discord.Forbidden, discord.HTTPException):
            pass

    # Optional log channel
    if form and form["log_channel_id"]:
        log_ch = guild.get_channel(form["log_channel_id"])
        if isinstance(log_ch, discord.TextChannel):
            up, down = get_vote_counts(bot, guild.id, app_id)
            log_desc = (
                f"**Form:** {form_name}\n"
                f"**Applicant:** <@{app['applicant_id']}> (`{app['applicant_id']}`)\n"
                f"**Decision:** {STATUS_BADGES.get(decision, decision)} by <@{decided_by_id}>\n"
                f"**Votes:** 👍 {up} | 👎 {down}"
                + (f"\n**Note:** {reason_clean}" if reason_clean else "")
                + (f"\n**Roles:** {' '.join(role_notes)}" if role_notes else "")
            )
            try:
                await log_ch.send(
                    embed=discord.Embed(
                        title=f"Application #{app_id} — {decision.title()}",
                        description=log_desc,
                        color=EMBED_COLOR,
                        timestamp=discord.utils.utcnow(),
                    )
                )
            except (discord.Forbidden, discord.HTTPException):
                pass

    extra = f" {' '.join(role_notes)}" if role_notes else ""
    return True, f"Application **#{app_id}** marked **{decision}**." + extra


async def start_interview(
    bot: commands.Bot,
    guild: discord.Guild,
    app_id: int,
    actor_id: int,
) -> tuple[bool, str]:
    cog = bot.get_cog("Applications")
    key = (guild.id, app_id)
    if cog and key in cog.interview_in_flight:
        return False, f"Application **#{app_id}** is already moving to interview."
    if cog:
        cog.interview_in_flight.add(key)

    try:
        app = get_application(bot, guild.id, app_id)
        if not app:
            return False, "Application not found."
        if app["status"] != "pending":
            return False, f"Application **#{app_id}** is currently `{app['status']}`."

        form = get_form(bot, guild.id, app["form_id"])
        member = guild.get_member(app["applicant_id"])
        ticket_note = ""
        ticket_id: Optional[int] = None

        if form and form["interview_panel_id"] and member:
            try:
                from cogs.tickets import get_panel, get_ticket_by_channel, open_ticket

                panel = get_panel(bot, guild.id, form["interview_panel_id"])
                if panel:
                    qa_block = "\n\n".join(f"**{q}**\n{a or '—'}" for q, a in app["answers"])
                    context_note = (
                        f"**Interview for Application #{app_id}** ({form['name']})\n"
                        f"Started by <@{actor_id}>\n\n{qa_block}"
                    )[:2000]
                    ok, msg, created_ch = await open_ticket(
                        bot,
                        guild,
                        panel,
                        member,
                        context_note=context_note,
                    )
                    if ok and created_ch is not None:
                        trow = get_ticket_by_channel(bot, guild.id, created_ch.id)
                        if trow:
                            ticket_id = trow["id"]
                        ticket_note = f" Interview ticket opened: {created_ch.mention}."
                    else:
                        ticket_note = f" (Ticket not opened: {msg})"
                else:
                    ticket_note = " (Linked ticket panel ID no longer exists.)"
            except ImportError:
                ticket_note = " (Tickets cog not loaded.)"
        elif not member:
            ticket_note = " (Applicant is no longer in the server.)"

        conn = bot.get_db(guild.id)
        cur = conn.execute(
            "UPDATE applications SET status='interview', interview_ticket_id=? "
            "WHERE id=? AND status='pending'",
            (ticket_id, app_id),
        )
        if cur.rowcount == 0:
            return False, f"Application **#{app_id}** changed status before interview completed.{ticket_note}"
        conn.commit()
        await refresh_review_message(bot, guild, app_id)

        if member:
            try:
                await member.send(
                    embed=discord.Embed(
                        title=f"Interview Stage • {guild.name}",
                        description=(
                            f"Your **{form['name'] if form else 'server'}** application (**#{app_id}**) "
                            "moved to the **Interview** stage."
                            + (" Head to your open ticket!" if ticket_id else " Staff will reach out soon.")
                        ),
                        color=discord.Color.blurple(),
                    )
                )
            except (discord.Forbidden, discord.HTTPException):
                pass

        return True, f"Moved application **#{app_id}** to **Interview** stage.{ticket_note}"
    finally:
        if cog:
            cog.interview_in_flight.discard(key)


# ================= MODALS =================
class AppSubmitModal(discord.ui.Modal):
    def __init__(self, form: dict):
        super().__init__(title=(form["name"][:45] or "Application"), timeout=600)
        self.form_id = form["id"]
        questions = form["questions"][:5] or ["Why are you applying?"]
        self.questions = questions
        self.inputs: list[discord.ui.TextInput] = []
        for q in questions:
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
        guild = interaction.guild
        if not guild:
            await interaction.response.send_message("Run this inside a server.", ephemeral=True)
            return

        member = interaction.user if isinstance(interaction.user, discord.Member) else guild.get_member(interaction.user.id)
        if member is None:
            await interaction.response.send_message("Could not verify your membership.", ephemeral=True)
            return

        cog = interaction.client.get_cog("Applications")
        sub_key = (guild.id, self.form_id, member.id)
        if cog and sub_key in cog.submitting_apps:
            await interaction.response.send_message("Your application is already being submitted.", ephemeral=True)
            return
        if cog:
            cog.submitting_apps.add(sub_key)

        try:
            form = get_form(interaction.client, guild.id, self.form_id)
            if not form:
                await interaction.response.send_message("This form was deleted.", ephemeral=True)
                return
            err = check_eligibility(interaction.client, guild, member, form)
            if err:
                await interaction.response.send_message(f"❌ {err}", ephemeral=True)
                return

            review_ch = guild.get_channel(form["review_channel_id"])
            if not isinstance(review_ch, discord.TextChannel):
                await interaction.response.send_message(
                    "❌ Review channel for this form is missing. Ask an admin to update it with `/appform edit`.",
                    ephemeral=True,
                )
                return

            await interaction.response.defer(ephemeral=True)
            answers = [[q, inp.value.strip() or "—"] for q, inp in zip(self.questions, self.inputs)]
            conn = interaction.client.get_db(guild.id)
            cur = conn.execute(
                "INSERT INTO applications (form_id, applicant_id, status, answers_json, review_channel_id, created_at) "
                "VALUES (?, ?, 'pending', ?, ?, ?)",
                (form["id"], member.id, json.dumps(answers), review_ch.id, time.time()),
            )
            app_id = cur.lastrowid
            conn.commit()

            app = get_application(interaction.client, guild.id, app_id)
            ping = f"<@&{form['reviewer_role_id']}>" if form["reviewer_role_id"] else None
            try:
                review_msg = await review_ch.send(
                    content=ping,
                    embed=build_review_embed(interaction.client, guild, app, form),
                    view=build_review_view(app_id, "pending"),
                    allowed_mentions=discord.AllowedMentions(roles=True, users=False, everyone=False),
                )
            except (discord.Forbidden, discord.HTTPException) as exc:
                conn.execute("DELETE FROM applications WHERE id=?", (app_id,))
                conn.commit()
                await interaction.followup.send(
                    f"❌ Could not submit to the review queue ({exc}). Contact an admin.",
                    ephemeral=True,
                )
                return

            conn.execute("UPDATE applications SET review_message_id=? WHERE id=?", (review_msg.id, app_id))
            conn.commit()
            await interaction.followup.send(
                f"✅ Submitted **{form['name']}** application (**#{app_id}**). Check status anytime with `/app status`.",
                ephemeral=True,
            )
        finally:
            if cog:
                cog.submitting_apps.discard(sub_key)


class DecisionReasonModal(discord.ui.Modal):
    reason = discord.ui.TextInput(
        label="Reason / feedback (optional)",
        placeholder="Sent to the applicant via DM and logged.",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=500,
    )

    def __init__(self, app_id: int, decision: str):
        super().__init__(
            title=f"{'Accept' if decision == 'accepted' else 'Deny'} Application #{app_id}"[:45],
            timeout=180,
        )
        self.app_id = app_id
        self.decision = decision

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            await interaction.response.send_message("Run this inside a server.", ephemeral=True)
            return
        app = get_application(interaction.client, guild.id, self.app_id)
        if not app:
            await interaction.response.send_message("Application not found.", ephemeral=True)
            return
        form = get_form(interaction.client, guild.id, app["form_id"])
        if not is_reviewer(guild, interaction.user, form["reviewer_role_id"] if form else None):
            await interaction.response.send_message("Only reviewers or admins can act on applications.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        ok, msg = await finalize_decision(
            interaction.client,
            guild,
            self.app_id,
            self.decision,
            interaction.user.id,
            self.reason.value,
        )
        await interaction.followup.send(f"{'✅' if ok else '❌'} {msg}", ephemeral=True)


# ================= PERSISTENT DYNAMIC ITEMS =================
class AppOpenButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"app:open:(?P<form_id>\d+)",
):
    def __init__(self, form_id: int, label: str = "Apply", emoji: Optional[str] = "📋"):
        super().__init__(
            discord.ui.Button(
                label=label[:80],
                emoji=sanitize_emoji(emoji) if emoji else None,
                style=discord.ButtonStyle.primary,
                custom_id=f"app:open:{form_id}",
            )
        )
        self.form_id = form_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /):
        return cls(
            int(match["form_id"]),
            label=item.label or "Apply",
            emoji=str(item.emoji) if item.emoji else None,
        )

    async def callback(self, interaction: discord.Interaction):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("Run this inside a server.", ephemeral=True)
            return
        form = get_form(interaction.client, interaction.guild.id, self.form_id)
        if not form:
            await interaction.response.send_message("This application form no longer exists.", ephemeral=True)
            return
        err = check_eligibility(interaction.client, interaction.guild, interaction.user, form)
        if err:
            await interaction.response.send_message(f"❌ {err}", ephemeral=True)
            return
        await interaction.response.send_modal(AppSubmitModal(form))


class AppActionButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"app:act:(?P<action>accept|deny|interview|up|down):(?P<app_id>\d+)",
):
    META = {
        "accept": ("Accept", "✅", discord.ButtonStyle.success),
        "deny": ("Deny", "❌", discord.ButtonStyle.danger),
        "interview": ("Interview", "💬", discord.ButtonStyle.primary),
        "up": ("Approve", "👍", discord.ButtonStyle.secondary),
        "down": ("Reject", "👎", discord.ButtonStyle.secondary),
    }

    def __init__(self, action: str, app_id: int):
        label, emoji, style = self.META[action]
        super().__init__(
            discord.ui.Button(
                label=label,
                emoji=emoji,
                style=style,
                custom_id=f"app:act:{action}:{app_id}",
            )
        )
        self.action = action
        self.app_id = app_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /):
        return cls(match["action"], int(match["app_id"]))

    async def callback(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return
        app = get_application(interaction.client, guild.id, self.app_id)
        if not app:
            await interaction.response.send_message("Application not found.", ephemeral=True)
            return
        if app["status"] not in ("pending", "interview"):
            await interaction.response.send_message(f"This application is already `{app['status']}`.", ephemeral=True)
            return
        form = get_form(interaction.client, guild.id, app["form_id"])
        if not is_reviewer(guild, interaction.user, form["reviewer_role_id"] if form else None):
            await interaction.response.send_message("Only reviewers or admins can act on applications.", ephemeral=True)
            return

        if self.action == "accept":
            await interaction.response.send_modal(DecisionReasonModal(self.app_id, "accepted"))
            return
        if self.action == "deny":
            await interaction.response.send_modal(DecisionReasonModal(self.app_id, "denied"))
            return
        if self.action == "interview":
            await interaction.response.defer(ephemeral=True)
            ok, msg = await start_interview(interaction.client, guild, self.app_id, interaction.user.id)
            await interaction.followup.send(f"{'✅' if ok else '❌'} {msg}", ephemeral=True)
            return

        # Toggle upvote / downvote
        conn = interaction.client.get_db(guild.id)
        cur = conn.cursor()
        cur.execute("SELECT vote FROM app_votes WHERE app_id=? AND voter_id=?", (self.app_id, interaction.user.id))
        existing = cur.fetchone()
        if existing and existing[0] == self.action:
            conn.execute("DELETE FROM app_votes WHERE app_id=? AND voter_id=?", (self.app_id, interaction.user.id))
        else:
            conn.execute(
                "INSERT INTO app_votes (app_id, voter_id, vote) VALUES (?, ?, ?) "
                "ON CONFLICT(app_id, voter_id) DO UPDATE SET vote = excluded.vote",
                (self.app_id, interaction.user.id, self.action),
            )
        conn.commit()
        updated = get_application(interaction.client, guild.id, self.app_id)
        await interaction.response.edit_message(
            embed=build_review_embed(interaction.client, guild, updated, form),
            view=build_review_view(self.app_id, updated["status"]),
        )


class AppDropdownView(discord.ui.View):
    def __init__(
        self,
        bot: commands.Bot,
        forms: list[dict],
        custom_id: str = "app:form_select",
        timeout: Optional[float] = None,
    ):
        super().__init__(timeout=timeout)
        self.bot = bot
        seen: set[int] = set()
        options: list[discord.SelectOption] = []
        for f in forms:
            if f["id"] in seen:
                continue
            seen.add(f["id"])
            options.append(
                discord.SelectOption(
                    label=f["name"][:100],
                    value=str(f["id"]),
                    description=(f["description"][:100] or None),
                    emoji=sanitize_emoji(f["emoji"]) if f["emoji"] else None,
                )
            )
            if len(options) >= 25:
                break
        sel = discord.ui.Select(placeholder="Select an application form…", options=options, custom_id=custom_id)
        sel.callback = self.on_select
        self.add_item(sel)

    async def on_select(self, interaction: discord.Interaction):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("Run this inside a server.", ephemeral=True)
            return
        form_id = int(interaction.data["values"][0])
        form = get_form(self.bot, interaction.guild.id, form_id)
        if not form:
            await interaction.response.send_message("That application form no longer exists.", ephemeral=True)
            return
        err = check_eligibility(self.bot, interaction.guild, interaction.user, form)
        if err:
            await interaction.response.send_message(f"❌ {err}", ephemeral=True)
            return
        await interaction.response.send_modal(AppSubmitModal(form))


# ================= SLASH COMMAND GROUPS =================
class AppFormGroup(app_commands.Group):
    def __init__(self, bot: commands.Bot):
        super().__init__(
            name="appform",
            description="Create, configure, and post application forms & review queues",
            guild_only=True,
            default_permissions=discord.Permissions(manage_guild=True),
        )
        self.bot = bot

    @app_commands.command(name="create", description="Create an application form (max 5 modal questions)")
    @app_commands.describe(
        name="Application title (e.g. Staff Application)",
        description="Short description shown on the panel",
        review_channel="Private staff channel where submissions appear",
        questions="Up to 5 questions separated by | (e.g. Age?|Experience?|Timezone?)",
        reviewer_role="Role allowed to vote, accept, deny, or interview",
        accept_role="Role granted automatically when accepted",
        remove_role="Role removed automatically when accepted",
        log_channel="Channel where final decisions are logged",
        interview_panel_id="Optional Ticket panel ID from /panel list for Interview tickets",
        cooldown_hours="Hours before a user can reapply (default: 24)",
        min_account_days="Minimum Discord account age in days",
        min_server_days="Minimum days in server",
        emoji="Button/menu emoji",
    )
    async def af_create(
        self,
        interaction: discord.Interaction,
        name: str,
        description: str,
        review_channel: discord.TextChannel,
        questions: str,
        reviewer_role: Optional[discord.Role] = None,
        accept_role: Optional[discord.Role] = None,
        remove_role: Optional[discord.Role] = None,
        log_channel: Optional[discord.TextChannel] = None,
        interview_panel_id: Optional[int] = None,
        cooldown_hours: app_commands.Range[int, 0, 720] = 24,
        min_account_days: app_commands.Range[int, 0, 730] = 0,
        min_server_days: app_commands.Range[int, 0, 730] = 0,
        emoji: str = "📋",
    ):
        clean_name = name.strip()[:80]
        clean_desc = description.strip()[:200]
        if not clean_name or not clean_desc:
            await interaction.response.send_message("❌ `name` and `description` cannot be empty.", ephemeral=True)
            return
        for role, label in ((accept_role, "accept_role"), (remove_role, "remove_role")):
            r_err = validate_assignable_role(role, label)
            if r_err:
                await interaction.response.send_message(f"❌ {r_err}", ephemeral=True)
                return

        forms = list_forms(self.bot, interaction.guild.id)
        if len(forms) >= MAX_FORMS_PER_GUILD:
            await interaction.response.send_message(f"Limit reached ({MAX_FORMS_PER_GUILD} forms per server).", ephemeral=True)
            return
        q_list = [q.strip() for q in questions.split("|") if q.strip()][:5]
        if not q_list:
            await interaction.response.send_message("Provide at least 1 question (separate multiple with `|`).", ephemeral=True)
            return

        clean_emoji = sanitize_emoji(emoji)
        clean_panel_id = interview_panel_id if (interview_panel_id and interview_panel_id > 0) else None
        conn = self.bot.get_db(interaction.guild.id)
        cur = conn.execute(
            "INSERT INTO app_forms (name, description, emoji, review_channel_id, reviewer_role_id, "
            "accept_role_id, remove_role_id, log_channel_id, interview_panel_id, cooldown_hours, "
            "min_account_days, min_server_days, questions_json, enabled) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
            (
                clean_name,
                clean_desc,
                clean_emoji,
                review_channel.id,
                reviewer_role.id if reviewer_role else None,
                accept_role.id if accept_role else None,
                remove_role.id if remove_role else None,
                log_channel.id if log_channel else None,
                clean_panel_id,
                cooldown_hours,
                min_account_days,
                min_server_days,
                json.dumps(q_list),
            ),
        )
        fid = cur.lastrowid
        conn.commit()

        perm_note = ""
        if interaction.guild.me:
            perms = review_channel.permissions_for(interaction.guild.me)
            missing = [
                lbl
                for ok, lbl in (
                    (perms.view_channel, "View Channel"),
                    (perms.send_messages, "Send Messages"),
                    (perms.embed_links, "Embed Links"),
                )
                if not ok
            ]
            if missing:
                perm_note = f"\n⚠️ Missing permissions in {review_channel.mention}: **{', '.join(missing)}**."

        await interaction.response.send_message(
            f"✅ Created application form **`#{fid}` — {clean_emoji} {clean_name}** "
            f"({len(q_list)} question(s), review queue: {review_channel.mention}).\n"
            f"Post it with `/appform send channel:#apply form_ids:{fid} style:buttons`.{perm_note}",
            ephemeral=True,
        )

    @app_commands.command(name="list", description="List all application forms in this server")
    async def af_list(self, interaction: discord.Interaction):
        forms = list_forms(self.bot, interaction.guild.id)
        if not forms:
            await interaction.response.send_message("No application forms yet. Run `/appform create`.", ephemeral=True)
            return
        lines = [
            f"`#{f['id']}` {'🟢' if f['enabled'] else '🔴'} {f['emoji']} **{f['name']}** — "
            f"Queue: <#{f['review_channel_id']}> • `{len(f['questions'])}Q` • CD `{f['cooldown_hours']}h`"
            for f in forms
        ]
        await interaction.response.send_message(
            embed=discord.Embed(title="Application Forms", description="\n".join(lines), color=EMBED_COLOR),
            ephemeral=True,
        )

    @app_commands.command(name="edit", description="Update channels, roles, questions, or cooldown on a form")
    @app_commands.describe(interview_panel_id="Ticket panel ID (pass 0 to unlink)")
    async def af_edit(
        self,
        interaction: discord.Interaction,
        form_id: int,
        review_channel: Optional[discord.TextChannel] = None,
        reviewer_role: Optional[discord.Role] = None,
        accept_role: Optional[discord.Role] = None,
        remove_role: Optional[discord.Role] = None,
        log_channel: Optional[discord.TextChannel] = None,
        interview_panel_id: Optional[int] = None,
        cooldown_hours: Optional[app_commands.Range[int, 0, 720]] = None,
        questions: Optional[str] = None,
        emoji: Optional[str] = None,
    ):
        form = get_form(self.bot, interaction.guild.id, form_id)
        if not form:
            await interaction.response.send_message("Form ID not found.", ephemeral=True)
            return
        for role, label in ((accept_role, "accept_role"), (remove_role, "remove_role")):
            r_err = validate_assignable_role(role, label)
            if r_err:
                await interaction.response.send_message(f"❌ {r_err}", ephemeral=True)
                return

        updates: dict = {}
        if review_channel is not None:
            updates["review_channel_id"] = review_channel.id
        if reviewer_role is not None:
            updates["reviewer_role_id"] = reviewer_role.id
        if accept_role is not None:
            updates["accept_role_id"] = accept_role.id
        if remove_role is not None:
            updates["remove_role_id"] = remove_role.id
        if log_channel is not None:
            updates["log_channel_id"] = log_channel.id
        if interview_panel_id is not None:
            updates["interview_panel_id"] = None if interview_panel_id <= 0 else interview_panel_id
        if cooldown_hours is not None:
            updates["cooldown_hours"] = cooldown_hours
        if emoji is not None:
            updates["emoji"] = sanitize_emoji(emoji)
        if questions is not None:
            q_list = [q.strip() for q in questions.split("|") if q.strip()][:5]
            if not q_list:
                await interaction.response.send_message("Questions cannot be empty.", ephemeral=True)
                return
            updates["questions_json"] = json.dumps(q_list)
        if not updates:
            await interaction.response.send_message("Specify at least one field to update.", ephemeral=True)
            return

        set_clause = ", ".join(f"{k}=?" for k in updates)
        conn = self.bot.get_db(interaction.guild.id)
        conn.execute(f"UPDATE app_forms SET {set_clause} WHERE id=?", (*updates.values(), form_id))
        conn.commit()
        await interaction.response.send_message(f"✅ Updated application form **`#{form_id}`**.", ephemeral=True)

    @app_commands.command(name="toggle", description="Open or close an application form")
    async def af_toggle(self, interaction: discord.Interaction, form_id: int, enabled: bool):
        ensure_app_tables(self.bot, interaction.guild.id)
        conn = self.bot.get_db(interaction.guild.id)
        cur = conn.execute("UPDATE app_forms SET enabled=? WHERE id=?", (int(enabled), form_id))
        conn.commit()
        if cur.rowcount == 0:
            await interaction.response.send_message(f"❌ Application form `#{form_id}` not found.", ephemeral=True)
            return
        await interaction.response.send_message(
            f"✅ Application form `#{form_id}` is now **{'OPEN' if enabled else 'CLOSED'}**.",
            ephemeral=True,
        )

    @app_commands.command(name="delete", description="Delete an application form by ID")
    async def af_delete(self, interaction: discord.Interaction, form_id: int):
        ensure_app_tables(self.bot, interaction.guild.id)
        conn = self.bot.get_db(interaction.guild.id)
        cur = conn.execute("DELETE FROM app_forms WHERE id=?", (form_id,))
        conn.commit()
        if cur.rowcount == 0:
            await interaction.response.send_message(f"❌ Application form `#{form_id}` not found.", ephemeral=True)
            return
        await interaction.response.send_message(f"✅ Deleted application form `#{form_id}`.", ephemeral=True)

    @app_commands.command(name="send", description="Post an application panel (buttons or dropdown)")
    @app_commands.choices(style=[
        app_commands.Choice(name="buttons", value="buttons"),
        app_commands.Choice(name="dropdown", value="dropdown"),
    ])
    async def af_send(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        form_ids: str,
        style: app_commands.Choice[str],
        title: str = "Applications",
        description: str = "Select a role below to submit your application for staff review.",
    ):
        ids = list(dict.fromkeys(int(x.strip()) for x in form_ids.split(",") if x.strip().isdigit()))
        forms = [f for fid in ids if (f := get_form(self.bot, interaction.guild.id, fid)) is not None][:25]
        if not forms:
            await interaction.response.send_message("Pass valid comma-separated form IDs (e.g. `1,2`).", ephemeral=True)
            return

        clean_title = (title.strip() or "Applications")[:256]
        clean_desc = (description.strip() or "Select a role below to apply.")[:1500]
        embed = discord.Embed(title=clean_title, description=clean_desc, color=EMBED_COLOR)
        budget = 5800 - len(clean_title) - len(clean_desc)
        for f in forms:
            state = "Open" if f["enabled"] else "Closed"
            fname = f"{f['emoji']} {f['name']} ({state})"[:256]
            fval = (f["description"] or "—")[:180]
            if budget - (len(fname) + len(fval)) < 0:
                break
            embed.add_field(name=fname, value=fval, inline=False)
            budget -= len(fname) + len(fval)

        try:
            if style.value == "dropdown":
                view = AppDropdownView(self.bot, forms, timeout=None)
                msg = await channel.send(embed=embed, view=view)
                conn = self.bot.get_db(interaction.guild.id)
                conn.execute(
                    "INSERT OR REPLACE INTO app_dropdowns (message_id, channel_id, form_ids_json) VALUES (?, ?, ?)",
                    (msg.id, channel.id, json.dumps([f["id"] for f in forms])),
                )
                conn.commit()
                self.bot.add_view(view, message_id=msg.id)
            else:
                view = discord.ui.View(timeout=None)
                for f in forms:
                    view.add_item(AppOpenButton(f["id"], label=f["name"], emoji=f["emoji"]))
                await channel.send(embed=embed, view=view)
        except (discord.Forbidden, discord.HTTPException) as exc:
            await interaction.response.send_message(
                f"❌ Could not post application panel in {channel.mention}: {exc}",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(f"✅ Posted application panel in {channel.mention}.", ephemeral=True)

    @app_commands.command(name="queue", description="Show pending and interview-stage applications")
    async def af_queue(self, interaction: discord.Interaction, form_id: Optional[int] = None):
        ensure_app_tables(self.bot, interaction.guild.id)
        cur = self.bot.get_db(interaction.guild.id).cursor()
        if form_id is not None:
            cur.execute(
                "SELECT id, form_id, applicant_id, status, review_channel_id, review_message_id "
                "FROM applications WHERE form_id=? AND status IN ('pending', 'interview') ORDER BY id ASC LIMIT 25",
                (form_id,),
            )
        else:
            cur.execute(
                "SELECT id, form_id, applicant_id, status, review_channel_id, review_message_id "
                "FROM applications WHERE status IN ('pending', 'interview') ORDER BY id ASC LIMIT 25",
            )
        rows = cur.fetchall()
        if not rows:
            await interaction.response.send_message("Review queue is empty!", ephemeral=True)
            return
        lines = []
        for aid, fid, uid, status, rcid, rmid in rows:
            up, down = get_vote_counts(self.bot, interaction.guild.id, aid)
            jump = (
                f" • [Jump](https://discord.com/channels/{interaction.guild.id}/{rcid}/{rmid})"
                if rcid and rmid
                else ""
            )
            lines.append(
                f"`#{aid}` (Form `{fid}`) <@{uid}> — {STATUS_BADGES.get(status, status)} • 👍{up}/👎{down}{jump}"
            )
        await interaction.response.send_message(
            embed=discord.Embed(title="Application Review Queue", description="\n".join(lines), color=EMBED_COLOR),
            ephemeral=True,
        )

    @app_commands.command(name="stats", description="Show server application statistics")
    async def af_stats(self, interaction: discord.Interaction):
        ensure_app_tables(self.bot, interaction.guild.id)
        cur = self.bot.get_db(interaction.guild.id).cursor()
        cur.execute("SELECT status, COUNT(*) FROM applications GROUP BY status")
        counts = dict(cur.fetchall())
        desc = "\n".join(f"{badge}: **{counts.get(key, 0)}**" for key, badge in STATUS_BADGES.items())
        await interaction.response.send_message(
            embed=discord.Embed(title=f"Application Stats • {interaction.guild.name}", description=desc, color=EMBED_COLOR),
            ephemeral=True,
        )


class AppGroup(app_commands.Group):
    def __init__(self, bot: commands.Bot):
        super().__init__(
            name="app",
            description="Apply, check status, withdraw, or review applications",
            guild_only=True,
        )
        self.bot = bot

    @app_commands.command(name="apply", description="Apply to an open form directly")
    async def a_apply(self, interaction: discord.Interaction, form_id: Optional[int] = None):
        if not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("Run this inside a server.", ephemeral=True)
            return
        forms = [f for f in list_forms(self.bot, interaction.guild.id) if f["enabled"]]
        if not forms:
            await interaction.response.send_message("No open application forms right now.", ephemeral=True)
            return
        if form_id is not None:
            form = get_form(self.bot, interaction.guild.id, form_id)
            if not form:
                await interaction.response.send_message("Form ID not found.", ephemeral=True)
                return
            err = check_eligibility(self.bot, interaction.guild, interaction.user, form)
            if err:
                await interaction.response.send_message(f"❌ {err}", ephemeral=True)
                return
            await interaction.response.send_modal(AppSubmitModal(form))
            return
        await interaction.response.send_message(
            "Choose an application form:",
            view=AppDropdownView(self.bot, forms, custom_id=f"app:sel:{interaction.id}", timeout=180),
            ephemeral=True,
        )

    @app_commands.command(name="status", description="Check your applications (or a specific app ID)")
    async def a_status(self, interaction: discord.Interaction, app_id: Optional[int] = None):
        ensure_app_tables(self.bot, interaction.guild.id)
        cur = self.bot.get_db(interaction.guild.id).cursor()
        if app_id is not None:
            app = get_application(self.bot, interaction.guild.id, app_id)
            if not app:
                await interaction.response.send_message("Application not found.", ephemeral=True)
                return
            form = get_form(self.bot, interaction.guild.id, app["form_id"])
            if app["applicant_id"] != interaction.user.id and not is_reviewer(
                interaction.guild, interaction.user, form["reviewer_role_id"] if form else None
            ):
                await interaction.response.send_message("You can only view your own applications.", ephemeral=True)
                return
            embed = discord.Embed(
                title=f"Application #{app['id']} — {form['name'] if form else 'Form'}",
                description=(
                    f"**Status:** {STATUS_BADGES.get(app['status'], app['status'])}\n"
                    f"**Submitted:** <t:{int(app['created_at'])}:R>"
                    + (f"\n**Decision Note:** {app['decision_reason']}" if app["decision_reason"] else "")
                ),
                color=EMBED_COLOR,
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        cur.execute(
            "SELECT id, form_id, status, created_at FROM applications WHERE applicant_id=? ORDER BY id DESC LIMIT 10",
            (interaction.user.id,),
        )
        rows = cur.fetchall()
        if not rows:
            await interaction.response.send_message("You haven't submitted any applications in this server yet.", ephemeral=True)
            return
        lines = [
            f"`#{aid}` Form `{fid}` — {STATUS_BADGES.get(st, st)} (<t:{int(ts)}:R>)"
            for aid, fid, st, ts in rows
        ]
        await interaction.response.send_message(
            embed=discord.Embed(title="Your Applications", description="\n".join(lines), color=EMBED_COLOR),
            ephemeral=True,
        )

    @app_commands.command(name="withdraw", description="Withdraw your pending application")
    async def a_withdraw(self, interaction: discord.Interaction, app_id: int):
        ensure_app_tables(self.bot, interaction.guild.id)
        conn = self.bot.get_db(interaction.guild.id)
        cur = conn.execute(
            "UPDATE applications SET status='withdrawn', decided_at=? "
            "WHERE id=? AND applicant_id=? AND status IN ('pending', 'interview')",
            (time.time(), app_id, interaction.user.id),
        )
        if cur.rowcount == 0:
            app = get_application(self.bot, interaction.guild.id, app_id)
            if not app or app["applicant_id"] != interaction.user.id:
                await interaction.response.send_message("Application not found or not yours.", ephemeral=True)
            else:
                await interaction.response.send_message(
                    f"Cannot withdraw an application that is `{app['status']}`.",
                    ephemeral=True,
                )
            return
        conn.commit()
        await refresh_review_message(self.bot, interaction.guild, app_id)
        await interaction.response.send_message(f"✅ Withdrew application **#{app_id}**.", ephemeral=True)

    @app_commands.command(name="view", description="View a submitted application (Reviewers)")
    async def a_view(self, interaction: discord.Interaction, app_id: int):
        app = get_application(self.bot, interaction.guild.id, app_id)
        if not app:
            await interaction.response.send_message("Application not found.", ephemeral=True)
            return
        form = get_form(self.bot, interaction.guild.id, app["form_id"])
        if not is_reviewer(interaction.guild, interaction.user, form["reviewer_role_id"] if form else None):
            await interaction.response.send_message("Reviewers only.", ephemeral=True)
            return
        await interaction.response.send_message(
            embed=build_review_embed(self.bot, interaction.guild, app, form),
            ephemeral=True,
        )

    @app_commands.command(name="accept", description="Accept an application (Reviewers)")
    async def a_accept(self, interaction: discord.Interaction, app_id: int, reason: str = ""):
        app = get_application(self.bot, interaction.guild.id, app_id)
        if not app:
            await interaction.response.send_message("Application not found.", ephemeral=True)
            return
        form = get_form(self.bot, interaction.guild.id, app["form_id"])
        if not is_reviewer(interaction.guild, interaction.user, form["reviewer_role_id"] if form else None):
            await interaction.response.send_message("Reviewers only.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        ok, msg = await finalize_decision(self.bot, interaction.guild, app_id, "accepted", interaction.user.id, reason)
        await interaction.followup.send(f"{'✅' if ok else '❌'} {msg}", ephemeral=True)

    @app_commands.command(name="deny", description="Deny an application (Reviewers)")
    async def a_deny(self, interaction: discord.Interaction, app_id: int, reason: str = ""):
        app = get_application(self.bot, interaction.guild.id, app_id)
        if not app:
            await interaction.response.send_message("Application not found.", ephemeral=True)
            return
        form = get_form(self.bot, interaction.guild.id, app["form_id"])
        if not is_reviewer(interaction.guild, interaction.user, form["reviewer_role_id"] if form else None):
            await interaction.response.send_message("Reviewers only.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        ok, msg = await finalize_decision(self.bot, interaction.guild, app_id, "denied", interaction.user.id, reason)
        await interaction.followup.send(f"{'✅' if ok else '❌'} {msg}", ephemeral=True)

    @app_commands.command(name="interview", description="Move an application to interview stage (Reviewers)")
    async def a_interview(self, interaction: discord.Interaction, app_id: int):
        app = get_application(self.bot, interaction.guild.id, app_id)
        if not app:
            await interaction.response.send_message("Application not found.", ephemeral=True)
            return
        form = get_form(self.bot, interaction.guild.id, app["form_id"])
        if not is_reviewer(interaction.guild, interaction.user, form["reviewer_role_id"] if form else None):
            await interaction.response.send_message("Reviewers only.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        ok, msg = await start_interview(self.bot, interaction.guild, app_id, interaction.user.id)
        await interaction.followup.send(f"{'✅' if ok else '❌'} {msg}", ephemeral=True)


# ================= COG =================
class ApplicationsCog(commands.Cog, name="Applications"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.interview_in_flight: set[tuple[int, int]] = set()
        self.submitting_apps: set[tuple[int, int, int]] = set()
        self._views_loaded = False
        self._dynamic_items = (AppOpenButton, AppActionButton)
        self.form_group = AppFormGroup(bot)
        self.app_group = AppGroup(bot)

    async def cog_load(self):
        self.bot.add_dynamic_items(*self._dynamic_items)
        self.bot.tree.add_command(self.form_group)
        self.bot.tree.add_command(self.app_group)

    async def cog_unload(self):
        self.bot.remove_dynamic_items(*self._dynamic_items)
        if self.bot.tree.get_command(self.form_group.name):
            self.bot.tree.remove_command(self.form_group.name)
        if self.bot.tree.get_command(self.app_group.name):
            self.bot.tree.remove_command(self.app_group.name)

    @commands.Cog.listener()
    async def on_ready(self):
        if self._views_loaded:
            return
        self._views_loaded = True
        for guild in self.bot.guilds:
            ensure_app_tables(self.bot, guild.id)
            cur = self.bot.get_db(guild.id).cursor()
            cur.execute("SELECT message_id, form_ids_json FROM app_dropdowns")
            for msg_id, raw_ids in cur.fetchall():
                fids = list(dict.fromkeys(_safe_json_list(raw_ids)))
                forms = [f for fid in fids if isinstance(fid, int) and (f := get_form(self.bot, guild.id, fid)) is not None]
                if forms:
                    self.bot.add_view(AppDropdownView(self.bot, forms, timeout=None), message_id=msg_id)

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild):
        self.interview_in_flight = {k for k in self.interview_in_flight if k[0] != guild.id}
        self.submitting_apps = {k for k in self.submitting_apps if k[0] != guild.id}


async def setup(bot: commands.Bot):
    await bot.add_cog(ApplicationsCog(bot))
