"""Event-driven Root user client with a discord.py-self shaped API.

:class:`Client` wraps :class:`rootpy.RootClient` -- it subclasses it, so every
rootpy service (``messages``, ``community``, ``direct_messages``, ``friends``,
...) is still available -- and adds:

* ``@client.event`` handlers that receive Discord-style objects
  (``on_message(message)``, ``on_ready()``).
* Multiple listeners via ``@client.listen`` / ``client.add_listener``.
* ``await client.wait_for("message", check=..., timeout=...)``.
* Automatic attachment to every community the account is in, re-attached on
  every gateway reconnect, so channel messages actually arrive.
* ``client.run(token)`` / ``await client.start(token)``.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, fields, replace
from typing import Any, Callable, Optional

from rootpy import RootClient
from rootpy.events import MessageAction, MessageEvent, ReadyEvent
from rootpy.models import Channel, Community, Message as RootMessage

log = logging.getLogger("rootself")

__all__ = ["Client", "Message", "wrap_message"]


@dataclass(frozen=True)
class Message(RootMessage):
    """A Root message with Discord-style conveniences.

    Everything on :class:`rootpy.models.Message` is inherited: ``reply``,
    ``edit``, ``delete``, ``react``, ``pin``, ``attachments``, ``author``.
    Added here: :attr:`channel`, :attr:`community` / :attr:`guild`, an alias
    :meth:`send` for sending a new message in the same channel.
    """

    @property
    def channel(self) -> Optional[Channel]:
        """The channel this message landed in, when it is a community channel."""
        if self._client is None:
            return None
        try:
            channel = self._client.get_channel(self.container_id)
        except (ValueError, TypeError):
            channel = None
        if channel is not None:
            return channel
        channels = getattr(self._client, "channels", None)
        if isinstance(channels, dict):
            return channels.get(self.container_id)
        return None

    @property
    def community(self) -> Optional[Community]:
        """The community this message belongs to, or ``None`` for a DM."""
        if not self.community_id or self._client is None:
            return None
        getter = getattr(self._client, "get_community", None)
        if getter is not None:
            try:
                return getter(self.community_id)
            except (ValueError, TypeError):
                pass
        communities = getattr(self._client, "communities", None)
        if isinstance(communities, dict):
            return communities.get(self.community_id)
        return None

    @property
    def guild(self) -> Optional[Community]:
        """Alias for :attr:`community` (discord.py naming)."""
        return self.community

    @property
    def author_name(self) -> str:
        user = self.author
        return getattr(user, "username", None) or user.id

    async def send(self, content: str, **kwargs: Any) -> Any:
        """Send a new, non-reply message to this message's channel."""
        return await self.send_to_channel(content, **kwargs)

    async def reply(self, content: str, **kwargs: Any) -> Any:  # type: ignore[override]
        """Reply to this message. Inherited from rootpy; kept for clarity."""
        return await self._require_service().send(
            self.container_id,
            content,
            community_id=self.community_id,
            parent_message_ids=[self.id],
            **kwargs,
        )


def wrap_message(message: RootMessage) -> Message:
    """Return ``message`` as a :class:`rootself.Message`."""
    if isinstance(message, Message):
        return message
    values = {f.name: getattr(message, f.name) for f in fields(message) if f.init}
    return Message(**values)


