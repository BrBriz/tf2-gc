"""Steam + TF2 Game Coordinator session on top of steam.py (steamio)."""
import asyncio
import contextlib
import functools
import json
import logging
import os
import struct
import time
from collections.abc import Awaitable, Callable
from typing import Any, Self, TypeVar

import betterproto
from steam import TF2, Intents, NoCMsFound, Result
from steam._const import CLEAR_PROTO_BIT, IS_PROTO
from steam.ext import tf2
from steam.ext.tf2.enums import BackpackSortType, EMsg
from steam.ext.tf2.protobufs import base, sdk, struct_messages, tf
from steam.ext.tf2.state import GCState
from steam.gateway import RAISED_EXCEPTIONS, SteamWebSocket
from steam.protobufs.client_server_2 import CMsgClientPlayingSessionState, CMsgGcClientFromGC, CMsgGcClientToGC
from steam.protobufs.login import CMsgClientLogonResponse
from steam.protobufs.msg import GCMessage, GCProtobufMessage

from . import recipe as rules
from .trade import Trades

log = logging.getLogger(__name__)
T = TypeVar("T")

RESPONSES = {0: "OK", 1: "Denied", 2: "ServerError", 3: "Timeout", 4: "Invalid (malformed request)",
             5: "NoMatch (an item does not fit)", 6: "UnknownError", 7: "NotLoggedOn", 8: "FailedToCreate"}
BUSY = "TF2 is already running on this account"
BUSY_GRACE = 10  # seconds; after a quick re-login Steam may still count our own previous session
ComponentAttribute = tf.CAttributeDynamicRecipeComponent
SORTS = {name.lower(): BackpackSortType[name] for name in ("Rarity", "Type", "Class", "Slot", "Date")}  # the in-game ones

# Rejections a retry cannot fix; steam.py keeps reconnecting on them forever.
REJECTED = {Result.InvalidPassword, Result.AccessDenied, Result.Revoked, Result.Expired, Result.AccountDisabled,
            Result.AccountLogonDenied, Result.InvalidSignature}


class LoginRequired(rules.RecipeError):
    """There is no saved session or Steam rejected it: a password login is needed."""


class FulfillRequest(GCProtobufMessage, msg=EMsg.FulfillDynamicRecipeComponent):
    __module__ = base.__name__  # steam.py determines the game from the class's module

    tool_item_id: int = betterproto.uint64_field(1)
    consumption_components: "list[RecipeComponent]" = betterproto.message_field(2)


FulfillRequest._betterproto = betterproto.ProtoClassMetadata(FulfillRequest)


class ApplyKitRequest(GCProtobufMessage, msg=EMsg.ApplyXifier):
    __module__ = base.__name__

    tool_item_id: int = betterproto.uint64_field(1)
    subject_item_id: int = betterproto.uint64_field(2)


ApplyKitRequest._betterproto = betterproto.ProtoClassMetadata(ApplyKitRequest)


class FulfillResponse(GCMessage, msg=EMsg.FulfillDynamicRecipeComponentResponse):
    """Not protobuf: MsgGCStandardResponse_t (int16 + uint32), then a uint64 with the fabricator's new ID."""

    __module__ = base.__name__

    def parse(self, data, /) -> Self:
        _, self.code = struct.unpack_from("<hI", data)
        self.new_tool_id = struct.unpack_from("<Q", data, 6)[0] if len(data) >= 14 else 0
        return self


def _lost_connection(group) -> BaseException | None:
    """steam.py's TaskGroup wraps a lost connection in an ExceptionGroup, which steam.py then fails to recognize:
    instead of reconnecting, the client dies. Returns the bare error, or None if the group holds anything else."""
    if group.split(RAISED_EXCEPTIONS)[1]:
        return None
    while isinstance(group, BaseExceptionGroup):
        group = group.exceptions[0]
    return group


