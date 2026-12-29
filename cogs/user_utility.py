import asyncio
import io
from pathlib import Path
from urllib.parse import quote

import aiohttp
import discord
import qrcode
from discord import app_commands
from discord.ext import commands
from PIL import Image, ImageColor, ImageDraw, ImageFilter, ImageOps

from api.crypto_networks import CRYPTO_NETWORK_BY_VALUE, CRYPTO_NETWORK_CHOICES, crypto_qr_payload
from api.emojis import Emoji
from api.http import close_http_session, create_http_session, fetch_json, read_limited
from api.log import log_exception
from api.paginator import EmbedPaginator
from api.users import fetch_user_cached
from core.amenity import Amenity
from core.cache import TimeCache, cache
from core.workers import run_cpu

QR_GRADIENT = ("#0B0B0D", "#1A1F2E")
QR_BACK_COLOR = "white"
QR_GLOW_COLOR = "#1e88e5"
MAX_QR_CRYPTO_LENGTH = 200
MAX_QR_URL_LENGTH = 1000
MAX_QR_ESEWA_NUMBER_LENGTH = 64
MAX_QR_ESEWA_NAME_LENGTH = 100
EMBED_DESCRIPTION_LIMIT = 4096
EMBED_FIELD_VALUE_LIMIT = 1024

SHOP_CATALOG_URL = "https://cheapstuff.cc/api/catalog/search"
MAX_DECO_SEARCH_QUERY = 80
# Discord allows at most 10 files per message and each result carries one
# static preview file, so results are capped at 10.
MAX_DECO_RESULTS = 10
DISCORD_SHOP_URL = "https://discord.com/shop#itemSkuId={sku}"
DECO_SEARCH_CACHE_TTL = 3600  # 1 hour
DECO_PREVIEW_CACHE_TTL = 3600  # 1 hour
DECO_PREVIEW_FAILURE_CACHE_TTL = 300.0  # 5 minutes
MAX_DECO_PREVIEW_BYTES = 10 * 1024 * 1024
MAX_DECO_PREVIEW_PIXELS = 4096 * 4096
DECO_PREVIEW_SIZE = (512, 512)
DECO_PREVIEW_CONCURRENCY = 4
DECO_PREVIEW_CACHE_ENTRIES = 64
DECO_PREVIEW_FAILURE_CACHE_ENTRIES = 128
DECO_TYPE_LABELS: dict[str, str] = {
    "avatar_decoration": "Avatar Decoration",
    "profile_effect": "Profile Effect",
    "nameplate": "Nameplate",
    "profile_frame": "Profile Frame",
    "bundle": "Bundle",
}
DECO_TYPE_CHOICES = [app_commands.Choice(name=label, value=value) for value, label in DECO_TYPE_LABELS.items()]


def _format_usd_amount(value: object) -> str:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return f"{value:.2f}"
    if isinstance(value, str):
        try:
            return f"{float(value):.2f}"
        except ValueError:
            pass
    return "?"


def _deco_image_url(item: dict) -> str | None:
    image = item.get("image")
    if isinstance(image, dict):
        for key in ("preview", "animated"):
            value = image.get(key)
            if isinstance(value, str) and value:
                return value
    elif isinstance(image, str) and image:
        return image
    return None


