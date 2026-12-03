"""Picnic shopping cart: show, add and remove, using Grocy to find the right article."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import logging
import re
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import BARCODE_PREFIX, DOMAIN
from .grocy_api import GrocyClient, GrocyError
from .picnic_api import PicnicAuthError, PicnicClient, PicnicError, parse_cart

_LOGGER = logging.getLogger(__name__)


@dataclass
class Candidate:
    """A product that matches a spoken or typed name."""

    picnic_id: str
    name: str
    score: tuple[int, float, int]


def _score(name: str, term: str) -> int:
    """2 = term is a whole word (or phrase) of the name, 1 = part of a word, 0 = no match."""
    if not term:
        return 0
    if re.search(rf"\b{re.escape(term)}\b", name, re.IGNORECASE):
        return 2
    if term.lower() in name.lower():
        return 1
    return 0


def rank(
    entries: list[tuple[str, str, float]], term: str
) -> list[Candidate]:
    """Rank (picnic_id, name, stock) tuples: whole word first, then stock, then short names."""
    term = term.strip()
    found = []
    for picnic_id, name, stock in entries:
        score = _score(name, term)
        if score:
            found.append(Candidate(picnic_id, name, (score, stock, -len(name))))
    found.sort(key=lambda c: c.score, reverse=True)
    return found


class CartCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Holds the current Picnic cart; refreshed on demand, after changes and daily."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        picnic: PicnicClient,
        grocy: GrocyClient,
        persist_token: Callable[[], None],
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_cart",
            update_interval=None,
        )
        self.picnic = picnic
        self.grocy = grocy
        self._persist_token = persist_token

    async def _call(self, func, *args) -> dict[str, Any]:
        try:
            return await func(*args)
        except PicnicAuthError as err:
            raise HomeAssistantError(
                "Picnic hat die Anmeldung abgelehnt – ggf. neu anmelden"
            ) from err
        except PicnicError as err:
            raise HomeAssistantError(f"Picnic: {err}") from err
        finally:
            self._persist_token()

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            cart = await self._call(self.picnic.get_cart)
        except HomeAssistantError as err:
            raise UpdateFailed(str(err)) from err
        return parse_cart(cart)

    def _apply(self, cart: dict[str, Any]) -> dict[str, Any]:
        """Use the cart Picnic returned after a change."""
        data = parse_cart(cart)
        self.async_set_updated_data(data)
        return data

    # --- finding articles ----------------------------------------------------

    async def _known_products(self) -> list[tuple[str, str, float]]:
        """(picnic_id, Grocy name, stock amount) for every Grocy product bought at Picnic."""
        try:
            products = await self.grocy.products()
            barcodes = await self.grocy.product_barcodes()
            stock = await self.grocy.stock_overview()
        except GrocyError as err:
            raise HomeAssistantError(f"Grocy: {err}") from err
        names = {int(p["id"]): p.get("name") or "" for p in products}
        amounts = {
            int(s["product_id"]): float(s.get("amount") or 0) for s in stock
        }
        known = []
        for bc in barcodes:
            code = str(bc.get("barcode") or "")
            pid = int(bc.get("product_id") or 0)
            if code.startswith(BARCODE_PREFIX) and pid in names:
                known.append(
                    (code[len(BARCODE_PREFIX):], names[pid], amounts.get(pid, 0.0))
                )
        return known

    async def async_add(
        self, product: str | None, picnic_id: str | None, amount: int
    ) -> dict[str, Any]:
        """Add an article by Picnic ID or by (part of) its Grocy name."""
        alternatives: list[str] = []
        name = None
        if not picnic_id:
            ranked = rank(await self._known_products(), product or "")
            if not ranked:
                raise ServiceValidationError(
                    f"„{product}“ wurde noch nie bei Picnic gekauft (nicht in Grocy)",
                    translation_domain=DOMAIN,
                    translation_key="product_unknown",
                    translation_placeholders={"product": product or ""},
                )
            best = ranked[0]
            picnic_id, name = best.picnic_id, best.name
            alternatives = [c.name for c in ranked[1:4] if c.name != name]
        cart = self._apply(await self._call(self.picnic.add_to_cart, picnic_id, amount))
        in_cart = next((i for i in cart["items"] if i["picnic_id"] == picnic_id), None)
        return {
            "picnic_id": picnic_id,
            "name": name or (in_cart or {}).get("name") or picnic_id,
            "picnic_name": (in_cart or {}).get("name"),
            "amount": amount,
            "amount_in_cart": (in_cart or {}).get("amount", 0),
            "alternatives": alternatives,
            "cart_total_count": cart["total_count"],
            "cart_total_price": cart["total_price"],
        }

    async def async_remove(
        self, product: str | None, picnic_id: str | None, amount: int | None
    ) -> dict[str, Any]:
        """Remove an article (default: all pieces of it) by Picnic ID or name."""
        await self.async_refresh()
        items = (self.data or {}).get("items", [])
        item = None
        if picnic_id:
            item = next((i for i in items if i["picnic_id"] == picnic_id), None)
        else:
            entries = [(i["picnic_id"], i["name"], float(i["amount"])) for i in items]
            ranked = rank(entries, product or "")
            if not ranked:
                # The cart uses Picnic's names; try the Grocy name as well.
                in_cart = {i["picnic_id"] for i in items}
                known = [k for k in await self._known_products() if k[0] in in_cart]
                ranked = rank(known, product or "")
            if ranked:
                item = next(i for i in items if i["picnic_id"] == ranked[0].picnic_id)
        if item is None:
            raise ServiceValidationError(
                f"„{product or picnic_id}“ ist nicht im Picnic-Warenkorb",
                translation_domain=DOMAIN,
                translation_key="not_in_cart",
                translation_placeholders={"product": product or picnic_id or ""},
            )
        count = min(amount or item["amount"], item["amount"])
        cart = self._apply(
            await self._call(self.picnic.remove_from_cart, item["picnic_id"], count)
        )
        return {
            "picnic_id": item["picnic_id"],
            "name": item["name"],
            "removed": count,
            "remaining": item["amount"] - count,
            "cart_total_count": cart["total_count"],
            "cart_total_price": cart["total_price"],
        }

    async def async_get(self) -> dict[str, Any]:
        """Fresh cart from Picnic."""
        cart = await self._call(self.picnic.get_cart)
        return self._apply(cart)
