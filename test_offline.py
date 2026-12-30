"""Checks without Steam: the real library classes and a fake GC. Run: python test_offline.py"""
import asyncio
import base64
import json
import struct
import _thread
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import aiohttp
from aiohttp import web
from steam import Intents, Result
from steam._const import SET_PROTO_BIT
from steam.ext.tf2.protobufs import base, sdk
from steam.protobufs.client_server_2 import CMsgClientPlayingSessionState, CMsgGcClientFromGC
from steam.protobufs.headers import GCMessageHeader, ProtobufMessageHeader
from steam.protobufs.login import CMsgClientLogonResponse

import tf2_gc
from tf2_gc import client as g
from tf2_gc import recipe as r
from tf2_gc import trade as t

flt = lambda x: struct.pack("<f", x)


def comp(slot, **kw):
    return base.ItemAttribute(def_index=slot, value_bytes=bytes(g.ComponentAttribute(**kw)))


def item(id, d, q=6, flags=0, attrs=(), origin=4):
    return base.Item(id=id, def_index=d, quality=q, flags=flags, origin=origin, attribute=list(attrs))


def tier(n):
    return base.ItemAttribute(def_index=2025, value_bytes=flt(n))


def fabricator(id=1):
    return item(id, 20002, attrs=[
        comp(2000, item_quality=6, component_flags=8 | 16, attributes_string=f"2025{r.SEP}1", num_required=1),
        comp(2001, def_index=5706, item_quality=6, component_flags=12, num_required=3, num_fulfilled=1),
        comp(2009, def_index=6523, item_quality=6, component_flags=13, num_required=1)])


FAB = fabricator()
ITEMS = [FAB, item(10, 200, attrs=[tier(1)]), item(11, 200, q=11, attrs=[tier(1)]), item(12, 200, attrs=[tier(2)]),
         item(13, 200), item(14, 200, attrs=[tier(1), base.ItemAttribute(def_index=2053, value_bytes=flt(1))]),
         item(20, 5706), item(21, 5706, flags=1), item(22, 5706, flags=2), item(23, 5706), item(24, 5706), item(25, 5707)]
C = r.parse_components(FAB, g.ComponentAttribute)
ids = lambda p: [(s, i.id) for s, i in p.chosen]


def test_recipe():
    assert [i.id for i in ITEMS if r.matches(C[0], i)] == [10, 14]  # not Strange, not another tier
    p = r.build_plan(FAB, C, ITEMS, [10])
    assert ids(p) == [(2000, 10), (2001, 20), (2001, 23)] and not p.problems  # 2 of 3, without 21 and 22
    assert r.build_plan(FAB, C, ITEMS).problems           # never picks the weapon itself
    assert "Festivized" in r.build_plan(FAB, C, ITEMS, [14]).problems[0]
    assert r.build_plan(FAB, C, ITEMS, [12]).problems and r.build_plan(FAB, C, ITEMS, [999]).problems
    assert not r.build_plan(FAB, C, ITEMS, [14], allow_valuable=True).problems


def test_guards():
    number = lambda n: item(1, 574, attrs=[base.ItemAttribute(def_index=229, value_bytes=struct.pack("<I", n))])
    assert not r.value_warnings(number(757530)) and not r.value_warnings(number(101))  # every crafted weapon has one
    assert r.value_warnings(number(100)) == r.value_warnings(number(1)) == ["low craft number"]
    late, past = (base.ItemAttribute(def_index=211, value=int(time.time()) + d) for d in (3600, -3600))
    always = base.ItemAttribute(def_index=195, value_bytes=flt(1))
    assert r.tradable(item(1, 200, attrs=[past])) and not r.tradable(item(1, 200, attrs=[late, always]))
    for origin in (1, 14, 17, 18, 29):
        assert not r.tradable(item(1, 200, origin=origin)) and r.tradable(item(1, 200, origin=origin, attrs=[always]))
    assert not r.tradable(item(1, 761)) and r.tradable(item(1, 200))
    assert r.check_inputs({1: item(1, 200)}, [1])
    for bad in (item(1, 200, q=1), item(1, 200, q=3), item(1, 200, q=13), item(1, 200, q=14), item(1, 200, attrs=[tier(1)])):
        assert r.check_inputs({1: bad}, [1], allow_valuable=True)
        try:
            r.check_inputs({1: bad}, [1])
        except r.RecipeError:
            continue
        raise AssertionError(bad)


