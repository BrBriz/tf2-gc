"""Craft, smelt and sort your TF2 backpack through the Game Coordinator, without launching the game.

    tf2-gc list
    tf2-gc plan  FABRICATOR_ID --use WEAPON_ID
    tf2-gc craft FABRICATOR_ID --use WEAPON_ID
    tf2-gc craft-items ID ID --recipe 3
    tf2-gc smelt refined 2
    tf2-gc sort class
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys
from collections.abc import Awaitable
from pathlib import Path

import steam
from steam.ext.tf2.protobufs.base import Item

from . import recipe
from .client import RESPONSES, SORTS, ComponentAttribute, LoginRequired, session

SESSION_FILE = Path.home() / ".tf2-gc.token"


def find_fab(client, fab_id) -> Item:
    fab = client.items.get(fab_id)
    if fab is None or fab.def_index not in recipe.FABRICATORS:
        raise recipe.RecipeError(f"fabricator {fab_id} is not in the backpack (see `list`)")
    return fab


async def load_names(client) -> dict[int, str]:
    """Names are for display only. If Steam does not return the web inventory, we fall back to numbers."""
    try:
        inventory = await asyncio.wait_for(client.user.inventory(steam.TF2), 60)
        return {i.id: i.name for i in inventory}
    except Exception as exc:
        print(f"(names unavailable: {exc!r})")
        return {}


def title(item, names) -> str:
    default = recipe.FABRICATORS.get(item.def_index) or recipe.PARTS.get(item.def_index) or f"item #{item.def_index}"
    return names.get(item.id, default)


def show_fab(client, fab, names) -> list[recipe.Component]:
    print(f"\n[{fab.id}] {title(fab, names)}")
    components = recipe.parse_components(fab, ComponentAttribute)
    for c in components:
        if c.is_output:
            continue
        have = [i for i in client.items.values() if i.id != fab.id and recipe.matches(c, i)]
        print(f"  slot {c.slot}: {c.fulfilled}/{c.required}  {c.describe()}  (matching in backpack: {len(have)})")
        if not c.is_part and c.missing:
            for i in have:
                notes = recipe.value_warnings(i) + ([] if recipe.tradable(i) else ["NOT tradable"])
                print(f"      --use {i.id}  {title(i, names)}" + (f"  [{', '.join(notes)}]" if notes else ""))
    return components


async def craft(client, fab, chosen) -> None:
    reply = await client.fulfill(fab.id, chosen)
    if reply.code:
        raise recipe.RecipeError(f"the GC refused: {RESPONSES.get(reply.code, reply.code)}")
    if reply.new_tool_id:
        print(f"Parts accepted, the recipe is not finished yet. New fabricator ID: {reply.new_tool_id}")
    else:
        print("Done: the recipe is finished, the kit should appear in your backpack.")
    await asyncio.sleep(3)  # let the GC send the remaining backpack changes


async def confirm(question) -> bool:
    answer = await asyncio.to_thread(input, f'\n{question} Type "yes": ')
    if answer.strip().lower() == "yes":
        return True
    print("Canceled.")
    return False


async def work(client, args) -> None:
    print(f"Logged in to Steam. Items in backpack: {len(client.items)}")

    if args.command == "sort":
        if await confirm("Sort the backpack? Any manual layout will be lost."):
            await client.sort(args.by)
            print("Done: the backpack is sorted.")
        return
    if args.command == "smelt":
        recipe.pick_metal(client.items, args.metal, args.count)
        if await confirm(f"Permanently smelt {args.count} x {args.metal}?"):
            made = await client.smelt(args.metal, args.count)
            print(f"Done, new items: {', '.join(map(str, made))}")
        return

    names = await load_names(client)
    if args.command == "craft-items":
        flags = {"allow_untradable": args.allow_untradable, "allow_valuable": args.allow_valuable}
        for item in recipe.check_inputs(client.items, args.ids, **flags):
            print(f"  [{item.id}] {title(item, names)}")
        if await confirm(f"Permanently use up {len(args.ids)} item(s)?"):
            made = await client.craft(args.ids, args.recipe, **flags)
            print(f"Done, new items: {', '.join(map(str, made))}")
        return

    if args.command == "list":
        fabs = [i for i in client.items.values() if i.def_index in recipe.FABRICATORS]
        for fab in fabs:
            show_fab(client, fab, names)
        print(f"\nFabricators: {len(fabs)}")
        return

    fab = find_fab(client, args.fab)
    components = show_fab(client, fab, names)
    plan = recipe.build_plan(fab, components, list(client.items.values()), args.use,
                             args.allow_untradable, args.allow_valuable)
    print("\nWill be used up:")
    for slot, item in plan.chosen:
        print(f"  slot {slot}: [{item.id}] {title(item, names)}")
    for p in plan.problems:
        print(f"  ! {p}")
    if args.command == "plan":
        return
    if not plan.chosen or (plan.problems and not args.partial):
        raise recipe.RecipeError("the plan is incomplete, nothing was sent (to send it anyway: --partial)")
    if not await confirm(f"Permanently destroy {len(plan.chosen)} item(s)?"):
        return
    if any(item.id not in client.items for _, item in plan.chosen) or fab.id not in client.items:
        raise recipe.RecipeError("the backpack has changed; run the command again")
    await craft(client, fab, plan.chosen)


async def run(args) -> None:
    def job(client) -> Awaitable[None]:
        return work(client, args)

    if token := os.environ.get("STEAM_REFRESH_TOKEN"):
        return await session(job, refresh_token=token)
    try:
        return await session(job, session_file=SESSION_FILE)
    except LoginRequired as exc:
        print(f"Login required: {exc}")
    creds = input("Steam username: "), getpass.getpass("Password: ")
    print(f'If ">>>" appears, enter your Steam Guard code. The session is saved to {SESSION_FILE}, never share that file.')
    await session(job, *creds, session_file=SESSION_FILE)


def add_allow_flags(parser) -> None:
    parser.add_argument("--allow-untradable", action="store_true")
    parser.add_argument("--allow-valuable", action="store_true")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="show fabricators and matching items")
    for name, text in (("plan", "show what would be used up"), ("craft", "craft after confirmation")):
        s = sub.add_parser(name, help=text)
        s.add_argument("fab", type=int)
        s.add_argument("--use", type=int, nargs="+", default=[], metavar="ID", help="weapon ID")
        add_allow_flags(s)
        if name == "craft":
            s.add_argument("--partial", action="store_true", help="allow an incomplete set of parts")
    s = sub.add_parser("craft-items", help="regular craft from the given items")
    s.add_argument("ids", type=int, nargs="+", metavar="ID")
    s.add_argument("--recipe", type=int, default=-2, help="recipe number; by default the GC picks it")
    add_allow_flags(s)
    s = sub.add_parser("smelt", help="smelt metal")
    s.add_argument("metal", choices=recipe.METAL)
    s.add_argument("count", type=int, nargs="?", default=1)
    s = sub.add_parser("sort", help="sort the backpack")
    s.add_argument("by", choices=SORTS)
    try:
        asyncio.run(run(p.parse_args()))
    except recipe.RecipeError as exc:
        sys.exit(f"Error: {exc}")
    except TimeoutError:
        sys.exit("The GC did not respond in time. The items may already be gone: check your backpack first, do not retry blindly.")


if __name__ == "__main__":
    main()
