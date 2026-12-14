"""Unit tests for the click-to-cycle Gecko light color controller."""
# ruff: noqa: S101, PLR2004, SLF001, PT027

from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import sys
import unittest
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

# Load light_color.py directly without importing custom_components/gecko/__init__.py
# (which requires homeassistant and geckolib).
_LIGHT_COLOR_PATH = (
    pathlib.Path(__file__).resolve().parent.parent
    / "custom_components"
    / "gecko"
    / "light_color.py"
)
_SPEC = importlib.util.spec_from_file_location("gecko_light_color", _LIGHT_COLOR_PATH)
assert _SPEC is not None
assert _SPEC.loader is not None
_LIGHT_COLOR_MOD = importlib.util.module_from_spec(_SPEC)
sys.modules["gecko_light_color"] = _LIGHT_COLOR_MOD
_SPEC.loader.exec_module(_LIGHT_COLOR_MOD)

DEFAULT_LIGHT_COLOR_SEQUENCE = _LIGHT_COLOR_MOD.DEFAULT_LIGHT_COLOR_SEQUENCE
GeckoLightColorController = _LIGHT_COLOR_MOD.GeckoLightColorController
LightColorCycleConfig = _LIGHT_COLOR_MOD.LightColorCycleConfig
LightColorSyncStatus = _LIGHT_COLOR_MOD.LightColorSyncStatus
OPT_LIGHT_COLOR_CYCLE_ENABLED = _LIGHT_COLOR_MOD.OPT_LIGHT_COLOR_CYCLE_ENABLED
OPT_LIGHT_COLOR_SEQUENCE = _LIGHT_COLOR_MOD.OPT_LIGHT_COLOR_SEQUENCE
OPT_LIGHT_COMMAND_TIMEOUT = _LIGHT_COLOR_MOD.OPT_LIGHT_COMMAND_TIMEOUT
OPT_LIGHT_CYCLE_WINDOW = _LIGHT_COLOR_MOD.OPT_LIGHT_CYCLE_WINDOW
OPT_LIGHT_MAX_RETRIES = _LIGHT_COLOR_MOD.OPT_LIGHT_MAX_RETRIES
OPT_LIGHT_STEP_OFF_DELAY = _LIGHT_COLOR_MOD.OPT_LIGHT_STEP_OFF_DELAY
OPT_LIGHT_STEP_ON_DELAY = _LIGHT_COLOR_MOD.OPT_LIGHT_STEP_ON_DELAY
format_color_sequence = _LIGHT_COLOR_MOD.format_color_sequence
parse_color_sequence = _LIGHT_COLOR_MOD.parse_color_sequence
validate_color_sequence = _LIGHT_COLOR_MOD.validate_color_sequence


class SimulatedSpaLight:
    """
    Simulated Gecko switched light with an independent physical LED bulb model.

    Models asynchronous UDP command confirmation, configurable packet drops,
    command exceptions, and physical power-cycle color advancement rules.
    """

    def __init__(  # noqa: PLR0913
        self,
        colors: tuple[str, ...],
        *,
        initial_on: bool = True,
        initial_color_index: int = 0,
        ack_delay: float = 0.005,
        hw_min_off: float = 0.01,
        hw_cycle_window: float = 0.25,
        hw_reset_index: int | None = None,
        hw_reset_min: float = 0.30,
        hw_reset_max: float = 0.60,
    ) -> None:
        """Initialize the simulated spa light and physical bulb state."""
        self.colors = colors
        self._is_on = initial_on
        self.physical_index = initial_color_index
        self.ack_delay = ack_delay
        self.hw_min_off = hw_min_off
        self.hw_cycle_window = hw_cycle_window
        self.hw_reset_index = hw_reset_index
        self.hw_reset_min = hw_reset_min
        self.hw_reset_max = hw_reset_max

        self.observers: list[Callable[[Any, Any, Any], None]] = []
        self.turn_on_calls = 0
        self.turn_off_calls = 0
        self.drop_off_attempts: set[int] = set()
        self.drop_on_attempts: set[int] = set()
        self.raise_off_attempts: set[int] = set()
        self.raise_on_attempts: set[int] = set()
        self.off_delays: dict[int, float] = {}
        self.on_delays: dict[int, float] = {}

        self._last_off_at: float | None = None
        self._bg_tasks: set[asyncio.Task[None]] = set()

    @property
    def is_on(self) -> bool:
        """Return relay on/off state."""
        return self._is_on

    @property
    def physical_color(self) -> str:
        """Return the simulated physical bulb's actual current color."""
        return self.colors[self.physical_index]

    def watch(self, observer: Callable[[Any, Any, Any], None]) -> None:
        """Register an observer callback."""
        self.observers.append(observer)

    def unwatch(self, observer: Callable[[Any, Any, Any], None]) -> None:
        """Unregister an observer callback."""
        self.observers.remove(observer)

    def _apply_relay_state(self, *, new_state: bool) -> None:
        """Apply relay state transition and update independent physical bulb color."""
        old_state = self._is_on
        if old_state is new_state:
            return
        now = asyncio.get_running_loop().time()
        self._is_on = new_state
        if old_state and not new_state:
            self._last_off_at = now
        elif not old_state and new_state:
            if self._last_off_at is not None:
                off_dur = now - self._last_off_at
                if self.hw_min_off <= off_dur <= self.hw_cycle_window:
                    self.physical_index = (self.physical_index + 1) % len(self.colors)
                elif (
                    self.hw_reset_index is not None
                    and self.hw_reset_min <= off_dur <= self.hw_reset_max
                ):
                    self.physical_index = self.hw_reset_index
            self._last_off_at = None

        for obs in list(self.observers):
            obs(self, old_state, new_state)

    def set_external_state(self, *, new_state: bool) -> None:
        """Simulate a physical keypad press or external app toggle."""
        self._apply_relay_state(new_state=new_state)

    def _schedule_state(self, *, new_state: bool, delay: float) -> None:
        async def _deliver() -> None:
            if delay > 0:
                await asyncio.sleep(delay)
            self._apply_relay_state(new_state=new_state)

        task = asyncio.create_task(_deliver())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def async_turn_off(self) -> None:
        """Simulate sending a UDP turn-off command to the spa pack."""
        self.turn_off_calls += 1
        call_num = self.turn_off_calls
        if call_num in self.raise_off_attempts:
            msg = "Simulated UDP send error on turn_off"
            raise OSError(msg)
        if call_num in self.drop_off_attempts:
            return
        delay = self.off_delays.get(call_num, self.ack_delay)
        self._schedule_state(new_state=False, delay=delay)

    async def async_turn_on(self) -> None:
        """Simulate sending a UDP turn-on command to the spa pack."""
        self.turn_on_calls += 1
        call_num = self.turn_on_calls
        if call_num in self.raise_on_attempts:
            msg = "Simulated UDP send error on turn_on"
            raise OSError(msg)
        if call_num in self.drop_on_attempts:
            return
        delay = self.on_delays.get(call_num, self.ack_delay)
        self._schedule_state(new_state=True, delay=delay)

    async def flush(self) -> None:
        """Wait for any scheduled UDP deliveries to finish."""
        if self._bg_tasks:
            await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)


