"""Pantry view for the panel: what is at home, with pictures and quick actions."""

from __future__ import annotations

from collections import OrderedDict
from datetime import date
import logging
import re
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import BARCODE_PREFIX, SCANNER_NOTE
from .grocy_api import GrocyError
from .importer import best_before
from .off_api import product_image
from .picnic_api import PicnicError, parse_articles

if TYPE_CHECKING:
    from .coordinator import PicnicGrocyCoordinator

_LOGGER = logging.getLogger(__name__)

PICTURE_CACHE = 300
MAX_PICTURE_BYTES = 8 * 1024 * 1024
DELIVERIES_FOR_PICTURES = 8

# First match wins; checked against the lower-case product name.
EMOJI = [
    (r"milch|sahne|cremefine|joghurt|quark|skyr|kefir", "🥛"),
    (r"käse|gouda|cheddar|mozzarella|burrata|feta|parmesan|patros|genusswürfel", "🧀"),
    (r"\bei(er)?\b|eier", "🥚"),
    (r"butter|streichzart|margarine", "🧈"),
    (r"lachs|fisch|thunfisch|garnele", "🐟"),
    (r"hähnchen|huhn|pute|chicken", "🍗"),
    (r"hack|rind|schwein|gulasch|steak|schnitzel|filet", "🥩"),
    (r"wurst|salami|schinken|bacon|prosciutto|leberkäse|mett|aufschnitt", "🥓"),
    (r"brot|toast|brötchen|ciabatta|baguette|wraps|pinsa|kruste|laugen", "🍞"),
    (r"nudel|spaghett|capellini|pasta|penne|maultasch", "🍝"),
    (r"reis|porridge|hafer|müsli|mehl|grieß", "🌾"),
    (r"tomate|paprika|gurke|spinat|rucola|salat|zwiebel|möhre|karotte|pilz|bohne|erbse|gemüse|kürbis|zucchini|brokkoli|edamame|bete", "🥦"),
    (r"apfel|äpfel|banane|birne|beere|physalis|traube|orange|zitrone|obst|mango|kiwi", "🍎"),
    (r"chips|crunchips|popcorn|flips|sticks|hula|erdnüss|nüsse|nusskerne|toffee|schoko|milka|marzipan|keks", "🍫"),
    (r"saft|wasser|limo|cola|bier|wein|tee\b|meßmer|kaffee|bohnen vollmundig", "🥤"),
    (r"zucker|salz|gewürz|vanill|backpulver|bouillon|brühe|citronensäure|öl\b|essig", "🧂"),
    (r"konserve|dose|passiert|oliven|bambus|chili", "🥫"),
    (r"pommes|frites|tk\b|tiefkühl", "🧊"),
    (r"deo|binden|watte|shampoo|seife|zahn|creme", "🧴"),
    (r"reiniger|biff|spül|wasch|putz|kaminh", "🧽"),
]


def emoji_for(name: str) -> str:
    low = name.lower()
    for pattern, symbol in EMOJI:
        if re.search(pattern, low):
            return symbol
    return "🛒"


def picture_name(product_id: int) -> str:
    return f"picnic_grocy_{product_id}.jpg"