def test_kits():
    target = lambda n, **kw: base.ItemAttribute(def_index=2012, **(kw or {"value_bytes": flt(n)}))
    items = {i.id: i for i in (
        item(1, 6527, attrs=[target(205)]), item(2, 6523, attrs=[target(0, value=205), tier(2),
                                                                base.ItemAttribute(def_index=2014, value_bytes=flt(3))]),
        item(3, 5726), item(4, 6527), item(5, 6527, flags=1, attrs=[target(205)]), item(6, 5749),
        item(10, 205), item(11, 800), item(12, 200), item(13, 205, attrs=[tier(1)]), item(14, 205, flags=1),
        item(15, 205, q=11), item(16, 35))}
    for kit, weapon in (1, 10), (2, 10), (3, 10), (1, 11), (3, 11), (6, 16):  # 11: a variant of the same weapon
        assert [i.id for i in r.check_kit(items, kit, weapon)] == [kit, weapon]
    for kit, weapon, why in ((1, 12, "for weapon #205"), (4, 10, "for weapon"), (6, 10, "for weapon #35"), (1, 13, "already"),
                             (10, 11, "no such"), (1, 99, "no such"), (5, 10, "5: not tradable"), (1, 14, "14: not tradable"),
                             (1, 15, "Strange")):
        try:
            r.check_kit(items, kit, weapon)
        except r.RecipeError as error:
            assert why in str(error), error
        else:
            raise AssertionError((kit, weapon))
    assert r.check_kit(items, 5, 14, allow_untradable=True) and r.check_kit(items, 1, 15, allow_valuable=True)
    try:
        r.check_kit(items, 1, 13, True, True)  # no flag replaces a killstreak
    except r.RecipeError:
        return
    raise AssertionError


async def test_apply_kit():
    """Success is read from the backpack: with a new weapon ID, with the old one, and never from half of the changes."""
    kit, plain = item(1, 5726), item(10, 205)
    for made in (10, 50):
        client = g.Client()
        sent = []

        class WS:
            gc_listeners = []

            async def send_gc_message(self, m):
                sent.append(m)

        client.ws = WS()
        client.connected.set(), client.loaded.set()
        client.items = {i.id: i for i in (kit, plain, item(11, 205, attrs=[tier(1)]))}  # 11: not the one we changed
        await rejected(client.apply_kit(1, 11))
        assert not sent
        call = asyncio.create_task(client.apply_kit(1, 10))
        await asyncio.sleep(0.05)
        assert bytes(sent[0]).endswith(bytes.fromhex("0801100a")) and sent[0].MSG == 1082
        receive(client._state, 1083, b"\0" * 8, proto=False)  # the reply alone proves nothing
        client.items.pop(1)
        await asyncio.sleep(0.25)
        assert not call.done()
        if made != 10:
            client.items.pop(10)
        client.items[made] = item(made, 205, attrs=[tier(1)])
        assert await asyncio.wait_for(call, 5) == made and len(sent) == 1 and not client._unanswered

        client.items = {1: kit, 10: plain}
        await rejected(client.apply_kit(1, 10, timeout=0.01), TimeoutError)
        await rejected(client.apply_kit(1, 10))  # not sent again until the backpack is checked
        assert len(sent) == 2


def test_wire():
    msg = g.FulfillRequest(tool_item_id=11111111111,
                           consumption_components=[base.RecipeComponent(subject_item_id=22222222222, attribute_index=2000)])
    # The reference was encoded separately, with the node-tf2 schema (protobufjs).
    assert bytes(msg)[8:].endswith(bytes.fromhex("08c7b398b2291209088ee7b0e45210d00f"))
    assert struct.unpack_from("<I", bytes(msg))[0] == 0x80000000 | 1085


def receive(state, emsg, body, proto=True):
    head = bytes(ProtobufMessageHeader()) if proto else bytes(GCMessageHeader())
    kind = SET_PROTO_BIT(emsg) if proto else emsg
    head = struct.pack("<I", kind) + head if proto else head  # only protobuf messages repeat their number
    state.parsers[CMsgGcClientFromGC.MSG](state, CMsgGcClientFromGC(appid=440, msgtype=kind, payload=head + body))


def receive_backpack(state, items):
    receive(state, sdk.CacheSubscribed.MSG, betterproto_bytes(sdk.CacheSubscribed(objects=[
        sdk.CacheSubscribedSubscribedType(type_id=1, object_data=[bytes(i) for i in items])])))


