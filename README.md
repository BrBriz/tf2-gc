# tf2-gc

A Python library for the Team Fortress 2 Game Coordinator: crafting, metal smelting, backpack sorting
and killstreak fabricators, without launching the game.

This project is unofficial and not affiliated with Valve.

> **Warning.** Crafting cannot be undone. The Steam Subscriber Agreement (4.C) prohibits scripts and bots,
> so your account may be restricted.

## Installation

Requires Python 3.11 or later and git.

    pip install git+https://github.com/BrBriz/tf2-gc.git

To work on the library itself, clone the repository and install it in editable mode, so that your changes apply right away:

    git clone https://github.com/BrBriz/tf2-gc.git
    cd tf2-gc
    pip install -e .

See [USAGE.md](USAGE.md) for the full guide: login options, every function, errors and commands.

## Library

```python
import asyncio
import tf2_gc

async def job(client):
    await client.smelt("refined", 2)            # 2 refined -> 6 reclaimed
    await client.craft([111, 222], recipe=3)    # 2 weapons of the same class -> scrap
    await client.sort("class")

asyncio.run(tf2_gc.session(job, "username", "password", session_file="steam.token"))
```

From another library, one line is enough. The result of `job` is returned to you:

```python
new_ids = await tf2_gc.session(lambda c: c.smelt("refined", 2), session_file="steam.token")
```

### Login

| `session` parameter | What it is |
|---|---|
| `username`, `password` | regular login |
| `session_file` | session file: created after login, no password needed from then on |
| `refresh_token` | an existing Steam client token, if your program stores the session itself |
| `shared_secret` | Steam Guard codes are generated automatically |
| `guard_code` | async function that returns a Steam Guard code; without it, the code is read from the console |

`session_file` gives full access to the account: never share it or add it to git. To log out, delete the file.
Logging in with another account overwrites the session in the file, so use a separate file for each account.
The token expires, and Steam can revoke it. If a password was given, the login is then retried with it;
otherwise `tf2_gc.LoginRequired` is raised (always before `job` starts).

- `client.items`: an `ID -> item` dictionary, kept up to date by the GC.
- `client.craft(ids, recipe=-2)`: returns the IDs of the new items. `-2` means the GC picks the recipe.
  Untradable items need `allow_untradable=True`. Potentially valuable ones (including killstreak items
  and any quality other than Unique) need `allow_valuable=True`.
- `client.smelt("refined" | "reclaimed", count)`: uses tradable metal only.
- `client.sort("rarity" | "type" | "class" | "slot" | "date")`: the in-game sort; any manual layout is lost.
- `client.fulfill(...)`: puts parts into a killstreak fabricator; `tf2_gc.recipe.build_plan` makes the plan.

If the GC or a check refuses, `tf2_gc.RecipeError` is raised. `TimeoutError` does not mean the items are safe:
check the backpack in a new session and do not retry blindly. The same session will not send such requests again.

## Commands

The commands keep their session in `~/.tf2-gc.token`.

    tf2-gc list
    tf2-gc plan  FABRICATOR_ID --use WEAPON_ID
    tf2-gc craft FABRICATOR_ID --use WEAPON_ID
    tf2-gc craft-items ID ID --recipe 3
    tf2-gc smelt refined 2
    tf2-gc sort class

## License

[MIT](LICENSE)