class WebSocket(SteamWebSocket):
    async def send_gc_message(self, msg) -> None:
        """steam.py puts the message number before the header. For messages that are not protobuf the GC does not
        expect it, reads everything 4 bytes off and refuses the craft."""
        if isinstance(msg, GCProtobufMessage):
            return await super().send_gc_message(msg)
        msg.header.job_id_source = -1  # none
        message = CMsgGcClientToGC(appid=msg.APP_ID, msgtype=msg.MSG, payload=bytes(msg)[4:])
        message.header.routing_app_id = msg.APP_ID
        log.debug("to GC: %d %s", msg.MSG, message.payload.hex(" "))
        await self.send_proto(message)

    async def __aexit__(self, *args) -> None:
        try:
            await super().__aexit__(*args)
        except BaseExceptionGroup as group:
            if (error := _lost_connection(group)) is None:
                raise
            await self.drop()
            raise error from None

    async def drop(self) -> None:
        """The error may come from a web request while the socket is fine: without this, the old connection
        would live on and stay in the game next to the new one."""
        if keep_alive := getattr(self, "_keep_alive", None):
            keep_alive.stop()
        if not self.socket.closed:
            with contextlib.suppress(*RAISED_EXCEPTIONS):
                await self.socket.close()


class Client(tf2.Client):
    """Keeps the raw items from the GC and does not depend on the Steam web inventory."""

    def __init__(self, **options) -> None:
        # steam.py would poll trade offers in the background, and an error there drops the whole connection.
        super().__init__(**{"intents": Intents.Users | Intents.Messages | Intents.Chat | Intents.ChatGroups} | options)
        self.trade = Trades(self)
        self.items = {}
        self.inventory = None  # the last known backpack: the same dict as `items`, but kept after leaving TF2
        self.loaded = asyncio.Event()
        self.rejected = asyncio.Event()
        self.connected = asyncio.Event()
        self.busy = False  # TF2 is running on this account somewhere else
        self.stopped = lambda: False  # LiveClient: True stops a series of requests before the next one
        self._playing = True
        self._connected_at = float("-inf")
        self._greeting = None
        self._gc_lock = asyncio.Lock()  # GC replies are not tied to requests, so send one at a time
        self._unanswered = set()
        self._token = None

    def _get_state(self, **options) -> GCState:
        state = super()._get_state(**options)
        # On the state, not the class: otherwise two concurrent sessions would mix up their backpacks.
        state.parsers = state.parsers | {
            CMsgClientLogonResponse.MSG: lambda _, m: self._on_logon(m),
            CMsgGcClientFromGC.MSG: lambda _, m: self._on_gc(m),
            CMsgClientPlayingSessionState.MSG: lambda _, m: self._on_playing(m),
        }
        state.gc_parsers = state.gc_parsers | {
            sdk.CacheSubscribed: lambda _, m: self._on_cache(m),
            sdk.SOCreate: lambda _, m: self._put(m),
            sdk.SOUpdate: lambda _, m: self._put(m),
            sdk.MultipleObjects: lambda _, m: [self._put(o) for o in m.objects] and None,
            sdk.SODestroy: lambda _, m: self._drop(m),
            base.ClientGoodbye: lambda _, m: self._on_goodbye(),
        }
        return state

    def _on_logon(self, msg) -> None:
        if msg.result in REJECTED:
            self.rejected.set()
        elif msg.result == Result.OK:
            self.loaded.clear()  # new connection: the backpack has to be received again

    def _on_gc(self, msg) -> None:
        plain = not IS_PROTO(msg.msgtype)
        if plain or CLEAR_PROTO_BIT(msg.msgtype) == EMsg.ApplyXifierResponse:  # steam.py cannot decode this reply
            log.debug("from GC: %d %s", msg.msgtype, msg.payload.hex(" "))
        if plain:
            msg.payload = bytes(4) + msg.payload  # steam.py skips a message number that is not there
        return self._state.parse_gc_message(msg)

    def _on_playing(self, msg) -> None:
        self.busy = msg.playing_blocked
        if self.busy and self.loaded.is_set():  # the game was started elsewhere: give way to it
            items = self.items
            self._set_playing(False)
            self.items = items  # an empty backpack would look like the truth; _ask refuses anyway

    def _on_goodbye(self) -> None:
        """The GC is restarting: it forgets us until the next hello, while Steam stays connected."""
        self._state.parse_client_goodbye()
        self.loaded.clear()
        if self._playing:
            self._greet()

    def dispatch(self, event, *args, **kwargs) -> None:
        if event == "connect":
            vars(self._state).pop("ws", None)  # steam.py caches the first connection forever
        elif event == "disconnect":
            self.connected.clear()
            self.loaded.clear()
        super().dispatch(event, *args, **kwargs)

    @property
    def state(self) -> str:
        """"offline", "online" (logged in to Steam) or "in_game" (the GC has sent the backpack).

        Example return: "online"
        """
        if not self.connected.is_set():
            return "offline"
        return "in_game" if self.loaded.is_set() else "online"

    def _set_playing(self, playing) -> None:
        self._playing = playing
        self._state._apps = [TF2.to_proto()] if playing else []  # steam.py sends this again after a reconnect
        self.loaded.clear()
        self.items = {}
        if self._greeting:
            self._greeting.cancel()

    async def enter_game(self, timeout=60) -> None:  # after a disconnect steam.py waits up to 20 s
        """Makes sure we are in TF2 with a fresh backpack. Does nothing if we already are."""
        try:
            async with asyncio.timeout(timeout):
                await self.connected.wait()
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(self._connected_at + BUSY_GRACE - time.monotonic()):
                        while self.busy:
                            await asyncio.sleep(0.1)
                if self.busy:
                    raise rules.RecipeError(f"{BUSY}, nothing was sent")
                if not self._playing:
                    self._set_playing(True)
                    with contextlib.suppress(*RAISED_EXCEPTIONS):  # after a reconnect steam.py enters the game itself
                        await self.change_presence(app=TF2)
                    self._greet()
                await self.loaded.wait()
        except TimeoutError:
            await self.leave_game()
            if self.rejected.is_set():
                raise LoginRequired("Steam rejected the saved login, log in with a password") from None
            raise rules.RecipeError(f"Steam or the GC did not respond within {timeout} s, nothing was sent") from None

    async def leave_game(self) -> None:
        """Stays logged in to Steam. Leaving the game also makes Steam show the changes in the web inventory."""
        self._set_playing(False)
        if self.connected.is_set():
            with contextlib.suppress(*RAISED_EXCEPTIONS):
                await self.change_presence(apps=[])

    def _greet(self) -> None:
        if self._greeting:
            self._greeting.cancel()
        self._greeting = self._tg.create_task(self._hello())

    async def _login(self, login_func, *args, **kwargs) -> None:
        login_func = functools.partial(login_func.__func__, WebSocket)  # a classmethod of SteamWebSocket
        await super()._login(self._reuse_token(login_func), *args, **kwargs)

    def _reuse_token(self, login_func) -> Callable[..., Awaitable[SteamWebSocket]]:
        """Without this, steam.py logs in with the password after a disconnect and asks for a Steam Guard code again."""
        async def connect(client, *args, refresh_token=None, **kwargs) -> SteamWebSocket:
            nudge = asyncio.create_task(self._nudge())
            try:
                ws = await login_func(client, *args, refresh_token=refresh_token or self._token, **kwargs)
            except NoCMsFound as error:  # no network yet; steam.py would give up for good
                if not self._token:
                    raise
                self.ws.cm_list = None  # used up: the next attempt has to fetch a new one
                raise ConnectionError("no Steam server could be reached") from error
            except BaseExceptionGroup as group:
                error = _lost_connection(group)
                # Only retry a reconnect: the first login, or a token Steam has rejected, has to fail.
                if error is None or not self._token or self.rejected.is_set():
                    raise
                await self.ws.drop()
                raise error from None
            finally:
                nudge.cancel()
            self._token = ws.refresh_token
            self._connected_at = time.monotonic()
            self.connected.set()
            if self._playing:
                self._greet()
            return ws
        return connect

    async def _nudge(self, interval=2) -> None:
        """Re-requests our own profile: after a quick re-login, Steam drops the only request steam.py makes."""
        while True:
            await asyncio.sleep(interval)
            ws = self.ws
            if ws and ws.session_id:  # the session exists, but the login has not finished yet
                with contextlib.suppress(*RAISED_EXCEPTIONS):
                    await asyncio.wait_for(anext(ws.fetch_users((ws.id64,))), interval)

    async def _hello(self, interval=5) -> None:
        """steam.py does not greet the TF2 GC, and on a repeated login the GC itself stays silent."""
        ws = self.ws
        while not self.loaded.is_set():
            try:
                await ws.send_gc_message(base.ClientHello())
                await asyncio.wait_for(self.loaded.wait(), interval)
            except TimeoutError:
                continue
            except RAISED_EXCEPTIONS:  # the connection is closed, the new one sends its own hello
                return

    def _on_cache(self, msg) -> None:
        for group in msg.objects:
            if group.type_id == 1:
                parsed = (base.Item().parse(data) for data in group.object_data)
                self.items = self.inventory = {i.id: i for i in parsed}
                self.loaded.set()

    def _put(self, obj) -> None:
        if obj.type_id == 1:
            item = base.Item().parse(obj.object_data)
            self.items[item.id] = item

    def _drop(self, obj) -> None:
        if obj.type_id == 1:
            self.items.pop(base.Item().parse(obj.object_data).id, None)

    async def fulfill(self, tool_id, chosen, timeout=30) -> FulfillResponse:
        """Sends the request EXACTLY once. A timeout does not mean the items are safe.

        Example return: reply.code == 0 (OK, see RESPONSES), reply.new_tool_id == 0 (the recipe is finished)
        """
        request = FulfillRequest(tool_item_id=tool_id, consumption_components=[
            base.RecipeComponent(subject_item_id=item.id, attribute_index=slot) for slot, item in chosen])
        reply = await self._ask(request, FulfillResponse.MSG, timeout)
        if not reply.code:
            self._forget([item.id for _, item in chosen] + [tool_id])
        return reply

    def plan(self, fabricator_id, use=(), **allow) -> rules.Plan:
        """What fill() would use up, see recipe.build_plan.

        Example return: Plan(chosen=[(2000, Item(...)), (2001, Item(...))], problems=[])
        """
        fab = self.items.get(fabricator_id)
        if fab is None or fab.def_index not in rules.FABRICATORS:
            raise rules.RecipeError(f"fabricator {fabricator_id} is not in the backpack")
        components = rules.parse_components(fab, ComponentAttribute)
        return rules.build_plan(fab, components, list(self.items.values()), use, **allow)

    async def fill(self, fabricator_id, use=(), partial=False, **allow) -> int:
        """Checks the plan and puts the items into the fabricator. Returns its new ID, or 0 if the recipe is finished.

        Example return: 11000000020
        """
        plan = self.plan(fabricator_id, use, **allow)
        if not plan.chosen or plan.problems and not partial:
            raise rules.RecipeError("nothing was sent: " + ("; ".join(plan.problems) or "nothing to put in"))
        reply = await self.fulfill(fabricator_id, plan.chosen)
        if reply.code:
            raise rules.RecipeError(f"the GC refused: {RESPONSES.get(reply.code, reply.code)}")
        return reply.new_tool_id

    def _forget(self, ids) -> None:
        # The GC removes used items in a separate message; until then the next call could pick them again.
        for item_id in ids:
            self.items.pop(item_id, None)

    async def craft(self, ids, recipe=-2, *, allow_untradable=False, allow_valuable=False, timeout=30) -> list[int]:
        """Regular craft. Returns the IDs of the new items; recipe=-2: the GC picks the recipe.

        Sends the request EXACTLY once. A timeout does not mean the items are safe: check the backpack in a new session.

        Example return: [11000000010]
        """
        ids = list(ids)
        rules.check_inputs(self.items, ids, allow_untradable, allow_valuable)
        request = struct_messages.CraftRequest(recipe=recipe, items=ids)
        reply = await self._ask(request, EMsg.CraftResponse, timeout)
        if reply.recipe_id == -1:
            raise rules.RecipeError("the GC refused: the items do not fit the recipe")
        self._forget(ids)
        return list(reply.ids)

    async def smelt(self, metal, count=1) -> list[int]:
        """Smelts `count` pieces of "refined" or "reclaimed" one at a time; stops at the first error. Returns the new IDs.

        Example return: [11000000010, 11000000011, 11000000012]
        """
        made = []
        for item in rules.pick_metal(self.items, metal, count):
            made += await self.craft([item.id], rules.METAL[metal][1])
        return made

    async def combine(self, metal, count=1) -> list[int]:
        """Makes `count` pieces of "refined" or "reclaimed", 3 lower ones each; stops at the first error.

        Returns the new IDs.

        Example return: [11000000013]
        """
        made = []
        for group in rules.pick_for_combine(self.items, metal, count):
            made += await self.craft([item.id for item in group], rules.COMBINE[metal][1])
        return made

    async def apply_kit(self, kit_id, weapon_id, *, allow_untradable=False, allow_valuable=False, timeout=30) -> int:
        """Puts a killstreak kit on a weapon and uses the kit up. Returns the weapon's new ID.

        Sends the request EXACTLY once. The game ignores the GC's reply, so success is read from the backpack:
        a refusal by the GC is a TimeoutError as well.

        Example return: 11000000032
        """
        kit, weapon = rules.check_kit(self.items, kit_id, weapon_id, allow_untradable, allow_valuable)
        before = set(self.items)

        async def applied() -> int:
            while True:
                # Until the GC has removed both the kit and the plain weapon, nothing is certain.
                if kit.id not in self.items:
                    changed = [self.items[weapon.id]] if weapon.id in self.items else [
                        i for i in self.items.values() if i.id not in before and i.def_index == weapon.def_index]
                    for item in changed:
                        if rules.KILLSTREAK_TIER in rules.attrs(item):
                            return item.id
                await asyncio.sleep(0.1)

        request = ApplyKitRequest(tool_item_id=kit.id, subject_item_id=weapon.id)
        return await self._ask(request, EMsg.ApplyXifierResponse, timeout, applied)

    async def sort(self, by, timeout=30) -> None:
        """Sorts the backpack the way the game does (see SORTS). Any manual layout is lost."""
        if by not in SORTS:
            raise rules.RecipeError(f"can only sort by: {', '.join(SORTS)}")
        await self._ask(base.SortItems(sort_type=SORTS[by]), EMsg.BackpackSortFinished, timeout)

    async def _ask(self, request, response, timeout, done=None) -> Any:
        """Sends one request and returns the GC's `response`, or the result of `done()` if the reply says nothing."""
        async with self._gc_lock:
            if self._unanswered:  # the items may be gone, and a late reply would go to this request
                raise rules.RecipeError("an earlier request got no reply: check the backpack, then call "
                                        "LiveClient.resume() or start a new session")
            if self.stopped():
                raise rules.RecipeError("stopped, nothing more was sent")
            if self.busy:
                raise rules.RecipeError(f"{BUSY}, nothing more was sent")
            if not self._playing or self.state != "in_game":  # also while steam.py is reconnecting
                raise rules.RecipeError("not in TF2, nothing more was sent: call enter_game() first")
            self._unanswered.add(response)
            reply = done() if done else self._state.ws.gc_wait_for(emsg=response, app_id=request.APP_ID)
            try:
                await self._state.ws.send_gc_message(request)
            except RAISED_EXCEPTIONS as error:  # it may or may not have left
                if done:
                    reply.close()
                raise TimeoutError("the connection was lost while sending the request") from error
            result = await asyncio.wait_for(reply, timeout)
            self._unanswered.discard(response)
            return result


