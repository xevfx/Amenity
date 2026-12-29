from __future__ import annotations

import asyncio
import base64
import contextlib
import errno
import hashlib
import hmac
import io
import json
import os
import re
import struct
import tempfile
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    import msvcrt
except ImportError:
    msvcrt = None
from urllib.parse import SplitResult, parse_qsl, quote, quote_plus, urlencode, urlsplit, urlunsplit

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands
from googletrans import LANGUAGES, Translator
from PIL import Image, ImageDraw, ImageOps
from simpleeval import simple_eval

try:
    import pyfiglet
except ImportError:  # pragma: no cover - exercised only when the optional runtime dependency is absent
    pyfiglet = None

from api.emojis import Emoji
from api.http import close_http_session, create_http_session, read_limited
from api.log import log_exception
from api.paginator import EmbedPaginator
from api.users import fetch_user_cached
from core.cache import cache
from core.checks import premium_required
from core.workers import run_cpu

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from core.amenity import Amenity

STROKE_SIZE = 5
MAX_TEXT_OUTPUT = 1900
EMBED_FIELD_VALUE_LIMIT = 1024
CODE_BLOCK_OVERHEAD = 8
MAX_FIGLET_TEXT = 60
FIGLET_WIDTH = 120
FIGLET_FONTS = {
    "standard": "standard",
    "slant": "slant",
    "small": "small",
    "big": "big",
    "block": "block",
    "bubble": "bubble",
    "digital": "digital",
    "mini": "mini",
}
FIGLET_FONT_PREFIX_PATTERN = re.compile(r"^(?:font=|\[)([a-z0-9_-]+)(?:\]|\s+)(.*)$", re.IGNORECASE | re.DOTALL)
MAX_SAY_MESSAGE = 2000
MAX_SAY_EMBED_DESCRIPTION = 4096
MAX_SEARCH_QUERY = 400
MAX_SEARCH_RESULTS = 1
MAX_SEARCH_SUMMARY = 300
TAVILY_SEARCH_CACHE_TTL = 300
WIKIPEDIA_SEARCH_CACHE_TTL = 120
TINYURL_CACHE_TTL = 3600
TRANSLATE_CACHE_TTL = 3600
HTML_GIST_CACHE_TTL = 3600
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_TINYURL_RESPONSE_BYTES = 1024
MAX_HTML_PREVIEW_BYTES = 1_000_000
TRANSLATE_CONTEXT_MENU_CONCURRENCY = 4
HTML_PREVIEW_CONCURRENCY = 2
ALLOWED_IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tiff", ".tif")
WIKIPEDIA_SEARCH_URL = "https://en.wikipedia.org/w/api.php"
WIKIPEDIA_USER_AGENT = "AmenityBot/1.0 (https://github.com/xevfx/Amenity; bot@amenity)"
TAVILY_SEARCH_URL = "https://api.tavily.com/search"
TAVILY_USAGE_URL = "https://api.tavily.com/usage"
TAVILY_USAGE_PATH = Path(__file__).resolve().parent.parent / "data" / "tavily_usage.json"
TAVILY_USAGE_LOCK_PATH = TAVILY_USAGE_PATH.with_suffix(".lock")
TAVILY_USAGE_LOCK_TIMEOUT = 5.0
TAVILY_KEY_ENV_VARS = ("TAVILY_API_KEY", "TAVILY_KEY")
TRACKING_PARAMS = {
    "_branch_match_id",
    "_branch_referrer",
    "__s",
    "action_object_map",
    "action_ref_map",
    "action_type_map",
    "adgroupid",
    "adid",
    "ascsubtag",
    "campaignid",
    "campid",
    "ck_subscriber_id",
    "creative",
    "creativeid",
    "dclid",
    "dicbo",
    "dm_i",
    "ef_id",
    "fbclid",
    "feature",
    "gclid",
    "gbraid",
    "hsctatracking",
    "igsh",
    "igshid",
    "irclickid",
    "itm_campaign",
    "itm_content",
    "itm_medium",
    "itm_source",
    "itm_term",
    "mc",
    "mc_cid",
    "mc_eid",
    "mibextid",
    "mkcid",
    "mkevt",
    "mkrid",
    "mkwid",
    "mkt_tok",
    "msclkid",
    "oly_anon_id",
    "oly_enc_id",
    "pp",
    "ref",
    "ref_",
    "ref_src",
    "ref_url",
    "referer",
    "s",
    "si",
    "soc_src",
    "soc_trk",
    "spm",
    "sr_share",
    "tag",
    "trk",
    "trkcampaign",
    "twclid",
    "ved",
    "vero_conv",
    "vero_id",
    "wbraid",
    "yclid",
}
TRACKING_PREFIXES = (
    "_hs",
    "fb_",
    "ga_",
    "hsa_",
    "matomo_",
    "mtm_",
    "pk_",
    "sc_",
    "utm_",
)
SESSION_PARAMS = {
    "jsessionid",
    "phpsessid",
    "session",
    "sessionid",
    "sid",
}
REDIRECT_PARAMS = ("url", "u", "q", "target", "redirect", "redirect_url", "redirect_uri", "to")
CONTENT_PARAMS_BY_HOST = {
    "youtu.be": {"list", "t"},
    "youtube.com": {"v", "list", "t"},
    "www.youtube.com": {"v", "list", "t"},
    "m.youtube.com": {"v", "list", "t"},
    "music.youtube.com": {"v", "list", "t"},
}
REDIRECT_HOST_PARTS = (
    "facebook.com",
    "google.",
    "instagram.com",
    "linkedin.com",
    "outlook.",
    "safelinks.protection.",
)
QUERY_LINKS = {
    "google": "https://www.google.com/search?q={query}",
    "google-images": "https://www.google.com/search?tbm=isch&q={query}",
    "youtube": "https://www.youtube.com/results?search_query={query}",
    "twitter": "https://x.com/search?q={query}",
    "chatgpt": "https://chatgpt.com/?q={query}",
    "grok": "https://grok.com/?q={query}",
    "duckduckgo": "https://duckduckgo.com/?q={query}",
    "bing": "https://www.bing.com/search?q={query}",
    "reddit": "https://www.reddit.com/search/?q={query}",
    "github": "https://github.com/search?q={query}",
    "stackoverflow": "https://stackoverflow.com/search?q={query}",
    "wikipedia": "https://en.wikipedia.org/w/index.php?search={query}",
    "maps": "https://www.google.com/maps/search/{query}",
}
MORSE_CODE = {
    "A": ".-",
    "B": "-...",
    "C": "-.-.",
    "D": "-..",
    "E": ".",
    "F": "..-.",
    "G": "--.",
    "H": "....",
    "I": "..",
    "J": ".---",
    "K": "-.-",
    "L": ".-..",
    "M": "--",
    "N": "-.",
    "O": "---",
    "P": ".--.",
    "Q": "--.-",
    "R": ".-.",
    "S": "...",
    "T": "-",
    "U": "..-",
    "V": "...-",
    "W": ".--",
    "X": "-..-",
    "Y": "-.--",
    "Z": "--..",
    "0": "-----",
    "1": ".----",
    "2": "..---",
    "3": "...--",
    "4": "....-",
    "5": ".....",
    "6": "-....",
    "7": "--...",
    "8": "---..",
    "9": "----.",
    ".": ".-.-.-",
    ",": "--..--",
    "?": "..--..",
    "'": ".----.",
    "!": "-.-.--",
    "/": "-..-.",
    "(": "-.--.",
    ")": "-.--.-",
    "&": ".-...",
    ":": "---...",
    ";": "-.-.-.",
    "=": "-...-",
    "+": ".-.-.",
    "-": "-....-",
    "_": "..--.-",
    '"': ".-..-.",
    "$": "...-..-",
    "@": ".--.-.",
}
REVERSE_MORSE_CODE = {value: key for key, value in MORSE_CODE.items()}


def _truncate(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    if limit <= 1:
        return value[:limit]
    return f"{value[: limit - 1]}…"


def _code_block(value: str, *, limit: int = EMBED_FIELD_VALUE_LIMIT) -> str:
    truncated = _truncate(value.replace("```", "`\u200b``"), limit - CODE_BLOCK_OVERHEAD)
    return f"```\n{truncated}\n```"


# Reverse language-name lookup, built once instead of per translate call.
_REVERSE_LANGUAGES = {name.lower(): code for code, name in LANGUAGES.items()}


def _resolve_language(value: str) -> tuple[str, str] | None:
    if not value:
        return None
    normalized = value.strip().lower()
    if not normalized:
        return None
    normalized = normalized.replace("_", "-")
    if normalized in LANGUAGES:
        return normalized, LANGUAGES[normalized]
    code = _REVERSE_LANGUAGES.get(normalized)
    if code:
        return code, LANGUAGES[code]
    return None


def _remove_instagram_tracking(link: str) -> str:
    has_scheme = bool(re.match(r"https?://", link, flags=re.IGNORECASE))
    parseable_link = link if has_scheme else f"https://{link}"
    parts = urlsplit(parseable_link)
    query = urlencode(
        [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key.lower() != "igsh"]
    )
    cleaned = urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))
    return cleaned if has_scheme else cleaned.removeprefix("https://")


def _parse_figlet_input(text: str) -> tuple[str, str]:
    normalized = " ".join(text.split())
    match = FIGLET_FONT_PREFIX_PATTERN.match(normalized)
    if not match:
        return "standard", normalized

    requested_font, remaining_text = match.groups()
    font = FIGLET_FONTS.get(requested_font.lower())
    if font is None:
        return "standard", normalized
    return font, remaining_text.strip()


