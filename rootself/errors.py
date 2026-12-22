"""Exceptions raised by the rootself command framework."""

from __future__ import annotations

from rootpy.exceptions import RootError


class RootSelfError(RootError):
    """Base class for every error raised by rootself itself."""


class CommandError(RootSelfError):
    """Raised when a prefix command cannot be processed.

    Handler exceptions raised inside a command callback are passed through
    unchanged to ``on_command_error`` -- they are not wrapped in this class.
    """


class CommandNotFound(CommandError):
    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"Command {name!r} is not registered")


class UserInputError(CommandError):
    """Bad arguments supplied by the person who invoked the command."""


class MissingRequiredArgument(UserInputError):
    def __init__(self, param: str) -> None:
        self.param = param
        super().__init__(f"Missing required argument: {param}")


class TooManyArguments(UserInputError):
    def __init__(self) -> None:
        super().__init__("Too many arguments passed to the command")


class BadArgument(UserInputError):
    """An argument could not be converted to the annotated type."""


class CheckFailure(CommandError):
    """A command check or cooldown rejected the invocation."""


class NotOwner(CheckFailure):
    def __init__(self) -> None:
        super().__init__("This command can only be run from the account itself")


class GuildOnly(CheckFailure):
    """Named for discord.py parity: on Root a guild is a community."""

    def __init__(self) -> None:
        super().__init__("This command can only be used inside a community channel")


# Alias under Root's own vocabulary.
CommunityOnly = GuildOnly


class DMOnly(CheckFailure):
    def __init__(self) -> None:
        super().__init__("This command can only be used in a direct message")


class DisabledCommand(CommandError):
    def __init__(self) -> None:
        super().__init__("This command is disabled")


class CommandOnCooldown(CheckFailure):
    def __init__(self, retry_after: float) -> None:
        self.retry_after = float(retry_after)
        super().__init__(f"On cooldown, retry after {self.retry_after:.2f}s")


class CommandInvokeError(CommandError):
    """Wraps an exception raised inside a command callback.

    The original exception is available as :attr:`original`.
    """

    def __init__(self, original: BaseException) -> None:
        self.original = original
        super().__init__(f"{type(original).__name__}: {original}")


class ExtensionError(RootSelfError):
    """Reserved for cog/extension loading failures."""


class CogNotFound(ExtensionError):
    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"Cog {name!r} is not loaded")
