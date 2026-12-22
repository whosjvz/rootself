"""Discord.py-style command primitives for Root accounts.

Provides the decorators, :class:`Command` / :class:`Group`, :class:`Cog` and
:class:`Context` used by :class:`rootself.Bot`. Everything here is independent
of the gateway -- a :class:`Command` is a plain object wrapping an async
callback plus its metadata.
"""

from __future__ import annotations

import copy
import inspect
import re
import types
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional, Union, get_args, get_origin, get_type_hints

from rootpy import Channel, Community, User
from rootpy.commands import (
    parse_channel_id,
    parse_channel_mention,
    parse_user_id,
    parse_user_mention,
)

from .errors import (
    BadArgument,
    CheckFailure,
    CommandError,
    CommandNotFound,
    DisabledCommand,
    GuildOnly,
    MissingRequiredArgument,
    NotOwner,
    TooManyArguments,
    UserInputError,
    DMOnly,
)
from .errors import CommandOnCooldown

__all__ = [
    "Context",
    "Command",
    "Group",
    "Cog",
    "Cooldown",
    "command",
    "group",
    "check",
    "cooldown",
    "is_owner",
    "guild_only",
    "dm_only",
    "Converter",
]

_EMPTY = inspect.Parameter.empty


# --------------------------------------------------------------------------- #
# Argument tokenising / conversion
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _Token:
    value: str
    start: int
    end: int


def _tokenize(raw: str) -> list[_Token]:
    """Split a command's raw argument string, honouring quotes.

    Unlike :func:`shlex.split` this keeps the character offsets of every
    token so a greedy keyword-only parameter can receive the untouched
    remainder of the line (original spacing included).
    """
    tokens: list[_Token] = []
    pos = 0
    n = len(raw)
    while pos < n:
        while pos < n and raw[pos].isspace():
            pos += 1
        if pos >= n:
            break
        quote = raw[pos]
        if quote in "\"'":
            start = pos
            pos += 1
            buf: list[str] = []
            closed = False
            while pos < n:
                ch = raw[pos]
                if ch == "\\" and pos + 1 < n:
                    buf.append(raw[pos + 1])
                    pos += 2
                    continue
                if ch == quote:
                    pos += 1
                    closed = True
                    break
                buf.append(ch)
                pos += 1
            if not closed:
                raise BadArgument(f"Unterminated quote in arguments: {raw!r}")
            tokens.append(_Token("".join(buf), start, pos))
        else:
            start = pos
            while pos < n and not raw[pos].isspace():
                pos += 1
            tokens.append(_Token(raw[start:pos], start, pos))
    return tokens


def _safe_hints(callback: Callable[..., Any]) -> dict[str, Any]:
    try:
        return get_type_hints(callback)
    except Exception:  # noqa: BLE001 - one bad forward ref must not drop the rest
        target = callback.__func__ if inspect.ismethod(callback) else callback
        globalns = getattr(target, "__globals__", {})
        hints: dict[str, Any] = {}
        for name, annotation in getattr(target, "__annotations__", {}).items():
            if isinstance(annotation, str):
                try:
                    hints[name] = eval(annotation, globalns)  # noqa: S307 - user's own annotations
                except Exception:  # noqa: BLE001
                    continue
            else:
                hints[name] = annotation
        return hints


def _type_name(annotation: Any) -> str:
    return getattr(annotation, "__name__", repr(annotation))


