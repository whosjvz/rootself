"""A fuller rootself example selfbot for Root (rootapp.com).

What it shows:
  * loading the token from ROOT_TOKEN (or the --token flag)
  * on_ready, on_message, on_message_edit, on_message_delete, on_command_error
  * prefix commands with converters, checks, cooldowns and arguments
  * a command group with subcommands
  * a Cog loaded in setup_hook()
  * wait_for(): !guess / !wait for the next message in a channel
  * editing and deleting its own messages
  * a local console (default when run in a terminal): type lines here and
    they are sent into a channel on the bot's own connection, so you can
    trigger commands without a second client on the same account

Run:
    export ROOT_TOKEN="the value after 'Authorization: Bearer '"
    python examples/example_bot.py
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time
from collections import Counter
from typing import Optional

from rootpy import Channel, User

from rootself import (
    BadArgument,
    Bot,
    Cog,
    CommandError,
    CommandNotFound,
    CommandOnCooldown,
    Context,
    Message,
    MissingRequiredArgument,
    commands,
)

def box(title: str, lines=(), *, width: int = 46) -> str:
    """Draw a small boxed panel around lines."""
    title = str(title or "").upper()
    head = f"╭─ {title} " + "─" * max(0, width - len(title) - 4) + "╮"
    rows = [head, *(f"│ {line}" for line in lines)]
    rows.append("╰" + "─" * (width - 1) + "╯")
    return "\n".join(rows)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
)
# rootpy logs every HTTP call and every 4-second gateway resync at INFO, and
# httpx logs each request. Keep the bot's own output readable unless --verbose.
for noisy in ("httpx", "rootpy.gateway"):
    logging.getLogger(noisy).setLevel(logging.WARNING)

PREFIX = "!"


# --------------------------------------------------------------------------- #
# A cog: message stats + a small listener
# --------------------------------------------------------------------------- #


class Stats(Cog):
    """Counts messages per channel and remembers the last few seen."""

    def __init__(self, bot: Bot) -> None:
        self.bot = bot
        self.counts: Counter[str] = Counter()
        self.recent: list[tuple[str, str, str]] = []
        self.started_at = time.time()

    async def cog_load(self) -> None:
        print("Stats cog loaded")

    async def cog_unload(self) -> None:
        print("Stats cog unloaded")

    @commands.Cog.listener()
    async def on_message(self, message):
        where = message.channel.name if message.channel is not None else "dm"
        self.counts[where] += 1
        self.recent.append((where, message.author_name, message.content))
        del self.recent[:-20]  # keep the last 20 only

    @commands.command(name="stats", description="Show message counters for this session")
    async def stats(self, ctx: Context):
        top = self.counts.most_common()
        total = sum(self.counts.values())
        lines = [f"{channel or 'unknown'}  ·  {count}" for channel, count in top[:12]]
        if not top:
            lines = ["no messages seen yet"]
        await ctx.reply(box(f"stats · {total} messages", lines))

    @commands.command(name="recent", description="Show the last few messages seen")
    async def recent_cmd(self, ctx: Context, limit: int = 5):
        limit = max(1, min(limit, 20))
        rows = self.recent[-limit:]
        if not rows:
            await ctx.reply("nothing recent")
            return
        text = "\n".join(f"· [{w}] {a}: {c}" for w, a, c in rows)
        await ctx.reply(box("recent", text.splitlines()))


# --------------------------------------------------------------------------- #
# Local console: send into a channel without a second client on the account
# --------------------------------------------------------------------------- #


class Console:
    """Read lines from the terminal and send them into a Root channel.

    Root gives each account one live gateway session; running the bot and the
    web app on the same account makes them kick each other (close 4016). The
    console sidesteps that: the bot itself posts the line you type, its own
    gateway sees it, and replies come back into the terminal.

    Slash commands (never sent):
      /channels             list text channels across held communities
      /channel <n|id|text>  pick the channel to send into
      /where                show the current channel
      /quit                 stop the bot
    Any other line is sent as a message to the current channel.
    """

    def __init__(self, bot: "ExampleBot") -> None:
        self.bot = bot
        # (channel_id, community_id, label, can_post)
        self.entries: list[tuple[str, str, str, Optional[bool]]] = []
        # (community_id, channel_id)
        self.current: tuple[str, str] | None = None
        self._task: asyncio.Task[None] | None = None
        self._started = False

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        await self._load()
        self._task = asyncio.create_task(self._run(), name="example-console")

    async def _load(self) -> None:
        for community_id in sorted(self.bot._held_ids):
            community = self.bot.get_community(community_id)
            cname = getattr(community, "name", None) or community_id
            try:
                extended = await self.bot.fetch_community(community_id)
            except Exception as exc:  # noqa: BLE001 - show it, keep going
                print(f"[console] could not load {cname}: {exc}")
                continue
            for channel in extended.text_channels:
                perms = self.bot.permissions_for(self.bot.user_id, channel.id)
                can_post = None if perms is None else perms.has("channel_create_message")
                self.entries.append(
                    (channel.id, community_id, f"{cname} / #{channel.name}", can_post)
                )
        print(
            "\n"
            "╭─ local console ────────────────────────────────╮\n"
            "│ type a message or !command to send it          │\n"
            "│ /channels  /channel <n>  /where  /status  /quit│\n"
            "╰────────────────────────────────────────────────╯"
        )
        if self.entries and self.current is None:
            # Prefer a channel where this account may actually post.
            open_channels = [entry for entry in self.entries if entry[3] is not False]
            channel_id, community_id, label, _can_post = (
                open_channels[0] if open_channels else self.entries[0]
            )
            self.current = (community_id, channel_id)
            print(f"[console] sending into {label}")
        elif not self.entries:
            print("[console] no text channels found; /quit to exit")

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader()
        protocol = asyncio.StreamReaderProtocol(reader)
        try:
            await loop.connect_read_pipe(lambda: protocol, sys.stdin)
        except (NotImplementedError, ValueError, OSError) as exc:
            print(f"[console] stdin is not readable here ({exc})")
            return

        while True:
            try:
                raw = await reader.readline()
            except asyncio.CancelledError:
                return
            if not raw:  # EOF
                return
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            text = line.strip()
            if not text:
                continue
            if text in ("/quit", "/exit"):
                print("[console] shutting down")
                await self.bot.close()
                return
            if text in ("/channels", "/list"):
                self._print_channels()
                continue
            if text.startswith("/channel "):
                self._select(text[len("/channel "):].strip())
                continue
            if text == "/where":
                self._print_current()
                continue
            if text == "/status":
                self._print_status()
                continue
            if text in ("/help", "/?"):
                self._print_help()
                continue
            if self.current is None:
                print("[console] no channel selected — /channels then /channel <n>")
                continue
            community_id, channel_id = self.current
            try:
                await self.bot.messages.send(
                    channel_id, line, community_id=community_id
                )
            except Exception as exc:  # noqa: BLE001 - keep the console alive
                print(f"[console] send failed: {type(exc).__name__}: {exc}")
                if "PERMISSION_DENIED" in str(exc):
                    print("[console] no post permission here — /channels shows where you can")

    def _print_help(self) -> None:
        print(
            "╭─ console help ─────────────────────────────────╮\n"
            "│ channels                                       │\n"
            "│   /channels              list text channels    │\n"
            "│   /channel <n|id|text>   choose where to send  │\n"
            "│   /where                 show current channel  │\n"
            "│ commands                                       │\n"
            "│   !help                  command menu          │\n"
            "│   !help <category|cmd>   category or command   │\n"
            "│   !nuke                  delete + recreate it  │\n"
            "│ session                                        │\n"
            "│   /status                connection summary    │\n"
            "│   /quit                  stop the bot          │\n"
            "╰────────────────────────────────────────────────╯\n"
            "anything else is sent as a message to the current channel"
        )

    def _print_status(self) -> None:
        me = getattr(self.bot, "user", None)
        name = getattr(me, "username", None) or self.bot.user_id
        current = "none"
        if self.current is not None:
            for channel_id, _community_id, label, _can_post in self.entries:
                if channel_id == self.current[1]:
                    current = label
                    break
        print(
            f"  account   {name} ({self.bot.user_id})\n"
            f"  community {len(self.bot._held_ids)} held\n"
            f"  channels  {len(self.entries)} text\n"
            f"  sending   {current}\n"
            f"  commands  {sum(1 for _ in self.bot.walk_commands())}"
        )

    def _print_channels(self) -> None:
        if not self.entries:
            print("[console] no channels loaded")
            return
        current_id = self.current[1] if self.current else None
        print("╭─ channels ──────────────────────────────────────")
        for index, (channel_id, _community_id, label, can_post) in enumerate(self.entries, 1):
            marker = "▸" if channel_id == current_id else " "
            note = {True: "[post]", False: "[no post]", None: "[post?]"}[can_post]
            print(f"│ {marker} {index:>2}. {label}  {note}")
        print("╰─────────────────────────────────────────────────")

    def _print_current(self) -> None:
        if self.current is None:
            print("[console] no channel selected")
            return
        for channel_id, _community_id, label, _can_post in self.entries:
            if channel_id == self.current[1]:
                print(f"[console] sending into {label}")
                return
        print(f"[console] sending into {self.current[1]}")

    def _set_current(self, entry: tuple[str, str, str, Optional[bool]]) -> None:
        channel_id, community_id, label, can_post = entry
        self.current = (community_id, channel_id)
        suffix = " (no post permission)" if can_post is False else ""
        print(f"[console] sending into {label}{suffix}")

    def _select(self, arg: str) -> None:
        if not arg:
            self._print_current()
            return
        if arg.isdigit():
            index = int(arg)
            if 1 <= index <= len(self.entries):
                self._set_current(self.entries[index - 1])
                return
            print(f"[console] no channel number {index}")
            return
        matches = [entry for entry in self.entries if entry[0] == arg]
        if not matches:
            lowered = arg.casefold()
            matches = [
                entry for entry in self.entries if lowered in entry[2].casefold()
            ]
        if len(matches) == 1:
            self._set_current(matches[0])
        elif not matches:
            print(f"[console] no channel matches {arg!r}")
        else:
            print(f"[console] {len(matches)} channels match {arg!r}; be more specific:")
            for _channel_id, _community_id, label, _can_post in matches:
                print(f"  {label}")


# --------------------------------------------------------------------------- #
# Bot setup
# --------------------------------------------------------------------------- #


class ExampleBot(Bot):
    async def setup_hook(self) -> None:
        await self.add_cog(Stats(self))


def build_bot(
    token: str | None,
    prefix: str = PREFIX,
    *,
    console: bool = False,
) -> ExampleBot:
    if token and token.lower().startswith("bearer "):
        token = token.split(None, 1)[1].strip()  # tolerate the whole header value
    bot = ExampleBot(
        command_prefix=prefix,
        token=token,
        auto_attach=True,
        # preload_caches=True is the default: communities and channels are
        # fetched at login so message.channel / message.community resolve.
    )

    if console:
        # Show every message the bot sends, in the terminal.
        original_send = bot.messages.send

        async def logged_send(container_id, content, **kwargs):
            result = await original_send(container_id, content, **kwargs)
            text = str(content).replace("\n", "\n  ")
            print(f"[bot] {text}")
            return result

        bot.messages.send = logged_send  # type: ignore[method-assign]

        # Show messages from other people too.
        @bot.listen("on_message")
        async def console_echo(message):
            if message.user_id == bot.user_id:
                return
            where = message.channel.name if message.channel is not None else "dm"
            print(f"[{where}] {message.author_name}: {message.content}")

        console_runner = Console(bot)

        @bot.listen("ready")
        async def start_console():
            await console_runner.start()

    # -- events ------------------------------------------------------------ #

    @bot.event
    async def on_ready():
        user = bot.user
        name = getattr(user, "username", None) or bot.user_id
        names = []
        for community_id in bot._held_ids:
            community = bot.get_community(community_id)
            names.append(getattr(community, "name", None) or community_id)
        total = sum(1 for _ in bot.walk_commands())
        print(
            f"\n╭─ online ────────────────────────────────────────\n"
            f"│ {name} · {bot.user_id}\n"
            f"│ holding {len(bot._held_ids)} communities: {', '.join(names) or '(none)'}\n"
            f"│ {total} commands loaded · !help for the menu\n"
            f"╰─────────────────────────────────────────────────"
        )

    @bot.event
    async def on_message(message):
        content = message.content.strip().lower()
        if content in ("hello", "hi", "hey"):
            await message.reply(f"hi {message.author_name} — try {PREFIX}help")

    @bot.event
    async def on_message_edit(message):
        # Only log edits from other people, not echoes of our own edits.
        if message.user_id != bot.user_id:
            print(f"edited [{message.id}]: {message.content[:80]}")

    @bot.event
    async def on_message_delete(message):
        print(f"deleted [{message.id}] from {message.user_id}")

    @bot.event
    async def on_command_error(ctx: Context, error: CommandError):
        if isinstance(error, CommandNotFound):
            return  # selfbot: unknown words are ignored, not reported
        if isinstance(error, CommandOnCooldown):
            message = f"slow down — {error.retry_after:.1f}s left"
        elif isinstance(error, (MissingRequiredArgument, BadArgument)):
            usage = ctx.command.full_usage
            message = f"usage: {ctx.prefix}{ctx.command.qualified_name} {usage}".rstrip()
        else:
            message = f"error: {type(error).__name__}: {error}"
        try:
            await ctx.reply(message)
        except Exception:  # noqa: BLE001 - channel may have been deleted (nuke)
            print(f"[command error] {message}")

    # -- basic commands ---------------------------------------------------- #

    # -- help menu ----------------------------------------------------------- #

    CATEGORY_LABELS = {
        "core": "Core",
        "stats": "Stats",
    }
    CATEGORY_ICONS = {
        "core": "◆",
        "stats": "▤",
    }

    def _category_of(command) -> str:
        owner = getattr(command.callback, "__self__", None)
        if owner is not None:
            return type(owner).__name__.lower()
        return "core"

    def _category_label(category: str) -> str:
        return CATEGORY_LABELS.get(category, category.capitalize())

    def _category_icon(category: str) -> str:
        return CATEGORY_ICONS.get(category, "·")

    def _usage_line(prefix: str, command) -> str:
        usage = command.full_usage
        head = f"{prefix}{command.qualified_name}"
        return f"{head} {usage}".rstrip() if usage else head

    def _subcommand_names(command) -> list[str]:
        if hasattr(command, "commands") and command.commands:
            return sorted({c.name for c in command.commands.values()})
        return []

    def _menu_overview(prefix: str) -> str:
        grouped: dict[str, list] = {}
        for command in bot.walk_commands():
            if command.hidden or command.parent is not None:
                continue
            grouped.setdefault(_category_of(command), []).append(command)
        total = sum(len(v) for v in grouped.values())
        lines = [
            f"prefix {prefix}  ·  {total} commands  ·  {len(grouped)} categories",
            f"{prefix}help <category>   show a category",
            f"{prefix}help <command>    show one command",
        ]
        body = [
            box("rootself · menu", lines),
        ]
        order = ["core"] + sorted(k for k in grouped if k != "core")
        for category in order:
            commands = sorted(grouped.get(category, []), key=lambda c: c.name)
            if not commands:
                continue
            names = []
            for c in commands:
                word = c.name
                if hasattr(c, "commands") and c.commands:
                    word += "*"
                names.append(word)
            body.append(
                f"{_category_icon(category)} **{_category_label(category)}** "
                f"· {len(commands)}  `{prefix}help {category}`"
            )
            body.append("   " + " · ".join(names))
        body.append("* = has subcommands")
        return "\n".join(body)

    def _menu_category(prefix: str, category: str) -> str:
        commands = [
            c for c in bot.walk_commands()
            if not c.hidden and c.parent is None and _category_of(c) == category
        ]
        if not commands:
            return ""
        lines = []
        for command in sorted(commands, key=lambda c: c.name):
            desc = command.description.splitlines()[0] if command.description else ""
            lines.append(f"**{_usage_line(prefix, command)}**")
            if desc:
                lines.append(f"   {desc}")
            subs = _subcommand_names(command)
            if subs:
                lines.append("   subcommands: " + " · ".join(subs))
            if command.aliases:
                lines.append("   aliases: " + ", ".join(command.aliases))
        return box(
            f"{_category_label(category)} · {len(commands)} commands",
            lines,
            footer=f"{prefix}help <command> for details",
        )

    def _menu_command(prefix: str, command) -> str:
        desc = (command.description or "no description").strip()
        lines = [f"**{_usage_line(prefix, command)}**"]
        for row in desc.splitlines():
            lines.append(row)
        subs = _subcommand_names(command)
        if subs:
            lines.append("subcommands: " + " · ".join(subs))
        if command.aliases:
            lines.append("aliases: " + ", ".join(command.aliases))
        category = _category_of(command)
        lines.append(f"category: {_category_label(category)}")
        return box(
            "command",
            lines,
            footer=f"{prefix}help {category} · {prefix}help",
        )

    @bot.command(name="help", aliases=("menu", "commands"), description="Menu: help [category | command]")
    async def help_cmd(ctx: Context, *, query: str = ""):
        prefix = ctx.prefix or PREFIX
        arg = query.strip()
        if not arg:
            await ctx.send(_menu_overview(prefix)[:1900])
            return
        lowered = arg.casefold()
        categories = {
            _category_of(c) for c in bot.walk_commands() if not c.hidden and c.parent is None
        }
        if lowered in categories:
            await ctx.send(_menu_category(prefix, lowered)[:1900])
            return
        command = bot.get_command(arg)
        if command is not None:
            await ctx.send(_menu_command(prefix, command)[:1900])
            return
        await ctx.reply(f"✗ no command or category called {arg!r} · try {prefix}help")

    @bot.command(name="ping", description="Check that the bot answers")
    @commands.cooldown(1, 2, bucket="user")
    async def ping(ctx: Context):
        await ctx.reply("pong")

    @bot.command(name="echo", aliases=("say",), description="Send text, optionally several times")
    async def echo(ctx: Context, times: int = 1, *, text: str):
        if times < 1 or times > 10:
            raise BadArgument("times must be between 1 and 10")
        for _ in range(times):
            await ctx.send(text)

    @bot.command(name="editme", description="Send, edit after 2s, delete after 4s")
    async def editme(ctx: Context, *, text: str = "first draft"):
        sent = await ctx.send(f"{text} (working...)")
        if sent.id is None:
            await ctx.reply("send returned no message id")
            return
        transient = Message(
            id=sent.id,
            container_id=ctx.channel_id,
            user_id=bot.user_id or "",
            content=sent.content,
            community_id=ctx.community_id,
            _service=bot.messages,
            _client=bot,
        )
        await asyncio.sleep(2)
        await transient.edit(f"{text} (edited)")
        await asyncio.sleep(2)
        await transient.delete()
        await ctx.send(f"{text} (deleted)")

    @bot.command(name="whois", description="Look up a user mention or ID")
    async def whois(ctx: Context, user: User):
        line = f"{user.username or '(unknown)'} — {user.id}"
        try:
            profile = await bot.users.get_profile(user.id)
        except Exception as exc:  # noqa: BLE001 - still answer with what we have
            profile = None
            line += f"\n(profile lookup failed: {exc})"
        if profile is not None:
            line = f"{profile.username or user.username or '(unknown)'} — {user.id}"
            if profile.description:
                line += f"\n{profile.description}"
            if profile.custom_status:
                line += f"\nstatus: {profile.custom_status}"
        head = line.splitlines()
        await ctx.reply(box("whois", head))

    @bot.command(name="channelinfo", description="Show the current channel and community")
    @commands.guild_only()
    async def channelinfo(ctx: Context, channel: Channel | None = None):
        target = channel or ctx.channel
        if target is None:
            await ctx.reply("this container is not a cached community channel")
            return
        community = bot.get_community(target.community_id)
        cname = getattr(community, "name", None) or target.community_id
        await ctx.reply(
            box(
                "channel",
                [
                    f"name       #{target.name}",
                    f"channel id {target.id}",
                    f"community  {cname}",
                    f"comm. id   {target.community_id}",
                ],
            )
        )

    @bot.command(name="history", description="Show the last N messages in this channel")
    async def history(ctx: Context, limit: int = 10):
        limit = max(1, min(limit, 50))
        rows = []
        async for message in bot.messages.history(
            ctx.channel_id,
            community_id=ctx.community_id,
            limit=limit,
        ):
            if message.is_deleted:
                continue
            rows.append(f"{message.user_id}: {message.content[:100]}")
        await ctx.reply("\n".join(rows) or "no history returned")

    @bot.command(name="dm", description="Send a direct message to a user")
    @commands.is_owner()
    async def dm(ctx: Context, user: User, *, text: str):
        if user.id == bot.user_id:
            await ctx.reply("that's me")
            return
        await user.dm(text)
        await ctx.reply("sent")

    @bot.command(name="guess", description="Wait for the next message in this channel")
    async def guess(ctx: Context, timeout: float = 15.0):
        await ctx.reply(f"waiting {timeout:.0f}s for the next message...")

        def from_other(m) -> bool:
            return m.id != ctx.message_id and m.user_id != bot.user_id

        try:
            next_message = await bot.wait_for("message", check=from_other, timeout=timeout)
        except TimeoutError:
            await ctx.send("timed out")
            return
        await ctx.reply(f"got it: {next_message.author_name}: {next_message.content}")

    @bot.command(name="nuke", aliases=("recreate",), description="Delete this channel and recreate it with the same settings")
    @commands.guild_only()
    async def nuke(ctx: Context):
        community_id = ctx.community_id
        channel_id = ctx.channel_id
        if not community_id:
            await ctx.reply("nuke only works in a community channel")
            return
        try:
            extended = await bot.fetch_community(community_id)
        except Exception as exc:  # noqa: BLE001
            await ctx.reply(f"could not load community: {type(exc).__name__}: {exc}")
            return
        channel = None
        group = None
        for candidate_group in extended.channel_groups:
            for candidate in candidate_group.channels:
                if candidate.id == channel_id:
                    channel, group = candidate, candidate_group
                    break
            if channel is not None:
                break
        if channel is None or group is None:
            await ctx.reply("channel not found in community")
            return

        name = channel.name
        description = channel.description
        channel_type = channel.channel_type or 1
        use_group_permission = bool(channel.use_channel_group_permission)
        icon_uri = getattr(channel, "icon_asset_uri", None)

        access_rules = []
        try:
            rules = await bot.community_admin.list_access_rules(community_id, channel_id)
            access_rules = [r for r in (rules or []) if getattr(r, "target_id", None)]
        except Exception:  # noqa: BLE001 - rules are best-effort, recreate without
            access_rules = []

        try:
            await channel.delete()
        except Exception as exc:  # noqa: BLE001
            await ctx.reply(f"delete failed: {type(exc).__name__}: {exc}")
            return

        new_channel = None
        last_error = None
        attempts = []
        if access_rules:
            attempts.append({"access_rules": access_rules, "icon_token_uri": icon_uri})
            attempts.append({"access_rules": access_rules})
        attempts.append({"icon_token_uri": icon_uri} if icon_uri else {})
        attempts.append({})
        for extra in attempts:
            kwargs = dict(
                description=description,
                channel_type=channel_type,
                use_channel_group_permission=use_group_permission,
            )
            kwargs.update(extra)
            try:
                new_channel = await bot.community_admin.create_channel(
                    community_id, group.id, name, **kwargs
                )
                break
            except Exception as exc:  # noqa: BLE001 - fall back to fewer fields
                last_error = exc
                continue

        if new_channel is None:
            # The old channel (and with it ctx.message) is gone, so post into
            # any other channel we can reach; fall back to printing.
            notice = (
                f"channel #{name} was deleted but recreate failed: "
                f"{type(last_error).__name__}: {last_error}"
            )
            fallback = next(
                (
                    (chan.community_id, chan.id)
                    for grp in extended.channel_groups
                    for chan in grp.channels
                    if chan.id != channel_id
                ),
                None,
            )
            if fallback is not None:
                try:
                    await bot.messages.send(
                        fallback[1], notice, community_id=fallback[0]
                    )
                    return
                except Exception:  # noqa: BLE001
                    pass
            print(f"[nuke] {notice}")
            return
        kept = "permissions kept" if access_rules else "no access rules copied"
        # create_channel's returned Channel has _admin set but not _client, so
        # channel.send() raises; send by id through the service instead.
        try:
            await bot.messages.send(
                new_channel.id,
                f"💥 #{name} nuked and recreated ({new_channel.id}) · {kept}",
                community_id=community_id,
            )
        except Exception as exc:  # noqa: BLE001 - report without crashing
            print(
                f"[nuke] recreated #{name} ({new_channel.id}) but confirmation "
                f"send failed: {type(exc).__name__}: {exc}"
            )

    @bot.command(name="logout", description="Disconnect and stop the bot")
    @commands.is_owner()
    async def logout(ctx: Context):
        await ctx.reply("shutting down")
        await bot.close()

    # -- a command group --------------------------------------------------- #

    @bot.group(name="tag", description="In-memory tag store")
    async def tag(ctx: Context):
        await ctx.send(f"usage: {ctx.prefix}tag create|list|delete ...")

    tags: dict[str, str] = {}

    @tag.command(name="create", description="Save a tag: !tag create name some text")
    async def tag_create(ctx: Context, name: str, *, text: str):
        tags[name.casefold()] = text
        await ctx.reply(f"saved tag {name!r}")

    @tag.command(name="list", description="List saved tags")
    async def tag_list(ctx: Context):
        if not tags:
            await ctx.reply("no tags saved")
            return
        await ctx.reply("\n".join(f"{name}: {text[:60]}" for name, text in sorted(tags.items())))

    @tag.command(name="get", description="Show a tag")
    async def tag_get(ctx: Context, name: str):
        text = tags.get(name.casefold())
        await ctx.reply(text if text is not None else f"no tag {name!r}")

    @tag.command(name="delete", description="Remove a tag")
    async def tag_delete(ctx: Context, name: str):
        removed = tags.pop(name.casefold(), None)
        await ctx.reply(f"deleted {name!r}" if removed is not None else f"no tag {name!r}")

    return bot


def main() -> None:
    parser = argparse.ArgumentParser(description="rootself example bot")
    parser.add_argument("--token", default=None, help="Root bearer token (or set ROOT_TOKEN)")
    parser.add_argument("--prefix", default=PREFIX, help="command prefix (default: !)")
    parser.add_argument("--verbose", action="store_true", help="show rootpy/httpx INFO logs")
    parser.add_argument(
        "--console",
        dest="console",
        action="store_true",
        default=None,
        help="type messages into a channel from this terminal (default: on when stdin is a TTY)",
    )
    parser.add_argument(
        "--no-console",
        dest="console",
        action="store_false",
        help="disable the local console",
    )
    args = parser.parse_args()
    if args.verbose:
        for noisy in ("httpx", "rootpy.gateway"):
            logging.getLogger(noisy).setLevel(logging.INFO)

    token = args.token or os.environ.get("ROOT_TOKEN")
    if not token:
        raise SystemExit(
            "No token. Set ROOT_TOKEN (the value after 'Authorization: Bearer ') "
            "or pass --token."
        )

    use_console = args.console if args.console is not None else sys.stdin.isatty()
    bot = build_bot(token, args.prefix, console=use_console)
    try:
        bot.run()
    except KeyboardInterrupt:
        print("bye")


if __name__ == "__main__":
    main()
