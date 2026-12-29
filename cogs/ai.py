from __future__ import annotations

import asyncio
import json
import os
import re
from contextlib import suppress
from dataclasses import dataclass
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from api.http import close_http_session, create_http_session, read_limited
from api.log import log_exception
from api.paginator import EmbedPaginator
from core.checks import PremiumRequired, has_premium, premium_required

if TYPE_CHECKING:
    from collections.abc import Callable

    from core.amenity import Amenity

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=45)
SYSTEM_PROMPT_PATH = Path(__file__).resolve().parents[1] / ".github" / "ai" / "system.md"
PAGE_CHARS = 3000
PROMPT_PREVIEW_CHARS = 400
SUMMARY_MODEL_KEY = "groq/openai/gpt-oss-120b"
POLLINATIONS_IMAGE_MODEL = "flux"
MENU_COOLDOWN_RATE = 1
MENU_COOLDOWN_SECONDS = 15.0
MESSAGE_ACTION_MAX_CONCURRENCY = 5
MAX_AI_PROMPT_CHARS = 4000
MAX_GRAMMAR_TEXT_CHARS = 4000
MAX_IMAGE_PROMPT_CHARS = 1000
MAX_MESSAGE_TEXT_CHARS = 8000
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_ERROR_BODY_BYTES = 64 * 1024
MAX_TEXT_RESPONSE_BYTES = 256 * 1024
MAX_ERROR_MESSAGE_CHARS = 300
EXPECTED_UPSTREAM_HTTP_STATUSES = frozenset({400, 413, 429, 500, 502, 503, 504})
AUTH_ERROR_HTTP_STATUSES = frozenset({401, 403})


@dataclass(frozen=True, slots=True)
class AIModel:
    key: str
    provider: str
    label: str
    model_id: str
    env_var: str | None


class AIUserError(Exception):
    """Expected AI provider error that should be shown without exception logging."""


class _ErrorTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        if tag in ("script", "style"):
            self._skip_depth += 1
        elif self._skip_depth == 0:
            self._parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1
            if self._skip_depth == 0:
                self._parts.append(" ")
        elif self._skip_depth == 0:
            self._parts.append(" ")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        if tag not in ("script", "style") and self._skip_depth == 0:
            self._parts.append(" ")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def get_text(self) -> str:
        return "".join(self._parts)


AI_MODELS: dict[str, AIModel] = {
    "google/gemini-2.5-flash": AIModel(
        key="google/gemini-2.5-flash",
        provider="Google",
        label="Gemini 2.5 Flash",
        model_id="gemini-2.5-flash",
        env_var="GOOGLE",
    ),
    "groq/openai/gpt-oss-120b": AIModel(
        key="groq/openai/gpt-oss-120b",
        provider="Groq",
        label="GPT OSS 120B",
        model_id="openai/gpt-oss-120b",
        env_var="GROQ",
    ),
    "nvidia/nemotron-3-ultra-550b-a55b:free": AIModel(
        key="nvidia/nemotron-3-ultra-550b-a55b:free",
        provider="OpenRouter",
        label="NVIDIA: Nemotron 3 Ultra",
        model_id="nvidia/nemotron-3-ultra-550b-a55b:free",
        env_var="OPENROUTER",
    ),
}

MODEL_CHOICES: list[tuple[str, str]] = [(model.key, f"{model.provider}: {model.label}") for model in AI_MODELS.values()]