def _fast_config(  # noqa: PLR0913
    colors: tuple[str, ...] = ("White", "Blue", "Cyan", "Green", "Yellow", "Red"),
    *,
    step_off_delay: float = 0.03,
    step_on_delay: float = 0.03,
    command_timeout: float = 0.06,
    cycle_window: float = 0.25,
    max_retries: int = 2,
    min_external_cycle_off: float = 0.01,
    retry_backoff: float = 0.005,
) -> LightColorCycleConfig:
    """Create a fast-timing config for deterministic async tests."""
    return LightColorCycleConfig(
        enabled=True,
        colors=colors,
        step_off_delay=step_off_delay,
        step_on_delay=step_on_delay,
        command_timeout=command_timeout,
        cycle_window=cycle_window,
        max_retries=max_retries,
        min_external_cycle_off=min_external_cycle_off,
        retry_backoff=retry_backoff,
    )


async def _wait_idle(
    controller: GeckoLightColorController, max_wait: float = 3.0
) -> None:
    """Wait until the controller finishes its active transition task."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_wait
    while controller.is_cycling or controller._has_active_transition():
        if loop.time() > deadline:
            msg = "Timed out waiting for controller to become idle"
            raise TimeoutError(msg)
        await asyncio.sleep(0.005)


async def _wait_relay_state(
    light: SimulatedSpaLight,
    *,
    desired_on: bool,
    max_wait: float = 2.0,
) -> None:
    """Wait deterministically until simulated relay reaches desired_on."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_wait
    while light.is_on is not desired_on:
        if loop.time() > deadline:
            msg = f"Timed out waiting for relay is_on={desired_on}"
            raise TimeoutError(msg)
        await asyncio.sleep(0.005)
    # Yield so controller observer tasks process the transition
    await asyncio.sleep(0)


class TestSequenceAndConfig(unittest.TestCase):
    """Tests for sequence parsing, validation, and config coercion."""

    def test_validate_color_sequence_valid(self) -> None:
        """Valid comma- and newline-separated sequences parse cleanly."""
        colors, err = validate_color_sequence("White, Blue,\n Green , Red ")
        assert err is None
        assert colors == ("White", "Blue", "Green", "Red")

        default_parsed, default_err = validate_color_sequence(
            format_color_sequence(DEFAULT_LIGHT_COLOR_SEQUENCE)
        )
        assert default_err is None
        assert default_parsed == DEFAULT_LIGHT_COLOR_SEQUENCE
        assert len(DEFAULT_LIGHT_COLOR_SEQUENCE) == 12

    def test_validate_color_sequence_too_few(self) -> None:
        """Empty or single-item sequences return min_two_colors."""
        assert validate_color_sequence("") == ((), "min_two_colors")
        assert validate_color_sequence("  ,  ") == ((), "min_two_colors")
        assert validate_color_sequence("White") == ((), "min_two_colors")

    def test_validate_color_sequence_duplicates_case_insensitive(self) -> None:
        """Case-insensitive duplicate names are rejected."""
        assert validate_color_sequence("White, Blue, white") == (
            (),
            "duplicate_colors",
        )

    def test_parse_color_sequence_fallback_and_dedup(self) -> None:
        """Invalid inputs fall back to defaults; valid inputs deduplicate."""
        assert parse_color_sequence(None) == DEFAULT_LIGHT_COLOR_SEQUENCE
        assert parse_color_sequence("OnlyOne") == DEFAULT_LIGHT_COLOR_SEQUENCE
        assert parse_color_sequence("Red, Blue, red, Green") == (
            "Red",
            "Blue",
            "Green",
        )
        assert format_color_sequence(("Red", "Blue")) == "Red, Blue"

    def test_config_from_options_defaults_and_clamping(self) -> None:
        """from_options applies defaults and clamps malformed option values."""
        default_cfg = LightColorCycleConfig.from_options({})
        assert default_cfg.enabled is True
        assert default_cfg.colors == DEFAULT_LIGHT_COLOR_SEQUENCE
        assert default_cfg.step_off_delay == 0.6
        assert default_cfg.cycle_window == 3.0
        assert default_cfg.reset_enabled is True
        assert default_cfg.reset_color == "Carrousel"
        assert default_cfg.reset_index == 8
        assert default_cfg.reset_off_delay == 4.0

        clamped = LightColorCycleConfig.from_options(
            {
                OPT_LIGHT_COLOR_CYCLE_ENABLED: False,
                OPT_LIGHT_COLOR_SEQUENCE: "A, B, C",
                OPT_LIGHT_STEP_OFF_DELAY: 5.0,
                OPT_LIGHT_STEP_ON_DELAY: "bad",
                OPT_LIGHT_COMMAND_TIMEOUT: 999,
                OPT_LIGHT_CYCLE_WINDOW: 2.0,  # <= step_off_delay -> auto raised
                OPT_LIGHT_MAX_RETRIES: -5,
            }
        )
        assert clamped.enabled is False
        assert clamped.colors == ("A", "B", "C")
        assert clamped.step_off_delay == 5.0
        assert clamped.step_on_delay == 1.0
        assert clamped.command_timeout == 15.0
        assert clamped.cycle_window > clamped.step_off_delay
        assert clamped.max_retries == 0
        assert clamped.reset_index is None

    def test_config_corrupted_non_iterable_nan_and_default_retry_budget(self) -> None:
        """Corrupted non-iterable/NaN/bool options fall back; defaults fit retries."""
        corrupted = LightColorCycleConfig.from_options(
            {
                OPT_LIGHT_COLOR_SEQUENCE: 12345,
                OPT_LIGHT_STEP_OFF_DELAY: float("nan"),
                OPT_LIGHT_STEP_ON_DELAY: float("inf"),
                OPT_LIGHT_COMMAND_TIMEOUT: True,
                OPT_LIGHT_CYCLE_WINDOW: float("-inf"),
                OPT_LIGHT_MAX_RETRIES: True,
            }
        )
        assert corrupted.colors == DEFAULT_LIGHT_COLOR_SEQUENCE
        assert corrupted.step_off_delay == 0.6
        assert corrupted.step_on_delay == 1.0
        assert corrupted.command_timeout == 1.3
        assert corrupted.cycle_window == 3.0
        assert corrupted.max_retries == 2

        defaults = LightColorCycleConfig()
        assert (
            defaults.step_off_delay + defaults.command_timeout + defaults.retry_backoff
            < defaults.cycle_window
        )
        assert defaults.cycle_window < defaults.reset_window_min
        assert (
            defaults.reset_window_min
            < defaults.reset_off_delay
            < defaults.reset_window_max
            < defaults.memory_min_off
        )


