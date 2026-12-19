import asyncio
import io
import os
import re
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

try:
    from PIL import Image, ImageDraw, ImageFont, ImageOps

    Image.MAX_IMAGE_PIXELS = 25_000_000
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

EMBED_COLOR = discord.Color(0x2B2D31)
DATA_DIR = "data"
CARD_W, CARD_H = 900, 320
MAX_BG_BYTES = 8 * 1024 * 1024
HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")

# Theme presets: (gradient_start, gradient_end, accent_rgb, subtitle_rgb)
CARD_THEMES: dict[
    str,
    tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]],
] = {
    "monochrome": ((10, 10, 12), (44, 46, 52), (245, 245, 248), (180, 184, 194)),
    "obsidian": ((7, 7, 9), (24, 24, 29), (161, 166, 178), (148, 154, 166)),
    "midnight": ((9, 14, 30), (22, 34, 68), (96, 165, 250), (176, 194, 224)),
    "crimson": ((18, 8, 10), (48, 16, 22), (248, 113, 113), (214, 184, 188)),
    "emerald": ((8, 20, 16), (16, 44, 34), (52, 211, 153), (176, 212, 198)),
    "violet": ((16, 10, 29), (38, 21, 66), (167, 139, 250), (196, 184, 224)),
}


def ensure_welcome_tables(bot: commands.Bot, guild_id: int) -> None:
    conn = bot.get_db(guild_id)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS welcome_roles (
            role_id INTEGER PRIMARY KEY
        );
        CREATE TABLE IF NOT EXISTS welcome_milestones (
            member_count INTEGER PRIMARY KEY,
            message TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS welcome_pending (
            user_id INTEGER PRIMARY KEY
        );
    """)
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


def _bg_path(guild_id: int) -> str:
    return os.path.join(DATA_DIR, f"welcome_bg_{guild_id}.png")


def _parse_hex(raw: str) -> Optional[tuple[int, int, int]]:
    m = HEX_RE.fullmatch(raw.strip())
    if not m:
        return None
    h = m.group(1)
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def format_welcome(template: str, member: discord.Member) -> str:
    created = f"<t:{int(member.created_at.timestamp())}:R>"
    joined = f"<t:{int(member.joined_at.timestamp())}:R>" if member.joined_at else "just now"
    return (
        template
        .replace("{member.mention}", member.mention)
        .replace("{member.name}", member.name)
        .replace("{member.display}", member.display_name)
        .replace("{member.id}", str(member.id))
        .replace("{server.name}", member.guild.name)
        .replace("{server.count}", str(member.guild.member_count or 0))
        .replace("{created_at}", created)
        .replace("{joined_at}", joined)
    )


def format_plain_card_text(template: str, member: discord.Member) -> str:
    """Plain-text placeholder replacement with whitespace/newlines collapsed for Pillow."""
    text = (
        template
        .replace("{member.display}", member.display_name)
        .replace("{member.name}", member.name)
        .replace("{member.id}", str(member.id))
        .replace("{server.name}", member.guild.name)
        .replace("{server.count}", str(member.guild.member_count or 0))
    )
    return " ".join(text.split())


# ================= PILLOW CARD RENDERER =================
def _load_font(size: int, bold: bool = False):
    candidates = (
        [
            os.path.join("assets", "font-bold.ttf"),
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        ]
        if bold
        else [
            os.path.join("assets", "font.ttf"),
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        ]
    )
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _fit_text(
    draw: "ImageDraw.ImageDraw",
    text: str,
    max_width: int,
    start_size: int,
    min_size: int,
    bold: bool,
):
    if not text:
        return "", _load_font(start_size, bold)
    for size in range(start_size, min_size - 1, -2):
        font = _load_font(size, bold)
        if draw.textlength(text, font=font) <= max_width:
            return text, font
    font = _load_font(min_size, bold)
    trimmed = text
    while len(trimmed) > 1 and draw.textlength(trimmed + "…", font=font) > max_width:
        trimmed = trimmed[:-1]
    return (trimmed.rstrip() + "…") if trimmed != text else trimmed, font


def _build_diagonal_gradient(
    start_rgb: tuple[int, int, int],
    end_rgb: tuple[int, int, int],
) -> "Image.Image":
    gw, gh = 90, 32
    grad = Image.new("RGB", (gw, gh))
    px = grad.load()
    denom = (gw - 1) + (gh - 1)
    for y in range(gh):
        for x in range(gw):
            t = (x + y) / denom
            r = int(start_rgb[0] + (end_rgb[0] - start_rgb[0]) * t)
            g = int(start_rgb[1] + (end_rgb[1] - start_rgb[1]) * t)
            b = int(start_rgb[2] + (end_rgb[2] - start_rgb[2]) * t)
            px[x, y] = (r, g, b)
    return grad.resize((CARD_W, CARD_H), Image.Resampling.LANCZOS).convert("RGBA")


def _process_and_save_bg(raw_bytes: bytes, dest_path: str) -> tuple[int, int]:
    os.makedirs(DATA_DIR, exist_ok=True)
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img = ImageOps.exif_transpose(img).convert("RGBA")
        fitted = ImageOps.fit(img, (CARD_W, CARD_H), method=Image.Resampling.LANCZOS)
        fitted.save(dest_path, format="PNG", optimize=True)
        return fitted.size


def _render_welcome_card(
    display_name: str,
    username: str,
    avatar_bytes: Optional[bytes],
    title: str,
    subtitle: str,
    member_count: int,
    created_date: str,
    theme_name: str,
    accent_override: Optional[tuple[int, int, int]],
    bg_file: Optional[str],
) -> io.BytesIO:
    g_start, g_end, theme_accent, sub_rgb = CARD_THEMES.get(theme_name, CARD_THEMES["monochrome"])
    accent = accent_override or theme_accent

    # Base background
    base = None
    has_custom_bg = bool(bg_file and os.path.exists(bg_file))
    if has_custom_bg:
        try:
            with Image.open(bg_file) as img:
                base = ImageOps.fit(img.convert("RGBA"), (CARD_W, CARD_H), method=Image.Resampling.LANCZOS)
        except OSError:
            has_custom_bg = False
            base = None
    if base is None:
        base = _build_diagonal_gradient(g_start, g_end)

    # Overlay, geometric accents & frosted inner panel
    overlay = Image.new("RGBA", (CARD_W, CARD_H), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    if has_custom_bg:
        od.rectangle((0, 0, CARD_W, CARD_H), fill=(8, 8, 12, 130))

    od.polygon([(640, 0), (770, 0), (590, CARD_H), (460, CARD_H)], fill=(*accent, 16))
    od.polygon([(790, 0), (830, 0), (650, CARD_H), (610, CARD_H)], fill=(*accent, 22))
    od.rounded_rectangle(
        (18, 18, CARD_W - 18, CARD_H - 18),
        radius=22,
        fill=(10, 10, 13, 125),
        outline=(*accent, 75),
        width=2,
    )
    canvas = Image.alpha_composite(base, overlay)

    # Anti-aliased circular avatar (2x supersampled)
    avatar_size = 184
    ax, ay = 58, (CARD_H - avatar_size) // 2

    ring_dim = (avatar_size + 16) * 2
    ring_hi = Image.new("RGBA", (ring_dim, ring_dim), (0, 0, 0, 0))
    rd = ImageDraw.Draw(ring_hi)
    rd.ellipse((0, 0, ring_dim - 1, ring_dim - 1), fill=(*accent, 235))
    rd.ellipse((10, 10, ring_dim - 11, ring_dim - 11), fill=(12, 12, 16, 255))
    ring = ring_hi.resize((avatar_size + 16, avatar_size + 16), Image.Resampling.LANCZOS)
    canvas.alpha_composite(ring, (ax - 8, ay - 8))

    av_img = None
    if avatar_bytes:
        try:
            with Image.open(io.BytesIO(avatar_bytes)) as raw_av:
                av_img = ImageOps.fit(
                    raw_av.convert("RGBA"),
                    (avatar_size, avatar_size),
                    method=Image.Resampling.LANCZOS,
                )
        except OSError:
            av_img = None

    if av_img is None:
        av_img = Image.new("RGBA", (avatar_size, avatar_size), (32, 34, 40, 255))
        initial = (display_name[:1] or "?").upper()
        init_font = _load_font(84, bold=True)
        ad = ImageDraw.Draw(av_img)
        bbox = ad.textbbox((0, 0), initial, font=init_font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        ad.text(
            ((avatar_size - tw) // 2 - bbox[0], (avatar_size - th) // 2 - bbox[1]),
            initial,
            font=init_font,
            fill=(*accent, 255),
        )

    # Composite onto an opaque circle first so transparent avatars don't punch holes
    opaque_av = Image.new("RGBA", (avatar_size, avatar_size), (18, 20, 24, 255))
    opaque_av.alpha_composite(av_img)
    mask_hi = Image.new("L", (avatar_size * 2, avatar_size * 2), 0)
    ImageDraw.Draw(mask_hi).ellipse((0, 0, avatar_size * 2 - 1, avatar_size * 2 - 1), fill=255)
    mask = mask_hi.resize((avatar_size, avatar_size), Image.Resampling.LANCZOS)
    canvas.paste(opaque_av, (ax, ay), mask)

    # Typography
    draw = ImageDraw.Draw(canvas)
    tx = 282
    max_w = CARD_W - tx - 44

    title_font = _load_font(18, bold=True)
    draw.text((tx, 64), (title or "WELCOME").upper()[:28], font=title_font, fill=(*accent, 255))
    draw.rounded_rectangle((tx, 93, tx + 52, 96), radius=2, fill=(*accent, 210))

    name_txt, name_font = _fit_text(draw, display_name, max_w, start_size=44, min_size=22, bold=True)
    draw.text((tx, 108), name_txt, font=name_font, fill=(255, 255, 255, 255))

    handle_txt, handle_font = _fit_text(draw, f"@{username}", max_w, start_size=20, min_size=14, bold=False)
    draw.text((tx, 162), handle_txt, font=handle_font, fill=(*sub_rgb, 235))

    sub_txt, sub_font = _fit_text(draw, subtitle, max_w, start_size=22, min_size=15, bold=False)
    draw.text((tx, 198), sub_txt, font=sub_font, fill=(228, 230, 236, 255))

    meta_font = _load_font(15, bold=False)
    draw.text((tx, 252), f"Account created {created_date}", font=meta_font, fill=(148, 154, 166, 230))

    badge_text = f"MEMBER #{member_count}"
    badge_font = _load_font(16, bold=True)
    bb = draw.textbbox((0, 0), badge_text, font=badge_font)
    bw, bh = bb[2] - bb[0], bb[3] - bb[1]
    px_pad, py_pad = 14, 7
    bx1 = CARD_W - 44
    bx0 = bx1 - (bw + px_pad * 2)
    by1 = CARD_H - 42
    by0 = by1 - (bh + py_pad * 2)
    pill_overlay = Image.new("RGBA", (CARD_W, CARD_H), (0, 0, 0, 0))
    pd = ImageDraw.Draw(pill_overlay)
    pd.rounded_rectangle(
        (bx0, by0, bx1, by1),
        radius=14,
        fill=(*accent, 28),
        outline=(*accent, 150),
        width=2,
    )
    canvas = Image.alpha_composite(canvas, pill_overlay)
    draw = ImageDraw.Draw(canvas)
    draw.text((bx0 + px_pad - bb[0], by0 + py_pad - bb[1]), badge_text, font=badge_font, fill=(*accent, 255))

    out = io.BytesIO()
    canvas.save(out, format="PNG", optimize=True)
    out.seek(0)
    return out


async def build_welcome_card_file(bot: commands.Bot, member: discord.Member) -> Optional[discord.File]:
    if not HAS_PIL:
        return None
    guild = member.guild
    theme = _get_cfg(bot, guild.id, "wel_card_theme", "monochrome")
    accent_raw = _get_cfg(bot, guild.id, "wel_card_accent", "")
    accent_rgb = _parse_hex(accent_raw) if accent_raw else None
    title_tmpl = _get_cfg(bot, guild.id, "wel_card_title", "WELCOME")
    sub_tmpl = _get_cfg(bot, guild.id, "wel_card_subtitle", "Welcome to {server.name}")
    bg_file = _bg_path(guild.id)

    avatar_bytes: Optional[bytes] = None
    try:
        avatar_bytes = await asyncio.wait_for(
            member.display_avatar.with_format("png").with_size(256).read(),
            timeout=8.0,
        )
    except (discord.HTTPException, asyncio.TimeoutError, OSError):
        avatar_bytes = None

    buf = await asyncio.to_thread(
        _render_welcome_card,
        member.display_name,
        member.name,
        avatar_bytes,
        format_plain_card_text(title_tmpl, member),
        format_plain_card_text(sub_tmpl, member),
        guild.member_count or 0,
        member.created_at.strftime("%Y-%m-%d"),
        theme,
        accent_rgb,
        bg_file if os.path.exists(bg_file) else None,
    )
    return discord.File(buf, filename="welcome.png")


async def dispatch_welcome(bot: commands.Bot, member: discord.Member) -> None:
    guild = member.guild
    ensure_welcome_tables(bot, guild.id)
    cur = bot.get_db(guild.id).cursor()
    safe_mentions = discord.AllowedMentions(everyone=False, roles=False, users=True)

    # Auto-assign join roles (skip @everyone, managed, and roles above the bot)
    cur.execute("SELECT role_id FROM welcome_roles")
    roles_to_add = [
        r
        for (rid,) in cur.fetchall()
        if (r := guild.get_role(rid)) is not None
        and not r.is_default()
        and not r.managed
        and (guild.me is None or r < guild.me.top_role)
    ]
    if roles_to_add:
        try:
            await member.add_roles(*roles_to_add, reason="Welcomer join roles")
        except (discord.Forbidden, discord.HTTPException):
            pass

    # Channel welcome message (+ optional custom image card)
    cid_raw = _get_cfg(bot, guild.id, "wel_channel_id")
    if cid_raw.isdigit():
        ch = guild.get_channel(int(cid_raw))
        if isinstance(ch, discord.TextChannel):
            tmpl = _get_cfg(
                bot,
                guild.id,
                "wel_message",
                "Welcome {member.mention} to **{server.name}**! You are member **#{server.count}**.",
            )
            rendered = format_welcome(tmpl, member)
            embed = discord.Embed(
                title=f"Welcome to {guild.name}!",
                description=rendered[:4096],
                color=EMBED_COLOR,
                timestamp=discord.utils.utcnow(),
            )
            card_enabled = _get_cfg(bot, guild.id, "wel_card_enabled", "1") == "1"
            card_file = await build_welcome_card_file(bot, member) if (card_enabled and HAS_PIL) else None

            if card_file is not None:
                embed.set_image(url="attachment://welcome.png")
            else:
                embed.set_thumbnail(url=member.display_avatar.url)
                embed.set_footer(text=f"Account created {member.created_at.strftime('%Y-%m-%d')}")

            try:
                if card_file is not None:
                    await ch.send(
                        content=member.mention,
                        embed=embed,
                        file=card_file,
                        allowed_mentions=safe_mentions,
                    )
                else:
                    await ch.send(
                        content=member.mention,
                        embed=embed,
                        allowed_mentions=safe_mentions,
                    )
            except (discord.Forbidden, discord.HTTPException):
                pass

            # Member milestone check
            mc = guild.member_count or 0
            cur.execute("SELECT message FROM welcome_milestones WHERE member_count=?", (mc,))
            mrow = cur.fetchone()
            if mrow:
                try:
                    await ch.send(format_welcome(mrow[0], member)[:2000], allowed_mentions=safe_mentions)
                except (discord.Forbidden, discord.HTTPException):
                    pass

    # Optional private welcome DM
    if _get_cfg(bot, guild.id, "wel_dm_enabled", "0") == "1":
        dm_tmpl = _get_cfg(
            bot,
            guild.id,
            "wel_dm_message",
            "Welcome to **{server.name}**, {member.display}! Enjoy your stay.",
        )
        try:
            await member.send(format_welcome(dm_tmpl, member)[:2000])
        except (discord.Forbidden, discord.HTTPException):
            pass


# ================= COG =================
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
class WelcomerCog(
    commands.GroupCog,
    name="Welcomer",
    group_name="welcome",
    group_description="Configure welcome/leave messages, custom cards, auto-roles, and milestones",
):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        if not HAS_PIL:
            print("[Welcomer] Pillow is not installed — Welcome Card images disabled (falling back to embeds).")

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if member.bot:
            return
        if _get_cfg(self.bot, member.guild.id, "wel_enabled", "0") != "1":
            return
        wait_ver = _get_cfg(self.bot, member.guild.id, "wel_wait_verify", "0") == "1"
        v_role_raw = _get_cfg(self.bot, member.guild.id, "verify_role_id", "")
        if wait_ver and v_role_raw.isdigit():
            v_rid = int(v_role_raw)
            if member.guild.get_role(v_rid) and not member.get_role(v_rid):
                ensure_welcome_tables(self.bot, member.guild.id)
                conn = self.bot.get_db(member.guild.id)
                conn.execute("INSERT OR IGNORE INTO welcome_pending (user_id) VALUES (?)", (member.id,))
                conn.commit()
                return
        await dispatch_welcome(self.bot, member)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if after.bot:
            return
        v_role_raw = _get_cfg(self.bot, after.guild.id, "verify_role_id", "")
        if not v_role_raw.isdigit():
            return
        v_rid = int(v_role_raw)
        if before.get_role(v_rid) or not after.get_role(v_rid):
            return
        ensure_welcome_tables(self.bot, after.guild.id)
        conn = self.bot.get_db(after.guild.id)
        cur = conn.execute("DELETE FROM welcome_pending WHERE user_id=?", (after.id,))
        conn.commit()
        if cur.rowcount == 0:
            return
        if _get_cfg(self.bot, after.guild.id, "wel_enabled", "0") == "1":
            await dispatch_welcome(self.bot, after)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        if member.bot:
            return
        ensure_welcome_tables(self.bot, member.guild.id)
        conn = self.bot.get_db(member.guild.id)
        conn.execute("DELETE FROM welcome_pending WHERE user_id=?", (member.id,))
        conn.commit()
        cid_raw = _get_cfg(self.bot, member.guild.id, "wel_leave_channel_id")
        if cid_raw.isdigit():
            ch = member.guild.get_channel(int(cid_raw))
            if isinstance(ch, discord.TextChannel):
                tmpl = _get_cfg(
                    self.bot,
                    member.guild.id,
                    "wel_leave_message",
                    "**{member.display}** left **{server.name}**. ({server.count} left)",
                )
                try:
                    await ch.send(
                        format_welcome(tmpl, member)[:2000],
                        allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True),
                    )
                except (discord.Forbidden, discord.HTTPException):
                    pass

    # ----- Core welcomer commands -----
    @app_commands.command(name="enable", description="Turn the welcomer on or off")
    async def wel_enable(self, interaction: discord.Interaction, enabled: bool):
        _set_cfg(self.bot, interaction.guild.id, "wel_enabled", "1" if enabled else "0")
        await interaction.response.send_message(f"✅ Welcomer is now **{'ON' if enabled else 'OFF'}**.", ephemeral=True)

    @app_commands.command(name="channel", description="Set the welcome channel")
    async def wel_channel(self, interaction: discord.Interaction, channel: discord.TextChannel):
        _set_cfg(self.bot, interaction.guild.id, "wel_channel_id", str(channel.id))
        _set_cfg(self.bot, interaction.guild.id, "wel_enabled", "1")
        warning = ""
        if interaction.guild.me:
            perms = channel.permissions_for(interaction.guild.me)
            missing = []
            if not perms.view_channel:
                missing.append("View Channel")
            if not perms.send_messages:
                missing.append("Send Messages")
            if not perms.embed_links:
                missing.append("Embed Links")
            if HAS_PIL and _get_cfg(self.bot, interaction.guild.id, "wel_card_enabled", "1") == "1" and not perms.attach_files:
                missing.append("Attach Files")
            if missing:
                warning = f"\n⚠️ Missing permissions in {channel.mention}: **{', '.join(missing)}**."
        await interaction.response.send_message(
            f"✅ Welcome channel set to {channel.mention} (welcomer turned **ON**).{warning}",
            ephemeral=True,
        )

    @app_commands.command(name="message", description="Set welcome message template")
    async def wel_message(self, interaction: discord.Interaction, text: str):
        if not text.strip():
            await interaction.response.send_message("❌ Welcome message cannot be empty.", ephemeral=True)
            return
        _set_cfg(self.bot, interaction.guild.id, "wel_message", text.strip()[:1500])
        await interaction.response.send_message(
            "✅ Welcome message saved.\n"
            "Placeholders: `{member.mention}`, `{member.name}`, `{member.display}`, "
            "`{server.name}`, `{server.count}`, `{created_at}`, `{joined_at}`",
            ephemeral=True,
        )

    @app_commands.command(name="dm", description="Enable/edit private welcome DM")
    async def wel_dm(self, interaction: discord.Interaction, enabled: bool, text: Optional[str] = None):
        if text is not None and not text.strip():
            await interaction.response.send_message("❌ DM text cannot be empty.", ephemeral=True)
            return
        _set_cfg(self.bot, interaction.guild.id, "wel_dm_enabled", "1" if enabled else "0")
        if text is not None:
            _set_cfg(self.bot, interaction.guild.id, "wel_dm_message", text.strip()[:1500])
        await interaction.response.send_message(f"✅ Welcome DM: **{'ON' if enabled else 'OFF'}**.", ephemeral=True)

    @app_commands.command(name="wait-verify", description="Wait until Verification finishes before welcoming")
    async def wel_wait_verify(self, interaction: discord.Interaction, enabled: bool):
        _set_cfg(self.bot, interaction.guild.id, "wel_wait_verify", "1" if enabled else "0")
        await interaction.response.send_message(
            f"✅ Wait for Verification before welcoming: **{'ON' if enabled else 'OFF'}**.",
            ephemeral=True,
        )

    @app_commands.command(name="autorole", description="Add/remove/list roles assigned on join")
    @app_commands.choices(action=[
        app_commands.Choice(name="add", value="add"),
        app_commands.Choice(name="remove", value="remove"),
        app_commands.Choice(name="list", value="list"),
    ])
    async def wel_autorole(
        self,
        interaction: discord.Interaction,
        action: app_commands.Choice[str],
        role: Optional[discord.Role] = None,
    ):
        ensure_welcome_tables(self.bot, interaction.guild.id)
        conn = self.bot.get_db(interaction.guild.id)
        if action.value == "list":
            cur = conn.cursor()
            cur.execute("SELECT role_id FROM welcome_roles")
            rows = cur.fetchall()
            desc = "\n".join(f"• <@&{rid}>" for (rid,) in rows) if rows else "No auto-roles set."
            await interaction.response.send_message(
                embed=discord.Embed(title="Join Auto-Roles", description=desc, color=EMBED_COLOR),
                ephemeral=True,
            )
            return
        if not role:
            await interaction.response.send_message("Specify a `role`.", ephemeral=True)
            return
        if action.value == "add":
            if role.is_default() or role.managed:
                await interaction.response.send_message(
                    "❌ Cannot auto-assign `@everyone` or managed integration roles.",
                    ephemeral=True,
                )
                return
            if interaction.guild.me is None or role >= interaction.guild.me.top_role:
                await interaction.response.send_message("❌ Move my role above that role first.", ephemeral=True)
                return
            if interaction.user.id != interaction.guild.owner_id and role >= interaction.user.top_role:
                await interaction.response.send_message("❌ Your highest role must be above that role.", ephemeral=True)
                return
            conn.execute("INSERT OR IGNORE INTO welcome_roles (role_id) VALUES (?)", (role.id,))
            conn.commit()
            await interaction.response.send_message(f"✅ Will assign {role.mention} on join.", ephemeral=True)
        else:
            cur = conn.execute("DELETE FROM welcome_roles WHERE role_id=?", (role.id,))
            conn.commit()
            if cur.rowcount == 0:
                await interaction.response.send_message(f"❌ {role.mention} is not in join auto-roles.", ephemeral=True)
                return
            await interaction.response.send_message(f"✅ Removed {role.mention} from join auto-roles.", ephemeral=True)

    @app_commands.command(name="leave", description="Configure leave channel and message (leave both empty to disable)")
    async def wel_leave(
        self,
        interaction: discord.Interaction,
        channel: Optional[discord.TextChannel] = None,
        text: Optional[str] = None,
    ):
        if channel is None and text is None:
            _set_cfg(self.bot, interaction.guild.id, "wel_leave_channel_id", "")
            await interaction.response.send_message("🛑 Leave messages disabled.", ephemeral=True)
            return
        if text is not None and not text.strip():
            await interaction.response.send_message("❌ Leave message cannot be empty.", ephemeral=True)
            return
        if channel is not None:
            _set_cfg(self.bot, interaction.guild.id, "wel_leave_channel_id", str(channel.id))
        if text is not None:
            _set_cfg(self.bot, interaction.guild.id, "wel_leave_message", text.strip()[:1500])
        await interaction.response.send_message("✅ Leave message settings updated.", ephemeral=True)

    @app_commands.command(name="milestone", description="Add or remove a member count milestone message")
    async def wel_milestone(
        self,
        interaction: discord.Interaction,
        member_count: app_commands.Range[int, 1, 1000000],
        message: Optional[str] = None,
    ):
        ensure_welcome_tables(self.bot, interaction.guild.id)
        conn = self.bot.get_db(interaction.guild.id)
        if message is None:
            cur = conn.execute("DELETE FROM welcome_milestones WHERE member_count=?", (member_count,))
            conn.commit()
            if cur.rowcount == 0:
                await interaction.response.send_message(
                    f"❌ No milestone found at **{member_count}** members.",
                    ephemeral=True,
                )
                return
            await interaction.response.send_message(f"✅ Removed milestone at **{member_count}** members.", ephemeral=True)
            return
        if not message.strip():
            await interaction.response.send_message("❌ Milestone message cannot be empty.", ephemeral=True)
            return
        conn.execute(
            "INSERT OR REPLACE INTO welcome_milestones (member_count, message) VALUES (?, ?)",
            (member_count, message.strip()[:1500]),
        )
        conn.commit()
        await interaction.response.send_message(
            f"✅ Added milestone announcement at **{member_count}** members.",
            ephemeral=True,
        )

    # ----- Welcome Card generator commands -----
    @app_commands.command(name="card-toggle", description="Turn custom welcome card images on or off")
    async def wel_card_toggle(self, interaction: discord.Interaction, enabled: bool):
        _set_cfg(self.bot, interaction.guild.id, "wel_card_enabled", "1" if enabled else "0")
        note = "" if (HAS_PIL or not enabled) else "\n⚠️ *Install `pillow>=13.0.0` and restart before images can render.*"
        await interaction.response.send_message(f"✅ Welcome Card image: **{'ON' if enabled else 'OFF'}**.{note}", ephemeral=True)

    @app_commands.command(name="card-theme", description="Pick a preset gradient theme for the welcome card")
    @app_commands.choices(theme=[
        app_commands.Choice(name="monochrome (B&W gradient)", value="monochrome"),
        app_commands.Choice(name="obsidian", value="obsidian"),
        app_commands.Choice(name="midnight", value="midnight"),
        app_commands.Choice(name="crimson", value="crimson"),
        app_commands.Choice(name="emerald", value="emerald"),
        app_commands.Choice(name="violet", value="violet"),
    ])
    async def wel_card_theme(self, interaction: discord.Interaction, theme: app_commands.Choice[str]):
        _set_cfg(self.bot, interaction.guild.id, "wel_card_theme", theme.value)
        await interaction.response.send_message(f"✅ Welcome Card theme set to `{theme.value}`.", ephemeral=True)

    @app_commands.command(name="card-accent", description="Override the card accent color with a hex code")
    async def wel_card_accent(self, interaction: discord.Interaction, hex_color: Optional[str] = None):
        if not hex_color:
            _set_cfg(self.bot, interaction.guild.id, "wel_card_accent", "")
            await interaction.response.send_message("✅ Reset card accent color back to theme default.", ephemeral=True)
            return
        if _parse_hex(hex_color) is None:
            await interaction.response.send_message("❌ Enter a valid 6-digit hex color (e.g. `#FFFFFF` or `60A5FA`).", ephemeral=True)
            return
        cleaned = "#" + hex_color.strip().lstrip("#").upper()
        _set_cfg(self.bot, interaction.guild.id, "wel_card_accent", cleaned)
        await interaction.response.send_message(f"✅ Card accent color set to `{cleaned}`.", ephemeral=True)

    @app_commands.command(name="card-text", description="Customize card title and subtitle text")
    async def wel_card_text(
        self,
        interaction: discord.Interaction,
        title: Optional[str] = None,
        subtitle: Optional[str] = None,
    ):
        if title is None and subtitle is None:
            await interaction.response.send_message("Provide `title` and/or `subtitle`.", ephemeral=True)
            return
        if title is not None and not title.strip():
            await interaction.response.send_message("❌ Title cannot be empty.", ephemeral=True)
            return
        if subtitle is not None and not subtitle.strip():
            await interaction.response.send_message("❌ Subtitle cannot be empty.", ephemeral=True)
            return
        if title is not None:
            _set_cfg(self.bot, interaction.guild.id, "wel_card_title", title.strip()[:28])
        if subtitle is not None:
            _set_cfg(self.bot, interaction.guild.id, "wel_card_subtitle", subtitle.strip()[:90])
        await interaction.response.send_message(
            "✅ Card text saved. Supports `{server.name}`, `{server.count}`, `{member.display}`, `{member.name}`.",
            ephemeral=True,
        )

    @app_commands.command(name="card-background", description="Upload a custom PNG/JPG/WebP background or clear it")
    async def wel_card_bg(
        self,
        interaction: discord.Interaction,
        image: Optional[discord.Attachment] = None,
        clear: bool = False,
    ):
        if not HAS_PIL:
            await interaction.response.send_message("❌ Pillow is not installed (`pillow>=13.0.0`).", ephemeral=True)
            return
        path = _bg_path(interaction.guild.id)
        if clear or image is None:
            try:
                if os.path.exists(path):
                    os.remove(path)
            except OSError:
                pass
            await interaction.response.send_message(
                "✅ Cleared custom card background (back to theme gradient).",
                ephemeral=True,
            )
            return
        if image.size > MAX_BG_BYTES:
            await interaction.response.send_message("❌ Image is too large (max **8 MB**).", ephemeral=True)
            return
        ext = os.path.splitext(image.filename.lower())[1]
        is_img_type = (image.content_type or "").startswith("image/") or ext in (".png", ".jpg", ".jpeg", ".webp")
        if not is_img_type:
            await interaction.response.send_message("❌ Upload a PNG, JPG, or WebP image.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        try:
            raw = await image.read()
            w, h = await asyncio.to_thread(_process_and_save_bg, raw, path)
        except Exception as exc:
            await interaction.followup.send(f"❌ Could not process image: `{exc}`", ephemeral=True)
            return
        await interaction.followup.send(
            f"✅ Saved custom Welcome Card background (**{w}×{h} px**). Run `/welcome card-preview` to view it.",
            ephemeral=True,
        )

    @app_commands.command(name="card-preview", description="Preview the welcome card privately")
    async def wel_card_preview(self, interaction: discord.Interaction, member: Optional[discord.Member] = None):
        if not HAS_PIL:
            await interaction.response.send_message(
                "❌ Pillow is not installed. Add `pillow>=13.0.0` to `requirements.txt` and restart.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        target = member or interaction.user
        card_file = await build_welcome_card_file(self.bot, target)
        if card_file is None:
            await interaction.followup.send("❌ Could not generate preview card.", ephemeral=True)
            return
        await interaction.followup.send(content="Preview:", file=card_file, ephemeral=True)

    @app_commands.command(name="test", description="Send a test welcome message to the welcome channel")
    async def wel_test(self, interaction: discord.Interaction):
        cid_raw = _get_cfg(self.bot, interaction.guild.id, "wel_channel_id")
        dm_on = _get_cfg(self.bot, interaction.guild.id, "wel_dm_enabled", "0") == "1"
        if not cid_raw.isdigit() and not dm_on:
            await interaction.response.send_message(
                "❌ Configure a welcome channel (`/welcome channel`) or enable welcome DMs (`/welcome dm`) first.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        await dispatch_welcome(self.bot, interaction.user)
        await interaction.followup.send(
            "✅ Test welcome sent (check the welcome channel and your DMs if enabled).",
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(WelcomerCog(bot))