class PantryManager:
    """Reads the stock for the panel and runs the per-product actions."""

    def __init__(self, coordinator: PicnicGrocyCoordinator) -> None:
        self.coordinator = coordinator
        self.hass = coordinator.hass
        self._pictures: OrderedDict[int, tuple[bytes, str]] = OrderedDict()

    @property
    def grocy(self):
        return self.coordinator.grocy

    # --- view ----------------------------------------------------------------

    async def _by_location(
        self, products: dict[int, dict[str, Any]] | None = None
    ) -> dict[tuple[int, int], dict[str, Any]]:
        """{(product id, location id): {amount, opened, best_before}} from the stock entries."""
        if products is None:
            products = {int(p["id"]): p for p in await self.grocy.products()}
        result: dict[tuple[int, int], dict[str, Any]] = {}
        try:
            entries = await self.grocy.stock_all()
        except GrocyError as err:
            # Older Grocy without /objects/stock: one place per product (its default location).
            _LOGGER.debug("No stock entries (%s), using the stock overview", err)
            entries = [
                {"product_id": r["product_id"], "amount": r.get("amount"),
                 "open": "1" if float(r.get("amount_opened") or 0) else "0",
                 "best_before_date": r.get("best_before_date")}
                for r in await self.grocy.stock_overview()
            ]
        for e in entries:
            amount = float(e.get("amount") or 0)
            if amount <= 0:
                continue
            pid = int(e["product_id"])
            loc = int(e.get("location_id") or (products.get(pid) or {}).get("location_id") or 0)
            slot = result.setdefault((pid, loc), {"amount": 0.0, "opened": 0.0, "best_before": None})
            slot["amount"] += amount
            if str(e.get("open") or "0") in ("1", "True", "true"):
                slot["opened"] += amount
            bbd = str(e.get("best_before_date") or "")[:10] or None
            if bbd and (slot["best_before"] is None or bbd < slot["best_before"]):
                slot["best_before"] = bbd
        return result

    async def async_stock(self) -> dict[str, Any]:
        try:
            products = {int(p["id"]): p for p in await self.grocy.products()}
            locations = await self.grocy.locations()
            barcodes = await self.grocy.product_barcodes()
            places = await self._by_location(products)
        except GrocyError as err:
            raise HomeAssistantError(f"Grocy: {err}") from err
        picnic = {
            int(b["product_id"]): str(b["barcode"])[len(BARCODE_PREFIX):]
            for b in barcodes
            if str(b.get("barcode") or "").startswith(BARCODE_PREFIX)
        }
        totals: dict[int, float] = {}
        for (pid, _loc), slot in places.items():
            totals[pid] = totals.get(pid, 0.0) + slot["amount"]
        today = date.today()
        items = []
        for (pid, loc), slot in places.items():
            product = products.get(pid) or {}
            bbd = slot["best_before"]
            days = None
            if bbd and bbd < "2999":
                try:
                    days = (date.fromisoformat(bbd) - today).days
                except ValueError:
                    days = None
            name = product.get("name") or f"Produkt {pid}"
            items.append(
                {
                    "id": pid,
                    "name": name,
                    "amount": slot["amount"],
                    "total": totals[pid],
                    "opened": slot["opened"],
                    "best_before": bbd if days is not None else None,
                    "days_left": days,
                    "location_id": loc,
                    "picture": bool(product.get("picture_file_name")),
                    "picnic_id": picnic.get(pid),
                    "emoji": emoji_for(name),
                }
            )
        items.sort(key=lambda i: i["name"].lower())
        return {
            "locations": [
                {"id": int(loc["id"]), "name": loc.get("name") or ""} for loc in locations
            ],
            "products": items,
        }

    # --- actions ---------------------------------------------------------------

    async def async_action(
        self, product_id: int, action: str, value: Any = None, location_id: int | None = None
    ) -> dict[str, Any]:
        """location_id: the location the tile stands in (consume/spoil/add happen there)."""
        grocy = self.grocy
        try:
            if action == "consume":
                return {"ok": True, "transaction_id": await grocy.consume(
                    product_id, 1, location_id=location_id)}
            elif action == "spoil":
                await grocy.consume(product_id, 1, spoiled=True, location_id=location_id)
            elif action == "add":
                product = await self._product(product_id)
                days = product.get("default_best_before_days")
                fields: dict[str, Any] = {
                    "amount": 1,
                    "transaction_type": "purchase",
                    "best_before_date": best_before(
                        int(days) if days not in (None, "") else 0, date.today()
                    ),
                }
                if location_id:
                    fields["location_id"] = location_id
                return {"ok": True, "transaction_id": await grocy.add_stock(product_id, fields)}
            elif action == "open":
                await grocy.open_product(product_id, 1)
            elif action == "move":
                await self._move(product_id, int(value))
            elif action == "rename":
                name = str(value or "").strip()
                if not name:
                    raise HomeAssistantError("Bitte einen Namen eintragen")
                await grocy.update_product(product_id, {"name": name})
            elif action == "remove_new":
                await self._remove_new(product_id)
            elif action == "merge":
                await self._merge(product_id, int(value))
            elif action == "cart":
                picnic_id = await self._picnic_id(product_id)
                if not picnic_id:
                    raise HomeAssistantError("Dieses Produkt gibt es nicht bei Picnic")
                return await self.coordinator.cart.async_add(None, picnic_id, 1)
            else:
                raise HomeAssistantError(f"Unbekannte Aktion {action}")
        except GrocyError as err:
            raise HomeAssistantError(f"Grocy: {err}") from err
        return {"ok": True}

    # ---- phone scanner -------------------------------------------------

    async def async_scan(self, barcode: str, mode: str) -> dict[str, Any]:
        """A barcode scanned with the phone: mode 'consume' (used up) or 'add' (bought).

        Known products are booked at once (like the scanner at the bin).
        Unknown ones come back with a name suggestion and candidates.
        """
        barcode = barcode.strip()
        if not barcode:
            raise HomeAssistantError("Kein Barcode")
        info = await self.coordinator.cart.async_lookup_barcode(barcode, assign=True)
        if info.get("product_id") is None:
            return {
                "status": "unknown",
                "barcode": barcode,
                "mode": mode,
                "name": info.get("off_name") or "",
                "suggestions": info.get("suggestions") or [],
                "recent": bool(info.get("suggestions_recent")),
            }
        return await self._book_scan(int(info["product_id"]), info.get("product_name"), mode,
                                     float(info.get("in_stock") or 0))

    async def async_scan_assign(
        self, barcode: str, mode: str, product_id: int | None = None, name: str | None = None,
        location_id: int | None = None,
    ) -> dict[str, Any]:
        """Assign an unknown barcode to an existing product or a new one, then book it.

        location_id: storage location of a new product; it is booked there as well.
        """
        barcode = barcode.strip()
        if product_id:
            try:
                await self.grocy.add_barcode(int(product_id), barcode, "Handy-Scanner")
                product = await self._product(int(product_id))
            except GrocyError as err:
                raise HomeAssistantError(f"Grocy: {err}") from err
            pid, pname = int(product_id), product.get("name")
            location_id, is_new = None, False
        elif name and name.strip():
            created = await self.coordinator.cart.async_create_from_barcode(
                barcode, name, location_id
            )
            pid, pname = int(created["product_id"]), created.get("name")
            is_new = bool(created.get("created"))
        else:
            raise HomeAssistantError("Produkt wählen oder Namen eintragen")
        stock = 0.0
        for row in await self.grocy.stock_overview():
            if int(row.get("product_id") or 0) == pid:
                stock = float(row.get("amount") or 0)
        result = await self._book_scan(pid, pname, mode, stock, location_id)
        return {**result, "created": is_new}

    async def _book_scan(
        self, pid: int, name: str | None, mode: str, stock: float, location_id: int | None = None
    ) -> dict[str, Any]:
        if mode == "count":
            # Inventory: only identify the product, the panel counts and books at the end.
            return {"status": "found", "mode": mode, "product_id": pid, "name": name,
                    "amount": stock, "text": name or f"Produkt {pid}"}
        if mode == "add":
            booked = await self.async_action(pid, "add", location_id=location_id)
            return {"status": "done", "transaction_id": booked.get("transaction_id"), "mode": mode, "product_id": pid, "name": name,
                    "amount": stock + 1, "text": f"{name}: +1 (jetzt {_num(stock + 1)})"}
        if stock <= 0:
            return {"status": "done", "mode": mode, "product_id": pid, "name": name,
                    "amount": 0, "text": f"{name}: war nicht im Vorrat"}
        booked = await self.async_action(pid, "consume")
        return {"status": "done", "transaction_id": booked.get("transaction_id"), "mode": mode, "product_id": pid, "name": name,
                "amount": stock - 1, "text": f"{name}: −1 (noch {_num(stock - 1)})"}

    # ---- inventory ------------------------------------------------------

    async def async_inventory(
        self, location_id: int | None, counts: list[dict[str, Any]], zero: list[int] | None = None
    ) -> dict[str, Any]:
        """Full inventory of one location: what lies there afterwards is what was counted.

        counts: [{"product_id": 3, "amount": 2}, ...]; zero: products that were expected
        at the location but not found (set to 0 there). Only the stock at this location
        changes – the same product elsewhere stays as it is. Unchanged amounts are skipped.
        """
        try:
            products = {int(p["id"]): p for p in await self.grocy.products()}
            places = await self._by_location(products)
        except GrocyError as err:
            raise HomeAssistantError(f"Grocy: {err}") from err
        totals: dict[int, float] = {}
        for (pid, _loc), slot in places.items():
            totals[pid] = totals.get(pid, 0.0) + slot["amount"]
        wanted: dict[int, float] = {}
        for row in counts or []:
            try:
                pid = int(row["product_id"])
                wanted[pid] = max(0.0, float(row.get("amount") or 0))
            except (KeyError, TypeError, ValueError):
                continue
        for pid in zero or []:
            try:
                wanted.setdefault(int(pid), 0.0)
            except (TypeError, ValueError):
                continue
        loc = int(location_id) if location_id else None
        today = date.today()
        changed, same, failed = [], 0, []
        for pid, amount in wanted.items():
            product = products.get(pid)
            if product is None:
                failed.append({"name": f"Produkt {pid}", "message": "gibt es nicht mehr"})
                continue
            total = totals.get(pid, 0.0)
            before = places.get((pid, loc), {}).get("amount", 0.0) if loc else total
            diff = amount - before
            if abs(diff) < 0.001:
                same += 1
                continue
            try:
                if diff > 0:
                    days = product.get("default_best_before_days")
                    fields: dict[str, Any] = {
                        "new_amount": total + diff,
                        "best_before_date": best_before(
                            int(days) if days not in (None, "") else 0, today
                        ),
                    }
                    if loc:
                        fields["location_id"] = loc
                    await self.grocy.inventory(pid, fields)
                elif loc:
                    await self.grocy.consume(
                        pid, -diff, location_id=loc, transaction_type="inventory-correction"
                    )
                else:
                    await self.grocy.inventory(pid, {"new_amount": amount})
                changed.append({"name": product.get("name"), "before": before, "after": amount})
            except GrocyError as err:
                failed.append({"name": product.get("name"), "message": str(err)})
        _LOGGER.info("Inventory location %s: %s changed, %s unchanged, %s failed",
                     location_id, len(changed), same, len(failed))
        return {"changed": changed, "unchanged": same, "failed": failed}

    async def _product(self, product_id: int) -> dict[str, Any]:
        for p in await self.grocy.products():
            if int(p["id"]) == product_id:
                return p
        raise HomeAssistantError(f"Produkt {product_id} gibt es nicht")

    async def _picnic_id(self, product_id: int) -> str | None:
        for b in await self.grocy.product_barcodes():
            code = str(b.get("barcode") or "")
            if int(b.get("product_id") or 0) == product_id and code.startswith(BARCODE_PREFIX):
                return code[len(BARCODE_PREFIX):]
        return None

    async def async_transfer(
        self, location_from: int, location_to: int, product_ids: list[int]
    ) -> dict[str, Any]:
        """Move everything of these products that lies at location_from to location_to.

        A product that afterwards lies only at the new place also gets it as its default
        location, so new purchases land there too.
        """
        if not location_from or not location_to or location_from == location_to:
            raise HomeAssistantError("Bitte zwei verschiedene Lagerorte wählen")
        try:
            products = {int(p["id"]): p for p in await self.grocy.products()}
            places = await self._by_location(products)
        except GrocyError as err:
            raise HomeAssistantError(f"Grocy: {err}") from err
        moved, failed = [], []
        for raw in product_ids or []:
            try:
                pid = int(raw)
            except (TypeError, ValueError):
                continue
            product = products.get(pid) or {}
            name = product.get("name") or f"Produkt {pid}"
            amount = places.get((pid, location_from), {}).get("amount", 0.0)
            if amount <= 0:
                failed.append({"name": name, "message": "liegt dort nicht"})
                continue
            try:
                await self.grocy.transfer(pid, amount, location_from, location_to)
                others = [loc for (p, loc) in places if p == pid and loc not in (location_from, location_to)]
                if not others and int(product.get("location_id") or 0) != location_to:
                    await self.grocy.update_product(pid, {"location_id": location_to})
                moved.append({"name": name, "amount": amount})
            except GrocyError as err:
                failed.append({"name": name, "message": str(err)})
        _LOGGER.info("Transfer %s -> %s: %s moved, %s failed",
                     location_from, location_to, len(moved), len(failed))
        return {"moved": moved, "failed": failed}

    async def async_scan_undo(
        self, product_id: int, transaction_id: str | None, remove_new: bool = False
    ) -> dict[str, Any]:
        """Take a scan back: undo the booking, and delete the product if the scan created it."""
        try:
            if transaction_id:
                await self.grocy.undo_transaction(transaction_id)
            removed = False
            if remove_new:
                stock = {int(r["product_id"]): float(r.get("amount") or 0)
                         for r in await self.grocy.stock_overview()}
                if stock.get(product_id, 0) <= 0:
                    await self._remove_new(product_id)
                    removed = True
        except GrocyError as err:
            raise HomeAssistantError(f"Grocy: {err}") from err
        return {"ok": True, "removed": removed}

    async def _remove_new(self, product_id: int) -> None:
        """Delete a product created by mistake at the scanner. Never one with stock."""
        product = await self._product(product_id)
        if product.get("description") != SCANNER_NOTE:
            raise HomeAssistantError("Nur am Scanner angelegte Produkte lassen sich hier löschen")
        for row in await self.grocy.stock_overview():
            if int(row.get("product_id") or 0) == product_id and float(row.get("amount") or 0) > 0:
                raise HomeAssistantError("Davon ist noch etwas im Vorrat – erst ausbuchen")
        await self.grocy.delete_product(product_id)
        self._pictures.pop(product_id, None)

    async def _merge(self, product_id: int, keep_id: int) -> None:
        """A product just created at the scanner is the same as an older one: keep the older one."""
        if product_id == keep_id:
            raise HomeAssistantError("Bitte ein anderes Produkt wählen")
        product = await self._product(product_id)
        await self._product(keep_id)
        if product.get("description") != SCANNER_NOTE:
            # Merging deletes the product for good, so only new ones from the scanner.
            raise HomeAssistantError("Nur am Scanner angelegte Produkte lassen sich zusammenführen")
        await self.grocy.merge_products(keep_id, product_id)
        self._pictures.pop(product_id, None)

    async def _move(self, product_id: int, location_id: int) -> None:
        await self.grocy.update_product(product_id, {"location_id": location_id})
        for entry in await self.grocy.stock_entries(product_id):
            if int(entry.get("location_id") or 0) == location_id:
                continue
            await self.grocy.update_stock_entry(
                int(entry["id"]),
                {
                    "amount": entry.get("amount"),
                    "best_before_date": entry.get("best_before_date"),
                    "location_id": location_id,
                    "price": entry.get("price"),
                    "open": entry.get("open", 0),
                    "purchased_date": entry.get("purchased_date"),
                    "shopping_location_id": entry.get("shopping_location_id"),
                },
            )

    # --- pictures --------------------------------------------------------------

    async def async_set_picture(self, product_id: int, data: bytes) -> None:
        if not data or len(data) > MAX_PICTURE_BYTES:
            raise HomeAssistantError("Kein oder zu großes Bild")
        name = picture_name(product_id)
        try:
            await self.grocy.upload_picture(name, data)
            await self.grocy.update_product(product_id, {"picture_file_name": name})
        except GrocyError as err:
            raise HomeAssistantError(f"Grocy: {err}") from err
        self._pictures.pop(product_id, None)

    async def async_picture(self, product_id: int) -> tuple[bytes, str] | None:
        if product_id in self._pictures:
            self._pictures.move_to_end(product_id)
            return self._pictures[product_id]
        try:
            product = await self._product(product_id)
            name = product.get("picture_file_name")
            result = await self.grocy.picture(name) if name else None
        except (GrocyError, HomeAssistantError):
            return None
        if result:
            self._pictures[product_id] = result
            while len(self._pictures) > PICTURE_CACHE:
                self._pictures.popitem(last=False)
        return result

    async def async_fetch_pictures(
        self, product_ids: list[int] | None = None, force: bool = False
    ) -> dict[str, Any]:
        """Store pictures from Picnic (recent deliveries) and Open Food Facts in Grocy."""
        try:
            products = await self.grocy.products()
            barcodes = await self.grocy.product_barcodes()
        except GrocyError as err:
            raise HomeAssistantError(f"Grocy: {err}") from err
        todo = [
            p
            for p in products
            if (product_ids is None or int(p["id"]) in product_ids)
            and (force or not p.get("picture_file_name"))
        ]
        if not todo:
            return {"picnic": 0, "off": 0, "missing": 0}
        codes: dict[int, list[str]] = {}
        for b in barcodes:
            codes.setdefault(int(b.get("product_id") or 0), []).append(str(b.get("barcode") or ""))

        images = await self._picnic_image_ids()
        session = async_get_clientsession(self.hass)
        stats = {"picnic": 0, "off": 0, "missing": 0}
        for product in todo:
            pid = int(product["id"])
            data = None
            for code in codes.get(pid, []):
                if code.startswith(BARCODE_PREFIX) and (image_id := images.get(code[len(BARCODE_PREFIX):])):
                    if data := await self.coordinator.picnic.image(image_id):
                        stats["picnic"] += 1
                        break
            if data is None:
                for code in codes.get(pid, []):
                    if code.isdigit() and len(code) >= 8 and (data := await product_image(session, code)):
                        stats["off"] += 1
                        break
            if data is None:
                stats["missing"] += 1
                continue
            try:
                await self.async_set_picture(pid, data)
            except HomeAssistantError as err:
                _LOGGER.debug("Picture for %s not stored: %s", product.get("name"), err)
        return stats

    async def _picnic_image_ids(self) -> dict[str, str]:
        """{picnic article id: image id} from the most recent deliveries."""
        result: dict[str, str] = {}
        try:
            deliveries = await self.coordinator.picnic.get_deliveries(["COMPLETED"])
            for summary in deliveries[:DELIVERIES_FOR_PICTURES]:
                delivery_id = summary.get("delivery_id") or summary.get("id")
                if not delivery_id:
                    continue
                delivery = await self.coordinator.picnic.get_delivery(delivery_id)
                for art in parse_articles(delivery):
                    if art.image_id:
                        result.setdefault(art.article_id, art.image_id)
        except PicnicError as err:
            _LOGGER.debug("No Picnic images: %s", err)
        return result


def _num(value: float) -> str:
    return (f"{value:.1f}".rstrip("0").rstrip(".")).replace(".", ",")
