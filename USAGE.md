# Usage guide

How to use `tf2-gc` from Python and from the command line. For installation, see the [README](README.md).

> **Crafting cannot be undone.** Logging in and reading the backpack (`list`, `plan`) have been checked on live Steam.
> `craft`, `craft-items`, `smelt` and `sort` have only been tested against a fake Game Coordinator (GC) so far.
> Start with items you can afford to lose.

- [How it works](#how-it-works)
- [Logging in](#logging-in)
- [Reading the backpack](#reading-the-backpack)
- [Crafting](#crafting)
- [Smelting metal](#smelting-metal)
- [Sorting](#sorting)
- [Killstreak fabricators](#killstreak-fabricators)
- [Item protection](#item-protection)
- [Errors](#errors)
- [Command line](#command-line)

## How it works

You write an async function that takes a `client` (called `job` here) and pass it to `tf2_gc.session()`. The library logs in
to Steam, waits for your backpack, runs `job`, logs out and returns whatever `job` returned.

```python
import asyncio
import tf2_gc

async def job(client):
    return len(client.items)

count = asyncio.run(tf2_gc.session(job, "username", "password", session_file="steam.token"))
print(count)
```

Inside a program that is already async, use `await tf2_gc.session(...)` instead of `asyncio.run(...)`.

TF2 does not need to be running or installed.

## Logging in

| You have | Call |
|---|---|
| Username and password | `session(job, "username", "password")` |
| The same, but only want to log in once | `session(job, "username", "password", session_file="steam.token")` |
| A session file from an earlier login | `session(job, session_file="steam.token")` |
| A Steam client refresh token | `session(job, refresh_token="...")` |

**Steam Guard.** By default, the code is read from the console: type it when `>>>` appears. To supply it yourself, pass
one of these to `session()`:

- `guard_code`: an async function without arguments that returns the code as a string;
- `shared_secret`: your authenticator's secret, so that codes are generated automatically.

**Session file.** It is created after a successful password login. It gives full access to your account: do not share it
or commit it to git. Use a separate file for each account. To log out on this computer, delete the file.

Do not put a real password in your source code. Read it from an environment variable or ask for it with `getpass`.

## Reading the backpack

`client.items` is a dictionary of `item ID -> item`. The GC keeps it up to date while the session is open.

```python
async def count_refined(client):
    return sum(item.def_index == 5002 for item in client.items.values())
```

Useful item fields:

| Field | Meaning |
|---|---|
| `id` | the item's unique ID, used in every call below |
| `def_index` | the item type, for example 5000 scrap, 5001 reclaimed, 5002 refined |
| `quality` | 6 is Unique, 11 is Strange, 5 is Unusual |
| `attribute` | list of attributes, such as paint or killstreak tier |

An item can get a new ID when it changes, so take IDs from `client.items` rather than storing them for long.

## Crafting

```python
async def craft_scrap(client):
    return await client.craft([111, 222], recipe=3)
```

`craft()` returns a list with the IDs of the new items. Replace `111` and `222` with item IDs from your backpack.

| `recipe` | Result |
|---|---|
| `-2` (default) | the GC picks the recipe |
| `3` | 2 weapons of the same class -> 1 scrap |
| `4` | 3 scrap -> 1 reclaimed |
| `5` | 3 reclaimed -> 1 refined |

Optional arguments: `allow_untradable=True`, `allow_valuable=True` (see [Item protection](#item-protection)) and
`timeout=30`, in seconds.

## Smelting metal

```python
async def smelt_two(client):
    return await client.smelt("refined", 2)
```

`smelt("refined", n)` turns each refined into 3 reclaimed, and `smelt("reclaimed", n)` turns each reclaimed into 3 scrap.
It returns the IDs of the new items and only uses tradable metal.

Metal is smelted one piece at a time. If an error occurs partway through, the pieces before it are already smelted.

## Sorting

```python
async def sort_by_class(client):
    await client.sort("class")
```

You can sort by `"rarity"`, `"type"`, `"class"`, `"slot"` or `"date"`. Any manual layout of the backpack is lost.

## Killstreak fabricators

A fabricator needs robot parts and a killstreak weapon. `build_plan` picks the robot parts, but you always choose the
weapon through `use`. Nothing is sent until you call `fulfill`.

```python
from tf2_gc import RecipeError, recipe
from tf2_gc.client import RESPONSES, ComponentAttribute

FABRICATOR_ID = 111
WEAPON_ID = 222

async def fill_fabricator(client):
    fabricator = client.items[FABRICATOR_ID]
    components = recipe.parse_components(fabricator, ComponentAttribute)
    plan = recipe.build_plan(fabricator, components, list(client.items.values()), use=[WEAPON_ID])
    if plan.problems:
        raise RecipeError("; ".join(plan.problems))

    for slot, item in plan.chosen:
        print(slot, item.id)
    if input('Destroy these items? Type "yes": ') != "yes":
        return

    reply = await client.fulfill(fabricator.id, plan.chosen)
    if reply.code:
        raise RecipeError(RESPONSES.get(reply.code, reply.code))
    return reply.new_tool_id
```

- **Always check `plan.problems` before calling `fulfill()`.** Unlike `craft()`, `fulfill()` sends exactly what you give it
  without checking the items.
- **Check `reply.code` too.** `fulfill()` does not raise an error when the GC refuses; any code other than 0 is a refusal.
- `reply.new_tool_id` is 0 when the recipe is finished. Otherwise, only some of the parts were accepted, and this is the
  fabricator's new ID.

The `tf2-gc plan` and `tf2-gc craft` commands do all of this for you.

## Item protection

`craft()` and `build_plan()` refuse some items unless you allow them:

| Items | How to allow them |
|---|---|
| Untradable: the result, and a fabricator you put them into, would become untradable as well | `allow_untradable=True` |
| Potentially valuable: any quality other than Unique, paint, spells, strange parts, custom names, Festivized and so on | `allow_valuable=True` |
| Killstreak weapons in `craft()` (in a fabricator they are the expected ingredient) | `allow_valuable=True` |
| Items that are in use or not usable in crafting | cannot be allowed |

These checks are a safety net, not a price check. An ordinary-looking item can still be worth something to you.

## Errors

| Error | When | What to do |
|---|---|---|
| `tf2_gc.LoginRequired` | no saved session, or Steam rejected it | log in with a password; `job` has not started yet |
| `tf2_gc.RecipeError` | a check or the GC refused, or Steam did not respond during login | read the message |
| `TimeoutError` | the GC did not reply to a request in time | **do not retry**: the items may already be gone |

`LoginRequired` is a kind of `RecipeError`, so catch it first. Other errors, such as a wrong password, come from steam.py.

```python
async def main():
    try:
        return await tf2_gc.session(craft_scrap, session_file="steam.token")
    except tf2_gc.LoginRequired:
        print("Log in with a password first")
    except tf2_gc.RecipeError as error:
        print("Refused:", error)
    except TimeoutError:
        print("No reply. Check the backpack before trying again")
```

Each request is sent only once. After a timeout, the same session refuses further requests of that kind.
Open a new session, look at `client.items`, and only then decide whether to try again.

## Command line

The command line keeps its own session in `~/.tf2-gc.token` and asks for your username and password the first time.
If the `STEAM_REFRESH_TOKEN` environment variable is set, it is used instead.

| Command | What it does |
|---|---|
| `tf2-gc list` | shows your fabricators, what they still need and which weapons fit |
| `tf2-gc plan FABRICATOR_ID --use WEAPON_ID` | shows what would be used up; changes nothing |
| `tf2-gc craft FABRICATOR_ID --use WEAPON_ID` | fills the fabricator |
| `tf2-gc craft-items ID ID --recipe 3` | regular craft from the given items |
| `tf2-gc smelt refined 2` | smelts metal; the count defaults to 1 |
| `tf2-gc sort class` | sorts the backpack |

Commands that change the backpack ask you to type `yes` first.

Options:

- `--allow-untradable`, `--allow-valuable` (`plan`, `craft`, `craft-items`): lift the [item protection](#item-protection);
- `--partial` (`craft`): put in the parts you have, even if the set is incomplete.

A typical fabricator run is `list` to find the IDs, `plan` to check the items, then `craft` with the same arguments.
Run `tf2-gc COMMAND --help` to see all options.
