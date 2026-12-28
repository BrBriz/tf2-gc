"""Checks without Steam: the real library classes and a fake GC. Run: python test_offline.py"""
import asyncio
import struct
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from steam._const import SET_PROTO_BIT
from steam.ext.tf2.protobufs import base, sdk
from steam.protobufs.headers import GCMessageHeader, ProtobufMessageHeader
from steam.protobufs.login import CMsgClientLogonResponse

from tf2_gc import client as g
from tf2_gc import recipe as r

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


def test_wire():
    msg = g.FulfillRequest(tool_item_id=11111111111,
                           consumption_components=[base.RecipeComponent(subject_item_id=22222222222, attribute_index=2000)])
    # The reference was encoded separately, with the node-tf2 schema (protobufjs).
    assert bytes(msg)[8:].endswith(bytes.fromhex("08c7b398b2291209088ee7b0e45210d00f"))
    assert struct.unpack_from("<I", bytes(msg))[0] == 0x80000000 | 1085


async def test_session():
    """GC -> cache -> request -> reply 1086 through the library's real message parsing."""
    client = g.Client()
    state = client._state
    sent, waiting, silent = [], [], []

    def push(emsg, body, proto=True):
        head = bytes(ProtobufMessageHeader()) if proto else bytes(GCMessageHeader())
        kind = SET_PROTO_BIT(emsg) if proto else emsg
        state.parse_gc_message(SimpleNamespace(appid=440, msgtype=kind, payload=struct.pack("<I", kind) + head + body))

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
                push(sdk.CacheSubscribed.MSG, raw(sdk.CacheSubscribed(objects=[
                    sdk.CacheSubscribedSubscribedType(type_id=1, object_data=[bytes(i) for i in ITEMS])])))
            elif m.MSG == 1085:
                push(1086, struct.pack("<hIQ", 0, 0, 77), proto=False)
            elif m.MSG == 1002:
                ok = m.recipe != 99
                push(1003, struct.pack("<hIh", m.recipe if ok else -1, 0, ok) + struct.pack("<Q", 900 + len(sent)) * ok,
                     proto=False)
            elif m.MSG == 1041:
                push(1058, b"", proto=False)

    client.ws = WS()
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
    assert len(sent) == before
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


async def rejected(call, error=r.RecipeError):
    try:
        await call
    except error:
        return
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
            if refresh_token == "old":  # a real Steam reply through steam.py's parsing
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
        await rejected(g.session(job, "vasya", "bad"), ValueError)
    finally:
        g.Client = real
    assert g.Client()._state.gc_parsers is not g.Client()._state.gc_parsers


def betterproto_bytes(m):
    import betterproto
    return betterproto.Message.__bytes__(m)


if __name__ == "__main__":
    test_recipe(), test_guards(), test_wire(), asyncio.run(test_session()), asyncio.run(test_login())
    print("All checks passed")
