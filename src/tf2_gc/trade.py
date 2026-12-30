"""Steam trade offers. Does not need TF2 to be running, and does not enter it.

steam.py is only used for the connection and for confirmation codes. Its own web requests would not do here: it repeats
a POST after an HTTP 500 or 502, which could send an offer twice, and it never renews the web token.
"""
import asyncio
import json
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from html import unescape
from typing import Any, NamedTuple

import aiohttp
from steam import Result
from steam.gateway import RAISED_EXCEPTIONS
from steam.protobufs.auth import GenerateAccessTokenForAppRequest
from steam.utils import decode_jwt

from .recipe import RecipeError

COMMUNITY = "https://steamcommunity.com"
API = "https://api.steampowered.com/IEconService"
TF2_APP, BACKPACK = 440, 2
FIRST_ID = 76561197960265728  # the SteamID64 of account number 0
TIMEOUT = aiohttp.ClientTimeout(total=30)
ATTEMPTS, PAUSE = 5, 3  # a confirmation can show up a few seconds after the offer

ACTIVE, ACCEPTED, NEEDS_CONFIRMATION, IN_ESCROW = 2, 3, 9, 11  # ETradeOfferState
TRADE_COMPLETE = 3  # ETradeStatus
TRADE_CONFIRMATION = 2  # EConfirmationType


class TradeError(RecipeError):
    """The offer exists, but could not be confirmed. Call confirm(error.offer_id) to try again."""

    def __init__(self, message, offer_id) -> None:
        super().__init__(message)
        self.offer_id = offer_id


@dataclass(frozen=True)
class TradeItem:
    id: int
    name: str
    app_id: int
    context_id: int
    new_id: int | None = None  # only in received(): Steam gives an item a new ID in a trade


@dataclass(frozen=True)
class Offer:
    id: int
    partner_id: int  # SteamID64
    state: int  # 2 active, 3 accepted, 9 needs our confirmation, 11 on hold; anything else: it did not go through
    is_our_offer: bool
    created: datetime
    updated: datetime
    give: list[TradeItem]
    receive: list[TradeItem]
    trade_id: int | None  # set once the offer is accepted


class Offers(NamedTuple):
    sent: list[Offer]
    received: list[Offer]


def _ids(values) -> list[int]:
    try:
        ids = [int(value) for value in values]
    except (TypeError, ValueError):
        raise RecipeError("item IDs must be numbers") from None
    if any(i <= 0 for i in ids) or len(set(ids)) != len(ids):
        raise RecipeError("the item list contains duplicates or invalid IDs")
    return ids


def _account(partner_id) -> int:
    try:
        account = int(partner_id) - FIRST_ID
    except (TypeError, ValueError):
        account = 0
    if not 0 < account < 2**32:
        raise RecipeError("the partner must be a SteamID64")
    return account


def _items(assets, names) -> list[TradeItem]:
    return [TradeItem(int(a["assetid"]), names.get((a.get("classid"), a.get("instanceid")), ""), int(a["appid"]),
                      int(a["contextid"]), int(a["new_assetid"]) if "new_assetid" in a else None) for a in assets]


def _names(data) -> dict[tuple[str | None, str | None], str]:
    return {(d.get("classid"), d.get("instanceid")): d.get("market_hash_name") or d.get("name", "")
            for d in data.get("descriptions", ())}


def _offer(data, names) -> Offer:
    date = lambda key: datetime.fromtimestamp(data.get(key, 0), timezone.utc)
    try:
        return Offer(int(data["tradeofferid"]), data["accountid_other"] + FIRST_ID, data["trade_offer_state"],
                     data.get("is_our_offer", False), date("time_created"), date("time_updated"),
                     _items(data.get("items_to_give", ()), names), _items(data.get("items_to_receive", ()), names),
                     int(data["tradeid"]) if data.get("tradeid") else None)
    except KeyError as error:  # Steam does this at times
        raise RecipeError(f"Steam sent an incomplete offer, without {error}: try again later") from None


def _json(text) -> dict[str, Any] | None:
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _logged_out(status, location) -> bool:
    return status in (401, 403) or 300 <= status < 400 and "/login" in location


