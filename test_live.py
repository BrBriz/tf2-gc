"""Live test on your real account. Writes everything it sees to test_live.log.

    python test_live.py --read-only                      changes nothing
    python test_live.py                                  also smelts, combines and sorts; asks before each change
    python test_live.py --fabricator ID --weapon ID      also fills a fabricator; this cannot be undone

    python test_live.py --kit                            only puts a killstreak kit on a weapon; this cannot be undone

Trading. FILE is the unencrypted .maFile of this account from Steam Desktop Authenticator:

    python test_live.py --read-only --mafile FILE        also reads trade offers and confirmations
    python test_live.py --mafile FILE --trade-item       only trading: offers one piece of metal to your other account
    python test_live.py --accept                         only trading: accepts an offer that gives you items for free
    python test_live.py --decline                        only trading: declines the first active offer you received

After --trade-item you can put the ID of another item, and after --accept or --decline the ID of the offer.

Log in once with `tf2-gc list` first. The log contains your item list and SteamID, but no tokens, chats or friends.
"""
import argparse
import json
import logging
import platform
import re
import sys
import threading
import time
from importlib.metadata import version
from pathlib import Path

import tf2_gc
from tf2_gc import recipe
from tf2_gc.cli import SESSION_FILE, load_names, title
from tf2_gc.kits import KITS
from tf2_gc.trade import FIRST_ID

LOG_FILE = Path(__file__).with_name("test_live.log")
REFINED, RECLAIMED = 5002, 5001
METAL = {5000: "scrap metal", 5001: "reclaimed metal", 5002: "refined metal"}
KIT_TYPES = {6523: "Specialized", 6526: "Professional"}  # every other kit is basic
MAX_ARG = 20_000
secrets = set()  # must not appear in the log

# Only messages from these modules, and these types, are written in full. Anything else may hold tokens, chats or friends.
SAFE_MODULES = ("steam.ext.tf2.", "tf2_gc.")
SAFE_TYPES = {"CMsgClientPlayingSessionState", "CMsgClientGamesPlayed", "CMsgClientLoggedOff"}
SECRET = re.compile(r"eyJ[\w-]+(?:\.[\w-]+)*|(?i:access_token|refresh_token|steamLoginSecure|sessionid)[\"']?\s*[=:]\s*[^\s&,;)}]+")

log = logging.getLogger("test_live")


class Redact(logging.Formatter):
    def format(self, record):
        if record.name.startswith("steam"):
            record = logging.makeLogRecord(record.__dict__)
            if record.name == "steam.http":  # payloads and answers of web requests are private
                method, url = (*record.args, "", "")[:2] if isinstance(record.args, tuple) else ("", "")
                record.msg, record.args = f"{method} {str(url).split('?')[0]}", ()
            elif isinstance(record.args, tuple):
                record.args = tuple(map(self.safe, record.args))
        return SECRET.sub("<secret>", super().format(record))

    @staticmethod
    def safe(arg):
        if arg is None or isinstance(arg, (int, float, str, type)):
            return arg
        kind = type(arg)
        if kind.__name__ == "CMsgClientLogonResponse":
            return Shown(f"<{kind.__name__} eresult={arg.eresult}>")
        if kind.__name__ not in SAFE_TYPES and not kind.__module__.startswith(SAFE_MODULES):
            return Shown(f"<{kind.__name__}>")
        text = repr(arg)
        if " object at 0x" in text:  # craft requests and replies have no repr of their own
            fields = {**getattr(arg, "__dict__", {}), **{n: getattr(arg, n, None) for n in getattr(arg, "__slots__", ())}}
            text = f"{kind.__name__}({', '.join(f'{k}={v!r}' for k, v in fields.items() if k != 'header')})"
        return Shown(text if len(text) <= MAX_ARG else f"{text[:MAX_ARG]}... ({len(text)} characters)")


class Shown(str):
    __repr__ = str.__str__


def ask(question):
    answer = input(f'{question} Type "yes": ').strip().lower() == "yes"
    log.info("%s -> %s", question, "yes" if answer else "skipped")
    return answer


