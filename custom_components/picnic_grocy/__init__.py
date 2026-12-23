"""Speisekammer: book delivered Picnic groceries into Grocy."""

from __future__ import annotations

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .best_before import async_estimate
from .cart import CartCoordinator
from .const import (
    OPT_SIDEBAR,
    ATTR_AMOUNT,
    ATTR_ANOTHER,
    ATTR_ANSWER,
    ATTR_ASSIGN,
    ATTR_BARCODE,
    ATTR_NAME,
    ATTR_CONFIG_ENTRY_ID,
    ATTR_DEBUG,
    ATTR_DELIVERY_ID,
    ATTR_DRY_RUN,
    ATTR_FIX_LOCATION,
    ATTR_FORCE,
    ATTR_ONLY_DEFAULTS,
    ATTR_PICNIC_ID,
    ATTR_PRODUCT,
    ATTR_PRODUCT_IDS,
    ATTR_UPDATE_STOCK,
    ATTR_WISH,
    ATTR_VEGETARIAN,
    CONF_AUTH_TOKEN,
    CONF_COUNTRY,
    CONF_GROCY_API_KEY,
    CONF_GROCY_URL,
    DOMAIN,
    SERVICE_ADD_TO_CART,
    SERVICE_ESTIMATE_BEST_BEFORE,
    SERVICE_FETCH_PICTURES,
    SERVICE_GET_FORECAST,
    SERVICE_GET_CART,
    SERVICE_IMPORT_DELIVERY,
    SERVICE_LOOKUP_BARCODE,
    SERVICE_CREATE_FROM_BARCODE,
    SERVICE_RECIPE_ANSWER,
    SERVICE_RECIPE_COOKED,
    SERVICE_REMOVE_FROM_CART,
    SERVICE_SUGGEST_RECIPE,
    SERVICE_FIND_EANS,
    ATTR_LOCATION,
    ATTR_RETRY,
    ATTR_TRACE,
    ATTR_WAIT,
)
from .coordinator import PicnicGrocyCoordinator
from .ean_finder import EanFinder
from .forecast import ForecastCoordinator
from .grocy_api import GrocyClient
from .picnic_api import PicnicClient
from .pantry import PantryManager
from .receipt import ReceiptManager
from .recipes import RecipeManager
from .receipt_http import async_register as async_register_receipt_http
from .receipt_http import async_unregister_panel
from .scheduler import ImportScheduler

PLATFORMS = [Platform.BUTTON, Platform.SENSOR]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type PicnicGrocyConfigEntry = ConfigEntry[PicnicGrocyCoordinator]

SERVICE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional(ATTR_DELIVERY_ID): cv.string,
        vol.Optional(ATTR_DRY_RUN, default=True): cv.boolean,
        vol.Optional(ATTR_DEBUG, default=False): cv.boolean,
    }
)

CART_ADD_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
            vol.Optional(ATTR_PRODUCT): cv.string,
            vol.Optional(ATTR_PICNIC_ID): cv.string,
            vol.Optional(ATTR_AMOUNT, default=1): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=50)
            ),
        }
    ),
    cv.has_at_least_one_key(ATTR_PRODUCT, ATTR_PICNIC_ID),
)
CART_REMOVE_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
            vol.Optional(ATTR_PRODUCT): cv.string,
            vol.Optional(ATTR_PICNIC_ID): cv.string,
            vol.Optional(ATTR_AMOUNT): vol.All(vol.Coerce(int), vol.Range(min=1, max=50)),
        }
    ),
    cv.has_at_least_one_key(ATTR_PRODUCT, ATTR_PICNIC_ID),
)
CART_GET_SCHEMA = vol.Schema({vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string})
ESTIMATE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional(ATTR_PRODUCT_IDS): vol.All(cv.ensure_list, [vol.Coerce(int)]),
        vol.Optional(ATTR_ONLY_DEFAULTS, default=True): cv.boolean,
        vol.Optional(ATTR_UPDATE_STOCK, default=True): cv.boolean,
        vol.Optional(ATTR_FIX_LOCATION, default=False): cv.boolean,
    }
)
PICTURES_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional(ATTR_PRODUCT_IDS): vol.All(cv.ensure_list, [vol.Coerce(int)]),
        vol.Optional(ATTR_FORCE, default=False): cv.boolean,
    }
)
SUGGEST_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional(ATTR_WISH): cv.string,
        vol.Optional(ATTR_ANOTHER, default=False): cv.boolean,
        vol.Optional(ATTR_VEGETARIAN, default=False): cv.boolean,
    }
)
ANSWER_SCHEMA = vol.Schema(
    {vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string, vol.Required(ATTR_ANSWER): cv.boolean}
)
CREATE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required(ATTR_BARCODE): cv.string,
        vol.Required(ATTR_NAME): cv.string,
        vol.Optional(ATTR_LOCATION): cv.string,
    }
)

