# rootself

A **discord.py-self style** framework for [Root](https://rootapp.com) accounts.
It drives your own account with a user token: events, prefix commands, groups,
cogs, checks, cooldowns and automatic community attachment — over the Root
gateway — while staying a real `rootpy.RootClient` underneath so every rootpy
service (`messages`, `community`, `direct_messages`, `friends`, ...) is still
one attribute away.

Unofficial. Not affiliated with or endorsed by Root.

https://rootapp.gg/ADNIJXASgQqEb_Uzxkyxrw

## Install

From GitHub:

```bash
pip install git+https://github.com/whosjvz/rootself.git
```

Or from a clone:

```bash
git clone https://github.com/whosjvz/rootself.git
cd rootself
python -m venv .venv
source .venv/bin/activate
pip install -e .
```

Requires Python 3.10+. The protocol layer is
[`rootpy-client`](https://pypi.org/project/rootpy-client/) (MIT), installed
automatically.

## Get your token

1. Open Root in a browser (`https://web.rootapp.com`) or the desktop app.
2. Open DevTools → **Network** tab (desktop app: View → Toggle Developer Tools).
3. Click around Root so requests appear, then pick any request to
   `api.rootapp.com`.
4. In the request headers, find `Authorization: Bearer <token>`. Copy only
   `<token>` — the string after `Bearer `, without the word "Bearer".

Put it in an environment variable and keep it out of source control:

```bash
export ROOT_TOKEN='paste-token-here'
```

This is the account's client token, not your password. Anyone holding it can
act as you — treat it like a session cookie and never commit it.

**One account, one live connection.** Root's hub allows a single gateway
session per account. If the bot and the Root web app (or desktop/mobile) are
open on the same account at once, they kick each other with
`4016 ForcedDisconnect`. Pick one:

* close Root in every other client while the bot runs, or
* let the example bot drive itself from its **local console** (on by default
  in a terminal), or
* run the bot on a second account and chat from your main one.

## Quick start

```python
from rootself import Bot

bot = Bot(command_prefix="!", token="YOUR_ROOT_TOKEN")


@bot.event
async def on_ready():
    print("online as", bot.user_id)


@bot.event
async def on_message(message):
    if message.content == "hello":
        await message.reply("hi")


@bot.command()
async def ping(ctx):
    await ctx.reply("pong")


if __name__ == "__main__":
    bot.run()
```

## Example bot

[examples/example_bot.py](examples/example_bot.py) is a fuller tour: commands,
converters, checks, cooldown, a group, a `Cog`, `wait_for()`, channel
creation/deletion and a local console.

```bash
export ROOT_TOKEN='paste-token-here'
python examples/example_bot.py            # prefix "!"
python examples/example_bot.py --prefix "?"
```

Commands it ships with: `!help [command]`, `!ping`, `!echo [times] <text>`,
`!editme <text>`, `!whois <user mention or id>`, `!channelinfo [channel]`,
`!history [limit]`, `!guess [timeout]`, `!dm <user> <text>` (owner),
`!logout` (owner), `!tag create|list|get|delete`, `!nuke`, plus the `Stats` cog
with `!stats` and `!recent [limit]`.

### Local console (no second client)

When `example_bot.py` runs in a terminal, it reads lines from stdin and sends
them into a Root channel **on the bot's own connection**, so you can trigger
commands while Root's web app is closed. Messages the bot sends and messages
from other people are printed in the terminal.

```
/channels              list text channels across held communities
/channel <n|id|text>   choose where to send
/where                 show the current channel
/status                connection summary
/help                  console commands
/quit                  stop the bot
```

`/channels` marks each channel `[post]`, `[no post]` or `[post?]` from the
account's role permissions, and the console prefers a `[post]` channel by
default.

Flags: `--no-console` disables it; `--console` forces it on even when stdin
is not a TTY; `--verbose` shows rootpy/httpx INFO logs.

Note: `!guess` (which waits for a message from *another* user) will time out in
console-only mode, since every message is from the bot's account.

## What you get

### Events (`@bot.event`, `@bot.listen`, `client.add_listener`)

| event | handler receives |
|---|---|
| `on_ready` | no args, or the rootpy `ReadyEvent` if the handler declares a parameter |
| `on_message` | `Message` (only `CREATE`; wrapped with `.channel`, `.community`/`.guild`, `.send`, `.reply`, `.edit`, `.delete`, `.react`, `.pin`, ...) |
| `on_message_edit` | `Message` |
| `on_message_delete` | `Message` |
| `on_command` | `Context` |
| `on_command_completion` | `Context` |
| `on_command_error` | `(ctx, error)` |
| `on_error` | `(event_name, exception)` for exceptions raised inside event handlers |
| any other rootpy event | passed through untouched: `channel`, `community`, `community_leave`, `channel_deleted`, `community_deleted`, typed events (`member_join`, ...), raw `packet` |

`await bot.wait_for("message", check=lambda m: ..., timeout=5)` works with the
same event names (message payload is the `Message`).

### Commands

```python
from rootself import Bot, commands

bot = Bot(command_prefix="!", token=TOKEN)


@bot.command(name="echo", aliases=("say",), description="Repeat text")
async def echo(ctx, times: int = 1, *, text: str):
    for _ in range(times):
        await ctx.send(text)


@bot.command()
@commands.is_owner()
async def secret(ctx):
    await ctx.reply("owner only")


@bot.command()
@commands.cooldown(1, 5, bucket="user")
async def ping(ctx):
    await ctx.reply("pong")
```

* `command_prefix`: string, list of strings (longest match wins), or
  `(bot, message) -> str | None` (sync or async).
* Argument parsing: quoted strings, single-token positional args, `*args`
  tuple, and a trailing keyword-only parameter (`*, text: str`) that consumes
  the raw remainder of the line with spacing intact.
* Converters: `str`, `int`, `float`, `bool`, `User` (mention or user ID),
  `Channel` (mention or channel ID), `Community`, `Optional[...]` / `A | B`
  unions, any class with `convert(ctx, argument)`, or `Converter` subclass.
  Failures raise `BadArgument`.
* Checks: `is_owner()`, `guild_only()` (`CommunityOnly` alias), `dm_only()`,
  `cooldown(rate, per, bucket="user"|"channel"|"guild"|"community"|"global")`.
* Errors go to the command-local `@cmd.error` handler if defined, otherwise
  to `on_command_error(ctx, error)` handlers. Exceptions raised inside the
  callback arrive wrapped as `CommandInvokeError` with `.original`.
* Unknown prefix words are ignored silently (selfbot-friendly). An unknown
  subcommand of a known group reports `CommandNotFound` through
  `on_command_error`.
* `case_insensitive=True` is the default; `self_bot=True` is accepted for
  drop-in parity with `discord.py-self`.

### Groups

```python
@bot.group()
async def tag(ctx):
    """Base group callback (only runs with invoke_without_command=True)."""


@tag.command(name="create")
async def tag_create(ctx, *, name: str):
    await ctx.send(f"created {name}")


@tag.command(name="list")
async def tag_list(ctx):
    await ctx.send("tags: ...")
```

Use `@bot.group(invoke_without_command=True)` if the base command should also
run when no subcommand matches. `bot.get_command("tag create")` resolves
qualified paths too.

### Cogs

```python
from rootself import Bot, Cog, commands

class Greeter(Cog):
    def __init__(self, bot: Bot):
        self.bot = bot

    async def cog_load(self):
        print("Greeter loaded")

    async def cog_unload(self):
        print("Greeter removed")

    @commands.command()
    async def greet(self, ctx, name: str = "friend"):
        await ctx.reply(f"hello {name}")

    @commands.Cog.listener()
    async def on_message(self, message):
        if "root" in message.content.lower():
            await message.react("👋")


async def setup_hook():
    await bot.add_cog(Greeter(bot))
```

`await bot.remove_cog("Greeter")` unregisters every command and listener the
cog added and calls `cog_unload()`.

### Extensions

`await bot.load_extension("pkg.mod")` imports the module and calls its
`setup(bot)` (sync or async). `await bot.unload_extension("pkg.mod")` removes
everything that `setup` added (cogs, commands, listeners) and calls an
optional `teardown(bot)`.

### Community attachment (important Root quirk)

Root delivers **no packets for a community** until the connection sends
`CommunityAttach` for it, and an attach is dropped every time the gateway
recycles. `rootself` handles this:

* On `ready`, every community the account is in is held attached
  (`auto_attach=True`, the default). Because the hub recycles the socket every
  few seconds, rootself re-sends `CommunityAttach` for held communities on
  every fresh socket, not just on a full connection drop.
* Direct messages and mentions arrive without attaching.
* Disable with `Bot(..., auto_attach=False)` and manage it yourself via
  `await bot.attach_all()` / `await bot.detach_all()`.

### Messages

`on_message` receives a `rootself.Message` (subclass of `rootpy.models.Message`):

| attribute / method | meaning |
|---|---|
| `message.content`, `message.id`, `message.user_id`, `message.author` | inherited from rootpy |
| `message.channel` | `Channel` when the container is a cached community channel, else `None` |
| `message.community` / `message.guild` | `Community` for community messages, `None` for DMs |
| `message.is_dm` | inherited; `True` when `community_id` is `None` |
| `await message.send(text)` | new message in the same channel |
| `await message.reply(text)` | reply quoting this message |
| `await message.edit(text)` / `delete()` / `react(emoji)` / `pin()` | inherited from rootpy |

`MessageSendResult` returned by `send`/`reply` carries `.id`, `.container_id`,
`.community_id`, `.content`.

### Everything rootpy offers

Because `Bot` subclasses `rootpy.RootClient`, all of its attributes work:

```python
await bot.messages.send(channel_id, "hello", community_id=community_id)
await bot.messages.edit_message(message, "edited")
await bot.messages.history(channel_id, community_id=community_id, limit=50)
await bot.friends.list()
await bot.community.list()
```

## Error classes

All in `rootself.errors` (re-exported from `rootself`):

`RootSelfError` → `CommandError`, `ExtensionError`
`CommandError` → `CommandNotFound`, `CommandInvokeError`, `DisabledCommand`,
`UserInputError` (`MissingRequiredArgument`, `TooManyArguments`, `BadArgument`),
`CheckFailure` (`NotOwner`, `GuildOnly`/`CommunityOnly`, `DMOnly`,
`CommandOnCooldown`).

## Layout

```
rootself/
  __init__.py     exports
  client.py       Client, Message wrapper, event dispatch, auto attach
  commands.py     Command, Group, Cog, Context, converters, checks, cooldown
  bot.py          Bot: prefix handling, dispatch, cogs, extensions
  errors.py       error hierarchy
examples/
  example_bot.py  fuller bot + local console
```

## Notes and limits

* Membership attach is visible to other members (Root broadcasts attach
  presence); holding every community is what makes channel messages arrive.
* The hub is a resync-cycle gateway (sends a batch, closes 1000, expects
  reconnect). Reconnect logic, sequence cursor, ping and backoff live in
  rootpy's `Gateway` and are used as-is.
* Unknown prefix words are ignored; if you want `CommandNotFound` on them,
  wrap `process_commands` or add your own check in `on_message`.
* `self_bot` is stored only; there is no bot-vs-user distinction on Root.
* Running several accounts in one process: create one `Bot` per account and
  run them in one event loop (`asyncio.gather(bot1.start(t1), bot2.start(t2))`)
  — rootpy's `MultiClientHost` is also available directly.