async def _convert(ctx: "Context", annotation: Any, value: str, param: str) -> Any:
    """Convert one raw string token to the parameter's annotated type."""
    if annotation is _EMPTY or annotation is str or annotation is Any:
        return value

    if annotation is bool:
        lowered = value.casefold()
        if lowered in ("true", "yes", "y", "on", "1"):
            return True
        if lowered in ("false", "no", "n", "off", "0"):
            return False
        raise BadArgument(f"{param} must be true or false (got {value!r})")

    if annotation is int:
        try:
            return int(value)
        except ValueError as exc:
            raise BadArgument(f"{param} must be an integer (got {value!r})") from exc

    if annotation is float:
        try:
            return float(value)
        except ValueError as exc:
            raise BadArgument(f"{param} must be a number (got {value!r})") from exc

    origin = get_origin(annotation)
    if origin is Union or origin is types.UnionType:
        last_error: Optional[Exception] = None
        for candidate in get_args(annotation):
            if candidate is type(None):
                continue
            try:
                return await _convert(ctx, candidate, value, param)
            except (BadArgument, ValueError, TypeError) as exc:
                last_error = exc
        raise BadArgument(
            f"{param} could not be converted to any allowed type (got {value!r})"
        ) from last_error

    if annotation is User:
        raw = value.strip()
        mention = parse_user_mention(raw)
        if mention is not None:
            name, user_id = mention
            return ctx.client.get_user(user_id, username=name)
        candidate = raw
        if candidate.startswith("<@") and candidate.endswith(">"):
            candidate = candidate[2:-1]
            if candidate.startswith("!"):
                candidate = candidate[1:]
        candidate = candidate.lstrip("@").strip()
        user_id = parse_user_id(candidate)
        if user_id is None:
            # Fall back to a cached username match (e.g. "@someone").
            cache = getattr(ctx.client, "_users", None)
            if isinstance(cache, dict):
                wanted = candidate.casefold()
                for cached in cache.values():
                    username = getattr(cached, "username", None)
                    if username and username.casefold() == wanted:
                        return cached
            raise BadArgument(
                f"{param} must be a user mention or user ID (got {value!r})"
            )
        return ctx.client.get_user(user_id)

    if annotation is Channel:
        mention = parse_channel_mention(value)
        channel_id = mention[1] if mention is not None else parse_channel_id(value)
        if channel_id is None:
            raise BadArgument(f"{param} must be a channel mention or channel ID (got {value!r})")
        channel = ctx.client.get_channel(channel_id)
        if channel is None:
            resolver = getattr(ctx.client, "resolve_channel", None)
            if resolver is not None:
                try:
                    channel = await resolver(channel_id)
                except Exception:  # noqa: BLE001 - network/cache miss becomes bad input
                    channel = None
        if channel is None:
            raise BadArgument(f"Unknown or uncached channel: {value}")
        return channel

    if annotation is Community:
        community_id = parse_user_id(value)  # Root GUID parser accepts any Root GUID
        if community_id is None:
            raise BadArgument(f"{param} must be a community ID (got {value!r})")
        community = ctx.client.get_community(community_id)
        if community is None:
            fetcher = getattr(ctx.client, "ensure_community_cached", None)
            if fetcher is not None:
                try:
                    community = await fetcher(community_id)
                except Exception:  # noqa: BLE001
                    community = None
        if community is None:
            raise BadArgument(f"Unknown community: {value}")
        return community

    convert_method = getattr(annotation, "convert", None)
    if convert_method is not None:
        converter = annotation() if isinstance(annotation, type) else annotation
        try:
            result = converter.convert(ctx, value)  # type: ignore[union-attr]
            if inspect.isawaitable(result):
                result = await result
        except CommandError:
            raise
        except Exception as exc:  # noqa: BLE001 - report as bad input
            raise BadArgument(f"{param}: {exc}") from exc
        return result

    if isinstance(annotation, type) and issubclass(annotation, Converter):
        converter = annotation()
        try:
            result = converter.convert(ctx, value)
            if inspect.isawaitable(result):
                result = await result
        except CommandError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise BadArgument(f"{param}: {exc}") from exc
        return result

    if callable(annotation):
        try:
            result = annotation(value)
            if inspect.isawaitable(result):
                result = await result
            return result
        except CommandError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise BadArgument(
                f"{param} could not be converted to {_type_name(annotation)} (got {value!r})"
            ) from exc

    return value


class Converter:
    """Base class for custom argument converters.

    Subclasses implement ``convert(ctx, argument)`` and may raise
    :class:`~rootself.errors.BadArgument` on invalid input.
    """

    def convert(self, ctx: "Context", argument: str) -> Any:  # pragma: no cover - contract
        raise NotImplementedError


# --------------------------------------------------------------------------- #
# Checks and cooldowns
# --------------------------------------------------------------------------- #


def check(predicate: Callable[["Context"], Any]) -> Callable[[Any], Any]:
    """Attach a predicate to a command. May be applied above or below ``@command``."""
    if not callable(predicate):
        raise TypeError("check predicate must be callable")

    def decorator(target: Any) -> Any:
        if isinstance(target, Command):
            target.checks.append(predicate)
            return target
        existing = getattr(target, "__command_checks__", None)
        if existing is None:
            existing = []
            setattr(target, "__command_checks__", existing)
        existing.append(predicate)
        return target

    return decorator