def _normalize_crypto_method(method: str) -> str:
    normalized = method.strip().lower().replace("_", "-")
    aliases = {
        "base64": "base64",
        "b64": "base64",
        "base-64": "base64",
        "morse": "morse",
        "moss": "morse",
        "moss-code": "morse",
        "morse-code": "morse",
        "secret": "secret-key",
        "key": "secret-key",
        "secretkey": "secret-key",
        "secret-key": "secret-key",
    }
    if normalized not in aliases:
        raise ValueError("Unsupported method. Use base64, morse, or secret-key.")
    return aliases[normalized]


def _morse_encode(text: str) -> str:
    words = []
    for word in text.upper().split(" "):
        if not word:
            continue
        letters = [MORSE_CODE[char] for char in word if char in MORSE_CODE]
        if letters:
            words.append(" ".join(letters))
    if not words:
        raise ValueError("Text contains no Morse-supported characters.")
    return " / ".join(words)


def _morse_decode(text: str) -> str:
    words = []
    for word in re.split(r"\s*/\s*", text.strip()):
        if not word:
            continue
        letters = []
        for code in word.split():
            if code not in REVERSE_MORSE_CODE:
                raise ValueError(f"Invalid Morse code: {code}")
            letters.append(REVERSE_MORSE_CODE[code])
        words.append("".join(letters))
    if not words:
        raise ValueError("No Morse code found.")
    return " ".join(words)


def _xor_with_key(data: bytes, key: str) -> bytes:
    if not key:
        raise ValueError("A secret key is required for secret-key mode.")

    key_bytes = key.encode("utf-8")
    output = bytearray()
    counter = 0
    while len(output) < len(data):
        output.extend(hashlib.sha256(key_bytes + counter.to_bytes(8, "big")).digest())
        counter += 1
    return bytes(value ^ output[index] for index, value in enumerate(data))


def _encrypt_text(method: str, text: str, key: str | None = None) -> str:
    method = _normalize_crypto_method(method)
    if method == "base64":
        return base64.b64encode(text.encode("utf-8")).decode("ascii")
    if method == "morse":
        return _morse_encode(text)
    encrypted = _xor_with_key(text.encode("utf-8"), key or "")
    return base64.urlsafe_b64encode(encrypted).decode("ascii")


def _decrypt_text(method: str, text: str, key: str | None = None) -> str:
    method = _normalize_crypto_method(method)
    if method == "base64":
        return base64.b64decode(text.encode("ascii"), validate=True).decode("utf-8")
    if method == "morse":
        return _morse_decode(text)
    encrypted = base64.urlsafe_b64decode(text.encode("ascii"))
    return _xor_with_key(encrypted, key or "").decode("utf-8")


def _totp_code(secret: str, *, interval: int = 30, digits: int = 6) -> tuple[str, int, int]:
    normalized = re.sub(r"\s+", "", secret).upper()
    normalized += "=" * (-len(normalized) % 8)
    key = base64.b32decode(normalized, casefold=True)
    now = int(time.time())
    counter = now // interval
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    resets_in = interval - (now % interval)
    return str(value % (10**digits)).zfill(digits), resets_in, now + resets_in


def _host_without_port(netloc: str) -> str:
    return netloc.rsplit("@", maxsplit=1)[-1].split(":", maxsplit=1)[0].lower()


def _is_tracking_param(key: str, host: str) -> bool:
    lower_key = key.lower()
    keep_params = CONTENT_PARAMS_BY_HOST.get(host, set())
    if lower_key in keep_params:
        return False
    return (
        lower_key in TRACKING_PARAMS
        or lower_key in SESSION_PARAMS
        or any(lower_key.startswith(prefix) for prefix in TRACKING_PREFIXES)
    )


def _redirect_target(parsed: SplitResult) -> str | None:
    host = _host_without_port(parsed.netloc)
    is_known_redirector = any(part in host for part in REDIRECT_HOST_PARTS)
    params = parse_qsl(parsed.query, keep_blank_values=True)
    for key, value in params:
        if key.lower() not in REDIRECT_PARAMS:
            continue
        target = value.strip()
        target_parsed = urlsplit(target)
        if target_parsed.scheme in {"http", "https"} and target_parsed.netloc:
            if is_known_redirector or len(params) <= 2:
                return target
    return None


def _clean_path(path: str) -> tuple[str, list[str]]:
    removed: list[str] = []
    clean_path = re.sub(r";(?:jsessionid|phpsessid|sid|sessionid)=[^/?#;]*", "", path, flags=re.IGNORECASE)
    if clean_path != path:
        removed.append("path session id")

    before_ref_cleanup = clean_path
    clean_path = re.sub(r"/ref=[^/?#]*", "", clean_path, flags=re.IGNORECASE)
    if clean_path != before_ref_cleanup:
        removed.append("path ref")
    return clean_path, removed


