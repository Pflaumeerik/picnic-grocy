"""Learns how fast each product is used and predicts when it runs out."""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import BARCODE_PREFIX, DOMAIN, OPT_FORECAST_DAYS, OPT_FORECAST_TODO
from .grocy_api import GrocyClient, GrocyError

_LOGGER = logging.getLogger(__name__)

WINDOW_DAYS = 60  # look at the last two months
MIN_SPAN_DAYS = 14  # never extrapolate from less than two weeks
MIN_EVENTS = 3  # three "used up" bookings before we trust a rate


def _when(row: dict[str, Any]) -> datetime | None:
    raw = str(row.get("row_created_timestamp") or row.get("used_date") or "")
    parsed = dt_util.parse_datetime(raw.replace(" ", "T")) if raw else None
    if parsed is None:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt_util.get_default_time_zone())


def forecast(
    log: list[dict[str, Any]],
    stock: dict[int, float],
    names: dict[int, str],
    lead_days: int,
    now: datetime,
) -> list[dict[str, Any]]:
    """Products that run out within lead_days, soonest first."""
    since = now - timedelta(days=WINDOW_DAYS)
    used: dict[int, list[tuple[datetime, float]]] = {}
    for row in log:
        if str(row.get("transaction_type")) != "consume":
            continue
        if int(row.get("undone") or 0) or int(row.get("spoiled") or 0):
            continue  # undone bookings and thrown-away food are not "using"
        when = _when(row)
        if when is None or when < since:
            continue
        pid = int(row.get("product_id") or 0)
        used.setdefault(pid, []).append((when, abs(float(row.get("amount") or 0))))

    result = []
    for pid, events in used.items():
        if len(events) < MIN_EVENTS or pid not in names:
            continue
        first = min(t for t, _ in events)
        span = min(WINDOW_DAYS, max(MIN_SPAN_DAYS, (now - first).days))
        per_day = sum(a for _, a in events) / span
        if per_day <= 0:
            continue
        left = stock.get(pid, 0.0)
        days_left = left / per_day
        if days_left > lead_days:
            continue
        result.append(
            {
                "product_id": pid,
                "name": names[pid],
                "in_stock": left,
                "per_week": round(per_day * 7, 1),
                "days_left": round(days_left, 1),
            }
        )
    result.sort(key=lambda r: (r["days_left"], r["name"].lower()))
    return result


class ForecastCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Recomputed at start-up, with the daily check and on request."""

    config_entry: ConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, grocy: GrocyClient, options
    ) -> None:
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=f"{DOMAIN}_forecast", update_interval=None
        )
        self.grocy = grocy
        self._options = options  # callable → current options

    async def _async_update_data(self) -> dict[str, Any]:
        opts = self._options()
        lead = int(opts.get(OPT_FORECAST_DAYS, 4))
        try:
            log = await self.grocy.stock_log()
            stock_rows = await self.grocy.stock_overview()
            products = await self.grocy.products()
            barcodes = await self.grocy.product_barcodes()
        except GrocyError as err:
            raise UpdateFailed(f"Grocy: {err}") from err
        stock = {int(s["product_id"]): float(s.get("amount") or 0) for s in stock_rows}
        names = {int(p["id"]): p.get("name") or "" for p in products}
        picnic = {
            int(b["product_id"]): str(b["barcode"])[len(BARCODE_PREFIX):]
            for b in barcodes
            if str(b.get("barcode") or "").startswith(BARCODE_PREFIX)
        }
        items = forecast(log, stock, names, lead, dt_util.now())
        for item in items:
            item["picnic_id"] = picnic.get(item["product_id"])
        if todo := opts.get(OPT_FORECAST_TODO):
            await self._add_to_todo(todo, items)
        return {"lead_days": lead, "items": items}

    async def _add_to_todo(self, entity_id: str, items: list[dict[str, Any]]) -> None:
        """Put soon-empty products on a to-do list, once (open items are not duplicated)."""
        if not items or self.hass.states.get(entity_id) is None:
            return
        try:
            existing = await self.hass.services.async_call(
                "todo",
                "get_items",
                {"entity_id": entity_id, "status": "needs_action"},
                blocking=True,
                return_response=True,
            )
        except HomeAssistantError as err:
            _LOGGER.warning("Could not read %s: %s", entity_id, err)
            return
        open_names = {
            str(i.get("summary", "")).strip().lower()
            for i in (existing or {}).get(entity_id, {}).get("items", [])
        }
        for item in items:
            if item["name"].strip().lower() in open_names:
                continue
            days = item["days_left"]
            note = "leer" if days <= 0 else f"reicht noch ca. {days:g} Tage"
            try:
                await self.hass.services.async_call(
                    "todo",
                    "add_item",
                    {
                        "entity_id": entity_id,
                        "item": item["name"],
                        "description": f"{note} (Verbrauch ~{item['per_week']:g}/Woche)",
                    },
                    blocking=True,
                )
            except HomeAssistantError as err:
                _LOGGER.warning("Could not add %s to %s: %s", item["name"], entity_id, err)
