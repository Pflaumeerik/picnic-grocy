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
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import BARCODE_PREFIX, DOMAIN, OPT_OPENGTINDB, SCANNER_NOTE
from .grocy_api import GrocyClient, GrocyError
from .off_api import product_lookup
from .picnic_api import PicnicAuthError, PicnicClient, PicnicError, parse_cart

_LOGGER = logging.getLogger(__name__)


_STOPWORDS = {"bio", "edeka", "herzstücke", "gut&günstig", "g&g", "der", "die", "das", "mit", "und", "in"}


def _tokens(text: str) -> set[str]:
    return {
        t
        for t in re.findall(r"[a-zäöüß0-9]+", text.lower())
        if len(t) > 1 and t not in _STOPWORDS
    }


def recent_purchases(log: list[dict[str, Any]], names: dict[int, str], limit: int = 12) -> list[str]:
    """Names of the most recently bought products, newest first, without duplicates."""
    seen: list[str] = []
    for row in sorted(log, key=lambda r: int(r.get("id") or 0), reverse=True):
        if row.get("transaction_type") != "purchase" or str(row.get("undone")) == "1":
            continue
        name = names.get(int(row.get("product_id") or 0))
        if name and name not in seen:
            seen.append(name)
            if len(seen) >= limit:
                break
    return seen