def _sanitize_url(url: str) -> tuple[str, list[str]]:
    parsed = urlsplit(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Please provide a valid http or https URL.")

    removed: list[str] = []
    for _ in range(3):
        target = _redirect_target(parsed)
        if target is None:
            break
        removed.append("redirect wrapper")
        parsed = urlsplit(target)

    host = _host_without_port(parsed.netloc)
    clean_path, path_removed = _clean_path(parsed.path)
    removed.extend(path_removed)

    kept_params: list[tuple[str, str]] = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        value_parsed = urlsplit(value.strip())
        if _is_tracking_param(key, host):
            removed.append(key)
            continue
        if key.lower() in REDIRECT_PARAMS and value_parsed.scheme in {"http", "https"} and value_parsed.netloc:
            removed.append(key)
            continue
        kept_params.append((key, value))

    clean_query = urlencode(kept_params, doseq=True)
    fragment = parsed.fragment
    if fragment.lower().startswith(":~:text="):
        fragment = ""
        removed.append("text fragment")

    return urlunsplit((parsed.scheme, parsed.netloc, clean_path, clean_query, fragment)), removed


def _extract_user_ids(users: str) -> list[int]:
    ids: list[int] = []
    seen: set[int] = set()
    for match in re.finditer(r"<@!?(\d{15,25})>|(?<!\d)(\d{15,25})(?!\d)", users):
        raw_id = match.group(1) or match.group(2)
        user_id = int(raw_id)
        if user_id in seen:
            continue
        ids.append(user_id)
        seen.add(user_id)
    return ids


def _html_preview_url(url: str) -> str:
    return f"http://htmlpreview.github.io/?{url}"


def _is_valid_image_attachment(attachment: discord.Attachment) -> bool:
    content_type = attachment.content_type
    if content_type and content_type.strip():
        return content_type.strip().lower().startswith("image/")
    filename = (attachment.filename or "").lower()
    if "." not in filename:
        return True
    return filename.endswith(ALLOWED_IMAGE_EXTENSIONS)


def _github_token() -> str | None:
    token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
    if token:
        return token.strip() or None
    return None


def _has_avatar_decoration(user: discord.User) -> bool:
    return bool(
        getattr(user, "avatar_decoration", None)
        or getattr(user, "avatar_decoration_sku_id", None)
        or getattr(user, "avatar_decoration_data", None)
    )


class TOTPRefreshView(discord.ui.LayoutView):
    def __init__(self, secret: str, author_id: int) -> None:
        super().__init__(timeout=120)
        self.secret = secret
        self.author_id = author_id
        self.message: discord.Message | None = None
        self.content_component = discord.ui.TextDisplay("")
        self.container = discord.ui.Container(self.content_component)
        self.refresh_button = discord.ui.Button(label="Refresh code", style=discord.ButtonStyle.secondary)
        self.refresh_button.callback = self.refresh_code
        self.add_item(self.container)
        self.add_item(discord.ui.ActionRow(self.refresh_button))
        self._render()

    def _render(self) -> None:
        code, resets_in, reset_at = _totp_code(self.secret)
        self.content_component.content = (
            f"## 2FA Code\nCode: `{code}`\nResets: <t:{reset_at}:R> (`{reset_at}`)\n"
            f"Resets in: `{resets_in}s`\n-# Do not share your 2FA secret or code."
        )
        self.container.accent_colour = discord.Color.onyx_embed()

    async def on_timeout(self) -> None:
        for item in self.walk_children():
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        if self.message is not None:
            with contextlib.suppress(discord.HTTPException):
                await self.message.edit(view=self)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        if isinstance(error, discord.NotFound):
            return
        log_exception(error)

    async def refresh_code(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.author_id:
            with contextlib.suppress(discord.HTTPException):
                await interaction.response.send_message("This 2FA panel is not yours.", ephemeral=True)
            return
        try:
            self._render()
            with contextlib.suppress(discord.HTTPException):
                await interaction.response.edit_message(view=self)
        except discord.NotFound:
            return
        except Exception as exc:
            log_exception(exc)
            with contextlib.suppress(discord.HTTPException):
                await interaction.response.send_message("Failed to refresh the code.", ephemeral=True)


def add_stroke_to_avatar(
    image_bytes: bytes,
    *,
    stroke_size: int = STROKE_SIZE,
) -> bytes | None:
    """Crop avatar to a circle with a white border on a transparent background."""
    try:
        SCALE = 2
        with Image.open(io.BytesIO(image_bytes)) as raw:
            img = raw.convert("RGBA")

        size = max(img.width, img.height)
        square = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        square.paste(img, ((size - img.width) // 2, (size - img.height) // 2))

        canvas_size = size + stroke_size * 2
        ss = canvas_size * SCALE
        ss_size = size * SCALE
        ss_stroke = stroke_size * SCALE

        big = Image.new("RGBA", (ss, ss), (0, 0, 0, 0))
        draw = ImageDraw.Draw(big)
        draw.ellipse((0, 0, ss, ss), fill="white")

        mask = Image.new("L", (ss_size, ss_size), 0)
        draw_mask = ImageDraw.Draw(mask)
        draw_mask.ellipse((0, 0, ss_size, ss_size), fill=255)

        square_big = square.resize((ss_size, ss_size), Image.LANCZOS)
        big.paste(square_big, (ss_stroke, ss_stroke), mask)

        result = big.resize((canvas_size, canvas_size), Image.LANCZOS)
        output = io.BytesIO()
        result.save(output, "PNG", compress_level=1)
        return output.getvalue()
    except Exception as exc:
        log_exception(exc)
        return None


def rotate_avatar(
    image_bytes: bytes,
    angle: int,
) -> bytes | None:
    """Rotate an avatar image by the given angle."""
    try:
        with Image.open(io.BytesIO(image_bytes)) as raw:
            img = raw.convert("RGBA")
        rotated = img.rotate(angle, expand=True, resample=Image.LANCZOS)
        output = io.BytesIO()
        rotated.save(output, "PNG", compress_level=1)
        return output.getvalue()
    except Exception as exc:
        log_exception(exc)
        return None


def invert_image(
    image_bytes: bytes,
) -> bytes | None:
    """Invert the colours of an image."""
    try:
        with Image.open(io.BytesIO(image_bytes)) as raw:
            img = raw.convert("RGBA")
        r, g, b, a = img.split()
        rgb = Image.merge("RGB", (r, g, b))
        inverted = ImageOps.invert(rgb)
        inverted.putalpha(a)
        output = io.BytesIO()
        inverted.save(output, "PNG", compress_level=1)
        return output.getvalue()
    except Exception as exc:
        log_exception(exc)
        return None


@contextmanager
def _tavily_usage_process_lock() -> Iterator[None]:
    TAVILY_USAGE_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with TAVILY_USAGE_LOCK_PATH.open("a+") as handle:
        backend: str | None = None
        deadline = time.monotonic() + TAVILY_USAGE_LOCK_TIMEOUT
        if fcntl is not None:
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    backend = "fcntl"
                    break
                except OSError as exc:
                    if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK}:
                        raise
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Timed out waiting for the Tavily usage file lock") from exc
                    time.sleep(0.05)
        elif msvcrt is not None:
            handle.seek(0)
            if not handle.read(1):
                handle.seek(0)
                handle.write("0")
                handle.flush()
            while True:
                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    backend = "msvcrt"
                    break
                except OSError as exc:
                    if (
                        exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}
                        and getattr(exc, "winerror", None) != 33
                    ):
                        raise
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Timed out waiting for the Tavily usage file lock") from exc
                    time.sleep(0.05)

        try:
            yield
        finally:
            if backend == "fcntl":
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            elif backend == "msvcrt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


class Tools(commands.Cog):
    display_name = "Tools"
    group_name = "Tools"

    def __init__(self, bot: Amenity) -> None:
        self.bot = bot
        self.aiohttp = create_http_session()
        self._translator: Translator | None = None
        self._translator_lock = asyncio.Lock()
        self._pending_usage_tasks: set[asyncio.Task[None]] = set()
        self._translate_semaphore = asyncio.Semaphore(TRANSLATE_CONTEXT_MENU_CONCURRENCY)
        self._html_preview_semaphore = asyncio.Semaphore(HTML_PREVIEW_CONCURRENCY)
        self._resources = contextlib.AsyncExitStack()
        self._resources.push_async_callback(close_http_session, self.aiohttp)
        self.html_preview_menu = app_commands.ContextMenu(
            name="Preview HTML",
            callback=self.preview_html_file,
            type=discord.AppCommandType.message,
            allowed_installs=app_commands.AppInstallationType(guild=False, user=True),
            allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True),
        )
        app_commands.checks.cooldown(1, 15.0)(self.html_preview_menu)
        self.bot.tree.add_command(self.html_preview_menu)
        self.translate_to_english_menu = app_commands.ContextMenu(
            name="translate-to-english",
            callback=self.translate_to_english,
            type=discord.AppCommandType.message,
            allowed_installs=app_commands.AppInstallationType(guild=False, user=True),
            allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True),
        )
        app_commands.checks.cooldown(1, 5.0)(self.translate_to_english_menu)
        self.bot.tree.add_command(self.translate_to_english_menu)

    async def _get_translator(self) -> Translator:
        # httpx loads certificates synchronously. Build one client on first use.
        async with self._translator_lock:
            if self.aiohttp.closed:
                raise RuntimeError("The tools cog has been unloaded")
            if self._translator is None:
                translator = await asyncio.to_thread(Translator)
                self._translator = await self._resources.enter_async_context(translator)
            return self._translator

    async def cog_unload(self) -> None:
        loop = asyncio.get_running_loop()
        pending = [task for task in self._pending_usage_tasks if task.get_loop() is loop]
        if pending:
            _, unfinished = await asyncio.wait(pending, timeout=2)
            for task in unfinished:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        async with self._translator_lock:
            await self._resources.aclose()
            self._translator = None
        self.bot.tree.remove_command(
            self.html_preview_menu.name,
            type=self.html_preview_menu.type,
        )
        self.bot.tree.remove_command(
            self.translate_to_english_menu.name,
            type=self.translate_to_english_menu.type,
        )

    @staticmethod
    def _tavily_api_key() -> str:
        """Read the key in both local dotenv and hosting-secret conventions.

        Some hosts export secrets with quotes preserved (for example,
        ``"tvly-..."``), which makes an otherwise valid key fail with 401.
        """
        for name in TAVILY_KEY_ENV_VARS:
            value = os.getenv(name)
            if value:
                value = value.strip().strip("\"'")
                if value:
                    return value
        return ""

    async def _send_text_tool_response(
        self,
        ctx: commands.Context,
        *,
        content: str | None = None,
        embed: discord.Embed | None = None,
    ) -> None:
        if ctx.interaction:
            if ctx.interaction.response.is_done():
                await ctx.interaction.followup.send(content=content, embed=embed, ephemeral=True)
            else:
                await ctx.interaction.response.send_message(content=content, embed=embed, ephemeral=True)
            return
        await ctx.send(content=content, embed=embed)

    async def _create_html_gist(self, *, filename: str, content: str) -> tuple[str, str]:
        token = _github_token()
        if token is None:
            raise RuntimeError("Missing `GITHUB_TOKEN` or `GH_TOKEN` for Gist uploads.")

        payload = {
            "description": "HTML preview uploaded by Amenity",
            "public": False,
            "files": {
                filename: {
                    "content": content,
                }
            },
        }
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        async with self.aiohttp.post(
            "https://api.github.com/gists",
            json=payload,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            data = await resp.json(content_type=None)
            if resp.status not in {200, 201}:
                message = data.get("message") if isinstance(data, dict) else None
                raise RuntimeError(message or "Failed to create GitHub Gist.")

        if not isinstance(data, dict):
            raise RuntimeError("GitHub returned an invalid Gist response.")

        files = data.get("files")
        if not isinstance(files, dict) or filename not in files:
            raise RuntimeError("GitHub did not return the uploaded Gist file.")

        file_data = files[filename]
        raw_url = file_data.get("raw_url") if isinstance(file_data, dict) else None
        gist_url = data.get("html_url")
        if not raw_url or not gist_url:
            raise RuntimeError("GitHub did not return a usable Gist URL.")
        return raw_url, gist_url

    async def _create_html_gist_cached(self, *, filename: str, content: str) -> tuple[str, str]:
        digest = hashlib.sha256(f"{filename}\0{content}".encode()).hexdigest()
        cache_key = f"gist:html:{digest}"

        async def upload() -> tuple[str, str]:
            async with self._html_preview_semaphore:
                return await self._create_html_gist(filename=filename, content=content)

        return await cache.get_or_set_async(
            cache_key,
            upload,
            ttl=HTML_GIST_CACHE_TTL,
            cache_if=lambda result: bool(result[0] and result[1]),
        )

    @staticmethod
    def _read_tavily_usage() -> dict[str, object] | None:
        try:
            data = json.loads(TAVILY_USAGE_PATH.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return None
        return data if isinstance(data, dict) else None

    @staticmethod
    def _write_tavily_usage_unlocked(data: dict[str, object]) -> None:
        TAVILY_USAGE_PATH.parent.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=TAVILY_USAGE_PATH.parent,
                prefix=f".{TAVILY_USAGE_PATH.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                temporary_path = Path(handle.name)
                handle.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
            os.replace(temporary_path, TAVILY_USAGE_PATH)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    @staticmethod
    def _write_tavily_usage(data: dict[str, object]) -> None:
        with _tavily_usage_process_lock():
            Tools._write_tavily_usage_unlocked(data)

    @staticmethod
    def _record_tavily_credits_sync(credits: int) -> dict[str, object]:
        with _tavily_usage_process_lock():
            now = datetime.now(UTC)
            snapshot = Tools._read_tavily_usage() or {}
            if snapshot.get("period") != now.strftime("%Y-%m"):
                snapshot = {}

            used = snapshot.get("used", 0)
            limit = snapshot.get("limit", 1000)
            search_usage = snapshot.get("search_usage", 0)
            used = used if isinstance(used, int | float) else 0
            limit = limit if isinstance(limit, int | float) else 1000
            search_usage = search_usage if isinstance(search_usage, int | float) else 0
            snapshot.update(
                {
                    "provider": "tavily",
                    "source": "local_estimate",
                    "updated_at": now.isoformat(),
                    "period": now.strftime("%Y-%m"),
                    "plan": snapshot.get("plan", "Researcher"),
                    "used": used + credits,
                    "limit": limit,
                    "remaining": max(0, limit - used - credits),
                    "search_usage": search_usage + credits,
                    "paygo_usage": snapshot.get("paygo_usage", 0),
                    "paygo_limit": snapshot.get("paygo_limit", 0),
                }
            )
            Tools._write_tavily_usage_unlocked(snapshot)
            return snapshot

    async def _refresh_tavily_usage(self, api_key: str) -> tuple[dict[str, object] | None, int | None]:
        if self.aiohttp.closed:
            read_snapshot = await asyncio.to_thread(self._read_tavily_usage)
            return read_snapshot, None
        headers = {"Authorization": f"Bearer {api_key}"}
        try:
            async with self.aiohttp.get(TAVILY_USAGE_URL, headers=headers) as response:
                data = await response.json(content_type=None)
                if response.status != 200 or not isinstance(data, dict):
                    read_snapshot = await asyncio.to_thread(self._read_tavily_usage)
                    return read_snapshot, response.status
        except (TimeoutError, aiohttp.ClientError, json.JSONDecodeError) as exc:
            log_exception(exc)
            read_snapshot = await asyncio.to_thread(self._read_tavily_usage)
            return read_snapshot, None

        account = data.get("account")
        key = data.get("key")
        account_data = account if isinstance(account, dict) else {}
        key_data = key if isinstance(key, dict) else {}
        used = account_data.get("plan_usage", key_data.get("usage", 0))
        limit = account_data.get("plan_limit", key_data.get("limit", 0))
        used = used if isinstance(used, int | float) else 0
        limit = limit if isinstance(limit, int | float) else 0
        snapshot: dict[str, object] = {
            "provider": "tavily",
            "source": "tavily_api",
            "updated_at": datetime.now(UTC).isoformat(),
            "period": datetime.now(UTC).strftime("%Y-%m"),
            "plan": account_data.get("current_plan", "Unknown"),
            "used": used,
            "limit": limit,
            "remaining": max(0, limit - used),
            "search_usage": account_data.get("search_usage", key_data.get("search_usage", 0)),
            "paygo_usage": account_data.get("paygo_usage", 0),
            "paygo_limit": account_data.get("paygo_limit", 0),
        }
        await asyncio.to_thread(self._write_tavily_usage, snapshot)
        return snapshot, 200

    async def _record_tavily_credits(self, credits: int) -> dict[str, object]:
        return await asyncio.to_thread(self._record_tavily_credits_sync, credits)

    async def _sync_tavily_usage(self, api_key: str, credits: int) -> None:
        if self.aiohttp.closed:
            return
        try:
            _, usage_status = await self._refresh_tavily_usage(api_key)
            if usage_status != 200:
                await self._record_tavily_credits(credits)
        except Exception as exc:
            log_exception(exc)

    def _schedule_tavily_usage_sync(self, api_key: str, credits: int) -> asyncio.Task[None] | None:
        if self.aiohttp.closed:
            return None
        task = asyncio.create_task(self._sync_tavily_usage(api_key, credits))
        self._pending_usage_tasks.add(task)
        task.add_done_callback(self._pending_usage_tasks.discard)
        return task

    async def _search_web(self, query: str, api_key: str) -> tuple[list[dict[str, object]], int, int]:
        headers = {"Authorization": f"Bearer {api_key}"}
        payload = {
            "query": query,
            "search_depth": "basic",
            "max_results": MAX_SEARCH_RESULTS,
            "include_answer": True,
            "include_raw_content": False,
            "include_images": False,
        }
        async with self.aiohttp.post(TAVILY_SEARCH_URL, headers=headers, json=payload) as response:
            data = await response.json(content_type=None)
            if response.status != 200 or not isinstance(data, dict):
                return [], response.status, 0

        results = data.get("results")
        answer = data.get("answer")
        usage = data.get("usage")
        credits = usage.get("credits", 1) if isinstance(usage, dict) else 1
        credits = credits if isinstance(credits, int) else 1
        if not isinstance(results, list):
            return [], 200, credits
        clean_results = [result for result in results if isinstance(result, dict)]
        if clean_results and isinstance(answer, str) and answer.strip():
            clean_results[0] = {**clean_results[0], "_answer": answer.strip()}
        return clean_results, 200, credits

    async def _search_web_cached(
        self,
        query: str,
        api_key: str,
    ) -> tuple[list[dict[str, object]], int, int, bool]:
        normalized_query = " ".join(query.casefold().split())
        cache_key = f"tavily:search:{hashlib.sha256(normalized_query.encode()).hexdigest()}"
        fetched = False

        async def fetch() -> tuple[list[dict[str, object]], int, int]:
            nonlocal fetched
            fetched = True
            return await self._search_web(query, api_key)

        results, status, credits = await cache.get_or_set_async(
            cache_key,
            fetch,
            ttl=TAVILY_SEARCH_CACHE_TTL,
            cache_if=lambda result: result[1] == 200,
        )
        return results, status, credits, not fetched

    async def _search_wikipedia(self, query: str) -> tuple[list[dict[str, object]], dict | None]:
        normalized_query = " ".join(query.casefold().split())
        cache_key = f"wikipedia:search:{hashlib.sha256(normalized_query.encode()).hexdigest()}"

        async def fetch() -> tuple[list[dict[str, object]], dict | None]:
            return await self._fetch_wikipedia(query)

        return await cache.get_or_set_async(
            cache_key,
            fetch,
            ttl=WIKIPEDIA_SEARCH_CACHE_TTL,
            cache_if=lambda result: bool(result[0]),
        )

    async def _fetch_wikipedia(self, query: str) -> tuple[list[dict[str, object]], dict | None]:
        params = {
            "action": "query",
            "generator": "search",
            "gsrsearch": query,
            "gsrlimit": 5,
            "prop": "extracts|pageimages|info",
            "pilimit": 5,
            "piprop": "thumbnail",
            "pithumbsize": 240,
            "exlimit": 5,
            "exintro": 1,
            "explaintext": 1,
            "exchars": 320,
            "inprop": "url",
            "format": "json",
            "origin": "*",
        }
        headers = {"User-Agent": WIKIPEDIA_USER_AGENT}
        async with self.aiohttp.get(WIKIPEDIA_SEARCH_URL, params=params, headers=headers) as response:
            data = await response.json(content_type=None)
            if response.status != 200 or not isinstance(data, dict):
                return [], None

        query_data = data.get("query")
        pages = query_data.get("pages", {}) if isinstance(query_data, dict) else {}
        if not isinstance(pages, dict):
            return [], None

        clean_results = sorted(
            (value for value in pages.values() if isinstance(value, dict)),
            key=lambda page: page.get("index") if isinstance(page.get("index"), int) else 999,
        )
        summary_page = clean_results[0] if clean_results else None
        return clean_results, summary_page

    async def preview_html_file(self, interaction: discord.Interaction, message: discord.Message) -> None:
        html_file = next(
            (
                attachment
                for attachment in message.attachments
                if attachment.filename.lower().endswith((".html", ".htm"))
            ),
            None,
        )
        if html_file is None:
            await interaction.response.send_message("That message has no HTML file attachment.", ephemeral=True)
            return

        if html_file.size and html_file.size > MAX_HTML_PREVIEW_BYTES:
            await interaction.response.send_message(
                "HTML file must be 1 MB or smaller for preview upload.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        try:
            html_bytes = await html_file.read()
            if len(html_bytes) > MAX_HTML_PREVIEW_BYTES:
                await interaction.followup.send(
                    "HTML file must be 1 MB or smaller for preview upload.",
                    ephemeral=True,
                )
                return
            html_content = html_bytes.decode("utf-8", errors="replace")
            raw_url, gist_url = await self._create_html_gist_cached(
                filename=html_file.filename,
                content=html_content,
            )
        except Exception as exc:
            log_exception(exc)
            await interaction.followup.send(str(exc), ephemeral=True)
            return

        preview_url = _html_preview_url(raw_url)
        embed = discord.Embed(
            title="HTML Preview",
            description=f"[Open preview]({preview_url})",
            color=discord.Color.onyx_embed(),
        )
        embed.add_field(name="File", value=html_file.filename, inline=False)
        embed.add_field(name="Gist", value=f"[Open gist]({gist_url})", inline=False)
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def _say(self, ctx: commands.Context, message: str, *, in_embed: bool = False) -> None:
        message = message.strip()
        if not message:
            await ctx.reply("Please provide a message to send.", mention_author=False, ephemeral=True)
            return

        if in_embed:
            if len(message) > MAX_SAY_EMBED_DESCRIPTION:
                await ctx.reply(
                    f"Embed messages must be {MAX_SAY_EMBED_DESCRIPTION} characters or less.",
                    mention_author=False,
                    ephemeral=True,
                )
                return

            embed = discord.Embed(description=message, color=discord.Color.onyx_embed())
            await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            return

        if len(message) > MAX_SAY_MESSAGE:
            await ctx.reply(
                f"Messages must be {MAX_SAY_MESSAGE} characters or less.",
                mention_author=False,
                ephemeral=True,
            )
            return

        await ctx.send(message, allowed_mentions=discord.AllowedMentions.none())

    @commands.hybrid_group(
        name="say",
        description="Echo a message.",
        fallback="message",
        invoke_without_command=True,
    )
    @app_commands.describe(message="The message to echo.")
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def say_group(self, ctx: commands.Context, *, message: str) -> None:
        await self._say(ctx, message)

    @say_group.command(name="in-embed", description="Echo a message inside an embed.")
    @app_commands.describe(message="The message to echo inside an embed.")
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def say_in_embed(self, ctx: commands.Context, *, message: str) -> None:
        await self._say(ctx, message, in_embed=True)

    @commands.hybrid_group(
        name="image",
        invoke_without_command=True,
        with_app_command=True,
        description="Various image manipulation tools.",
    )
    @commands.cooldown(1, 10, commands.BucketType.user)
    @commands.max_concurrency(5, commands.BucketType.default, wait=True)
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def image_group(self, ctx: commands.Context) -> None:
        await ctx.reply(
            "Use /image add-stroke | rotate-right | rotate-left | rotate-up | rotate-down | invert",
            delete_after=5,
            ephemeral=True,
            mention_author=False,
        )

    @image_group.command(
        name="add-stroke",
        description="Add a white outline on the profile picture of selected users.",
    )
    @app_commands.describe(
        user="The user whose profile picture to add the stroke to.",
    )
    @app_commands.rename(user="user")
    @commands.cooldown(1, 10, commands.BucketType.user)
    async def image_add_stroke(
        self,
        ctx: commands.Context,
        user: discord.User | None = None,
    ) -> None:
        await self._process_avatar(
            ctx,
            user,
            add_stroke_to_avatar,
            "stroke",
            "Stroked Avatar",
        )

    async def _process_avatar(
        self,
        ctx: commands.Context,
        user: discord.User | None,
        process_fn: Callable[[bytes], bytes | None],
        filename_prefix: str,
        embed_title: str,
    ) -> None:
        target = user or ctx.author
        avatar_url = target.display_avatar.with_format("png").with_size(512)
        filename = f"{filename_prefix}_{target.id}.png"

        await ctx.defer()

        try:
            async with self.aiohttp.get(str(avatar_url)) as resp:
                if resp.status != 200:
                    await ctx.send("Failed to fetch the avatar.")
                    return
                avatar_bytes = await read_limited(resp, MAX_IMAGE_BYTES)
                if avatar_bytes is None:
                    await ctx.send("Avatar image is too large to process.")
                    return

            image_data = await run_cpu(process_fn, avatar_bytes)
            if image_data is None:
                await ctx.send("Failed to process the image.")
                return

            embed = discord.Embed(
                title=f"{embed_title}: {target}",
                color=discord.Color.onyx_embed(),
            )
            embed.set_image(url=f"attachment://{filename}")
            embed.set_footer(
                text=f"Requested by {ctx.author}",
                icon_url=ctx.author.display_avatar.url,
            )
            await ctx.send(embed=embed, file=discord.File(io.BytesIO(image_data), filename=filename))
        except Exception as exc:
            log_exception(exc)
            await ctx.send("An error occurred while processing the image.")

    @image_group.command(
        name="rotate-right",
        description="Rotate the profile picture 90 degrees clockwise.",
    )
    @app_commands.describe(
        user="The user whose profile picture to rotate.",
    )
    @commands.cooldown(1, 10, commands.BucketType.user)
    async def image_rotate_right(
        self,
        ctx: commands.Context,
        user: discord.User | None = None,
    ) -> None:
        await self._process_avatar(
            ctx,
            user,
            lambda b: rotate_avatar(b, -90),
            "rotate-right",
            "Rotated Right",
        )

    @image_group.command(
        name="rotate-left",
        description="Rotate the profile picture 90 degrees counter-clockwise.",
    )
    @app_commands.describe(
        user="The user whose profile picture to rotate.",
    )
    @commands.cooldown(1, 10, commands.BucketType.user)
    async def image_rotate_left(
        self,
        ctx: commands.Context,
        user: discord.User | None = None,
    ) -> None:
        await self._process_avatar(
            ctx,
            user,
            lambda b: rotate_avatar(b, 90),
            "rotate-left",
            "Rotated Left",
        )

    @image_group.command(
        name="rotate-up",
        description="Rotate the profile picture upside down.",
    )
    @app_commands.describe(
        user="The user whose profile picture to rotate.",
    )
    @commands.cooldown(1, 10, commands.BucketType.user)
    async def image_rotate_up(
        self,
        ctx: commands.Context,
        user: discord.User | None = None,
    ) -> None:
        await self._process_avatar(
            ctx,
            user,
            lambda b: rotate_avatar(b, 180),
            "rotate-up",
            "Rotated Up",
        )

    @image_group.command(
        name="rotate-down",
        description="Rotate the profile picture upside down.",
    )
    @app_commands.describe(
        user="The user whose profile picture to rotate.",
    )
    @commands.cooldown(1, 10, commands.BucketType.user)
    async def image_rotate_down(
        self,
        ctx: commands.Context,
        user: discord.User | None = None,
    ) -> None:
        await self._process_avatar(
            ctx,
            user,
            lambda b: rotate_avatar(b, 180),
            "rotate-down",
            "Rotated Down",
        )

    @image_group.command(
        name="invert",
        description="Invert the colours of an image.",
    )
    @app_commands.describe(
        image="The image to invert.",
    )
    @commands.cooldown(1, 10, commands.BucketType.user)
    async def image_invert(
        self,
        ctx: commands.Context,
        image: discord.Attachment,
    ) -> None:
        if image.size and image.size > MAX_IMAGE_BYTES:
            await ctx.send("Image must be 8 MB or smaller.")
            return

        if not _is_valid_image_attachment(image):
            await ctx.send("Please upload a valid image file.")
            return

        filename = f"invert_{ctx.author.id}.png"

        await ctx.defer()

        try:
            image_bytes = await image.read()
            if len(image_bytes) > MAX_IMAGE_BYTES:
                await ctx.send("Image must be 8 MB or smaller.")
                return

            image_data = await run_cpu(invert_image, image_bytes)
            if image_data is None:
                await ctx.send("Failed to process the image.")
                return

            embed = discord.Embed(
                title="Inverted Image",
                color=discord.Color.onyx_embed(),
            )
            embed.set_image(url=f"attachment://{filename}")
            embed.set_footer(
                text=f"Requested by {ctx.author}",
                icon_url=ctx.author.display_avatar.url,
            )
            await ctx.send(embed=embed, file=discord.File(io.BytesIO(image_data), filename=filename))
        except Exception as exc:
            log_exception(exc)
            await ctx.send("An error occurred while processing the image.")

    @commands.hybrid_command(name="search", description="Search the web.")
    @app_commands.describe(query="What you want to search for.")
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @commands.cooldown(1, 10, commands.BucketType.user)
    @commands.max_concurrency(5, commands.BucketType.default, wait=True)
    @premium_required()
    async def web_search(self, ctx: commands.Context, *, query: str) -> None:
        query = query.strip()
        if not query:
            await ctx.reply("Please provide something to search for.", mention_author=False, ephemeral=True)
            return
        if len(query) > MAX_SEARCH_QUERY:
            await ctx.reply(
                f"Search queries must be {MAX_SEARCH_QUERY} characters or less.",
                mention_author=False,
                ephemeral=True,
            )
            return

        api_key = self._tavily_api_key()
        if not api_key:
            await ctx.reply("Web search is not configured.", mention_author=False, ephemeral=True)
            return

        await ctx.defer()

        try:
            results, status, credits, cache_hit = await self._search_web_cached(query, api_key)
        except (TimeoutError, aiohttp.ClientError) as exc:
            log_exception(exc)
            await ctx.send("Web search is temporarily unavailable. Please try again.")
            return
        except Exception as exc:
            log_exception(exc)
            await ctx.send("An error occurred while searching the web.")
            return

        if status in (401, 403):
            await ctx.send("Web search is not configured correctly.")
            return
        if status == 429:
            await ctx.send("The web search limit has been reached. Please try again later.")
            return
        if status != 200:
            await ctx.send("Web search is temporarily unavailable. Please try again.")
            return

        embed = discord.Embed(
            title="Web Search",
            description=f"Results for **{discord.utils.escape_markdown(query[:250])}**",
            color=discord.Color.onyx_embed(),
        )
        result_count = 0
        for result in results[:MAX_SEARCH_RESULTS]:
            title = result.get("title")
            url = result.get("url")
            content = result.get("content")
            if not isinstance(title, str) or not isinstance(url, str) or not url.startswith(("https://", "http://")):
                continue

            safe_title = discord.utils.escape_markdown(title.strip())[:256] or "Search result"
            answer = result.get("_answer")
            if isinstance(answer, str) and answer.strip():
                safe_content = discord.utils.escape_markdown(answer.strip())[:900]
            else:
                safe_content = (
                    discord.utils.escape_markdown(content.strip())[:MAX_SEARCH_SUMMARY]
                    if isinstance(content, str)
                    else ""
                )
            value = f"{safe_content}\n[Open result]({url})" if safe_content else f"[Open result]({url})"
            embed.add_field(name=safe_title, value=value, inline=False)
            result_count += 1

        if not result_count:
            await ctx.send(f"No results found for `{discord.utils.escape_markdown(query[:100])}`.")
            return

        embed.set_footer(text="Search results provided by Tavily")
        if not cache_hit:
            self._schedule_tavily_usage_sync(api_key, credits)
        await ctx.send(embed=embed)

    @commands.hybrid_command(name="wikipedia", description="Search Wikipedia.")
    @app_commands.describe(query="What you want to search Wikipedia for.")
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def wikipedia(self, ctx: commands.Context, *, query: str) -> None:
        query = query.strip()
        if not query:
            await ctx.reply("Please provide something to search for.", mention_author=False, ephemeral=True)
            return
        if len(query) > MAX_SEARCH_QUERY:
            await ctx.reply(
                f"Search queries must be {MAX_SEARCH_QUERY} characters or less.",
                mention_author=False,
                ephemeral=True,
            )
            return

        await ctx.defer()

        try:
            results, page = await self._search_wikipedia(query)
        except (TimeoutError, aiohttp.ClientError) as exc:
            log_exception(exc)
            await ctx.send("Wikipedia is temporarily unavailable. Please try again.")
            return
        except Exception as exc:
            log_exception(exc)
            await ctx.send("An error occurred while searching Wikipedia.")
            return

        if not results:
            await ctx.send(f"No Wikipedia results found for `{discord.utils.escape_markdown(query[:100])}`.")
            return

        embed = discord.Embed(
            title="Wikipedia Search",
            description=f"Results for **{discord.utils.escape_markdown(query[:250])}**",
            color=discord.Color.onyx_embed(),
        )

        if isinstance(page, dict):
            title = page.get("title")
            extract = page.get("extract")
            fullurl = page.get("fullurl")
            thumbnail = page.get("thumbnail", {})
            if isinstance(title, str) and title.strip():
                embed.add_field(name="Top Result", value=title.strip(), inline=False)
            if isinstance(extract, str) and extract.strip():
                embed.add_field(
                    name="Summary",
                    value=discord.utils.escape_markdown(extract.strip())[:MAX_SEARCH_SUMMARY],
                    inline=False,
                )
            if isinstance(fullurl, str) and fullurl.startswith(("https://", "http://")):
                embed.add_field(name="Article", value=f"[Open article]({fullurl})", inline=False)
            if isinstance(thumbnail, dict):
                thumb_url = thumbnail.get("source")
                if isinstance(thumb_url, str) and thumb_url.startswith(("https://", "http://")):
                    embed.set_thumbnail(url=thumb_url)

        if len(results) > 1:
            lines = []
            for item in results[1:5]:
                title = item.get("title")
                snippet = item.get("snippet")
                extract = item.get("extract")
                if not isinstance(title, str):
                    continue
                clean_title = discord.utils.escape_markdown(title.strip())[:100]
                if isinstance(snippet, str) and snippet.strip():
                    raw_snippet = re.sub(r"<.*?>", "", snippet).replace("&quot;", '"').replace("&#039;", "'")
                elif isinstance(extract, str) and extract.strip():
                    raw_snippet = extract
                else:
                    raw_snippet = ""
                clean_snippet = discord.utils.escape_markdown(raw_snippet.strip())[:160]
                line = f"**{clean_title}**"
                if clean_snippet:
                    line += f" - {clean_snippet}"
                lines.append(line)
            if lines:
                embed.add_field(name="More Results", value="\n".join(lines)[:1024], inline=False)

        embed.set_footer(text="Search results provided by Wikipedia")
        await ctx.send(embed=embed)

    @commands.hybrid_command(name="encrypt", description="Encrypt or encode text.")
    @app_commands.choices(
        method=[
            app_commands.Choice(name="base64", value="base64"),
            app_commands.Choice(name="morse", value="morse"),
            app_commands.Choice(name="secret-key", value="secret-key"),
        ]
    )
    @app_commands.describe(
        method="base64, morse, or secret-key",
        text="The text to encrypt or encode.",
        key="Required when method is secret-key.",
    )
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def encrypt(
        self,
        ctx: commands.Context,
        method: str,
        key: str | None = None,
        *,
        text: str,
    ) -> None:
        method = method.value if isinstance(method, app_commands.Choice) else method
        try:
            result = _encrypt_text(method, text, key)
        except Exception as exc:
            await self._send_text_tool_response(ctx, content=str(exc))
            return

        if len(result) > MAX_TEXT_OUTPUT:
            await self._send_text_tool_response(ctx, content="The encrypted output is too long to send.")
            return

        embed = discord.Embed(title="Encrypted Text", color=discord.Color.onyx_embed())
        embed.add_field(name="Method", value=f"`{_normalize_crypto_method(method)}`", inline=False)
        embed.add_field(name="Output", value=_code_block(result), inline=False)
        await self._send_text_tool_response(ctx, embed=embed)

    @commands.hybrid_command(name="decrypt", description="Decrypt or decode text.")
    @app_commands.choices(
        method=[
            app_commands.Choice(name="base64", value="base64"),
            app_commands.Choice(name="morse", value="morse"),
            app_commands.Choice(name="secret-key", value="secret-key"),
        ]
    )
    @app_commands.describe(
        method="base64, morse, or secret-key",
        text="The text to decrypt or decode.",
        key="Required when method is secret-key.",
    )
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def decrypt(
        self,
        ctx: commands.Context,
        method: str,
        key: str | None = None,
        *,
        text: str,
    ) -> None:
        method = method.value if isinstance(method, app_commands.Choice) else method
        try:
            result = _decrypt_text(method, text, key)
        except Exception:
            await self._send_text_tool_response(
                ctx,
                content="Failed to decrypt. Check the method, key, and input text.",
            )
            return

        if len(result) > MAX_TEXT_OUTPUT:
            await self._send_text_tool_response(ctx, content="The decrypted output is too long to send.")
            return

        embed = discord.Embed(title="Decrypted Text", color=discord.Color.onyx_embed())
        embed.add_field(name="Method", value=f"`{_normalize_crypto_method(method)}`", inline=False)
        embed.add_field(name="Output", value=_code_block(result), inline=False)
        await self._send_text_tool_response(ctx, embed=embed)

    @commands.hybrid_command(name="2fa", description="Generate a 2FA/TOTP code from a secret.")
    @app_commands.describe(secret="The base32 2FA secret.")
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def two_factor_code(self, ctx: commands.Context, *, secret: str) -> None:
        try:
            view = TOTPRefreshView(secret, ctx.author.id)
        except Exception:
            await ctx.send("Invalid 2FA secret.")
            return

        if ctx.interaction:
            await ctx.interaction.response.send_message(view=view, ephemeral=True)
            with contextlib.suppress(discord.HTTPException):
                view.message = await ctx.interaction.original_response()
            return

        view.message = await ctx.send(view=view)

    @commands.hybrid_command(name="sanitize-url", description="Remove tracking parameters from a URL.")
    @app_commands.describe(url="The URL to clean.")
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def sanitize_url(self, ctx: commands.Context, *, url: str) -> None:
        try:
            clean_url, removed = _sanitize_url(url)
        except Exception as exc:
            await ctx.send(str(exc))
            return

        if len(clean_url) > MAX_TEXT_OUTPUT:
            await ctx.send("The sanitized URL is too long to send.")
            return

        embed = discord.Embed(title="Sanitized URL", color=discord.Color.onyx_embed())
        embed.add_field(name="URL", value=clean_url, inline=False)
        removed_text = ", ".join(dict.fromkeys(removed)) if removed else "No tracking parameters found."
        embed.add_field(name="Removed", value=removed_text[:1024], inline=False)
        await ctx.send(embed=embed)

    @commands.hybrid_command(name="query-link", description="Create a search/query link for a service.")
    @app_commands.choices(
        engine=[
            app_commands.Choice(name="Google", value="google"),
            app_commands.Choice(name="Google Images", value="google-images"),
            app_commands.Choice(name="YouTube", value="youtube"),
            app_commands.Choice(name="X/Twitter", value="twitter"),
            app_commands.Choice(name="ChatGPT", value="chatgpt"),
            app_commands.Choice(name="Grok", value="grok"),
            app_commands.Choice(name="DuckDuckGo", value="duckduckgo"),
            app_commands.Choice(name="Bing", value="bing"),
            app_commands.Choice(name="Reddit", value="reddit"),
            app_commands.Choice(name="GitHub", value="github"),
            app_commands.Choice(name="Stack Overflow", value="stackoverflow"),
            app_commands.Choice(name="Wikipedia", value="wikipedia"),
            app_commands.Choice(name="Google Maps", value="maps"),
        ]
    )
    @app_commands.describe(
        engine="The service to build a query link for.",
        query="The search text.",
    )
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def query_link(
        self,
        ctx: commands.Context,
        engine: str,
        *,
        query: str,
    ) -> None:
        engine = engine.value if isinstance(engine, app_commands.Choice) else engine
        query = query.strip()
        if not query:
            await ctx.send("Please provide a query.")
            return

        template = QUERY_LINKS.get(engine)
        if template is None:
            await ctx.send("Unknown query link engine.")
            return

        url = template.format(query=quote_plus(query))
        embed = discord.Embed(title="Query Link", color=discord.Color.onyx_embed())
        embed.add_field(name="Engine", value=f"`{engine}`", inline=False)
        embed.add_field(name="URL", value=url, inline=False)
        await ctx.send(embed=embed)

    @commands.hybrid_command(name="checkusers", description="Check mentioned users for young accounts.")
    @app_commands.describe(
        users="Mention users or paste user IDs separated by spaces.",
        days="Flag accounts younger than this many days. Default: 90.",
        no_avatar="Also include users with no custom avatar.",
        deco="Also include users with an avatar decoration.",
    )
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @commands.cooldown(1, 10, commands.BucketType.user)
    async def checkusers(
        self,
        ctx: commands.Context,
        users: str,
        days: int = 90,
        no_avatar: bool = False,
        deco: bool = False,
    ) -> None:
        if days < 1 or days > 3650:
            await ctx.send("Days must be between 1 and 3650.")
            return

        user_ids = _extract_user_ids(users)
        if not user_ids:
            await ctx.send("Please mention users or paste user IDs to check.")
            return
        if len(user_ids) > 50:
            await ctx.send("Please check 50 users or fewer at once.")
            return

        await ctx.defer(ephemeral=bool(ctx.interaction))

        now = discord.utils.utcnow()
        resolved_users: dict[int, discord.User | None] = {}
        missing_user_ids: list[int] = []
        for user_id in user_ids:
            user = self.bot.get_user(user_id)
            if user is None:
                missing_user_ids.append(user_id)
            else:
                resolved_users[user_id] = user

        fetch_semaphore = asyncio.Semaphore(5)

        async def fetch_user(user_id: int) -> discord.User | None:
            async with fetch_semaphore:
                try:
                    return await fetch_user_cached(self.bot, user_id)
                except discord.HTTPException:
                    return None

        fetched_users = await asyncio.gather(*(fetch_user(user_id) for user_id in missing_user_ids))
        resolved_users.update(zip(missing_user_ids, fetched_users, strict=True))

        failed_ids = [user_id for user_id, user in resolved_users.items() if user is None]
        matched_entries: list[str] = []
        for user_id in user_ids:
            user = resolved_users[user_id]
            if user is None:
                continue

            account_age_days = (now - user.created_at).days
            has_no_avatar = user.avatar is None
            has_deco = _has_avatar_decoration(user)
            is_young = account_age_days < days
            if not is_young and not (no_avatar and has_no_avatar) and not (deco and has_deco):
                continue

            created_ts = int(user.created_at.timestamp())
            reasons = []
            if is_young:
                reasons.append(f"<{days}d age ({account_age_days}d)")
            if no_avatar and has_no_avatar:
                reasons.append("no avatar")
            if deco and has_deco:
                reasons.append("avatar decoration")

            reason_str = ", ".join(f"`{r}`" for r in reasons)
            escaped_name = discord.utils.escape_markdown(user.name)
            matched_entries.append(
                f"**{escaped_name}** ({user.mention}) • `{user.id}`\n"
                f"-# ⏰ Created <t:{created_ts}:R> (<t:{created_ts}:d>) • 🚩 Flags: {reason_str}"
            )

        filter_tags = [f"<{days}d age"]
        if no_avatar:
            filter_tags.append("No avatar")
        if deco:
            filter_tags.append("Avatar decoration")
        filters_display = " • ".join(f"`{f}`" for f in filter_tags)

        header = (
            f"> **Filters:** {filters_display}\n"
            f"> **Results:** Checked **{len(user_ids)}** total • **{len(matched_entries)}** flagged"
        )
        if failed_ids:
            header += f" • **{len(failed_ids)}** unreachable"

        items_per_page = 8
        user_word = "user" if len(user_ids) == 1 else "users"

        def build_page(page_entries: list[str], page_index: int, total_pages: int) -> discord.Embed:
            if page_entries:
                description = [header, "", "\n\n".join(page_entries)]
            else:
                description = [
                    header,
                    "",
                    "✅ **No flagged accounts found.**",
                    "All checked users passed the specified criteria.",
                ]

            if failed_ids and page_index == 0:
                unreachable = ", ".join(f"`{uid}`" for uid in failed_ids[:10])
                if len(failed_ids) > 10:
                    unreachable += f" (+{len(failed_ids) - 10} more)"
                description.extend(["", f"⚠️ **Could not fetch {len(failed_ids)} user(s):** {unreachable}"])

            embed = discord.Embed(
                title=f"{Emoji.SECURITY.value} Checked Users",
                description="\n".join(description),
                color=discord.Color.onyx_embed(),
            )
            if total_pages > 1:
                footer = f"Page {page_index + 1}/{total_pages} • {len(matched_entries)} flagged • Amenity"
            else:
                footer = f"Checked {len(user_ids)} {user_word} • Amenity"
            embed.set_footer(text=footer)
            return embed

        if matched_entries:
            total_pages = (len(matched_entries) + items_per_page - 1) // items_per_page
            embeds = [
                build_page(matched_entries[start : start + items_per_page], page_index, total_pages)
                for page_index, start in enumerate(range(0, len(matched_entries), items_per_page))
            ]
        else:
            embeds = [build_page([], 0, 1)]

        view = EmbedPaginator(embeds, author_id=ctx.author.id) if len(embeds) > 1 else None
        if ctx.interaction and view is not None:
            message = await ctx.send(view=view, ephemeral=True)
            view.message = message
            return
        if ctx.interaction:
            await ctx.send(embed=embeds[0], ephemeral=True)
            return
        if view is not None:
            message = await ctx.send(view=view)
            view.message = message
            return
        await ctx.send(embed=embeds[0])

    @commands.hybrid_command(name="replace", description="Replace text inside a message.")
    @app_commands.describe(
        from_="The text to replace.",
        to="The replacement text.",
        text="The full text to edit.",
    )
    @app_commands.rename(from_="from")
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def replace_text(
        self,
        ctx: commands.Context,
        from_: str,
        to: str,
        *,
        text: str,
    ) -> None:
        if not from_:
            await ctx.send("The text to replace cannot be empty.")
            return

        result = text.replace(from_, to)
        if len(result) > MAX_TEXT_OUTPUT:
            await ctx.send("The replaced text is too long to send.")
            return

        embed = discord.Embed(title="Replaced Text", color=discord.Color.onyx_embed())
        embed.add_field(name="Output", value=_code_block(result), inline=False)
        await ctx.send(embed=embed)

    @commands.hybrid_command(name="figlet", description="Render text as figlet ASCII art.")
    @app_commands.describe(text="The text to render. Prefix with font=small or [slant] to change style.")
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def figlettext(self, ctx: commands.Context, *, text: str) -> None:
        font, text = _parse_figlet_input(text)
        if not text:
            await ctx.send("Text cannot be empty.")
            return
        if len(text) > MAX_FIGLET_TEXT:
            await ctx.send(f"Text must be {MAX_FIGLET_TEXT} characters or less.")
            return
        if any(ord(character) < 32 or ord(character) > 126 for character in text):
            await ctx.send("Figlet only supports basic ASCII text.")
            return

        if pyfiglet is None:
            await ctx.send("Figlet is not available on this system.")
            return

        await ctx.defer()
        try:
            result = await run_cpu(
                pyfiglet.figlet_format,
                text,
                font=font,
                width=FIGLET_WIDTH,
            )
            result = result.rstrip()
        except TimeoutError:
            await ctx.send("Figlet is busy right now. Please try again shortly.")
            return
        except pyfiglet.FontNotFound:
            await ctx.send("That figlet font is not available.")
            return

        if not result:
            await ctx.send("No figlet output generated.")
            return
        if len(result) > MAX_TEXT_OUTPUT:
            await ctx.send("The figlet output is too large to send. Try shorter text or the Small font.")
            return

        embed = discord.Embed(
            title=f"Figlet - {font.title()}",
            description=_code_block(result, limit=MAX_TEXT_OUTPUT),
            color=discord.Color.onyx_embed(),
        )
        await ctx.send(embed=embed)

    @commands.hybrid_command(name="thumbnail", description="Fetch the youtube video thumnail.")
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(link="The YouTube video URL to fetch the thumbnail from.")
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def thumbnail(self, ctx: commands.Context, link: str) -> None:
        """
        Fetch the youtube video thumnail.
        """
        if len(link) > 100:
            await ctx.reply(
                embed=discord.Embed(
                    description="Link too long.",
                    color=discord.Color.red(),
                ),
                delete_after=5,
                ephemeral=True,
            )
            return
        try:
            pattern = r"(?:youtu\.be/|youtube\.com/(?:watch\?v=|embed/))([\w-]{11})"
            match = re.search(pattern, link)
            if not match:
                raise ValueError("Invalid YouTube URL.")
            vid_id = match.group(1)
            thumb_url = f"https://img.youtube.com/vi/{vid_id}/maxresdefault.jpg"
            embed = discord.Embed(description=f"## [YouTube Thumbnail]({link})", color=discord.Color.red())
            embed.set_image(url=thumb_url)
            await ctx.reply(embed=embed, mention_author=False)
        except Exception:
            embed = discord.Embed(description=" ❕ Error Fetching Thumbnail", color=discord.Color.red())
            await ctx.reply(embed=embed, mention_author=False, delete_after=5, ephemeral=True)

    @commands.hybrid_command(
        name="instagram",
        description="Watch an Instagram reel without leaving Discord.",
        aliases=["ig"],
    )
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(link="The Instagram reel URL to embed.")
    async def igv(self, ctx: commands.Context, link: str) -> None:
        """
        Embed an Instagram reel or post.
        """
        pattern = r"(?:https?://)?(?:www\.)?instagram\.com/(?:reel|p)/([a-zA-Z0-9_-]+)/?"
        match = re.search(pattern, link)
        if not match:
            await ctx.reply("Invalid Instagram URL.", mention_author=False, delete_after=5, ephemeral=True)
            return

        clean_link = _remove_instagram_tracking(link)
        newlink = clean_link.replace("instagram.com", "kkclip.com")
        await ctx.reply(f"[Video]({newlink})", mention_author=False)

    @commands.hybrid_command(
        name="twitter",
        description="Watch an X.com post without leaving Discord.",
        aliases=["tweet"],
    )
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(link="The tweet URL to embed.")
    async def twitter(self, ctx: commands.Context, link: str) -> None:
        """
        Embed an X.com post.
        """
        pattern = r"(?:https?://)?(?:www\.)?x\.com/([a-zA-Z0-9_-]+)/status/(\d+)/?"
        match = re.search(pattern, link)
        if not match:
            await ctx.reply("Invalid X.com URL.", mention_author=False, delete_after=5, ephemeral=True)
            return

        newlink = link.replace("x.com", "fixupx.com")
        await ctx.reply(f"[Post]({newlink})", mention_author=False)

    @commands.hybrid_command(name="tiktok", description="Watch a TikTok video without leaving Discord.", aliases=["tt"])
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(link="The TikTok video URL to embed.")
    async def tiktok(self, ctx: commands.Context, link: str) -> None:
        """
        Embed a TikTok video.
        """
        pattern = r"(?:https?://)?(?:www\.)?tiktok\.com/@([a-zA-Z0-9_-]+)/video/(\d+)/?"
        match = re.search(pattern, link)
        if not match:
            await ctx.reply("Invalid TikTok URL.", mention_author=False, delete_after=5, ephemeral=True)
            return

        newlink = link.replace("tiktok.com", "tnktok.com")
        await ctx.reply(f"[Video]({newlink})", mention_author=False)

    @staticmethod
    def _is_valid_short_url(value: str | None) -> bool:
        if not value or any(ch.isspace() for ch in value):
            return False
        parsed = urlsplit(value)
        return parsed.scheme in {"http", "https"} and bool(parsed.netloc)

    async def _shorten_url(self, url: str) -> str | None:
        api_url = f"https://tinyurl.com/api-create.php?url={quote(url, safe='')}"
        async with self.aiohttp.get(api_url) as resp:
            if resp.status != 200:
                return None
            raw = await read_limited(resp, MAX_TINYURL_RESPONSE_BYTES)
            if raw is None:
                return None
            short_url = raw.decode("utf-8", errors="replace").strip()
            return short_url if self._is_valid_short_url(short_url) else None

    async def _shorten_url_cached(self, url: str) -> str | None:
        cache_key = f"tinyurl:{hashlib.sha256(url.encode('utf-8')).hexdigest()}"
        return await cache.get_or_set_async(
            cache_key,
            lambda: self._shorten_url(url),
            ttl=TINYURL_CACHE_TTL,
            cache_if=self._is_valid_short_url,
        )

    @commands.hybrid_command(name="tinyurl", description="Shorten a URL using TinyURL")
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @commands.cooldown(1, 15, commands.BucketType.user)
    @commands.max_concurrency(20, commands.BucketType.default, wait=True)
    async def shorten(self, ctx: commands.Context, url: str) -> None:
        """
        Shorten a URL using TinyURL
        """
        await ctx.defer()
        if len(url) > 150:
            await ctx.reply(
                embed=discord.Embed(
                    description="URL too long. Please limit to 150 characters.",
                    color=discord.Color.red(),
                ),
                delete_after=5,
                ephemeral=True,
            )
            return
        url = url.lower()
        try:
            short_url = await self._shorten_url_cached(url)
            if short_url is None:
                await ctx.reply(
                    "Failed to shorten the URL.",
                    ephemeral=True,
                    delete_after=5,
                )
                return
            embed = discord.Embed(title="Shortened URL", description=f"{short_url}", color=discord.Color.blue())
            embed.add_field(name="Original", value=url.lower(), inline=False)
            await ctx.reply(embed=embed, mention_author=False)
        except Exception as e:
            await ctx.reply("An error occurred.", ephemeral=True, delete_after=5)
            log_exception(e)

    @commands.hybrid_command(name="math", description="Perform a math calculation.")
    @commands.cooldown(1, 5, commands.BucketType.user)
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @commands.max_concurrency(10, commands.BucketType.default, wait=True)
    @app_commands.describe(expression="The mathematical expression to evaluate.")
    async def math(self, ctx: commands.Context, *, expression: str) -> None:
        """Performs a mathematical calculation."""
        # A very basic and somewhat unsafe way to do math.
        # For a production bot, consider using a library like 'numexpr'
        try:
            # We will use a whitelist of allowed characters for security
            allowed_chars = "0123456789+-*/(). "
            if not all(char in allowed_chars for char in expression):
                await ctx.send("Invalid characters in expression.")
                return

            await ctx.defer()
            result = await run_cpu(simple_eval, expression)
            embed = discord.Embed(title="Math Calculation", color=discord.Color.purple())
            embed.add_field(name="Expression", value=_code_block(expression), inline=False)
            embed.add_field(name="Result", value=_code_block(str(result)), inline=False)
            await ctx.send(embed=embed)
        except Exception:
            await ctx.send("An error occurred")

    @commands.hybrid_command(name="binary", description="Convert text to binary or binary to text.")
    @app_commands.describe(message="The text or binary to convert.")
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def binary(self, ctx: commands.Context, *, message: str) -> None:
        """
        Converts text to binary or binary to text.
        The command automatically detects the input type.
        """
        # Check if the input is binary or text
        if all(c in "01 " for c in message):
            # Binary to Text
            binary_values = message.split()
            ascii_string = ""
            for binary_value in binary_values:
                an_integer = int(binary_value, 2)
                ascii_character = chr(an_integer)
                ascii_string += ascii_character

            if len(ascii_string) > 2000:
                await ctx.send("The output is too long to be sent in a message.")
                return

            embed = discord.Embed(title="Binary to Text Conversion", color=0xADD8E6)
            embed.add_field(name=" Input (Binary)", value=_code_block(message), inline=False)
            embed.add_field(name=" Output (Text)", value=_code_block(ascii_string), inline=False)
            await ctx.send(embed=embed)

        else:
            binary_result = " ".join(format(ord(char), "08b") for char in message)

            if len(binary_result) > 2000:
                await ctx.send("The output is too long to be sent in a message.")
                return

            embed = discord.Embed(title="Text to Binary Conversion", color=discord.Color.blue())
            embed.add_field(
                name="Input (Text)",
                value=_code_block(message),
                inline=False,
            )
            embed.add_field(
                name="Output (Binary)",
                value=_code_block(binary_result),
                inline=False,
            )
            await ctx.send(embed=embed)

    async def translate_to_english(
        self,
        interaction: discord.Interaction,
        message: discord.Message,
    ) -> None:
        text = message.content.strip()
        if not text:
            await interaction.response.send_message(
                "This message has no text to translate.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            async with self._translate_semaphore:
                embed = await self._translation_embed(text, "en", "English")
        except Exception as exc:
            log_exception(exc)
            await interaction.followup.send("An error occurred during translation.", ephemeral=True)
            return
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def _translate_cached(self, text: str, dest_code: str) -> tuple[str, str]:
        text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        cache_key = f"translate:{dest_code}:{text_hash}"

        async def fetch() -> tuple[str, str]:
            translator = await self._get_translator()
            translated = await translator.translate(text, dest=dest_code)
            return translated.src, translated.text

        return await cache.get_or_set_async(
            cache_key,
            fetch,
            ttl=TRANSLATE_CACHE_TTL,
            cache_if=lambda result: bool(result[1] and result[1].strip()),
        )

    async def _translation_embed(self, text: str, code: str, language: str) -> discord.Embed:
        src_code, translated_text = await self._translate_cached(text, code)
        source = LANGUAGES.get(src_code, "Unknown")
        embed = discord.Embed(title=f"Translation to {language.title()}", color=discord.Color.gold())
        embed.add_field(name=f"Original ({source.title()})", value=_code_block(text), inline=False)
        embed.add_field(name=f"Translated ({language.title()})", value=_code_block(translated_text), inline=False)
        return embed

    @commands.hybrid_command(name="translate", description="Translate text to a target language.")
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(
        to="Target language (name or code, e.g., Spanish or es). Defaults to English.",
        text="The text to translate.",
    )
    @commands.cooldown(1, 5, commands.BucketType.user)
    @commands.max_concurrency(50, commands.BucketType.default, wait=True)
    async def translate(self, ctx: commands.Context, to: str = None, *, text: str) -> None:
        """Translates the given text to the requested language."""
        text = text.strip()
        if not text:
            await ctx.send("Please provide text to translate.")
            return
        await ctx.defer()
        target = to or "en"
        resolved = _resolve_language(target)
        if resolved is None:
            await ctx.send(f"Unknown language `{target}`. Use a language name or code (e.g., `Spanish` or `es`).")
            return
        dest_code, dest_name = resolved
        try:
            embed = await self._translation_embed(text, dest_code, dest_name)
        except Exception as exc:
            log_exception(exc)
            await ctx.send("An error occurred during translation.")
            return
        await ctx.send(embed=embed)

    @commands.hybrid_command(name="enlarge", description="Enlarge a custom emoji.")
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(emoji="The custom emoji you want to enlarge.")
    async def enlarge(self, ctx: commands.Context, emoji: discord.PartialEmoji) -> None:
        """Enlarge a custom emoji to download it or see it in high resolution."""

        # Native Unicode emojis (like 😂) don't have an ID or a Discord CDN URL
        if emoji.id is None:
            await ctx.send(
                "⚠ Native Unicode emojis cannot be enlarged. Please provide a custom server emoji.",
                ephemeral=True,
            )
            return

        # Use the native .url attribute provided by discord.py (handles gif/png automatically)
        # size=1024 fetches the highest quality image available
        url = emoji.url

        embed = discord.Embed(
            description=f"Enlarged Emoji: [{emoji.name}]({url})",
            color=discord.Color.magenta(),
            timestamp=datetime.now(),  # Used timezone-aware datetime to prevent discord.py deprecation warnings
        )
        embed.set_image(url=url)
        embed.set_footer(text=f"Emoji ID: {emoji.id}")

        await ctx.send(embed=embed)


async def setup(bot: Amenity) -> None:
    await bot.add_cog(Tools(bot))
