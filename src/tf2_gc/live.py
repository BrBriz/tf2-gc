"""A client that stays logged in to Steam in a background thread. Its methods can be called from any thread."""
from __future__ import annotations

import asyncio
import atexit
import threading
from collections.abc import Awaitable, Callable, Coroutine
from concurrent.futures import FIRST_COMPLETED, CancelledError, Future, wait
from typing import Any, Self, TypeVar

from steam.ext.tf2.protobufs.base import Item

from .client import Client, session
from .recipe import Plan, RecipeError
from .trade import Offer, Offers, TradeItem, Trades

T = TypeVar("T")


def login(username=None, password=None, *, idle=60, **options) -> LiveClient:
    """Logs in to Steam and returns a LiveClient. Takes the same login options as session().

    `idle`: how many seconds after the last call to leave TF2 (Steam stays connected); None: never.

    Example return: LiveClient with state "online"
    """
    return LiveClient(username, password, idle=idle, **options)


async def _items(client) -> dict[int, Item]:
    return dict(client.items)


class LiveClient:
    """Every call enters TF2 if needed, waits for its turn and blocks until the result is known."""

    def __init__(self, username=None, password=None, *, idle=60, **options) -> None:
        self.metal = Metal(self)
        self.trade = Trade(self)
        self._login = username, password, options
        self._idle = idle
        self._idle_task = None
        self._error = None
        self._ready, self._done = Future(), Future()
        self._thread = threading.Thread(target=self._work, name="tf2-gc", daemon=True)
        self._thread.start()
        try:
            while not wait([self._ready], 1).done:  # a wait without a timeout would ignore Ctrl+C on Windows
                pass
        except BaseException:  # nobody could close this login later
            self._abandon()
            raise
        self._ready.result()
        atexit.register(self.close)

    def _abandon(self) -> None:
        while not hasattr(self, "_task") and self._thread.is_alive():
            self._thread.join(0.01)
        try:
            self._loop.call_soon_threadsafe(self._task.cancel)
        except (AttributeError, RuntimeError):  # it has already ended by itself
            pass
        self._thread.join(10)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_) -> None:
        self.close()

    @property
    def state(self) -> str:
        """"offline", "online" (logged in to Steam) or "in_game".

        Example return: "online"
        """
        return "offline" if self._done.done() else self._client.state

    @property
    def closed(self) -> bool:
        """True once this client has ended, by close() or by an error: a new login() is needed.

        Example return: False
        """
        return self._done.done()

    def items(self) -> dict[int, Item]:
        """A copy of the current backpack: item ID -> item. Enters TF2 if needed.

        Example return: {11000000001: Item(id=11000000001, def_index=5000, quality=6, ...), ...}
        """
        return self.run(_items)

    def get_inventory(self) -> dict[int, Item]:
        """A copy of the last known backpack, right away and without entering TF2. Loads it if there is none yet.

        Example return: {11000000001: Item(id=11000000001, def_index=5000, quality=6, ...), ...}
        """
        inventory = self._client.inventory
        return self.items() if inventory is None else dict(inventory)

    def update_inventory(self) -> dict[int, Item]:
        """Loads the backpack from the GC again, even if we are already in TF2, and returns a copy.

        Example return: {11000000001: Item(id=11000000001, def_index=5000, quality=6, ...), ...}
        """
        return self._start(_items, reload=True)

    def craft(self, ids, recipe=-2, **allow) -> list[int]:
        """Regular craft, see Client.craft. Returns the IDs of the new items.

        Example return: [11000000010]
        """
        return self._change(lambda client: client.craft(ids, recipe, **allow))

    def apply_kit(self, kit_id, weapon_id, **allow) -> int:
        """Puts a killstreak kit on a weapon, see Client.apply_kit. Returns the weapon's new ID.

        Example return: 11000000032
        """
        return self._change(lambda client: client.apply_kit(kit_id, weapon_id, **allow))

    def sort(self, by) -> dict[int, Item]:
        """See Client.sort. Leaves TF2 afterwards, so that Steam gets the new layout. Returns the sorted backpack.

        Example return: {11000000001: Item(id=11000000001, def_index=5000, quality=6, ...), ...}
        """
        async def job(client) -> dict[int, Item]:
            await client.sort(by)
            return await _items(client)
        return self._change(job, leave=True)

    def fabricator(self, fabricator_id) -> Fabricator:
        """A killstreak fabricator from the backpack. Sends nothing by itself.

        Example return: Fabricator with id 11000000020
        """
        return Fabricator(self, fabricator_id)

    def run(self, job: Callable[[Client], Awaitable[T]]) -> T:
        """Runs `await job(client)` as one operation: nothing else touches the backpack in the meantime.

        Example return: whatever `job` returned, for example 1223 for a `job` that returns len(client.items)
        """
        return self._start(job)

    def leave_game(self) -> None:
        """Leaves TF2 now instead of waiting for `idle`. The next call enters it again."""
        async def leave() -> None:
            async with self._lock:
                await self._client.leave_game()
        self._call(leave())

    def resume(self) -> None:
        """Allows changes again after a TimeoutError. Call it only once you have checked items()."""
        async def allow() -> None:
            async with self._lock:
                self._client._unanswered.clear()
        self._call(allow())

    def close(self) -> None:
        """Waits for the current request, stops the operation before its next one and logs out."""
        atexit.unregister(self.close)
        if not self._done.done():
            try:
                self._loop.call_soon_threadsafe(self._stop.set)
            except RuntimeError:  # the loop has just closed by itself
                pass
            if threading.current_thread() is not self._thread:
                while self._thread.is_alive():  # a process that exits earlier would lose the reply to a craft
                    self._thread.join(1)

    def _change(self, job: Callable[[Client], Awaitable[T]], leave=False) -> T:
        return self._start(job, True, leave)

    def _start(self, job: Callable[[Client], Awaitable[T]], changes=False, leave=False, reload=False, play=True) -> T:
        interrupted = threading.Event()
        return self._call(self._operation(job, interrupted, changes, leave, reload, play), interrupted)

    async def _operation(self, job: Callable[[Client], Awaitable[T]], interrupted, changes, leave, reload, play) -> T:
        async with self._lock:
            if interrupted.is_set():
                raise RecipeError("interrupted, nothing was sent")
            if self._stop.is_set():
                raise RecipeError("the client is closed, nothing was sent")
            if changes and self._client._unanswered:
                raise RecipeError("an earlier request got no reply: check items(), then call resume()")
            if not play:
                try:
                    await asyncio.wait_for(self._client.connected.wait(), 60)
                except TimeoutError:
                    raise RecipeError("no connection to Steam, nothing was sent") from None
                return await job(self._client)
            self._client.stopped = lambda: interrupted.is_set() or self._stop.is_set()
            if self._idle_task:
                self._idle_task.cancel()
            try:
                if reload and self._client.state == "in_game":
                    await self._client.leave_game()
                await self._client.enter_game()
                return await job(self._client)
            except TimeoutError:
                leave = True  # the next call then gets a fresh backpack
                raise
            finally:
                if leave:
                    await self._client.leave_game()
                elif self._idle is not None:
                    self._idle_task = asyncio.create_task(self._leave_when_idle())

    async def _leave_when_idle(self) -> None:
        await asyncio.sleep(self._idle)
        async with self._lock:
            await self._client.leave_game()

    def _call(self, coro: Coroutine[Any, Any, T], interrupted=None) -> T:
        if threading.current_thread() is self._thread:
            coro.close()
            raise RuntimeError("inside run(), use the client passed to the job")
        try:
            if self._done.done():
                raise RuntimeError
            future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        except RuntimeError:
            coro.close()
            raise RecipeError("the client is closed, nothing was sent") from self._error
        try:
            while not wait([future, self._done], 1, FIRST_COMPLETED).done:
                pass
        except BaseException:  # Ctrl+C: let the request that was sent finish, but do not send the next one
            if interrupted:
                interrupted.set()
            raise
        try:
            if future.done():
                return future.result()
        except CancelledError:
            pass
        raise TimeoutError("the Steam session ended before the reply: check the backpack")

    def _work(self) -> None:
        error = RecipeError("the Steam session ended during login")
        try:
            asyncio.run(self._main())
        except BaseException as exc:
            error = self._error = exc
        finally:
            if not self._ready.done():
                self._ready.set_exception(error)
            self._done.set_result(None)

    async def _main(self) -> None:
        self._loop, self._lock, self._stop = asyncio.get_running_loop(), asyncio.Lock(), asyncio.Event()
        self._task = asyncio.current_task()
        username, password, options = self._login
        del self._login
        await session(self._serve, username, password, play=False, **options)

    async def _serve(self, client) -> None:
        self._client = client
        self._ready.set_result(None)
        await self._stop.wait()
        async with self._lock:  # never leave in the middle of a craft
            pass