def _owner_id(client: Any) -> Optional[str]:
    configured = getattr(client, "owner_id", None)
    if configured:
        return configured
    user_id = getattr(client, "user_id", None)
    if user_id:
        return user_id
    user = getattr(client, "user", None)
    if user is not None:
        return getattr(user, "id", None)
    return None


def is_owner() -> Callable[[Any], Any]:
    """Only allow the account itself (the normal selfbot case)."""

    async def predicate(ctx: "Context") -> bool:
        owner = _owner_id(ctx.client)
        if owner is None:
            raise CheckFailure("Client user id is not known yet; wait for on_ready")
        if ctx.author_id != owner:
            raise NotOwner()
        return True

    return check(predicate)


def guild_only() -> Callable[[Any], Any]:
    """Only allow commands inside a community channel (Root's equivalent of guild)."""

    async def predicate(ctx: "Context") -> bool:
        if ctx.community_id is None:
            raise GuildOnly()
        return True

    return check(predicate)


def dm_only() -> Callable[[Any], Any]:
    """Only allow commands in direct messages."""

    async def predicate(ctx: "Context") -> bool:
        if ctx.community_id is not None:
            raise DMOnly()
        return True

    return check(predicate)


@dataclass(frozen=True)
class Cooldown:
    rate: int
    per: float
    bucket: str = "user"  # user | channel | guild | community | global


def cooldown(rate: int, per: float, *, bucket: str = "user") -> Callable[[Any], Any]:
    """Limit a command to ``rate`` uses per ``per`` seconds."""
    if rate < 1:
        raise ValueError("cooldown rate must be >= 1")
    if per <= 0:
        raise ValueError("cooldown per must be > 0")
    if bucket not in ("user", "channel", "guild", "community", "global"):
        raise ValueError(f"unknown cooldown bucket: {bucket!r}")
    cd = Cooldown(int(rate), float(per), bucket)

    def decorator(target: Any) -> Any:
        if isinstance(target, Command):
            target.cooldown = cd
            return target
        setattr(target, "__command_cooldown__", cd)
        return target

    return decorator


# --------------------------------------------------------------------------- #
# Context
# --------------------------------------------------------------------------- #


class Context:
    """Passed as the first argument to every command callback."""

    def __init__(
        self,
        *,
        client: Any,
        message: Any,
        prefix: str,
        invoked_with: str,
        command: "Command",
        raw_arguments: str,
    ) -> None:
        self.client = client
        self.message = message
        self.prefix = prefix
        self.invoked_with = invoked_with
        self.command = command
        self.raw_arguments = raw_arguments
        self.args: tuple[Any, ...] = ()
        self.kwargs: dict[str, Any] = {}
        self.parent: Optional[Group] = None

    # -- message shortcuts ------------------------------------------------- #

    @property
    def author(self) -> Any:
        return self.message.author

    @property
    def author_id(self) -> str:
        return self.message.user_id

    @property
    def message_id(self) -> str:
        return self.message.id

    @property
    def channel(self) -> Optional[Channel]:
        return self.message.channel

    @property
    def channel_id(self) -> str:
        return self.message.container_id

    @property
    def community(self) -> Optional[Community]:
        return self.message.community

    @property
    def guild(self) -> Optional[Community]:
        """Root calls them communities; kept as ``guild`` for discord.py parity."""
        return self.message.community

    @property
    def community_id(self) -> Optional[str]:
        return self.message.community_id

    @property
    def guild_id(self) -> Optional[str]:
        return self.message.community_id

    @property
    def clean_prefix(self) -> str:
        return self.prefix

    # -- replies ----------------------------------------------------------- #

    async def send(self, content: str, **kwargs: Any) -> Any:
        return await self.message.send(content, **kwargs)

    async def reply(self, content: str, **kwargs: Any) -> Any:
        return await self.message.reply(content, **kwargs)


# --------------------------------------------------------------------------- #
# Command
# --------------------------------------------------------------------------- #