class AI(commands.Cog):
    display_name = "AI"
    group_name = "AI"

    def __init__(self, bot: Amenity) -> None:
        self.bot = bot
        self.aiohttp = create_http_session(timeout=REQUEST_TIMEOUT)
        self.system_prompt = self._load_system_prompt()
        self._message_action_semaphore = asyncio.Semaphore(MESSAGE_ACTION_MAX_CONCURRENCY)
        self.summarize_menu = app_commands.ContextMenu(
            name="Sumarize it by GPT-OSS-120b",
            callback=self.summarize_message,
            type=discord.AppCommandType.message,
            allowed_installs=app_commands.AppInstallationType(guild=False, user=True),
            allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True),
        )
        self.professional_menu = app_commands.ContextMenu(
            name="Make it professional by AI",
            callback=self.make_message_professional,
            type=discord.AppCommandType.message,
            allowed_installs=app_commands.AppInstallationType(guild=False, user=True),
            allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True),
        )
        for menu in (
            self.summarize_menu,
            self.professional_menu,
        ):
            menu.add_check(self._premium_interaction_check)
            app_commands.checks.cooldown(MENU_COOLDOWN_RATE, MENU_COOLDOWN_SECONDS)(menu)
        self.bot.tree.add_command(self.summarize_menu)
        self.bot.tree.add_command(self.professional_menu)

    async def cog_unload(self) -> None:
        await close_http_session(self.aiohttp)
        for menu in (
            self.summarize_menu,
            self.professional_menu,
        ):
            self.bot.tree.remove_command(
                menu.name,
                type=menu.type,
            )

    def _get_token(self, env_var: str | None) -> str | None:
        if not env_var:
            return None

        token = os.getenv(env_var)
        if token:
            return token.strip() or None

        aliases = {
            "GOOGLE": ("GEMINI", "GOOGLE_API_KEY"),
            "GROQ": ("GROQ_API_KEY",),
            "OPENROUTER": ("OPENROUTER_API_KEY",),
        }
        for alias in aliases.get(env_var, ()):
            value = os.getenv(alias)
            if value:
                return value.strip() or None
        return None

    def _load_system_prompt(self) -> str:
        try:
            prompt = SYSTEM_PROMPT_PATH.read_text(encoding="utf-8").strip()
        except OSError as exc:
            log_exception(exc)
            return ""
        return prompt

    def _sanitize_error_message(self, message: str | None) -> str:
        if not message:
            return ""
        extractor = _ErrorTextExtractor()
        extractor.feed(message)
        extractor.close()
        cleaned = extractor.get_text()
        cleaned = re.sub(r"(?i)(key=)[^&\s\"']+", r"\1[REDACTED]", cleaned)
        cleaned = re.sub(r"(?i)(bearer\s+)\S+", r"\1[redacted]", cleaned)
        cleaned = " ".join(cleaned.split())
        cleaned = discord.utils.escape_mentions(cleaned)
        if len(cleaned) > MAX_ERROR_MESSAGE_CHARS:
            return f"{cleaned[: MAX_ERROR_MESSAGE_CHARS - 3].rstrip()}..."
        return cleaned

    def _extract_error_message(self, data: object, raw_text: str | None) -> str | None:
        if isinstance(data, dict):
            error = data.get("error")
            if isinstance(error, dict):
                message = error.get("message")
                return message if isinstance(message, str) else None
            if isinstance(error, str):
                return error
            return None
        return raw_text

    async def _read_response_data(self, resp: aiohttp.ClientResponse) -> tuple[Any | None, str | None, bool]:
        raw = await read_limited(resp, MAX_TEXT_RESPONSE_BYTES)
        if raw is None:
            return None, None, True
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            return None, None, False
        try:
            return json.loads(text), text, False
        except ValueError:
            return None, text, False

    def _normalize_provider_error(
        self,
        *,
        provider: str,
        status: int,
        message: str | None = None,
    ) -> str:
        safe_message = self._sanitize_error_message(message) or f"{provider} returned HTTP {status}."
        if status in AUTH_ERROR_HTTP_STATUSES:
            return safe_message

        text = (message or "").lower()
        usage_markers = (
            "rate limit",
            "rate-limit",
            "rate limited",
            "quota",
            "usage limit",
            "maximum usage",
            "too many requests",
            "temporarily rate-limited",
            "resource exhausted",
        )
        if status == 429 or any(marker in text for marker in usage_markers):
            raise AIUserError("maximum usage reached")
        if status in EXPECTED_UPSTREAM_HTTP_STATUSES:
            raise AIUserError(safe_message)
        return safe_message

    async def _generate_with_google(
        self,
        model: AIModel,
        prompt: str,
        *,
        system_prompt: str | None = None,
    ) -> str:
        token = self._get_token(model.env_var)
        if not token:
            raise RuntimeError("Missing Google API key.")

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model.model_id}:generateContent?key={token}"
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.7,
                "maxOutputTokens": 700,
            },
        }
        if system_prompt:
            payload["systemInstruction"] = {
                "parts": [{"text": system_prompt}],
            }
        async with self.aiohttp.post(url, json=payload) as resp:
            data, raw_text, too_large = await self._read_response_data(resp)
            if resp.status != 200:
                message = self._extract_error_message(data, raw_text)
                raise RuntimeError(
                    self._normalize_provider_error(
                        provider="Google",
                        status=resp.status,
                        message=message,
                    )
                )

        if too_large:
            raise AIUserError("Google returned a response that was too large.")
        if data is None:
            if raw_text:
                raise AIUserError("Google returned an invalid response.")
            raise AIUserError("Google returned an empty response.")

        candidates = data.get("candidates") if isinstance(data, dict) else None
        if not candidates:
            raise AIUserError("Google returned no candidates.")

        parts = candidates[0].get("content", {}).get("parts", [])
        text_parts = [part.get("text", "").strip() for part in parts if isinstance(part, dict) and part.get("text")]
        text = "\n".join(part for part in text_parts if part)
        if not text:
            raise AIUserError("Google returned an empty response.")
        return text

    async def _generate_openai_compatible(
        self,
        *,
        url: str,
        model: AIModel,
        prompt: str,
        token: str | None = None,
        extra_headers: dict[str, str] | None = None,
        system_prompt: str | None = None,
    ) -> str:
        headers = {
            "Content-Type": "application/json",
            "Accept-Encoding": "gzip, deflate",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if extra_headers:
            headers.update(extra_headers)

        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        payload = {
            "model": model.model_id,
            "messages": messages,
            "temperature": 0.7,
            "max_tokens": 700,
        }
        async with self.aiohttp.post(url, json=payload, headers=headers) as resp:
            data, raw_text, too_large = await self._read_response_data(resp)
            if resp.status != 200:
                message = self._extract_error_message(data, raw_text)
                raise RuntimeError(
                    self._normalize_provider_error(
                        provider=model.provider,
                        status=resp.status,
                        message=message,
                    )
                )

        if too_large:
            raise AIUserError(f"{model.provider} returned a response that was too large.")
        if data is None:
            if raw_text:
                raise AIUserError(f"{model.provider} returned an invalid response.")
            raise AIUserError(f"{model.provider} returned an empty response.")

        choices = data.get("choices") if isinstance(data, dict) else None
        if not choices:
            raise AIUserError(f"{model.provider} returned no choices.")

        message = choices[0].get("message", {}) if isinstance(choices[0], dict) else {}
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()

        if isinstance(content, list):
            text_parts = []
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text" and item.get("text"):
                    text_parts.append(str(item["text"]).strip())
            text = "\n".join(part for part in text_parts if part)
            if text:
                return text

        raise AIUserError(f"{model.provider} returned an empty response.")

    async def _generate(
        self,
        model: AIModel,
        prompt: str,
        *,
        system_prompt: str | None = None,
    ) -> str:
        if model.provider == "Google":
            return await self._generate_with_google(model, prompt, system_prompt=system_prompt)
        if model.provider == "Groq":
            token = self._get_token(model.env_var)
            if not token:
                raise RuntimeError("Missing Groq API key.")
            return await self._generate_openai_compatible(
                url="https://api.groq.com/openai/v1/chat/completions",
                model=model,
                prompt=prompt,
                token=token,
                system_prompt=system_prompt,
            )
        if model.provider == "Pollinations":
            return await self._generate_openai_compatible(
                url="https://text.pollinations.ai/openai/chat/completions",
                model=model,
                prompt=prompt,
                system_prompt=system_prompt,
            )
        if model.provider == "OpenRouter":
            token = self._get_token(model.env_var)
            if not token:
                raise RuntimeError("Missing OpenRouter API key.")
            return await self._generate_openai_compatible(
                url="https://openrouter.ai/api/v1/chat/completions",
                model=model,
                prompt=prompt,
                token=token,
                extra_headers={
                    "HTTP-Referer": "https://github.com/azyfx/amenity",
                    "X-Title": "Amenity",
                },
                system_prompt=system_prompt,
            )
        raise RuntimeError(f"Unsupported provider: {model.provider}")

    def _split_text(self, text: str, *, max_chars: int = PAGE_CHARS) -> list[str]:
        if len(text) <= max_chars:
            return [text]

        pages: list[str] = []
        current = ""
        paragraphs = text.split("\n")

        for paragraph in paragraphs:
            chunk = paragraph if paragraph else "\u200b"
            if len(chunk) > max_chars:
                if current:
                    pages.append(current)
                    current = ""
                start = 0
                while start < len(chunk):
                    pages.append(chunk[start : start + max_chars])
                    start += max_chars
                continue

            candidate = chunk if not current else f"{current}\n{chunk}"
            if len(candidate) > max_chars:
                pages.append(current)
                current = chunk
            else:
                current = candidate

        if current:
            pages.append(current)

        return pages

    def _build_paginated_embeds(
        self,
        *,
        prompt: str,
        model: AIModel,
        response: str,
        author: discord.abc.User,
        title: str = "AI Response",
        prompt_label: str = "Prompt",
    ) -> list[discord.Embed]:
        pages = self._split_text(response)
        total_pages = len(pages)
        embeds: list[discord.Embed] = []

        for index, page in enumerate(pages, start=1):
            embed = discord.Embed(
                title=title,
                description=page,
                color=discord.Color.blurple(),
            )
            extra = (
                f"-# {model.provider}: {model.label}\n"
                f"-# Prompt: {discord.utils.escape_markdown(prompt[:PROMPT_PREVIEW_CHARS])}"
            )
            embed.add_field(name="Extra", value=extra or "\u200b", inline=False)
            embed.set_footer(
                text=f"Requested by {author} • Page {index}/{total_pages}",
                icon_url=author.display_avatar.url,
            )
            embeds.append(embed)

        return embeds

    async def _send_paginated_response(
        self,
        *,
        destination: commands.Context | discord.Interaction,
        pages: list[discord.Embed],
        author_id: int,
        ephemeral: bool = False,
    ) -> None:
        if len(pages) == 1:
            if isinstance(destination, commands.Context):
                await destination.send(embed=pages[0])
            elif destination.response.is_done():
                await destination.followup.send(embed=pages[0], ephemeral=ephemeral)
            else:
                await destination.response.send_message(embed=pages[0], ephemeral=ephemeral)
            return

        view = EmbedPaginator(pages, author_id=author_id)
        if isinstance(destination, commands.Context):
            view.message = await destination.send(view=view)
        elif destination.response.is_done():
            view.message = await destination.followup.send(view=view, ephemeral=ephemeral)
        else:
            await destination.response.send_message(view=view, ephemeral=ephemeral)
            with suppress(discord.HTTPException):
                view.message = await destination.original_response()

    def _build_summary_prompt(self, text: str) -> str:
        return (
            "Summarize the following Discord message clearly and briefly. "
            "Keep the key intent, details, and tone. If the message is already short, just restate it more clearly.\n\n"
            f"Message:\n{text}"
        )

    def _build_professional_prompt(self, text: str) -> str:
        return (
            "Rewrite the following Discord message to sound professional, clear, and polished. "
            "Keep the original meaning and important details. Do not add extra information.\n\n"
            f"Message:\n{text}"
        )

    def _build_grammar_prompt(self, text: str) -> str:
        return (
            "Fix the grammar, spelling, punctuation, and clarity of the following Discord message. "
            "Keep the meaning and tone as close as possible. Return only the corrected version.\n\n"
            f"Message:\n{text}"
        )

    def _extract_message_text(self, message: discord.Message) -> str:
        parts: list[str] = []
        total_len = 0

        def add_part(value: str | None) -> None:
            nonlocal total_len
            if not value:
                return
            stripped = value.strip()
            if not stripped:
                return
            separator = 1 if parts else 0
            total_len += separator + len(stripped)
            if total_len > MAX_MESSAGE_TEXT_CHARS:
                raise AIUserError(f"That message is too long to process (limit: {MAX_MESSAGE_TEXT_CHARS} characters).")
            parts.append(stripped)

        add_part(message.content)

        for embed in message.embeds:
            add_part(embed.title)
            add_part(embed.description)
            for field in embed.fields:
                add_part(field.name)
                add_part(field.value)

        return "\n".join(parts)

    async def _generate_pollinations_image(self, prompt: str) -> bytes:
        if len(prompt) > MAX_IMAGE_PROMPT_CHARS:
            raise AIUserError(f"Image prompt is too long ({len(prompt)}/{MAX_IMAGE_PROMPT_CHARS} characters).")

        encoded_prompt = quote(prompt, safe="")
        url = (
            f"https://image.pollinations.ai/prompt/{encoded_prompt}"
            f"?model={POLLINATIONS_IMAGE_MODEL}&width=1024&height=1024&nologo=true"
        )
        async with self.aiohttp.get(url, headers={"User-Agent": "AmenityBot/1.0"}) as resp:
            if resp.status != 200:
                error_bytes = await read_limited(resp, MAX_ERROR_BODY_BYTES)
                error_text = error_bytes.decode("utf-8", errors="replace") if error_bytes is not None else None
                raise RuntimeError(
                    self._normalize_provider_error(
                        provider="Pollinations",
                        status=resp.status,
                        message=error_text,
                    )
                )
            content_type = (getattr(resp, "content_type", "") or "").strip().lower()
            if content_type and not content_type.startswith("image/"):
                raise AIUserError("Pollinations returned a non-image response.")
            image_bytes = await read_limited(resp, MAX_IMAGE_BYTES)
            if image_bytes is None:
                raise AIUserError("Pollinations returned an image that exceeds the size limit.")
            if not image_bytes:
                raise AIUserError("Pollinations returned an empty image.")
            return image_bytes

    async def _run_message_action(
        self,
        interaction: discord.Interaction,
        message: discord.Message,
        *,
        prompt_builder: Callable[[str], str],
        empty_message: str,
        title: str,
    ) -> None:
        try:
            source_text = self._extract_message_text(message)
        except AIUserError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        if not source_text:
            await interaction.response.send_message(empty_message, ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        model = AI_MODELS[SUMMARY_MODEL_KEY]
        prompt = prompt_builder(source_text)

        try:
            async with self._message_action_semaphore:
                output = await self._generate(model, prompt)
        except AIUserError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        except Exception as exc:
            log_exception(exc)
            await interaction.followup.send(
                self._sanitize_error_message(str(exc)) or "An unexpected AI error occurred.",
                ephemeral=True,
            )
            return

        pages = self._build_paginated_embeds(
            prompt=source_text,
            model=model,
            response=output,
            author=interaction.user,
            title=title,
            prompt_label="Original Message",
        )
        await self._send_paginated_response(
            destination=interaction,
            pages=pages,
            author_id=interaction.user.id,
            ephemeral=True,
        )

    async def _premium_interaction_check(self, interaction: discord.Interaction) -> bool:
        if await self.bot.is_owner(interaction.user) or has_premium(interaction.user.id):
            return True
        raise PremiumRequired("This command requires premium.")

    @commands.hybrid_command(
        name="ai",
        description="Ask one AI model from Google, Groq, Pollinations, or OpenRouter.",
    )
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(
        model="Pick the model to use.",
        prompt="What you want the model to answer.",
    )
    @commands.cooldown(1, 15, commands.BucketType.user)
    @commands.max_concurrency(5, commands.BucketType.default, wait=True)
    @premium_required()
    async def ai(
        self,
        ctx: commands.Context,
        model: str,
        *,
        prompt: str,
    ) -> None:
        query = prompt.strip()
        if not query:
            await ctx.send("Please provide a prompt.")
            return
        if len(query) > MAX_AI_PROMPT_CHARS:
            await ctx.send(f"Prompt is too long ({len(query)}/{MAX_AI_PROMPT_CHARS} characters).")
            return

        selected_key = model.value if isinstance(model, app_commands.Choice) else model.strip()
        if selected_key not in AI_MODELS:
            await ctx.send("Unknown model. Choose a model from the `/ai` suggestions.")
            return

        await ctx.defer()
        selected_model = AI_MODELS[selected_key]

        try:
            response = await self._generate(
                selected_model,
                query,
                system_prompt=self.system_prompt,
            )
        except AIUserError as exc:
            await ctx.send(str(exc))
            return
        except Exception as exc:
            log_exception(exc)
            await ctx.send(self._sanitize_error_message(str(exc)) or "An unexpected AI error occurred.")
            return

        pages = self._build_paginated_embeds(
            prompt=query,
            model=selected_model,
            response=response,
            author=ctx.author,
        )
        await self._send_paginated_response(
            destination=ctx,
            pages=pages,
            author_id=ctx.author.id,
        )

    @commands.hybrid_command(
        name="image-gen",
        description="Generate an image with Pollinations image generation.",
    )
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(
        prompt="Describe the image you want to generate.",
    )
    @commands.cooldown(1, 20, commands.BucketType.user)
    @commands.max_concurrency(3, commands.BucketType.default, wait=True)
    @premium_required()
    async def image_gen(
        self,
        ctx: commands.Context,
        *,
        prompt: str,
    ) -> None:
        query = prompt.strip()
        if not query:
            await ctx.send("Please provide an image prompt.")
            return
        if len(query) > MAX_IMAGE_PROMPT_CHARS:
            await ctx.send(f"Image prompt is too long ({len(query)}/{MAX_IMAGE_PROMPT_CHARS} characters).")
            return

        await ctx.defer()

        try:
            image_bytes = await self._generate_pollinations_image(query)
        except AIUserError as exc:
            await ctx.send(str(exc))
            return
        except Exception as exc:
            log_exception(exc)
            await ctx.send(self._sanitize_error_message(str(exc)) or "An unexpected AI error occurred.")
            return

        file = discord.File(BytesIO(image_bytes), filename="pollinations-image.jpg")
        embed = discord.Embed(
            title="Image Generation",
            description=discord.utils.escape_markdown(query[:PROMPT_PREVIEW_CHARS]),
            color=discord.Color.blurple(),
        )
        embed.add_field(name="Provider", value="Pollinations", inline=True)
        embed.add_field(name="Model", value=POLLINATIONS_IMAGE_MODEL, inline=True)
        embed.set_image(url="attachment://pollinations-image.jpg")
        embed.set_footer(text=f"Requested by {ctx.author}", icon_url=ctx.author.display_avatar.url)
        await ctx.send(embed=embed, file=file)

    @commands.hybrid_command(
        name="fix-grammar",
        description="Fix grammar, spelling, punctuation, and clarity in text.",
    )
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(text="The text to fix.")
    @commands.cooldown(1, 15, commands.BucketType.user)
    @commands.max_concurrency(5, commands.BucketType.default, wait=True)
    @premium_required()
    async def fix_grammar(
        self,
        ctx: commands.Context,
        *,
        text: str,
    ) -> None:
        query = text.strip()
        if not query:
            await ctx.send("Please provide text to fix.")
            return
        if len(query) > MAX_GRAMMAR_TEXT_CHARS:
            await ctx.send(f"Text is too long ({len(query)}/{MAX_GRAMMAR_TEXT_CHARS} characters).")
            return

        await ctx.defer()
        model = AI_MODELS[SUMMARY_MODEL_KEY]

        try:
            response = await self._generate(model, self._build_grammar_prompt(query))
        except AIUserError as exc:
            await ctx.send(str(exc))
            return
        except Exception as exc:
            log_exception(exc)
            await ctx.send(self._sanitize_error_message(str(exc)) or "An unexpected AI error occurred.")
            return

        pages = self._build_paginated_embeds(
            prompt=query,
            model=model,
            response=response,
            author=ctx.author,
        )
        for page in pages:
            page.title = "Grammar Fix"
        await self._send_paginated_response(
            destination=ctx,
            pages=pages,
            author_id=ctx.author.id,
        )

    async def summarize_message(
        self,
        interaction: discord.Interaction,
        message: discord.Message,
    ) -> None:
        await self._run_message_action(
            interaction,
            message,
            prompt_builder=self._build_summary_prompt,
            empty_message="That message has no text to summarize.",
            title="Message Summary",
        )

    async def make_message_professional(
        self,
        interaction: discord.Interaction,
        message: discord.Message,
    ) -> None:
        await self._run_message_action(
            interaction,
            message,
            prompt_builder=self._build_professional_prompt,
            empty_message="That message has no text to rewrite.",
            title="Professional Rewrite",
        )

    async def fix_message_grammar(
        self,
        interaction: discord.Interaction,
        message: discord.Message,
    ) -> None:
        await self._run_message_action(
            interaction,
            message,
            prompt_builder=self._build_grammar_prompt,
            empty_message="That message has no text to fix.",
            title="Grammar Fix",
        )

    @ai.autocomplete("model")
    async def ai_model_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        del interaction
        current_lower = current.strip().lower()
        choices: list[app_commands.Choice[str]] = []
        for value, description in MODEL_CHOICES:
            if current_lower and current_lower not in f"{value} {description}".lower():
                continue
            choices.append(app_commands.Choice(name=description[:100], value=value))
            if len(choices) >= 25:
                break
        return choices


async def setup(bot: Amenity) -> None:
    await bot.add_cog(AI(bot))