async def test_session():
    """GC -> cache -> request -> reply 1086 through the library's real message parsing."""
    client = g.Client()
    state = client._state
    sent, waiting, silent = [], [], []

    def push(emsg, body, proto=True):
        receive(state, emsg, body, proto)

    class WS:
        gc_listeners = waiting

        def gc_wait_for(self, *, emsg, app_id):
            f = asyncio.get_running_loop().create_future()
            waiting.append(SimpleNamespace(msg=emsg, app_id=app_id, future=f, check=lambda _: True))
            return f

        async def send_gc_message(self, m):
            sent.append(m)
            if silent:
                return
            if m.MSG == 4006:
                receive_backpack(state, ITEMS)
            elif m.MSG == 1085:
                push(1086, struct.pack("<hIQ", 0, 0, 77), proto=False)
            elif m.MSG == 1002:
                ok = m.recipe != 99
                push(1003, struct.pack("<hIh", m.recipe if ok else -1, 0, ok) + struct.pack("<Q", 900 + len(sent)) * ok,
                     proto=False)
            elif m.MSG == 1041:
                push(1058, b"", proto=False)

    client.ws = WS()
    client.connected.set()
    raw = lambda m: betterproto_bytes(m)
    silent.append(True)
    hello = asyncio.create_task(client._hello(0.01))
    await asyncio.sleep(0.1)
    assert len(sent) > 1  # the GC is silent: keep sending hello
    silent.clear()
    await asyncio.wait_for(hello, 5)
    sent.clear()
    assert client.loaded.is_set() and set(client.items) == {i.id for i in ITEMS}
    push(sdk.SODestroy.MSG, raw(sdk.SODestroy(type_id=1, object_data=bytes(base.Item(id=25)))))
    push(sdk.SOCreate.MSG, raw(sdk.SOCreate(type_id=1, object_data=bytes(item(30, 5700)))))
    assert 25 not in client.items and 30 in client.items
    reply = await client.fulfill(1, r.build_plan(FAB, C, list(client.items.values()), [10]).chosen)
    assert (reply.code, reply.new_tool_id) == (0, 77) and len(sent) == 1 and not waiting

    client.items = {i.id: i for i in (item(40, 5002), item(41, 5002, flags=1), item(42, 5002), item(43, 5001),
                                      item(50, 200), item(51, 200, flags=2), item(52, 200, flags=1))}
    sent.clear()
    assert await client.smelt("refined", 2) == [901, 902]
    assert [(m.recipe, m.items) for m in sent] == [(23, [40]), (23, [42])]  # untradable 41 is left alone
    assert bytes(sent[0]).endswith(struct.pack("<hhQ", 23, 1, 40))
    await asyncio.gather(client.craft([50]), client.craft([52], 3, allow_untradable=True))
    assert [m.recipe for m in sent[2:]] == [-2, 3]
    await client.sort("class")
    assert sent[-1].sort_type == 101 and not waiting

    assert not {40, 42, 50, 52} & client.items.keys()  # used items are gone before the GC says so
    client.items |= {i.id: i for i in (item(50, 200), item(52, 200, flags=1))}
    before = len(sent)
    for bad in (client.smelt("refined", 3), client.smelt("scrap"), client.smelt("refined", 0), client.craft([]),
                client.craft([50, 50]), client.craft([51]), client.craft([52]), client.craft([999]), client.sort("name")):
        await rejected(bad)
    assert len(sent) == before  # rejected calls never reach the GC
    await rejected(client.craft([50], 99))  # the GC itself refuses

    silent.append(True)
    await rejected(client.craft([50], timeout=0.01), TimeoutError)
    silent.clear()
    before = len(sent)
    await rejected(client.craft([50]))  # a late reply must not go to a new craft
    await rejected(client.sort("class"))  # and nothing else may change the backpack until it is checked
    assert len(sent) == before
    client._unanswered.clear()
    await client.sort("class")

    silent.append(True)
    await rejected(client.craft([52], allow_untradable=True, timeout=0.01), TimeoutError)
    silent.clear()
    client._unanswered.clear()
    backpack, before = dict(client.items), len(sent)
    for blocked in (True, False):  # TF2 was started elsewhere, then closed
        client._on_playing(CMsgClientPlayingSessionState(playing_blocked=blocked))
        message = await rejected(client.sort("class"))
        assert "nothing more was sent" in message  # earlier crafts of a series may have gone through
    assert client.items == backpack and len(sent) == before
    client._playing = True

    client.loaded.set()
    client.dispatch("disconnect")
    await rejected(client.sort("class"))  # refused, not a timeout: nothing could have been sent
    assert len(sent) == before and not client._unanswered
    client.connected.set()
    async with asyncio.TaskGroup() as client._tg:
        client.loaded.set()
        push(base.ClientGoodbye.MSG, b"")  # the GC restarts and forgets us
        await rejected(client.sort("class"))
    assert client.loaded.is_set() and [m.MSG for m in sent[before:]] == [4006]  # greeted it again
    await client.sort("class")

    client._on_logon(CMsgClientLogonResponse(eresult=1))
    assert not client.loaded.is_set()  # after a reconnect we send hello again

    tokens = []

    async def login_func(_, *, refresh_token, cm_list):
        tokens.append(refresh_token)
        client.ws.refresh_token = "fresh"
        return client.ws

    connect = client._reuse_token(login_func)
    async with asyncio.TaskGroup() as client._tg:
        await connect(client, refresh_token=None, cm_list=None), await connect(client, refresh_token=None, cm_list=None)
    assert tokens == [None, "fresh"] and client.loaded.is_set()  # said hello and got the backpack

    asked = []

    async def fetch_users(ids):
        asked.append(ids)
        yield

    client.ws.session_id, client.ws.id64, client.ws.fetch_users = 1, 7, fetch_users
    nudge = asyncio.create_task(client._nudge(0.01))
    await asyncio.sleep(0.1)
    nudge.cancel()
    assert asked and asked[0] == (7,)


