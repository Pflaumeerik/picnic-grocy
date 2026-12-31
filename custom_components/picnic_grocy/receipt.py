"""Shop receipts: photo → AI Task (e.g. Gemini) → review in the panel → Grocy."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import logging
from pathlib import Path
import re
import time
from typing import TYPE_CHECKING, Any
import uuid

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .ai import async_ai_json, parse_json, pick_entity
from .const import OPT_AI_ENTITY
from .grocy_api import GrocyError
from .importer import Importer, best_before

if TYPE_CHECKING:
    from .coordinator import PicnicGrocyCoordinator

_LOGGER = logging.getLogger(__name__)

MEDIA_SUBDIR = "kassenbons"
MAX_AGE_SECONDS = 2 * 24 * 3600  # unconfirmed photos are deleted after two days
MAX_IMAGE_BYTES = 12 * 1024 * 1024


def media_kind(content_type: str, data: bytes) -> tuple[str, str]:
    """File suffix and MIME type for an uploaded photo or PDF (PDF from Kaufland & Co.)."""
    if "pdf" in content_type or data[:5] == b"%PDF-":
        return ".pdf", "application/pdf"
    if "png" in content_type:
        return ".png", "image/png"
    return ".jpg", "image/jpeg"

INSTRUCTIONS = """Du liest das Foto eines Kassenbons aus einem deutschen Supermarkt.
Antworte NUR mit JSON, ohne Erklärung, in genau dieser Form:
{{"store": "Name des Geschäfts", "date": "JJJJ-MM-TT oder null", "total": Gesamtbetrag in Euro oder null,
 "items": [{{"text": "Zeile wie auf dem Bon", "name": "lesbarer Produktname ohne Kassenkürzel",
   "amount": Stückzahl als ganze Zahl, "unit_price": Preis pro Stück in Euro oder null,
   "product_id": ID aus der Produktliste unten oder null, "chilled": true bei Kühlware}}]}}

Regeln:
- Pfand, Leergut, Tüten, Summen-, Steuer- und Zahlungszeilen gar nicht ausgeben.
- Kurz antworten: "text" höchstens 25 Zeichen, Felder mit null oder false weglassen.
- Rabatt-, Coupon- und Aktionszeilen ("Rabatt", "Preisvorteil", "-0,50") sind KEINE Artikel: nie als eigene Zeile
  ausgeben, sondern den Betrag in den Preis des Artikels darüber einrechnen.
- Zeilen wie "2 x 1,29" gehören zur Zeile darüber: amount 2, unit_price 1.29.
- Ware nach Gewicht (kg): amount 1, unit_price = Zeilenpreis.
- product_id nur setzen, wenn der Artikel sicher dasselbe Produkt ist wie in der Liste (Marke darf fehlen,
  z. B. "BIO VOLLM 3,8%" = "Bio Frische Vollmilch 3,8%"). Sonst null.
- Drogerie- und Haushaltsartikel ganz normal aufnehmen.

Produktliste (ID: Name):
{products}
"""


SHELF_INSTRUCTIONS = """Du siehst ein Foto aus einem Haushalt: Kühlschrank, Tiefkühler, Regal oder Vorratsschrank.
Erkenne jedes unterscheidbare Produkt (Packungen, Flaschen, Gläser, Obst/Gemüse) und zähle es.
Antworte NUR mit JSON, ohne Erklärung:
{{"items": [{{"text": "kurze Beschreibung, was zu sehen ist", "name": "Produktname mit Marke, falls lesbar",
   "amount": Anzahl als ganze Zahl, "product_id": ID aus der Produktliste unten oder null,
   "chilled": true bei Kühlware, "skip": false}}]}}

Regeln:
- product_id nur, wenn es erkennbar dasselbe Produkt wie in der Liste ist (Marke und Sorte passen). Sonst null.
- Gleiche Packungen zusammenfassen (3 Joghurtbecher = amount 3). Lose Ware (Äpfel, Zwiebeln) als Stückzahl.
- Nichts erfinden: Was du nicht sicher erkennst, lieber weglassen. Keine Behälter mit unbekanntem Inhalt.

Produktliste (ID: Name):
{products}
"""


COMPACT_HINT = """