class Metal:
    def __init__(self, live) -> None:
        self._live = live

    def smelt(self, metal, count=1) -> list[int]:
        """Smelts `count` pieces of "refined" or "reclaimed" into 3 lower ones each. Returns the new IDs.

        Example return: [11000000010, 11000000011, 11000000012]
        """
        return self._live._change(lambda client: client.smelt(metal, count))

    def combine(self, metal, count=1) -> list[int]:
        """Makes `count` pieces of "refined" or "reclaimed" from 3 lower ones each. Returns the new IDs.

        Example return: [11000000013]
        """
        return self._live._change(lambda client: client.combine(metal, count))


class Trade:
    """Trade offers, see trade.Trades. Never enters TF2, and works while TF2 is running elsewhere."""

    def __init__(self, live) -> None:
        self._live = live

    def _run(self, job: Callable[[Trades], Awaitable[T]]) -> T:
        return self._live._start(lambda client: job(client.trade), play=False)

    def offers(self) -> Offers:
        """The active offers: `sent` and `received`.

        Example return: Offers(sent=[Offer(...)], received=[])
        """
        return self._run(lambda trade: trade.offers())

    def offer(self, offer_id) -> Offer:
        """One offer, active or not.

        Example return: Offer(id=7000000001, partner_id=76561197960278073, state=2, is_our_offer=True, ...)
        """
        return self._run(lambda trade: trade.offer(offer_id))

    def send(self, partner_id, give=(), receive=(), token=None, message="") -> int:
        """Sends an offer, confirms it and returns its ID. TimeoutError: it may exist, look for it in offers().

        Example return: 7000000001
        """
        return self._run(lambda trade: trade.send(partner_id, give, receive, token, message))

    def accept(self, offer_id, give=()) -> None:
        """Accepts an offer we received. Refuses if it takes an item that is not listed in `give`."""
        return self._run(lambda trade: trade.accept(offer_id, give))

    def cancel(self, offer_id) -> None:
        """Cancels an offer we sent."""
        return self._run(lambda trade: trade.cancel(offer_id))

    def decline(self, offer_id) -> None:
        """Declines an offer we received."""
        return self._run(lambda trade: trade.decline(offer_id))

    def confirm(self, offer_id) -> None:
        """Tries the confirmation again after a TradeError."""
        return self._run(lambda trade: trade.confirm(offer_id))

    def received(self, offer_id) -> list[TradeItem]:
        """The items we got in a completed trade: `id` is the partner's old one, `new_id` is ours.

        Example return: [TradeItem(id=11000000005, name="Scrap Metal", app_id=440, context_id=2, new_id=11000000009)]
        """
        return self._run(lambda trade: trade.received(offer_id))

    def escrow(self, partner_id, token=None) -> tuple[int, int]:
        """Days Steam would hold (our items, their items). RecipeError if a trade is not possible.

        Example return: (0, 15)
        """
        return self._run(lambda trade: trade.escrow(partner_id, token))


class Fabricator:
    def __init__(self, live, fabricator_id) -> None:
        self._live = live
        self.id = fabricator_id

    def plan(self, *weapons, **allow) -> Plan:
        """What craft() would use up: `chosen` and `problems`. Changes nothing.

        Example return: Plan(chosen=[(2000, Item(...)), (2001, Item(...))], problems=[])
        """
        async def job(client) -> Plan:
            return client.plan(self.id, weapons, **allow)
        return self._live.run(job)

    def craft(self, *weapons, partial=False, **allow) -> bool:
        """Puts in the weapon and robot parts. True if the recipe is finished; otherwise `id` is the new one.

        Example return: True
        """
        async def job(client) -> bool:
            new_id = await client.fill(self.id, weapons, partial, **allow)
            if new_id:
                self.id = new_id
                for _ in range(50):  # the GC sends the changed fabricator separately
                    if new_id in client.items:
                        break
                    await asyncio.sleep(0.1)
            return not new_id
        return self._live._change(job)
