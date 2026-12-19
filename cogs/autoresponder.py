import re
import time
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

EMBED_COLOR = discord.Color(0x2B2D31)
MAX_RULES_PER_GUILD = 50
MAX_REGEX_MSG_LEN = 500
NESTED_QUANT_RE = re.compile(r"\([^)]*(?:[+*]|\{\d+,?\d*\})[^)]*\)(?:[+*]|\{\d+,?\d*\})")


def ensure_ar_tables(bot: commands.Bot, guild_id: int) -> None:
    conn = bot.get_db(guild_id)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS auto_responders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trigger TEXT NOT NULL,
            response TEXT NOT NULL,
            match_mode TEXT NOT NULL DEFAULT 'contains',
            channel_id INTEGER,
            use_reply INTEGER NOT NULL DEFAULT 1,
            use_embed INTEGER NOT NULL DEFAULT 0,
            cooldown INTEGER NOT NULL DEFAULT 5,
            enabled INTEGER NOT NULL DEFAULT 1
        )
    """)
    conn.commit()


def _get_cfg(bot: commands.Bot, guild_id: int, key: str, default: str = "") -> str:
    cur = bot.get_db(guild_id).cursor()
    cur.execute("SELECT value FROM config WHERE key = ?", (key,))
    row = cur.fetchone()
    return row[0] if row else default


def _render(text: str, message: discord.Message) -> str:
    return (
        text
        .replace("{user.mention}", message.author.mention)
        .replace("{user.name}", message.author.name)
        .replace("{server.name}", message.guild.name if message.guild else "")
        .replace("{channel.mention}", getattr(message.channel, "mention", ""))
    )


@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
class AutoResponderCog(
    commands.GroupCog,
    name="AutoResponder",
    group_name="autoresponder",
    group_description="Manage automatic responses to messages",
):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.cooldowns: dict[tuple[int, int, int], float] = {}

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild):
        self.cooldowns = {k: v for k, v in self.cooldowns.items() if k[0] != guild.id}

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if not message.guild or message.author.bot or message.webhook_id is not None:
            return
        if not message.content:
            return
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return

        # Never reply inside TripWire or to prefix commands
        tw_cid = _get_cfg(self.bot, message.guild.id, "tripwire_channel_id", "")
        if tw_cid.isdigit() and message.channel.id == int(tw_cid):
            return
        prefixes = getattr(self.bot, "prefixes", {})
        prefix = prefixes.get(message.guild.id)
        if prefix is None:
            prefix = _get_cfg(self.bot, message.guild.id, "prefix", "b2!")
        if prefix and message.content.startswith(prefix):
            return

        ensure_ar_tables(self.bot, message.guild.id)
        cur = self.bot.get_db(message.guild.id).cursor()
        cur.execute(
            "SELECT id, trigger, response, match_mode, channel_id, use_reply, use_embed, cooldown "
            "FROM auto_responders WHERE enabled = 1 ORDER BY id ASC"
        )
        rows = cur.fetchall()
        if not rows:
            return

        lowered = message.content.lower().strip()
        now = time.monotonic()

        if len(self.cooldowns) > 2000:
            self.cooldowns = {k: v for k, v in self.cooldowns.items() if v > now}

        for rid, trigger, response, mode, cid, use_reply, use_embed, cd in rows:
            if cid and message.channel.id != cid:
                continue

            trig_l = trigger.lower().strip()
            matched = False
            if mode == "exact":
                matched = lowered == trig_l
            elif mode == "startswith":
                matched = lowered.startswith(trig_l)
            elif mode == "contains":
                matched = trig_l in lowered
            elif mode == "regex":
                if len(message.content) > MAX_REGEX_MSG_LEN:
                    continue
                try:
                    matched = re.search(trigger, message.content, re.IGNORECASE) is not None
                except re.error:
                    continue

            if not matched:
                continue

            ck = (message.guild.id, rid, message.author.id)
            if self.cooldowns.get(ck, 0.0) > now:
                continue
            self.cooldowns[ck] = now + max(1, cd)

            rendered = _render(response, message)[:2000]
            allowed = discord.AllowedMentions(everyone=False, roles=False, users=True)
            try:
                if use_embed:
                    embed = discord.Embed(description=rendered, color=EMBED_COLOR)
                    if use_reply:
                        await message.reply(embed=embed, mention_author=False, allowed_mentions=allowed)
                    else:
                        await message.channel.send(embed=embed, allowed_mentions=allowed)
                else:
                    if use_reply:
                        await message.reply(rendered, mention_author=False, allowed_mentions=allowed)
                    else:
                        await message.channel.send(rendered, allowed_mentions=allowed)
            except (discord.Forbidden, discord.HTTPException):
                pass
            break  # Fire only the first matching rule per message

    @app_commands.command(name="add", description="Add an auto-responder rule")
    @app_commands.choices(match_mode=[
        app_commands.Choice(name="contains", value="contains"),
        app_commands.Choice(name="exact", value="exact"),
        app_commands.Choice(name="startswith", value="startswith"),
        app_commands.Choice(name="regex", value="regex"),
    ])
    async def ar_add(
        self,
        interaction: discord.Interaction,
        trigger: str,
        response: str,
        match_mode: app_commands.Choice[str],
        channel: Optional[discord.TextChannel] = None,
        reply: bool = True,
        embed: bool = False,
        cooldown: app_commands.Range[int, 1, 3600] = 5,
    ):
        clean_trigger = trigger.strip()
        clean_response = response.strip()
        if not clean_trigger:
            await interaction.response.send_message("❌ Trigger cannot be empty or spaces only.", ephemeral=True)
            return
        if not clean_response:
            await interaction.response.send_message("❌ Response cannot be empty or spaces only.", ephemeral=True)
            return
        if match_mode.value == "regex":
            if len(clean_trigger) > 120 or NESTED_QUANT_RE.search(clean_trigger):
                await interaction.response.send_message(
                    "❌ Regex must be ≤ 120 characters and cannot use nested quantifiers like `(a+)+`.",
                    ephemeral=True,
                )
                return
            try:
                re.compile(clean_trigger, re.IGNORECASE)
            except re.error as exc:
                await interaction.response.send_message(f"❌ Invalid regex: `{exc}`", ephemeral=True)
                return

        ensure_ar_tables(self.bot, interaction.guild.id)
        conn = self.bot.get_db(interaction.guild.id)
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM auto_responders")
        if cur.fetchone()[0] >= MAX_RULES_PER_GUILD:
            await interaction.response.send_message(
                f"❌ Limit reached ({MAX_RULES_PER_GUILD} auto-responder rules per server).",
                ephemeral=True,
            )
            return

        cur = conn.execute(
            "INSERT INTO auto_responders (trigger, response, match_mode, channel_id, use_reply, use_embed, cooldown) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                clean_trigger[:120],
                clean_response[:1500],
                match_mode.value,
                channel.id if channel else None,
                int(reply),
                int(embed),
                cooldown,
            ),
        )
        rid = cur.lastrowid
        conn.commit()
        await interaction.response.send_message(
            f"✅ Added auto-responder **`#{rid}`** (`{match_mode.value}`: `{clean_trigger[:60]}`, cooldown `{cooldown}s`).",
            ephemeral=True,
        )

    @app_commands.command(name="remove", description="Delete an auto-responder rule by ID")
    async def ar_remove(self, interaction: discord.Interaction, rule_id: int):
        ensure_ar_tables(self.bot, interaction.guild.id)
        conn = self.bot.get_db(interaction.guild.id)
        cur = conn.execute("DELETE FROM auto_responders WHERE id=?", (rule_id,))
        conn.commit()
        if cur.rowcount == 0:
            await interaction.response.send_message(f"❌ Auto-responder `#{rule_id}` not found.", ephemeral=True)
            return
        self.cooldowns = {
            k: v for k, v in self.cooldowns.items() if not (k[0] == interaction.guild.id and k[1] == rule_id)
        }
        await interaction.response.send_message(f"✅ Removed auto-responder `#{rule_id}`.", ephemeral=True)

    @app_commands.command(name="toggle", description="Enable or disable a rule by ID")
    async def ar_toggle(self, interaction: discord.Interaction, rule_id: int, enabled: bool):
        ensure_ar_tables(self.bot, interaction.guild.id)
        conn = self.bot.get_db(interaction.guild.id)
        cur = conn.execute("UPDATE auto_responders SET enabled=? WHERE id=?", (int(enabled), rule_id))
        conn.commit()
        if cur.rowcount == 0:
            await interaction.response.send_message(f"❌ Auto-responder `#{rule_id}` not found.", ephemeral=True)
            return
        await interaction.response.send_message(
            f"✅ Rule `#{rule_id}` is now **{'ON' if enabled else 'OFF'}**.",
            ephemeral=True,
        )

    @app_commands.command(name="list", description="List auto-responder rules in this server")
    async def ar_list(self, interaction: discord.Interaction):
        ensure_ar_tables(self.bot, interaction.guild.id)
        cur = self.bot.get_db(interaction.guild.id).cursor()
        cur.execute(
            "SELECT id, trigger, match_mode, channel_id, cooldown, enabled "
            "FROM auto_responders ORDER BY id ASC"
        )
        rows = cur.fetchall()
        if not rows:
            await interaction.response.send_message("No auto-responders configured yet.", ephemeral=True)
            return
        lines = [
            f"`#{rid}` {'🟢' if en else '🔴'} **{mode}:** `{trig[:40]}`"
            + (f" in <#{cid}>" if cid else " (all channels)")
            + f" • `{cd}s`"
            for rid, trig, mode, cid, cd, en in rows[:25]
        ]
        embed = discord.Embed(title="Auto-Responders", description="\n".join(lines), color=EMBED_COLOR)
        if len(rows) > 25:
            embed.set_footer(text=f"Showing 25 of {len(rows)} rules.")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="clear", description="Delete all auto-responder rules in this server")
    async def ar_clear(self, interaction: discord.Interaction):
        ensure_ar_tables(self.bot, interaction.guild.id)
        conn = self.bot.get_db(interaction.guild.id)
        cur = conn.execute("DELETE FROM auto_responders")
        conn.commit()
        self.cooldowns = {k: v for k, v in self.cooldowns.items() if k[0] != interaction.guild.id}
        await interaction.response.send_message(
            f"🛑 Cleared **{cur.rowcount}** auto-responder rule(s) for this server.",
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(AutoResponderCog(bot))
