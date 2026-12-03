"""Best-before days per product, estimated by the AI instead of a flat 7/180 days."""

from __future__ import annotations

from datetime import date, timedelta
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError

from .ai import async_ai_json, pick_entity
from .const import (
    OPT_AI_ENTITY,
    OPT_BBD_DURABLE,
    OPT_BBD_PERISHABLE,
    OPT_LOCATION_CHILLED_ID,
    OPT_LOCATION_ID,
)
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
- "storage": wo das Produkt hingehört: "freezer" (Tiefkühlware, z. B. TK-Fisch, Pommes/Frites zum Backen,
  Eis, TK-Gemüse, TK-Pizza), "fridge" (Kühlware), "pantry" (Vorratsschrank) oder "none" (kein Lebensmittel).
  Der angegebene Lagerort kann falsch sein – entscheide nach dem Produkt.
Antworte NUR mit JSON: {{"items": [{{"id": 12, "days": 10, "days_after_open": 4, "storage": "fridge"}}]}}

Produkte (ID: Name – Lagerort):
{products}
"""


async def async_estimate(
    coordinator: PicnicGrocyCoordinator,
    product_ids: list[int] | None = None,
    only_defaults: bool = True,
    update_stock: bool = True,
    fix_location: bool = False,
) -> dict[str, Any]:
    """Ask the AI, write default_best_before_days, and fix stock entries that used the old default."""
    hass = coordinator.hass
    grocy = coordinator.grocy
    opts = coordinator.options
    defaults = {int(opts.get(OPT_BBD_PERISHABLE, 7)), int(opts.get(OPT_BBD_DURABLE, 180))}
    try:
        products = await grocy.products()
        location_rows = await grocy.locations()
    except GrocyError as err:
        raise HomeAssistantError(f"Grocy: {err}") from err
    locations = {int(loc["id"]): loc.get("name") for loc in location_rows}
    targets = _storage_targets(location_rows, opts)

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
            old_loc = int(product.get("location_id") or 0)
            new_loc = _new_location(str(est.get("storage") or ""), old_loc, targets) if fix_location else old_loc
            change = {"product_id": pid, "name": product["name"], "old_days": old, "days": days,
                      "days_after_open": after_open, "storage": est.get("storage"),
                      "stock_entries_updated": 0}
            fields: dict[str, Any] = {
                "default_best_before_days": days,
                "default_best_before_days_after_open": after_open,
            }
            if new_loc != old_loc:
                fields["location_id"] = new_loc
                change["moved_to"] = locations.get(new_loc)
            try:
                await grocy.update_product(pid, fields)
                if (update_stock and days != old) or new_loc != old_loc:
                    change["stock_entries_updated"] = await _fix_entries(
                        grocy, pid, old, days if update_stock else old, old_loc, new_loc
                    )
            except GrocyError as err:
                change["error"] = str(err)
            changes.append(change)
    _LOGGER.info("Best-before estimated for %s products", len(changes))
    return {"entity_id": entity, "changed": changes}


def _storage_targets(locations: list[dict[str, Any]], opts: dict[str, Any]) -> dict[str, int]:
    """Grocy location IDs for 'freezer', 'fridge' and 'pantry'."""
    targets: dict[str, int] = {}
    for loc in locations:
        name = str(loc.get("name") or "").lower()
        if "freezer" not in targets and (
            int(loc.get("is_freezer") or 0) or any(w in name for w in ("tiefkühl", "gefrier", "freezer"))
        ):
            targets["freezer"] = int(loc["id"])
        if "fridge" not in targets and any(w in name for w in ("kühlschrank", "fridge")):
            targets["fridge"] = int(loc["id"])
    if opts.get(OPT_LOCATION_CHILLED_ID):
        targets["fridge"] = int(opts[OPT_LOCATION_CHILLED_ID])
    if opts.get(OPT_LOCATION_ID):
        targets["pantry"] = int(opts[OPT_LOCATION_ID])
    return targets


def _new_location(storage: str, current: int, targets: dict[str, int]) -> int:
    """Move to the freezer always; to the fridge only from the general pantry location."""
    if storage == "freezer" and "freezer" in targets:
        return targets["freezer"]
    if storage == "fridge" and "fridge" in targets and current == targets.get("pantry"):
        return targets["fridge"]
    return current


async def _fix_entries(
    grocy, product_id: int, old_days: int, new_days: int, old_loc: int = 0, new_loc: int = 0
) -> int:
    """Re-date guessed best-before dates and move entries along with the product."""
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
        new = bbd
        if bbd == guessed and new_days != old_days:  # set by hand or by the shop: keep
            new = NEVER if new_days <= 0 else (purchased + timedelta(days=new_days)).isoformat()
        location = entry.get("location_id")
        if new_loc != old_loc and int(location or 0) == old_loc:
            location = new_loc
        if new == bbd and location == entry.get("location_id"):
            continue
        await grocy.update_stock_entry(
            int(entry["id"]),
            {
                "amount": entry.get("amount"),
                "best_before_date": new,
                "location_id": location,
                "price": entry.get("price"),
                "open": entry.get("open", 0),
                "purchased_date": bought,
                "shopping_location_id": entry.get("shopping_location_id"),
            },
        )
        fixed += 1
    return fixed
