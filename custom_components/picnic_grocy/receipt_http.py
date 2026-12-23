"""HTTP endpoints and sidebar panel for reading shop receipts."""

from __future__ import annotations

from http import HTTPStatus
import logging
from pathlib import Path
from typing import Any

from aiohttp import web

from homeassistant.components import frontend, panel_custom
from homeassistant.components.http import HomeAssistantView, StaticPathConfig
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

PANEL_URL = "kassenbon"
STATIC_URL = f"/{DOMAIN}_static"
MODULE_URL = f"{STATIC_URL}/receipt-panel.js?v=0.18.0"
PANEL_ELEMENT = "picnic-grocy-receipt"
_VIEWS = f"{DOMAIN}_views_registered"
_PANEL = f"{DOMAIN}_panel_registered"


def _manager(hass: HomeAssistant):
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            return entry.runtime_data.receipts
    raise HomeAssistantError("Speisekammer ist nicht geladen")


def _coord(hass: HomeAssistant):
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            return entry.runtime_data
    raise HomeAssistantError("Speisekammer ist nicht geladen")


def _error(err: Exception) -> web.Response:
    return web.json_response({"message": str(err)}, status=HTTPStatus.BAD_REQUEST)


class ProductsView(HomeAssistantView):
    """Grocy products for the drop-down in the panel."""

    url = f"/api/{DOMAIN}/products"
    name = f"api:{DOMAIN}:products"

    async def get(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        try:
            return self.json(await _manager(hass).async_products())
        except HomeAssistantError as err:
            return _error(err)


class ReceiptUploadView(HomeAssistantView):
    """Receives the photo and returns the lines read by the AI."""

    url = f"/api/{DOMAIN}/receipt"
    name = f"api:{DOMAIN}:receipt"

    async def post(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        user = request.get("hass_user")
        try:
            reader = await request.multipart()
            image, content_type, mode = b"", "image/jpeg", "receipt"
            async for part in reader:
                if part.name == "image":
                    content_type = part.headers.get("Content-Type", content_type)
                    image = await part.read(decode=False)
                elif part.name == "mode":
                    mode = (await part.text()).strip()
            if not image:
                raise HomeAssistantError("Kein Foto erhalten")
            result = await _manager(hass).async_analyze(
                bytes(image), content_type, user.id if user else None, mode
            )
        except HomeAssistantError as err:
            return _error(err)
        except Exception as err:  # AI or service errors: show them in the panel
            _LOGGER.exception("Reading receipt failed")
            return _error(err)
        return self.json(result)


class ReceiptActionView(HomeAssistantView):
    """Book or discard a read receipt."""

    url = f"/api/{DOMAIN}/receipt/{{receipt_id}}/{{action}}"
    name = f"api:{DOMAIN}:receipt:action"

    async def post(self, request: web.Request, receipt_id: str, action: str) -> web.Response:
        hass = request.app["hass"]
        manager = _manager(hass)
        try:
            if action == "discard":
                await manager.async_discard(receipt_id)
                return self.json({"discarded": True})
            if action == "book":
                payload: dict[str, Any] = await request.json()
                return self.json(await manager.async_book(receipt_id, payload))
        except HomeAssistantError as err:
            return _error(err)
        return self.json_message("Unknown action", HTTPStatus.NOT_FOUND)


class StockView(HomeAssistantView):
    """Everything in stock, for the pantry tab."""

    url = f"/api/{DOMAIN}/stock"
    name = f"api:{DOMAIN}:stock"

    async def get(self, request: web.Request) -> web.Response:
        try:
            return self.json(await _coord(request.app["hass"]).pantry.async_stock())
        except HomeAssistantError as err:
            return _error(err)


class ProductActionView(HomeAssistantView):
    """consume / spoil / add / open / move / cart / picture for one product."""

    url = f"/api/{DOMAIN}/product/{{product_id}}/{{action}}"
    name = f"api:{DOMAIN}:product:action"

    async def post(self, request: web.Request, product_id: str, action: str) -> web.Response:
        pantry = _coord(request.app["hass"]).pantry
        try:
            pid = int(product_id)
            if action == "picture":
                reader = await request.multipart()
                data = b""
                async for part in reader:
                    if part.name == "image":
                        data = bytes(await part.read(decode=False))
                await pantry.async_set_picture(pid, data)
                return self.json({"ok": True})
            body: dict[str, Any] = {}
            if request.can_read_body:
                body = await request.json()
            loc = body.get("location_id")
            return self.json(
                await pantry.async_action(pid, action, body.get("value"), int(loc) if loc else None)
            )
        except (HomeAssistantError, ValueError) as err:
            return _error(err)


class TransferView(HomeAssistantView):
    """Umlagern: move products from one location to another."""

    url = f"/api/{DOMAIN}/transfer"
    name = f"api:{DOMAIN}:transfer"

    async def post(self, request: web.Request) -> web.Response:
        pantry = _coord(request.app["hass"]).pantry
        try:
            body = await request.json()
        except ValueError:
            body = {}
        try:
            return self.json(
                await pantry.async_transfer(
                    int(body.get("from") or 0), int(body.get("to") or 0), body.get("product_ids") or []
                )
            )
        except (HomeAssistantError, ValueError) as err:
            return _error(err)


class PictureView(HomeAssistantView):
    """Product picture from Grocy (the panel fetches it with its auth token)."""

    url = f"/api/{DOMAIN}/picture/{{product_id}}"
    name = f"api:{DOMAIN}:picture"

    async def get(self, request: web.Request, product_id: str) -> web.Response:
        try:
            result = await _coord(request.app["hass"]).pantry.async_picture(int(product_id))
        except (HomeAssistantError, ValueError):
            result = None
        if not result:
            return web.Response(status=HTTPStatus.NOT_FOUND)
        data, content_type = result
        return web.Response(
            body=data, content_type=content_type.split(";")[0],
            headers={"Cache-Control": "private, max-age=86400"},
        )


class RecipeView(HomeAssistantView):
    """suggest / save / cart / cooked / book_cooked / favorites / load / delete."""

    url = f"/api/{DOMAIN}/recipe/{{action}}"
    name = f"api:{DOMAIN}:recipe"

    async def get(self, request: web.Request, action: str) -> web.Response:
        recipes = _coord(request.app["hass"]).recipes
        if action == "favorites":
            return self.json(recipes.favorites)
        if action == "current":
            return self.json(recipes.current or {})
        return self.json_message("Unknown action", HTTPStatus.NOT_FOUND)

    async def post(self, request: web.Request, action: str) -> web.Response:
        recipes = _coord(request.app["hass"]).recipes
        body: dict[str, Any] = {}
        if request.can_read_body:
            try:
                body = await request.json()
            except ValueError:
                body = {}
        try:
            if action == "suggest":
                return self.json(
                    await recipes.async_suggest(
                        body.get("wish") or None,
                        bool(body.get("another")),
                        bool(body.get("vegetarian")),
                    )
                )
            if action == "save":
                return self.json(await recipes.async_save_current())
            if action == "cart":
                return self.json(await recipes.async_missing_to_cart(body.get("names")))
            if action == "cooked":
                return self.json(recipes.cooked_proposal())
            if action == "book_cooked":
                return self.json(await recipes.async_book_cooked(body.get("rows") or []))
            if action == "load":
                return self.json(recipes.load_favorite(str(body.get("id"))))
            if action == "delete":
                await recipes.async_delete_favorite(str(body.get("id")))
                return self.json({"ok": True})
        except HomeAssistantError as err:
            return _error(err)
        except Exception as err:  # AI errors: show them in the panel
            _LOGGER.exception("Recipe action %s failed", action)
            return _error(err)
        return self.json_message("Unknown action", HTTPStatus.NOT_FOUND)


class ScanView(HomeAssistantView):
    """Phone scanner: lookup (book known barcodes) / assign (unknown barcode)."""

    url = f"/api/{DOMAIN}/scan/{{action}}"
    name = f"api:{DOMAIN}:scan"

    async def post(self, request: web.Request, action: str) -> web.Response:
        if action == "name":
            return await self._name(request)
        pantry = _coord(request.app["hass"]).pantry
        try:
            body = await request.json()
        except ValueError:
            body = {}
        mode = body.get("mode") if body.get("mode") in ("add", "count") else "consume"
        barcode = str(body.get("barcode") or "")
        try:
            if action == "lookup":
                return self.json(await pantry.async_scan(barcode, mode))
            if action == "undo":
                tx = body.get("transaction_id")
                return self.json(
                    await pantry.async_scan_undo(
                        int(body.get("product_id") or 0), str(tx) if tx else None,
                        bool(body.get("remove_new")),
                    )
                )
            if action == "assign":
                pid, loc = body.get("product_id"), body.get("location_id")
                return self.json(
                    await pantry.async_scan_assign(
                        barcode, mode, int(pid) if pid else None, body.get("name"),
                        int(loc) if loc else None,
                    )
                )
        except (HomeAssistantError, ValueError) as err:
            return _error(err)
        return self.json_message("Unknown action", HTTPStatus.NOT_FOUND)

    async def _name(self, request: web.Request) -> web.Response:
        """Photo of a package nobody knows: the AI reads the product name."""
        try:
            image, content_type = b"", "image/jpeg"
            async for part in await request.multipart():
                if part.name == "image":
                    content_type = part.headers.get("Content-Type", content_type)
                    image = bytes(await part.read(decode=False))
            if not image:
                raise HomeAssistantError("Kein Foto erhalten")
            return self.json(
                await _manager(request.app["hass"]).async_product_name(image, content_type)
            )
        except HomeAssistantError as err:
            return _error(err)
        except Exception as err:  # AI errors: show them in the panel
            _LOGGER.exception("Reading the product name failed")
            return _error(err)


class InventoryView(HomeAssistantView):
    """Full inventory of one location: set the counted amounts."""

    url = f"/api/{DOMAIN}/inventory"
    name = f"api:{DOMAIN}:inventory"

    async def post(self, request: web.Request) -> web.Response:
        pantry = _coord(request.app["hass"]).pantry
        try:
            body = await request.json()
        except ValueError:
            body = {}
        try:
            loc = body.get("location_id")
            return self.json(
                await pantry.async_inventory(
                    int(loc) if loc not in (None, "", "all") else None,
                    body.get("counts") or [],
                    body.get("zero") or [],
                )
            )
        except (HomeAssistantError, ValueError) as err:
            return _error(err)


async def async_register(hass: HomeAssistant, sidebar: bool = True) -> None:
    """Register views, static files and (optionally) the sidebar panel (once)."""
    if getattr(hass, "http", None) is None or "frontend" not in hass.config.components:
        _LOGGER.debug("No frontend/http loaded – receipt panel not registered")
        return
    if not hass.data.get(_VIEWS):
        hass.data[_VIEWS] = True
        hass.http.register_view(ProductsView())
        hass.http.register_view(ReceiptUploadView())
        hass.http.register_view(ReceiptActionView())
        hass.http.register_view(StockView())
        hass.http.register_view(ProductActionView())
        hass.http.register_view(PictureView())
        hass.http.register_view(RecipeView())
        hass.http.register_view(ScanView())
        hass.http.register_view(InventoryView())
        hass.http.register_view(TransferView())
        await hass.http.async_register_static_paths(
            [StaticPathConfig(STATIC_URL, str(Path(__file__).parent / "frontend"), False)]
        )
        # Also load the module on every dashboard, for custom:speisekammer-card.
        frontend.add_extra_js_url(hass, MODULE_URL)
    if not sidebar:
        async_unregister_panel(hass)
        return
    if hass.data.get(_PANEL):
        return
    hass.data[_PANEL] = True
    await panel_custom.async_register_panel(
        hass,
        frontend_url_path=PANEL_URL,
        webcomponent_name=PANEL_ELEMENT,
        sidebar_title="Speisekammer",
        sidebar_icon="mdi:receipt-text-outline",
        module_url=MODULE_URL,
        require_admin=False,
    )


def async_unregister_panel(hass: HomeAssistant) -> None:
    """Remove the panel when the last entry unloads (views stay until restart)."""
    if hass.data.get(_PANEL):
        frontend.async_remove_panel(hass, PANEL_URL)
        hass.data[_PANEL] = False
