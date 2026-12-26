"""GeckoSpaManager class manages the interactions between geckolib and HA."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any, Self

from geckolib import GeckoAsyncSpaMan, GeckoAutomationFacadeBase, GeckoSpaEvent
from homeassistant.helpers.storage import Store

from .const import (
    BUTTON,
    LIGHT_COLOR_STORAGE_KEY_PREFIX,
    LIGHT_COLOR_STORAGE_VERSION,
    PLATFORMS,
    SENSOR,
    SHOW_PING_KEY,
)
from .light_color import GeckoLightColorController, LightColorCycleConfig

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


class GeckoSpaManager(GeckoAsyncSpaMan):
    """HA Gecko Spa Manager."""

    def __init__(
        self,
        client_id: str,
        hass: HomeAssistant | None,
        entry: ConfigEntry | None,
        **kwargs: Any,
    ) -> None:
        """Initialize the Spa Manager."""
        super().__init__(client_id, **kwargs)
        self.hass: HomeAssistant | None = hass
        self.entry: ConfigEntry | None = entry

        self._can_use_facade = False
        self._closing = False

        self.platforms: list[str] = []
        self._event_queue: asyncio.Queue = asyncio.Queue()

        self._light_color_store: Store[dict[str, dict[str, Any]]] | None = (
            Store(
                hass,
                LIGHT_COLOR_STORAGE_VERSION,
                f"{LIGHT_COLOR_STORAGE_KEY_PREFIX}.{entry.entry_id}",
            )
            if hass is not None and entry is not None
            else None
        )
        self._light_color_data: dict[str, dict[str, Any]] = {}
        self._light_color_controllers: dict[str, GeckoLightColorController] = {}
        self._light_color_save_lock = asyncio.Lock()

    async def __aenter__(self) -> Self:
        """Perform async enter."""
        self._closing = False
        await super().__aenter__()
        if self.hass is not None and self.entry is not None:
            await self._async_load_light_color_data()
            self.add_task(
                self._queue_loop(), "Home Assistant Gecko Spa Manager", "HASPAMAN"
            )
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Support async with."""
        self.stop_event_processing()
        try:
            await self.async_detach_light_color_controllers()
        finally:
            await super().__aexit__(*exc_info)

    def stop_event_processing(self) -> None:
        """Stop processing queued HA events during unload/shutdown."""
        self._closing = True
        self._can_use_facade = False
        for controller in self._light_color_controllers.values():
            controller.cancel_active_transition()
        self.cancel_key_tasks("HASPAMAN")

    @property
    def can_use_facade(self) -> bool:
        """Determine if the facade is ready for use."""
        return self._can_use_facade

    async def _queue_loop(self) -> None:
        while not self._closing:
            event = await self._event_queue.get()
            if self._closing:
                break
            # One unhandled exception must not kill event processing for
            # the lifetime of the integration
            try:
                if event == GeckoSpaEvent.CLIENT_FACADE_IS_READY:
                    facade = self.facade
                    if facade is None:
                        _LOGGER.debug(
                            "Facade already torn down before ready event was handled"
                        )
                        continue
                    # Wait for a single update so we have reminders and watercare
                    try:
                        await asyncio.wait_for(facade.wait_for_one_update(), timeout=30)
                    except Exception:  # noqa: BLE001
                        _LOGGER.warning(
                            "Failed to wait for one update during ready event"
                        )
                    if self._closing or self.facade is None:
                        _LOGGER.debug(
                            "Facade torn down while waiting for initial update"
                        )
                        self._can_use_facade = False
                        continue
                    self._can_use_facade = True
                    await self.reload()

                elif event in [
                    GeckoSpaEvent.CLIENT_HAS_RECONNECT_BUTTON,
                    GeckoSpaEvent.CLIENT_HAS_STATUS_SENSOR,
                ]:
                    await self.reload()

                elif event == GeckoSpaEvent.CLIENT_FACADE_TEARDOWN:
                    self._can_use_facade = False
                    await self.async_detach_light_color_controllers()
                    await self.reload()
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.exception("Exception handling queued event %s", event)

    async def handle_event(self, event: GeckoSpaEvent, **_kwargs: Any) -> None:
        """Handle spa manager events."""
        _LOGGER.debug("Event: %s, state %s", event, self.spa_state)
        if self._closing or self.hass is None or self.entry is None:
            return
        # The Geckolib spa manager issues events as they happen, and sometimes
        # this is what you want, but for HA, we want to serialise some of them
        # because otherwise we end up trying to build platforms at the same time
        await self._event_queue.put(event)

    async def unload_platforms(self) -> bool:
        """Unload the platforms that were previously loaded."""
        if self.hass is None or self.entry is None:
            return True
        if self.platforms:
            if self._light_color_controllers:
                await self.async_detach_light_color_controllers()
            _LOGGER.debug("Unload platforms %s", self.platforms)

            unloaded: bool = await self.hass.config_entries.async_unload_platforms(
                self.entry, self.platforms
            )
            if unloaded:
                self.platforms = []
            else:
                _LOGGER.warning("Failed to unload platforms %s", self.platforms)
            return unloaded
        return True

    async def load_platforms(self) -> None:
        """Load the appropriate platforms."""
        if self._closing or self.hass is None or self.entry is None:
            return
        platforms = list(PLATFORMS) if self._can_use_facade else [SENSOR, BUTTON]
        self.platforms = platforms

        _LOGGER.debug("Load platforms %s", platforms)
        await self.hass.config_entries.async_forward_entry_setups(self.entry, platforms)

    def platform_loaded(self, platform: str) -> None:
        """Call when a platform has loaded."""
        if platform not in self.platforms:
            self.platforms.append(platform)

    async def reload(self) -> None:
        """Reload the platforms."""
        if self._closing:
            return
        if await self.unload_platforms():
            await self.load_platforms()

    @property
    def show_ping_sensor(self) -> bool:
        """Show the ping sensor property."""
        if SHOW_PING_KEY not in self.entry.options:
            return False
        return self.entry.options[SHOW_PING_KEY]

    @property
    def light_color_config(self) -> LightColorCycleConfig:
        """Return light color cycling configuration derived from entry options."""
        if self.entry is None:
            return LightColorCycleConfig(enabled=False)
        return LightColorCycleConfig.from_options(self.entry.options)

    async def _async_load_light_color_data(self) -> None:
        """Load persisted light color tracking data from HA storage."""
        if self._light_color_store is None:
            return
        try:
            loaded = await self._light_color_store.async_load()
        except Exception:
            _LOGGER.exception("Failed to load persisted light color state")
            return
        if isinstance(loaded, dict):
            self._light_color_data = {
                str(key): dict(val)
                for key, val in loaded.items()
                if isinstance(val, dict)
            }

    async def _async_save_light_color_state(
        self, light_id: str, state: dict[str, Any]
    ) -> None:
        """Persist updated color tracking state for a light."""
        self._light_color_data[light_id] = dict(state)
        if self._light_color_store is None:
            return
        async with self._light_color_save_lock:
            await self._light_color_store.async_save(dict(self._light_color_data))

    def get_light_color_controller(
        self, light: GeckoAutomationFacadeBase
    ) -> GeckoLightColorController | None:
        """Return (creating or rebinding as needed) the color controller for a light."""
        config = self.light_color_config
        if not config.enabled:
            return None

        light_id = light.unique_id
        controller = self._light_color_controllers.get(light_id)
        if controller is None:
            controller = GeckoLightColorController(
                light_id=light_id,
                config=config,
                on_persist=self._async_save_light_color_state,
            )
            controller.restore_state(self._light_color_data.get(light_id))
            self._light_color_controllers[light_id] = controller
        elif controller.config != config:
            controller.update_config(config)

        controller.attach(light)
        return controller

    async def async_detach_light_color_controllers(self) -> None:
        """Detach all light color controllers and cancel active color cycling."""
        for controller in list(self._light_color_controllers.values()):
            await controller.async_detach()
