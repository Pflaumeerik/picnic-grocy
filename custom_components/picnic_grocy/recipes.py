"""Recipe ideas from what is at home, recipe checks from a photo, and booking after cooking."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import logging
import re
from typing import TYPE_CHECKING, Any
import uuid

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .ai import async_ai_json, pick_entity
from .const import (
    DOMAIN,
    OPT_AI_ENTITY,
    OPT_FOOD_PREFS,
    OPT_PERSONS,
    OPT_VEGETARIANS,
    OPT_WEEKDAY_MINUTES,
)
from .grocy_api import GrocyError

if TYPE_CHECKING:
    from .coordinator import PicnicGrocyCoordinator

_LOGGER = logging.getLogger(__name__)

STORE_VERSION = 1
PENDING_MINUTES = 10  # a spoken "ja" refers to the last question for this long
SHOWN_RESET_HOURS = 6  # "was anderes" avoids what was suggested in the last hours

RECIPE_JSON = """{{"title": "Name des Gerichts", "why": "ein kurzer Satz, warum es passt (ohne IDs und Klammern, wird vorgelesen)",
 "minutes": Gesamtzeit, "servings": Portionen,
 "ingredients": [{{"name": "Zutat", "amount": "200 g", "product_id": ID aus dem Vorrat oder null,
   "use": "all" wenn die Packung(en) aufgebraucht werden, "part" wenn nur ein Teil, "units": verbrauchte Packungen/Stück als Zahl}}],
 "missing": [{{"name": "Zutat, die fehlt", "amount": "1 Bund", "optional": true/false}}],
 "veggie": "vegetarische Variante für die Vegetarier oder null",
 "steps": ["kurzer Arbeitsschritt", "…"]}}"""

SUGGEST = """Du bist die Kochhilfe einer Familie. Schlage EIN Gericht für heute vor.
Regeln:
- Nutze möglichst, was im Vorrat ist. Was bald abläuft (wenige Tage, abgelaufen, angebrochen), zuerst verwerten.
- Höchstens 1–3 fehlende Zutaten, die man leicht besorgt; Grundzutaten wie Salz, Pfeffer, Öl, Wasser gelten als vorhanden.
- Haushalt: {persons} Personen. Vorlieben: {prefs}. Zeit: {time_rule}.
- Nicht vorschlagen (gerade schon genannt): {exclude}.
{veggie}{favorites}{wish}
Antworte NUR mit JSON in dieser Form:
""" + RECIPE_JSON + """

Vorrat (ID: Name – Menge – Haltbarkeit):
{stock}
"""

CHECK = """Auf dem Bild ist ein Rezept bzw. eine Zutatenliste (z. B. Thermomix/Cookidoo-Screenshot oder Kochbuch).
Lies Titel und alle Zutaten und vergleiche sie mit dem Vorrat unten.
- "status": "have" (genug da), "low" (da, aber wahrscheinlich zu wenig) oder "missing" (fehlt).
- Bei "low"/"missing": "substitute" mit einem sinnvollen Ersatz AUS DEM VORRAT (Name + product_id), sonst null.
  Beispiele: Sahne → Cremefine; Schalotte → Zwiebel; Parmesan → anderer Hartkäse.
- Grundzutaten wie Salz, Pfeffer, Öl, Wasser gelten als vorhanden.
Antworte NUR mit JSON:
{{"title": "Rezeptname", "servings": Portionen oder null, "minutes": Zeit oder null,
 "items": [{{"name": "Zutat", "amount": "200 g", "status": "have", "product_id": ID oder null,
   "substitute": {{"name": "…", "product_id": ID}} oder null, "note": "kurzer Hinweis oder leer",
   "use": "all" oder "part", "units": Zahl}}],
 "steps": []}}