class Steam(g.Client):
    """Steam and the GC in one: remembers the backpack between games and answers every request."""
    refresh_token = "token"
    stuck, delay = False, 0.02

    async def login(self, *_, refresh_token=None):
        self.server, self.sent, self.presence, self.silent = {i.id: i for i in BACKPACK}, [], [], False
        self.ws = self
        self.gc_listeners, self.next_id = [], 1000
        if refresh_token == "old":
            self._state.parsers[CMsgClientLogonResponse.MSG](self._state, CMsgClientLogonResponse(eresult=5))
        elif not self.stuck:
            self.connected.set()
        await asyncio.sleep(600)

    async def change_presence(self, *, app=None, apps=()):
        self.presence.append(bool(app))

    def gc_wait_for(self, *, emsg, app_id):
        future = asyncio.get_running_loop().create_future()
        self.gc_listeners.append(SimpleNamespace(msg=emsg, app_id=app_id, future=future, check=lambda _: True))
        return future

    async def send_gc_message(self, m):
        assert self.presence[-1]  # the GC only talks to a client that is in the game
        self.sent.append(m)
        if m.MSG == 4006:
            return receive_backpack(self._state, self.server.values())
        await asyncio.sleep(self.delay)
        if self.silent:
            raise ConnectionError
        if m.MSG == 1041:
            return receive(self._state, 1058, b"", proto=False)
        if m.MSG == 1082:
            self.server.pop(m.tool_item_id), self.server.pop(m.subject_item_id)
            self.server[60] = item(60, 205, attrs=[tier(1)])
            return receive_backpack(self._state, self.server.values())
        used = m.items if m.MSG == 1002 else [m.tool_item_id, *(c.subject_item_id for c in m.consumption_components)]
        for i in used:
            del self.server[i]  # KeyError: used twice
            receive(self._state, sdk.SODestroy.MSG, betterproto_bytes(
                sdk.SODestroy(type_id=1, object_data=bytes(base.Item(id=i)))))
        if m.MSG == 1085:
            return receive(self._state, 1086, struct.pack("<hIQ", 0, 0, 0), proto=False)
        self.next_id += 1
        self.server[self.next_id] = made = item(self.next_id, {23: 5001, 5: 5002}[m.recipe])
        receive(self._state, sdk.SOCreate.MSG, betterproto_bytes(sdk.SOCreate(type_id=1, object_data=bytes(made))))
        receive(self._state, 1003, struct.pack("<hIhQ", m.recipe, 0, 1, self.next_id), proto=False)


BACKPACK = [FAB, item(50, 5726), item(51, 205), item(10, 200, attrs=[tier(1)]), item(20, 5706), item(23, 5706),
            *(item(i, 5002) for i in range(100, 110)), *(item(i, 5001) for i in range(200, 206))]


def test_live():
    """The background client: states, threads, timeouts, closing."""
    def fails(call, error=r.RecipeError):
        try:
            call()
        except error as exc:
            return str(exc)
        raise AssertionError(f"expected {error.__name__}")

    real, g.Client = g.Client, Steam
    try:
        fails(lambda: tf2_gc.login(refresh_token="old"), g.LoginRequired)
        with tf2_gc.login(refresh_token="t", idle=0.3) as tf:
            steam = tf._client
            assert tf.state == "online" and not steam.presence  # logged in, but not in the game
            assert len(tf.get_inventory()) == len(BACKPACK) and tf.state == "in_game"  # nothing known yet: load it
            with ThreadPoolExecutor(8) as pool:  # every thread gets its own metal
                made = list(pool.map(lambda _: tf.metal.smelt("refined"), range(8)))
            assert len({i for ids in made for i in ids}) == 8 and steam.presence == [True] and tf.state == "in_game"
            assert len(tf.metal.combine("refined", 2)) == 2 and [len(m.items) for m in steam.sent[-2:]] == [3, 3]
            fails(lambda: tf.metal.combine("scrap")), fails(lambda: tf.metal.combine("refined", 99))
            time.sleep(0.6)
            assert tf.state == "online" and steam.presence == [True, False]  # idle
            assert tf.get_inventory().keys() == steam.server.keys() and tf.state == "online"  # known without the game
            tf.get_inventory().clear()
            assert tf.get_inventory()  # it was a copy

            fab = tf.fabricator(1)
            assert fab.plan().problems and "weapon" in fails(fab.craft) and tf.state == "in_game"
            assert fab.craft(10) and 1 not in tf.items() and 10 not in tf.items()
            assert tf.apply_kit(50, 51) == 60 and 50 not in tf.items()
            assert tf.sort("class").keys() == steam.server.keys()
            assert tf.state == "online" and steam.presence == [True, False, True, False]
            for presence in ([True], [False, True]):  # loads it again even if we are in the game
                before = len(steam.presence)
                steam.server[999 + before] = item(999 + before, 5002)
                assert tf.update_inventory().keys() == steam.server.keys() == tf.get_inventory().keys()
                assert steam.presence[before:] == presence
            assert not [m for m in steam.sent[-2:] if m.MSG != 4006]  # and does not sort
            fails(lambda: tf.run(nested(tf)), RuntimeError)

            steam.silent = True
            fails(lambda: tf.craft([108], 23), TimeoutError)
            steam.silent = False
            count = len(steam.sent)
            assert tf.state == "online" and "resume" in fails(lambda: tf.sort("class")) and len(steam.sent) == count
            assert 108 in tf.items()  # reading is still allowed
            fails(lambda: tf.run(lambda client: client.sort("class")))  # run() is no way around it
            assert len([m for m in steam.sent if m.MSG != 4006]) == len([m for m in steam.sent[:count] if m.MSG != 4006])
            tf.resume()
            assert tf.craft([108], 23)

            blocked = lambda on: steam._on_playing(CMsgClientPlayingSessionState(playing_blocked=on))
            tf._loop.call_soon_threadsafe(blocked, True)
            assert "already running" in fails(tf.items) and tf.state == "online"
            tf._loop.call_soon_threadsafe(blocked, False)
            assert tf.items()

            tf.leave_game()
            presence = len(steam.presence)

            async def offers():
                return "offers"
            steam.trade.offers = offers
            assert tf.trade.offers() == "offers" and len(steam.presence) == presence  # trading stays out of the game
            assert "SteamID64" in fails(lambda: tf.trade.send(123, receive=[1])) and not tf.closed
            steam._connected_at = time.monotonic()  # just logged in: Steam still counts our previous session
            tf._loop.call_soon_threadsafe(blocked, True)
            threading.Timer(0.3, tf._loop.call_soon_threadsafe, (blocked, False)).start()
            assert tf.items()

            worker = threading.Thread(target=lambda: made.append(tf.metal.smelt("refined")))
            worker.start()
            time.sleep(0.01)
        worker.join()
        assert len(made) == 9 and tf.state == "offline" and tf.closed  # close() let the craft finish
        assert "closed" in fails(tf.items)

        Steam.delay = 0.3  # Python notices Ctrl+C within a second
        crafts = lambda: sum(m.MSG == 1002 for m in steam.sent)
        with tf2_gc.login(refresh_token="t") as tf:
            steam = tf._client
            tf.items()
            interrupt(0.05, lambda: tf.metal.smelt("refined", 10))
            tf.items()  # waits for its turn
            assert 0 < crafts() < 10
        with tf2_gc.login(refresh_token="t") as tf:
            steam = tf._client
            tf.items()
            worker = threading.Thread(target=lambda: made.append(fails(lambda: tf.metal.smelt("refined", 10))))
            worker.start()
            time.sleep(0.05)
        worker.join()
        assert "stopped" in made[-1] and 0 < crafts() < 10  # close() does not wait for the whole series

        Steam.stuck = True
        interrupt(0.3, lambda: tf2_gc.login(refresh_token="t"))
        assert not [t for t in threading.enumerate() if t.name == "tf2-gc"]  # no login is left behind
    finally:
        g.Client, Steam.stuck, Steam.delay = real, False, 0.02