class TestGeckoLightColorController(unittest.IsolatedAsyncioTestCase):
    """Async behavioral tests covering state machine, retries, and edge cases."""

    def _make_controller(
        self,
        config: LightColorCycleConfig,
        light: SimulatedSpaLight,
    ) -> tuple[GeckoLightColorController, list[tuple[str, dict[str, Any]]]]:
        persisted: list[tuple[str, dict[str, Any]]] = []

        async def _persist(light_id: str, state: dict[str, Any]) -> None:
            persisted.append((light_id, dict(state)))

        controller = GeckoLightColorController(
            light_id="spa-LI",
            config=config,
            on_persist=_persist,
            clock=asyncio.get_running_loop().time,
        )
        controller.attach(light)
        return controller, persisted

    async def test_direct_selection_forward_and_wrap_around(self) -> None:
        """Selecting forward and wrap-around colors keeps physical bulb in sync."""
        cfg = _fast_config()
        light = SimulatedSpaLight(cfg.colors, initial_on=True, initial_color_index=0)
        ctrl, persisted = self._make_controller(cfg, light)

        # Forward: White (0) -> Green (3) = 3 steps
        await ctrl.async_select_color("Green")
        await _wait_idle(ctrl)
        assert ctrl.current_color == "Green"
        assert light.physical_color == "Green"
        assert ctrl.sync_status == LightColorSyncStatus.SYNCED
        assert light.turn_off_calls == 3
        assert light.turn_on_calls == 3
        assert len(persisted) == 3

        # Wrap-around: Green (3) -> Blue (1) on 6-color list = 4 steps
        await ctrl.async_select_color("Blue")
        await _wait_idle(ctrl)
        assert ctrl.current_color == "Blue"
        assert light.physical_color == "Blue"
        assert ctrl.sync_status == LightColorSyncStatus.SYNCED
        assert light.turn_off_calls == 7
        assert light.turn_on_calls == 7

        # No-op when already ON at target color
        await ctrl.async_select_color("Blue")
        await _wait_idle(ctrl)
        assert light.turn_off_calls == 7
        assert light.turn_on_calls == 7

        await ctrl.async_detach()
        await light.flush()

    async def test_select_color_from_off_long_pause(self) -> None:
        """Selecting a color while OFF turns light ON first without advancing."""
        cfg = _fast_config()
        light = SimulatedSpaLight(cfg.colors, initial_on=False, initial_color_index=1)
        ctrl, _ = self._make_controller(cfg, light)
        ctrl.restore_state({"current_color": "Blue"})

        # Select current color while OFF -> only 1 turn_on, 0 turn_off
        await ctrl.async_select_color("Blue")
        await _wait_idle(ctrl)
        assert light.is_on is True
        assert ctrl.current_color == "Blue"
        assert light.physical_color == "Blue"
        assert light.turn_on_calls == 1
        assert light.turn_off_calls == 0

        # Turn off and wait longer than cycle_window, then select Yellow (4)
        await ctrl.async_turn_off()
        await light.flush()
        await asyncio.sleep(cfg.cycle_window + 0.03)
        await ctrl.async_select_color("Yellow")
        await _wait_idle(ctrl)
        assert light.is_on is True
        assert ctrl.current_color == "Yellow"
        assert light.physical_color == "Yellow"

        await ctrl.async_detach()
        await light.flush()

    async def test_select_color_from_recent_off_accounts_for_cycle(self) -> None:
        """Turning ON within cycle_window after OFF accounts for the +1 bulb step."""
        cfg = _fast_config()
        light = SimulatedSpaLight(cfg.colors, initial_on=True, initial_color_index=0)
        ctrl, _ = self._make_controller(cfg, light)

        # Turn OFF, wait briefly (inside cycle_window), then select Blue (1)
        await ctrl.async_turn_off()
        await light.flush()
        await asyncio.sleep(0.03)
        await ctrl.async_select_color("Blue")
        await _wait_idle(ctrl)

        # Initial turn_on itself advanced White -> Blue, so 0 extra off pulses!
        assert ctrl.current_color == "Blue"
        assert light.physical_color == "Blue"
        assert light.turn_off_calls == 1
        assert light.turn_on_calls == 1

        await ctrl.async_detach()
        await light.flush()

    async def test_retry_on_dropped_turn_off_preserves_sync(self) -> None:
        """A dropped turn_off command is retried and succeeds without desync."""
        cfg = _fast_config(max_retries=2)
        light = SimulatedSpaLight(cfg.colors, initial_on=True, initial_color_index=0)
        light.drop_off_attempts.add(1)  # Drop first turn_off packet
        ctrl, _ = self._make_controller(cfg, light)

        await ctrl.async_select_color("Cyan")  # 2 steps
        await _wait_idle(ctrl)

        assert ctrl.current_color == "Cyan"
        assert light.physical_color == "Cyan"
        assert ctrl.is_sync_uncertain is False
        assert light.turn_off_calls == 3  # 1 dropped + 2 succeeded

        await ctrl.async_detach()
        await light.flush()

    async def test_all_turn_off_attempts_dropped_aborts_and_flags_uncertain(
        self,
    ) -> None:
        """If turn_off is never confirmed, cycling aborts and flags sync_uncertain."""
        cfg = _fast_config(max_retries=1)
        light = SimulatedSpaLight(cfg.colors, initial_on=True, initial_color_index=0)
        light.drop_off_attempts = {1, 2}
        ctrl, persisted = self._make_controller(cfg, light)

        await ctrl.async_select_color("Cyan")
        await _wait_idle(ctrl)

        assert ctrl.current_color == "White"
        assert light.physical_color == "White"
        assert ctrl.is_sync_uncertain is True
        assert ctrl.sync_status == LightColorSyncStatus.UNCERTAIN
        assert ctrl.sync_reason is not None
        assert "Turn-off" in ctrl.sync_reason
        assert persisted[-1][1]["sync_uncertain"] is True

        await ctrl.async_detach()
        await light.flush()

    async def test_overlong_off_pulse_flags_uncertain_and_stops(self) -> None:
        """An off pulse exceeding cycle_window aborts remaining steps and flags sync."""
        cfg = _fast_config(
            step_off_delay=0.03,
            command_timeout=0.08,
            cycle_window=0.09,
            max_retries=2,
        )
        light = SimulatedSpaLight(
            cfg.colors,
            initial_on=True,
            initial_color_index=0,
            hw_cycle_window=0.09,
        )
        # Drop first turn_on so retry finishes after ~0.12s > 0.09s cycle_window
        light.drop_on_attempts.add(1)
        ctrl, _ = self._make_controller(cfg, light)

        await ctrl.async_select_color("Green")  # Would normally take 3 steps
        await _wait_idle(ctrl)

        # Must abort after step 1 instead of blindly doing steps 2 and 3
        assert light.turn_off_calls == 1
        assert light.is_on is True
        assert ctrl.is_sync_uncertain is True
        assert ctrl.sync_reason is not None
        assert "exceeded" in ctrl.sync_reason

        await ctrl.async_detach()
        await light.flush()

    async def test_turn_on_exception_retries_and_recovers(self) -> None:
        """Transient exception on turn_on retries and completes within window."""
        cfg = _fast_config(cycle_window=0.3, max_retries=2)
        light = SimulatedSpaLight(
            cfg.colors, initial_on=True, initial_color_index=0, hw_cycle_window=0.3
        )
        light.raise_on_attempts.add(1)
        ctrl, _ = self._make_controller(cfg, light)

        await ctrl.async_select_color("Blue")
        await _wait_idle(ctrl)

        assert ctrl.current_color == "Blue"
        assert light.physical_color == "Blue"
        assert ctrl.is_sync_uncertain is False

        await ctrl.async_detach()
        await light.flush()

    async def test_all_turn_on_attempts_failed_flags_uncertain(self) -> None:
        """If turn_on fails all retries, controller stops and flags sync_uncertain."""
        cfg = _fast_config(max_retries=1)
        light = SimulatedSpaLight(cfg.colors, initial_on=True, initial_color_index=0)
        light.drop_on_attempts = {1, 2}
        ctrl, _ = self._make_controller(cfg, light)

        await ctrl.async_select_color("Blue")
        await _wait_idle(ctrl)

        assert light.is_on is False
        assert ctrl.is_sync_uncertain is True
        assert ctrl.sync_reason is not None
        assert "Turn-on" in ctrl.sync_reason

        await ctrl.async_detach()
        await light.flush()

    async def test_dynamic_retargeting_mid_cycle(self) -> None:
        """Changing target while cycling smoothly stops at the new target."""
        cfg = _fast_config(step_off_delay=0.04, step_on_delay=0.04)
        light = SimulatedSpaLight(cfg.colors, initial_on=True, initial_color_index=0)
        ctrl, _ = self._make_controller(cfg, light)

        await ctrl.async_select_color("Red")  # Index 5
        await asyncio.sleep(0.06)  # Partway through step 1
        await ctrl.async_select_color("Cyan")  # Retarget to index 2
        assert ctrl.target_color == "Cyan"
        await _wait_idle(ctrl)

        assert ctrl.current_color == "Cyan"
        assert light.physical_color == "Cyan"
        assert ctrl.is_sync_uncertain is False

        await ctrl.async_detach()
        await light.flush()

    async def test_rapid_step_next_triple_tap(self) -> None:
        """Three rapid step_next presses advance cleanly by 3 steps."""
        cfg = _fast_config()
        light = SimulatedSpaLight(cfg.colors, initial_on=True, initial_color_index=0)
        ctrl, _ = self._make_controller(cfg, light)

        await ctrl.async_step_next()
        await ctrl.async_step_next()
        await ctrl.async_step_next()
        await _wait_idle(ctrl)

        assert ctrl.current_color == "Green"
        assert light.physical_color == "Green"
        assert ctrl.is_sync_uncertain is False

        await ctrl.async_detach()
        await light.flush()

    async def test_turn_off_during_step_off_delay_leaves_off_and_synced(self) -> None:
        """Calling turn_off during OFF hold stops immediately without advancing."""
        cfg = _fast_config(step_off_delay=0.15, step_on_delay=0.04)
        light = SimulatedSpaLight(cfg.colors, initial_on=True, initial_color_index=0)
        ctrl, _ = self._make_controller(cfg, light)

        await ctrl.async_select_color("Red")
        await _wait_relay_state(light, desired_on=False)
        assert light.is_on is False

        await ctrl.async_turn_off()
        await light.flush()

        assert light.is_on is False
        assert ctrl.is_cycling is False
        assert ctrl.current_color == "White"
        assert light.physical_color == "White"
        assert ctrl.is_sync_uncertain is False
        assert light.turn_on_calls == 0

        await ctrl.async_detach()
        await light.flush()

    async def test_turn_off_superseded_by_select_color(self) -> None:
        """A select_color called right after turn_off wins cleanly."""
        cfg = _fast_config(step_off_delay=0.04, step_on_delay=0.04)
        light = SimulatedSpaLight(cfg.colors, initial_on=True, initial_color_index=0)
        ctrl, _ = self._make_controller(cfg, light)

        await ctrl.async_select_color("Red")
        await asyncio.sleep(0.02)
        off_task = asyncio.create_task(ctrl.async_turn_off())
        await asyncio.sleep(0)
        await ctrl.async_select_color("Cyan")
        await off_task
        await _wait_idle(ctrl)

        assert light.is_on is True
        assert ctrl.current_color == "Cyan"
        assert light.physical_color == "Cyan"

        await ctrl.async_detach()
        await light.flush()

    async def test_sync_color_does_not_toggle_and_clears_uncertain(self) -> None:
        """Manual sync_color updates tracked position without toggling the spa."""
        cfg = _fast_config()
        light = SimulatedSpaLight(cfg.colors, initial_on=True, initial_color_index=4)
        ctrl, persisted = self._make_controller(cfg, light)
        ctrl.restore_state(
            {
                "current_color": "White",
                "sync_uncertain": True,
                "sync_reason": "Simulated drift",
            }
        )
        assert ctrl.is_sync_uncertain is True

        await ctrl.async_sync_color("Yellow")
        assert light.turn_off_calls == 0
        assert light.turn_on_calls == 0
        assert ctrl.current_color == "Yellow"
        assert ctrl.is_sync_uncertain is False
        assert ctrl.sync_reason is None
        assert persisted[-1][1]["current_color"] == "Yellow"
        assert persisted[-1][1]["sync_uncertain"] is False

        # Subsequent selection steps cleanly from calibrated position
        await ctrl.async_select_color("Red")
        await _wait_idle(ctrl)
        assert ctrl.current_color == "Red"
        assert light.physical_color == "Red"

        await ctrl.async_detach()
        await light.flush()

    async def test_sync_color_mid_off_pulse_keeps_light_on(self) -> None:
        """Syncing during step_off_delay completes the pulse so the light stays ON."""
        cfg = _fast_config(step_off_delay=0.15, step_on_delay=0.04)
        light = SimulatedSpaLight(cfg.colors, initial_on=True, initial_color_index=0)
        ctrl, _ = self._make_controller(cfg, light)

        await ctrl.async_select_color("Red")
        await _wait_relay_state(light, desired_on=False)
        assert light.is_on is False

        await ctrl.async_sync_color("Green")
        await light.flush()

        assert light.is_on is True
        assert ctrl.current_color == "Green"
        assert ctrl.is_cycling is False
        assert ctrl.is_sync_uncertain is False

        await ctrl.async_detach()
        await light.flush()

    async def test_external_keypad_quick_cycle_and_normal_off_on(self) -> None:
        """External quick OFF->ON advances color; long OFF->ON preserves color."""
        cfg = _fast_config(cycle_window=0.15, min_external_cycle_off=0.01)
        light = SimulatedSpaLight(
            cfg.colors,
            initial_on=True,
            initial_color_index=0,
            hw_min_off=0.01,
            hw_cycle_window=0.15,
        )
        ctrl, persisted = self._make_controller(cfg, light)

        # Rapid external keypad click (0.04s off)
        light.set_external_state(new_state=False)
        await asyncio.sleep(0.04)
        light.set_external_state(new_state=True)
        await asyncio.sleep(0.01)

        assert ctrl.current_color == "Blue"
        assert light.physical_color == "Blue"
        assert len(persisted) == 1

        # Normal external off (> cycle_window) then back on
        light.set_external_state(new_state=False)
        await asyncio.sleep(0.18)
        light.set_external_state(new_state=True)
        await asyncio.sleep(0.01)

        assert ctrl.current_color == "Blue"
        assert light.physical_color == "Blue"

        await ctrl.async_detach()
        await light.flush()

    async def test_external_interference_during_step_off_and_step_on(self) -> None:
        """External toggle during OFF pulse flags uncertain; during ON pause stops."""
        cfg = _fast_config(step_off_delay=0.15, step_on_delay=0.15)
        light = SimulatedSpaLight(cfg.colors, initial_on=True, initial_color_index=0)
        ctrl, _ = self._make_controller(cfg, light)

        # Interference during OFF hold -> flags sync_uncertain
        await ctrl.async_select_color("Green")
        await _wait_relay_state(light, desired_on=False)
        assert light.is_on is False
        light.set_external_state(new_state=True)
        await _wait_idle(ctrl)
        assert ctrl.is_sync_uncertain is True

        # Reset sync, test external turn-off during step_on_delay
        await ctrl.async_sync_color("White")
        light.physical_index = 0
        reached_blue = asyncio.Event()
        unsub = ctrl.add_listener(
            lambda: reached_blue.set() if ctrl.current_color == "Blue" else None
        )
        await ctrl.async_select_color("Green")
        await asyncio.wait_for(reached_blue.wait(), timeout=2.0)
        unsub()
        light.set_external_state(new_state=False)
        await _wait_idle(ctrl)
        assert light.is_on is False
        assert ctrl.current_color == "Blue"
        assert ctrl.is_sync_uncertain is False

        await ctrl.async_detach()
        await light.flush()

    async def test_same_tick_off_then_external_on_flagged_uncertain(self) -> None:
        """External ON arriving on the same event loop tick as OFF flags uncertain."""
        cfg = _fast_config(step_off_delay=0.15, step_on_delay=0.05)
        light = SimulatedSpaLight(
            cfg.colors, initial_on=True, initial_color_index=0, ack_delay=0.0
        )
        ctrl, _ = self._make_controller(cfg, light)

        def _instant_external_on(_sender: Any, old_val: Any, new_val: Any) -> None:
            if old_val is True and new_val is False:
                light.set_external_state(new_state=True)

        light.watch(_instant_external_on)
        await ctrl.async_select_color("Green")
        await _wait_idle(ctrl)

        assert ctrl.is_sync_uncertain is True
        assert ctrl.sync_reason is not None
        assert "externally" in ctrl.sync_reason
        await ctrl.async_detach()
        await light.flush()

    async def test_persistence_restore_and_sequence_migration(self) -> None:
        """Persisted state maps by color name across reordered/changed sequences."""
        cfg1 = _fast_config(colors=("White", "Blue", "Green"))
        light = SimulatedSpaLight(cfg1.colors, initial_on=True, initial_color_index=1)
        ctrl1, _ = self._make_controller(cfg1, light)
        await ctrl1.async_sync_color("Blue")
        exported = ctrl1.export_state()

        # Reordered sequence still contains "Blue" at new index 2
        cfg2 = _fast_config(colors=("White", "Green", "Blue"))
        ctrl2 = GeckoLightColorController(light_id="spa-LI", config=cfg2)
        ctrl2.restore_state(exported)
        assert ctrl2.current_color == "Blue"
        assert ctrl2.current_index == 2
        assert ctrl2.is_sync_uncertain is False

        # Renamed sequence without "Blue" resets to 0 and flags sync_uncertain
        cfg3 = _fast_config(colors=("Blanc", "Vert", "Bleu"))
        ctrl3 = GeckoLightColorController(light_id="spa-LI", config=cfg3)
        ctrl3.restore_state(exported)
        assert ctrl3.current_color == "Blanc"
        assert ctrl3.current_index == 0
        assert ctrl3.is_sync_uncertain is True

        # Live update_config also handles removed color safely
        ctrl2.update_config(cfg3)
        assert ctrl2.current_color == "Blanc"
        assert ctrl2.is_sync_uncertain is True

        await ctrl1.async_detach()
        await light.flush()

    async def test_detach_and_shutdown_mid_cycle_persist_uncertain(self) -> None:
        """Disconnecting or cancelling mid-cycle unwatches and persists uncertain."""
        cfg = _fast_config(step_off_delay=0.1, step_on_delay=0.1)
        light = SimulatedSpaLight(cfg.colors, initial_on=True, initial_color_index=0)
        ctrl, persisted = self._make_controller(cfg, light)
        assert len(light.observers) == 1

        await ctrl.async_select_color("Red")
        await asyncio.sleep(0.02)
        ctrl.cancel_active_transition()
        await asyncio.sleep(0.01)  # Task finishes before async_detach runs
        await ctrl.async_detach()

        assert len(light.observers) == 0
        assert ctrl.is_cycling is False
        assert ctrl.is_sync_uncertain is True
        assert persisted[-1][1]["sync_uncertain"] is True

        await light.flush()

    async def test_invalid_color_raises_value_error(self) -> None:
        """Selecting or syncing an unknown color raises ValueError."""
        cfg = _fast_config()
        light = SimulatedSpaLight(cfg.colors, initial_on=True, initial_color_index=0)
        ctrl, _ = self._make_controller(cfg, light)

        with self.assertRaises(ValueError):
            await ctrl.async_select_color("Ultraviolet")
        with self.assertRaises(ValueError):
            await ctrl.async_sync_color("Infrared")

        await ctrl.async_detach()
        await light.flush()

    async def test_back_to_back_commands_respect_step_on_delay(self) -> None:
        """Two consecutive select_color calls respect step_on_delay between them."""
        cfg = _fast_config(step_off_delay=0.02, step_on_delay=0.06)
        light = SimulatedSpaLight(cfg.colors, initial_on=True, initial_color_index=0)
        ctrl, _ = self._make_controller(cfg, light)

        await ctrl.async_select_color("Blue")
        await _wait_idle(ctrl)
        t_first_done = asyncio.get_running_loop().time()

        await ctrl.async_select_color("Cyan")
        await _wait_idle(ctrl)
        t_second_done = asyncio.get_running_loop().time()

        # Must have waited step_on_delay (0.06) + step_off_delay (0.02)
        assert (t_second_done - t_first_done) >= 0.07
        assert ctrl.current_color == "Cyan"
        assert light.physical_color == "Cyan"

        await ctrl.async_detach()
        await light.flush()

    async def test_turn_off_while_ensure_on_in_flight_leaves_light_off(self) -> None:
        """Calling turn_off while initial ensure_on turn_on is in flight leaves OFF."""
        cfg = _fast_config()
        light = SimulatedSpaLight(
            cfg.colors, initial_on=False, initial_color_index=0, ack_delay=0.04
        )
        ctrl, _ = self._make_controller(cfg, light)

        await ctrl.async_select_color("Green")
        await asyncio.sleep(0.01)  # turn_on UDP packet is in flight, is_on still False
        await ctrl.async_turn_off()
        await light.flush()

        assert light.is_on is False
        assert ctrl.is_cycling is False
        assert ctrl.is_sync_uncertain is False

        await ctrl.async_detach()
        await light.flush()

    async def test_superseded_turn_off_and_sync_color_no_sticky_flags(self) -> None:
        """Superseded turn_off/sync_color leave no sticky flags and preserve sync."""
        cfg = _fast_config(step_off_delay=0.08)
        light = SimulatedSpaLight(cfg.colors, initial_on=True, initial_color_index=0)
        ctrl, _ = self._make_controller(cfg, light)

        # turn_off superseded by turn_on
        await ctrl.async_select_color("Red")
        await _wait_relay_state(light, desired_on=False)
        t_off = asyncio.create_task(ctrl.async_turn_off())
        await asyncio.sleep(0)
        await ctrl.async_turn_on()
        await t_off
        await light.flush()
        assert ctrl._active_run is None
        assert ctrl.is_cycling is False
        assert light.is_on is True

        # sync_color superseded by turn_on still applies calibration
        await ctrl.async_select_color("Red")
        await _wait_relay_state(light, desired_on=False)
        t_sync = asyncio.create_task(ctrl.async_sync_color("Yellow"))
        await asyncio.sleep(0)
        await ctrl.async_turn_on()
        await t_sync
        await light.flush()
        assert ctrl._active_run is None
        assert ctrl.current_color == "Yellow"
        assert ctrl.is_sync_uncertain is False

        await ctrl.async_detach()
        await light.flush()

    async def test_external_bounce_during_off_and_on_delays_flagged_uncertain(
        self,
    ) -> None:
        """Same-tick external ON->OFF or OFF->ON bounces are detected as uncertain."""
        cfg = _fast_config(step_off_delay=0.12, step_on_delay=0.12)
        light = SimulatedSpaLight(cfg.colors, initial_on=True, initial_color_index=0)
        ctrl, _ = self._make_controller(cfg, light)

        # Bounce ON->OFF during step_off_delay
        await ctrl.async_select_color("Green")
        await _wait_relay_state(light, desired_on=False)
        await asyncio.sleep(0.02)
        light.set_external_state(new_state=True)
        light.set_external_state(new_state=False)
        await _wait_idle(ctrl)
        assert ctrl.is_sync_uncertain is True

        # Bounce OFF->ON during step_on_delay
        await ctrl.async_sync_color("White")
        light.physical_index = 0
        light.set_external_state(new_state=True)
        reached_blue = asyncio.Event()
        unsub = ctrl.add_listener(
            lambda: reached_blue.set() if ctrl.current_color == "Blue" else None
        )
        await ctrl.async_select_color("Green")
        await asyncio.wait_for(reached_blue.wait(), timeout=2.0)
        unsub()
        light.set_external_state(new_state=False)
        light.set_external_state(new_state=True)
        await _wait_idle(ctrl)
        assert ctrl.is_sync_uncertain is True

        await ctrl.async_detach()
        await light.flush()

    async def test_external_turn_off_before_step_and_after_final_on(self) -> None:
        """External turn-off before step stops; after final ON keeps rapid tracking."""
        cfg = _fast_config(step_off_delay=0.04, step_on_delay=0.03)
        light = SimulatedSpaLight(cfg.colors, initial_on=True, initial_color_index=0)
        ctrl, _ = self._make_controller(cfg, light)

        # Turn off externally right between ensure_on and step_off_phase
        orig_ensure = ctrl._async_ensure_on_for_transition

        async def _ensure_then_external_off(run: Any) -> tuple[bool, int | None]:
            res = await orig_ensure(run)
            light.set_external_state(new_state=False)
            return res

        ctrl._async_ensure_on_for_transition = _ensure_then_external_off  # type: ignore[method-assign]
        await ctrl.async_select_color("Green")
        await _wait_idle(ctrl)
        assert light.is_on is False
        assert ctrl.is_sync_uncertain is False
        await ctrl.async_detach()
        await light.flush()

        # Same-tick external OFF right after final ON confirmation preserves tracking
        light2 = SimulatedSpaLight(
            cfg.colors, initial_on=True, initial_color_index=0, ack_delay=0.0
        )
        ctrl2, _ = self._make_controller(cfg, light2)
        fired = False

        def _ext_off_on_final_on(_s: Any, old: Any, new: Any) -> None:
            nonlocal fired
            if not fired and old is False and new is True:
                fired = True
                light2.set_external_state(new_state=False)

        light2.watch(_ext_off_on_final_on)
        await ctrl2.async_select_color("Blue")
        await _wait_idle(ctrl2)
        assert light2.is_on is False
        assert ctrl2._last_turned_off_at is not None

        # Rapid external ON within cycle_window advances both physical & tracked
        await asyncio.sleep(0.03)
        light2.set_external_state(new_state=True)
        await asyncio.sleep(0.01)
        assert ctrl2.current_color == "Cyan"
        assert light2.physical_color == "Cyan"

        await ctrl2.async_detach()
        await light2.flush()

    async def test_slow_turn_off_statp_confirmation_flags_overlong_pulse(self) -> None:
        """Delayed STATP OFF confirmation causing pulse > cycle_window flags sync."""
        cfg = _fast_config(
            step_off_delay=0.05,
            command_timeout=0.15,
            cycle_window=0.10,
            max_retries=1,
        )
        light = SimulatedSpaLight(
            cfg.colors,
            initial_on=True,
            initial_color_index=0,
            ack_delay=0.005,
            hw_min_off=0.01,
            hw_cycle_window=0.10,
        )
        orig_off = light.async_turn_off

        async def _delayed_statp_off() -> None:
            light.turn_off_calls += 1
            if light.turn_off_calls == 1:

                async def _deliver() -> None:
                    await asyncio.sleep(0.005)
                    # Relay physically turns off early
                    light._is_on = False
                    light._last_off_at = asyncio.get_running_loop().time()
                    # Push notification to HA is delayed by 0.08s
                    await asyncio.sleep(0.08)
                    old_state = True
                    new_state = False
                    for obs in list(light.observers):
                        obs(light, old_state, new_state)

                task = asyncio.create_task(_deliver())
                light._bg_tasks.add(task)
                task.add_done_callback(light._bg_tasks.discard)
                return
            await orig_off()

        light.async_turn_off = _delayed_statp_off  # type: ignore[method-assign]
        ctrl, _ = self._make_controller(cfg, light)

        await ctrl.async_select_color("Green")
        await _wait_idle(ctrl)

        assert light.turn_off_calls == 1
        assert ctrl.is_sync_uncertain is True
        assert ctrl.sync_reason is not None
        assert "exceeded" in ctrl.sync_reason

        await ctrl.async_detach()
        await light.flush()

    async def test_late_ack_during_retry_backoff_avoids_duplicate_command(self) -> None:
        """A delayed ACK arriving during retry_backoff cancels the duplicate retry."""
        cfg = _fast_config(
            step_off_delay=0.03,
            command_timeout=0.04,
            retry_backoff=0.08,
            cycle_window=0.4,
            max_retries=2,
        )
        light = SimulatedSpaLight(
            cfg.colors, initial_on=True, initial_color_index=0, hw_cycle_window=0.4
        )
        light.off_delays[1] = 0.06  # Arrives mid-backoff (0.04..0.12)
        ctrl, _ = self._make_controller(cfg, light)

        await ctrl.async_select_color("Blue")
        await _wait_idle(ctrl)

        assert light.turn_off_calls == 1
        assert ctrl.current_color == "Blue"
        assert light.physical_color == "Blue"
        assert ctrl.is_sync_uncertain is False

        await ctrl.async_detach()
        await light.flush()

    async def test_direct_turn_on_then_immediate_turn_off_and_reverse(self) -> None:
        """Back-to-back direct commands before ACK do not drop the newer command."""
        cfg = _fast_config()
        light = SimulatedSpaLight(
            cfg.colors, initial_on=False, initial_color_index=0, ack_delay=0.04
        )
        ctrl, _ = self._make_controller(cfg, light)

        await ctrl.async_turn_on()
        await asyncio.sleep(0.005)
        await ctrl.async_turn_off()
        await light.flush()
        assert light.is_on is False

        # Direct turn_off followed immediately by select_color(current) keeps ON
        await ctrl.async_turn_on()
        await light.flush()
        assert light.is_on is True
        await ctrl.async_turn_off()
        await asyncio.sleep(0.005)
        await ctrl.async_select_color(ctrl.current_color)
        await light.flush()
        assert light.is_on is True

        await ctrl.async_detach()
        await light.flush()

    async def test_select_color_immediately_sets_cycling_status(self) -> None:
        """is_cycling and sync_status update synchronously upon select_color return."""
        cfg = _fast_config()
        light = SimulatedSpaLight(cfg.colors, initial_on=True, initial_color_index=0)
        ctrl, _ = self._make_controller(cfg, light)

        await ctrl.async_select_color("Green")
        assert ctrl.is_cycling is True
        assert ctrl.sync_status == LightColorSyncStatus.CYCLING
        assert ctrl.target_color == "Green"

        await _wait_idle(ctrl)
        assert ctrl.is_cycling is False
        assert ctrl.sync_status == LightColorSyncStatus.SYNCED

        await ctrl.async_detach()
        await light.flush()

    async def test_sync_color_mid_off_pulse_preserves_uncertain_if_turn_on_fails(
        self,
    ) -> None:
        """Failed wind-down turn_on during sync_color keeps sync_uncertain True."""
        cfg = _fast_config(step_off_delay=0.08, command_timeout=0.04, max_retries=1)
        light = SimulatedSpaLight(cfg.colors, initial_on=True, initial_color_index=0)
        light.drop_on_attempts = {1, 2}
        ctrl, _ = self._make_controller(cfg, light)

        await ctrl.async_select_color("Red")
        await _wait_relay_state(light, desired_on=False)
        await ctrl.async_sync_color("Green")
        await light.flush()

        assert light.is_on is False
        assert ctrl.current_color == "Green"
        assert ctrl.is_sync_uncertain is True

        await ctrl.async_detach()
        await light.flush()

    async def test_select_color_right_after_turn_off_waits_past_dead_zone(self) -> None:
        """Selecting a color moments after turn_off waits step_off_delay first."""
        cfg = _fast_config(
            step_off_delay=0.08,
            step_on_delay=0.03,
            min_external_cycle_off=0.06,
            cycle_window=0.35,
        )
        light = SimulatedSpaLight(
            cfg.colors,
            initial_on=True,
            initial_color_index=0,
            ack_delay=0.005,
            hw_min_off=0.01,
            hw_cycle_window=0.35,
        )
        ctrl, _ = self._make_controller(cfg, light)

        await ctrl.async_turn_off()
        await light.flush()
        # Only 15ms elapsed (> hw_min_off=10ms, < min_external_cycle_off=60ms)
        await asyncio.sleep(0.015)
        await ctrl.async_select_color("Green")
        await _wait_idle(ctrl)

        assert ctrl.current_color == "Green"
        assert light.physical_color == "Green"
        assert ctrl.is_sync_uncertain is False

        await ctrl.async_detach()
        await light.flush()

    async def test_update_config_persists_uncertainty_and_wakes_transition(
        self,
    ) -> None:
        """update_config persists removed-color uncertainty and stops orphaned runs."""
        cfg1 = _fast_config(
            colors=("White", "Blue", "Green", "Red"),
            step_off_delay=0.08,
            step_on_delay=0.08,
        )
        light = SimulatedSpaLight(cfg1.colors, initial_on=True, initial_color_index=1)
        ctrl, persisted = self._make_controller(cfg1, light)
        await ctrl.async_sync_color("Blue")
        persisted.clear()

        # Removing active color triggers uncertain persistence
        cfg2 = _fast_config(colors=("Blanc", "Vert", "Rouge"))
        ctrl.update_config(cfg2)
        await asyncio.sleep(0.01)
        assert ctrl.is_sync_uncertain is True
        assert len(persisted) == 1
        assert persisted[0][1]["sync_uncertain"] is True

        # Reject invalid <2 color configs
        with self.assertRaises(ValueError):
            ctrl.update_config(LightColorCycleConfig(colors=("OnlyOne",)))

        await ctrl.async_detach()
        await light.flush()

    async def test_three_zone_external_off_on_tracking_and_grey_zones(self) -> None:
        """External OFF->ON tracks +1, grey zones (uncertain), reset, and memory."""
        cfg = LightColorCycleConfig(
            colors=DEFAULT_LIGHT_COLOR_SEQUENCE,
            step_off_delay=0.03,
            step_on_delay=0.03,
            command_timeout=0.08,
            cycle_window=0.20,
            min_external_cycle_off=0.01,
            retry_backoff=0.01,
            reset_enabled=True,
            reset_color="Carrousel",
            reset_off_delay=0.34,
            reset_window_min=0.28,
            reset_window_max=0.50,
            memory_min_off=0.60,
        )
        light = SimulatedSpaLight(
            cfg.colors,
            initial_on=True,
            initial_color_index=0,
            hw_min_off=0.01,
            hw_cycle_window=0.20,
            hw_reset_index=8,
            hw_reset_min=0.28,
            hw_reset_max=0.50,
        )
        ctrl, _ = self._make_controller(cfg, light)

        # Zone 1 (0.05s): +1 -> Vert
        light.set_external_state(new_state=False)
        await asyncio.sleep(0.05)
        light.set_external_state(new_state=True)
        assert ctrl.current_color == "Vert"
        assert light.physical_color == "Vert"
        assert ctrl.is_sync_uncertain is False

        # Grey zone 1 (0.24s, between 0.20 and 0.28) -> uncertain
        light.set_external_state(new_state=False)
        await asyncio.sleep(0.24)
        light.set_external_state(new_state=True)
        assert ctrl.is_sync_uncertain is True

        # Zone 2 (0.34s, inside [0.28, 0.50]) -> hardware reset to Carrousel
        light.set_external_state(new_state=False)
        await asyncio.sleep(0.34)
        light.set_external_state(new_state=True)
        assert ctrl.current_color == "Carrousel"
        assert light.physical_color == "Carrousel"
        assert ctrl.is_sync_uncertain is False

        # Grey zone 2 (0.54s, between 0.50 and 0.60) -> uncertain
        light.set_external_state(new_state=False)
        await asyncio.sleep(0.54)
        light.set_external_state(new_state=True)
        assert ctrl.is_sync_uncertain is True

        # Re-sync to Bleu, then Zone 3 (>= 0.60s) -> memory keeps Bleu
        await ctrl.async_sync_color("Bleu")
        light.physical_index = 2
        light.set_external_state(new_state=False)
        await asyncio.sleep(0.66)
        light.set_external_state(new_state=True)
        assert ctrl.current_color == "Bleu"
        assert light.physical_color == "Bleu"
        assert ctrl.is_sync_uncertain is False

        await ctrl.async_detach()
        await light.flush()

    async def test_hardware_resync_button_and_auto_recovery_on_select(self) -> None:
        """async_hardware_resync homes to Carrousel; uncertain select auto-resyncs."""
        cfg = LightColorCycleConfig(
            colors=DEFAULT_LIGHT_COLOR_SEQUENCE,
            step_off_delay=0.03,
            step_on_delay=0.03,
            command_timeout=0.08,
            cycle_window=0.20,
            min_external_cycle_off=0.01,
            retry_backoff=0.01,
            reset_enabled=True,
            reset_color="Carrousel",
            reset_off_delay=0.34,
            reset_window_min=0.28,
            reset_window_max=0.50,
            memory_min_off=0.60,
        )
        # Physical bulb is out of sync on Jaune (5), controller thinks Rouge (0)
        light = SimulatedSpaLight(
            cfg.colors,
            initial_on=True,
            initial_color_index=5,
            hw_min_off=0.01,
            hw_cycle_window=0.20,
            hw_reset_index=8,
            hw_reset_min=0.28,
            hw_reset_max=0.50,
        )
        ctrl, _ = self._make_controller(cfg, light)
        ctrl.restore_state(
            {
                "current_color": "Rouge",
                "sync_uncertain": True,
                "sync_reason": "Simulated desync",
            }
        )

        # Explicit hardware resync homes both physical & tracked to Carrousel
        await ctrl.async_hardware_resync()
        await _wait_idle(ctrl)
        assert ctrl.current_color == "Carrousel"
        assert light.physical_color == "Carrousel"
        assert ctrl.is_sync_uncertain is False

        # Desync again: physical is Cyan (4), controller thinks Rouge (0, uncertain)
        # Selecting Rouge (same as tracked!) still auto-resyncs via Carrousel -> Rouge
        light.physical_index = 4
        ctrl.restore_state(
            {
                "current_color": "Rouge",
                "sync_uncertain": True,
                "sync_reason": "Power cut",
            }
        )
        await ctrl.async_select_color("Rouge")
        await _wait_idle(ctrl)
        assert ctrl.current_color == "Rouge"
        assert light.physical_color == "Rouge"
        assert ctrl.is_sync_uncertain is False

        await ctrl.async_detach()
        await light.flush()

    async def test_hardware_reset_shortcut_and_step_next_no_reset(self) -> None:
        """Distant targets use Reset shortcut; short hops and step_next do not."""
        cfg = LightColorCycleConfig(
            colors=DEFAULT_LIGHT_COLOR_SEQUENCE,
            step_off_delay=0.03,
            step_on_delay=0.03,
            command_timeout=0.08,
            cycle_window=0.20,
            min_external_cycle_off=0.01,
            retry_backoff=0.01,
            reset_enabled=True,
            reset_color="Carrousel",
            reset_off_delay=0.34,
            reset_window_min=0.28,
            reset_window_max=0.50,
            memory_min_off=0.60,
        )
        light = SimulatedSpaLight(
            cfg.colors,
            initial_on=True,
            initial_color_index=0,
            hw_min_off=0.01,
            hw_cycle_window=0.20,
            hw_reset_index=8,
            hw_reset_min=0.28,
            hw_reset_max=0.50,
        )
        ctrl, _ = self._make_controller(cfg, light)

        # Rouge (0) -> Carrousel (8): 1 reset pulse instead of 8 clicks!
        await ctrl.async_select_color("Carrousel")
        await _wait_idle(ctrl)
        assert ctrl.current_color == "Carrousel"
        assert light.physical_color == "Carrousel"
        assert light.turn_off_calls == 1

        # Sync back to Rouge (0), go to Dégradé rapide (11): 1 reset + 3 steps = 4 OFFs
        await ctrl.async_sync_color("Rouge")
        light.physical_index = 0
        light.turn_off_calls = 0
        await ctrl.async_select_color("Dégradé rapide")
        await _wait_idle(ctrl)
        assert ctrl.current_color == "Dégradé rapide"
        assert light.physical_color == "Dégradé rapide"
        assert light.turn_off_calls == 4

        # Short hop Rouge (0) -> Bleu (2): 2 normal clicks (no reset!)
        await ctrl.async_sync_color("Rouge")
        light.physical_index = 0
        light.turn_off_calls = 0
        await ctrl.async_select_color("Bleu")
        await _wait_idle(ctrl)
        assert ctrl.current_color == "Bleu"
        assert light.physical_color == "Bleu"
        assert light.turn_off_calls == 2

        # step_next while uncertain must still only advance +1 (no reset jump)
        ctrl.restore_state(
            {
                "current_color": "Bleu",
                "sync_uncertain": True,
                "sync_reason": "Ambiguous",
            }
        )
        light.turn_off_calls = 0
        await ctrl.async_step_next()
        await _wait_idle(ctrl)
        assert ctrl.current_color == "Vert lime"
        assert light.physical_color == "Vert lime"
        assert light.turn_off_calls == 1

        await ctrl.async_detach()
        await light.flush()


if __name__ == "__main__":
    unittest.main()
