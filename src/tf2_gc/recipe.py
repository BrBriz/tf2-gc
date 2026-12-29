"""Recipe logic: no network, only item data from the GC.

The matching rules mirror DefinedItemAttribMatch and IsUsableInCrafting
from econ_dynamic_recipe.cpp / econ_item_interface.cpp (Valve source-sdk-2013).
"""
from __future__ import annotations

import struct
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .kits import BASIC_KITS, KITS, SAME_WEAPON

if TYPE_CHECKING:  # this module works without steam.py
    from steam.ext.tf2.protobufs.base import Item, ItemAttribute

FABRICATORS = {20002: "Specialized Killstreak Kit Fabricator", 20003: "Professional Killstreak Kit Fabricator"}
PARTS = {
    5700: "Pristine Robot Currency Digester",
    5701: "Pristine Robot Brainstorm Bulb",
    5702: "Reinforced Robot Emotion Detector",
    5703: "Reinforced Robot Humor Suppression Pump",
    5704: "Reinforced Robot Bomb Stabilizer",
    5705: "Battle-Worn Robot Taunt Processor",
    5706: "Battle-Worn Robot KB-808",
    5707: "Battle-Worn Robot Money Furnace",
}
METAL = {"reclaimed": (5001, 22), "refined": (5002, 23)}  # name: (def_index, smelting recipe)
COMBINE = {"reclaimed": (5000, 4), "refined": (5001, 5)}  # name: (def_index of the 3 pieces it takes, recipe)
SLOTS = range(2000, 2010)  # "recipe component defined item 1..10"

IS_OUTPUT, _, DEF_SET, QUALITY_SET, ATTR_ALL, ATTR_ANY = (1 << i for i in range(6))
SEP = "|\x01\x02\x01\x03|\x01\x02\x01\x03|"

CANNOT_TRADE, CANNOT_CRAFT, _, NON_ECONOMY, BOUGHT_AFTER_2012 = (1 << i for i in range(5))
ALWAYS_TRADABLE, NEVER_CRAFTABLE, KILLSTREAK_TIER, KIT_TARGET, CRAFT_NUMBER = 195, 449, 2025, 2012, 229

# Traits that can make an item worth more than a regular one.
VALUABLE = {
    134: "unusual effect", 142: "paint", 214: "Strange counter", CRAFT_NUMBER: "low craft number",
    227: "custom decal", 380: "strange part", 382: "strange part", 384: "strange part",
    500: "custom name", 501: "custom description", 834: "war paint", 2013: "killstreaker", 2014: "sheen",
    2027: "Australium", 2053: "Festivized", **{i: "spell" for i in range(1004, 1010)},
}

QUALITIES = {1: "Genuine", 3: "Vintage", 5: "Unusual", 11: "Strange", 13: "Haunted", 14: "Collector's", 15: "Decorated"}
UNIQUE = 6

# Achievement, foreign, preview, workshop, free contract reward.
UNTRADABLE_ORIGINS = {1, 14, 17, 18, 29}
# shortcut: craftable items with "cannot trade" in the schema itself (items_game.txt, 2026-12-28); the GC does not send
# that attribute. Once the library reads the schema, take them from there.
UNTRADABLE_DEFS = {470, 471, 711, 712, 713, 761, 762, 953, *range(1057, 1066), 30467}


class RecipeError(Exception):
    pass


@dataclass
class Component:
    slot: int
    def_index: int
    quality: int
    flags: int
    attributes: list[tuple[int, str]]
    required: int
    fulfilled: int

    @property
    def is_output(self) -> bool:
        """Whether this slot is the result of the recipe rather than an ingredient.

        Example return: False
        """
        return bool(self.flags & IS_OUTPUT)

    @property
    def missing(self) -> int:
        """How many more items the slot needs.

        Example return: 3
        """
        return max(0, self.required - self.fulfilled)

    @property
    def is_part(self) -> bool:
        """Whether the slot takes a robot part.

        Example return: True
        """
        return bool(self.flags & DEF_SET) and self.def_index in PARTS

    def describe(self) -> str:
        """What the slot takes, in words.

        Example return: "Battle-Worn Robot KB-808"
        """
        if self.flags & DEF_SET:
            return PARTS.get(self.def_index, f"item #{self.def_index}")
        tier = dict(self.attributes).get(KILLSTREAK_TIER)
        kind = {1: "Killstreak", 2: "Specialized Killstreak", 3: "Professional Killstreak"}
        name = f"any {kind.get(int(float(tier)), '?')} weapon" if tier else "any item"
        return name + (" (Unique)" if self.flags & QUALITY_SET and self.quality == 6 else "")


@dataclass
class Plan:
    chosen: list[tuple[int, Item]] = field(default_factory=list)  # (slot, item)
    problems: list[str] = field(default_factory=list)


def attr_raw(attr) -> int:
    """The attribute's 32-bit value: the GC puts it in value_bytes or in value.

    Example return: 1065353216
    """
    return struct.unpack("<I", attr.value_bytes)[0] if len(attr.value_bytes) == 4 else attr.value