def interrupt(delay, call):
    threading.Timer(delay, _thread.interrupt_main).start()
    try:
        call()
    except KeyboardInterrupt:
        return
    raise AssertionError("expected KeyboardInterrupt")


async def test_framing():
    """What goes over the wire, against the format of node-steam-user: an 18-byte header and nothing before it."""
    wire = []
    ws = g.WebSocket.__new__(g.WebSocket)

    async def send_proto(message):
        wire.append(message)

    ws.send_proto = send_proto
    await ws.send_gc_message(g.struct_messages.CraftRequest(recipe=23, items=[7]))
    assert (wire[0].appid, wire[0].msgtype) == (440, 1002)
    assert wire[0].payload == struct.pack("<HqqhhQ", 1, -1, -1, 23, 1, 7)

    state, got = g.Client()._state, []
    state.client.ws = SimpleNamespace(gc_listeners=[])
    state.gc_parsers = {**state.gc_parsers, g.struct_messages.CraftResponse: lambda _, m: got.append((m.recipe_id, list(m.ids)))}
    receive(state, 1003, struct.pack("<hIh", -1, 0, 0), proto=False)  # a refusal, as short as the live one
    receive(state, 1003, struct.pack("<hIhQ", 23, 0, 1, 7), proto=False)
    assert got == [(-1, []), (23, [7])]


async def test_lost_connection():
    """steam.py only reconnects on the bare exception, not on a group."""
    async def leave(error):
        ws = g.WebSocket.__new__(g.WebSocket)
        ws.tg, ws.socket = asyncio.TaskGroup(), Socket()
        await ws.tg.__aenter__()
        try:
            await ws.__aexit__(type(error), error, None)
        finally:
            closed.append(ws.socket.closed)

    class Socket:
        closed = False

        async def close(self):
            self.closed = True

    closed = []
    await rejected(leave(ConnectionResetError()), ConnectionResetError)
    await rejected(leave(ValueError()), ExceptionGroup)
    assert closed == [True, False]  # steam.py is about to open a new connection: the old one must not stay in the game

    client = g.Client()
    for client.ws in ("first", "second"):
        client.dispatch("connect")
        assert client._state.ws == client.ws  # steam.py would keep answering through the first one

    async def login_func(*_, **__):
        raise ExceptionGroup("", [ConnectionResetError()])

    client.ws = g.WebSocket.__new__(g.WebSocket)
    client.ws.socket = Socket()
    connect = client._reuse_token(login_func)
    await rejected(connect(client), ExceptionGroup)  # the first login fails for good
    client._token = "t"
    await rejected(connect(client), ConnectionResetError)  # a reconnect is tried again
    assert client.ws.socket.closed

    async def no_network(*_, **__):
        raise g.NoCMsFound("")

    client.ws.cm_list = "used up"
    await rejected(client._reuse_token(no_network)(client), ConnectionError)
    assert client.ws.cm_list is None  # an empty list would fail forever
    client._token = None
    await rejected(client._reuse_token(no_network)(client), g.NoCMsFound)  # the first login fails for good

    client._token = "t"
    client.rejected.set()
    await rejected(connect(client), ExceptionGroup)


