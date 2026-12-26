"""Integration tests for Gecko HA platforms, options flow, and translations."""
# ruff: noqa: SLF001

from __future__ import annotations

import asyncio
import importlib
import json
import pathlib
import sys
import types
import unittest
from enum import Enum, IntFlag, StrEnum
from typing import Any
from unittest.mock import patch

from tests.test_light_color import SimulatedSpaLight, _wait_idle

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_TRANSLATIONS_DIR = _REPO_ROOT / "custom_components" / "gecko" / "translations"


def _build_stub_modules() -> dict[str, types.ModuleType]:  # noqa: C901, PLR0915
    """Create lightweight in-memory stubs for geckolib, voluptuous, and HA."""
    mods: dict[str, types.ModuleType] = {}

    def _make_mod(name: str) -> types.ModuleType:
        mod = types.ModuleType(name)
        mods[name] = mod
        return mod

    # --- voluptuous ---
    vol = _make_mod("voluptuous")

    class _Marker:
        def __init__(
            self, key: str, default: Any = None, description: Any = None
        ) -> None:
            self.schema = key
            self.default = default
            self.description = description

        def __hash__(self) -> int:
            return hash(self.schema)

        def __eq__(self, other: object) -> bool:
            return isinstance(other, _Marker) and self.schema == other.schema

    class _Schema:
        def __init__(self, schema: dict[Any, Any]) -> None:
            self.schema = schema

    vol.Optional = _Marker
    vol.Required = _Marker
    vol.Schema = _Schema
    vol.In = lambda choices: choices
    vol.All = lambda *validators: validators
    vol.Coerce = lambda typ: typ
    vol.Range = lambda **kw: kw

    # --- geckolib ---
    geckolib = _make_mod("geckolib")
    geckolib_auto = _make_mod("geckolib.automation")
    geckolib_btn = _make_mod("geckolib.automation.button")

    class Observable:
        def __init__(self) -> None:
            self._observers: list[Any] = []

        @property
        def has_observers(self) -> bool:
            return bool(self._observers)

        def watch(self, observer: Any) -> None:
            self._observers.append(observer)

        def unwatch(self, observer: Any) -> None:
            self._observers.remove(observer)

    class GeckoAutomationBase(Observable):
        def __init__(
            self, unique_id: str, name: str, parent_name: str = "MySpa"
        ) -> None:
            super().__init__()
            self.unique_id = unique_id
            self.name = name
            self.parent_name = parent_name

    class GeckoAutomationFacadeBase(GeckoAutomationBase):
        pass

    class GeckoInMixZone(GeckoAutomationFacadeBase):
        pass

    class GeckoButton(GeckoAutomationFacadeBase):
        async def async_press(self) -> None:
            pass

    class GeckoSpaEvent(Enum):
        CLIENT_FACADE_IS_READY = 1
        CLIENT_HAS_RECONNECT_BUTTON = 2
        CLIENT_HAS_STATUS_SENSOR = 3
        CLIENT_FACADE_TEARDOWN = 4

    class GeckoAsyncSpaMan:
        def __init__(self, client_id: str, **_kwargs: Any) -> None:
            self.client_id = client_id
            self.unique_id = "spa-uid-1"
            self.spa_name = "Bullfrog A7"
            self.spa_state = "CONNECTED"
            self.facade: Any = None
            self.reconnect_button: Any = None
            self.resync_button: Any = None
            self.spa_descriptors: list[Any] = []
            self._tasks: dict[str, list[asyncio.Task[Any]]] = {}

        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            self.cancel_key_tasks("HASPAMAN")

        def add_task(self, coro: Any, _name: str, key: str) -> None:
            task = asyncio.create_task(coro)
            self._tasks.setdefault(key, []).append(task)

        def cancel_key_tasks(self, key: str) -> None:
            for task in self._tasks.pop(key, []):
                task.cancel()

        async def async_reset(self) -> None:
            self.facade = None

    geckolib.VERSION = "1.0.17"
    geckolib.Observable = Observable
    geckolib.GeckoAutomationBase = GeckoAutomationBase
    geckolib.GeckoAutomationFacadeBase = GeckoAutomationFacadeBase
    geckolib.GeckoInMixZone = GeckoInMixZone
    geckolib.GeckoSpaEvent = GeckoSpaEvent
    geckolib.GeckoAsyncSpaMan = GeckoAsyncSpaMan
    geckolib_btn.GeckoButton = GeckoButton
    geckolib_auto.button = geckolib_btn
    geckolib.automation = geckolib_auto

    # --- homeassistant ---
    ha = _make_mod("homeassistant")
    ha_const = _make_mod("homeassistant.const")
    ha_core = _make_mod("homeassistant.core")
    ha_cfg = _make_mod("homeassistant.config_entries")
    ha_helpers = _make_mod("homeassistant.helpers")
    ha_dev = _make_mod("homeassistant.helpers.device_registry")
    ha_ent = _make_mod("homeassistant.helpers.entity")
    ha_plat = _make_mod("homeassistant.helpers.entity_platform")
    ha_store = _make_mod("homeassistant.helpers.storage")
    ha_comp = _make_mod("homeassistant.components")
    ha_light = _make_mod("homeassistant.components.light")
    ha_light_const = _make_mod("homeassistant.components.light.const")
    ha_select = _make_mod("homeassistant.components.select")
    ha_button = _make_mod("homeassistant.components.button")
    ha_binsens = _make_mod("homeassistant.components.binary_sensor")

    class EntityCategory(StrEnum):
        CONFIG = "config"
        DIAGNOSTIC = "diagnostic"

    ha_const.EntityCategory = EntityCategory

    class HomeAssistant:
        def __init__(self) -> None:
            self.data: dict[str, Any] = {}
            self.config_entries = types.SimpleNamespace(
                async_unload_platforms=self._unload_platforms,
                async_forward_entry_setups=self._forward_setups,
            )

        async def _unload_platforms(self, _entry: Any, _platforms: list[str]) -> bool:
            return True

        async def _forward_setups(self, _entry: Any, _platforms: list[str]) -> None:
            return None

    ha_core.HomeAssistant = HomeAssistant
    ha_core.callback = lambda fn: fn

    class ConfigEntry:
        def __init__(
            self,
            entry_id: str = "entry-1",
            data: dict[str, Any] | None = None,
            options: dict[str, Any] | None = None,
        ) -> None:
            self.entry_id = entry_id
            self.data = data or {"spaname": "Bullfrog A7"}
            self.options = options or {}

    class ConfigFlow:
        def __init_subclass__(cls, **_kwargs: Any) -> None:
            pass

        def async_show_form(self, **kwargs: Any) -> dict[str, Any]:
            return {"type": "form", **kwargs}

        def async_create_entry(self, **kwargs: Any) -> dict[str, Any]:
            return {"type": "create_entry", **kwargs}

        def async_abort(self, **kwargs: Any) -> dict[str, Any]:
            return {"type": "abort", **kwargs}

    class OptionsFlow:
        config_entry: ConfigEntry

        def async_show_form(self, **kwargs: Any) -> dict[str, Any]:
            return {"type": "form", **kwargs}

        def async_create_entry(self, **kwargs: Any) -> dict[str, Any]:
            return {"type": "create_entry", **kwargs}

    ha_cfg.ConfigEntry = ConfigEntry
    ha_cfg.ConfigFlow = ConfigFlow
    ha_cfg.OptionsFlow = OptionsFlow
    ha_cfg.ConfigFlowResult = dict[str, Any]

    class DeviceInfo(dict):
        pass

    ha_dev.DeviceInfo = DeviceInfo

    class Entity:
        hass: Any = None
        _attr_supported_features: Any = 0

        def __init__(self) -> None:
            self.update_calls = 0
            self._on_remove_callbacks: list[Any] = []

        @property
        def supported_features(self) -> Any:
            return self._attr_supported_features

        def async_schedule_update_ha_state(
            self, *, force_refresh: bool = False
        ) -> None:
            self.update_calls = getattr(self, "update_calls", 0) + 1
            _ = force_refresh

        async def async_added_to_hass(self) -> None:
            pass

        def async_on_remove(self, func: Any) -> None:
            callbacks = getattr(self, "_on_remove_callbacks", None)
            if callbacks is None:
                callbacks = []
                self._on_remove_callbacks = callbacks
            callbacks.append(func)

        async def async_will_remove_from_hass(self) -> None:
            for callback in getattr(self, "_on_remove_callbacks", []):
                callback()
            if hasattr(self, "_on_remove_callbacks"):
                self._on_remove_callbacks.clear()

    ha_ent.Entity = Entity
    ha_plat.AddEntitiesCallback = Any

    # Shared in-memory store backing dictionary keyed by storage key
    store_backing: dict[str, Any] = {}

    class Store:
        backing = store_backing

        def __init__(self, _hass: Any, _version: int, key: str) -> None:
            self.key = key

        async def async_load(self) -> Any:
            return self.backing.get(self.key)

        async def async_save(self, data: Any) -> None:
            self.backing[self.key] = data

    ha_store.Store = Store

    class ColorMode(StrEnum):
        ONOFF = "onoff"
        RGB = "rgb"

    class LightEntityFeature(IntFlag):
        EFFECT = 4

    class LightEntity(Entity):
        @property
        def color_mode(self) -> Any:
            return getattr(self, "_attr_color_mode", None)

        @property
        def supported_color_modes(self) -> Any:
            return getattr(self, "_attr_supported_color_modes", set())

    class SelectEntity(Entity):
        pass

    class ButtonEntity(Entity):
        pass

    class BinarySensorDeviceClass(StrEnum):
        PROBLEM = "problem"

    class BinarySensorEntity(Entity):
        @property
        def device_class(self) -> Any:
            return getattr(self, "_attr_device_class", None)

    ha_light.ATTR_EFFECT = "effect"
    ha_light.ColorMode = ColorMode
    ha_light.LightEntity = LightEntity
    ha_light.LightEntityFeature = LightEntityFeature
    ha_light_const.ColorMode = ColorMode
    ha_light_const.LightEntityFeature = LightEntityFeature
    ha_select.SelectEntity = SelectEntity
    ha_button.ButtonEntity = ButtonEntity
    ha_binsens.BinarySensorDeviceClass = BinarySensorDeviceClass
    ha_binsens.BinarySensorEntity = BinarySensorEntity

    ha.config_entries = ha_cfg
    ha.const = ha_const
    ha.core = ha_core
    ha.helpers = ha_helpers
    ha_helpers.device_registry = ha_dev
    ha_helpers.entity = ha_ent
    ha_helpers.entity_platform = ha_plat
    ha_helpers.storage = ha_store
    ha.components = ha_comp
    ha_comp.light = ha_light
    ha_comp.select = ha_select
    ha_comp.button = ha_button
    ha_comp.binary_sensor = ha_binsens

    return mods


