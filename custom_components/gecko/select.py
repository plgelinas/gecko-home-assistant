"""Switch platform for Gecko."""

import logging
from typing import TYPE_CHECKING, Any

from geckolib import GeckoAutomationFacadeBase
from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SELECT
from .entity import GeckoEntity, GeckoEntityBase
from .light_color import GeckoLightColorController
from .spa_manager import GeckoSpaManager

if TYPE_CHECKING:
    from collections.abc import Callable

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up select platform."""
    spaman: GeckoSpaManager = hass.data[DOMAIN][entry.entry_id]
    # facade can be None while can_use_facade is still True: async_reset nulls
    # it immediately but the teardown event is processed asynchronously
    if spaman.can_use_facade and spaman.facade is not None:
        selects = []
        if spaman.facade.heatpump.is_available:
            selects.append(GeckoHeatPump(spaman, entry, spaman.facade.heatpump))
        if spaman.facade.ingrid.is_available:
            selects.append(GeckoInGrid(spaman, entry, spaman.facade.ingrid))
        if spaman.facade.lockmode.is_available:
            selects.append(GeckoLockMode(spaman, entry, spaman.facade.lockmode))
        if spaman.facade.keypad.backlight.is_available:
            selects.append(
                GeckoKeypadBacklight(spaman, entry, spaman.facade.keypad.backlight)
            )
        if spaman.facade.inmix.is_available and spaman.facade.inmix.syncro.is_available:
            selects.append(GeckoInMixSync(spaman, entry))
        if spaman.facade.water_care.is_available:
            selects.append(GeckoWatercare(spaman, entry))
        if spaman.facade.bainultra.is_available:
            selects.extend(
                [
                    GeckoBainBackrest(spaman, entry, select)
                    for select in spaman.facade.bainultra.selects
                ]
            )
            if spaman.facade.bainultra.chroma.is_available:
                selects.append(
                    GeckoBainChroma(spaman, entry, spaman.facade.bainultra.chroma)
                )
            selects.append(
                GeckoSelect(spaman, entry, spaman.facade.bainultra.drying_cycle)
            )
        for light in spaman.facade.lights:
            controller = spaman.get_light_color_controller(light)
            if controller is not None:
                selects.append(
                    GeckoLightSyncColorSelect(spaman, entry, light, controller)
                )

        async_add_entities(selects)
    spaman.platform_loaded(SELECT)


class GeckoSelect(GeckoEntity, SelectEntity):
    """Gecko select class."""

    def __init__(
        self,
        spaman: GeckoSpaManager,
        entry: ConfigEntry,
        select: GeckoAutomationFacadeBase,
    ) -> None:
        """Initialize the select."""
        super().__init__(spaman, entry, select)
        self._entity_category = EntityCategory.CONFIG
        _LOGGER.debug("%r loaded. Options are %s", select, select.states)

    @property
    def current_option(self) -> str:
        """Get the current option."""
        return self._automation_entity.state

    @property
    def options(self) -> list[str]:
        """Get the option list."""
        return self._automation_entity.states

    async def async_select_option(self, option: str) -> None:
        """Change the selected option."""
        await self._automation_entity.async_set_state(option)


class GeckoHeatPump(GeckoSelect):
    """Heat Pump class."""

    @property
    def icon(self) -> str:
        """Get the icon for the heatpump."""
        return "mdi:heat-pump-outline"


class GeckoInGrid(GeckoSelect):
    """InGrid class."""

    @property
    def icon(self) -> str:
        """Get the icon for the heatpump."""
        return "mdi:heat-wave"


class GeckoBainBackrest(GeckoSelect):
    """Bain backrest class."""

    def __init__(
        self,
        spaman: GeckoSpaManager,
        entry: ConfigEntry,
        select: GeckoAutomationFacadeBase,
    ) -> None:
        """Initialize the backrest select."""
        super().__init__(spaman, entry, select)
        self._entity_category = None

    @property
    def icon(self) -> str:
        """Get the icon for the backrest."""
        return "mdi:heat-wave"


class GeckoBainChroma(GeckoSelect):
    """Bain chroma class."""

    def __init__(
        self,
        spaman: GeckoSpaManager,
        entry: ConfigEntry,
        select: GeckoAutomationFacadeBase,
    ) -> None:
        """Initialize the chroma select."""
        super().__init__(spaman, entry, select)
        self._entity_category = None

    @property
    def icon(self) -> str:
        """Get the icon for the chroma."""
        return "mdi:looks"


class GeckoLockMode(GeckoSelect):
    """Lockmode class."""

    @property
    def icon(self) -> str:
        """Get the icon for the lock."""
        if self.current_option == "Unlocked":
            return "mdi:lock-open-variant-outline"
        if self.current_option.startswith("Partial"):
            return "mdi:lock-minus-outline"
        return "mdi:lock-outline"


class GeckoKeypadBacklight(GeckoSelect):
    """Keypad Backlight class."""

    @property
    def icon(self) -> str:
        """Get the icon for the keypad."""
        return "mdi:alarm-panel-outline"


class GeckoWatercare(GeckoSelect):
    """Watercare class."""

    def __init__(
        self,
        spaman: GeckoSpaManager,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the watercare select."""
        super().__init__(spaman, entry, spaman.facade.water_care)

    @property
    def icon(self) -> str:
        """Get the icon for watercare."""
        return "mdi:water-check"


class GeckoInMixSync(GeckoSelect):
    """inMix sync class."""

    def __init__(
        self,
        spaman: GeckoSpaManager,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the inmix select."""
        super().__init__(spaman, entry, spaman.facade.inmix.syncro)
        self._entity_category = None

    @property
    def icon(self) -> str:
        """Get the icon for the sync class."""
        return "mdi:alarm-panel-outline"


class GeckoLightSyncColorSelect(GeckoEntityBase, SelectEntity):
    """Select entity to resynchronize a light's tracked color without toggling it."""

    def __init__(
        self,
        spaman: GeckoSpaManager,
        entry: ConfigEntry,
        light: GeckoAutomationFacadeBase,
        controller: GeckoLightColorController,
    ) -> None:
        """Initialize the light color sync select entity."""
        super().__init__(
            spaman,
            entry,
            f"{light.unique_id}-COLOR-SYNC",
            f"{light.name} sync color",
            light.parent_name,
        )
        self._entity_category = EntityCategory.CONFIG
        self._controller = controller
        self._unsub_color: Callable[[], None] | None = controller.add_listener(
            self._on_color_change
        )

    def _on_color_change(self) -> None:
        """Notify HA when tracked color state changes."""
        if self.hass is not None:
            self.async_schedule_update_ha_state(force_refresh=True)

    async def async_will_remove_from_hass(self) -> None:
        """Clean up controller listener when entity is removed."""
        if self._unsub_color is not None:
            self._unsub_color()
            self._unsub_color = None
        await super().async_will_remove_from_hass()

    @property
    def icon(self) -> str:
        """Return the icon for color position calibration."""
        return "mdi:eyedropper"

    @property
    def current_option(self) -> str:
        """Return the currently tracked color."""
        return self._controller.current_color

    @property
    def options(self) -> list[str]:
        """Return the ordered list of colors in the cycle."""
        return self._controller.colors

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return color cycle tracking and sync attributes."""
        return self._controller.extra_state_attributes

    async def async_select_option(self, option: str) -> None:
        """Set the actual current color position without toggling the spa light."""
        await self._controller.async_sync_color(option)