def _extract_first_frame(data: bytes) -> bytes | None:
    """Decode only the first frame of an (A)PNG as a light static preview."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            # A small compressed download can still decode to a very large bitmap.
            if img.width * img.height > MAX_DECO_PREVIEW_PIXELS:
                return None
            img.thumbnail(DECO_PREVIEW_SIZE)
            frame = img.convert("RGBA")
            out = io.BytesIO()
            frame.save(out, format="PNG")
            return out.getvalue()
    except Exception:
        return None


def _build_deco_embed(item: dict, index: int, total: int) -> discord.Embed:
    sku = item.get("sku_id") or item.get("sku")
    store_link = DISCORD_SHOP_URL.format(sku=sku) if sku else None
    type_key = item.get("type")
    raw_type_label = item.get("type_label")
    type_label = (
        raw_type_label.strip()
        if isinstance(raw_type_label, str) and raw_type_label.strip()
        else DECO_TYPE_LABELS.get(str(type_key), "Shop Item")
    )
    before = _format_usd_amount(item.get("discord_price_usd"))
    after = _format_usd_amount(item.get("price_usd"))
    discount = item.get("save_pct")

    if before != "?" and before != after:
        price_value = f"~~${before}~~ **${after}**"
        if isinstance(discount, int | float) and not isinstance(discount, bool) and discount > 0:
            price_value += f" (−{discount:g}%)"
    else:
        price_value = f"**${after}**"

    embed = discord.Embed(
        title=str(item.get("display_name") or item.get("name") or f"Unknown {type_label.lower()}"),
        url=store_link,
        color=discord.Color.blue(),
    )
    embed.set_author(name=f"{type_label} • Result {index}/{total}", url=store_link)
    embed.add_field(name="Price", value=price_value, inline=True)

    category = item.get("category")
    category_name = category.get("name") if isinstance(category, dict) else category
    if isinstance(category_name, str) and category_name.strip():
        embed.add_field(name="Collection", value=category_name.strip(), inline=True)

    variants = item.get("variants")
    if isinstance(variants, list) and len(variants) > 1:
        labels = [str(v.get("label")).strip() for v in variants if isinstance(v, dict) and v.get("label")]
        if labels:
            embed.add_field(name="Variants", value=_truncate(", ".join(labels), EMBED_FIELD_VALUE_LIMIT), inline=False)

    # The API image doubles as the remote fallback when no static preview
    # could be produced; previews uploaded with the message take precedence.
    image_url = _deco_image_url(item)
    if image_url:
        embed.set_image(url=image_url)

    return embed


def _truncate(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    if limit <= 1:
        return value[:limit]
    return f"{value[: limit - 1]}…"


def _build_qr(data: str, *, box_size: int = 10, border: int = 4) -> qrcode.QRCode:
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=box_size,
        border=border,
    )
    qr.add_data(data)
    qr.make(fit=True)
    return qr


def _apply_gradient(
    base_img: Image.Image,
    *,
    back_color: str,
    gradient_colors: tuple[str, str],
    direction: str,
) -> Image.Image:
    width, height = base_img.size

    # Build the gradient in C via a 1px ramp instead of one draw.line per pixel.
    ramp = Image.linear_gradient("L")
    if direction == "horizontal":
        # The ramp varies top-to-bottom; rotate so it varies left-to-right.
        ramp = ramp.transpose(Image.Transpose.ROTATE_90).resize((width, 1))
    else:
        ramp = ramp.resize((1, height))
    gradient = ImageOps.colorize(ramp, gradient_colors[0], gradient_colors[1]).convert("RGB")
    if gradient.size != (width, height):
        gradient = gradient.resize((width, height))

    mask = base_img.convert("L")
    final_img = Image.new("RGB", (width, height), ImageColor.getrgb(back_color))
    final_img.paste(gradient, (0, 0), mask)
    return final_img


def _apply_glow(
    qr: qrcode.QRCode,
    base_img: Image.Image,
    *,
    box_size: int,
    border: int,
    glow_color: str,
    glow_size: int,
) -> Image.Image:
    width, height = base_img.size
    glow_layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(glow_layer)
    glow_rgb = ImageColor.getrgb(glow_color)

    for y in range(qr.modules_count):
        for x in range(qr.modules_count):
            if qr.modules[y][x]:
                bbox = (
                    x * box_size + border - glow_size,
                    y * box_size + border - glow_size,
                    (x + 1) * box_size + border + glow_size,
                    (y + 1) * box_size + border + glow_size,
                )
                draw.ellipse(bbox, fill=glow_rgb + (128,))

    glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(max(glow_size // 2, 1)))
    combined = Image.alpha_composite(glow_layer, base_img.convert("RGBA"))
    return combined


def generate_qr_bytes(
    data: str,
    *,
    box_size: int = 10,
    border: int = 4,
    fill: str = "black",
    back_color: str = QR_BACK_COLOR,
    fill_gradient: tuple[str, str] | None = None,
    gradient_direction: str = "vertical",
    add_glow: bool = False,
    glow_color: str = QR_GLOW_COLOR,
    glow_size: int = 10,
) -> bytes | None:
    if not data or not isinstance(data, str):
        return None

    try:
        qr = _build_qr(data, box_size=box_size, border=border)
        if not fill_gradient and not add_glow:
            img = qr.make_image(fill_color=fill, back_color=back_color)
        else:
            base_img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
            if fill_gradient:
                img = _apply_gradient(
                    base_img,
                    back_color=back_color,
                    gradient_colors=fill_gradient,
                    direction=gradient_direction,
                )
            else:
                img = base_img

            if add_glow:
                img = _apply_glow(
                    qr,
                    img,
                    box_size=box_size,
                    border=border,
                    glow_color=glow_color,
                    glow_size=glow_size,
                )

        out = io.BytesIO()
        img.save(out, format="PNG")
        return out.getvalue()
    except Exception as exc:
        log_exception(exc)
        return None


def generate_qr(
    data: str,
    filename: str,
    *,
    box_size: int = 10,
    border: int = 4,
    fill: str = "black",
    back_color: str = QR_BACK_COLOR,
    fill_gradient: tuple[str, str] | None = None,
    gradient_direction: str = "vertical",
    add_glow: bool = False,
    glow_color: str = QR_GLOW_COLOR,
    glow_size: int = 10,
) -> bool:
    qr_bytes = generate_qr_bytes(
        data,
        box_size=box_size,
        border=border,
        fill=fill,
        back_color=back_color,
        fill_gradient=fill_gradient,
        gradient_direction=gradient_direction,
        add_glow=add_glow,
        glow_color=glow_color,
        glow_size=glow_size,
    )
    if qr_bytes is None:
        return False

    try:
        file_path = Path(filename)
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_bytes(qr_bytes)
        return True
    except Exception as exc:
        log_exception(exc)
        return False


class UserUtility(commands.Cog):
    display_name = "Utility"
    group_name = "Utility"

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.aiohttp = create_http_session()
        self._preview_slots = asyncio.Semaphore(DECO_PREVIEW_CONCURRENCY)
        self._previews = TimeCache[bytes | None](
            default_ttl=DECO_PREVIEW_CACHE_TTL, max_entries=DECO_PREVIEW_CACHE_ENTRIES
        )
        self._preview_failures = TimeCache[bool](
            default_ttl=DECO_PREVIEW_FAILURE_CACHE_TTL, max_entries=DECO_PREVIEW_FAILURE_CACHE_ENTRIES
        )

    async def cog_unload(self) -> None:
        await close_http_session(self.aiohttp)

    def _format_user_badges(self, user: discord.User) -> str:
        badge_map = [
            ("staff", "Staff"),
            ("partner", "Partner"),
            ("hypesquad", "HypeSquad"),
            ("bug_hunter", "Bug Hunter"),
            ("hypesquad_bravery", "House Bravery"),
            ("hypesquad_brilliance", "House Brilliance"),
            ("hypesquad_balance", "House Balance"),
            ("early_supporter", "Early Supporter"),
            ("team_user", "Team User"),
            ("system", "System"),
            ("bug_hunter_level_2", "Bug Hunter Level 2"),
            ("verified_bot", "Verified Bot"),
            ("verified_bot_developer", "Verified Bot Developer"),
            ("certified_moderator", "Certified Moderator"),
            ("bot_http_interactions", "Bot HTTP Interactions"),
            ("active_developer", "Active Developer"),
            ("spammer", "Spammer"),
            ("quarantined", "Quarantined"),
        ]
        badges = [label for attr, label in badge_map if getattr(user.public_flags, attr, False)]
        if getattr(user, "premium_type", None):
            badges.append("Nitro")
        return ", ".join(badges) if badges else "None"

    @commands.hybrid_command(name="ping", description="Check the bot's latency.")
    @commands.cooldown(1, 5, commands.BucketType.user)
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def ping(self, ctx: commands.Context) -> None:
        latency = self.bot.latency * 1000
        await ctx.reply(f"Latency: {latency:.2f} ms", ephemeral=True, mention_author=False)

    @commands.hybrid_command(name="avatar", description="Fetch a user's avatar.")
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(user="The user to fetch the avatar for.")
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def avatar(self, ctx: commands.Context, user: discord.User | None = None) -> None:
        target = user or ctx.author
        avatar = target.display_avatar
        embed = discord.Embed(
            title=f"Avatar: {target}",
            color=discord.Color.blue(),
        )
        embed.set_image(url=avatar.url)
        embed.set_footer(
            text=f"Requested by {ctx.author}",
            icon_url=ctx.author.display_avatar.url,
        )
        await ctx.reply(embed=embed, mention_author=False)

    @commands.hybrid_command(name="userinfo", description="Get information about a user.")
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(user="The user to inspect.")
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def userinfo(self, ctx: commands.Context, user: discord.User | None = None) -> None:
        target = user or ctx.author

        try:
            fetched_user = await fetch_user_cached(self.bot, target.id)
        except discord.HTTPException:
            fetched_user = None

        profile = fetched_user or target
        created_timestamp = int(profile.created_at.timestamp())
        banner = getattr(profile, "banner", None)
        accent_color = getattr(profile, "accent_color", None)

        embed = discord.Embed(
            title=f"User info: {profile}",
            color=accent_color or discord.Color.blurple(),
        )
        embed.set_author(name=profile.display_name, icon_url=profile.display_avatar.url)
        embed.set_thumbnail(url=profile.display_avatar.url)
        if banner is not None:
            embed.set_image(url=banner.url)

        embed.add_field(name="Username", value=f"`{profile.name}`", inline=True)
        embed.add_field(name="Display Name", value=f"`{profile.display_name}`", inline=True)
        embed.add_field(name="User ID", value=f"`{profile.id}`", inline=True)
        embed.add_field(name="Account Type", value="Bot" if profile.bot else "User", inline=True)
        embed.add_field(name="Created At", value=f"<t:{created_timestamp}:F>\n<t:{created_timestamp}:R>", inline=False)
        embed.add_field(name="Badges", value=self._format_user_badges(profile), inline=False)
        embed.add_field(name="Avatar", value=f"[Open avatar]({profile.display_avatar.url})", inline=True)
        embed.add_field(
            name="Banner",
            value=f"[Open banner]({banner.url})" if banner is not None else "None",
            inline=True,
        )
        if accent_color is not None:
            embed.add_field(name="Accent Color", value=f"`{accent_color}`", inline=True)

        embed.set_footer(text=f"Requested by {ctx.author}", icon_url=ctx.author.display_avatar.url)
        await ctx.reply(embed=embed, mention_author=False)

    @commands.hybrid_command(name="banner", description="Fetch a user's banner.")
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(user="The user to fetch the banner for.")
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def banner(self, ctx: commands.Context, user: discord.User | None = None) -> None:
        target = user or ctx.author
        try:
            fetched = await fetch_user_cached(self.bot, target.id)
        except discord.HTTPException:
            fetched = None

        banner = fetched.banner if fetched else None
        if banner is None:
            await ctx.reply(
                f"{target} does not have a banner.",
                mention_author=False,
            )
            return

        embed = discord.Embed(
            title=f"Banner: {target}",
            color=discord.Color.blurple(),
        )
        embed.set_image(url=banner.url)
        embed.set_footer(
            text=f"Requested by {ctx.author}",
            icon_url=ctx.author.display_avatar.url,
        )
        await ctx.reply(embed=embed, mention_author=False)

    @commands.hybrid_group(
        name="qr",
        invoke_without_command=True,
        with_app_command=True,
        aliases=["qrcode"],
        description="Generate various types of QR codes.",
    )
    @commands.cooldown(1, 5, commands.BucketType.user)
    @commands.max_concurrency(15, commands.BucketType.default, wait=True)
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def qr_group(self, ctx: commands.Context) -> None:
        await ctx.reply("Use /qr", delete_after=5, ephemeral=True, mention_author=False)

    async def _send_qr(
        self,
        ctx: commands.Context,
        *,
        data: bytes,
        filename: str,
        title: str,
        description: str | None = None,
        color: discord.Color | int = 0x00FFFF,
        fields: list[tuple[str, str]] | None = None,
    ) -> None:
        safe_description = _truncate(description, EMBED_DESCRIPTION_LIMIT) if description is not None else None
        embed = discord.Embed(title=title, description=safe_description, color=color)
        if fields:
            for name, value in fields:
                embed.add_field(name=name, value=_truncate(value, EMBED_FIELD_VALUE_LIMIT), inline=False)
        attachment_name = Path(filename).name
        embed.set_image(url=f"attachment://{attachment_name}")
        embed.set_footer(text=f"Requested by {ctx.author}", icon_url=ctx.author.display_avatar.url)
        await ctx.send(embed=embed, file=discord.File(io.BytesIO(data), filename=attachment_name))

    def _qr_filename(self, ctx: commands.Context, prefix: str) -> str:
        return f"{prefix}qr_{ctx.author.id}.png"

    async def _generate_qr_for_command(self, ctx: commands.Context, data: str) -> bytes | None:
        try:
            generated = await run_cpu(generate_qr_bytes, data, fill_gradient=QR_GRADIENT)
        except TimeoutError:
            await ctx.send("QR generation is busy. Please try again shortly.", ephemeral=True)
            return None

        if generated:
            return generated

        await ctx.send(
            embed=discord.Embed(
                description="Failed to generate QR code.",
                color=discord.Color.red(),
            )
        )
        return None

    @qr_group.command(name="text", description="Create a QR with custom text", aliases=["txt"])
    @app_commands.describe(txt="The text to encode in the QR code (max 200 characters).")
    async def qr_text(self, ctx: commands.Context, *, txt: str) -> None:
        if len(txt) > 200:
            await ctx.send(
                embed=discord.Embed(
                    description="Text too long. Please limit to 200 characters.",
                    color=discord.Color.red(),
                ),
                delete_after=5,
                ephemeral=True,
            )
            return

        qr_bytes = await self._generate_qr_for_command(ctx, txt)
        if qr_bytes is None:
            return

        await self._send_qr(
            ctx,
            data=qr_bytes,
            filename=self._qr_filename(ctx, "text"),
            title="Text QR Code",
            description=f"**Content:** {txt}",
        )

    @qr_group.command(name="crypto", description="Create a QR for a crypto address")
    @app_commands.describe(
        network="The crypto network",
        addy=f"The address to encode in the QR code (max {MAX_QR_CRYPTO_LENGTH} characters).",
    )
    @app_commands.choices(network=CRYPTO_NETWORK_CHOICES)
    async def qr_crypto(self, ctx: commands.Context, network: str, *, addy: str) -> None:
        network = network.value if isinstance(network, app_commands.Choice) else network
        network = network.strip().lower()
        network_data = CRYPTO_NETWORK_BY_VALUE.get(network)
        if not network_data:
            await ctx.send(
                embed=discord.Embed(
                    description="Please choose a supported crypto network.",
                    color=discord.Color.red(),
                ),
                ephemeral=True,
            )
            return

        addy_value = addy.strip()
        if not addy_value:
            await ctx.send(
                embed=discord.Embed(
                    description="Usage: /qr crypto <network> <addy>",
                    color=discord.Color.red(),
                ),
                ephemeral=True,
            )
            return
        if len(addy_value) > MAX_QR_CRYPTO_LENGTH:
            await ctx.send(
                embed=discord.Embed(
                    description=f"Address too long. Please limit to {MAX_QR_CRYPTO_LENGTH} characters.",
                    color=discord.Color.red(),
                ),
                delete_after=5,
                ephemeral=True,
            )
            return

        qr_payload = crypto_qr_payload(network_data, addy_value)
        qr_bytes = await self._generate_qr_for_command(ctx, qr_payload)
        if qr_bytes is None:
            return

        await self._send_qr(
            ctx,
            data=qr_bytes,
            filename=self._qr_filename(ctx, network),
            title=f"{network_data.name} QR Code",
            description=f"Addy: {addy_value}",
            fields=[("Payload", qr_payload)],
        )

    @qr_group.command(
        name="upi",
        description="Create a QR for UPI with optional amount",
        aliases=["inr"],
    )
    @app_commands.describe(
        upi_id="The UPI ID to encode in the QR code.",
        amount="The amount to include in the UPI QR code (optional).",
        note="A note to include in the UPI QR code (optional, max 100 characters).",
    )
    async def qr_upi(
        self,
        ctx: commands.Context,
        upi_id: str,
        amount: float | None = None,
        *,
        note: str | None = None,
    ) -> None:
        upi_value = upi_id.strip()
        if not upi_value:
            await ctx.send(
                embed=discord.Embed(
                    description="Usage: /qrcode upi <upi_id> [amount] [note]",
                    color=discord.Color.red(),
                )
            )
            return
        if len(upi_value) > 25:
            await ctx.send(
                embed=discord.Embed(
                    description="UPI ID too long. Please limit to 25 characters.",
                    color=discord.Color.red(),
                ),
                delete_after=5,
                ephemeral=True,
            )
            return
        if note and len(note) > 100:
            await ctx.send(
                embed=discord.Embed(
                    description="Note too long. Please limit to 100 characters.",
                    color=discord.Color.red(),
                ),
                delete_after=5,
                ephemeral=True,
            )
            return
        url = f"upi://pay?pa={upi_value}&pn=RecipientName"
        if amount:
            url += f"&am={amount}&cu=INR"

        qr_bytes = await self._generate_qr_for_command(ctx, url)
        if qr_bytes is None:
            return

        await self._send_qr(
            ctx,
            data=qr_bytes,
            filename=self._qr_filename(ctx, "upi"),
            title="UPI QR Code",
            color=0x00FFFF,
            fields=[
                ("UPI ID", upi_value),
                ("Amount", f"₹{amount}" if amount else "Not provided"),
                ("Note", note if note else "None"),
            ],
        )

    @qr_group.command(name="paypal", description="Create QR for PayPal", aliases=["pp"])
    async def paypal_qr(self, ctx: commands.Context, ppid: str) -> None:

        if len(ppid) > 50:
            await ctx.send(
                embed=discord.Embed(
                    description="PayPal ID too long. Please limit to 50 characters.",
                    color=discord.Color.red(),
                ),
                delete_after=5,
                ephemeral=True,
            )
            return

        ppid_value = ppid.strip()
        if "@" in ppid_value:
            url = f"https://www.paypal.com/paypalme/send?recipient={ppid_value}"
        else:
            url = f"https://www.paypal.me/{ppid_value}"

        qr_bytes = await self._generate_qr_for_command(ctx, url)
        if qr_bytes is None:
            return

        await self._send_qr(
            ctx,
            data=qr_bytes,
            filename=self._qr_filename(ctx, "paypal"),
            title="PayPal QR Code",
            color=discord.Color.blue(),
            fields=[("PayPal", ppid_value)],
        )

    @qr_group.command(name="url", description="Create a QR with custom URL", aliases=["link"])
    @app_commands.describe(url=f"The URL to encode in the QR code (max {MAX_QR_URL_LENGTH} characters).")
    async def qr_url(self, ctx: commands.Context, *, url: str) -> None:
        if len(url) > MAX_QR_URL_LENGTH:
            await ctx.send(
                embed=discord.Embed(
                    description=f"URL too long. Please limit to {MAX_QR_URL_LENGTH} characters.",
                    color=discord.Color.red(),
                ),
                delete_after=5,
                ephemeral=True,
            )
            return

        qr_bytes = await self._generate_qr_for_command(ctx, url)
        if qr_bytes is None:
            return

        await self._send_qr(
            ctx,
            data=qr_bytes,
            filename=self._qr_filename(ctx, "url"),
            title="URL QR Code",
            description=f"**URL:** {url}",
            color=discord.Color.blurple(),
        )

    @qr_group.command(name="esewa", description="Create a QR for eSewa", aliases=["npr"])
    @app_commands.describe(
        number=f"The eSewa number or ID (max {MAX_QR_ESEWA_NUMBER_LENGTH} characters).",
        fullname=f"The recipient name (max {MAX_QR_ESEWA_NAME_LENGTH} characters).",
    )
    async def qr_esewa(
        self,
        ctx: commands.Context,
        number: str,
        *,
        fullname: str,
    ) -> None:

        number_value = number.strip()
        fullname_value = fullname.strip()
        if len(number_value) > MAX_QR_ESEWA_NUMBER_LENGTH:
            await ctx.send(
                embed=discord.Embed(
                    description=f"eSewa number too long. Please limit to {MAX_QR_ESEWA_NUMBER_LENGTH} characters.",
                    color=discord.Color.red(),
                ),
                delete_after=5,
                ephemeral=True,
            )
            return
        if len(fullname_value) > MAX_QR_ESEWA_NAME_LENGTH:
            await ctx.send(
                embed=discord.Embed(
                    description=f"Name too long. Please limit to {MAX_QR_ESEWA_NAME_LENGTH} characters.",
                    color=discord.Color.red(),
                ),
                delete_after=5,
                ephemeral=True,
            )
            return
        qr_data = f'{{"eSewa_id":"{number_value}","name":"{fullname_value}"}}'

        qr_bytes = await self._generate_qr_for_command(ctx, qr_data)
        if qr_bytes is None:
            return

        await self._send_qr(
            ctx,
            data=qr_bytes,
            filename=self._qr_filename(ctx, "esewa"),
            title="eSewa QR Code",
            description=f"**Name:** {fullname_value}\n**Number:** {number_value}",
            color=discord.Color.dark_green(),
        )

    @commands.hybrid_command(name="deco", description="Get a user avatar decoration.")
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(user="The user whose avatar decoration you want to see.")
    @commands.cooldown(1, 5, commands.BucketType.user)
    @commands.max_concurrency(50, commands.BucketType.default, wait=True)
    async def deco(self, ctx: commands.Context, user: discord.User | None = None) -> None:
        """Get a user avatar decoration."""
        target = user or ctx.author
        decoration = target.avatar_decoration
        if not decoration:
            await ctx.send(f"{target} does not have an avatar decoration.")
            return
        await ctx.send(
            f"{Emoji.INVITE.value} [Link of decoration](https://discord.com/shop#itemSkuId={target.avatar_decoration_sku_id})\n"
            f"[Download {Emoji.DOWNLOAD}]({target.avatar_decoration.url})"
        )

    async def _fetch_deco_results(
        self, query: str, category: str | None = None
    ) -> tuple[list[dict] | None, int | None]:
        """Fetch Discord shop search results for a query, cached for an hour."""

        async def _load() -> tuple[list[dict] | None, int | None]:
            url = f"{SHOP_CATALOG_URL}?q={quote(query)}"
            if category:
                url += f"&type={quote(category)}"
            data, status = await fetch_json(self.aiohttp, url)
            if data is None:
                return None, status
            items = data.get("results") if isinstance(data, dict) else None
            if not isinstance(items, list):
                return None, status
            results = [item for item in items if isinstance(item, dict)]
            if category:
                results = [item for item in results if item.get("type") == category]
            return results, status

        return await cache.get_or_set_async(
            f"deco_search:{category or 'all'}:{query.lower()}",
            _load,
            ttl=DECO_SEARCH_CACHE_TTL,
            cache_if=lambda result: result[0] is not None,
        )

    async def _fetch_deco_preview(self, image_url: object, sku: object) -> bytes | None:
        """Download a preset and return its first frame as a static PNG, cached for an hour."""
        if not isinstance(image_url, str) or not image_url or not sku:
            return None

        cache_key = str(sku)

        async def _load() -> bytes | None:
            if self._preview_failures.has(cache_key):
                return None
            async with self._preview_slots:
                try:
                    async with self.aiohttp.get(image_url) as response:
                        if response.status != 200:
                            return None
                        data = await read_limited(response, MAX_DECO_PREVIEW_BYTES)
                    if not data:
                        self._preview_failures.set(cache_key, True)
                        return None
                    preview = await run_cpu(_extract_first_frame, data)
                    if not preview:
                        self._preview_failures.set(cache_key, True)
                        return None
                    return preview
                except (TimeoutError, aiohttp.ClientError):
                    return None

        return await self._previews.get_or_set_async(cache_key, _load, cache_if=bool)

    @commands.hybrid_command(
        name="deco-search",
        description="Search the Discord shop for decorations, effects, nameplates, frames, and bundles.",
    )
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.choices(category=DECO_TYPE_CHOICES)
    @app_commands.describe(
        query="The name (or part of it) of the shop item.",
        category="Optional item category to filter results.",
    )
    @commands.cooldown(1, 5, commands.BucketType.user)
    @commands.max_concurrency(50, commands.BucketType.default, wait=True)
    async def deco_search(self, ctx: commands.Context, *, query: str, category: str | None = None) -> None:
        """Search the Discord shop for decorations, effects, nameplates, frames, and bundles."""
        category_value = category.value if isinstance(category, app_commands.Choice) else category
        if isinstance(category_value, str):
            category_value = category_value.strip().lower() or None
            if category_value is not None and category_value not in DECO_TYPE_LABELS:
                await ctx.reply(
                    "Please choose a supported shop category.",
                    mention_author=False,
                    ephemeral=True,
                )
                return

        query = query.strip()
        if not query:
            await ctx.reply("Please provide a name to search for.", mention_author=False, ephemeral=True)
            return
        if len(query) > MAX_DECO_SEARCH_QUERY:
            await ctx.reply(
                f"Search queries must be {MAX_DECO_SEARCH_QUERY} characters or less.",
                mention_author=False,
                ephemeral=True,
            )
            return

        # Collapse runs of whitespace so exact matching and cache keys are normalized.
        query = " ".join(query.split())

        await ctx.defer()

        items, status = await self._fetch_deco_results(query, category=category_value)
        if items is None:
            if status is not None:
                await ctx.send("The shop catalog is currently unavailable. Please try again later.")
            else:
                await ctx.send("Could not reach the shop catalog. Please try again later.")
            return

        if not items:
            label = DECO_TYPE_LABELS[category_value].lower() if category_value else "shop item"
            await ctx.reply(
                f"No {label} found for `{discord.utils.escape_markdown(query)}`.",
                mention_author=False,
            )
            return

        # If the query is an exact (case-insensitive) item name,
        # show only that match(es) straight away instead of every result.
        query_normalized = query.lower()
        exact_matches = [
            item
            for item in items
            if any(
                " ".join(str(item.get(field) or "").split()).lower() == query_normalized
                for field in ("name", "display_name")
            )
        ]
        if exact_matches:
            items = exact_matches
        items = items[:MAX_DECO_RESULTS]

        total = len(items)
        embeds = [_build_deco_embed(item, index, total) for index, item in enumerate(items, start=1)]
        for embed in embeds:
            embed.set_footer(
                text=f"Requested by {ctx.author} • Prices in USD",
                icon_url=ctx.author.display_avatar.url,
            )

        # Attach a light static preview per result so embeds load instantly
        # instead of pulling the full animated preset. All files ride along
        # with the first message, so page turns need no further uploads.
        previews = await asyncio.gather(
            *(self._fetch_deco_preview(_deco_image_url(item), item.get("sku_id") or item.get("sku")) for item in items),
            return_exceptions=True,
        )
        files: list[discord.File] = []
        for embed, item, preview in zip(embeds, items, previews, strict=True):
            if not isinstance(preview, bytes) or not preview:
                continue
            sku = item.get("sku_id") or item.get("sku")
            if not sku:
                continue
            filename = f"deco_{sku}.png"
            files.append(discord.File(io.BytesIO(preview), filename=filename))
            embed.set_image(url=f"attachment://{filename}")
        send_kwargs: dict = {"files": files} if files else {}

        if total == 1:
            await ctx.reply(embed=embeds[0], mention_author=False, **send_kwargs)
            return

        view = EmbedPaginator(embeds, author_id=ctx.author.id)
        view.message = await ctx.reply(view=view, mention_author=False, **send_kwargs)


async def setup(bot: Amenity) -> None:
    await bot.add_cog(UserUtility(bot))