def nested(tf):
    async def job(_):
        tf.items()
    return job


async def rejected(call, error=r.RecipeError):
    try:
        await call
    except error as exc:
        return str(exc)
    raise AssertionError(f"expected {error.__name__}")


async def test_login():
    """Session file, password fallback, errors without ExceptionGroup."""
    logins, jobs = [], []

    class Fake(g.Client):
        refresh_token = "new"

        async def login(self, username=None, password=None, *, refresh_token=None):
            logins.append(refresh_token or (username, password))
            if password == "bad":
                raise ValueError("login")
            if refresh_token == "busy":
                self._on_playing(CMsgClientPlayingSessionState(playing_blocked=True))
            elif refresh_token == "old":  # a real Steam reply through steam.py's parsing
                self._state.parsers[CMsgClientLogonResponse.MSG](self._state, CMsgClientLogonResponse(eresult=5))
            else:
                    self.loaded.set()
            self._tg.create_task(asyncio.sleep(60))  # session() does not wait for a stuck steam.py task
            await asyncio.sleep(60)

        async def wait_until_ready(self):
            await self.loaded.wait()

    async def job(client):
        jobs.append(client)
        return "done"

    async def bad_job(client):
        await client.smelt("refined")

    real, g.Client = g.Client, Fake
    try:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "s.token")
            await rejected(g.session(job, session_file=path), g.LoginRequired)
            assert not logins
            assert await g.session(job, "Vasya", "p", session_file=path) == "done"
            await g.session(job, session_file=path)
            await g.session(job, "vasya", session_file=path)
            assert logins == [("Vasya", "p"), "new", "new"]  # the password was needed once
            await rejected(g.session(job, "petya", session_file=path), g.LoginRequired)  # another account's file

            g._save_token(path, "vasya", "old")
            jobs.clear(), logins.clear()
            await rejected(g.session(job, session_file=path), g.LoginRequired)
            assert not jobs
            await g.session(job, "vasya", "p", session_file=path)
            assert logins == ["old", "old", ("vasya", "p")] and len(jobs) == 1
            assert g._load_token(path, None) == "new"

            async def nested(client):
                jobs.append(client)
                await g.session(job, session_file=Path(folder, "missing"))

            jobs.clear()
            await rejected(g.session(nested, "vasya", "p", session_file=path), g.LoginRequired)
            assert len(jobs) == 1  # LoginRequired from job does not run it twice

            path.write_text("[1, 2]")
            await rejected(g.session(job, "vasya", "p", session_file=path))
            await rejected(g.session(job, refresh_token="t", session_file=path))
            assert path.read_text() == "[1, 2]"  # the foreign file was not overwritten
        await rejected(g.session(bad_job, refresh_token="t"))
        g.BUSY_GRACE, grace = 0.05, g.BUSY_GRACE
        await asyncio.wait_for(rejected(g.session(job, refresh_token="busy")), 5)  # says so instead of waiting 120 s
        g.BUSY_GRACE = grace
        await rejected(g.session(job, "vasya", "bad"), ValueError)
    finally:
        g.Client = real
    assert g.Client()._state.gc_parsers is not g.Client()._state.gc_parsers


def betterproto_bytes(m):
    import betterproto
    return betterproto.Message.__bytes__(m)


PARTNER = t.FIRST_ID + 5


class SteamWeb:
    """Steam's web pages on a local server. `replies` are given out in order, `hits` is what was asked for."""

    def __init__(self):
        self.replies, self.hits, self.tokens = [], [], 0

    async def __call__(self, request):
        form = dict(await request.post())
        self.hits.append(SimpleNamespace(method=request.method, page=request.path, query=dict(request.query), form=form,
                                         cookies=dict(request.cookies)))
        assert self.replies, f"unexpected request: {request.method} {request.path}"
        reply = self.replies.pop(0)
        if reply is None:  # the connection breaks after Steam got the request
            request.transport.close()
            return web.Response()
        status, body = reply if isinstance(reply, tuple) else (200, reply)
        headers = {"Location": body or "https://steamcommunity.com/login/home/"} if status == 302 else {}
        if request.path == "/market/eligibilitycheck/":
            headers["Set-Cookie"] = "webTradeEligibility=yes; path=/"
        return web.Response(status=status, text=body if isinstance(body, str) else json.dumps(body), headers=headers)

    async def send_um_and_wait(self, request):
        assert request.refresh_token == "refresh"
        self.tokens += 1
        claims = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + 3600, "n": self.tokens}).encode())
        return SimpleNamespace(result=Result.OK, access_token=f"a.{claims.decode().rstrip('=')}.c")