class _FakeGeckoLight(SimulatedSpaLight):
    """SimulatedSpaLight extended with geckolib GeckoAutomationFacadeBase metadata."""

    def __init__(
        self,
        unique_id: str,
        name: str,
        colors: tuple[str, ...],
        *,
        initial_on: bool = True,
        initial_color_index: int = 0,
    ) -> None:
        super().__init__(
            colors,
            initial_on=initial_on,
            initial_color_index=initial_color_index,
            ack_delay=0.005,
            hw_min_off=0.01,
            hw_cycle_window=1.0,
        )
        self.unique_id = unique_id
        self.name = name
        self.parent_name = "Bullfrog A7"


def _make_fake_facade(lights: list[_FakeGeckoLight]) -> Any:
    unavailable = types.SimpleNamespace(is_available=False)
    return types.SimpleNamespace(
        name="Bullfrog A7",
        lights=lights,
        inmix=types.SimpleNamespace(is_available=False, zones=[], syncro=unavailable),
        heatpump=unavailable,
        ingrid=unavailable,
        lockmode=unavailable,
        keypad=types.SimpleNamespace(backlight=unavailable, buttons=[]),
        water_care=unavailable,
        bainultra=unavailable,
        binary_sensors=[],
        spa_in_use_sensor=types.SimpleNamespace(
            unique_id="spa-in-use",
            name="Spa In Use",
            parent_name="Bullfrog A7",
            is_on=False,
        ),
    )