def count(items, def_index):
    return sum(i.def_index == def_index for i in items.values())


def fresh(tf):
    """The backpack as the GC reports it after we re-enter the game, not our cached copy."""
    items = tf.update_inventory()
    log.debug("backpack: %s", [(i.id, i.def_index, i.quality, i.flags, i.origin, i.inventory) for i in items.values()])
    return items


def changed(before, after):
    gone, new = [before[i] for i in before.keys() - after.keys()], [after[i] for i in after.keys() - before.keys()]
    log.info("  used up: %s", [(i.id, i.def_index) for i in gone])
    log.info("  new:     %s", [(i.id, i.def_index) for i in new])
    return sorted(i.def_index for i in gone), sorted(i.def_index for i in new), {i.id for i in new}


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def step_states(tf):
    check(tf.state == "online", f"expected online after login, got {tf.state}")
    check(tf.items(), "the backpack is empty")
    check(tf.state == "in_game", f"expected in_game, got {tf.state}")


def step_threads(tf):
    sizes = []
    threads = [threading.Thread(target=lambda: sizes.append(len(tf.items()))) for _ in range(5)]
    [t.start() for t in threads], [t.join() for t in threads]
    check(len(sizes) == 5 and len(set(sizes)) == 1, f"threads saw different backpacks: {sizes}")


def step_idle(tf):
    items = tf.items()
    time.sleep(tf._idle + 2)
    check(tf.state == "online", f"expected online after {tf._idle} s without calls, got {tf.state}")
    check(tf.get_inventory() == items, "the backpack was not kept after leaving the game")
    check(tf.state == "online", "get_inventory() entered the game")
    check(fresh(tf).keys() == items.keys(), "the backpack differs after update_inventory()")


def step_reconnect(tf):
    before = tf.items()

    async def drop(client):
        await client.ws.socket.close()
    tf.run(drop)
    start = time.monotonic()
    while tf.state != "offline":
        check(time.monotonic() - start < 15, "the lost connection was not noticed")
        time.sleep(0.05)
    log.info("  offline, waiting for steam.py to reconnect (up to 30 s)")
    after = tf.items()
    log.info("  back after %.1f s", time.monotonic() - start)
    check(before.keys() == after.keys(), "the backpack differs after the reconnect")


def step_smelt(tf):
    before = fresh(tf)
    made = tf.metal.smelt("refined", 1)
    gone, new, ids = changed(before, fresh(tf))
    check(gone == [REFINED] and new == [RECLAIMED] * 3, "expected 1 refined -> 3 reclaimed")
    check(set(made) == ids, f"smelt() returned {made}")


def step_combine(tf):
    before = fresh(tf)
    made = tf.metal.combine("refined", 1)
    gone, new, ids = changed(before, fresh(tf))
    check(gone == [RECLAIMED] * 3 and new == [REFINED], "expected 3 reclaimed -> 1 refined")
    check(set(made) == ids, f"combine() returned {made}")


def step_sort(tf):
    before = fresh(tf)
    returned = tf.sort("class")
    check(tf.state == "online", f"expected online after sorting, got {tf.state}")
    after = fresh(tf)
    check(before.keys() == after.keys(), "sorting changed the set of items")
    check({i: x.inventory for i, x in returned.items()} == {i: x.inventory for i, x in after.items()},
          "sort() returned other positions than the GC reports")
    log.info("  items moved: %d", sum(before[i].inventory != after[i].inventory for i in before))


def step_fabricator(tf, fabricator_id, weapon_id):
    fabricator = tf.fabricator(fabricator_id)
    plan = fabricator.plan(weapon_id)
    for slot, item in plan.chosen:
        log.info("  slot %s: [%s] #%s", slot, item.id, item.def_index)
    check(not plan.problems, f"cannot craft: {plan.problems}")
    if not ask(f"Permanently destroy these {len(plan.chosen)} items and the fabricator?"):
        return
    before = fresh(tf)
    finished = fabricator.craft(weapon_id)
    changed(before, after := fresh(tf))
    log.info("  finished: %s, fabricator ID: %s", finished, fabricator.id)
    check(finished, "the recipe is not finished")
    check(not {i.id for _, i in plan.chosen} & after.keys(), "some of the items were not used")


