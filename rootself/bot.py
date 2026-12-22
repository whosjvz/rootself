"""The command bot: a :class:`rootself.Client` plus prefix commands and cogs."""

from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
import re
from typing import Any, Callable, Iterable, Optional

from .client import Client, Message
from .commands import Cog, Command, Context, Group
from .errors import (
    CogNotFound,
    CommandError,
    CommandInvokeError,
    CommandNotFound,
    ExtensionError,
)

log = logging.getLogger("rootself.bot")

__all__ = ["Bot"]

_INVOKE_RE = re.compile(r"(\S+)(?:\s+(.*))?$", re.DOTALL)


class Bot(Client):
    """Discord.py-self style bot: events plus prefix commands, groups and cogs.

    .. code-block:: python

        from rootself import Bot, commands

        bot = Bot(command_prefix="!", token=TOKEN)

        @bot.event
        async def on_ready():
            print("ready")

        @bot.command()
        async def ping(ctx):
            await ctx.reply("pong")

        bot.run()
    """

    def __init__(
        self,
        *,
        command_prefix: Any = "!",
        case_insensitive: bool = True,
        self_bot: bool = True,
        owner_id: Optional[str] = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(command_prefix=command_prefix, **kwargs)
        # self_bot exists for drop-in parity with discord.py-self calls like
        # Bot(command_prefix="!", self_bot=True). A Root user token is always
        # what drives this client; the flag is accepted and stored.
        self.self_bot = bool(self_bot)
        self.case_insensitive = bool(case_insensitive)
        self.owner_id = owner_id

        self._command_registry: dict[str, Command] = {}
        self._cogs: dict[str, Cog] = {}
        self._cog_commands: dict[str, list[Command]] = {}
        self._cog_listeners: dict[str, list[tuple[str, Callable[..., Any]]]] = {}
        self._extensions: dict[str, Any] = {}
        self._extension_state: dict[
            str, tuple[set[str], set[int], dict[str, set[int]]]
        ] = {}

    # ------------------------------------------------------------------ #
    # Command registration
    # ------------------------------------------------------------------ #

    def _key(self, name: str) -> str:
        return name.casefold() if self.case_insensitive else name

    def add_command(self, command: Command, *, name: Optional[str] = None) -> Command:
        """Register a top-level :class:`Command` or :class:`Group`."""
        if not isinstance(command, Command):
            raise TypeError("add_command expects a Command")
        if command.parent is not None:
            raise ValueError(
                "Subcommands are registered through their group, not add_command"
            )
        if name is not None:
            command.name = str(name)
        keys = [command.name, *command.aliases]
        for key in keys:
            normalized = self._key(key)
            if normalized in self._command_registry:
                raise ValueError(f"Command name already registered: {key!r}")
        for key in keys:
            self._command_registry[self._key(key)] = command
        return command

    def remove_command(self, name: str) -> Optional[Command]:
        command = self.get_command(name)
        if command is None:
            return None
        # Only remove top-level registry entries; subcommands live in groups.
        for key in [k for k, cmd in self._command_registry.items() if cmd is command]:
            del self._command_registry[key]
        return command

    def get_command(self, name: str) -> Optional[Command]:
        """Look up a command by name, alias or qualified ``"group sub"`` path."""
        name = name.strip()
        if not name:
            return None
        parts = name.split()
        command = self._command_registry.get(self._key(parts[0]))
        if command is None:
            return None
        for part in parts[1:]:
            if not isinstance(command, Group):
                return None
            command = command.get_command(part)
            if command is None:
                return None
        return command

    @property
    def commands(self) -> set[Command]:
        """Every top-level command (including groups)."""
        return set(self._command_registry.values())

    def walk_commands(self) -> Iterable[Command]:
        """Yield every command, groups and all nested subcommands included."""
        seen: set[int] = set()

        def _walk(command: Command):
            if id(command) in seen:
                return
            seen.add(id(command))
            yield command
            if isinstance(command, Group):
                for sub in set(command.commands.values()):
                    yield from _walk(sub)

        for command in self.commands:
            yield from _walk(command)

    def command(self, name: Optional[str] = None, **kwargs: Any) -> Callable[[Callable[..., Any]], Command]:
        """Register a command on this bot: ``@bot.command()``."""
        resolved_name = None if callable(name) and not isinstance(name, str) else name

        def decorator(func: Callable[..., Any]) -> Command:
            cmd = Command(func, name=resolved_name, **kwargs)
            self.add_command(cmd)
            return cmd

        if callable(name) and not isinstance(name, str):
            return decorator(name)  # type: ignore[arg-type,return-value]
        return decorator

    def group(self, name: Optional[str] = None, **kwargs: Any) -> Callable[[Callable[..., Any]], Group]:
        """Register a command group: ``@bot.group()``."""
        resolved_name = None if callable(name) and not isinstance(name, str) else name

        def decorator(func: Callable[..., Any]) -> Group:
            cmd = Group(func, name=resolved_name, **kwargs)
            self.add_command(cmd)
            return cmd

        if callable(name) and not isinstance(name, str):
            return decorator(name)  # type: ignore[arg-type,return-value]
        return decorator

    # ------------------------------------------------------------------ #
    # Cogs and extensions
    # ------------------------------------------------------------------ #

    async def add_cog(self, cog: Cog, *, name: Optional[str] = None) -> Cog:
        """Bind a :class:`Cog`'s commands and listeners to this bot."""
        if not isinstance(cog, Cog):
            raise TypeError("add_cog expects a rootself.commands.Cog instance")
        cog_name = name or cog.qualified_name
        if cog_name in self._cogs:
            raise ValueError(f"Cog already loaded: {cog_name!r}")

        added_commands: list[Command] = []
        added_listeners: list[tuple[str, Callable[..., Any]]] = []
        try:
            for command in cog._cog_commands():
                bound = command._bind(cog)
                self.add_command(bound)
                added_commands.append(bound)
            for event_name, listener in cog._cog_listeners():
                self.add_listener(listener, name=event_name)
                added_listeners.append((event_name, listener))
            loader = getattr(cog, "cog_load", None)
            if loader is not None:
                result = loader()
                if inspect.isawaitable(result):
                    await result
        except Exception:
            for command in added_commands:
                self.remove_command(command.name)
            for event_name, listener in added_listeners:
                self.remove_listener(listener, name=event_name)
            raise

        cog.__cog_name__ = cog_name
        self._cogs[cog_name] = cog
        self._cog_commands[cog_name] = added_commands
        self._cog_listeners[cog_name] = added_listeners
        return cog

    async def remove_cog(self, name: str) -> Optional[Cog]:
        """Remove a cog and everything it registered."""
        cog = self._cogs.pop(name, None)
        if cog is None:
            return None
        for command in self._cog_commands.pop(name, []):
            self.remove_command(command.name)
        for event_name, listener in self._cog_listeners.pop(name, []):
            self.remove_listener(listener, name=event_name)
        unloader = getattr(cog, "cog_unload", None)
        if unloader is not None:
            result = unloader()
            if inspect.isawaitable(result):
                await result
        return cog

    def get_cog(self, name: str) -> Optional[Cog]:
        return self._cogs.get(name)

    @property
    def cogs(self) -> dict[str, Cog]:
        return dict(self._cogs)

    async def load_extension(self, name: str, *, package: Optional[str] = None) -> None:
        """Import ``name`` and call its ``async def setup(bot)`` function."""
        if name in self._extensions:
            raise ExtensionError(f"Extension already loaded: {name!r}")
        module = importlib.import_module(name, package)
        setup = getattr(module, "setup", None)
        if setup is None:
            raise ExtensionError(f"Extension {name!r} has no setup(bot) function")
        before_cogs = set(self._cogs)
        before_commands = {id(c) for c in self._command_registry.values()}
        before_listeners = {
            event: {id(listener) for listener in listeners}
            for event, listeners in self._self_listeners.items()
        }
        result = setup(self)
        if inspect.isawaitable(result):
            await result
        self._extensions[name] = module
        self._extension_state[name] = (
            before_cogs,
            before_commands,
            before_listeners,
        )

    async def unload_extension(self, name: str) -> None:
        """Undo everything a loaded extension registered."""
        module = self._extensions.pop(name, None)
        if module is None:
            raise ExtensionError(f"Extension not loaded: {name!r}")
        before_cogs, before_commands, before_listeners = self._extension_state.pop(
            name, (set(), set(), {})
        )
        for cog_name in [c for c in self._cogs if c not in before_cogs]:
            await self.remove_cog(cog_name)
        for key, command in list(self._command_registry.items()):
            if id(command) not in before_commands:
                del self._command_registry[key]
        for event_name, listeners in list(self._self_listeners.items()):
            known = before_listeners.get(event_name, set())
            for listener in list(listeners):
                if id(listener) not in known:
                    self.remove_listener(listener, name=event_name)
        teardown = getattr(module, "teardown", None)
        if teardown is not None:
            result = teardown(self)
            if inspect.isawaitable(result):
                await result

    # ------------------------------------------------------------------ #
    # Prefix handling and dispatch
    # ------------------------------------------------------------------ #

    async def _resolve_prefix(self, message: Message) -> Optional[str]:
        prefix = self.command_prefix
        if callable(prefix):
            prefix = prefix(self, message)
            if inspect.isawaitable(prefix):
                prefix = await prefix
        content = message.content or ""
        if isinstance(prefix, str):
            if not prefix or not content.startswith(prefix):
                return None
            return prefix
        if isinstance(prefix, (list, tuple)):
            matches = [
                p for p in prefix if isinstance(p, str) and p and content.startswith(p)
            ]
            if not matches:
                return None
            return max(matches, key=len)
        return None

    async def process_commands(self, message: Message) -> None:
        """Parse ``message`` as a prefix command and run it."""
        content = message.content or ""
        prefix = await self._resolve_prefix(message)
        if prefix is None:
            return
        body = content[len(prefix) :].lstrip()
        if not body:
            return
        match = _INVOKE_RE.match(body)
        if match is None:
            return
        invoked_with = match.group(1)
        raw_arguments = (match.group(2) or "").strip()

        command = self.get_command(invoked_with)
        if command is None:
            # Unknown commands are ignored silently, like most selfbots.
            return

        ctx = Context(
            client=self,
            message=message,
            prefix=prefix,
            invoked_with=invoked_with,
            command=command,
            raw_arguments=raw_arguments,
        )

        parent: Optional[Group] = None
        while isinstance(command, Group):
            first = raw_arguments.split(None, 1)
            sub = command.get_command(first[0]) if first else None
            if sub is not None:
                parent = command
                command = sub
                invoked_with = first[0]
                raw_arguments = first[1] if len(first) > 1 else ""
                continue
            if command.invoke_without_command:
                break
            ctx.command = command
            ctx.invoked_with = invoked_with
            ctx.raw_arguments = raw_arguments
            if not raw_arguments.strip():
                error: CommandError = CommandError(
                    f"{command.qualified_name!r} requires a subcommand "
                    f"({', '.join(sorted(set(s.name for s in command.commands.values())))})"
                )
            else:
                error = CommandNotFound(f"{command.qualified_name} {first[0]}")
            await self._dispatch_command_error(ctx, error)
            return

        ctx.command = command
        ctx.invoked_with = invoked_with
        ctx.raw_arguments = raw_arguments
        ctx.parent = parent
        await self._invoke_command(ctx)

    async def _invoke_command(self, ctx: Context) -> None:
        command = ctx.command
        try:
            await command.invoke(ctx, on_before=lambda: self._fire("command", ctx))
        except asyncio.CancelledError:
            raise
        except CommandError as exc:
            await self._dispatch_command_error(ctx, exc)
        except Exception as exc:  # noqa: BLE001 - reported through on_command_error
            await self._dispatch_command_error(ctx, CommandInvokeError(exc))
        else:
            await self._fire("command_completion", ctx)

    async def _dispatch_command_error(self, ctx: Context, error: CommandError) -> None:
        local = ctx.command.on_error
        if local is not None:
            try:
                result = local(ctx, error)
                if inspect.isawaitable(result):
                    await result
            except Exception:  # noqa: BLE001
                log.exception("command-local error handler for %r raised", ctx.command.qualified_name)
            return

        handlers: list[Callable[..., Any]] = []
        primary = self._self_events.get("command_error")
        if primary is not None:
            handlers.append(primary)
        handlers.extend(tuple(self._self_listeners.get("command_error", ())))

        if not handlers:
            original = error.original if isinstance(error, CommandInvokeError) else None
            if original is not None:
                log.error(
                    "command %r raised %s",
                    ctx.command.qualified_name,
                    type(original).__name__,
                    exc_info=original,
                )
            else:
                log.warning("command %r failed: %s", ctx.command.qualified_name, error)
            return

        for handler in handlers:
            try:
                result = handler(ctx, error)
                if inspect.isawaitable(result):
                    await result
            except Exception:  # noqa: BLE001
                log.exception("on_command_error handler raised")
