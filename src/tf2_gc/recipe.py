"""Recipe logic: no network, only item data from the GC.

The matching rules mirror DefinedItemAttribMatch and IsUsableInCrafting
from econ_dynamic_recipe.cpp / econ_item_interface.cpp (Valve source-sdk-2013).
"""
import struct
import time
from dataclasses import dataclass, field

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
SLOTS = range(2000, 2010)  # "recipe component defined item 1..10"

IS_OUTPUT, _, DEF_SET, QUALITY_SET, ATTR_ALL, ATTR_ANY = (1 << i for i in range(6))
SEP = "|\x01\x02\x01\x03|\x01\x02\x01\x03|"

CANNOT_TRADE, CANNOT_CRAFT, _, NON_ECONOMY, BOUGHT_AFTER_2012 = (1 << i for i in range(5))
ALWAYS_TRADABLE, NEVER_CRAFTABLE, KILLSTREAK_TIER = 195, 449, 2025

# Traits that can make an item worth more than a regular one.
VALUABLE = {
    134: "unusual effect", 142: "paint", 214: "Strange counter", 229: "craft number",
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
    def is_output(self):
        return bool(self.flags & IS_OUTPUT)

    @property
    def missing(self):
        return max(0, self.required - self.fulfilled)

    @property
    def is_part(self):
        return bool(self.flags & DEF_SET) and self.def_index in PARTS

    def describe(self):
        if self.flags & DEF_SET:
            return PARTS.get(self.def_index, f"item #{self.def_index}")
        tier = dict(self.attributes).get(KILLSTREAK_TIER)
        kind = {1: "Killstreak", 2: "Specialized Killstreak", 3: "Professional Killstreak"}
        name = f"any {kind.get(int(float(tier)), '?')} weapon" if tier else "any item"
        return name + (" (Unique)" if self.flags & QUALITY_SET and self.quality == 6 else "")


@dataclass
class Plan:
    chosen: list[tuple[int, object]] = field(default_factory=list)  # (slot, item)
    problems: list[str] = field(default_factory=list)


def attr_raw(attr):
    """The attribute's 32-bit value: the GC puts it in value_bytes or in value."""
    return struct.unpack("<I", attr.value_bytes)[0] if len(attr.value_bytes) == 4 else attr.value


def attrs(item):
    return {a.def_index: a for a in item.attribute}


def parse_components(item, message_cls):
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


def _same_value(raw, text):
    # The type (int or float) is in the game schema; their bit patterns do not overlap here.
    number = float(text)
    options = {struct.unpack("<I", struct.pack("<f", number))[0]}
    if number.is_integer() and 0 <= number < 2**32:
        options.add(int(number))
    return raw in options


def usable_in_crafting(item):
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


def tradable(item):
    a = attrs(item)
    # 211 tradable after date: applies even to always tradable items, but only until that date
    if item.flags & NON_ECONOMY or 211 in a and attr_raw(a[211]) >= time.time():
        return False
    if ALWAYS_TRADABLE in a:
        return True
    # 153 cannot trade, 2051 and 2052 item loaned for a contract
    return not (item.flags & CANNOT_TRADE or a.keys() & {153, 2051, 2052}
                or item.origin in UNTRADABLE_ORIGINS or item.def_index in UNTRADABLE_DEFS)


def matches(comp, item):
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


def value_warnings(item):
    found = {VALUABLE[a.def_index] for a in item.attribute if a.def_index in VALUABLE}
    if item.quality != UNIQUE:
        found.add(f"{QUALITIES.get(item.quality, item.quality)} quality")
    return sorted(found)


def blocked(item, allow_untradable=False, allow_valuable=False):
    """Why the item must not be spent without explicit permission, or None."""
    if item.in_use:
        return "currently in use"
    if not allow_untradable and not tradable(item):
        return "not tradable, so the result would be untradable too (--allow-untradable)"
    if not allow_valuable and (w := value_warnings(item)):
        return f"may be valuable: {', '.join(w)} (--allow-valuable)"


def check_inputs(items, ids, allow_untradable=False, allow_valuable=False):
    """Items for a regular craft; RecipeError if any of them must not be spent."""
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


def pick_metal(items, metal, count):
    if metal not in METAL:
        raise RecipeError(f"only these can be smelted: {', '.join(METAL)}")
    if count < 1:
        raise RecipeError("count must be greater than zero")
    found = [i for i in items.values()
             if i.def_index == METAL[metal][0] and usable_in_crafting(i) and not blocked(i)]
    if len(found) < count:
        raise RecipeError(f"{metal}: need {count}, usable: {len(found)}")
    return found[:count]


def build_plan(fab, components, items, use=(), allow_untradable=False, allow_valuable=False):
    """Robot parts are picked automatically, everything else (the weapon) only from `use`."""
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