def _number(attr) -> int:
    # Whether it is a float or an integer is only in the game schema; the bit patterns do not overlap here.
    raw = attr_raw(attr)
    return raw if raw < 2**24 else int(struct.unpack("<f", struct.pack("<I", raw))[0])


def attrs(item) -> dict[int, ItemAttribute]:
    """The item's attributes by def_index.

    Example return: {2025: ItemAttribute(def_index=2025, ...)}
    """
    return {a.def_index: a for a in item.attribute}


def parse_components(item, message_cls) -> list[Component]:
    """The recipe slots of a fabricator, in order. `message_cls`: client.ComponentAttribute.

    Example return: [Component(slot=2000, def_index=0, quality=6, flags=24, ...), ...]
    """
    result = []
    for a in item.attribute:
        if a.def_index not in SLOTS or not a.value_bytes:
            continue
        m = message_cls().parse(a.value_bytes)
        parts = [p for p in m.attributes_string.split(SEP) if p]
        if len(parts) % 2:
            raise RecipeError(f"slot {a.def_index}: could not parse attributes {m.attributes_string!r}")
        pairs = [(int(k), v) for k, v in zip(parts[::2], parts[1::2])]
        result.append(Component(a.def_index, m.def_index, m.item_quality, m.component_flags,
                                pairs, m.num_required, m.num_fulfilled))
    return sorted(result, key=lambda c: c.slot)


def _same_value(raw, text) -> bool:
    # The type (int or float) is in the game schema; their bit patterns do not overlap here.
    number = float(text)
    options = {struct.unpack("<I", struct.pack("<f", number))[0]}
    if number.is_integer() and 0 <= number < 2**32:
        options.add(int(number))
    return raw in options


def usable_in_crafting(item) -> bool:
    """Whether the GC accepts the item in a craft.

    Example return: True
    """
    a = attrs(item)
    if item.flags & NON_ECONOMY:
        return False
    if ALWAYS_TRADABLE in a:
        return True
    if NEVER_CRAFTABLE in a or item.flags & CANNOT_CRAFT or 2051 in a or 2052 in a:
        return False
    if item.origin in (5, 14, 17, 18):  # store promotion, foreign, preview, workshop
        return False
    if item.origin == 2 and not item.flags & BOUGHT_AFTER_2012:
        return False
    return not 7 <= item.quality <= 9


def tradable(item) -> bool:
    """Whether the item can be traded right now.

    Example return: True
    """
    a = attrs(item)
    # 211 tradable after date: applies even to always tradable items, but only until that date
    if item.flags & NON_ECONOMY or 211 in a and attr_raw(a[211]) >= time.time():
        return False
    if ALWAYS_TRADABLE in a:
        return True
    # 153 cannot trade, 2051 and 2052 item loaned for a contract
    return not (item.flags & CANNOT_TRADE or a.keys() & {153, 2051, 2052}
                or item.origin in UNTRADABLE_ORIGINS or item.def_index in UNTRADABLE_DEFS)


def matches(comp, item) -> bool:
    """Whether the item fits an open slot.

    Example return: True
    """
    if comp.is_output or not comp.missing or not usable_in_crafting(item):
        return False
    if comp.flags & DEF_SET and comp.def_index != item.def_index:
        return False
    if comp.flags & QUALITY_SET and comp.quality != item.quality:
        return False
    if comp.flags & (ATTR_ALL | ATTR_ANY):
        own = attrs(item)
        hits = [k in own and _same_value(attr_raw(own[k]), v) for k, v in comp.attributes]
        return all(hits) if comp.flags & ATTR_ALL else any(hits)
    return True


def value_warnings(item) -> list[str]:
    """Why the item may be worth more than a regular one; empty if nothing was found.

    Example return: ["Strange quality", "paint"]
    """
    found = {VALUABLE[a.def_index] for a in item.attribute if a.def_index in VALUABLE
             and (a.def_index != CRAFT_NUMBER or _number(a) <= 100)}  # the game shows only the first 100
    if item.quality != UNIQUE:
        found.add(f"{QUALITIES.get(item.quality, item.quality)} quality")
    return sorted(found)


def blocked(item, allow_untradable=False, allow_valuable=False) -> str | None:
    """Why the item must not be spent without explicit permission, or None.

    Example return: "may be valuable: paint (--allow-valuable)"
    """
    if item.in_use:
        return "currently in use"
    if not allow_untradable and not tradable(item):
        return "not tradable, so the result would be untradable too (--allow-untradable)"
    if not allow_valuable and (w := value_warnings(item)):
        return f"may be valuable: {', '.join(w)} (--allow-valuable)"


def check_inputs(items, ids, allow_untradable=False, allow_valuable=False) -> list[Item]:
    """Items for a regular craft; RecipeError if any of them must not be spent.

    Example return: [Item(id=11000000001, def_index=5000, quality=6, ...), ...]
    """
    if not ids or len(set(ids)) != len(ids):
        raise RecipeError("the item list is empty or contains duplicates")
    for item_id in ids:
        item = items.get(item_id)
        if item is None:
            raise RecipeError(f"{item_id}: no such item in the backpack")
        if not usable_in_crafting(item):
            raise RecipeError(f"{item_id}: not usable in crafting")
        if reason := blocked(item, allow_untradable, allow_valuable):
            raise RecipeError(f"{item_id}: {reason}")
        # Not in VALUABLE: for a fabricator, a killstreak weapon is the required ingredient.
        if not allow_valuable and KILLSTREAK_TIER in attrs(item):
            raise RecipeError(f"{item_id}: may be valuable: killstreak (--allow-valuable)")
    return [items[i] for i in ids]


