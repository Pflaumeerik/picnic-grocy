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
PANEL_ELEMENT = "picnic-grocy-receipt"
_VIEWS = f"{DOMAIN}_views_registered"
_PANEL = f"{DOMAIN}_panel_registered"


def _manager(hass: HomeAssistant):
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            return entry.runtime_data.receipts
    raise HomeAssistantError("Picnic → Grocy ist nicht geladen")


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


async def async_register(hass: HomeAssistant) -> None:
    """Register views, static files and the sidebar panel (once)."""
    if getattr(hass, "http", None) is None or "frontend" not in hass.config.components:
        _LOGGER.debug("No frontend/http loaded – receipt panel not registered")
        return
    if not hass.data.get(_VIEWS):
        hass.data[_VIEWS] = True
        hass.http.register_view(ProductsView())
        hass.http.register_view(ReceiptUploadView())
        hass.http.register_view(ReceiptActionView())
        await hass.http.async_register_static_paths(
            [StaticPathConfig(STATIC_URL, str(Path(__file__).parent / "frontend"), False)]
        )
    if hass.data.get(_PANEL):
        return
    hass.data[_PANEL] = True
    await panel_custom.async_register_panel(
        hass,
        frontend_url_path=PANEL_URL,
        webcomponent_name=PANEL_ELEMENT,
        sidebar_title="Kassenbon & Vorrat",
        sidebar_icon="mdi:receipt-text-outline",
        module_url=f"{STATIC_URL}/receipt-panel.js?v=0.8.0",
        require_admin=False,
    )


def async_unregister_panel(hass: HomeAssistant) -> None:
    """Remove the panel when the last entry unloads (views stay until restart)."""
    if hass.data.get(_PANEL):
        frontend.async_remove_panel(hass, PANEL_URL)
        hass.data[_PANEL] = False