def similar(names: list[str], reference: str, limit: int = 5) -> list[str]:
    """Grocy names most similar to a product name from Open Food Facts."""
    ref = _tokens(reference)
    if not ref:
        return []
    scored = []
    for name in names:
        tok = _tokens(name)
        if not tok:
            continue
        # Words in common; partial words count half (Weidemilch ~ Milch).
        hits = sum(
            1.0 if t in tok else 0.5 if any(t in o or o in t for o in tok if len(o) > 3) else 0.0
            for t in ref
        )
        score = hits / len(ref)
        if score >= 0.34:
            scored.append((score, -len(name), name))
    scored.sort(reverse=True)
    return [n for _, _, n in scored[:limit]]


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
        return await self._with_stock(parse_cart(cart))

    async def _apply(self, cart: dict[str, Any]) -> dict[str, Any]:
        """Use the cart Picnic returned after a change."""
        data = await self._with_stock(parse_cart(cart))
        self.async_set_updated_data(data)
        return data

    async def _with_stock(self, data: dict[str, Any]) -> dict[str, Any]:
        """Add what is still at home (Grocy) to every cart article."""
        try:
            stock = await self._stock_by_picnic_id()
        except HomeAssistantError as err:
            _LOGGER.debug("No Grocy stock for the cart: %s", err)
            return data
        for item in data["items"]:
            info = stock.get(item["picnic_id"])
            item["in_stock"] = info["amount"] if info else 0
            if info and info.get("best_before_date"):
                item["best_before_date"] = info["best_before_date"]
        data["already_at_home"] = [
            {k: i.get(k) for k in ("name", "amount", "in_stock", "best_before_date")}
            for i in data["items"]
            if i.get("in_stock", 0) > 0
        ]
        return data

    async def _stock_by_picnic_id(self) -> dict[str, dict[str, Any]]:
        """{picnic_id: {amount, best_before_date, name}} for products in stock."""
        try:
            barcodes = await self.grocy.product_barcodes()
            stock = await self.grocy.stock_overview()
        except GrocyError as err:
            raise HomeAssistantError(f"Grocy: {err}") from err
        by_product = {
            int(s["product_id"]): {
                "amount": float(s.get("amount") or 0),
                "best_before_date": (str(s.get("best_before_date") or "")[:10] or None),
                "name": (s.get("product") or {}).get("name"),
            }
            for s in stock
            if float(s.get("amount") or 0) > 0
        }
        result = {}
        for bc in barcodes:
            code = str(bc.get("barcode") or "")
            pid = int(bc.get("product_id") or 0)
            if code.startswith(BARCODE_PREFIX) and pid in by_product:
                info = dict(by_product[pid])
                if (info["best_before_date"] or "") >= "2999":
                    info["best_before_date"] = None
                result[code[len(BARCODE_PREFIX):]] = info
        return result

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
        cart = await self._apply(await self._call(self.picnic.add_to_cart, picnic_id, amount))
        in_cart = next((i for i in cart["items"] if i["picnic_id"] == picnic_id), None)
        return {
            "picnic_id": picnic_id,
            "name": name or (in_cart or {}).get("name") or picnic_id,
            "picnic_name": (in_cart or {}).get("name"),
            "amount": amount,
            "amount_in_cart": (in_cart or {}).get("amount", 0),
            "in_stock": (in_cart or {}).get("in_stock"),
            "best_before_date": (in_cart or {}).get("best_before_date"),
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
        cart = await self._apply(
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
        return await self._apply(cart)

    # --- barcodes ------------------------------------------------------------

    async def async_lookup_barcode(self, barcode: str, assign: bool) -> dict[str, Any]:
        """Find the Grocy product for a shop barcode (EAN).

        1. Grocy already knows the barcode.
        2. Picnic knows the EAN → article ID → Grocy product with barcode picnic:<id>
           (exact; with assign=True the EAN is saved in Grocy for next time).
        3. Otherwise: name from Open Food Facts and similar Grocy products as suggestions.
        """
        barcode = barcode.strip()
        result: dict[str, Any] = {
            "barcode": barcode,
            "source": None,
            "product_id": None,
            "product_name": None,
            "in_stock": 0,
            "picnic_id": None,
            "assigned": False,
            "off_name": None,
            "suggestions": [],
        }
        try:
            known = await self.grocy.product_by_barcode(barcode)
            products = await self.grocy.products()
            barcodes = await self.grocy.product_barcodes()
            stock = await self.grocy.stock_overview()
        except GrocyError as err:
            raise HomeAssistantError(f"Grocy: {err}") from err
        amounts = {int(s["product_id"]): float(s.get("amount") or 0) for s in stock}
        names = {int(p["id"]): p.get("name") or "" for p in products}

        def found(pid: int, source: str) -> dict[str, Any]:
            result.update(
                source=source,
                product_id=pid,
                product_name=names.get(pid),
                in_stock=amounts.get(pid, 0.0),
            )
            return result

        if known:
            return found(int(known["id"]), "grocy")

        try:
            picnic_id = await self.picnic.article_id_by_gtin(barcode)
        except PicnicError as err:
            _LOGGER.debug("Picnic GTIN lookup failed: %s", err)
            picnic_id = None
        result["picnic_id"] = picnic_id
        if picnic_id:
            code = f"{BARCODE_PREFIX}{picnic_id}"
            pid = next(
                (int(b["product_id"]) for b in barcodes if str(b.get("barcode")) == code),
                None,
            )
            if pid:
                if assign:
                    try:
                        await self.grocy.add_barcode(pid, barcode, "EAN über Picnic zugeordnet")
                        result["assigned"] = True
                    except GrocyError as err:
                        _LOGGER.warning("Could not save barcode %s: %s", barcode, err)
                return found(pid, "picnic")

        off, source = await product_lookup(
            async_get_clientsession(self.hass),
            barcode,
            (self.config_entry.options.get(OPT_OPENGTINDB) or "").strip() or None,
        )
        result["off_name"] = off
        result["off_source"] = source
        if off:
            result["suggestions"] = similar(list(names.values()), off)
        if not result["suggestions"]:
            try:
                log = await self.grocy.stock_log()
            except GrocyError as err:
                _LOGGER.debug("Stock log unavailable: %s", err)
                log = []
            result["suggestions"] = recent_purchases(log, names)
            result["suggestions_recent"] = True
        return result

    async def _location_id(self, location: str | int | None) -> int | None:
        """Grocy location by ID or name; None when nothing was chosen."""
        wanted = str(location or "").strip()
        if not wanted:
            return None
        locations = await self.grocy.locations()
        for loc in locations:
            if str(loc.get("name") or "").strip().lower() == wanted.lower():
                return int(loc["id"])
        for loc in locations:
            if str(loc["id"]) == wanted:
                return int(loc["id"])
        raise ServiceValidationError(f"Den Lagerort „{wanted}“ gibt es in Grocy nicht")

    async def async_create_from_barcode(
        self, barcode: str, name: str, location: str | int | None = None
    ) -> dict[str, Any]:
        """New product for a barcode nobody knew; the barcode is saved with it.

        location: ID or name of the storage location; empty = the default one.
        """
        from .importer import Importer  # noqa: PLC0415

        barcode, name = barcode.strip(), name.strip()
        if not barcode or not name:
            raise ServiceValidationError("Barcode und Name werden gebraucht")
        try:
            if known := await self.grocy.product_by_barcode(barcode):
                return {"product_id": int(known["id"]), "name": known.get("name"), "created": False}
            location_id = await self._location_id(location)
            before = {int(p["id"]) for p in await self.grocy.products()}
            importer = Importer(self.grocy, self.config_entry.runtime_data.options)
            product = await importer.create_plain_product(
                name, chilled=False, location_id=location_id, description=SCANNER_NOTE
            )
            pid = int(product["id"])
            await self.grocy.add_barcode(pid, barcode, "Am Scanner neu angelegt")
        except GrocyError as err:
            raise HomeAssistantError(f"Grocy: {err}") from err
        created = pid not in before
        if location_id:
            self.config_entry.runtime_data.estimate_soon([pid])
        else:
            self.config_entry.runtime_data.estimate_later([pid])
        return {"product_id": pid, "name": product.get("name"), "created": created}