def step_kit(tf):
    pairs, reasons, items = [], set(), fresh(tf)
    for kit in (i for i in items.values() if i.def_index in KITS):
        for weapon in items.values():
            try:
                recipe.check_kit(items, kit.id, weapon.id)
            except recipe.RecipeError as error:
                if "the kit is for" not in str(error):
                    reasons.add(str(error))
                continue
            pairs.append((kit, weapon))
    for reason in sorted(reasons):
        log.info("  not offered: %s", reason)
    check(pairs, "no tradable kit with a plain Unique weapon that it fits")
    names = tf.run(load_names)
    show_kit = lambda kit: f"{title(kit, names)} ({KIT_TYPES.get(kit.def_index, 'basic')}) [{kit.id}] #{kit.def_index}"
    show_weapon = lambda weapon: f"{title(weapon, names)} [{weapon.id}] #{weapon.def_index}"
    for number, (kit, weapon) in enumerate(pairs, 1):
        log.info("  %d: %s -> %s", number, show_kit(kit), show_weapon(weapon))
    choice = input("Number of the pair to use: ").strip()
    check(choice in map(str, range(1, len(pairs) + 1)), "no such number")
    kit, weapon = pairs[int(choice) - 1]
    if not ask(f"Permanently use up {show_kit(kit)} on {show_weapon(weapon)}?"):
        return
    made = tf.apply_kit(kit.id, weapon.id)
    changed(items, after := fresh(tf))
    log.info("  weapon ID: %d -> %d", weapon.id, made)
    check(kit.id not in after, "the kit is still in the backpack")
    check(made in after and after[made].def_index == weapon.def_index, "the weapon is not in the backpack")
    tier = recipe.attrs(after[made]).get(recipe.KILLSTREAK_TIER)
    check(tier, "the weapon has no killstreak")
    log.info("  killstreak tier attribute: %s, tradable: %s", tier.value_bytes.hex() or tier.value, recipe.tradable(after[made]))


def show(offer):
    for side in ("give", "receive"):
        log.info("  %s: %s", side, [(i.id, i.name) for i in getattr(offer, side)])


def step_trade_read(tf, confirmations):
    tf.leave_game()
    offers = tf.trade.offers()
    log.info("  active offers: %d sent, %d received", len(offers.sent), len(offers.received))
    tf._client.trade._expires = 0  # as if a day had passed
    check(tf.trade.offers() == offers, "the offers differ with a new web token")
    if confirmations:
        log.info("  waiting confirmations: %d", len(tf.trade._run(lambda trade: trade._confirmations())))
    check(tf.state == "online", f"trading entered the game: {tf.state}")


def cheapest_metal(items):
    metal = [i for i in items.values() if i.def_index in (5000, 5001, 5002) and not recipe.blocked(i)]
    check(metal, "no tradable metal in the backpack, put an item ID after --trade-item")
    return min(metal, key=lambda i: i.def_index).id


def find_gift(tf):
    gifts = [o for o in tf.trade.offers().received if o.receive and not o.give]
    check(gifts, "no received offer gives you items for free, send one from the other account first")
    for number, offer in enumerate(gifts, 1):
        log.info("  %d: offer %d from %d, gives you %s", number, offer.id, offer.partner_id, [i.name for i in offer.receive])
    choice = input("Number of the offer to accept: ").strip() if len(gifts) > 1 else "1"
    check(choice in map(str, range(1, len(gifts) + 1)), "no such number")
    return gifts[int(choice) - 1].id