class Trades:
    def __init__(self, client) -> None:
        self._client = client
        self._access, self._expires = None, 0
        self._session_id = secrets.token_hex(12)

    async def offers(self) -> Offers:
        """The active offers, as Offers(sent, received).

        Example return: Offers(sent=[Offer(...)], received=[])
        """
        # Without a cutoff in the future, Steam also returns offers that changed recently.
        params = {"get_sent_offers": 1, "get_received_offers": 1, "active_only": 1, "get_descriptions": 1,
                  "language": "english", "time_historical_cutoff": int(time.time()) + 31_536_000}
        pages, cursor = [], 0
        while True:
            pages.append(await self._api("GetTradeOffers", cursor=cursor, **params))
            following = pages[-1].get("next_cursor", 0)
            if following <= cursor:
                break
            cursor = following
        names = {key: name for page in pages for key, name in _names(page).items()}
        return Offers(*([_offer(o, names) for page in pages for o in page.get(key, ())]
                        for key in ("trade_offers_sent", "trade_offers_received")))

    async def offer(self, offer_id) -> Offer:
        """One offer, active or not.

        Example return: Offer(id=7000000001, partner_id=76561197960278073, state=2, is_our_offer=True, ...)
        """
        data = await self._api("GetTradeOffer", tradeofferid=int(offer_id), get_descriptions=1, language="english")
        if not data.get("offer"):
            raise RecipeError(f"offer {offer_id} was not found")
        return _offer(data["offer"], _names(data))

    async def send(self, partner_id, give=(), receive=(), token=None, message="") -> int:
        """Sends an offer of TF2 items, confirms it and returns its ID.

        Sends the request EXACTLY once. TimeoutError: the offer may or may not exist, look for it in offers().
        `token`: from the partner's trade URL, not needed for friends.

        Example return: 7000000001
        """
        account, give, receive = _account(partner_id), _ids(give), _ids(receive)
        if not give and not receive:
            raise RecipeError("the offer is empty, nothing was sent")
        if give and not self._client.identity_secret:  # the offer would get stuck waiting for a confirmation
            raise RecipeError("giving items away needs identity_secret, nothing was sent")
        side = lambda ids: {"currency": [], "ready": False, "assets": [
            {"appid": TF2_APP, "contextid": str(BACKPACK), "amount": 1, "assetid": str(i)} for i in ids]}
        content = {"newversion": True, "version": len(give) + len(receive) + 1, "me": side(give), "them": side(receive)}
        body = await self._post(
            "/tradeoffer/new/send", f"/tradeoffer/new/?partner={account}" + (f"&token={token}" if token else ""),
            serverid=1, partner=str(int(partner_id)), tradeoffermessage=message, json_tradeoffer=json.dumps(content),
            captcha="", trade_offer_create_params=json.dumps({"trade_offer_access_token": token} if token else {}))
        if not body.get("tradeofferid"):
            raise TimeoutError("Steam did not say whether the offer was sent: check offers()")
        offer_id = int(body["tradeofferid"])
        # Steam can leave needs_mobile_confirmation out, so do not rely on it when we give something away.
        if give or body.get("needs_mobile_confirmation"):
            await self.confirm(offer_id)
        return offer_id

    async def accept(self, offer_id, give=()) -> None:
        """Accepts an offer we received and confirms it if needed. Sends the request EXACTLY once.

        Refuses if the offer takes an item that is not listed in `give`.
        """
        give = set(_ids(give))
        offer = await self.offer(offer_id)
        if offer.is_our_offer or offer.state != ACTIVE:
            raise RecipeError(f"offer {offer_id} cannot be accepted: it is ours or no longer active")
        if not offer.give and not offer.receive:
            raise RecipeError(f"Steam did not list the items of offer {offer_id}, nothing was accepted")
        if extra := [i.id for i in offer.give if i.id not in give or i.app_id != TF2_APP]:
            raise RecipeError(f"offer {offer_id} also takes {extra}, nothing was accepted")
        if offer.give and not self._client.identity_secret:
            raise RecipeError("giving items away needs identity_secret, nothing was accepted")
        body = await self._post(f"/tradeoffer/{offer.id}/accept", f"/tradeoffer/{offer.id}/", serverid=1,
                                tradeofferid=str(offer.id), partner=str(offer.partner_id), captcha="")
        if offer.give or body.get("needs_mobile_confirmation"):
            await self.confirm(offer.id)

    async def cancel(self, offer_id) -> None:
        """Cancels an offer we sent."""
        offer = await self.offer(offer_id)
        if not offer.is_our_offer or offer.state not in (ACTIVE, NEEDS_CONFIRMATION):
            raise RecipeError(f"offer {offer_id} cannot be canceled: it is not ours or no longer active")
        await self._post(f"/tradeoffer/{offer.id}/cancel", f"/tradeoffer/{offer.id}/")

    async def decline(self, offer_id) -> None:
        """Declines an offer we received. Sends the request EXACTLY once."""
        offer = await self.offer(offer_id)
        if offer.is_our_offer or offer.state != ACTIVE:
            raise RecipeError(f"offer {offer_id} cannot be declined: it is ours or no longer active")
        body = await self._post(f"/tradeoffer/{offer.id}/decline", f"/tradeoffer/{offer.id}/")
        if str(body.get("tradeofferid")) != str(offer.id):
            raise TimeoutError(f"Steam did not say whether offer {offer.id} was declined: check offers()")

    async def confirm(self, offer_id) -> None:
        """Confirms the offer the way the mobile app does. Does nothing if it does not need that (any more)."""
        offer_id = int(offer_id)
        if not self._client.identity_secret:
            raise TradeError(f"offer {offer_id} needs a confirmation, but there is no identity_secret", offer_id)
        for attempt in range(ATTEMPTS):
            if attempt:
                await asyncio.sleep(PAUSE)
            try:
                for confirmation in await self._confirmations():
                    if int(confirmation["creator_id"]) == offer_id and confirmation["type"] == TRADE_CONFIRMATION:
                        await self._mobile("ajaxop", "allow", op="allow", cid=confirmation["id"], ck=confirmation["nonce"])
                        return
                offer = await self.offer(offer_id)
            except RecipeError as error:
                reason = error
                continue
            if offer.state in (ACCEPTED, IN_ESCROW) or offer.is_our_offer and offer.state == ACTIVE:
                return
            reason = f"no confirmation found, the offer is in state {offer.state}"
            if offer.state not in (ACTIVE, NEEDS_CONFIRMATION):
                break
        raise TradeError(f"offer {offer_id} is not confirmed: {reason}", offer_id)

    async def received(self, offer_id) -> list[TradeItem]:
        """The items we got in a completed trade: `id` is the one the partner had, `new_id` is ours.

        Example return: [TradeItem(id=11000000005, name="Scrap Metal", app_id=440, context_id=2, new_id=11000000009)]
        """
        offer = await self.offer(offer_id)
        if not offer.trade_id:
            raise RecipeError(f"offer {offer_id} is not completed")
        data = await self._api("GetTradeStatus", tradeid=offer.trade_id, get_descriptions=1, language="english")
        trade = next(iter(data.get("trades", ())), None)
        if not trade or trade["status"] != TRADE_COMPLETE:
            raise RecipeError(f"the trade of offer {offer_id} is not completed")
        items = _items(trade.get("assets_received", ()), _names(data))
        if any(item.new_id is None for item in items):
            raise RecipeError(f"Steam has not listed the new items of offer {offer_id} yet")
        return items

    async def escrow(self, partner_id, token=None) -> tuple[int, int]:
        """How many days Steam would hold (our items, their items).

        RecipeError with Steam's explanation if a trade is not possible: a wrong token, a private inventory, a ban.

        Example return: (0, 15)
        """
        params = {"partner": _account(partner_id)} | ({"token": token} if token else {})
        page = await self._get(f"{COMMUNITY}/tradeoffer/new/", params, cookies=True)
        ours, theirs = (re.search(rf"var g_days{who}Escrow = (\d+);", page) for who in ("My", "Their"))
        if ours and theirs:
            return int(ours[1]), int(theirs[1])
        error = re.search(r'<div id="error_msg">\s*([^<]+)', page) or re.search(r"<h3>(.+?)</h3>", page)
        raise RecipeError(unescape(error[1]).strip() if error else "Steam did not show the trade page")

    # Web requests. URLs and headers hold tokens, so errors raised here never include them.

    async def _token(self, renew=False) -> str:
        if renew or time.time() > self._expires - 600:
            ws = self._client.ws
            try:
                reply = await asyncio.wait_for(
                    ws.send_um_and_wait(GenerateAccessTokenForAppRequest(ws.refresh_token, ws.id64)), 30)
            except RAISED_EXCEPTIONS:
                raise RecipeError("could not get a web token from Steam, nothing was sent") from None
            if reply.result != Result.OK:
                raise RecipeError(f"Steam refused a web token: {reply.result!r}, nothing was sent")
            self._access, self._expires = reply.access_token, decode_jwt(reply.access_token)["exp"]
        return self._access

    def _options(self, token) -> dict[str, Any]:
        return {"allow_redirects": False, "timeout": TIMEOUT, "headers": {"User-Agent": self._client.http.user_agent},
                "cookies": {"sessionid": self._session_id, "steamLoginSecure": f"{self._client.ws.id64}%7C%7C{token}"}}

    async def _get(self, url, params, cookies=False) -> str:
        for renew in (False, True):  # reading twice does no harm, so try once more with a new token
            token = await self._token(renew)
            options = self._options(token)
            if not cookies:
                del options["cookies"]
                params = params | {"access_token": token}
            try:
                async with self._client.http._session.get(url, params=params, **options) as response:
                    status, location, text = response.status, response.headers.get("Location", ""), await response.text()
                if location.startswith(f"{COMMUNITY}/market/eligibilitycheck/"):
                    # Shown before the first trade page: it sets a cookie that aiohttp keeps for the next requests.
                    async with self._client.http._session.get(location, **options):
                        continue
            except RAISED_EXCEPTIONS as error:
                raise RecipeError(f"Steam did not respond: {type(error).__name__}") from None
            data = _json(text)
            if not _logged_out(status, location) and not (data and data.get("needauth")):
                break
        if status != 200:
            target = f", redirect to {location.split('?')[0]}" if location else ""
            raise RecipeError(f"Steam returned HTTP {status}{target}")
        return text

    async def _api(self, method, **params) -> dict[str, Any]:
        data = _json(await self._get(f"{API}/{method}/v1", params))
        if data is None or not isinstance(data.get("response"), dict):
            raise RecipeError(f"Steam returned an unexpected reply to {method}")
        return data["response"]

    async def _post(self, path, referer, **form) -> dict[str, Any]:
        """Sends the request once, whatever happens. TimeoutError: it is not known whether Steam carried it out."""
        options = self._options(await self._token())
        options["headers"]["Referer"] = COMMUNITY + referer
        form["sessionid"] = self._session_id
        try:
            async with self._client.http._session.post(COMMUNITY + path, data=form, **options) as response:
                status, location, text = response.status, response.headers.get("Location", ""), await response.text()
        except aiohttp.ClientConnectorError:
            raise RecipeError("could not connect to Steam, nothing was sent") from None
        except RAISED_EXCEPTIONS as error:
            raise TimeoutError(f"Steam did not reply ({type(error).__name__}): check offers()") from None
        body = _json(text)
        if body and body.get("strError"):
            reason = unescape(re.sub(r"<[^>]+>", " ", body["strError"])).strip()
            if reason.endswith("(16)"):  # Steam's own timeout
                raise TimeoutError(f"{reason}: check offers()")
            raise RecipeError(f"Steam refused: {reason}")
        if _logged_out(status, location):
            self._expires = 0
            raise RecipeError("Steam rejected the web token, nothing was sent; the next call gets a new one")
        if 400 <= status < 500:
            raise RecipeError(f"Steam refused: HTTP {status}")
        if status != 200 or body is None:
            raise TimeoutError(f"Steam returned HTTP {status} without a clear answer: check offers()")
        return body

    async def _mobile(self, page, tag, **params) -> dict[str, Any]:
        state = self._client._state
        code, timestamp = await state._get_confirmation_code(tag)
        data = _json(await self._get(f"{COMMUNITY}/mobileconf/{page}", params | {
            "p": state._device_id, "a": self._client.ws.id64, "k": code, "t": timestamp, "m": "react", "tag": tag},
            cookies=True))
        if not data or not data.get("success"):
            reason = data and (data.get("message") or data.get("detail"))
            raise RecipeError(f"Steam Guard refused: {reason or 'no reason given'}")
        return data

    async def _confirmations(self) -> list[dict[str, Any]]:
        return (await self._mobile("getlist", "list")).get("conf", [])