class TestTranslations(unittest.TestCase):
    """Validate translation JSON syntax and Hassfest key consistency."""

    def test_en_and_fr_translations_schema_and_parity(self) -> None:
        """en.json and fr.json have matching options, descriptions, and errors."""
        en = json.loads((_TRANSLATIONS_DIR / "en.json").read_text(encoding="utf-8"))
        fr = json.loads((_TRANSLATIONS_DIR / "fr.json").read_text(encoding="utf-8"))

        expected_option_keys = {
            "show_ping",
            "min_target_temp",
            "max_target_temp",
            "light_color_cycle_enabled",
            "light_color_sequence",
            "light_step_off_delay",
            "light_step_on_delay",
            "light_command_timeout",
            "light_cycle_window",
            "light_max_retries",
            "light_reset_enabled",
            "light_reset_color",
            "light_reset_off_delay",
        }
        expected_error_keys = {
            "min_above_max",
            "min_two_colors",
            "duplicate_colors",
            "off_delay_exceeds_window",
            "unknown_reset_color",
            "reset_delay_within_window",
        }

        for lang_name, data in (("en", en), ("fr", fr)):
            step_user = data["options"]["step"]["user"]
            option_data = step_user["data"]
            option_desc = step_user["data_description"]
            option_errors = data["options"]["error"]

            assert set(option_data.keys()) == expected_option_keys, lang_name
            # Hassfest rule: every data_description key must exist in data
            assert set(option_desc.keys()).issubset(set(option_data.keys())), lang_name
            assert set(option_errors.keys()) == expected_error_keys, lang_name
            assert all(
                isinstance(val, str) and val.strip()
                for val in (
                    *option_data.values(),
                    *option_desc.values(),
                    *option_errors.values(),
                )
            ), lang_name

        assert (
            en["options"]["step"]["user"]["data_description"].keys()
            == fr["options"]["step"]["user"]["data_description"].keys()
        )