class Command:
    """A prefix command wrapping an async callback ``(ctx, ...) -> awaitable``."""

    def __init__(
        self,
        callback: Callable[..., Any],
        *,
        name: Optional[str] = None,
        aliases: Iterable[str] = (),
        description: str = "",
        brief: str = "",
        hidden: bool = False,
        enabled: bool = True,
        checks: Iterable[Callable[["Context"], Any]] = (),
        cooldown: Optional[Cooldown] = None,
        parent: Optional["Group"] = None,
        usage: Optional[str] = None,
    ) -> None:
        if not inspect.iscoroutinefunction(callback):
            raise TypeError(f"Command callback {callback!r} must be an async function")
        params = list(inspect.signature(callback).parameters.values())
        if not params:
            raise TypeError(f"Command callback {callback!r} must accept a context argument")
        if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params[1:]):
            raise TypeError("Command callbacks cannot take **kwargs")

        self.callback = callback
        self.name = str(name) if name else callback.__name__
        self.aliases = tuple(str(a) for a in aliases)
        self.description = description or inspect.getdoc(callback) or ""
        self.brief = brief
        self.hidden = bool(hidden)
        self.enabled = bool(enabled)
        self.parent = parent
        self.usage = usage
        self.checks: list[Callable[["Context"], Any]] = [
            *checks,
            *getattr(callback, "__command_checks__", ()),
        ]
        inherited_cooldown = getattr(callback, "__command_cooldown__", None)
        self.cooldown: Optional[Cooldown] = cooldown or inherited_cooldown
        self.on_error: Optional[Callable[..., Any]] = None
        self._cooldown_buckets: dict[Any, deque[float]] = {}

    # -- metadata ---------------------------------------------------------- #

    @property
    def qualified_name(self) -> str:
        if self.parent is not None:
            return f"{self.parent.qualified_name} {self.name}"
        return self.name

    @property
    def full_usage(self) -> str:
        if self.usage:
            return self.usage
        params = list(inspect.signature(self.callback).parameters.values())[1:]
        hints = _safe_hints(self.callback)
        pieces = []
        for p in params:
            if p.kind is inspect.Parameter.VAR_POSITIONAL:
                pieces.append(f"[{p.name}...]")
            elif p.kind is inspect.Parameter.KEYWORD_ONLY:
                label = f"[{p.name}]" if p.default is not _EMPTY else f"<{p.name}>"
                pieces.append(label)
            elif p.default is not _EMPTY:
                pieces.append(f"[{p.name}]")
            else:
                ann = hints.get(p.name, p.annotation)
                label = p.name if ann in (_EMPTY, str) else f"{p.name}:{_type_name(ann)}"
                pieces.append(f"<{label}>")
        return " ".join(pieces)

    def __repr__(self) -> str:
        return f"<{type(self).__name__} name={self.qualified_name!r}>"

    # -- binding / copying -------------------------------------------------- #

    def _bind(self, cog: Any) -> "Command":
        clone = copy.copy(self)
        clone.callback = self.callback.__get__(cog, type(cog))
        clone.checks = list(self.checks)
        clone._cooldown_buckets = {}
        clone.on_error = self.on_error
        return clone

    # -- checks / cooldown -------------------------------------------------- #

    async def _run_checks(self, ctx: Context) -> None:
        for predicate in self.checks:
            result = predicate(ctx)
            if inspect.isawaitable(result):
                result = await result
            if result is False:
                raise CheckFailure(f"Check failed for {self.qualified_name!r}")

    def _cooldown_key(self, ctx: Context) -> Any:
        cd = self.cooldown
        assert cd is not None
        if cd.bucket == "user":
            return ctx.author_id
        if cd.bucket == "channel":
            return ctx.channel_id
        if cd.bucket in ("guild", "community"):
            return ctx.community_id or f"dm:{ctx.channel_id}"
        return "global"

    async def _run_cooldown(self, ctx: Context) -> None:
        cd = self.cooldown
        if cd is None:
            return
        import asyncio

        now = asyncio.get_running_loop().time()
        key = self._cooldown_key(ctx)
        window = self._cooldown_buckets.setdefault(key, deque())
        cutoff = now - cd.per
        while window and window[0] <= cutoff:
            window.popleft()
        if len(window) >= cd.rate:
            retry_after = cd.per - (now - window[0])
            raise CommandOnCooldown(max(0.0, retry_after))
        window.append(now)

    # -- parsing ------------------------------------------------------------ #

    async def _parse_arguments(self, ctx: Context) -> tuple[list[Any], dict[str, Any]]:
        params = list(inspect.signature(self.callback).parameters.values())[1:]
        hints = _safe_hints(self.callback)
        tokens = _tokenize(ctx.raw_arguments)
        pos = 0
        args: list[Any] = []
        kwargs: dict[str, Any] = {}

        for index, param in enumerate(params):
            annotation = hints.get(param.name, param.annotation)
            is_last = index == len(params) - 1
            try:
                if param.kind is inspect.Parameter.VAR_POSITIONAL:
                    for token in tokens[pos:]:
                        args.append(await _convert(ctx, annotation, token.value, param.name))
                    pos = len(tokens)
                    continue

                if param.kind is inspect.Parameter.KEYWORD_ONLY and is_last:
                    remainder = (
                        ctx.raw_arguments[tokens[pos].start :].strip()
                        if pos < len(tokens)
                        else ""
                    )
                    if not remainder:
                        if param.default is not _EMPTY:
                            kwargs[param.name] = param.default
                            continue
                        raise MissingRequiredArgument(param.name)
                    kwargs[param.name] = await _convert(ctx, annotation, remainder, param.name)
                    pos = len(tokens)
                    continue

                if pos < len(tokens):
                    token = tokens[pos]
                    pos += 1
                    value = await _convert(ctx, annotation, token.value, param.name)
                    if param.kind in (
                        inspect.Parameter.KEYWORD_ONLY,
                        inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    ):
                        # Positional-or-keyword supplied positionally stays positional.
                        if param.kind is inspect.Parameter.KEYWORD_ONLY:
                            kwargs[param.name] = value
                        else:
                            args.append(value)
                    else:
                        args.append(value)
                else:
                    if param.default is not _EMPTY:
                        if param.kind is inspect.Parameter.POSITIONAL_ONLY:
                            args.append(param.default)
                        else:
                            kwargs[param.name] = param.default
                    else:
                        raise MissingRequiredArgument(param.name)
            except (BadArgument, MissingRequiredArgument, TooManyArguments):
                raise
            except UserInputError:
                raise

        if pos < len(tokens):
            raise TooManyArguments()
        return args, kwargs

    # -- invocation ---------------------------------------------------------- #

    async def invoke(self, ctx: Context, *, on_before: Optional[Callable[[], Any]] = None) -> Any:
        if not self.enabled:
            raise DisabledCommand()
        await self._run_checks(ctx)
        await self._run_cooldown(ctx)
        args, kwargs = await self._parse_arguments(ctx)
        ctx.args = tuple(args)
        ctx.kwargs = kwargs
        if on_before is not None:
            hook = on_before()
            if inspect.isawaitable(hook):
                await hook
        result = self.callback(ctx, *args, **kwargs)
        if inspect.isawaitable(result):
            return await result
        return result

    def error(self, coroutine: Callable[..., Any]) -> Callable[..., Any]:
        """Register a command-local error handler ``(ctx, error)``."""
        if not inspect.iscoroutinefunction(coroutine) and not callable(coroutine):
            raise TypeError("error handler must be callable")
        self.on_error = coroutine
        return coroutine