Vorrat (ID: Name – Menge – Haltbarkeit):
{stock}
"""


BRANDS = re.compile(
    r"^(edeka bio bio|edeka herzstücke|edeka genussmomente|edeka bio|edeka|gut&günstig|bio)\s+",
    re.IGNORECASE,
)


def vegetarian_names(text: str | None) -> list[str]:
    """'Antje, Elina' → ['Antje', 'Elina']."""
    return [n.strip() for n in re.split(r"[,;]| und ", text or "") if n.strip()]


def spoken(name: str) -> str:
    """Product name as it should be read aloud: no store brand, no % sign."""
    return BRANDS.sub("", name or "").replace("%", " Prozent").replace("&", " und ").strip()


def _plain(text: str) -> str:
    """Remove '(23, 63)' style IDs the AI sometimes leaves in its explanation."""
    return re.sub(r"\s*\((?:ID\s*)?\d+(?:\s*,\s*\d+)*\)", "", text or "").strip()


def _int(value: Any) -> int | None:
    try:
        return int(value) if value not in (None, "", "null") else None
    except (TypeError, ValueError):
        return None


class RecipeManager:
    """Suggestions, favourites, recipe checks and the voice follow-ups ('ja', 'was anderes')."""

    def __init__(self, coordinator: PicnicGrocyCoordinator) -> None:
        self.coordinator = coordinator
        self.hass = coordinator.hass
        self.current: dict[str, Any] | None = None
        self._shown: list[tuple[datetime, str]] = []
        self.pending: dict[str, Any] | None = None
        self._store: Store[list[dict[str, Any]]] = Store(
            self.hass, STORE_VERSION, f"{DOMAIN}.recipes"
        )
        self.favorites: list[dict[str, Any]] = []

    async def async_load(self) -> None:
        self.favorites = await self._store.async_load() or []

    # --- context ---------------------------------------------------------------

    async def _stock(self) -> tuple[str, dict[int, dict[str, Any]]]:
        """Stock as prompt text, and {product_id: info} for validation."""
        try:
            stock = await self.coordinator.grocy.stock_overview()
            products = {int(p["id"]): p for p in await self.coordinator.grocy.products()}
        except GrocyError as err:
            raise HomeAssistantError(f"Grocy: {err}") from err
        today = date.today()
        lines, info = [], {}
        for row in stock:
            amount = float(row.get("amount") or 0)
            if amount <= 0:
                continue
            pid = int(row["product_id"])
            name = (products.get(pid) or {}).get("name") or f"Produkt {pid}"
            bbd = str(row.get("best_before_date") or "")[:10]
            if not bbd or bbd >= "2999":
                keep = "lange haltbar"
            else:
                try:
                    days = (date.fromisoformat(bbd) - today).days
                except ValueError:
                    days = None
                keep = (
                    "?"
                    if days is None
                    else f"seit {-days} Tagen abgelaufen"
                    if days < 0
                    else "heute fällig"
                    if days == 0
                    else f"noch {days} Tage"
                )
            opened = float(row.get("amount_opened") or 0)
            lines.append(
                f"{pid}: {name} – {amount:g} Stück{' (angebrochen)' if opened else ''} – {keep}"
            )
            info[pid] = {"name": name, "amount": amount}
        return "\n".join(lines), info

    def _time_rule(self) -> str:
        minutes = int(self.coordinator.options.get(OPT_WEEKDAY_MINUTES, 30))
        if date.today().weekday() >= 5:
            return "heute ist Wochenende, es darf aufwendiger sein"
        return f"heute ist ein Werktag, höchstens {minutes} Minuten"

    def _exclude(self) -> list[str]:
        limit = dt_util.utcnow() - timedelta(hours=SHOWN_RESET_HOURS)
        self._shown = [(t, n) for t, n in self._shown if t > limit]
        return [n for _, n in self._shown]

    def _clean(self, recipe: dict[str, Any], info: dict[int, dict[str, Any]]) -> dict[str, Any]:
        ingredients = []
        for ing in recipe.get("ingredients") or []:
            if not isinstance(ing, dict) or not ing.get("name"):
                continue
            pid = _int(ing.get("product_id"))
            if pid not in info:
                pid = None
            try:
                units = max(0.0, float(ing.get("units") or (1 if ing.get("use") == "all" else 0)))
            except (TypeError, ValueError):
                units = 0.0
            ingredients.append(
                {
                    "name": str(ing["name"]),
                    "amount": str(ing.get("amount") or ""),
                    "product_id": pid,
                    "product_name": info[pid]["name"] if pid else None,
                    "use": "all" if ing.get("use") == "all" else "part",
                    "units": units,
                }
            )
        missing = [
            {
                "name": str(m.get("name")),
                "amount": str(m.get("amount") or ""),
                "optional": bool(m.get("optional")),
            }
            for m in recipe.get("missing") or []
            if isinstance(m, dict) and m.get("name")
        ]
        return {
            "id": uuid.uuid4().hex[:10],
            "title": str(recipe.get("title") or "Gericht"),
            "why": _plain(str(recipe.get("why") or "")),
            "minutes": _int(recipe.get("minutes")),
            "servings": _int(recipe.get("servings")),
            "ingredients": ingredients,
            "missing": missing,
            "steps": [str(s) for s in recipe.get("steps") or [] if s],
            "veggie": _plain(str(recipe.get("veggie") or "")) or None,
        }

    def _entity(self) -> str:
        return pick_entity(self.hass, self.coordinator.options.get(OPT_AI_ENTITY))

    # --- suggestions -------------------------------------------------------------

    def _veggie_rule(self, vegetarian: bool) -> str:
        """Prompt lines for vegetarians in the household, or a fully vegetarian dish."""
        if vegetarian:
            return "- Das ganze Gericht muss vegetarisch sein: kein Fleisch, keine Wurst, kein Fisch. \"veggie\" ist dann null.\n"
        names = vegetarian_names(self.coordinator.options.get(OPT_VEGETARIANS))
        if not names:
            return ""
        who = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " und " + names[-1]
        return (
            f"- {who} isst vegetarisch. Enthält das Gericht Fleisch, Wurst oder Fisch, beschreibe in "
            f"\"veggie\" in einem kurzen Satz die vegetarische Variante für {who} "
            "(was statt Fleisch/Fisch, am besten aus dem Vorrat, z. B. Tofu, Halloumi, Kichererbsen, "
            "vegane Wurst), so dass es im selben Kochgang klappt. Fehlt dafür etwas, gehört es zu "
            "\"missing\". Ist das Gericht ohnehin vegetarisch, ist \"veggie\" null.\n"
        )

    async def async_suggest(
        self, wish: str | None = None, another: bool = False, vegetarian: bool = False
    ) -> dict[str, Any]:
        stock_text, info = await self._stock()
        if not info:
            raise HomeAssistantError("Im Vorrat ist nichts eingetragen")
        if not another:
            self._shown = []
        opts = self.coordinator.options
        favorites = ""
        if self.favorites:
            favorites = (
                "- Lieblingsgerichte der Familie (bevorzugen, wenn sie mit dem Vorrat passen): "
                + "; ".join(f["title"] for f in self.favorites[:30])
                + "\n"
            )
        answer = await async_ai_json(
            self.hass,
            self._entity(),
            "Rezeptvorschlag",
            SUGGEST.format(
                persons=int(opts.get(OPT_PERSONS, 4)),
                prefs=opts.get(OPT_FOOD_PREFS) or "gemischte Küche, gern auch vegetarisch",
                time_rule=self._time_rule(),
                exclude=", ".join(self._exclude()) or "nichts",
                veggie=self._veggie_rule(vegetarian),
                favorites=favorites,
                wish=f"- Wunsch: {wish}\n" if wish else "",
                stock=stock_text,
            ),
        )
        recipe = self._clean(answer, info)
        recipe["source"] = "suggestion"
        recipe["vegetarian"] = vegetarian
        if vegetarian:
            recipe["veggie"] = None
        self.current = recipe
        self._shown.append((dt_util.utcnow(), recipe["title"]))
        return recipe

    def speech_for(self, recipe: dict[str, Any]) -> tuple[str, str | None]:
        """What the satellite says, and which question is pending ('cart' or None)."""
        text = f"Wie wäre es mit {recipe['title']}?"
        if recipe["why"]:
            text += f" {recipe['why'].rstrip('.')}."
        if recipe.get("veggie"):
            text += f" {recipe['veggie'].rstrip('.')}."
        needed = [m["name"] for m in recipe["missing"] if not m["optional"]]
        if needed:
            names = needed[0] if len(needed) == 1 else ", ".join(needed[:-1]) + " und " + needed[-1]
            text += f" Dafür fehlt {names}. Soll ich das in den Picnic-Warenkorb legen?"
            return text, "cart"
        return text + " Alles andere ist da. Oder soll ich etwas anderes vorschlagen?", None

    async def async_voice_suggest(
        self, another: bool = False, wish: str | None = None, vegetarian: bool = False
    ) -> dict[str, Any]:
        recipe = await self.async_suggest(wish, another, vegetarian)
        speech, pending = self.speech_for(recipe)
        self.pending = {"type": pending, "at": dt_util.utcnow()} if pending else None
        return {"speech": speech, "recipe": recipe}

    # --- missing → cart ---------------------------------------------------------

    async def async_missing_to_cart(self, names: list[str] | None = None) -> dict[str, Any]:
        if not self.current:
            raise HomeAssistantError("Es gibt gerade kein Rezept")
        wanted = [m["name"] for m in self.current["missing"]] if names is None else names
        added, unknown = [], []
        for name in wanted:
            try:
                result = await self.coordinator.cart.async_add(name, None, 1)
                added.append(result["name"])
            except HomeAssistantError:
                if await self._picnic_search_add(name):
                    added.append(name)
                else:
                    unknown.append(name)
        return {"added": added, "unknown": unknown}

    async def _picnic_search_add(self, name: str) -> bool:
        """Fallback: the core Picnic integration's name search (first hit)."""
        entries = self.hass.config_entries.async_loaded_entries("picnic")
        if not entries or not self.hass.services.has_service("picnic", "add_product"):
            return False
        try:
            await self.hass.services.async_call(
                "picnic",
                "add_product",
                {"config_entry_id": entries[0].entry_id, "product_name": name, "amount": 1},
                blocking=True,
            )
        except HomeAssistantError:
            return False
        return True

    # --- after cooking ------------------------------------------------------------

    def cooked_proposal(self, recipe: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        recipe = recipe or self.current
        if not recipe:
            return []
        rows: dict[int, dict[str, Any]] = {}
        for ing in recipe["ingredients"]:
            pid = ing.get("product_id")
            if not pid:
                continue
            row = rows.setdefault(
                pid,
                {"product_id": pid, "name": ing.get("product_name") or ing["name"],
                 "action": "open", "amount": 0.0},
            )
            if ing.get("use") == "all":
                row["action"] = "consume"
                row["amount"] += max(1.0, float(ing.get("units") or 1))
        for row in rows.values():
            if row["action"] == "open":
                row["amount"] = 1.0
        return list(rows.values())

    async def async_book_cooked(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        grocy = self.coordinator.grocy
        done, failed = [], []
        for row in rows:
            pid = _int(row.get("product_id"))
            action = row.get("action")
            if not pid or action not in ("consume", "open"):
                continue
            try:
                amount = max(0.0, float(row.get("amount") or 1))
                if amount == 0:
                    continue
                if action == "consume":
                    await grocy.consume(pid, amount)
                else:
                    await grocy.open_product(pid, 1)
                done.append({"name": row.get("name"), "action": action, "amount": amount})
            except (GrocyError, ValueError) as err:
                failed.append({"name": row.get("name"), "message": str(err)})
        return {"booked": done, "failed": failed}

    def speech_cooked(self) -> str:
        rows = self.cooked_proposal()
        if not rows:
            self.pending = None
            return "Ich weiß gerade nicht, was ihr gekocht habt. Frag mich erst nach einem Rezept oder buche es in der Vorrat-Ansicht aus."
        parts = [
            f"{spoken(r['name'])} aufgebraucht" if r["action"] == "consume" else f"{spoken(r['name'])} angebrochen"
            for r in rows
        ]
        self.pending = {"type": "cooked", "at": dt_util.utcnow(), "rows": rows}
        return "Ich würde ausbuchen: " + ", ".join(parts) + ". Soll ich das so machen?"

    # --- spoken yes / no ------------------------------------------------------------

    async def async_answer(self, yes: bool) -> str:
        pending = self.pending
        self.pending = None
        if not pending or pending["at"] < dt_util.utcnow() - timedelta(minutes=PENDING_MINUTES):
            return "Ich habe gerade nichts gefragt."
        if not yes:
            return "Alles klar, dann nicht."
        if pending["type"] == "cart":
            result = await self.async_missing_to_cart(
                [m["name"] for m in (self.current or {}).get("missing", []) if not m["optional"]]
            )
            if not result["added"]:
                return "Das habe ich bei Picnic leider nicht gefunden."
            text = "Liegt im Picnic-Warenkorb: " + ", ".join(spoken(a) for a in result["added"]) + "."
            if result["unknown"]:
                text += " Nicht gefunden: " + ", ".join(result["unknown"]) + "."
            return text
        if pending["type"] == "cooked":
            result = await self.async_book_cooked(pending["rows"])
            if result["failed"]:
                return "Teilweise ausgebucht, nicht geklappt bei: " + ", ".join(
                    f["name"] for f in result["failed"]
                ) + "."
            return "Erledigt, ist ausgebucht. Guten Appetit!"
        return "Erledigt."

    # --- favourites -------------------------------------------------------------------

    async def async_save_current(self) -> dict[str, Any]:
        if not self.current:
            raise HomeAssistantError("Es gibt gerade kein Rezept")
        recipe = {**self.current, "saved": dt_util.now().isoformat()}
        self.favorites = [f for f in self.favorites if f["title"].lower() != recipe["title"].lower()]
        self.favorites.insert(0, recipe)
        await self._store.async_save(self.favorites)
        return recipe

    async def async_delete_favorite(self, recipe_id: str) -> None:
        self.favorites = [f for f in self.favorites if f["id"] != recipe_id]
        await self._store.async_save(self.favorites)

    def load_favorite(self, recipe_id: str) -> dict[str, Any]:
        recipe = next((f for f in self.favorites if f["id"] == recipe_id), None)
        if recipe is None:
            raise HomeAssistantError("Rezept nicht gefunden")
        self.current = recipe
        return recipe

    # --- recipe check from a photo -------------------------------------------------------

    async def async_check(self, attachment: dict[str, str]) -> dict[str, Any]:
        stock_text, info = await self._stock()
        answer = await async_ai_json(
            self.hass,
            self._entity(),
            "Rezept prüfen",
            CHECK.format(stock=stock_text or "(leer)"),
            [attachment],
        )
        items = []
        for raw in answer.get("items") or []:
            if not isinstance(raw, dict) or not raw.get("name"):
                continue
            pid = _int(raw.get("product_id"))
            if pid not in info:
                pid = None
            sub = raw.get("substitute") if isinstance(raw.get("substitute"), dict) else None
            sub_id = _int(sub.get("product_id")) if sub else None
            if sub and sub_id not in info:
                sub_id = None
            status = raw.get("status") if raw.get("status") in ("have", "low", "missing") else "missing"
            items.append(
                {
                    "name": str(raw["name"]),
                    "amount": str(raw.get("amount") or ""),
                    "status": status,
                    "product_id": pid,
                    "product_name": info[pid]["name"] if pid else None,
                    "substitute": {"name": str(sub.get("name") or ""), "product_id": sub_id}
                    if sub and sub.get("name")
                    else None,
                    "note": str(raw.get("note") or ""),
                    "use": "all" if raw.get("use") == "all" else "part",
                    "units": raw.get("units") or 0,
                }
            )
        # Make it the current recipe, so "missing → cart" and "cooked" work the same way.
        ingredients = []
        for it in items:
            pid = it["product_id"] or (it["substitute"] or {}).get("product_id")
            if pid:
                ingredients.append(
                    {"name": it["name"], "amount": it["amount"], "product_id": pid,
                     "product_name": info[pid]["name"], "use": it["use"], "units": it["units"]}
                )
        self.current = {
            "id": uuid.uuid4().hex[:10],
            "title": str(answer.get("title") or "Rezept"),
            "why": "",
            "minutes": _int(answer.get("minutes")),
            "servings": _int(answer.get("servings")),
            "ingredients": ingredients,
            "missing": [
                {"name": it["name"], "amount": it["amount"], "optional": False}
                for it in items
                if it["status"] == "missing" and not it["substitute"]
            ],
            "steps": [str(s) for s in answer.get("steps") or [] if s],
            "source": "check",
        }
        return {"recipe": self.current, "items": items}
