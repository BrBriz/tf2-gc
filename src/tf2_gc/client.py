"""Steam + TF2 Game Coordinator session on top of steam.py (steamio)."""
import asyncio
import contextlib
import json
import os
import struct

import betterproto
from steam import Result
from steam.ext import tf2
from steam.ext.tf2.enums import BackpackSortType, EMsg
from steam.ext.tf2.protobufs import base, sdk, struct_messages, tf
from steam.gateway import RAISED_EXCEPTIONS
from steam.protobufs.login import CMsgClientLogonResponse
from steam.protobufs.msg import GCMessage, GCProtobufMessage

from . import recipe as rules

RESPONSES = {0: "OK", 1: "Denied", 2: "ServerError", 3: "Timeout", 4: "Invalid (malformed request)",
             5: "NoMatch (an item does not fit)", 6: "UnknownError", 7: "NotLoggedOn", 8: "FailedToCreate"}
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


class FulfillResponse(GCMessage, msg=EMsg.FulfillDynamicRecipeComponentResponse):
    """Not protobuf: MsgGCStandardResponse_t (int16 + uint32), then a uint64 with the fabricator's new ID."""

    __module__ = base.__name__

    def parse(self, data, /):
        _, self.code = struct.unpack_from("<hI", data)
        self.new_tool_id = struct.unpack_from("<Q", data, 6)[0] if len(data) >= 14 else 0
        return self


class Client(tf2.Client):
    """Keeps the raw items from the GC and does not depend on the Steam web inventory."""

    def __init__(self, **options):
        super().__init__(**options)
        self.items = {}
        self.loaded = asyncio.Event()
        self.rejected = asyncio.Event()
        self._gc_lock = asyncio.Lock()  # GC replies are not tied to requests, so send one at a time
        self._unanswered = set()
        self._token = None

    def _get_state(self, **options):
        state = super()._get_state(**options)
        # On the state, not the class: otherwise two concurrent sessions would mix up their backpacks.
        state.parsers = state.parsers | {CMsgClientLogonResponse.MSG: lambda _, m: self._on_logon(m)}
        state.gc_parsers = state.gc_parsers | {
            sdk.CacheSubscribed: lambda _, m: self._on_cache(m),
            sdk.SOCreate: lambda _, m: self._put(m),
            sdk.SOUpdate: lambda _, m: self._put(m),
            sdk.MultipleObjects: lambda _, m: [self._put(o) for o in m.objects] and None,
            sdk.SODestroy: lambda _, m: self._drop(m),
        }
        return state

    def _on_logon(self, msg):
        if msg.result in REJECTED:
            self.rejected.set()
        elif msg.result == Result.OK:
            self.loaded.clear()  # new connection: the backpack has to be received again

    async def _login(self, login_func, *args, **kwargs):
        await super()._login(self._reuse_token(login_func), *args, **kwargs)

    def _reuse_token(self, login_func):
        """Without this, steam.py logs in with the password after a disconnect and asks for a Steam Guard code again."""
        async def connect(client, *args, refresh_token=None, **kwargs):
            nudge = asyncio.create_task(self._nudge())
            try:
                ws = await login_func(client, *args, refresh_token=refresh_token or self._token, **kwargs)
            finally:
                nudge.cancel()
            self._token = ws.refresh_token
            self._tg.create_task(self._hello())
            return ws
        return connect

    async def _nudge(self, interval=2):
        """Re-requests our own profile: after a quick re-login, Steam drops the only request steam.py makes."""
        while True:
            await asyncio.sleep(interval)
            ws = self.ws
            if ws and ws.session_id:  # the session exists, but the login has not finished yet
                with contextlib.suppress(*RAISED_EXCEPTIONS):
                    await asyncio.wait_for(anext(ws.fetch_users((ws.id64,))), interval)

    async def _hello(self, interval=5):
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

    def _on_cache(self, msg):
        for group in msg.objects:
            if group.type_id == 1:
                parsed = (base.Item().parse(data) for data in group.object_data)
                self.items = {i.id: i for i in parsed}
                self.loaded.set()

    def _put(self, obj):
        if obj.type_id == 1:
            item = base.Item().parse(obj.object_data)
            self.items[item.id] = item

    def _drop(self, obj):
        if obj.type_id == 1:
            self.items.pop(base.Item().parse(obj.object_data).id, None)

    async def fulfill(self, tool_id, chosen, timeout=30):
        """Sends the request EXACTLY once. A timeout does not mean the items are safe."""
        request = FulfillRequest(tool_item_id=tool_id, consumption_components=[
            base.RecipeComponent(subject_item_id=item.id, attribute_index=slot) for slot, item in chosen])
        return await self._ask(request, FulfillResponse.MSG, timeout)

    async def craft(self, ids, recipe=-2, *, allow_untradable=False, allow_valuable=False, timeout=30):
        """Regular craft. Returns the IDs of the new items; recipe=-2: the GC picks the recipe.

        Sends the request EXACTLY once. A timeout does not mean the items are safe: check the backpack in a new session.
        """
        ids = list(ids)
        rules.check_inputs(self.items, ids, allow_untradable, allow_valuable)
        request = struct_messages.CraftRequest(recipe=recipe, items=ids)
        reply = await self._ask(request, EMsg.CraftResponse, timeout)
        if reply.recipe_id == -1:
            raise rules.RecipeError("the GC refused: the items do not fit the recipe")
        return list(reply.ids)

    async def smelt(self, metal, count=1):
        """Smelts `count` pieces of "refined" or "reclaimed" one at a time; stops at the first error."""
        made = []
        for item in rules.pick_metal(self.items, metal, count):
            made += await self.craft([item.id], rules.METAL[metal][1])
        return made

    async def sort(self, by, timeout=30):
        """Sorts the backpack the way the game does (see SORTS). Any manual layout is lost."""
        if by not in SORTS:
            raise rules.RecipeError(f"can only sort by: {', '.join(SORTS)}")
        await self._ask(base.SortItems(sort_type=SORTS[by]), EMsg.BackpackSortFinished, timeout)

    async def _ask(self, request, response, timeout):
        async with self._gc_lock:
            if response in self._unanswered:  # a late reply would go to this request
                raise rules.RecipeError("the previous request got no reply: check the backpack in a new session")
            self._unanswered.add(response)
            reply = self._state.ws.gc_wait_for(emsg=response, app_id=request.APP_ID)
            await self._state.ws.send_gc_message(request)
            result = await asyncio.wait_for(reply, timeout)
            self._unanswered.discard(response)
            return result