def step_trade_item(tf, item_id):
    items = tf.items()
    item_id = item_id or cheapest_metal(items)
    check(item_id in items, f"item {item_id} is not in the backpack")
    url = input("Trade URL of your other account (it is not written to the log): ")
    found = re.search(r"partner=(\d+)&token=([\w-]+)", url)
    check(found, "this is not a trade URL")
    partner, token = int(found[1]) + FIRST_ID, found[2]
    secrets.add(token)
    ours, theirs = tf.trade.escrow(partner, token)
    log.info("  Steam would hold the items: ours %d days, theirs %d days", ours, theirs)
    item = tf.get_inventory()[item_id]
    if not ask(f"Offer [{item.id}] {METAL.get(item.def_index, f'#{item.def_index}')}, quality {item.quality}, to {partner} for nothing?"):
        return
    offer_id = tf.trade.send(partner, give=[item_id], token=token)
    log.info("  sent and confirmed: offer %d", offer_id)
    show(offer := tf.trade.offer(offer_id))
    check(offer.state == 2 and [i.id for i in offer.give] == [item_id] and offer.partner_id == partner,
          f"unexpected offer: {offer}")
    check(offer_id in [o.id for o in tf.trade.offers().sent], "the offer is not in offers()")
    if input('Accept it on the other account and press Enter, or type "cancel": ').strip().lower() == "cancel":
        tf.trade.cancel(offer_id)
        check(tf.trade.offer(offer_id).state == 6, "the offer is not canceled")
        check(item_id in fresh(tf), "the item is gone")
        return
    state = tf.trade.offer(offer_id).state
    check(state in (3, 11), f"the offer is not accepted, state {state}")
    check(item_id not in fresh(tf), "the item is still in the backpack")


def step_accept(tf, offer_id):
    offer_id = offer_id or find_gift(tf)
    show(offer := tf.trade.offer(offer_id))
    if not ask(f"Accept offer {offer_id} from {offer.partner_id}?"):
        return
    tf.trade.accept(offer_id)  # refuses if we would give anything
    for attempt in range(5):  # Steam needs a moment to move the items
        time.sleep(3)
        try:
            items = tf.trade.received(offer_id)
            break
        except tf2_gc.RecipeError as error:
            log.info("  %s", error)
    else:
        raise AssertionError("received() did not list the items")
    log.info("  received: %s", [(i.id, i.new_id, i.name) for i in items])
    check({i.new_id for i in items if i.app_id == 440} <= fresh(tf).keys(), "the new IDs are not in the backpack")


