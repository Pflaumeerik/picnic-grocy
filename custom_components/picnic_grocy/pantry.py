"""Pantry view for the panel: what is at home, with pictures and quick actions."""

from __future__ import annotations

from collections import OrderedDict
from datetime import date
import logging
import re
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import BARCODE_PREFIX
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

    async def async_stock(self) -> dict[str, Any]:
        try:
            stock = await self.grocy.stock_overview()
            products = {int(p["id"]): p for p in await self.grocy.products()}
            locations = await self.grocy.locations()
            barcodes = await self.grocy.product_barcodes()
        except GrocyError as err:
            raise HomeAssistantError(f"Grocy: {err}") from err
        picnic = {
            int(b["product_id"]): str(b["barcode"])[len(BARCODE_PREFIX):]
            for b in barcodes
            if str(b.get("barcode") or "").startswith(BARCODE_PREFIX)
        }
        today = date.today()
        items = []
        for row in stock:
            amount = float(row.get("amount") or 0)
            if amount <= 0:
                continue
            pid = int(row["product_id"])
            product = products.get(pid) or row.get("product") or {}
            bbd = str(row.get("best_before_date") or "")[:10] or None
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
                    "amount": amount,
                    "opened": float(row.get("amount_opened") or 0),
                    "best_before": bbd if days is not None else None,
                    "days_left": days,
                    "location_id": int(product.get("location_id") or 0),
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

    async def async_action(self, product_id: int, action: str, value: Any = None) -> dict[str, Any]:
        grocy = self.grocy
        try:
            if action == "consume":
                await grocy.consume(product_id, 1)
            elif action == "spoil":
                await grocy.consume(product_id, 1, spoiled=True)
            elif action == "add":
                product = await self._product(product_id)
                days = product.get("default_best_before_days")
                await grocy.add_stock(
                    product_id,
                    {
                        "amount": 1,
                        "transaction_type": "purchase",
                        "best_before_date": best_before(
                            int(days) if days not in (None, "") else 0, date.today()
                        ),
                    },
                )
            elif action == "open":
                await grocy.open_product(product_id, 1)
            elif action == "move":
                await self._move(product_id, int(value))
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
