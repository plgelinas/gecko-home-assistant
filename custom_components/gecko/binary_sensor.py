"""Binary sensor platform for Gecko."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory

from .const import BINARY_SENSOR, DOMAIN
from .entity import GeckoEntity, GeckoEntityBase

if TYPE_CHECKING:
    from collections.abc import Callable

    from geckolib import GeckoAutomationFacadeBase
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .light_color import GeckoLightColorController
    from .spa_manager import GeckoSpaManager

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up binary_sensor platform."""
    spaman: GeckoSpaManager = hass.data[DOMAIN][entry.entry_id]
    _LOGGER.debug("Load binary sensor platform")
    if spaman.can_use_facade and spaman.facade is not None:
        entities: list[BinarySensorEntity] = [
            GeckoBinarySensor(spaman, entry, sensor)
            for sensor in spaman.facade.binary_sensors
        ]
        entities.append(
            GeckoBinarySensor(spaman, entry, spaman.facade.spa_in_use_sensor)
        )
        for light in spaman.facade.lights:
            controller = spaman.get_light_color_controller(light)
            if controller is not None:
                entities.append(
                    GeckoLightSyncProblemBinarySensor(spaman, entry, light, controller)
                )
        async_add_entities(entities)
    spaman.platform_loaded(BINARY_SENSOR)


class GeckoBinarySensor(GeckoEntity, BinarySensorEntity):
    """gecko binary_sensor class."""

    @property
    def is_on(self) -> bool:
        """Return true if the binary_sensor is on."""
        return self._automation_entity.is_on


class GeckoLightSyncProblemBinarySensor(GeckoEntityBase, BinarySensorEntity):
    """Diagnostic sensor signaling that a light's tracked color may be out of sync."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(
        self,
        spaman: GeckoSpaManager,
        entry: ConfigEntry,
        light: GeckoAutomationFacadeBase,
        controller: GeckoLightColorController,
    ) -> None:
        """Initialize the light color sync problem binary sensor."""
        super().__init__(
            spaman,
            entry,
            f"{light.unique_id}-COLOR-SYNC-PROBLEM",
            f"{light.name} color out of sync",
            light.parent_name,
        )
        self._entity_category = EntityCategory.DIAGNOSTIC
        self._controller = controller
        self._unsub_color: Callable[[], None] | None = controller.add_listener(
            self._on_color_change
        )

    def _on_color_change(self) -> None:
        """Notify HA when color sync state changes."""
        if self.hass is not None:
            self.async_schedule_update_ha_state(force_refresh=True)

    async def async_will_remove_from_hass(self) -> None:
        """Clean up controller listener when entity is removed."""
        if self._unsub_color is not None:
            self._unsub_color()
            self._unsub_color = None
        await super().async_will_remove_from_hass()

    @property
    def is_on(self) -> bool:
        """Return True if the tracked color position may be out of sync."""
        return self._controller.is_sync_uncertain

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return color cycle tracking and sync diagnostic attributes."""
        return self._controller.extra_state_attributes
