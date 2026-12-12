"""Find the shop barcodes (EAN) of products bought at Picnic, ahead of scanning.

Picnic does not tell which EAN an article has, but it answers the other way
round: an EAN → its Picnic article. So for every Grocy product with a Picnic
barcode (picnic:<article id>) and no EAN yet, Open Food Facts is searched by
name, and each plausible EAN is checked with Picnic. Only an EAN that Picnic
maps to exactly this article is saved, so a scan later finds the product
directly. Products without a confirmed EAN are tried again after RETRY_AFTER.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
import re
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .cart import _tokens
from .const import BARCODE_PREFIX, DOMAIN, STORAGE_VERSION
from .grocy_api import GrocyError
from .off_api import search_products
from .picnic_api import PicnicError

_LOGGER = logging.getLogger(__name__)

SEARCH_PAUSE = 6.5  # seconds; Open Food Facts allows ~10 searches per minute
MAX_CHECKS = 5  # candidate EANs checked with Picnic per product
MIN_SCORE = 0.5
RETRY_AFTER = timedelta(days=30)
TRACE_LIMIT = 10
NOTIFICATION_ID = f"{DOMAIN}_ean_finder"


def is_ean(code: str) -> bool:
    return code.isdigit() and 8 <= len(code) <= 14


def score(product_name: str, candidate_name: str) -> float:
    """Share of the product's words found in the candidate (partial words half)."""
    ref = _tokens(product_name)
    tok = _tokens(candidate_name)
    if not ref or not tok:
        return 0.0
    hits = sum(
        1.0 if t in tok else 0.5 if any(t in o or o in t for o in tok if len(o) > 3) else 0.0
        for t in ref
    )
    return hits / len(ref)


def search_terms(name: str) -> list[str]:
    """Full name first, then without amounts and percentages (Milch 3,5% → Milch)."""
    full = " ".join(name.split())
    short = " ".join(w for w in full.split() if not re.search(r"\d", w))
    return [t for t in dict.fromkeys((full, short)) if t]


