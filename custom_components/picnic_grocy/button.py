"""Button: check Picnic for new deliveries right now."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import PicnicGrocyConfigEntry
from .const import DOMAIN
from .coordinator import PicnicGrocyCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PicnicGrocyConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        [CheckNowButton(coordinator), RefreshCartButton(coordinator), FindEansButton(coordinator)]
    )


class CheckNowButton(CoordinatorEntity[PicnicGrocyCoordinator], ButtonEntity):
    """Imports any new completed delivery, like the daily check."""

    _attr_has_entity_name = True
    _attr_translation_key = "check_now"
    _attr_icon = "mdi:cart-arrow-down"

    def __init__(self, coordinator: PicnicGrocyCoordinator) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.entry_id}_check_now"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Speisekammer",
            manufacturer="picnic-grocy",
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def available(self) -> bool:
        return True

    async def async_press(self) -> None:
        await self.coordinator.async_refresh()


class RefreshCartButton(CheckNowButton):
    """Fetch the Picnic cart now (e.g. after changes in the Picnic app)."""

    _attr_translation_key = "refresh_cart"

    def __init__(self, coordinator: PicnicGrocyCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_refresh_cart"
        self._attr_icon = "mdi:cart-sync"

    async def async_press(self) -> None:
        await self.coordinator.cart.async_refresh()


class FindEansButton(CheckNowButton):
    """Search the shop barcodes of all Picnic products (runs in the background)."""

    _attr_translation_key = "find_eans"

    def __init__(self, coordinator: PicnicGrocyCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_find_eans"
        self._attr_icon = "mdi:barcode-scan"

    async def async_press(self) -> None:
        if self.coordinator.eans is not None and not self.coordinator.eans.running:
            self.coordinator.eans.start()