def kit_target(kit) -> int | None:
    """def_index of the weapon a killstreak kit is made for; None if the GC did not say.

    Example return: 205
    """
    if kit.def_index in BASIC_KITS:
        return BASIC_KITS[kit.def_index]
    attr = attrs(kit).get(KIT_TARGET)
    return None if attr is None else _number(attr)


def check_kit(items, kit_id, weapon_id, allow_untradable=False, allow_valuable=False) -> tuple[Item, Item]:
    """The kit and the weapon; RecipeError if the kit does not fit it or one of them must not be used.

    Mirrors CEconTool_KillStreakifier::CanApplyTo.

    Example return: (Item(id=11000000030, def_index=6527, ...), Item(id=11000000031, def_index=205, ...))
    """
    kit, weapon = items.get(kit_id), items.get(weapon_id)
    if kit is None or kit.def_index not in KITS:
        raise RecipeError(f"{kit_id}: no such killstreak kit in the backpack")
    if weapon is None:
        raise RecipeError(f"{weapon_id}: no such item in the backpack")
    target = kit_target(kit)
    if weapon.def_index != target and not any({weapon.def_index, target} <= same for same in SAME_WEAPON):
        raise RecipeError(f"{kit_id}: the kit is for weapon #{target}, not for #{weapon.def_index}")
    if KILLSTREAK_TIER in attrs(weapon):
        raise RecipeError(f"{weapon_id}: already has a killstreak, the game does not replace it")
    # The kit itself is meant to be used up, so its sheen and killstreaker are no reason to refuse.
    for item, valuable in (kit, True), (weapon, allow_valuable):
        if reason := blocked(item, allow_untradable, valuable):
            raise RecipeError(f"{item.id}: {reason}")
    return kit, weapon


def pick_metal(items, metal, count) -> list[Item]:
    """`count` tradable pieces of `metal` to smelt.

    Example return: [Item(id=11000000001, def_index=5002, quality=6, ...), ...]
    """
    if metal not in METAL:
        raise RecipeError(f"only these can be smelted: {', '.join(METAL)}")
    return _pick(items, METAL[metal][0], count)


def pick_for_combine(items, metal, count) -> list[list[Item]]:
    """Groups of 3 pieces, one group for each `metal` to make.

    Example return: [[Item(...), Item(...), Item(...)], ...]
    """
    if metal not in COMBINE:
        raise RecipeError(f"only these can be combined: {', '.join(COMBINE)}")
    found = _pick(items, COMBINE[metal][0], count, 3)
    return [found[i:i + 3] for i in range(0, len(found), 3)]


def _pick(items, def_index, count, each=1) -> list[Item]:
    if count < 1:
        raise RecipeError("count must be greater than zero")
    found = [i for i in items.values() if i.def_index == def_index and usable_in_crafting(i) and not blocked(i)]
    if len(found) < count * each:
        raise RecipeError(f"metal #{def_index}: need {count * each}, usable: {len(found)}")
    return found[:count * each]


def build_plan(fab, components, items, use=(), allow_untradable=False, allow_valuable=False) -> Plan:
    """Robot parts are picked automatically, everything else (the weapon) only from `use`.

    Example return: Plan(chosen=[(2000, Item(...)), (2001, Item(...))], problems=[])
    """
    plan, taken = Plan(), {fab.id}
    if fab.in_use or not components:
        plan.problems.append("the fabricator is in use or has no recipe")
        return plan
    by_id = {i.id: i for i in items}
    left = {c.slot: c.missing for c in components if not c.is_output}

    for item_id in dict.fromkeys(use):
        item = by_id.get(item_id)
        if item is None or item_id == fab.id:
            plan.problems.append(f"{item_id}: no such item in the backpack")
            continue
        if reason := blocked(item, allow_untradable, allow_valuable):
            plan.problems.append(f"{item_id}: {reason}")
            continue
        slot = next((c.slot for c in components if left.get(c.slot) and matches(c, item)), None)
        if slot is None:
            plan.problems.append(f"{item_id}: does not fit any open slot")
            continue
        plan.chosen.append((slot, item))
        taken.add(item_id)
        left[slot] -= 1

    for c in components:
        if c.is_output or not c.is_part:
            continue
        for item in items:
            if not left[c.slot]:
                break
            if item.id not in taken and matches(c, item) and not blocked(item, allow_untradable, allow_valuable):
                plan.chosen.append((c.slot, item))
                taken.add(item.id)
                left[c.slot] -= 1

    for c in components:
        if left.get(c.slot):
            hint = "" if c.is_part else ", specify it with --use ID"
            plan.problems.append(f"slot {c.slot}: missing {left[c.slot]} x {c.describe()}{hint}")
    return plan
