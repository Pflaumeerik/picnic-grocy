"""Shop receipts: photo → AI Task (e.g. Gemini) → review in the panel → Grocy."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import json
import logging
from pathlib import Path
import re
import time
from typing import TYPE_CHECKING, Any
import uuid

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .grocy_api import GrocyError
from .importer import Importer, best_before

if TYPE_CHECKING:
    from .coordinator import PicnicGrocyCoordinator

_LOGGER = logging.getLogger(__name__)

MEDIA_SUBDIR = "kassenbons"
MAX_AGE_SECONDS = 2 * 24 * 3600  # unconfirmed photos are deleted after two days
MAX_IMAGE_BYTES = 12 * 1024 * 1024

INSTRUCTIONS = """Du liest das Foto eines Kassenbons aus einem deutschen Supermarkt.
Antworte NUR mit JSON, ohne Erklärung, in genau dieser Form:
{{"store": "Name des Geschäfts", "date": "JJJJ-MM-TT oder null", "total": Gesamtbetrag in Euro oder null,
 "items": [{{"text": "Zeile wie auf dem Bon", "name": "lesbarer Produktname ohne Kassenkürzel",
   "amount": Stückzahl als ganze Zahl, "unit_price": Preis pro Stück in Euro oder null,
   "product_id": ID aus der Produktliste unten oder null, "chilled": true bei Kühlware,
   "skip": true bei Pfand, Leergut, Tüten, Zwischensummen und Zahlungszeilen}}]}}

Regeln:
- Rabatt- und Aktionszeilen ("Rabatt", "-0,50") in den Preis des Artikels darüber einrechnen, nicht als eigene Zeile.
- Zeilen wie "2 x 1,29" gehören zur Zeile darüber: amount 2, unit_price 1.29.
- Ware nach Gewicht (kg): amount 1, unit_price = Zeilenpreis.
- product_id nur setzen, wenn der Artikel sicher dasselbe Produkt ist wie in der Liste (Marke darf fehlen,
  z. B. "BIO VOLLM 3,8%" = "Bio Frische Vollmilch 3,8%"). Sonst null.
- Drogerie- und Haushaltsartikel ganz normal aufnehmen.

Produktliste (ID: Name):
{products}
"""


@dataclass
class PendingReceipt:
    """A read receipt waiting for confirmation."""

    receipt_id: str
    path: Path
    user_id: str | None
    data: dict[str, Any] = field(default_factory=dict)


def _parse_json(text: Any) -> dict[str, Any]:
    if isinstance(text, dict):
        return text
    raw = str(text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE)
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end < start:
        raise HomeAssistantError("Die KI hat keine lesbare Liste geliefert")
    try:
        return json.loads(raw[start : end + 1])
    except ValueError as err:
        raise HomeAssistantError("Die KI hat keine lesbare Liste geliefert") from err


def _number(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return round(float(str(value).replace(",", ".")), 2)
    except ValueError:
        return None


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
        if not name:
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
        states = self.hass.states.async_entity_ids("ai_task")
        if not states:
            raise HomeAssistantError(
                "Keine KI eingerichtet: Es fehlt eine AI-Task-Entität (z. B. Google Gemini)"
            )
        preferred = None
        prefs = self.hass.data.get("ai_task_preferences")
        if prefs is not None:
            preferred = getattr(prefs, "gen_data_entity_id", None)
        return preferred if preferred in states else sorted(states)[0]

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
        self, image: bytes, content_type: str, user_id: str | None
    ) -> dict[str, Any]:
        """Save the photo, let the AI read it and return the lines for review."""
        if len(image) > MAX_IMAGE_BYTES:
            raise HomeAssistantError("Das Foto ist zu groß")
        products = await self.async_products()
        receipt_id = uuid.uuid4().hex[:12]
        suffix = ".png" if "png" in content_type else ".jpg"
        path = self.folder / f"{receipt_id}{suffix}"

        def _save() -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(image)

        await self.hass.async_add_executor_job(_save)
        pending = PendingReceipt(receipt_id, path, user_id)
        self.pending[receipt_id] = pending
        try:
            response = await self.hass.services.async_call(
                "ai_task",
                "generate_data",
                {
                    "task_name": "Kassenbon einlesen",
                    "entity_id": self._ai_entity(),
                    "instructions": INSTRUCTIONS.format(
                        products="\n".join(f"{p['id']}: {p['name']}" for p in products)
                    ),
                    "attachments": [
                        {
                            "media_content_id": f"media-source://media_source/local/{MEDIA_SUBDIR}/{path.name}",
                            "media_content_type": "image/png" if suffix == ".png" else "image/jpeg",
                        }
                    ],
                },
                blocking=True,
                return_response=True,
            )
            data = normalize(
                _parse_json((response or {}).get("data")), {p["id"] for p in products}
            )
        except Exception:
            await self.async_discard(receipt_id)
            raise
        names = {p["id"]: p["name"] for p in products}
        for item in data["items"]:
            item["product_name"] = names.get(item["product_id"])
        pending.data = data
        return {"receipt_id": receipt_id, **data, "products": products}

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
        grocy = self.coordinator.grocy
        importer = Importer(grocy, self.coordinator.options)
        store = str(payload.get("store") or "").strip()
        day = str(payload.get("date") or "")[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            day = date.today().isoformat()
        booked, created, failed = [], [], []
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
        _LOGGER.info("Receipt %s booked: %s lines, %s new", receipt_id, len(booked), len(created))
        return {"booked": booked, "created": created, "failed": failed}