async def session(job, username=None, password=None, *, refresh_token=None, session_file=None, guard_code=None,
                  **secrets):
    """Logs in to Steam, waits for the backpack, runs `await job(client)` and returns its result.

    Login: username and password, `refresh_token`, or a `session_file` saved by an earlier login.
    `session_file` holds the key to the account. If Steam rejects it and a password is given, the login is retried with it.
    `guard_code`: async function that returns a Steam Guard code (by default the code is read from the console).
    `secrets`: `shared_secret` (codes are generated automatically), `identity_secret`.
    session() itself only raises LoginRequired before `job` starts, so it is safe to log in again after it.
    TimeoutError can only come from `job`; a failed login or a missing backpack raises RecipeError.
    """
    has_password = bool(username and password)
    saved = _load_token(session_file, username) if session_file else None  # also keeps us from overwriting a foreign file
    if saved and not refresh_token:
        started = False

        async def once(client):
            nonlocal started
            started = True
            return await job(client)

        try:
            return await _run(once, None, guard_code, refresh_token=saved, **secrets)
        except LoginRequired:
            if started or not has_password:  # started: job itself raised it, a retry would craft twice
                raise
    if not refresh_token and not has_password:
        raise LoginRequired("no saved session: a username and password or a refresh_token is required")

    def save(token):
        if session_file:
            _save_token(session_file, username, token)

    return await _run(job, save, guard_code, username, password, refresh_token=refresh_token, **secrets)


def _load_token(path, username):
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


def _save_token(path, username, token):
    # shortcut: 0600 only works on POSIX, Windows uses the folder's permissions; a shared PC needs keyring
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as file:
        os.chmod(path, 0o600)  # os.open does not change the mode of an existing file
        json.dump({"username": username, "refresh_token": token}, file)


class _Finished(Exception):
    """Makes steam.py's TaskGroup cancel its tasks: they wait forever for a reply Steam has dropped."""


async def _run(job, save, guard_code, *credentials, **login_options):
    limit = 120 if login_options.get("refresh_token") else 600  # with a password, a person still has to type the code
    try:
        async with Client() as client:
            if guard_code:
                client.code = guard_code

            async def ready():
                try:
                    async with asyncio.timeout(limit):
                        await client.loaded.wait()
                except TimeoutError:
                    raise rules.RecipeError(f"Steam or the GC did not respond within {limit} s, nothing was sent") from None
                # The GC does not need friends and chats, and after a quick re-login Steam sometimes does not send them.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(client.wait_until_ready(), 5)

            login = asyncio.create_task(client.login(*credentials, **login_options))
            rejected = asyncio.create_task(client.rejected.wait())
            tasks = [login, rejected]

            async def finish(coro, *watch):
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