def step_decline(tf, offer_id):
    if not offer_id:
        received = [o.id for o in tf.trade.offers().received if o.state == 2]
        check(received, "no active received offer, send one from the other account first")
        offer_id = received[0]
    show(offer := tf.trade.offer(offer_id))
    if not ask(f"Decline offer {offer_id} from {offer.partner_id}?"):
        return
    try:
        tf.trade.decline(offer_id)
    finally:  # after an unclear reply, this shows what Steam did
        log.info("  state: %d -> %d", offer.state, state := tf.trade.offer(offer_id).state)
    check(state == 7, f"the offer is not declined, state {state}")
    check(offer_id not in [o.id for o in tf.trade.offers().received], "the offer is still in offers()")
    try:
        tf.trade.decline(offer_id)
    except tf2_gc.RecipeError as error:
        log.info("  a second decline is refused: %s", error)
    else:
        raise AssertionError("a declined offer was declined again")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--read-only", action="store_true")
    parser.add_argument("--fabricator", type=int, metavar="ID")
    parser.add_argument("--weapon", type=int, metavar="ID")
    parser.add_argument("--kit", action="store_true")
    parser.add_argument("--mafile", type=Path, metavar="FILE")
    parser.add_argument("--trade-item", type=int, metavar="ID", nargs="?", const=0)
    parser.add_argument("--accept", type=int, metavar="OFFER_ID", nargs="?", const=0)
    parser.add_argument("--decline", type=int, metavar="OFFER_ID", nargs="?", const=0)
    args = parser.parse_args()
    giving, accepting, declining = (value is not None for value in (args.trade_item, args.accept, args.decline))
    trading = giving or accepting or declining
    if trading and (args.read_only or args.fabricator or giving + accepting + declining > 1):
        parser.error("--trade-item, --accept and --decline are separate runs, without --read-only and --fabricator")
    if args.kit and (args.read_only or args.fabricator or trading):
        parser.error("--kit is a separate run")
    if giving and not args.mafile:
        parser.error("--trade-item needs --mafile to confirm the offer")
    guard = {}
    if args.mafile:
        try:
            data = json.loads(args.mafile.read_text("utf-8-sig"))
            guard = {name: data[name] for name in ("shared_secret", "identity_secret")}
        except (OSError, ValueError, KeyError):
            parser.error("cannot read --mafile: wrong path, or it is encrypted (remove the encryption in SDA)")
        secrets.update(guard.values())
    if (args.fabricator is None) != (args.weapon is None) or args.read_only and args.fabricator:
        parser.error("--fabricator and --weapon go together, and not with --read-only")

    file = logging.FileHandler(LOG_FILE, "w", encoding="utf-8")
    file.setFormatter(Redact("%(asctime)s.%(msecs)03d %(levelname)-7s %(threadName)s %(name)s: %(message)s", "%H:%M:%S"))
    screen = logging.StreamHandler(sys.stdout)
    screen.addFilter(logging.Filter("test_live"))
    screen.setLevel(logging.INFO)
    screen.setFormatter(logging.Formatter("%(message)s"))
    logging.basicConfig(level=logging.DEBUG, handlers=[file, screen])
    log.debug("%s, Python %s, steamio %s, args %s", platform.platform(), platform.python_version(), version("steamio"), args)

    steps = [("login and states", step_states, None), ("5 threads", step_threads, None),
             ("leaving the game when idle", step_idle, None), ("reconnect after a lost connection", step_reconnect, None)]
    if args.mafile and not trading:
        steps.append(("reading trades", lambda tf: step_trade_read(tf, True), None))
    if trading:
        steps = [("login and states", step_states, None),
                 ("reading trades", lambda tf: step_trade_read(tf, bool(guard)), None)]
        steps.append(("trade offer", lambda tf: step_trade_item(tf, args.trade_item), None) if giving
                     else ("decline", lambda tf: step_decline(tf, args.decline), None) if declining
                     else ("accept", lambda tf: step_accept(tf, args.accept), None))
    elif args.kit:
        steps = [("login and states", step_states, None), ("killstreak kit", step_kit, None)]
    elif not args.read_only:
        steps += [("smelt", step_smelt, "Smelt 1 refined into 3 reclaimed?"),
                  ("combine", step_combine, "Combine 3 reclaimed into 1 refined?"),
                  ("sort", step_sort, "Sort the backpack by class? Any manual layout will be lost.")]
    if args.fabricator:
        steps.append(("fabricator", lambda tf: step_fabricator(tf, args.fabricator, args.weapon), None))

    results = []
    try:
        with tf2_gc.login(session_file=SESSION_FILE, idle=5, **guard) as tf:
            secrets.add(tf._client.ws.refresh_token)
            try:
                for name, step, question in steps:
                    if question and not ask(question):
                        results.append(("skipped", name))
                        continue
                    log.info("== %s", name)
                    start = time.monotonic()
                    results.append(("FAILED", name))
                    step(tf)
                    results[-1] = ("ok", name)
                    log.info("  ok, %.1f s, state %s", time.monotonic() - start, tf.state)
            finally:  # a failed step is when addresses with tokens get into the log
                secrets.update(getattr(tf._client.ws, name, None) for name in ("refresh_token", "_access_token"))
                secrets.add(tf._client.trade._access)
    except tf2_gc.LoginRequired:
        log.exception("No saved login. Run `tf2-gc list` first.")
    except BaseException as error:  # a failed step stops the test: the backpack may not be what the next one expects
        log.error("STOPPED: %s: %s", type(error).__name__, error)
        log.debug("details", exc_info=True)
        if isinstance(error, TimeoutError):
            log.error("The items may already be gone. Check the backpack before running the test again.")
    log.info("== results")
    for result, name in results:
        log.info("%-8s%s", result, name)
    logging.shutdown()

    text = LOG_FILE.read_text("utf-8")
    if any(secret and secret in text for secret in secrets):
        LOG_FILE.unlink()
        sys.exit("The log contained a token or a secret, so it was deleted. Please report this.")
    print(f"Log: {LOG_FILE}")
    sys.exit(not results or any(result == "FAILED" for result, _ in results))


if __name__ == "__main__":
    main()
