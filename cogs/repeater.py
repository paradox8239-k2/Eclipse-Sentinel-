import re
import time
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

EMBED_COLOR = discord.Color(0x2B2D31)
MAX_ACTIVE_JOBS_PER_GUILD = 10
MIN_INTERVAL_SECONDS = 2
MAX_INTERVAL_SECONDS = 30 * 86400  # 30 days
DURATION_RE = re.compile(r"(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", re.IGNORECASE)


def parse_wait(raw: str) -> Optional[int]:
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


def fmt_wait(seconds: int) -> str:
    seconds = max(0, int(seconds))
    parts = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        val, seconds = divmod(seconds, size)
        if val:
            parts.append(f"{val}{unit}")
    return "".join(parts) or "0s"


def ensure_repeat_tables(bot: commands.Bot, guild_id: int) -> None:
    conn = bot.get_db(guild_id)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS repeat_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id INTEGER NOT NULL,
            content TEXT NOT NULL,
            use_embed INTEGER NOT NULL DEFAULT 0,
            allow_pings INTEGER NOT NULL DEFAULT 0,
            delete_previous INTEGER NOT NULL DEFAULT 0,
            last_message_id INTEGER,
            interval_seconds INTEGER NOT NULL,
            remaining_count INTEGER NOT NULL,
            total_count INTEGER NOT NULL,
            next_run_at REAL NOT NULL,
            paused INTEGER NOT NULL DEFAULT 0,
            label TEXT,
            created_by INTEGER NOT NULL
        )
    """)
    conn.commit()


@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
class RepeaterCog(
    commands.GroupCog,
    name="Repeater",
    group_name="repeat",
    group_description="Schedule repeated admin messages with custom count and wait timer",
):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self):
        if not self.repeat_loop.is_running():
            self.repeat_loop.start()

    async def cog_unload(self):
        if self.repeat_loop.is_running():
            self.repeat_loop.cancel()

    @tasks.loop(seconds=2)
    async def repeat_loop(self):
        now = time.time()
        for guild in self.bot.guilds:
            ensure_repeat_tables(self.bot, guild.id)
            conn = self.bot.get_db(guild.id)
            cur = conn.cursor()
            cur.execute(
                "SELECT id, channel_id, content, use_embed, allow_pings, delete_previous, "
                "last_message_id, interval_seconds, remaining_count "
                "FROM repeat_jobs WHERE paused = 0 AND next_run_at <= ?",
                (now,),
            )
            due = cur.fetchall()
            for jid, cid, content, use_embed, allow_pings, del_prev, last_mid, interval, remaining in due:
                ch = guild.get_channel(cid)
                if not isinstance(ch, discord.TextChannel):
                    conn.execute("DELETE FROM repeat_jobs WHERE id=?", (jid,))
                    conn.commit()
                    continue

                if del_prev and last_mid:
                    try:
                        prev_msg = await ch.fetch_message(last_mid)
                        await prev_msg.delete()
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        pass

                allowed = (
                    discord.AllowedMentions(everyone=True, roles=True, users=True)
                    if allow_pings
                    else discord.AllowedMentions(everyone=False, roles=False, users=True)
                )
                try:
                    if use_embed:
                        sent = await ch.send(
                            embed=discord.Embed(description=content, color=EMBED_COLOR),
                            allowed_mentions=allowed,
                        )
                    else:
                        sent = await ch.send(content, allowed_mentions=allowed)
                except (discord.Forbidden, discord.HTTPException) as exc:
                    print(f"[{guild.id}] Repeat job #{jid} auto-paused: {exc}")
                    conn.execute("UPDATE repeat_jobs SET paused=1 WHERE id=?", (jid,))
                    conn.commit()
                    continue

                new_remaining = remaining - 1
                if new_remaining <= 0:
                    conn.execute("DELETE FROM repeat_jobs WHERE id=?", (jid,))
                else:
                    conn.execute(
                        "UPDATE repeat_jobs SET remaining_count=?, last_message_id=?, next_run_at=? WHERE id=?",
                        (new_remaining, sent.id, time.time() + interval, jid),
                    )
                conn.commit()

    @repeat_loop.before_loop
    async def before_repeat_loop(self):
        await self.bot.wait_until_ready()

    @app_commands.command(name="start", description="Start sending a repeated message")
    @app_commands.describe(
        channel="Channel where the message will be sent",
        message="Message text to repeat",
        count="Total number of messages to send (1–500)",
        wait="Wait between messages (e.g. 5s, 30s, 2m, 1h, 1d — 2s to 30d)",
        embed="Send inside a dark-mode embed",
        delete_previous="Delete the previous repeat message before sending the next",
        allow_pings="Allow @everyone / role pings (default: False)",
        start_immediately="True = send #1 right away; False = wait first",
        label="Optional short name to identify this job",
    )
    async def rep_start(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        message: str,
        count: app_commands.Range[int, 1, 500],
        wait: str,
        embed: bool = False,
        delete_previous: bool = False,
        allow_pings: bool = False,
        start_immediately: bool = True,
        label: Optional[str] = None,
    ):
        clean_msg = message.strip()
        if not clean_msg:
            await interaction.response.send_message("❌ Message cannot be empty or spaces only.", ephemeral=True)
            return

        interval = parse_wait(wait)
        if interval is None or interval < MIN_INTERVAL_SECONDS or interval > MAX_INTERVAL_SECONDS:
            await interaction.response.send_message(
                f"❌ Wait time must be between `{MIN_INTERVAL_SECONDS}s` and `30d` (examples: `5s`, `30s`, `2m`, `1h`).",
                ephemeral=True,
            )
            return

        if allow_pings and isinstance(interaction.user, discord.Member):
            caller_perms = channel.permissions_for(interaction.user)
            if not (caller_perms.mention_everyone or caller_perms.administrator):
                await interaction.response.send_message(
                    f"❌ You need **Mention @everyone** permission in {channel.mention} to set `allow_pings:True`.",
                    ephemeral=True,
                )
                return

        if interaction.guild.me:
            bot_perms = channel.permissions_for(interaction.guild.me)
            missing = []
            if not bot_perms.view_channel:
                missing.append("View Channel")
            if not bot_perms.send_messages:
                missing.append("Send Messages")
            if embed and not bot_perms.embed_links:
                missing.append("Embed Links")
            if delete_previous and not bot_perms.manage_messages:
                missing.append("Manage Messages")
            if missing:
                await interaction.response.send_message(
                    f"❌ Missing permission(s) in {channel.mention}: **{', '.join(missing)}**.",
                    ephemeral=True,
                )
                return

        ensure_repeat_tables(self.bot, interaction.guild.id)
        conn = self.bot.get_db(interaction.guild.id)
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM repeat_jobs")
        if cur.fetchone()[0] >= MAX_ACTIVE_JOBS_PER_GUILD:
            await interaction.response.send_message(
                f"❌ Limit reached ({MAX_ACTIVE_JOBS_PER_GUILD} repeat jobs per server). Stop one first with `/repeat stop`.",
                ephemeral=True,
            )
            return

        first_run = time.time() if start_immediately else (time.time() + interval)
        clean_label = (label or "").strip()[:40] or None
        cur = conn.execute(
            "INSERT INTO repeat_jobs (channel_id, content, use_embed, allow_pings, delete_previous, "
            "interval_seconds, remaining_count, total_count, next_run_at, paused, label, created_by) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
            (
                channel.id,
                clean_msg[:2000],
                int(embed),
                int(allow_pings),
                int(delete_previous),
                interval,
                count,
                count,
                first_run,
                clean_label,
                interaction.user.id,
            ),
        )
        jid = cur.lastrowid
        conn.commit()
        await interaction.response.send_message(
            f"✅ Started repeat job **`#{jid}`** in {channel.mention}: **{count}** message(s), "
            f"waiting **{fmt_wait(interval)}** between sends."
            + (f" (Label: `{clean_label}`)" if clean_label else ""),
            ephemeral=True,
        )

    @app_commands.command(name="list", description="List active and paused repeat jobs")
    async def rep_list(self, interaction: discord.Interaction):
        ensure_repeat_tables(self.bot, interaction.guild.id)
        cur = self.bot.get_db(interaction.guild.id).cursor()
        cur.execute(
            "SELECT id, channel_id, interval_seconds, remaining_count, total_count, next_run_at, paused, label "
            "FROM repeat_jobs ORDER BY id ASC"
        )
        rows = cur.fetchall()
        if not rows:
            await interaction.response.send_message("No active or paused repeat jobs.", ephemeral=True)
            return
        lines = []
        for jid, cid, interval, rem, total, nra, paused, label in rows:
            status = "⏸️ Paused" if paused else f"Next <t:{int(nra)}:R>"
            tag = f" `{label}`" if label else ""
            lines.append(f"`#{jid}`{tag} in <#{cid}> — **{rem}/{total}** left • every `{fmt_wait(interval)}` • {status}")
        await interaction.response.send_message(
            embed=discord.Embed(title="Repeat Message Jobs", description="\n".join(lines), color=EMBED_COLOR),
            ephemeral=True,
        )

    @app_commands.command(name="pause", description="Pause a repeat job")
    async def rep_pause(self, interaction: discord.Interaction, job_id: int):
        ensure_repeat_tables(self.bot, interaction.guild.id)
        conn = self.bot.get_db(interaction.guild.id)
        cur = conn.execute("UPDATE repeat_jobs SET paused=1 WHERE id=?", (job_id,))
        conn.commit()
        if cur.rowcount == 0:
            await interaction.response.send_message(f"❌ Repeat job `#{job_id}` not found.", ephemeral=True)
            return
        await interaction.response.send_message(f"⏸️ Paused job `#{job_id}`.", ephemeral=True)

    @app_commands.command(name="resume", description="Resume a paused repeat job")
    async def rep_resume(self, interaction: discord.Interaction, job_id: int):
        ensure_repeat_tables(self.bot, interaction.guild.id)
        conn = self.bot.get_db(interaction.guild.id)
        cur = conn.execute("UPDATE repeat_jobs SET paused=0, next_run_at=? WHERE id=?", (time.time(), job_id))
        conn.commit()
        if cur.rowcount == 0:
            await interaction.response.send_message(f"❌ Repeat job `#{job_id}` not found.", ephemeral=True)
            return
        await interaction.response.send_message(f"▶️ Resumed job `#{job_id}`.", ephemeral=True)

    @app_commands.command(name="stop", description="Stop and delete a repeat job")
    async def rep_stop(self, interaction: discord.Interaction, job_id: int):
        ensure_repeat_tables(self.bot, interaction.guild.id)
        conn = self.bot.get_db(interaction.guild.id)
        cur = conn.execute("DELETE FROM repeat_jobs WHERE id=?", (job_id,))
        conn.commit()
        if cur.rowcount == 0:
            await interaction.response.send_message(f"❌ Repeat job `#{job_id}` not found.", ephemeral=True)
            return
        await interaction.response.send_message(f"🛑 Stopped and deleted job `#{job_id}`.", ephemeral=True)

    @app_commands.command(name="stop-all", description="Stop all repeat jobs in this server")
    async def rep_stop_all(self, interaction: discord.Interaction):
        ensure_repeat_tables(self.bot, interaction.guild.id)
        conn = self.bot.get_db(interaction.guild.id)
        cur = conn.execute("DELETE FROM repeat_jobs")
        conn.commit()
        await interaction.response.send_message(
            f"🛑 Stopped **{cur.rowcount}** repeat job(s) in this server.",
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(RepeaterCog(bot))
