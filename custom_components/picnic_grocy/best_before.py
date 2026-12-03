"""Best-before days per product, estimated by the AI instead of a flat 7/180 days."""

from __future__ import annotations

from datetime import date, timedelta
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError

from .ai import async_ai_json, pick_entity
from .const import OPT_AI_ENTITY, OPT_BBD_DURABLE, OPT_BBD_PERISHABLE
from .grocy_api import GrocyError

if TYPE_CHECKING:
    from .coordinator import PicnicGrocyCoordinator

_LOGGER = logging.getLogger(__name__)
BATCH = 40
NEVER = "2999-12-31"

INSTRUCTIONS = """Schätze für jedes Produkt eines deutschen Haushalts die typische Haltbarkeit.
- "days": Tage ab Einkauf, ungeöffnet, gelagert wie angegeben (Tiefkühler = Tiefkühl-Haltbarkeit).
  Frisches Obst/Gemüse/Brot realistisch kurz, Konserven/Nudeln/Reis lang.
  Nicht-Lebensmittel (Drogerie, Putzmittel, Kaminholz …): 0 (= läuft nicht ab).
- "days_after_open": Tage nach dem Öffnen (Milch ~5, Sahne ~4, Aufschnitt ~4), 0 wenn egal.
Antworte NUR mit JSON: {{"items": [{{"id": 12, "days": 10, "days_after_open": 4}}]}}

Produkte (ID: Name – Lagerort):
{products}
"""


async def async_estimate(
    coordinator: PicnicGrocyCoordinator,
    product_ids: list[int] | None = None,
    only_defaults: bool = True,
    update_stock: bool = True,
) -> dict[str, Any]:
    """Ask the AI, write default_best_before_days, and fix stock entries that used the old default."""
    hass = coordinator.hass
    grocy = coordinator.grocy
    opts = coordinator.options
    defaults = {int(opts.get(OPT_BBD_PERISHABLE, 7)), int(opts.get(OPT_BBD_DURABLE, 180))}
    try:
        products = await grocy.products()
        locations = {int(loc["id"]): loc.get("name") for loc in await grocy.locations()}
    except GrocyError as err:
        raise HomeAssistantError(f"Grocy: {err}") from err

    chosen = [
        p
        for p in products
        if (product_ids is None or int(p["id"]) in product_ids)
        and (
            not only_defaults
            or product_ids is not None
            or int(p.get("default_best_before_days") or 0) in defaults
        )
    ]
    entity = pick_entity(hass, opts.get(OPT_AI_ENTITY))
    changes: list[dict[str, Any]] = []
    for start in range(0, len(chosen), BATCH):
        batch = chosen[start : start + BATCH]
        answer = await async_ai_json(
            hass,
            entity,
            "Haltbarkeit schätzen",
            INSTRUCTIONS.format(
                products="\n".join(
                    f"{p['id']}: {p['name']} – {locations.get(int(p.get('location_id') or 0), '?')}"
                    for p in batch
                )
            ),
        )
        by_id = {int(p["id"]): p for p in batch}
        for est in answer.get("items") or []:
            try:
                pid = int(est["id"])
                days = max(0, min(3650, int(est.get("days") or 0)))
                after_open = max(0, min(365, int(est.get("days_after_open") or 0)))
            except (KeyError, TypeError, ValueError):
                continue
            product = by_id.get(pid)
            if product is None:
                continue
            old = int(product.get("default_best_before_days") or 0)
            change = {"product_id": pid, "name": product["name"], "old_days": old, "days": days,
                      "days_after_open": after_open, "stock_entries_updated": 0}
            try:
                await grocy.update_product(
                    pid,
                    {"default_best_before_days": days,
                     "default_best_before_days_after_open": after_open},
                )
                if update_stock and days != old:
                    change["stock_entries_updated"] = await _fix_entries(grocy, pid, old, days)
            except GrocyError as err:
                change["error"] = str(err)
            changes.append(change)
    _LOGGER.info("Best-before estimated for %s products", len(changes))
    return {"entity_id": entity, "changed": changes}


async def _fix_entries(grocy, product_id: int, old_days: int, new_days: int) -> int:
    """Re-date stock entries whose best-before is exactly purchase + old default (i.e. guessed)."""
    fixed = 0
    for entry in await grocy.stock_entries(product_id):
        bbd = str(entry.get("best_before_date") or "")[:10]
        bought = str(entry.get("purchased_date") or "")[:10]
        if not bought:
            continue
        try:
            purchased = date.fromisoformat(bought)
        except ValueError:
            continue
        guessed = NEVER if old_days <= 0 else (purchased + timedelta(days=old_days)).isoformat()
        if bbd != guessed:
            continue  # set by hand or by the shop: keep
        new = NEVER if new_days <= 0 else (purchased + timedelta(days=new_days)).isoformat()
        await grocy.update_stock_entry(
            int(entry["id"]),
            {
                "amount": entry.get("amount"),
                "best_before_date": new,
                "location_id": entry.get("location_id"),
                "price": entry.get("price"),
                "open": entry.get("open", 0),
                "purchased_date": bought,
                "shopping_location_id": entry.get("shopping_location_id"),
            },
        )
        fixed += 1
    return fixed
