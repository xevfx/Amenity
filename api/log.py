import asyncio
import os
import traceback
import weakref
from datetime import datetime

import aiohttp
import discord
from discord import Webhook, app_commands
from discord.ext import commands

WEBHOOK_TIMEOUT = aiohttp.ClientTimeout(total=30)

_webhook_sessions: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, aiohttp.ClientSession] = (
    weakref.WeakKeyDictionary()
)

# Strong references to in-flight logging tasks.  Bare loop.create_task()
# results are only weakly referenced by the event loop, so a task that is
# still queued can be garbage-collected before it runs.
_pending_log_tasks: set[asyncio.Task[None]] = set()


def _get_webhook_session() -> aiohttp.ClientSession:
    loop = asyncio.get_running_loop()
    session = _webhook_sessions.get(loop)
    if session is None or session.closed:
        session = aiohttp.ClientSession(timeout=WEBHOOK_TIMEOUT)
        _webhook_sessions[loop] = session
    return session


async def close_webhook_sessions() -> None:
    loop = asyncio.get_running_loop()
    pending = [task for task in _pending_log_tasks if task.get_loop() is loop]
    if pending:
        _, unfinished = await asyncio.wait(pending, timeout=2)
        for task in unfinished:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    session = _webhook_sessions.pop(loop, None)
    if session is not None and not session.closed:
        await session.close()


def _truncate_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)] + "..."


async def _send_exception_webhook(exception: Exception, hook: str | None = None) -> None:
    try:
        if hook is None:
            hook = os.getenv("ERROR_HOOK")
        if not hook:
            return

        error = getattr(exception, "original", exception)
        traceback_text = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        traceback_text = _truncate_text(traceback_text, 3800)

        embed = discord.Embed(
            color=discord.Color.red(),
            timestamp=datetime.now(),
            description=f"```py\n{traceback_text}\n```" if traceback_text else None,
        )
        embed.add_field(
            name="Error",
            value=_truncate_text(f"{type(error).__name__}: {error}", 1024),
            inline=False,
        )

        webhook = Webhook.from_url(hook, session=_get_webhook_session())
        await webhook.send(embed=embed)
    except Exception:
        return


def log_exception(exception: Exception) -> None:
    if not os.getenv("ERROR_HOOK"):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(_send_exception_webhook(exception))
    _pending_log_tasks.add(task)
    task.add_done_callback(_pending_log_tasks.discard)


async def UsageWebhook(embed: discord.Embed, hook: str | None = None) -> bool:
    """
    Sends a discord.Embed object to a Discord channel via a webhook.

    Args:
        embed (discord.Embed): The embed object to send.

    Returns:
        bool: True if the log was sent successfully, False otherwise.
    """
    if not isinstance(embed, discord.Embed):
        return False

    if hook is None:
        hook = os.getenv("USAGE_HOOK")
    if not hook:
        return False

    try:
        webhook = Webhook.from_url(hook, session=_get_webhook_session())
        await webhook.send(embed=embed)
        return True

    except Exception as e:
        log_exception(e)
        return False


async def ErrorWebhook(embed: discord.Embed, hook: str | None = None) -> bool:
    """
    Sends a discord.Embed object to a Discord channel via a webhook.

    Args:
        embed (discord.Embed): The embed object to send.

    Returns:
        bool: True if the log was sent successfully, False otherwise.
    """
    if not isinstance(embed, discord.Embed):
        return False

    if hook is None:
        hook = os.getenv("ERROR_HOOK")
    if not hook:
        return False

    try:
        webhook = Webhook.from_url(hook, session=_get_webhook_session())
        await webhook.send(embed=embed)
        return True

    except Exception as e:
        log_exception(e)
        return False


