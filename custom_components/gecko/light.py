"""Switch platform for Gecko."""

from typing import TYPE_CHECKING, Any, cast

from geckolib import GeckoAutomationFacadeBase, GeckoInMixZone
from homeassistant.components.light import (
    ATTR_EFFECT,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, LIGHT
from .entity import GeckoEntity
from .spa_manager import GeckoSpaManager

if TYPE_CHECKING:
    from collections.abc import Callable


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up sensor platform."""
    spaman: GeckoSpaManager = hass.data[DOMAIN][entry.entry_id]
    if spaman.can_use_facade and spaman.facade is not None:
        async_add_entities(
            [GeckoLight(spaman, entry, light) for light in spaman.facade.lights]
        )
        if spaman.facade.inmix.is_available:
            async_add_entities(
                [GeckoZone(spaman, entry, zone) for zone in spaman.facade.inmix.zones]
            )
    spaman.platform_loaded(LIGHT)


class GeckoLight(GeckoEntity, LightEntity):
    """Gecko light class."""

    def __init__(
        self,
        spaman: GeckoSpaManager,
        entry: ConfigEntry,
        light: GeckoAutomationFacadeBase,
    ) -> None:
        """Initialize the light."""
        super().__init__(spaman, entry, light)
        self._attr_color_mode = ColorMode.ONOFF
        self._attr_supported_color_modes = {ColorMode.ONOFF}
        self._color_controller = spaman.get_light_color_controller(light)
        self._unsub_color: Callable[[], None] | None = None
        if self._color_controller is not None:
            self._attr_supported_features = LightEntityFeature.EFFECT
            self._unsub_color = self._color_controller.add_listener(
                self._on_color_change
            )

    def _on_color_change(self) -> None:
        """Notify HA when tracked color state changes."""
        if self.hass is not None:
            self.async_schedule_update_ha_state(force_refresh=True)

    async def async_will_remove_from_hass(self) -> None:
        """Clean up color controller listener and geckolib observers."""
        if self._unsub_color is not None:
            self._unsub_color()
            self._unsub_color = None
        await super().async_will_remove_from_hass()

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on the light, cycling to the requested color effect if provided."""
        if self._color_controller is not None:
            effect = kwargs.get(ATTR_EFFECT)
            if effect is not None:
                await self._color_controller.async_select_color(str(effect))
                return
            await self._color_controller.async_turn_on()
            return
        await self._automation_entity.async_turn_on()

    async def async_turn_off(self, **_kwargs: Any) -> None:
        """Turn off the light, cancelling any active color cycle."""
        if self._color_controller is not None:
            await self._color_controller.async_turn_off()
            return
        await self._automation_entity.async_turn_off()

    @property
    def icon(self) -> str:
        """Return the icon of this light."""
        return "mdi:lightbulb"

    @property
    def is_on(self) -> bool:
        """Return true if the light is on (kept steady during color cycling)."""
        if (
            self._color_controller is not None
            and self._color_controller.is_cycling
            and not self._color_controller.is_cancelling_to_off
        ):
            return True
        return self._automation_entity.is_on

    @property
    def effect_list(self) -> list[str] | None:
        """Return available click-cycle colors as HA light effects."""
        if self._color_controller is not None:
            return self._color_controller.colors
        return None

    @property
    def effect(self) -> str | None:
        """Return the currently tracked color while the light is on."""
        if self._color_controller is not None and self.is_on:
            return self._color_controller.current_color
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return color cycle tracking and sync attributes."""
        if self._color_controller is not None:
            return self._color_controller.extra_state_attributes
        return None


class GeckoZone(GeckoEntity, LightEntity):
    """Gecko zone class."""

    def __init__(
        self,
        spaman: GeckoSpaManager,
        entry: ConfigEntry,
        zone: GeckoAutomationFacadeBase,
    ) -> None:
        """Initialize the zone."""
        super().__init__(spaman, entry, zone)
        self._attr_color_mode = ColorMode.RGB
        self._attr_supported_color_modes = {ColorMode.RGB}

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on the switch."""
        await self._zone.async_turn_on(**kwargs)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the switch."""
        await self._zone.async_turn_off(**kwargs)

    @property
    def icon(self) -> str:
        """Return the icon of this light."""
        return "mdi:lightbulb"

    @property
    def is_on(self) -> bool:
        """Return true if the light is on."""
        return self._zone.is_on

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        """Get the rgb colour."""
        return self._zone.rgb_color

    @property
    def brightness(self) -> int | None:
        """Get the brightness."""
        return self._zone.brightness

    @property
    def _zone(self) -> GeckoInMixZone:
        return cast("GeckoInMixZone", self._automation_entity)