class Group(Command):
    """A command that holds subcommands.

    .. code-block:: python

        @bot.group()
        async def tag(ctx): ...

        @tag.command(name="create")
        async def tag_create(ctx, *, name: str): ...
    """

    def __init__(
        self,
        callback: Callable[..., Any],
        *,
        invoke_without_command: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(callback, **kwargs)
        self.invoke_without_command = bool(invoke_without_command)
        self._subcommands: dict[str, "Command"] = {}

    @property
    def commands(self) -> dict[str, "Command"]:
        return dict(self._subcommands)

    def add_command(self, command: "Command", *, name: Optional[str] = None) -> None:
        if not isinstance(command, Command):
            raise TypeError("expected a Command")
        if name is not None:
            command.name = str(name)
        command.parent = self
        for key in (command.name, *command.aliases):
            folded = key.casefold()
            if folded in self._subcommands:
                raise ValueError(f"Subcommand name already registered: {key!r}")
            self._subcommands[folded] = command

    def remove_command(self, name: str) -> Optional["Command"]:
        command = self._subcommands.get(name.casefold())
        if command is None:
            return None
        for key in (command.name, *command.aliases):
            folded = key.casefold()
            if self._subcommands.get(folded) is command:
                del self._subcommands[folded]
        return command

    def get_command(self, name: str) -> Optional["Command"]:
        folded = name.casefold()
        command = self._subcommands.get(folded)
        if command is not None:
            return command
        parts = folded.split()
        if len(parts) > 1:
            first = self._subcommands.get(parts[0])
            if isinstance(first, Group):
                return first.get_command(" ".join(parts[1:]))
        return None

    def command(self, name: Optional[str] = None, **kwargs: Any) -> Callable[[Callable[..., Any]], "Command"]:
        resolved_name = None if callable(name) and not isinstance(name, str) else name

        def decorator(func: Callable[..., Any]) -> "Command":
            cmd = Command(func, name=resolved_name, parent=self, **kwargs)
            self.add_command(cmd)
            return cmd

        if callable(name) and not isinstance(name, str):
            return decorator(name)  # type: ignore[arg-type,return-value]
        return decorator

    def group(self, name: Optional[str] = None, **kwargs: Any) -> Callable[[Callable[..., Any]], "Command"]:
        resolved_name = None if callable(name) and not isinstance(name, str) else name

        def decorator(func: Callable[..., Any]) -> "Command":
            cmd = Group(func, name=resolved_name, parent=self, **kwargs)
            self.add_command(cmd)
            return cmd

        if callable(name) and not isinstance(name, str):
            return decorator(name)  # type: ignore[arg-type,return-value]
        return decorator

    def _bind(self, cog: Any) -> "Group":
        clone = super()._bind(cog)
        clone._subcommands = {}
        for sub in set(self._subcommands.values()):
            bound_sub = sub._bind(cog)
            bound_sub.parent = clone
            for key in (bound_sub.name, *bound_sub.aliases):
                clone._subcommands[key.casefold()] = bound_sub
        return clone  # type: ignore[return-value]


# --------------------------------------------------------------------------- #
# Module level decorators (used inside cogs)
# --------------------------------------------------------------------------- #


def command(name: Optional[str] = None, **kwargs: Any) -> Callable[[Callable[..., Any]], Command]:
    """Create a standalone :class:`Command` for later ``bot.add_command`` / cogs."""
    resolved_name = None if callable(name) and not isinstance(name, str) else name

    def decorator(func: Callable[..., Any]) -> Command:
        return Command(func, name=resolved_name, **kwargs)

    if callable(name) and not isinstance(name, str):
        return decorator(name)  # type: ignore[arg-type,return-value]
    return decorator


def group(name: Optional[str] = None, **kwargs: Any) -> Callable[[Callable[..., Any]], Group]:
    """Create a standalone :class:`Group`."""
    resolved_name = None if callable(name) and not isinstance(name, str) else name

    def decorator(func: Callable[..., Any]) -> Group:
        return Group(func, name=resolved_name, **kwargs)

    if callable(name) and not isinstance(name, str):
        return decorator(name)  # type: ignore[arg-type,return-value]
    return decorator


# --------------------------------------------------------------------------- #
# Cog
# --------------------------------------------------------------------------- #


class Cog:
    """A collection of commands and listeners added with ``await bot.add_cog``.

    Any :class:`Command` class attribute becomes a command; methods decorated
    with :meth:`Cog.listener` become event listeners.
    """

    __cog_name__: Optional[str] = None

    @property
    def qualified_name(self) -> str:
        return self.__cog_name__ or type(self).__name__

    async def cog_load(self) -> None:
        """Called when the cog is added. Override as needed."""

    async def cog_unload(self) -> None:
        """Called when the cog is removed. Override as needed."""

    @staticmethod
    def listener(name: Optional[str] = None) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            if not inspect.iscoroutinefunction(func):
                raise TypeError("Cog listener must be an async function")
            event_name = name or func.__name__
            if event_name.startswith("on_"):
                event_name = event_name[3:]
            setattr(func, "__cog_listener_name__", event_name)
            return func

        return decorator

    # -- internals used by Bot ---------------------------------------------- #

    def _cog_commands(self) -> list[Command]:
        found: dict[str, Command] = {}
        for cls in reversed(type(self).__mro__):
            for attr_name, attr in cls.__dict__.items():
                if isinstance(attr, Command) and attr.parent is None:
                    # Subcommands (parent set) are registered by their group.
                    found[attr_name] = attr
        return list(found.values())

    def _cog_listeners(self) -> list[tuple[str, Callable[..., Any]]]:
        found: dict[str, tuple[str, Callable[..., Any]]] = {}
        for cls in reversed(type(self).__mro__):
            for attr_name, attr in cls.__dict__.items():
                event_name = getattr(attr, "__cog_listener_name__", None)
                if event_name is not None:
                    bound = attr.__get__(self, type(self))
                    found[attr_name] = (event_name, bound)
        return list(found.values())