class TestHAPlatformsAndOptionsFlow(unittest.IsolatedAsyncioTestCase):
    """Test real Gecko HA platform classes with in-memory HA/geckolib stubs."""

    def setUp(self) -> None:
        """Patch sys.modules with HA/geckolib stubs and clear cached gecko modules."""
        self._stubs = _build_stub_modules()
        self._saved_gecko = {
            k: v
            for k, v in sys.modules.items()
            if k == "custom_components" or k.startswith("custom_components.gecko")
        }
        for key in list(self._saved_gecko):
            sys.modules.pop(key, None)
        self._patcher = patch.dict(sys.modules, self._stubs)
        self._patcher.start()

    def tearDown(self) -> None:
        """Restore sys.modules cleanly."""
        self._patcher.stop()
        for key in list(sys.modules):
            if key == "custom_components" or key.startswith("custom_components.gecko"):
                sys.modules.pop(key, None)
        sys.modules.update(self._saved_gecko)

    async def test_platforms_share_controller_and_coordinate_end_to_end(  # noqa: PLR0915
        self,
    ) -> None:
        """Light, sync select, next button, and problem sensor share one controller."""
        const_mod = importlib.import_module("custom_components.gecko.const")
        spaman_mod = importlib.import_module("custom_components.gecko.spa_manager")
        light_mod = importlib.import_module("custom_components.gecko.light")
        select_mod = importlib.import_module("custom_components.gecko.select")
        button_mod = importlib.import_module("custom_components.gecko.button")
        binsens_mod = importlib.import_module("custom_components.gecko.binary_sensor")
        lc_mod = importlib.import_module("custom_components.gecko.light_color")

        ha_core = sys.modules["homeassistant.core"]
        ha_cfg = sys.modules["homeassistant.config_entries"]
        ha_light = sys.modules["homeassistant.components.light"]
        ha_const = sys.modules["homeassistant.const"]
        ha_binsens = sys.modules["homeassistant.components.binary_sensor"]
        ha_store = sys.modules["homeassistant.helpers.storage"]

        # Pre-seed persisted storage so restart restoration is exercised too
        store_key = f"{const_mod.LIGHT_COLOR_STORAGE_KEY_PREFIX}.entry-1"
        ha_store.Store.backing[store_key] = {
            "spa-LI": {
                "current_color": "Blue",
                "current_index": 1,
                "sync_uncertain": False,
                "sync_reason": None,
            }
        }

        hass = ha_core.HomeAssistant()
        entry = ha_cfg.ConfigEntry(
            entry_id="entry-1",
            options={
                lc_mod.OPT_LIGHT_COLOR_CYCLE_ENABLED: True,
                lc_mod.OPT_LIGHT_COLOR_SEQUENCE: "White, Blue, Cyan, Green",
                lc_mod.OPT_LIGHT_STEP_OFF_DELAY: 0.2,
                lc_mod.OPT_LIGHT_STEP_ON_DELAY: 0.2,
                lc_mod.OPT_LIGHT_COMMAND_TIMEOUT: 1.0,
                lc_mod.OPT_LIGHT_CYCLE_WINDOW: 1.0,
                lc_mod.OPT_LIGHT_MAX_RETRIES: 1,
            },
        )
        spaman = spaman_mod.GeckoSpaManager("cid", hass, entry)
        await spaman.__aenter__()
        hass.data.setdefault(const_mod.DOMAIN, {})[entry.entry_id] = spaman

        colors = ("White", "Blue", "Cyan", "Green")
        fake_light = _FakeGeckoLight(
            "spa-LI", "Lights", colors, initial_on=True, initial_color_index=1
        )
        spaman.facade = _make_fake_facade([fake_light])
        spaman._can_use_facade = True

        added_lights: list[Any] = []
        added_selects: list[Any] = []
        added_buttons: list[Any] = []
        added_binsens: list[Any] = []

        # Set up all four platforms concurrently, mirroring HA forward setup
        await asyncio.gather(
            light_mod.async_setup_entry(hass, entry, added_lights.extend),
            select_mod.async_setup_entry(hass, entry, added_selects.extend),
            button_mod.async_setup_entry(hass, entry, added_buttons.extend),
            binsens_mod.async_setup_entry(hass, entry, added_binsens.extend),
        )

        light_ent = added_lights[0]
        sync_select = next(
            s
            for s in added_selects
            if isinstance(s, select_mod.GeckoLightSyncColorSelect)
        )
        next_btn = next(
            b
            for b in added_buttons
            if isinstance(b, button_mod.GeckoLightNextColorButton)
        )
        problem_sensor = next(
            b
            for b in added_binsens
            if isinstance(b, binsens_mod.GeckoLightSyncProblemBinarySensor)
        )

        # Attach hass and run HA lifecycle hook so state update notifications fire
        for ent in (light_ent, sync_select, next_btn, problem_sensor):
            ent.hass = hass
            await ent.async_added_to_hass()

        # Verify shared single controller and restored color ("Blue")
        assert light_ent._color_controller is sync_select._controller
        assert light_ent._color_controller is next_btn._controller
        assert light_ent._color_controller is problem_sensor._controller
        assert light_ent.supported_features == ha_light.LightEntityFeature.EFFECT
        assert light_ent.color_mode == ha_light.ColorMode.ONOFF
        assert light_ent.effect_list == list(colors)
        assert light_ent.effect == "Blue"
        assert sync_select.current_option == "Blue"
        assert sync_select.entity_category == ha_const.EntityCategory.CONFIG
        assert problem_sensor.entity_category == ha_const.EntityCategory.DIAGNOSTIC
        assert problem_sensor.device_class == ha_binsens.BinarySensorDeviceClass.PROBLEM
        assert problem_sensor.is_on is False

        # Direct color selection via LightEntity.async_turn_on(effect="Green").
        # Entity stays ON during internal OFF pulses and exposes cycle_progress.
        saw_steady_on_during_off_pulse = False
        await light_ent.async_turn_on(effect="Green")
        assert light_ent.is_on is True
        assert light_ent.extra_state_attributes["cycle_progress"] == "→ Green…"
        while light_ent._color_controller.is_cycling:
            if not fake_light.is_on:
                assert light_ent.is_on is True
                assert light_ent.effect is not None
                assert light_ent.extra_state_attributes["cycle_progress"] == "→ Green…"
                saw_steady_on_during_off_pulse = True
            await asyncio.sleep(0.01)
        await _wait_idle(light_ent._color_controller)
        assert saw_steady_on_during_off_pulse is True
        assert light_ent.effect == "Green"
        assert "cycle_progress" not in light_ent.extra_state_attributes
        assert sync_select.current_option == "Green"
        assert fake_light.physical_color == "Green"
        assert light_ent.update_calls > 0
        assert sync_select.update_calls > 0

        # Next color button advances Green -> White (wrap-around)
        await next_btn.async_press()
        await _wait_idle(light_ent._color_controller)
        assert light_ent.effect == "White"
        assert fake_light.physical_color == "White"

        # Turning off hides light.effect while keeping tracked_color in attributes
        await light_ent.async_turn_off()
        await fake_light.flush()
        assert light_ent.is_on is False
        assert light_ent.effect is None
        assert light_ent.extra_state_attributes["tracked_color"] == "White"

        # Simulate command failure -> problem sensor turns ON
        fake_light.drop_on_attempts = {
            fake_light.turn_on_calls + 1,
            fake_light.turn_on_calls + 2,
        }
        await light_ent.async_turn_on(effect="Cyan")
        await _wait_idle(light_ent._color_controller)
        assert problem_sensor.is_on is True
        assert light_ent.extra_state_attributes["color_sync_status"] == "uncertain"

        # Recalibrate via Sync Color select -> clears problem sensor without toggling
        calls_before = (fake_light.turn_on_calls, fake_light.turn_off_calls)
        await sync_select.async_select_option("Cyan")
        assert (fake_light.turn_on_calls, fake_light.turn_off_calls) == calls_before
        assert sync_select.current_option == "Cyan"
        assert problem_sensor.is_on is False

        # Verify persisted storage was updated
        saved = ha_store.Store.backing[
            f"{const_mod.LIGHT_COLOR_STORAGE_KEY_PREFIX}.entry-1"
        ]["spa-LI"]
        assert saved["current_color"] == "Cyan"
        assert saved["sync_uncertain"] is False

        # Cancelling mid-cycle drops is_on and clears cycle_progress
        await light_ent.async_turn_on(effect="Green")
        assert light_ent.is_on is True
        assert light_ent.extra_state_attributes["cycle_progress"] == "→ Green…"
        await light_ent.async_turn_off()
        await _wait_idle(light_ent._color_controller)
        await fake_light.flush()
        assert light_ent.is_on is False
        assert "cycle_progress" not in light_ent.extra_state_attributes

        # Entity removal unsubscribes all listeners cleanly
        controller = light_ent._color_controller
        for ent in (light_ent, sync_select, next_btn, problem_sensor):
            await ent.async_will_remove_from_hass()
        assert len(controller._listeners) == 0

        # Teardown detaches controller and unwatches light
        await spaman.__aexit__(None, None, None)
        assert len(fake_light.observers) == 0

    async def test_disabled_option_leaves_light_entity_vanilla(self) -> None:
        """Disabling light_color_cycle_enabled creates no extra entities or effects."""
        const_mod = importlib.import_module("custom_components.gecko.const")
        spaman_mod = importlib.import_module("custom_components.gecko.spa_manager")
        light_mod = importlib.import_module("custom_components.gecko.light")
        select_mod = importlib.import_module("custom_components.gecko.select")
        button_mod = importlib.import_module("custom_components.gecko.button")
        binsens_mod = importlib.import_module("custom_components.gecko.binary_sensor")
        lc_mod = importlib.import_module("custom_components.gecko.light_color")

        ha_core = sys.modules["homeassistant.core"]
        ha_cfg = sys.modules["homeassistant.config_entries"]

        hass = ha_core.HomeAssistant()
        entry = ha_cfg.ConfigEntry(
            entry_id="entry-disabled",
            options={lc_mod.OPT_LIGHT_COLOR_CYCLE_ENABLED: False},
        )
        spaman = spaman_mod.GeckoSpaManager("cid", hass, entry)
        await spaman.__aenter__()
        hass.data.setdefault(const_mod.DOMAIN, {})[entry.entry_id] = spaman

        fake_light = _FakeGeckoLight("spa-LI", "Lights", ("White", "Blue"))
        spaman.facade = _make_fake_facade([fake_light])
        spaman._can_use_facade = True

        lights: list[Any] = []
        selects: list[Any] = []
        buttons: list[Any] = []
        binsens: list[Any] = []

        await light_mod.async_setup_entry(hass, entry, lights.extend)
        await select_mod.async_setup_entry(hass, entry, selects.extend)
        await button_mod.async_setup_entry(hass, entry, buttons.extend)
        await binsens_mod.async_setup_entry(hass, entry, binsens.extend)

        assert len(lights) == 1
        assert lights[0].effect_list is None
        assert lights[0].effect is None
        assert lights[0].extra_state_attributes is None
        assert not any(
            isinstance(s, select_mod.GeckoLightSyncColorSelect) for s in selects
        )
        assert not any(
            isinstance(b, button_mod.GeckoLightNextColorButton) for b in buttons
        )
        assert not any(
            isinstance(b, binsens_mod.GeckoLightSyncProblemBinarySensor)
            for b in binsens
        )
        await spaman.__aexit__(None, None, None)

    async def test_options_flow_validation_and_persistence(self) -> None:
        """Options flow validates color list, duplicates, and timing constraints."""
        cfg_mod = importlib.import_module("custom_components.gecko.config_flow")
        lc_mod = importlib.import_module("custom_components.gecko.light_color")
        ha_cfg = sys.modules["homeassistant.config_entries"]

        entry = ha_cfg.ConfigEntry(entry_id="entry-opt", options={})
        flow = cfg_mod.GeckoOptionsFlowHandler(entry)
        flow.config_entry = entry

        # Initial render shows form with no errors
        form = await flow.async_step_init()
        assert form["type"] == "form"
        assert form["errors"] == {}

        # Invalid: only 1 color
        res_too_few = await flow.async_step_user(
            {
                "show_ping": False,
                lc_mod.OPT_LIGHT_COLOR_CYCLE_ENABLED: True,
                lc_mod.OPT_LIGHT_COLOR_SEQUENCE: "OnlyWhite",
                lc_mod.OPT_LIGHT_STEP_OFF_DELAY: 1.0,
                lc_mod.OPT_LIGHT_STEP_ON_DELAY: 1.0,
                lc_mod.OPT_LIGHT_COMMAND_TIMEOUT: 3.0,
                lc_mod.OPT_LIGHT_CYCLE_WINDOW: 4.0,
                lc_mod.OPT_LIGHT_MAX_RETRIES: 2,
            }
        )
        assert res_too_few["type"] == "form"
        assert (
            res_too_few["errors"][lc_mod.OPT_LIGHT_COLOR_SEQUENCE] == "min_two_colors"
        )

        # Invalid: duplicate colors and off_delay >= cycle_window
        res_dups = await flow.async_step_user(
            {
                "show_ping": False,
                lc_mod.OPT_LIGHT_COLOR_CYCLE_ENABLED: True,
                lc_mod.OPT_LIGHT_COLOR_SEQUENCE: "Blue, Red, blue",
                lc_mod.OPT_LIGHT_STEP_OFF_DELAY: 4.0,
                lc_mod.OPT_LIGHT_STEP_ON_DELAY: 1.0,
                lc_mod.OPT_LIGHT_COMMAND_TIMEOUT: 3.0,
                lc_mod.OPT_LIGHT_CYCLE_WINDOW: 4.0,
                lc_mod.OPT_LIGHT_MAX_RETRIES: 2,
            }
        )
        assert res_dups["type"] == "form"
        assert res_dups["errors"][lc_mod.OPT_LIGHT_COLOR_SEQUENCE] == "duplicate_colors"
        assert (
            res_dups["errors"][lc_mod.OPT_LIGHT_STEP_OFF_DELAY]
            == "off_delay_exceeds_window"
        )

        # Valid submission normalizes sequence formatting
        res_ok = await flow.async_step_user(
            {
                "show_ping": True,
                lc_mod.OPT_LIGHT_COLOR_CYCLE_ENABLED: True,
                lc_mod.OPT_LIGHT_COLOR_SEQUENCE: " White , Blue ,\n Red ",
                lc_mod.OPT_LIGHT_STEP_OFF_DELAY: 1.2,
                lc_mod.OPT_LIGHT_STEP_ON_DELAY: 0.8,
                lc_mod.OPT_LIGHT_COMMAND_TIMEOUT: 3.5,
                lc_mod.OPT_LIGHT_CYCLE_WINDOW: 4.5,
                lc_mod.OPT_LIGHT_MAX_RETRIES: 3,
                lc_mod.OPT_LIGHT_RESET_ENABLED: True,
                lc_mod.OPT_LIGHT_RESET_COLOR: "Blue",
                lc_mod.OPT_LIGHT_RESET_OFF_DELAY: 6.0,
            }
        )
        assert res_ok["type"] == "create_entry"
        assert res_ok["data"][lc_mod.OPT_LIGHT_COLOR_SEQUENCE] == "White, Blue, Red"
        assert res_ok["data"]["show_ping"] is True

        # Invalid hardware reset options (unknown color + delay <= cycle_window)
        res_bad_reset = await flow.async_step_user(
            {
                "show_ping": False,
                lc_mod.OPT_LIGHT_COLOR_CYCLE_ENABLED: True,
                lc_mod.OPT_LIGHT_COLOR_SEQUENCE: "White, Blue, Red",
                lc_mod.OPT_LIGHT_STEP_OFF_DELAY: 1.0,
                lc_mod.OPT_LIGHT_STEP_ON_DELAY: 1.0,
                lc_mod.OPT_LIGHT_COMMAND_TIMEOUT: 1.5,
                lc_mod.OPT_LIGHT_CYCLE_WINDOW: 3.0,
                lc_mod.OPT_LIGHT_MAX_RETRIES: 2,
                lc_mod.OPT_LIGHT_RESET_ENABLED: True,
                lc_mod.OPT_LIGHT_RESET_COLOR: "MissingMode",
                lc_mod.OPT_LIGHT_RESET_OFF_DELAY: 2.5,
            }
        )
        assert res_bad_reset["type"] == "form"
        assert (
            res_bad_reset["errors"][lc_mod.OPT_LIGHT_RESET_COLOR]
            == "unknown_reset_color"
        )
        assert (
            res_bad_reset["errors"][lc_mod.OPT_LIGHT_RESET_OFF_DELAY]
            == "reset_delay_within_window"
        )

        # Disabling with empty sequence preserves previous valid sequence on reopen
        res_disabled = await flow.async_step_user(
            {
                "show_ping": False,
                lc_mod.OPT_LIGHT_COLOR_CYCLE_ENABLED: False,
                lc_mod.OPT_LIGHT_COLOR_SEQUENCE: "",
                lc_mod.OPT_LIGHT_STEP_OFF_DELAY: 1.0,
                lc_mod.OPT_LIGHT_STEP_ON_DELAY: 1.0,
                lc_mod.OPT_LIGHT_COMMAND_TIMEOUT: 2.0,
                lc_mod.OPT_LIGHT_CYCLE_WINDOW: 4.0,
                lc_mod.OPT_LIGHT_MAX_RETRIES: 2,
            }
        )
        assert res_disabled["type"] == "create_entry"
        assert res_disabled["data"][lc_mod.OPT_LIGHT_COLOR_CYCLE_ENABLED] is False
        assert res_disabled["data"][lc_mod.OPT_LIGHT_COLOR_SEQUENCE] == (
            "White, Blue, Red"
        )

        # Disabling on fresh entry with empty sequence falls back to defaults on reopen
        fresh_entry = ha_cfg.ConfigEntry(entry_id="entry-fresh", options={})
        fresh_flow = cfg_mod.GeckoOptionsFlowHandler(fresh_entry)
        fresh_flow.config_entry = fresh_entry
        res_fresh_disabled = await fresh_flow.async_step_user(
            {
                "show_ping": False,
                lc_mod.OPT_LIGHT_COLOR_CYCLE_ENABLED: False,
                lc_mod.OPT_LIGHT_COLOR_SEQUENCE: "",
                lc_mod.OPT_LIGHT_STEP_OFF_DELAY: 1.0,
                lc_mod.OPT_LIGHT_STEP_ON_DELAY: 1.0,
                lc_mod.OPT_LIGHT_COMMAND_TIMEOUT: 2.0,
                lc_mod.OPT_LIGHT_CYCLE_WINDOW: 4.0,
                lc_mod.OPT_LIGHT_MAX_RETRIES: 2,
            }
        )
        assert res_fresh_disabled["type"] == "create_entry"
        assert lc_mod.OPT_LIGHT_COLOR_SEQUENCE not in res_fresh_disabled["data"]

        # Reopening with blank or corrupted sequence still renders valid defaults
        corrupted_entry = ha_cfg.ConfigEntry(
            entry_id="entry-corrupt",
            options={lc_mod.OPT_LIGHT_COLOR_SEQUENCE: 999},
        )
        corrupted_flow = cfg_mod.GeckoOptionsFlowHandler(corrupted_entry)
        corrupted_flow.config_entry = corrupted_entry
        corrupted_form = await corrupted_flow.async_step_init()
        seq_marker = next(
            k
            for k in corrupted_form["data_schema"].schema
            if k.schema == lc_mod.OPT_LIGHT_COLOR_SEQUENCE
        )
        assert seq_marker.default == lc_mod.format_color_sequence(
            lc_mod.DEFAULT_LIGHT_COLOR_SEQUENCE
        )

    async def test_options_flow_temp_limits_coexist_with_light_options(self) -> None:
        """Min/max target temp limits validate and clear cleanly alongside colors."""
        cfg_mod = importlib.import_module("custom_components.gecko.config_flow")
        const_mod = importlib.import_module("custom_components.gecko.const")
        lc_mod = importlib.import_module("custom_components.gecko.light_color")
        ha_cfg = sys.modules["homeassistant.config_entries"]

        entry = ha_cfg.ConfigEntry(
            entry_id="entry-limits",
            options={
                const_mod.SHOW_PING_KEY: False,
                const_mod.MIN_TARGET_TEMP_KEY: 10.0,
            },
        )
        flow = cfg_mod.GeckoOptionsFlowHandler(entry)
        flow.config_entry = entry

        # Upstream minimal payload: crossed limits rejected
        crossed = await flow.async_step_user(
            {
                const_mod.SHOW_PING_KEY: False,
                const_mod.MIN_TARGET_TEMP_KEY: 39.0,
                const_mod.MAX_TARGET_TEMP_KEY: 38.0,
            }
        )
        assert crossed["type"] == "form"
        assert crossed["errors"] == {"base": "min_above_max"}

        # Upstream minimal payload: cleared limit removed
        cleared = await flow.async_step_user({const_mod.SHOW_PING_KEY: True})
        assert cleared["type"] == "create_entry"
        assert flow.options == {const_mod.SHOW_PING_KEY: True}

        # Combined submission with both valid temp limits and light color cycling
        min_temp = 15.0
        max_temp = 40.0
        both_ok = await flow.async_step_user(
            {
                const_mod.SHOW_PING_KEY: False,
                const_mod.MIN_TARGET_TEMP_KEY: min_temp,
                const_mod.MAX_TARGET_TEMP_KEY: max_temp,
                lc_mod.OPT_LIGHT_COLOR_CYCLE_ENABLED: True,
                lc_mod.OPT_LIGHT_COLOR_SEQUENCE: "White, Blue",
                lc_mod.OPT_LIGHT_STEP_OFF_DELAY: 0.6,
                lc_mod.OPT_LIGHT_STEP_ON_DELAY: 1.0,
                lc_mod.OPT_LIGHT_COMMAND_TIMEOUT: 1.3,
                lc_mod.OPT_LIGHT_CYCLE_WINDOW: 3.0,
                lc_mod.OPT_LIGHT_MAX_RETRIES: 2,
                lc_mod.OPT_LIGHT_RESET_ENABLED: False,
                lc_mod.OPT_LIGHT_RESET_COLOR: "",
                lc_mod.OPT_LIGHT_RESET_OFF_DELAY: 4.0,
            }
        )
        assert both_ok["type"] == "create_entry"
        assert both_ok["data"][const_mod.MIN_TARGET_TEMP_KEY] == min_temp
        assert both_ok["data"][const_mod.MAX_TARGET_TEMP_KEY] == max_temp
        assert both_ok["data"][lc_mod.OPT_LIGHT_COLOR_SEQUENCE] == "White, Blue"

        # Clearing min/max temp limits while keeping light options removes limits
        cleared_with_lights = await flow.async_step_user(
            {
                const_mod.SHOW_PING_KEY: False,
                lc_mod.OPT_LIGHT_COLOR_CYCLE_ENABLED: True,
                lc_mod.OPT_LIGHT_COLOR_SEQUENCE: "White, Blue",
                lc_mod.OPT_LIGHT_STEP_OFF_DELAY: 0.6,
                lc_mod.OPT_LIGHT_STEP_ON_DELAY: 1.0,
                lc_mod.OPT_LIGHT_COMMAND_TIMEOUT: 1.3,
                lc_mod.OPT_LIGHT_CYCLE_WINDOW: 3.0,
                lc_mod.OPT_LIGHT_MAX_RETRIES: 2,
                lc_mod.OPT_LIGHT_RESET_ENABLED: False,
                lc_mod.OPT_LIGHT_RESET_COLOR: "",
                lc_mod.OPT_LIGHT_RESET_OFF_DELAY: 4.0,
            }
        )
        assert cleared_with_lights["type"] == "create_entry"
        assert const_mod.MIN_TARGET_TEMP_KEY not in cleared_with_lights["data"]
        assert const_mod.MAX_TARGET_TEMP_KEY not in cleared_with_lights["data"]
        assert (
            cleared_with_lights["data"][lc_mod.OPT_LIGHT_COLOR_SEQUENCE]
            == "White, Blue"
        )

    async def test_spaman_reconnect_rebinds_light_preserving_color(self) -> None:
        """Teardown and reconnect rebinds controller to fresh light preserving color."""
        spaman_mod = importlib.import_module("custom_components.gecko.spa_manager")
        lc_mod = importlib.import_module("custom_components.gecko.light_color")
        ha_core = sys.modules["homeassistant.core"]
        ha_cfg = sys.modules["homeassistant.config_entries"]

        hass = ha_core.HomeAssistant()
        entry = ha_cfg.ConfigEntry(
            entry_id="entry-rebind",
            options={
                lc_mod.OPT_LIGHT_COLOR_CYCLE_ENABLED: True,
                lc_mod.OPT_LIGHT_COLOR_SEQUENCE: "White, Blue, Green",
            },
        )
        spaman = spaman_mod.GeckoSpaManager("cid", hass, entry)
        await spaman.__aenter__()

        colors = ("White", "Blue", "Green")
        old_light = _FakeGeckoLight("spa-LI", "Lights", colors, initial_on=True)
        ctrl1 = spaman.get_light_color_controller(old_light)
        assert ctrl1 is not None
        await ctrl1.async_sync_color("Green")
        assert len(old_light.observers) == 1

        # Simulate spa disconnect / teardown
        await spaman.async_detach_light_color_controllers()
        assert len(old_light.observers) == 0

        # Simulate reconnect with a brand-new geckolib light object
        new_light = _FakeGeckoLight("spa-LI", "Lights", colors, initial_on=False)
        ctrl2 = spaman.get_light_color_controller(new_light)
        assert ctrl2 is ctrl1
        assert ctrl2.current_color == "Green"
        assert ctrl2.is_sync_uncertain is False
        assert len(new_light.observers) == 1

        await spaman.__aexit__(None, None, None)
        assert len(new_light.observers) == 0

    async def test_hardware_resync_button_created_when_reset_enabled(self) -> None:
        """Auto-resync button is created when reset_color is in sequence."""
        spaman_mod = importlib.import_module("custom_components.gecko.spa_manager")
        button_mod = importlib.import_module("custom_components.gecko.button")
        lc_mod = importlib.import_module("custom_components.gecko.light_color")
        ha_core = sys.modules["homeassistant.core"]
        ha_cfg = sys.modules["homeassistant.config_entries"]

        hass = ha_core.HomeAssistant()
        entry = ha_cfg.ConfigEntry(entry_id="entry-resync-btn", options={})
        spaman = spaman_mod.GeckoSpaManager("cid", hass, entry)
        await spaman.__aenter__()
        fake_light = _FakeGeckoLight(
            "spa-LI", "Light", lc_mod.DEFAULT_LIGHT_COLOR_SEQUENCE, initial_on=True
        )
        spaman.facade = _make_fake_facade([fake_light])
        spaman._can_use_facade = True
        hass.data = {"gecko": {entry.entry_id: spaman}}

        buttons: list[Any] = []
        await button_mod.async_setup_entry(hass, entry, buttons.extend)
        resync_btns = [
            b
            for b in buttons
            if isinstance(b, button_mod.GeckoLightHardwareResyncButton)
        ]
        assert len(resync_btns) == 1
        assert resync_btns[0].unique_id == "spa-LI-COLOR-RESYNC"

        await spaman.__aexit__(None, None, None)


if __name__ == "__main__":
    unittest.main()