async def session(job: Callable[[Client], Awaitable[T]], username=None, password=None, *, refresh_token=None,
                  session_file=None, guard_code=None, play=True, **secrets) -> T:
    """Logs in to Steam, waits for the backpack, runs `await job(client)` and returns its result.

    Login: username and password, `refresh_token`, or a `session_file` saved by an earlier login.
    `session_file` holds the key to the account. If Steam rejects it and a password is given, the login is retried with it.
    `guard_code`: async function that returns a Steam Guard code (by default the code is read from the console).
    `play=False`: only log in to Steam; `job` calls `client.enter_game()` when it needs the backpack.
    `secrets`: `shared_secret` (codes are generated automatically), `identity_secret`.
    session() itself only raises LoginRequired before `job` starts, so it is safe to log in again after it.
    TimeoutError can only come from `job`; a failed login or a missing backpack raises RecipeError.

    Example return: whatever `job` returned, for example 1223 for a `job` that returns len(client.items)
    """
    has_password = bool(username and password)
    saved = _load_token(session_file, username) if session_file else None  # also keeps us from overwriting a foreign file
    if saved and not refresh_token:
        started = False

        async def once(client) -> T:
            nonlocal started
            started = True
            return await job(client)

        try:
            return await _run(once, None, guard_code, play, refresh_token=saved, **secrets)
        except LoginRequired:
            if started or not has_password:  # started: job itself raised it, a retry would craft twice
                raise
    if not refresh_token and not has_password:
        raise LoginRequired("no saved session: a username and password or a refresh_token is required")

    def save(token) -> None:
        if session_file:
            _save_token(session_file, username, token)

    return await _run(job, save, guard_code, play, username, password, refresh_token=refresh_token, **secrets)