FIND_EANS_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional(ATTR_PRODUCT_IDS): vol.All(cv.ensure_list, [vol.Coerce(int)]),
        vol.Optional(ATTR_RETRY, default=False): cv.boolean,
        vol.Optional(ATTR_WAIT, default=False): cv.boolean,
        vol.Optional(ATTR_TRACE, default=False): cv.boolean,
    }
)

LOOKUP_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required(ATTR_BARCODE): cv.string,
        vol.Optional(ATTR_ASSIGN, default=False): cv.boolean,
    }
)


def _coordinator(hass: HomeAssistant, call: ServiceCall) -> PicnicGrocyCoordinator:
    entries = [
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.state is ConfigEntryState.LOADED
    ]
    if entry_id := call.data.get(ATTR_CONFIG_ENTRY_ID):
        entries = [e for e in entries if e.entry_id == entry_id]
    if not entries:
        raise ServiceValidationError("No loaded Speisekammer entry found")
    return entries[0].runtime_data


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions."""

    async def _import(call: ServiceCall) -> ServiceResponse:
        coordinator = _coordinator(hass, call)
        result = await coordinator.async_import(
            call.data.get(ATTR_DELIVERY_ID) or None,
            dry_run=call.data[ATTR_DRY_RUN],
            debug=call.data[ATTR_DEBUG],
        )
        data = result.as_dict()
        if not call.data[ATTR_DEBUG]:
            for item in data["items"]:
                item.pop("raw", None)
        return data

    hass.services.async_register(
        DOMAIN,
        SERVICE_IMPORT_DELIVERY,
        _import,
        schema=SERVICE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )

    async def _add(call: ServiceCall) -> ServiceResponse:
        return await _coordinator(hass, call).cart.async_add(
            call.data.get(ATTR_PRODUCT), call.data.get(ATTR_PICNIC_ID), call.data[ATTR_AMOUNT]
        )

    async def _remove(call: ServiceCall) -> ServiceResponse:
        return await _coordinator(hass, call).cart.async_remove(
            call.data.get(ATTR_PRODUCT), call.data.get(ATTR_PICNIC_ID), call.data.get(ATTR_AMOUNT)
        )

    async def _get(call: ServiceCall) -> ServiceResponse:
        return await _coordinator(hass, call).cart.async_get()

    async def _lookup(call: ServiceCall) -> ServiceResponse:
        return await _coordinator(hass, call).cart.async_lookup_barcode(
            call.data[ATTR_BARCODE], call.data[ATTR_ASSIGN]
        )

    async def _create(call: ServiceCall) -> ServiceResponse:
        return await _coordinator(hass, call).cart.async_create_from_barcode(
            call.data[ATTR_BARCODE], call.data[ATTR_NAME], call.data.get(ATTR_LOCATION)
        )

    async def _estimate(call: ServiceCall) -> ServiceResponse:
        return await async_estimate(
            _coordinator(hass, call),
            call.data.get(ATTR_PRODUCT_IDS),
            call.data[ATTR_ONLY_DEFAULTS],
            call.data[ATTR_UPDATE_STOCK],
            call.data[ATTR_FIX_LOCATION],
        )

    async def _forecast(call: ServiceCall) -> ServiceResponse:
        fc = _coordinator(hass, call).forecast
        await fc.async_refresh()
        if not fc.last_update_success:
            raise HomeAssistantError(str(fc.last_exception))
        return fc.data

    async def _pictures(call: ServiceCall) -> ServiceResponse:
        return await _coordinator(hass, call).pantry.async_fetch_pictures(
            call.data.get(ATTR_PRODUCT_IDS), call.data[ATTR_FORCE]
        )

    async def _find_eans(call: ServiceCall) -> ServiceResponse:
        finder = _coordinator(hass, call).eans
        ids = call.data.get(ATTR_PRODUCT_IDS)
        if call.data[ATTR_WAIT] or call.data[ATTR_TRACE]:
            return await finder.async_run(ids, call.data[ATTR_RETRY], call.data[ATTR_TRACE])
        if finder.running:
            return {"started": False, "already_running": True}
        todo = await finder.async_todo(ids, call.data[ATTR_RETRY])
        finder.start(ids, call.data[ATTR_RETRY])
        return {"started": True, "products": len(todo)}

    async def _suggest(call: ServiceCall) -> ServiceResponse:
        return await _coordinator(hass, call).recipes.async_voice_suggest(
            call.data[ATTR_ANOTHER], call.data.get(ATTR_WISH), call.data[ATTR_VEGETARIAN]
        )

    async def _answer(call: ServiceCall) -> ServiceResponse:
        return {"speech": await _coordinator(hass, call).recipes.async_answer(call.data[ATTR_ANSWER])}

    async def _cooked(call: ServiceCall) -> ServiceResponse:
        recipes = _coordinator(hass, call).recipes
        return {"speech": recipes.speech_cooked(), "rows": recipes.cooked_proposal()}

    for name, handler, schema, response in (
        (SERVICE_ADD_TO_CART, _add, CART_ADD_SCHEMA, SupportsResponse.OPTIONAL),
        (SERVICE_REMOVE_FROM_CART, _remove, CART_REMOVE_SCHEMA, SupportsResponse.OPTIONAL),
        (SERVICE_GET_CART, _get, CART_GET_SCHEMA, SupportsResponse.ONLY),
        (SERVICE_LOOKUP_BARCODE, _lookup, LOOKUP_SCHEMA, SupportsResponse.ONLY),
        (SERVICE_CREATE_FROM_BARCODE, _create, CREATE_SCHEMA, SupportsResponse.OPTIONAL),
        (SERVICE_ESTIMATE_BEST_BEFORE, _estimate, ESTIMATE_SCHEMA, SupportsResponse.OPTIONAL),
        (SERVICE_GET_FORECAST, _forecast, CART_GET_SCHEMA, SupportsResponse.ONLY),
        (SERVICE_FETCH_PICTURES, _pictures, PICTURES_SCHEMA, SupportsResponse.OPTIONAL),
        (SERVICE_FIND_EANS, _find_eans, FIND_EANS_SCHEMA, SupportsResponse.OPTIONAL),
        (SERVICE_SUGGEST_RECIPE, _suggest, SUGGEST_SCHEMA, SupportsResponse.ONLY),
        (SERVICE_RECIPE_ANSWER, _answer, ANSWER_SCHEMA, SupportsResponse.ONLY),
        (SERVICE_RECIPE_COOKED, _cooked, CART_GET_SCHEMA, SupportsResponse.ONLY),
    ):
        hass.services.async_register(
            DOMAIN, name, handler, schema=schema, supports_response=response
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: PicnicGrocyConfigEntry) -> bool:
    """Set up from a config entry."""
    session = async_get_clientsession(hass)
    picnic = PicnicClient(
        session, entry.data[CONF_COUNTRY], entry.data.get(CONF_AUTH_TOKEN)
    )
    grocy = GrocyClient(
        session, entry.data[CONF_GROCY_URL], entry.data[CONF_GROCY_API_KEY]
    )
    coordinator = PicnicGrocyCoordinator(hass, entry, picnic, grocy)
    await coordinator.async_load()
    await coordinator.async_config_entry_first_refresh()
    coordinator.cart = CartCoordinator(
        hass, entry, picnic, grocy, coordinator._persist_token
    )
    # The cart is a nice-to-have: a failing first fetch must not block setup.
    await coordinator.cart.async_refresh()
    coordinator.forecast = ForecastCoordinator(
        hass, entry, grocy, lambda: coordinator.options
    )
    await coordinator.forecast.async_refresh()
    coordinator.pantry = PantryManager(coordinator)
    coordinator.recipes = RecipeManager(coordinator)
    coordinator.eans = EanFinder(coordinator)
    await coordinator.recipes.async_load()
    coordinator.receipts = ReceiptManager(hass, coordinator)
    await coordinator.receipts.async_cleanup()
    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    scheduler = ImportScheduler(hass, coordinator)
    scheduler.start()
    entry.async_on_unload(scheduler.stop)
    entry.async_on_unload(entry.add_update_listener(_reload_on_options))
    await async_register_receipt_http(hass, bool(coordinator.options.get(OPT_SIDEBAR, True)))
    return True


async def _reload_on_options(hass: HomeAssistant, entry: PicnicGrocyConfigEntry) -> None:
    """Reload when options change (token refreshes also fire this listener)."""
    coordinator = entry.runtime_data
    if dict(entry.options) != coordinator.options_at_setup:
        await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: PicnicGrocyConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded and not [
        e
        for e in hass.config_entries.async_loaded_entries(DOMAIN)
        if e.entry_id != entry.entry_id
    ]:
        async_unregister_panel(hass)
    return unloaded
