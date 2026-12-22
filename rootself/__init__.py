"""rootself -- a discord.py-self style framework for Root (rootapp.com).

Built on :mod:`rootpy`. Drives your own Root account with a user token:
events, prefix commands, groups, cogs, checks, cooldowns and automatic
community attachment over the Root gateway.

Quick start::

    from rootself import Bot

    bot = Bot(command_prefix="!", token="YOUR_ROOT_TOKEN")

    @bot.event
    async def on_ready():
        print("online")

    @bot.event
    async def on_message(message):
        if message.content == "hello":
            await message.reply("hi")

    @bot.command()
    async def ping(ctx):
        await ctx.reply("pong")

    bot.run()
"""

from __future__ import annotations

from . import commands, errors
from .bot import Bot
from .client import Client, Message, wrap_message
from .commands import (
    Cog,
    Command,
    Context,
    Converter,
    Cooldown,
    Group,
    check,
    cooldown,
    command,
    dm_only,
    group,
    guild_only,
    is_owner,
)
from .errors import (
    BadArgument,
    CheckFailure,
    CogNotFound,
    CommandError,
    CommandInvokeError,
    CommandNotFound,
    CommandOnCooldown,
    CommunityOnly,
    DisabledCommand,
    DMOnly,
    ExtensionError,
    GuildOnly,
    MissingRequiredArgument,
    NotOwner,
    RootSelfError,
    TooManyArguments,
    UserInputError,
)

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "Bot",
    "Client",
    "Message",
    "wrap_message",
    "commands",
    "errors",
    "Command",
    "Group",
    "Context",
    "Cog",
    "Converter",
    "Cooldown",
    "command",
    "group",
    "check",
    "cooldown",
    "is_owner",
    "guild_only",
    "dm_only",
    "RootSelfError",
    "CommandError",
    "CommandNotFound",
    "CommandInvokeError",
    "UserInputError",
    "MissingRequiredArgument",
    "TooManyArguments",
    "BadArgument",
    "CheckFailure",
    "NotOwner",
    "GuildOnly",
    "CommunityOnly",
    "DMOnly",
    "DisabledCommand",
    "CommandOnCooldown",
    "ExtensionError",
    "CogNotFound",
]