WICHTIG, die letzte Antwort war zu lang: Antworte jetzt so knapp wie möglich, ohne Nachdenken
über Einzelheiten. Statt "items" eine Liste "rows", jede Zeile genau
[name, amount, unit_price oder null, product_id oder null, 1 bei Kühlware sonst 0], z. B.
{{"store": "…", "date": "…", "total": 12.5, "rows": [["Bio Vollmilch", 2, 1.29, 17, 1]]}}
Kein "text", keine anderen Felder.
"""


def rows_to_items(data: dict[str, Any]) -> dict[str, Any]:
    """Compact answer (rows as lists) → the usual items format."""
    rows = data.get("rows")
    if not isinstance(rows, list):
        return data
    items = []
    for row in rows:
        if isinstance(row, dict):
            items.append(row)
            continue
        if not isinstance(row, (list, tuple)) or not row:
            continue
        row = list(row) + [None] * (5 - len(row))
        items.append(
            {"name": row[0], "amount": row[1], "unit_price": row[2],
             "product_id": row[3], "chilled": bool(row[4])}
        )
    return {**{k: v for k, v in data.items() if k != "rows"}, "items": items}


def _too_long(err: Exception) -> bool:
    return "MAX_TOKENS" in str(err).upper()


NAME_INSTRUCTIONS = """Das Foto zeigt die Verpackung eines Produkts aus einem Haushalt.
Lies den Produktnamen ab. Antworte NUR mit JSON, ohne Erklärung:
{"name": "Marke Produkt Sorte Menge, z. B. Bonduelle Kidneybohnen 400 g"}
Nur was lesbar oder eindeutig erkennbar ist, nichts erfinden, keine Werbesprüche. Unlesbar: {"name": null}
"""


@dataclass
class PendingReceipt:
    """A read receipt waiting for confirmation."""

    receipt_id: str
    path: Path
    user_id: str | None
    data: dict[str, Any] = field(default_factory=dict)
    mode: str = "receipt"


_parse_json = parse_json


def _number(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return round(float(str(value).replace(",", ".")), 2)
    except ValueError:
        return None


_DISCOUNT = re.compile(
    r"rabatt|nachlass|coupon|gutschein|preisvorteil|ersparnis|sie sparen|\bpayback\b|\bskonto\b",
    re.IGNORECASE,
)


def _is_discount(name: str, text: Any, price: Any) -> bool:
    """Discount and coupon lines are no products (never booked or counted)."""
    value = _number(price)
    if value is not None and value < 0:
        return True
    return bool(_DISCOUNT.search(f"{name} {text or ''}"))


def normalize(data: dict[str, Any], product_ids: set[int]) -> dict[str, Any]:
    """Clean up the AI answer: valid IDs, sane amounts, skip flags."""
    items = []
    for i, raw in enumerate(data.get("items") or []):
        if not isinstance(raw, dict):
            continue
        pid = raw.get("product_id")
        try:
            pid = int(pid) if pid not in (None, "", "null") else None
        except (TypeError, ValueError):
            pid = None
        if pid not in product_ids:
            pid = None
        try:
            amount = max(1, int(float(raw.get("amount") or 1)))
        except (TypeError, ValueError):
            amount = 1
        name = str(raw.get("name") or raw.get("text") or "").strip()
        if not name or _is_discount(name, raw.get("text"), raw.get("unit_price")):
            continue
        items.append(
            {
                "index": i,
                "text": str(raw.get("text") or "").strip(),
                "name": name,
                "amount": amount,
                "unit_price": _number(raw.get("unit_price")),
                "product_id": pid,
                "chilled": bool(raw.get("chilled")),
                "skip": bool(raw.get("skip")),
            }
        )
    day = str(data.get("date") or "")[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        day = None
    return {
        "store": str(data.get("store") or "").strip() or None,
        "date": day,
        "total": _number(data.get("total")),
        "items": items,
    }


class ReceiptManager:
    """Reads receipts with an AI Task entity and books confirmed lines into Grocy."""

    def __init__(self, hass: HomeAssistant, coordinator: PicnicGrocyCoordinator) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self.pending: dict[str, PendingReceipt] = {}

    @property
    def folder(self) -> Path:
        base = self.hass.config.media_dirs.get("local") or self.hass.config.path("media")
        return Path(base) / MEDIA_SUBDIR

    def _ai_entity(self) -> str:
        return pick_entity(self.hass, self.coordinator.options.get(OPT_AI_ENTITY))

    async def async_cleanup(self) -> None:
        """Delete photos of receipts that were never confirmed."""

        def _clean(folder: Path) -> None:
            if not folder.is_dir():
                return
            limit = time.time() - MAX_AGE_SECONDS
            for file in folder.iterdir():
                if file.is_file() and file.stat().st_mtime < limit:
                    file.unlink(missing_ok=True)

        await self.hass.async_add_executor_job(_clean, self.folder)

    async def async_products(self) -> list[dict[str, Any]]:
        try:
            products = await self.coordinator.grocy.products()
        except GrocyError as err:
            raise HomeAssistantError(f"Grocy: {err}") from err
        return sorted(
            ({"id": int(p["id"]), "name": p.get("name") or ""} for p in products),
            key=lambda p: p["name"].lower(),
        )

    async def async_analyze(
        self, image: bytes, content_type: str, user_id: str | None, mode: str = "receipt"
    ) -> dict[str, Any]:
        """Save the photo, let the AI read it and return the lines for review.

        mode "receipt": shop receipt → purchases. mode "shelf": photo of a fridge
        compartment or shelf → inventory (sets the counted amount).
        """
        shelf = mode == "shelf"
        if len(image) > MAX_IMAGE_BYTES:
            raise HomeAssistantError("Das Foto oder PDF ist zu groß")
        products = await self.async_products()
        receipt_id = uuid.uuid4().hex[:12]
        suffix, mime = media_kind(content_type, image)
        path = self.folder / f"{receipt_id}{suffix}"

        def _save() -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(image)

        await self.hass.async_add_executor_job(_save)
        attachment = {
            "media_content_id": f"media-source://media_source/local/{MEDIA_SUBDIR}/{path.name}",
            "media_content_type": mime,
        }
        if mode == "recipe":
            try:
                result = await self.coordinator.recipes.async_check(attachment)
            finally:
                await self.hass.async_add_executor_job(lambda: path.unlink(missing_ok=True))
            return {"mode": "recipe", **result}
        pending = PendingReceipt(receipt_id, path, user_id, mode="shelf" if shelf else "receipt")
        self.pending[receipt_id] = pending
        try:
            prompt = (SHELF_INSTRUCTIONS if shelf else INSTRUCTIONS).format(
                products="\n".join(f"{p['id']}: {p['name']}" for p in products)
            )
            task = "Regal erfassen" if shelf else "Kassenbon einlesen"
            try:
                answer = await async_ai_json(
                    self.hass, self._ai_entity(), task, prompt, [dict(attachment)]
                )
            except HomeAssistantError as err:
                if not _too_long(err):
                    raise
                # Long receipts (e.g. 90 lines from Kaufland) hit the AI's answer limit:
                # ask again for a much shorter answer.
                _LOGGER.info("KI-Antwort zu lang, frage kompakt nach")
                try:
                    answer = await async_ai_json(
                        self.hass, self._ai_entity(), task,
                        prompt + COMPACT_HINT.format(), [dict(attachment)],
                    )
                except HomeAssistantError as err2:
                    if not _too_long(err2):
                        raise
                    raise HomeAssistantError(
                        "Der Bon ist zu lang für die KI. Bitte in zwei Teilen fotografieren"
                    ) from err2
            data = normalize(rows_to_items(answer), {p["id"] for p in products})
        except Exception:
            await self.async_discard(receipt_id)
            raise
        names = {p["id"]: p["name"] for p in products}
        stock: dict[int, float] = {}
        locations: list[dict[str, Any]] = []
        if shelf:
            try:
                stock = {
                    int(s["product_id"]): float(s.get("amount") or 0)
                    for s in await self.coordinator.grocy.stock_overview()
                }
                locations = [
                    {"id": int(loc["id"]), "name": loc.get("name") or ""}
                    for loc in await self.coordinator.grocy.locations()
                ]
            except GrocyError as err:
                await self.async_discard(receipt_id)
                raise HomeAssistantError(f"Grocy: {err}") from err
        for item in data["items"]:
            item["product_name"] = names.get(item["product_id"])
            if shelf:
                item["in_stock"] = stock.get(item["product_id"], 0.0) if item["product_id"] else 0.0
        pending.data = data
        return {
            "receipt_id": receipt_id,
            "mode": pending.mode,
            **data,
            "products": products,
            "locations": locations,
        }

    async def async_product_name(self, image: bytes, content_type: str) -> dict[str, Any]:
        """Product name read from a photo of the package (the photo is deleted again)."""
        if len(image) > MAX_IMAGE_BYTES:
            raise HomeAssistantError("Das Foto ist zu groß")
        entity = self._ai_entity()
        suffix, mime = media_kind(content_type, image)
        path = self.folder / f"{uuid.uuid4().hex[:12]}{suffix}"

        def _save() -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(image)

        await self.hass.async_add_executor_job(_save)
        try:
            answer = await async_ai_json(
                self.hass, entity, "Produktname lesen", NAME_INSTRUCTIONS,
                [{
                    "media_content_id": f"media-source://media_source/local/{MEDIA_SUBDIR}/{path.name}",
                    "media_content_type": mime,
                }],
            )
        finally:
            await self.hass.async_add_executor_job(lambda: path.unlink(missing_ok=True))
        return {"name": str(answer.get("name") or "").strip()}

    async def async_discard(self, receipt_id: str) -> None:
        pending = self.pending.pop(receipt_id, None)
        if pending:
            await self.hass.async_add_executor_job(
                lambda: pending.path.unlink(missing_ok=True)
            )

    async def async_book(self, receipt_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Book the confirmed lines. Items: name, amount, unit_price, product_id ('new' = create)."""
        if receipt_id not in self.pending:
            raise HomeAssistantError("Dieser Bon ist nicht mehr offen – bitte neu fotografieren")
        if self.pending[receipt_id].mode == "shelf":
            return await self._book_shelf(receipt_id, payload)
        grocy = self.coordinator.grocy
        importer = Importer(grocy, self.coordinator.options)
        store = str(payload.get("store") or "").strip()
        day = str(payload.get("date") or "")[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            day = date.today().isoformat()
        booked, created, failed = [], [], []
        created_ids: list[int] = []
        try:
            shop_id = None
            if store:
                shops = await grocy.shopping_locations()
                shop = next(
                    (s for s in shops if str(s.get("name", "")).strip().lower() == store.lower()),
                    None,
                )
                shop_id = int(shop["id"]) if shop else await grocy.create_shopping_location(store)
            products = {int(p["id"]): p for p in await grocy.products()}
        except GrocyError as err:
            raise HomeAssistantError(f"Grocy: {err}") from err

        for item in payload.get("items") or []:
            name = str(item.get("name") or "").strip()
            pid = item.get("product_id")
            try:
                amount = max(1, int(float(item.get("amount") or 1)))
            except (TypeError, ValueError):
                amount = 1
            try:
                if pid in (None, "", "skip"):
                    continue
                if pid == "new":
                    if not name:
                        continue
                    product = await importer.create_plain_product(
                        name, bool(item.get("chilled"))
                    )
                    created.append(product["name"])
                    created_ids.append(int(product["id"]))
                else:
                    product = products.get(int(pid))
                    if product is None:
                        raise GrocyError(f"Produkt {pid} gibt es nicht mehr")
                days = product.get("default_best_before_days")
                fields: dict[str, Any] = {
                    "amount": amount,
                    "transaction_type": "purchase",
                    "best_before_date": best_before(
                        int(days) if days not in (None, "") else 0, date.fromisoformat(day)
                    ),
                    "purchased_date": day,
                    "note": f"Kassenbon {store}".strip(),
                }
                price = _number(item.get("unit_price"))
                if price is not None and 0 < price < 500:
                    fields["price"] = price
                if shop_id:
                    fields["shopping_location_id"] = shop_id
                await grocy.add_stock(int(product["id"]), fields)
                booked.append({"name": product["name"], "amount": amount})
            except (GrocyError, ValueError) as err:
                failed.append({"name": name, "message": str(err)})
        await self.async_discard(receipt_id)
        self.coordinator.estimate_later(created_ids)
        _LOGGER.info("Receipt %s booked: %s lines, %s new", receipt_id, len(booked), len(created))
        return {"booked": booked, "created": created, "failed": failed}

    async def _book_shelf(self, receipt_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Inventory: set each counted product to the counted amount at the chosen location.

        Only the stock at that location changes (same rules as the inventory per location),
        so a product that also lies elsewhere keeps its amount there. A location is required –
        without one everything used to land at the products' default location.
        """
        grocy = self.coordinator.grocy
        importer = Importer(grocy, self.coordinator.options)
        try:
            location_id = int(payload.get("location_id") or 0) or None
        except (TypeError, ValueError):
            location_id = None
        if not location_id:
            raise HomeAssistantError("Bitte oben wählen, wo fotografiert wurde (Lagerort)")
        try:
            products = {int(p["id"]): p for p in await grocy.products()}
        except GrocyError as err:
            raise HomeAssistantError(f"Grocy: {err}") from err
        created, failed = [], []
        created_ids: list[int] = []
        counts: list[dict[str, Any]] = []
        names: dict[int, str] = {}
        for item in payload.get("items") or []:
            name = str(item.get("name") or "").strip()
            pid = item.get("product_id")
            try:
                amount = max(0, int(float(item.get("amount") or 0)))
            except (TypeError, ValueError):
                amount = 0
            try:
                if pid in (None, "", "skip"):
                    continue
                if pid == "new":
                    if not name or amount == 0:
                        continue
                    product = await importer.create_plain_product(
                        name, bool(item.get("chilled")), location_id
                    )
                    created.append(product["name"])
                    created_ids.append(int(product["id"]))
                else:
                    product = products.get(int(pid))
                    if product is None:
                        raise GrocyError(f"Produkt {pid} gibt es nicht mehr")
                counts.append({"product_id": int(product["id"]), "amount": amount})
                names[int(product["id"])] = product["name"]
            except (GrocyError, ValueError) as err:
                failed.append({"name": name, "message": str(err)})
        result = await self.coordinator.pantry.async_inventory(location_id, counts)
        failed += result["failed"]
        bad = {f["name"] for f in result["failed"]}
        booked = [
            {"name": names[c["product_id"]], "amount": c["amount"]}
            for c in counts
            if names[c["product_id"]] not in bad
        ]
        await self.async_discard(receipt_id)
        self.coordinator.estimate_later(created_ids)
        return {"booked": booked, "created": created, "failed": failed}