class Client(RootClient):
    """Discord.py-self style event client for one Root account.

    Parameters mirror rootpy's ``RootClient``; the extras are:

    command_prefix
        Prefix string, list of prefixes, or ``(client, message) -> prefix``.
    auto_attach
        Attach (and keep attached across reconnects) to every community the
        account belongs to as soon as the gateway is ready. Without this Root
        sends no channel packets at all. Defaults to ``True``.
    """

    def __init__(
        self,
        *,
        token: Optional[str] = None,
        command_prefix: Any = "!",
        auto_attach: bool = True,
        **kwargs: Any,
    ) -> None:
        super().__init__(token=token, command_prefix=command_prefix, **kwargs)
        self.auto_attach = bool(auto_attach)
        self.command_prefix = command_prefix

        self._self_events: dict[str, Callable[..., Any]] = {}
        self._self_listeners: dict[str, list[Callable[..., Any]]] = {}
        self._self_waiters: list[tuple[str, Optional[Callable[[Any], bool]], asyncio.Future[Any]]] = []
        self._self_seen_ids: set[str] = set()
        self._self_seen_order: deque[str] = deque()
        self._held_ids: set[str] = set()
        self._reattach_task: Optional[asyncio.Task[Any]] = None

    # ------------------------------------------------------------------ #
    # Event registration
    # ------------------------------------------------------------------ #

    def event(self, coro: Callable[..., Any]) -> Callable[..., Any]:
        """Register the handler for an event, discord.py style.

        .. code-block:: python

            @bot.event
            async def on_ready(): ...

            @bot.event
            async def on_message(message): ...

        The handler name must start with ``on_``. Re-registering the same
        event replaces the previous handler.
        """
        if not inspect.iscoroutinefunction(coro):
            raise TypeError("event handler must be an async function")
        if not coro.__name__.startswith("on_"):
            raise TypeError("event handler names must start with 'on_'")
        self._self_events[coro.__name__[3:]] = coro
        return coro

    def listen(self, name: Optional[str] = None) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Decorator alternative to :meth:`add_listener` (multiple handlers allowed)."""

        def decorator(coro: Callable[..., Any]) -> Callable[..., Any]:
            self.add_listener(coro, name=name)
            return coro

        return decorator

    def add_listener(self, coro_or_event: Any, maybe_coro: Any = None, *, name: Optional[str] = None) -> Any:
        """Register an additional event handler.

        Discord.py style::

            bot.add_listener(on_my_event, name="message")

        The rootpy style ``bot.add_listener("message", handler)`` is also
        accepted and routed to rootpy's raw-event listener registry, so
        rootpy helpers (``UnreadReader``, ``PresenceWatch``) keep working.
        """
        # rootpy-style: add_listener("event_name", coroutine)
        if isinstance(coro_or_event, str):
            if maybe_coro is None:
                raise TypeError("add_listener(name, coroutine) requires a coroutine")
            return super().add_listener(coro_or_event, maybe_coro)

        coro = coro_or_event
        if not inspect.iscoroutinefunction(coro):
            raise TypeError("listener must be an async function")
        event_name = name or coro.__name__
        if event_name.startswith("on_"):
            event_name = event_name[3:]
        self._self_listeners.setdefault(event_name, []).append(coro)
        return coro

    def remove_listener(self, coro_or_event: Any, maybe_coro: Any = None, *, name: Optional[str] = None) -> None:
        """Remove a handler registered with :meth:`add_listener`."""
        if isinstance(coro_or_event, str):
            if maybe_coro is None:
                raise TypeError("remove_listener(name, coroutine) requires a coroutine")
            super().remove_listener(coro_or_event, maybe_coro)
            return

        coro = coro_or_event
        event_name = name or coro.__name__
        if event_name.startswith("on_"):
            event_name = event_name[3:]
        listeners = self._self_listeners.get(event_name)
        if listeners and coro in listeners:
            listeners.remove(coro)

    async def wait_for(
        self,
        event: str,
        *,
        check: Optional[Callable[[Any], bool]] = None,
        timeout: Optional[float] = None,
    ) -> Any:
        """Wait for a single event that satisfies ``check``.

        ``event`` may be given with or without the ``on_`` prefix. Returns
        the event payload (the :class:`Message` for ``"message"``). Raises
        :class:`asyncio.TimeoutError` if ``timeout`` elapses first.
        """
        event_name = event[3:] if event.startswith("on_") else event
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        entry = (event_name, check, future)
        self._self_waiters.append(entry)
        try:
            if timeout is None:
                return await future
            return await asyncio.wait_for(future, timeout)
        finally:
            try:
                self._self_waiters.remove(entry)
            except ValueError:
                pass

    # ------------------------------------------------------------------ #
    # Event dispatch
    # ------------------------------------------------------------------ #

    def _resolve_waiters(self, event_name: str, payload: Any) -> None:
        if not self._self_waiters:
            return
        remaining = []
        for name, check, future in self._self_waiters:
            if future.done() or name != event_name:
                remaining.append((name, check, future))
                continue
            try:
                matched = True if check is None else bool(check(payload))
            except Exception:  # noqa: BLE001 - a broken check never resolves the waiter
                matched = False
            if matched:
                future.set_result(payload)
            else:
                remaining.append((name, check, future))
        self._self_waiters = remaining

    @staticmethod
    def _accepts_argument(handler: Callable[..., Any]) -> bool:
        try:
            sig = inspect.signature(handler)
        except (TypeError, ValueError):
            return True
        params = list(sig.parameters.values())
        return bool(params)

    async def _invoke_self_handler(
        self,
        event_name: str,
        handler: Callable[..., Any],
        args: tuple[Any, ...],
    ) -> None:
        try:
            if event_name == "ready" and not self._accepts_argument(handler):
                result = handler()
            else:
                result = handler(*args)
            if inspect.isawaitable(result):
                await result
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - route to on_error, never kill the gateway
            await self._handle_event_error(event_name, exc)

    async def _handle_event_error(self, event_name: str, exc: BaseException) -> None:
        error_handler = self._self_events.get("error")
        if error_handler is not None:
            try:
                result = error_handler(event_name, exc)
                if inspect.isawaitable(result):
                    await result
                return
            except Exception:  # noqa: BLE001
                log.exception("error handler raised while handling %s", event_name)
        log.error("unhandled exception in on_%s", event_name, exc_info=exc)

    async def _fire(self, event_name: str, *args: Any, background: bool = False) -> None:
        self._resolve_waiters(event_name, args[0] if args else None)
        handlers: list[Callable[..., Any]] = []
        primary = self._self_events.get(event_name)
        if primary is not None:
            handlers.append(primary)
        handlers.extend(tuple(self._self_listeners.get(event_name, ())))
        if not handlers:
            return
        for handler in handlers:
            coro = self._invoke_self_handler(event_name, handler, args)
            if background:
                self._spawn_background(coro, label=f"on_{event_name}")
            else:
                await coro

    async def dispatch(self, name: str, event: object) -> None:
        if name == "message" and isinstance(event, MessageEvent):
            wrapped = wrap_message(event.message)
            if event.action is MessageAction.CREATE and wrapped.id:
                if wrapped.id in self._self_seen_ids:
                    return
                self._self_seen_ids.add(wrapped.id)
                self._self_seen_order.append(wrapped.id)
                if len(self._self_seen_order) > 5000:
                    stale = self._self_seen_order.popleft()
                    self._self_seen_ids.discard(stale)

            # Let rootpy update its caches, typed events and raw listeners.
            await super().dispatch(name, replace(event, message=wrapped))

            message = replace(wrapped, _service=self.messages, _client=self)
            if event.action is MessageAction.CREATE:
                await self._fire("message", message, background=True)
            elif event.action is MessageAction.EDIT:
                await self._fire("message_edit", message, background=True)
            elif event.action is MessageAction.DELETE:
                await self._fire("message_delete", message, background=True)
            return

        if name == "ready":
            await super().dispatch(name, event)
            if self.auto_attach:
                try:
                    await self.attach_all()
                except Exception:  # noqa: BLE001 - attach failure must not kill ready
                    log.exception("auto attach failed")
            await self._fire("ready", event)
            return

        await super().dispatch(name, event)
        await self._fire(name, event)

    # ------------------------------------------------------------------ #
    # Community attachment
    # ------------------------------------------------------------------ #

    async def attach_all(self) -> list[str]:
        """Hold every community this account is in; returns the held ids.

        Safe to call more than once -- communities already held are skipped.
        """
        communities = await self.community.list(refresh=False)
        if not communities:
            # Cache may not have been preloaded (preload_caches=False).
            communities = await self.community.list(refresh=True)
        held: list[str] = []
        for community in communities:
            community_id = community.id
            if community_id in self._held_ids:
                held.append(community_id)
                continue
            try:
                await self.community.hold(community_id)
            except Exception:  # noqa: BLE001 - one bad community must not stop the rest
                log.exception("could not attach to community %s", community_id)
                continue
            self._held_ids.add(community_id)
            held.append(community_id)
        return held

    async def _reattach_held(self) -> None:
        """Re-send CommunityAttach for every held community on a fresh socket.

        Root attaches decay with the hub connection. The gateway recycles the
        socket every few seconds (close 1000 + resume), so an attach made once
        on ``ready`` silently expires. This runs after each new socket opens.
        """
        held = tuple(self._held_ids)
        for community_id in held:
            try:
                await self.community_service.attach(community_id)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - one community must not stop the rest
                log.debug("re-attach %s failed", community_id, exc_info=True)

    def _install_reattach_hook(self) -> None:
        """Wrap the gateway's socket opener so held attaches survive resyncs."""
        gateway = self.gateway
        if gateway is None or getattr(gateway, "_rootself_hooked", False):
            return
        original_open = gateway._open_websocket
        client = self

        def wrapped_open(url: str, headers: dict) -> Any:
            inner = original_open(url, headers)

            @asynccontextmanager
            async def opened():
                async with inner as websocket:
                    if client._held_ids:
                        task = client._reattach_task
                        if task is None or task.done():
                            client._reattach_task = asyncio.create_task(
                                client._reattach_held(),
                                name="rootself-reattach",
                            )
                    yield websocket

            return opened()

        gateway._open_websocket = wrapped_open  # type: ignore[method-assign]
        gateway._rootself_hooked = True

    async def connect(self, *, announce_device: bool = True) -> None:
        await super().connect(announce_device=announce_device)
        self._install_reattach_hook()

    async def detach_all(self) -> None:
        """Release every community held by :meth:`attach_all`."""
        for community_id in list(self._held_ids):
            try:
                await self.community.release(community_id)
            except Exception:  # noqa: BLE001
                log.debug("detach %s failed", community_id, exc_info=True)
            self._held_ids.discard(community_id)

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    def _resolve_token(self, token: Optional[str]) -> str:
        resolved = token or self.token or os.environ.get("ROOT_TOKEN")
        if not resolved:
            raise ValueError(
                "No Root account token. Pass token=..., call login_token(), "
                "or set the ROOT_TOKEN environment variable."
            )
        return resolved.strip()

    async def setup_hook(self) -> None:
        """Override to run setup (add cogs, load extensions) before connecting."""

    async def start(self, token: Optional[str] = None, *, device_id: Optional[str] = None) -> None:
        """Log in, run :meth:`setup_hook`, connect the gateway and block.

        Equivalent to discord.py's ``await bot.start(TOKEN)``: returns only
        when :meth:`close` is called or the gateway gives up.
        """
        resolved = self._resolve_token(token)
        await self.login_token(resolved, device_id=device_id)
        try:
            await self.setup_hook()
            await self.connect()
            gateway = self.gateway
            if gateway is not None:
                await gateway.wait_closed()
        finally:
            await self.close()

    def run(self, token: Optional[str] = None, *, device_id: Optional[str] = None) -> None:
        """Blocking entry point: ``bot.run(TOKEN)``."""
        try:
            asyncio.run(self.start(token, device_id=device_id))
        except KeyboardInterrupt:
            log.info("shutting down")

    async def close(self) -> None:
        # Cancel pending wait_for futures so no caller hangs past shutdown.
        for _name, _check, future in list(self._self_waiters):
            if not future.done():
                future.cancel()
        self._self_waiters.clear()
        task, self._reattach_task = self._reattach_task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        await self.detach_all()
        await super().close()