class EanFinder:
    """Fills in missing EANs for Picnic products, one run at a time."""

    def __init__(self, coordinator: Any) -> None:
        self.coordinator = coordinator
        self.hass = coordinator.hass
        self._store: Store[dict[str, Any]] = Store(
            self.hass,
            STORAGE_VERSION,
            f"{DOMAIN}.eans.{coordinator.config_entry.entry_id}",
        )
        self._tried: dict[str, str] = {}
        self._loaded = False
        self._lock = asyncio.Lock()
        self.pause = SEARCH_PAUSE

    @property
    def running(self) -> bool:
        return self._lock.locked()

    async def _load(self) -> None:
        if not self._loaded:
            self._tried = ((await self._store.async_load()) or {}).get("tried", {})
            self._loaded = True

    async def async_todo(
        self, product_ids: list[int] | None = None, retry: bool = False
    ) -> list[tuple[int, str, str]]:
        """(product id, name, Picnic article id) of products still without EAN."""
        await self._load()
        grocy = self.coordinator.grocy
        try:
            products = await grocy.products()
            barcodes = await grocy.product_barcodes()
        except GrocyError as err:
            raise HomeAssistantError(f"Grocy: {err}") from err
        picnic_ids: dict[int, str] = {}
        with_ean: set[int] = set()
        for b in barcodes:
            pid = int(b.get("product_id") or 0)
            code = str(b.get("barcode") or "")
            if code.startswith(BARCODE_PREFIX):
                picnic_ids.setdefault(pid, code[len(BARCODE_PREFIX):])
            elif is_ean(code):
                with_ean.add(pid)
        now = dt_util.utcnow()
        todo = []
        for product in products:
            pid = int(product["id"])
            if pid not in picnic_ids or pid in with_ean:
                continue
            if product_ids is not None and pid not in product_ids:
                continue
            tried = dt_util.parse_datetime(self._tried.get(str(pid), "") or "")
            if not retry and product_ids is None and tried and now - tried < RETRY_AFTER:
                continue
            todo.append((pid, str(product.get("name") or ""), picnic_ids[pid]))
        return todo

    def start(self, product_ids: list[int] | None = None, retry: bool = False) -> None:
        """Run in the background and report the result as a notification."""

        async def _run() -> None:
            try:
                result = await self.async_run(product_ids, retry)
            except HomeAssistantError as err:
                _LOGGER.warning("EAN search failed: %s", err)
                return
            if result.get("checked"):
                self._notify(result)

        self.hass.async_create_background_task(_run(), f"{DOMAIN} ean finder")

    async def async_run(
        self,
        product_ids: list[int] | None = None,
        retry: bool = False,
        trace: bool = False,
    ) -> dict[str, Any]:
        """Search EANs; returns counts, the names found and optionally a trace."""
        if self._lock.locked():
            return {"already_running": True, "checked": 0}
        async with self._lock:
            return await self._run(product_ids, retry, trace)

    async def _run(
        self, product_ids: list[int] | None, retry: bool, trace: bool
    ) -> dict[str, Any]:
        todo = await self.async_todo(product_ids, retry)
        grocy = self.coordinator.grocy
        picnic = self.coordinator.picnic
        session = async_get_clientsession(self.hass)
        try:
            taken = {str(b.get("barcode") or "") for b in await grocy.product_barcodes()}
        except GrocyError as err:
            raise HomeAssistantError(f"Grocy: {err}") from err
        result: dict[str, Any] = {
            "checked": 0,
            "found": 0,
            "not_found": 0,
            "picnic_checks": 0,
            "picnic_answers": 0,
            "found_names": [],
        }
        traces: list[dict[str, Any]] = []
        first_search = True
        for pid, name, article_id in todo:
            result["checked"] += 1
            candidates: list[dict[str, str]] = []
            for terms in search_terms(name):
                if not first_search:
                    await asyncio.sleep(self.pause)
                first_search = False
                candidates = await search_products(session, terms)
                if candidates:
                    break
            ranked = sorted(
                (
                    (score(name, c["name"]), c)
                    for c in candidates
                    if c["code"] not in taken
                ),
                key=lambda sc: sc[0],
                reverse=True,
            )
            ranked = [(s, c) for s, c in ranked if s >= MIN_SCORE][:MAX_CHECKS]
            found = None
            for _, cand in ranked:
                hops: list[str] | None = [] if trace and len(traces) < TRACE_LIMIT else None
                try:
                    answer = await picnic.article_id_by_gtin(cand["code"], trace=hops)
                except PicnicError as err:
                    _LOGGER.debug("Picnic GTIN check of %s failed: %s", cand["code"], err)
                    answer = None
                result["picnic_checks"] += 1
                if answer:
                    result["picnic_answers"] += 1
                if hops is not None:
                    traces.append(
                        {"product": name, "ean": cand["code"], "candidate": cand["name"],
                         "picnic_id": answer, "expected": article_id, "hops": hops}
                    )
                if answer == article_id:
                    found = cand
                    break
            if found:
                try:
                    await grocy.add_barcode(pid, found["code"], "EAN über Picnic bestätigt")
                except GrocyError as err:
                    _LOGGER.warning("Could not save EAN for %s: %s", name, err)
                    continue
                taken.add(found["code"])
                result["found"] += 1
                result["found_names"].append(name)
                self._tried.pop(str(pid), None)
            else:
                result["not_found"] += 1
                self._tried[str(pid)] = dt_util.utcnow().isoformat()
        await self._store.async_save({"tried": self._tried})
        if trace:
            result["trace"] = traces
        _LOGGER.info(
            "EAN search: %s checked, %s found, %s Picnic checks (%s answered)",
            result["checked"], result["found"], result["picnic_checks"], result["picnic_answers"],
        )
        return result

    def _notify(self, result: dict[str, Any]) -> None:
        german = (self.hass.config.language or "").startswith("de")
        names = result["found_names"]
        if german:
            lines = [
                f"{result['checked']} Picnic-Produkte geprüft, für {result['found']} "
                "den Barcode gefunden. Diese erkennt der Scanner jetzt direkt."
            ]
            if names:
                lines.append("")
                lines += [f"- {n}" for n in names[:30]]
                if len(names) > 30:
                    lines.append(f"- … und {len(names) - 30} weitere")
            if result["not_found"]:
                lines.append("")
                lines.append(
                    f"Für {result['not_found']} Produkte war kein passender Barcode zu finden. "
                    "Die ordnest du wie bisher beim ersten Scannen zu."
                )
            if result["picnic_checks"] and not result["picnic_answers"]:
                lines.append("")
                lines.append(
                    "Hinweis: Picnic hat auf keine einzige Barcode-Abfrage geantwortet. "
                    "Vermutlich hat Picnic die Abfrage geändert."
                )
            title = "Speisekammer: Barcodes gesucht"
        else:
            lines = [
                f"{result['checked']} Picnic products checked, barcode found for "
                f"{result['found']}."
            ]
            if result["picnic_checks"] and not result["picnic_answers"]:
                lines.append("Picnic did not answer any barcode check.")
            title = "Speisekammer: barcode search"
        persistent_notification.async_create(
            self.hass, "\n".join(lines), title=title, notification_id=NOTIFICATION_ID
        )
