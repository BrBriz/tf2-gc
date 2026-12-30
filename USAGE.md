# Usage guide

How to use `tf2-gc` from Python and from the command line. For installation, see the [README](README.md).

> **Crafting and trading cannot be undone.** Start with items you can afford to lose.
>
> Checked on live Steam: smelting, combining, sorting, finishing a Specialized Killstreak Fabricator, putting a
> basic or Specialized Killstreak Kit on a weapon, sending and confirming
> a trade offer, accepting one that gives you items, and declining one. Only tested against a fake Steam and Game Coordinator (GC): partly
> filled fabricators (`partial=True`), Professional Killstreak Fabricators, canceling offers, accepting offers that take
> items from you, putting a Professional Killstreak Kit on a weapon, and trading while TF2 is running on the same account.

- [Staying logged in](#staying-logged-in)
- [How it works](#how-it-works)
- [Logging in](#logging-in)
- [Reading the backpack](#reading-the-backpack)
- [Crafting](#crafting)
- [Smelting metal](#smelting-metal)
- [Sorting](#sorting)
- [Killstreak fabricators](#killstreak-fabricators)
- [Killstreak kits](#killstreak-kits)
- [Trading](#trading)
- [Item protection](#item-protection)
- [Errors](#errors)
- [Command line](#command-line)

There are two ways to use the library:

| | Best for |
|---|---|
| `tf2_gc.login()` | programs that keep running: bots, desktop apps, anything with threads |
| `tf2_gc.session()` | short scripts and async code: log in, do one job, log out |

## Staying logged in

`login()` logs in once and keeps the connection in a background thread. You call ordinary methods, without `async`.

```python
import tf2_gc

def main():
    with tf2_gc.login(session_file="steam.token") as tf:
        tf.metal.combine("refined", count=3)    # 9 reclaimed -> 3 refined
        tf.metal.smelt("refined", count=1)      # 1 refined -> 3 reclaimed
        tf.sort("class")
```

Without `with`, call `tf.close()` when you are done. It waits for the reply to the request in progress, but does not start
the next one: a long `smelt` or `combine` stops there with a `RecipeError`. `login()` takes the same [login options](#logging-in) as `session()`.
Create one client per account, keep it in a variable and share it across your program.
`tf.closed` is `True` once the client has ended, by `close()` or by an error; then you need a new `login()`.

**States.** `tf.state` is one of:

| State | Meaning |
|---|---|
| `"offline"` | not connected to Steam |
| `"online"` | logged in to Steam, not in TF2 |
| `"in_game"` | Steam shows you in TF2, and the backpack is loaded |

You do not need to switch states yourself. Calls that need the backpack enter TF2, which takes a few seconds and always loads
a fresh backpack. After 60 seconds without calls, the client goes back to `"online"`. Change this with `login(idle=...)`;
`None` means never. `tf.leave_game()` leaves right away, and `tf.sort()` always leaves when it is done. Steam only shows
backpack changes in your web inventory after you leave the game.

If you are playing TF2 on the same account, these calls raise `RecipeError` instead of interrupting your game.
[Trading](#trading) never enters TF2.

**Methods**

| Method | What it does | Returns | Example |
|---|---|---|---|
| `tf.items()` | a copy of the current backpack: `item ID -> item`; enters TF2 if needed | `dict[int, Item]` | `{11000000001: Item(id=11000000001, def_index=5000, quality=6, ...), ...}` |
| `tf.get_inventory()` | a copy of the last known backpack, right away and without entering TF2 | `dict[int, Item]` | `{11000000001: Item(id=11000000001, def_index=5000, quality=6, ...), ...}` |
| `tf.update_inventory()` | loads the backpack from the GC again, even if already in TF2, and returns a copy | `dict[int, Item]` | `{11000000001: Item(id=11000000001, def_index=5000, quality=6, ...), ...}` |
| `tf.metal.smelt(metal, count)` | melts down `count` pieces of `"refined"` or `"reclaimed"` | `list[int]` | `[11000000010, 11000000011, 11000000012]` |
| `tf.metal.combine(metal, count)` | makes `count` pieces of `"refined"` or `"reclaimed"` | `list[int]` | `[11000000013]` |
| `tf.craft(ids, recipe)` | regular craft, see [Crafting](#crafting) | `list[int]` | `[11000000010]` |
| `tf.sort(by)` | returns the sorted backpack, see [Sorting](#sorting) | `dict[int, Item]` | `{11000000001: Item(id=11000000001, def_index=5000, quality=6, ...), ...}` |
| `tf.fabricator(id).plan(weapon_id)` | what would be used up: `chosen` and `problems`; changes nothing | `Plan` | `Plan(chosen=[(2000, Item(...)), (2001, Item(...))], problems=[])` |
| `tf.fabricator(id).craft(weapon_id)` | fills the fabricator; `True` if the recipe is finished | `bool` | `True` |
| `tf.apply_kit(kit_id, weapon_id)` | puts a kit on a weapon and returns the weapon's ID, see [Killstreak kits](#killstreak-kits) | `int` | `11000000032` |
| `tf.trade` | sends and accepts trade offers, see [Trading](#trading) | `Trade` | see [Trading](#trading) |
| `tf.run(job)` | runs your own `async def job(client)` as one operation | whatever `job` returns | `1223` for a `job` that returns `len(client.items)` |
| `tf.leave_game()` | leaves TF2 right away; the next call enters it again if needed | `None` | `None` |
| `tf.resume()` | allows changes again after a `TimeoutError` | `None` | `None` |
| `tf.close()` | waits for the request in progress and logs out | `None` | `None` |
| `tf.state` (no parentheses) | the current state, see above | `str` | `"online"` |
| `tf.closed` (no parentheses) | whether you need a new `login()` | `bool` | `False` |

`Item` is an item from the GC, see [Reading the backpack](#reading-the-backpack) for its fields. The IDs in the examples are made up.

`get_inventory()` may be out of date if you trade or play while the client is not in TF2. The first call loads the backpack.
New items are in the backpack right after a craft, but have no slot yet: bit 30 of `item.inventory` is set until you sort.
None of these three methods sorts anything.

`fabricator(id).craft()` does not ask for confirmation. It refuses if parts are missing (unless `partial=True`) or if an
item is [protected](#item-protection). Look at `plan()` first:

```python
def fill(tf, fabricator_id, weapon_id):
    fabricator = tf.fabricator(fabricator_id)
    plan = fabricator.plan(weapon_id)
    for slot, item in plan.chosen:
        print(slot, item.id)
    if plan.problems:
        print("Cannot craft:", plan.problems)
    elif input('Destroy these items? Type "yes": ') == "yes":
        return fabricator.craft(weapon_id)
```

**Threads.** You can call the methods from any thread. Operations run one at a time, so two threads never use the same item.
Each call blocks its own thread until the result is known. In a desktop app, call them from a worker thread; in async
code, use `await asyncio.to_thread(tf.sort, "class")` or `session()`.

**Ctrl+C.** Interrupting a call stops it before its next request. A request that was already sent cannot be taken back, so
look at `tf.items()` to see what was used up.

**No reply.** If a change raises `TimeoutError`, the items may already be gone, so the client refuses further changes.
Look at `tf.items()`, which is loaded again from the GC, and then call `tf.resume()` to allow changes.

## How it works

This section and the ones below describe `session()` and the async `client`. [Trading](#trading) uses `login()` again.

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

`identity_secret` confirms [trades](#trading). Both secrets give access to your account, just like the password.

**Session file.** It is created after a successful password login. It gives full access to your account: do not share it
or commit it to git. Use a separate file for each account. To log out on this computer, delete the file.

**Login without the game.** With `play=False`, `session()` only logs in to Steam. Call `await client.enter_game()` when you
need the backpack and `await client.leave_game()` when you are done.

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

**Finding item IDs.** Items have no names here, only `def_index`, the item type number from the game's item schema.
This prints the IDs of your scrap metal; with `login()`, use `tf.items()` in place of `client.items`:

```python
async def show_scrap(client):
    for item in client.items.values():
        if item.def_index == 5000:
            print(item.id)
```

For fabricators and the weapons that fit them, run [`tf2-gc list`](#command-line).

An item gets a new ID when it changes or is traded, so take IDs from `client.items` rather than storing them for long.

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

`combine("refined", n)` does the opposite: it makes `n` refined from 3 reclaimed each. `combine("reclaimed", n)` makes
reclaimed from scrap.

## Sorting

```python
async def sort_by_class(client):
    await client.sort("class")
```

You can sort by `"rarity"`, `"type"`, `"class"`, `"slot"` or `"date"`. Any manual layout of the backpack is lost.

## Killstreak fabricators

The short way is `client.plan(fabricator_id, use=[weapon_id])`, then `await client.fill(fabricator_id, use=[weapon_id])`.
`fill()` refuses if the plan has problems and returns the fabricator's new ID, or 0 if the recipe is finished.
The rest of this section shows the same steps one by one.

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

## Killstreak kits

This puts a Killstreak, Specialized or Professional Killstreak Kit on a weapon from your backpack:

```python
def add_killstreak(tf, kit_id, weapon_id):
    return tf.apply_kit(kit_id, weapon_id)      # the kit is used up
```

It returns the weapon's ID. The weapon gets a new ID, so use the returned one from then on. In `session()`, call
`await client.apply_kit(kit_id, weapon_id)`.

A kit is made for one weapon and also fits its variants, such as the Festive one. `apply_kit()` refuses, before anything
is sent, if the kit is for another weapon, if the weapon already has a killstreak of any tier, or if an item is
[protected](#item-protection).

The GC sends no clear reply, so the result is read from the backpack. If nothing changes within `timeout=30`
seconds, you get a `TimeoutError`, even if the GC refused. Look at `tf.items()` before you call `tf.resume()`.

## Trading

`tf.trade` sends and accepts trade offers of TF2 items. It uses the Steam website, so it never enters or leaves the game.
This offers one item for nothing in return:

```python
def pay(tf, partner_id, token, item_id):
    our_days, their_days = tf.trade.escrow(partner_id, token)
    if our_days or their_days:
        return None                             # Steam would hold the items
    return tf.trade.send(partner_id, give=[item_id], token=token)
```

| Method | What it does | Returns | Example |
|---|---|---|---|
| `tf.trade.offers()` | the active offers, as `.sent` and `.received` lists | `Offers` | `Offers(sent=[Offer(...)], received=[])` |
| `tf.trade.offer(offer_id)` | one offer | `Offer` | `Offer(id=7000000001, partner_id=76561197960278073, state=2, ...)` |
| `tf.trade.send(partner_id, give, receive, token)` | sends an offer, confirms it if needed and returns its ID | `int` | `7000000001` |
| `tf.trade.accept(offer_id, give)` | accepts an offer you received, and confirms it if needed | `None` | `None` |
| `tf.trade.confirm(offer_id)` | tries the confirmation again after a `TradeError` | `None` | `None` |
| `tf.trade.cancel(offer_id)` | cancels an offer you sent | `None` | `None` |
| `tf.trade.decline(offer_id)` | declines an active offer you received | `None` | `None` |
| `tf.trade.received(offer_id)` | the items from a completed trade: `id` is the partner's old ID, `new_id` is yours | `list[TradeItem]` | `[TradeItem(id=11000000005, name="Scrap Metal", app_id=440, context_id=2, new_id=11000000009)]` |
| `tf.trade.escrow(partner_id, token)` | days Steam would hold (your items, their items); `RecipeError` if you cannot trade | `tuple[int, int]` | `(0, 15)` |

**Arguments.** `give` and `receive` are lists of item IDs. `partner_id` is a SteamID64. `token` is the last part of the
partner's trade URL; friends do not need one. The URL looks like `...?partner=12345&token=AbCdEfGh`, and the SteamID64 is
`76561197960265728 + 12345`. The partner finds the URL on Steam under Inventory > Trade Offers > Who can send me Trade Offers?

**Offers.** `send()` returns the ID of the new offer; for the others, look at `offers()`. An offer has `id`, `partner_id`, `state`, `is_our_offer`, `created`, `updated`, `give`,
`receive` and `trade_id`; its items have `id`, `name`, `app_id` and `context_id`. The common states are 2 active,
3 accepted, 9 waiting for your confirmation and 11 on hold.

**Confirmations.** Giving items away needs your mobile authenticator's `identity_secret`, passed to `login()`. Without it,
such an offer is refused before anything is sent. With Steam Desktop Authenticator, the secrets are in the `.maFile` of the
account, as long as SDA does not encrypt it:

```python
import json
from pathlib import Path
import tf2_gc

def connect(ma_file, password):
    data = json.loads(Path(ma_file).read_text("utf-8-sig"))
    return tf2_gc.login(data["account_name"], password, session_file="steam.token",
                        shared_secret=data["shared_secret"], identity_secret=data["identity_secret"])
```

Never share this file or add it to git: it gives control over your account. The password is only used when there is no
valid saved session; without it, you get `LoginRequired` once the session expires.

If the offer was sent but could not be confirmed, `send()` raises `TradeError`. The offer exists, so do not send it again:

```python
def send(tf, partner_id, token, give, receive):
    try:
        return tf.trade.send(partner_id, give, receive, token)
    except tf2_gc.TradeError as error:
        tf.trade.confirm(error.offer_id)
        return error.offer_id
```

**Accepting.** `accept()` refuses if the offer takes an item that you did not list in `give`; by default you give nothing.
It does not check what you get, so look at `receive` first. This accepts every offer that only gives you items:

```python
def accept_gifts(tf):
    for offer in tf.trade.offers().received:
        if offer.receive and not offer.give:
            tf.trade.accept(offer.id)
```

`received()` can raise `RecipeError` for a few seconds after the trade, until Steam lists the new IDs. Try it again then.

**What is not checked.** `send()` gives away exactly the items you list: the [protection](#item-protection) of valuable
items does not apply to trades.

**No reply.** An offer is sent only once. After a `TimeoutError` it may or may not exist, so look for it in
`tf.trade.offers().sent` before you send it again. Unlike after a craft, the client does not refuse further calls.

**One client per account.** Steam may disconnect one of two programs that log in from the same computer. In a program with
several modules, log in on the first call and share the client:

```python
import threading

_lock, _client = threading.Lock(), None

def steam():
    global _client
    with _lock:
        if _client is None or _client.closed:
            _client = connect("account.maFile", None)   # or your password, read from a safe place
        return _client
```

In `session()`, the same methods are on `client.trade`, with `await`.

## Item protection

`craft()`, `build_plan()` and `apply_kit()` refuse some items unless you allow them:

| Items | How to allow them |
|---|---|
| Untradable: the result, and a fabricator you put them into, would become untradable as well (also a weapon with an untradable kit) | `allow_untradable=True` |
| Potentially valuable (for `apply_kit()`, only the weapon counts): any quality other than Unique, paint, spells, strange parts, custom names, craft numbers up to 100, Festivized and so on | `allow_valuable=True` |
| Killstreak weapons in `craft()` (in a fabricator they are the expected ingredient) | `allow_valuable=True` |
| Items that are in use or not usable in crafting | cannot be allowed |

These checks are a safety net, not a price check. An ordinary-looking item can still be worth something to you.

## Errors

| Error | When | What to do |
|---|---|---|
| `tf2_gc.LoginRequired` | no saved session, or Steam rejected it | log in with a password; `job` has not started yet |
| `tf2_gc.TradeError` | an offer was sent or accepted, but not confirmed | `tf.trade.confirm(error.offer_id)` |
| `tf2_gc.RecipeError` | a check, the GC or Steam refused, or Steam did not respond during login | read the message |
| `TimeoutError` | no clear reply to a request | **do not retry**: the items may already be gone, or the offer sent |

`LoginRequired` and `TradeError` are kinds of `RecipeError`, so catch them first. Other errors, such as a wrong password, come from steam.py.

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

Each request that changes something is sent only once. After a craft, smelt or sort times out, the same session refuses
further requests of that kind. Open a new session, look at `client.items`, and only then decide whether to try again.
For trade offers, see [Trading](#trading).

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