def raw_offer(state=2, ours=True, give=(), receive=(), **extra):
    assets = lambda ids: [{"appid": 440, "contextid": "2", "assetid": str(i), "classid": "7", "instanceid": "0"} for i in ids]
    return {"tradeofferid": "77", "accountid_other": 5, "trade_offer_state": state, "is_our_offer": ours, "time_created": 1,
            "time_updated": 2, "items_to_give": assets(give), "items_to_receive": assets(receive), **extra}


def one(*args, **kw):
    return {"response": {"offer": raw_offer(*args, **kw), "descriptions": NAMES}}


NAMES = [{"classid": "7", "instanceid": "0", "market_hash_name": "Refined Metal"}]
WAITING = {"success": True, "conf": [{"id": "1", "type": 3, "creator_id": "77", "nonce": "x"},  # a market listing
                                     {"id": "2", "type": 2, "creator_id": "78", "nonce": "y"},  # another offer
                                     {"id": "3", "type": 2, "creator_id": "77", "nonce": "z"}]}


async def test_trade():
    """What is sent to Steam, and that nothing is ever sent twice."""
    fake = SteamWeb()
    server = web.AppRunner(web.Application())
    server.app.router.add_route("*", "/{page:.*}", fake)
    await server.setup()
    site = web.TCPSite(server, "localhost", 0)
    await site.start()
    address = f"http://localhost:{site._server.sockets[0].getsockname()[1]}"
    real = t.COMMUNITY, t.API, t.PAUSE
    t.COMMUNITY, t.API, t.PAUSE = address, address, 0
    client = g.Client()
    assert client._state.intents & Intents.TradeOffers == 0
    client.http._session = aiohttp.ClientSession()
    client.http.user = SimpleNamespace(id64=t.FIRST_ID + 1)
    fake.id64, fake.refresh_token, fake.server_offset = t.FIRST_ID + 1, "refresh", timedelta()
    client.ws = client._state.ws = fake
    client.identity_secret = base64.b64encode(b"secret").decode()
    trade = client.trade

    async def run(call, *replies, error=None):
        fake.replies, fake.hits = list(replies), []
        result = await rejected(call, error) if error else await call
        assert not fake.replies, f"not asked for: {fake.replies}"
        assert not isinstance(result, str) or "a.ey" not in result and "S3cret" not in result, "a token in the message"
        return result

    try:
        # reading: pages, names, a token Steam no longer takes
        page = lambda cursor, **offers: {"response": {**offers, "descriptions": NAMES, "next_cursor": cursor}}
        offers = await run(trade.offers(), page(5, trade_offers_sent=[raw_offer(give=[1])]),
                           page(0, trade_offers_received=[raw_offer(ours=False)]))
        assert offers.sent[0].give == [t.TradeItem(1, "Refined Metal", 440, 2)] and len(offers.received) == 1
        assert offers.sent[0].partner_id == PARTNER and [h.query["cursor"] for h in fake.hits] == ["0", "5"]
        assert not fake.hits[0].cookies and fake.tokens == 1  # the token is reused
        assert (await run(trade.offer(77), (403, ""), one())).id == 77 and fake.tokens == 2
        await run(trade.offer(77), (403, ""), (403, ""), error=r.RecipeError)
        await run(trade.offer(77), {"response": {}}, error=r.RecipeError)
        await run(trade.offer(77), {"response": {"offer": {"tradeofferid": "77"}}}, error=r.RecipeError)
        trade._expires = time.time() + 60  # about to expire
        count = fake.tokens
        await run(trade.offer(77), one())
        assert fake.tokens == count + 1

        # sending: our confirmation shows up late, only ours is confirmed
        assert await run(trade.send(PARTNER, [1], [2], "S3cret"), {"tradeofferid": "77"}, {"success": True, "conf": []},
                         one(9, give=[1]), WAITING, {"success": True}) == 77
        sent, allowed = fake.hits[0], fake.hits[-1]
        content = json.loads(sent.form["json_tradeoffer"])
        assert [a["assetid"] for side in ("me", "them") for a in content[side]["assets"]] == ["1", "2"]
        assert sent.form["partner"] == str(PARTNER) and json.loads(sent.form["trade_offer_create_params"]) == {
            "trade_offer_access_token": "S3cret"}
        assert sent.form["sessionid"] == sent.cookies["sessionid"] and "7656" in sent.cookies["steamLoginSecure"]
        assert (allowed.query["cid"], allowed.query["ck"], allowed.query["op"]) == ("3", "z", "allow")
        assert await run(trade.send(PARTNER, receive=[2]), {"tradeofferid": "77"}) == 77  # nothing to confirm
        # already confirmed on the phone
        assert await run(trade.send(PARTNER, [1]), {"tradeofferid": "77"}, {"success": True}, one(2, give=[1])) == 77

        # refused, or not known: either way one request and no second try
        for reply, error in (({"strError": "You cannot trade with X (15)"}, r.RecipeError),
                             ((500, {"strError": "Busy. (20)"}), r.RecipeError), ((302, ""), r.RecipeError),
                             ((401, ""), r.RecipeError), ((429, ""), r.RecipeError), ((500, ""), TimeoutError),
                             ((502, "<html>"), TimeoutError), ((500, {"strError": "Late (16)"}), TimeoutError),
                             ("<html>", TimeoutError), ({}, TimeoutError), (None, TimeoutError)):
            await run(trade.send(PARTNER, [1], token="S3cret"), reply, error=error)
            assert len(fake.hits) == 1, reply
        for call in (trade.send(PARTNER), trade.send(5, [1]), trade.send(PARTNER, [1, 1]), trade.send(PARTNER, [0]),
                     trade.send(PARTNER, ["x"]), trade.send(None, [1])):
            await run(call, error=r.RecipeError)

        # sent, but not confirmed: the caller learns which offer it is
        fake.replies = [{"tradeofferid": "77"}, WAITING, {"success": False}, {"success": True}, one(6, give=[1])]
        try:
            await trade.send(PARTNER, [1])
            raise AssertionError("expected TradeError")
        except tf2_gc.TradeError as error:
            assert error.offer_id == 77 and not fake.replies

        # accepting
        gift = one(2, False, receive=[2])
        await run(trade.accept(77), gift, {"tradeid": "9"})
        assert fake.hits[-1].page == "/tradeoffer/77/accept" and fake.hits[-1].form["partner"] == str(PARTNER)
        await run(trade.accept(77, [1]), one(2, False, give=[1]), {}, WAITING, {"success": True})
        for args, reply in (((77,), one(2, False, give=[1], receive=[2])), ((77, [3]), one(2, False, give=[1])),
                            ((77,), one(2, True, receive=[2])), ((77,), one(3, False, receive=[2])),
                            ((77,), one(2, False))):
            await run(trade.accept(*args), reply, error=r.RecipeError)
        await run(trade.accept(77), gift, None, error=TimeoutError)
        await run(trade.cancel(77), one(), {"tradeofferid": "77"})
        await run(trade.cancel(77), one(2, False), error=r.RecipeError)
        await run(trade.decline(77), gift, {"tradeofferid": "77"})
        assert [h.page for h in fake.hits if h.method == "POST"] == ["/tradeoffer/77/decline"]
        for reply in one(), one(9), one(3, False), one(7, False):  # ours, or no longer active
            await run(trade.decline(77), reply, error=r.RecipeError)
            assert not [h for h in fake.hits if h.method == "POST"]
        for reply, error in (({"strError": "No (11)"}, r.RecipeError), ({}, TimeoutError), (None, TimeoutError)):
            await run(trade.decline(77), gift, reply, error=error)
            assert len([h for h in fake.hits if h.method == "POST"]) == 1

        # after the trade
        done = one(3, False, receive=[2], tradeid="9")
        status = lambda number, **new: {"response": {"descriptions": NAMES, "trades": [{"status": number, "assets_received": [
            {"appid": 440, "contextid": "2", "assetid": "2", "classid": "7", "instanceid": "0", **new}]}]}}
        got = await run(trade.received(77), done, status(3, new_assetid="50"))
        assert got == [t.TradeItem(2, "Refined Metal", 440, 2, 50)]
        await run(trade.received(77), done, status(10), error=r.RecipeError)
        await run(trade.received(77), done, status(3), error=r.RecipeError)  # Steam does not know the new ID yet
        await run(trade.received(77), gift, error=r.RecipeError)
        days = "var g_daysMyEscrow = 0;\nvar g_daysTheirEscrow = 15;"
        assert await run(trade.escrow(PARTNER, "S3cret"), days) == (0, 15)
        assert fake.hits[0].query == {"partner": "5", "token": "S3cret"}
        # the first visit goes through a check that sets a cookie
        client.http._session.cookie_jar.clear()
        check = f"{address}/market/eligibilitycheck/?goto=%2Ftradeoffer%2Fnew%2F%3Fpartner%3D5"
        assert await run(trade.escrow(PARTNER), (302, check), (302, f"{address}/tradeoffer/new/"), days) == (0, 15)
        assert [h.page for h in fake.hits] == ["/tradeoffer/new/", "/market/eligibilitycheck/", "/tradeoffer/new/"]
        assert fake.hits[2].cookies["webTradeEligibility"] == "yes" and "steamLoginSecure" in fake.hits[2].cookies
        await run(trade.escrow(PARTNER), (302, f"{address}/elsewhere?x=S3cret"), error=r.RecipeError)
        message = await run(trade.escrow(PARTNER), '<div id="error_msg">\n  It&#39;s private </div>', error=r.RecipeError)
        assert message == "It's private"

        client.identity_secret = None
        await run(trade.send(PARTNER, [1]), error=r.RecipeError)
        await run(trade.accept(77, [1]), one(2, False, give=[1]), error=r.RecipeError)
    finally:
        t.COMMUNITY, t.API, t.PAUSE = real
        await client.http._session.close()
        await server.cleanup()


if __name__ == "__main__":
    test_recipe(), test_guards(), test_kits(), test_wire(), asyncio.run(test_apply_kit()), asyncio.run(test_session()), asyncio.run(test_login()), test_live()
    asyncio.run(test_framing()), asyncio.run(test_lost_connection()), asyncio.run(test_trade())
    print("All checks passed")