async def FeedbackWebhook(
    embed: discord.Embed,
    hook: str | None = None,
    *,
    file: discord.File | None = None,
) -> bool:
    """
    Sends a user suggestion or report embed to a Discord channel via a webhook.

    Args:
        embed (discord.Embed): The embed object to send.
        hook (str | None): Webhook URL. Must be passed explicitly; this sender
            has no environment-variable default.
        file (discord.File | None): Optional attachment sent alongside the embed.

    Returns:
        bool: True if the message was sent successfully, False otherwise.
    """
    if not isinstance(embed, discord.Embed):
        return False

    if not hook:
        return False

    try:
        webhook = Webhook.from_url(hook, session=_get_webhook_session())
        # Note: an explicitly passed file=None is treated as a broken attachment
        # list by Webhook.send, so only pass the argument when there is a file.
        if file is not None:
            await webhook.send(embed=embed, file=file)
        else:
            await webhook.send(embed=embed)
        return True

    except Exception as e:
        log_exception(e)
        return False


async def log_resource_alert(
    title: str,
    description: str,
    *,
    hook: str | None = None,
) -> bool:
    """Send a resource alert to the configured error webhook."""
    embed = discord.Embed(
        title=_truncate_text(title, 256),
        description=_truncate_text(description, 4000),
        color=discord.Color.red(),
        timestamp=datetime.now(),
    )
    return await ErrorWebhook(embed, hook)


def _get_app_command_name(command: app_commands.Command | None) -> str:
    if command is None:
        return "Unknown"
    name = getattr(command, "qualified_name", None)
    return name or str(command)


async def _log_command_event(
    source: commands.Context | discord.Interaction,
    *,
    command: app_commands.Command | None = None,
    exception: Exception | None = None,
) -> None:
    """Build one webhook message for a prefix or application command."""
    hook = os.getenv("USAGE_HOOK" if exception is None else "ERROR_HOOK")
    if not hook:
        return

    try:
        if isinstance(source, commands.Context):
            user = source.author
            label, name = "Command", str(source.command)
        else:
            user = source.user
            label, name = "App Command", _get_app_command_name(command)
        guild = source.guild
        error = getattr(exception, "original", exception)
        embed = discord.Embed(
            color=discord.Color.magenta() if error is None else discord.Color.red(),
            timestamp=datetime.now(),
        )
        if user:
            embed.set_author(name=f"{user} | {user.id}", icon_url=user.avatar.url if user.avatar else None)
        if guild and guild.icon:
            embed.set_thumbnail(url=guild.icon.url)

        embed.add_field(name=label, value=name, inline=False)
        embed.add_field(name="Server", value=f"{guild.name} [`{guild.id}`]" if guild else "DM", inline=False)
        if error is not None or not isinstance(source, commands.Context):
            channel = source.channel
            embed.add_field(
                name="Channel", value=f"{channel} [`{channel.id}`]" if guild and channel else "DM", inline=False
            )
        if user:
            embed.add_field(name="Author", value=f"{user} [`{user.id}`]", inline=False)

        if error is not None:
            details = _truncate_text("".join(traceback.format_exception(error)), 3800)
            embed.description = f"```py\n{details}\n```"
            embed.add_field(name="Error", value=_truncate_text(f"{type(error).__name__}: {error}", 1024), inline=False)
            await ErrorWebhook(embed, hook)
        else:
            if isinstance(source, commands.Context):
                embed.add_field(name="Subcommand Called", value=str(source.invoked_subcommand), inline=True)
            await UsageWebhook(embed, hook)
    except Exception as exc:
        log_exception(exc)


async def log_command_usage(ctx: commands.Context) -> None:
    await _log_command_event(ctx)


async def log_command_error(ctx: commands.Context, exception: Exception) -> None:
    await _log_command_event(ctx, exception=exception)


async def log_app_command_usage(interaction: discord.Interaction, command: app_commands.Command | None) -> None:
    await _log_command_event(interaction, command=command)


async def log_app_command_error(interaction: discord.Interaction, exception: Exception) -> None:
    await _log_command_event(interaction, command=getattr(interaction, "command", None), exception=exception)