def _load_token(path, username) -> str | None:
    try:
        with open(path, encoding="utf-8") as file:
            data = json.load(file)
        owner, token = data["username"], data["refresh_token"]
    except FileNotFoundError:
        return None
    except (ValueError, KeyError, TypeError):  # leave foreign files alone, otherwise the login would overwrite them
        raise rules.RecipeError(f"{path}: not a tf2-gc session file") from None
    # Another account's file will not do: a craft in the wrong backpack cannot be undone.
    return token if username is None or username.casefold() == (owner or "").casefold() else None


def _save_token(path, username, token) -> None:
    # shortcut: 0600 only works on POSIX, Windows uses the folder's permissions; a shared PC needs keyring
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as file:
        os.chmod(path, 0o600)  # os.open does not change the mode of an existing file
        json.dump({"username": username, "refresh_token": token}, file)


class _Finished(Exception):
    """Makes steam.py's TaskGroup cancel its tasks: they wait forever for a reply Steam has dropped."""


async def _run(job: Callable[[Client], Awaitable[T]], save, guard_code, play, *credentials, **login_options) -> T:
    limit = 120 if login_options.get("refresh_token") else 600  # with a password, a person still has to type the code
    try:
        async with Client() as client:
            if guard_code:
                client.code = guard_code
            if not play:
                client._set_playing(False)

            async def ready() -> None:
                try:
                    async with asyncio.timeout(limit):
                        if not play:
                            await client.connected.wait()
                            return
                        while not client.loaded.is_set():
                            busy = client.busy
                            with contextlib.suppress(TimeoutError):
                                await asyncio.wait_for(client.loaded.wait(), BUSY_GRACE)
                            if busy and client.busy and not client.loaded.is_set():
                                raise rules.RecipeError(f"{BUSY}, nothing was sent")
                except TimeoutError:
                    raise rules.RecipeError(f"Steam or the GC did not respond within {limit} s, nothing was sent") from None
                # The GC does not need friends and chats, and after a quick re-login Steam sometimes does not send them.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(client.wait_until_ready(), 5)

            login = asyncio.create_task(client.login(*credentials, **login_options))
            rejected = asyncio.create_task(client.rejected.wait())
            tasks = [login, rejected]

            async def finish(coro, *watch) -> Any:
                task = asyncio.create_task(coro)
                tasks.append(task)
                await asyncio.wait({task, login, *watch}, return_when=asyncio.FIRST_COMPLETED)
                if task.done():
                    return await task
                if rejected in watch and rejected.done():
                    raise LoginRequired("Steam rejected the saved login, log in with a password")
                await login  # shows the reason if the login failed
                raise rules.RecipeError("the Steam session ended before the job finished")

            try:
                await finish(ready(), rejected)
                if save:
                    save(client.refresh_token)
                result = await finish(job(client))
                raise _Finished
            finally:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except BaseExceptionGroup as group:  # steam.py wraps errors in a group through its own TaskGroup
        error = group
        while isinstance(error, BaseExceptionGroup) and len(error.exceptions) == 1:
            error = error.exceptions[0]
        if group.subgroup(_Finished):
            return result
        raise error
